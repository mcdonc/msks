"""The interceptor addon's decisions, against stub flows (#199)."""

import logging
from types import SimpleNamespace

import pytest
from msks.interceptor import PlaceholderEntry, ca, engine, host_matches
from msks.interceptor.egress import WebVerdict

TAP = "172.31.0.2"
OTHER_TAP = "172.31.0.6"
SNI = "api.example.com"


class FakeHeaders:
    """The raw-fields surface rewrite_request touches."""

    def __init__(self, **values: str) -> None:
        self.fields = tuple(
            (name.encode(), value.encode()) for name, value in values.items()
        )

    def get(self, name: str) -> str:
        for key, value in self.fields:
            if key.decode().lower() == name.lower():
                return value.decode()
        return ""


class FakeQuery:
    """The multi-pair query surface (duplicate keys preserved)."""

    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        self.pairs = pairs
        self.assigned: list[tuple[str, str]] | None = None

    def items(self, multi: bool = False) -> list[tuple[str, str]]:
        assert multi
        return self.pairs


class FakeRequest:
    def __init__(self, headers, query, pretty_host) -> None:
        self.headers = headers
        self._query = query
        self.pretty_host = pretty_host
        self.host = "198.51.100.7"  # the dialed address (transparent)
        self.host_header = pretty_host
        self.scheme = "https"
        self.port = 443

    @property
    def query(self):
        return self._query

    @query.setter
    def query(self, pairs) -> None:
        self._query.assigned = list(pairs)


class FakeClient:
    def __init__(
        self, tap=TAP, sni=SNI, tls=True, dest=("198.51.100.7", 443)
    ) -> None:
        self.proxy_mode = SimpleNamespace(custom_listen_host=tap)
        self.sni = sni if tls else None
        self.tls = tls
        self.sockname = dest


class FakeFlow:
    def __init__(self, client, headers, query, pretty_host=SNI) -> None:
        self.client_conn = client
        self.request = FakeRequest(headers, query, pretty_host)
        self.response = None


class FakeOwner:
    """The manager surface the addon reads."""

    def __init__(
        self,
        entries,
        authority,
        live=True,
        secret="real-one",
        verdict=None,
        names=None,
    ):
        self.entries = entries
        self.authority = authority
        self.live = live
        self.secret = secret
        self.verdict = verdict or WebVerdict(True, "ungated")
        self.names = names or {}
        self.swaps: list[tuple] = []
        self.sightings: list[tuple] = []
        self.leaf_snis: list[str] = []
        self.gated: list[tuple] = []

    def workspace_for_tap(self, tap_ip):
        return "ws-a" if tap_ip == TAP else None

    def host_for(self, workspace_id, address):
        return self.names.get(address)

    async def web_verdict(self, workspace_id, host, port, address, named):
        self.gated.append((workspace_id, host, port, address, named))
        return self.verdict

    def entries_for(self, workspace_id):
        return self.entries

    def matching_entry(self, workspace_id, host):
        for entry in self.entries.values():
            if host_matches(host, entry.dests):
                return entry
        return None

    def ca_for(self, workspace_id):
        return self.authority

    def mint_leaf(self, workspace_id, sni):
        self.leaf_snis.append(sni)
        return ca.mint_leaf(self.authority, sni)

    async def sentinel_live(self, sentinel):
        return self.live

    async def secret_for(self, entry):
        if isinstance(self.secret, Exception):
            raise self.secret
        return self.secret

    async def publish_swap(self, workspace_id, entry, host):
        self.swaps.append((workspace_id, entry.name, host))

    async def publish_sighting(self, workspace_id, entry, host):
        self.sightings.append((workspace_id, entry.name, host))


def entry(
    sentinel="mskssec1_" + "a" * 43,
    dests=(SNI,),
    name="api",
) -> PlaceholderEntry:
    return PlaceholderEntry(
        sentinel=sentinel,
        name=name,
        placeholder_id=7,
        owner_uid=1000,
        dests=dests,
        backend_ref="MSKSWS_WS_A_API",
    )


@pytest.fixture
def authority(tmp_path):
    return ca.load_or_mint(tmp_path)


def hello_data(client, sni):
    return SimpleNamespace(
        context=SimpleNamespace(client=client),
        client_hello=SimpleNamespace(sni=sni),
        ignore_connection=False,
    )


def tls_data(client):
    return SimpleNamespace(
        context=SimpleNamespace(client=client), ssl_conn=None
    )


def swap_flow(sentinel, *, tap=TAP, tls=True, pretty=SNI, sni=SNI):
    return FakeFlow(
        FakeClient(tap=tap, sni=sni if tls else None, tls=tls),
        FakeHeaders(authorization=f"Bearer {sentinel}", x_custom=sentinel),
        FakeQuery([("api_key", sentinel), ("api_key", "other")]),
        pretty_host=pretty,
    )


# --- the allowlist grammar ---------------------------------------------------


def test_host_matches_exact_and_label_anchored_suffix() -> None:
    assert host_matches("api.example.com", ("api.example.com",))
    assert host_matches("deep.api.example.com", (".example.com",))
    assert not host_matches("apiexample.com", (".example.com",))
    assert not host_matches("api.example.com", ("other.example.com",))
    assert not host_matches("api.example.com", ())


# --- the splice tier ---------------------------------------------------------


async def test_hello_splices_when_no_entry_covers_the_sni(authority) -> None:
    addon = engine.InterceptorAddon(FakeOwner({}, authority))
    data = hello_data(FakeClient(), "unknown.example.com")
    await addon.tls_clienthello(data)
    assert data.ignore_connection is True


async def test_hello_intercepts_when_an_entry_covers_the_sni(
    authority,
) -> None:
    addon = engine.InterceptorAddon(
        FakeOwner({entry().sentinel: entry()}, authority)
    )
    data = hello_data(FakeClient(), SNI)
    await addon.tls_clienthello(data)
    assert data.ignore_connection is False


async def test_hello_ignores_connections_from_foreign_listeners(
    authority,
) -> None:
    addon = engine.InterceptorAddon(FakeOwner({}, authority))
    data = hello_data(FakeClient(tap=OTHER_TAP), SNI)
    await addon.tls_clienthello(data)
    assert data.ignore_connection is False
    assert addon.owner.gated == []


async def test_hello_splices_a_sentinelless_sni(authority) -> None:
    """No SNI carries no name to match: the flow relays undecrypted."""
    addon = engine.InterceptorAddon(
        FakeOwner({entry().sentinel: entry()}, authority)
    )
    data = hello_data(FakeClient(), None)
    await addon.tls_clienthello(data)
    assert data.ignore_connection is True
    # No name rode, and the naming memory holds none for the
    # address: the address itself keyed the gate.
    assert addon.owner.gated == [
        ("ws-a", "198.51.100.7", 443, "198.51.100.7", None)
    ]


# --- the consent tier (#452) -------------------------------------------------


async def test_hello_gates_the_sni_before_the_splice(authority) -> None:
    """The gate runs before the splice decision and keys on the
    SNI when the naming memory binds the connection's address to
    it."""
    owner = FakeOwner(
        {entry().sentinel: entry()},
        authority,
        names={"198.51.100.7": SNI},
    )
    data = hello_data(FakeClient(), SNI)
    await engine.InterceptorAddon(owner).tls_clienthello(data)
    assert owner.gated == [("ws-a", SNI, 443, "198.51.100.7", SNI)]


async def test_hello_keys_by_address_without_a_binding(authority) -> None:
    """A name the naming memory never bound to the address keys
    the gate by the address: a hosts-file or fronted dial cannot
    borrow a name's verdict."""
    owner = FakeOwner({entry().sentinel: entry()}, authority)
    data = hello_data(FakeClient(), SNI)
    await engine.InterceptorAddon(owner).tls_clienthello(data)
    assert owner.gated == [("ws-a", SNI, 443, "198.51.100.7", None)]


async def test_hello_marks_a_denied_connection(authority) -> None:
    """A denied SNI stays on the decrypt path (never relayed) and
    the connection carries the deny marker the request hook
    answers."""
    owner = FakeOwner({}, authority, verdict=WebVerdict(False, "static"))
    addon = engine.InterceptorAddon(owner)
    client = FakeClient()
    data = hello_data(client, "denied.example.com")
    await addon.tls_clienthello(data)
    assert data.ignore_connection is False
    assert addon.denial(client) == "static"
    # A covered SNI would have decrypted anyway; the marker, not
    # the coverage, owns the refusal.
    assert owner.leaf_snis == []


async def test_a_marked_connection_refuses_locally(authority) -> None:
    addon = engine.InterceptorAddon(
        FakeOwner({}, authority, verdict=WebVerdict(False, "verdict"))
    )
    client = FakeClient(sni="denied.example.com")
    data = hello_data(client, "denied.example.com")
    await addon.tls_clienthello(data)
    flow = swap_flow(entry().sentinel, sni="denied.example.com")
    flow.client_conn = client
    await addon.request(flow)
    assert flow.response is not None
    assert flow.response.status_code == 403
    assert flow.response.text == engine.BODY_DENIED
    assert addon.denial(client) == "verdict"


async def test_request_gates_plain_http(authority) -> None:
    """Plain HTTP never had a ClientHello: the request hook gates
    it on the Host header and the original destination."""
    owner = FakeOwner(
        {entry().sentinel: entry()},
        authority,
        verdict=WebVerdict(False, "static"),
    )
    flow = swap_flow(entry().sentinel, tls=False, pretty="plain.example.net")
    flow.client_conn.sockname = ("198.51.100.9", 80)
    await engine.InterceptorAddon(owner).request(flow)
    assert flow.response is not None
    assert flow.response.status_code == 403
    assert owner.gated == [
        ("ws-a", "plain.example.net", 80, "198.51.100.9", None)
    ]
    assert owner.swaps == []


async def test_plain_http_answers_once_per_destination(authority) -> None:
    """A ``once`` verdict covers the connection's own kept-alive
    requests: the second request on the same connection gates no
    further (a different Host would — a different key)."""
    owner = FakeOwner({entry().sentinel: entry()}, authority)
    flow = swap_flow(entry().sentinel, tls=False, pretty="plain.example.net")
    flow.client_conn.sockname = ("198.51.100.9", 80)
    addon = engine.InterceptorAddon(owner)
    await addon.request(flow)
    flow.response = None
    await addon.request(flow)
    assert flow.response is None  # allowed, forwarded both times
    assert len(owner.gated) == 1
    other = swap_flow(entry().sentinel, tls=False, pretty="other.example.net")
    other.client_conn = flow.client_conn
    await addon.request(other)
    assert len(owner.gated) == 2


async def test_request_skips_the_gate_for_allowed_tls(authority) -> None:
    """TLS connections gated at their hello: the request hook runs
    the swap without re-gating (a once verdict must not
    re-prompt per kept-alive request)."""
    sentinel = entry().sentinel
    owner = FakeOwner({sentinel: entry()}, authority)
    flow = swap_flow(sentinel)
    await engine.InterceptorAddon(owner).request(flow)
    assert owner.gated == []
    assert owner.swaps == [("ws-a", "api", SNI)]


async def test_a_denied_plain_request_never_swaps(authority) -> None:
    """The refusal precedes the swap machinery: a sentinel on a
    denied request never rides the wire."""
    sentinel = entry().sentinel
    owner = FakeOwner(
        {sentinel: entry()}, authority, verdict=WebVerdict(False, "verdict")
    )
    flow = swap_flow(sentinel, tls=False, pretty="plain.example.net")
    await engine.InterceptorAddon(owner).request(flow)
    assert flow.response is not None
    assert flow.response.status_code == 403
    assert owner.swaps == []
    assert owner.sightings == []


# --- the refusal body (#472) -------------------------------------------------


async def test_a_marked_connection_names_what_happened(
    authority,
) -> None:
    """The hello-time marker carries the verdict's reason through
    to the request hook's 403: a duplicate-race newcomer reads as
    a still-pending decision, an unanswered prompt as one."""
    for reason, body in (
        ("duplicate", engine.BODY_PENDING),
        ("no_decider", engine.BODY_UNANSWERED),
        ("timeout", engine.BODY_UNANSWERED),
    ):
        addon = engine.InterceptorAddon(
            FakeOwner({}, authority, verdict=WebVerdict(False, reason))
        )
        client = FakeClient(sni="dup.example.com")
        await addon.tls_clienthello(hello_data(client, "dup.example.com"))
        flow = swap_flow(entry().sentinel, sni="dup.example.com")
        flow.client_conn = client
        await addon.request(flow)
        assert flow.response.status_code == 403
        assert flow.response.text == body


async def test_a_plain_refusal_names_what_happened(authority) -> None:
    """The same distinction on the plain-HTTP path, whose verdict
    the request hook takes fresh (no hello ever gated the
    connection)."""
    for reason, body in (
        ("duplicate", engine.BODY_PENDING),
        ("no_decider", engine.BODY_UNANSWERED),
        ("timeout", engine.BODY_UNANSWERED),
        ("verdict", engine.BODY_DENIED),
        ("static", engine.BODY_DENIED),
        ("rate_limited", engine.BODY_UNDECIDED),
    ):
        owner = FakeOwner({}, authority, verdict=WebVerdict(False, reason))
        flow = swap_flow(entry().sentinel, tls=False, pretty="plain.example")
        flow.client_conn.sockname = ("198.51.100.9", 80)
        await engine.InterceptorAddon(owner).request(flow)
        assert flow.response.status_code == 403
        assert flow.response.text == body


def test_refusal_body_falls_back_to_the_verdict_wording() -> None:
    """Denial reasons the map does not name read as a verdict's
    refusal — the body never guesses."""
    assert engine.refusal_body("unnamed") == engine.BODY_DENIED
    assert engine.refusal_body("mystery") == engine.BODY_DENIED


def test_a_request_that_ended_without_a_decision_says_so() -> None:
    """Fail-close and cap reasons (a raised gate, a vanished
    workspace, a hold torn down by stop or mode switch, the
    prompt cap's outright refusal) assert no verdict — their body
    says the request ended undecided (#472 review)."""
    for reason in (
        "error",
        "gone",
        "stopped",
        "shutdown",
        "mode switch",
        "rate_limited",
    ):
        assert engine.refusal_body(reason) == engine.BODY_UNDECIDED


async def test_a_falsy_marker_reason_reads_as_error(authority) -> None:
    """A denial must never vanish from the marker: a falsy stored
    reason answers error (#472 review) instead of un-marking the
    connection and forwarding its request."""
    owner = FakeOwner({}, authority, verdict=WebVerdict(False, ""))
    addon = engine.InterceptorAddon(owner)
    client = FakeClient(sni="weird.example.com")
    await addon.tls_clienthello(hello_data(client, "weird.example.com"))
    flow = swap_flow(entry().sentinel, sni="weird.example.com")
    flow.client_conn = client
    await addon.request(flow)
    assert flow.response.status_code == 403
    assert flow.response.text == engine.BODY_UNDECIDED


async def test_a_duplicate_answer_does_not_stick(authority) -> None:
    """A duplicate-race denial is not a verdict on the
    destination, so it never caches: while the decision waits,
    every request re-gates (the dedup answers fast, no new prompt),
    and once the decision lands the next request reads it (#472
    review — the cached body claimed a pending prompt forever)."""
    owner = FakeOwner({}, authority, verdict=WebVerdict(False, "duplicate"))
    flow = swap_flow(entry().sentinel, tls=False, pretty="plain.example")
    flow.client_conn.sockname = ("198.51.100.9", 80)
    addon = engine.InterceptorAddon(owner)
    await addon.request(flow)
    assert flow.response.text == engine.BODY_PENDING
    # The decision lands as an allow: the next request on the same
    # connection passes instead of claiming the prompt still waits.
    owner.verdict = WebVerdict(True, "verdict")
    flow.response = None
    await addon.request(flow)
    assert flow.response is None
    assert len(owner.gated) == 2
    # A final verdict caches per connection: a fresh connection
    # to the same destination gates once and keeps its answer.
    owner.verdict = WebVerdict(False, "verdict")
    second = swap_flow(entry().sentinel, tls=False, pretty="plain.example")
    second.client_conn.sockname = ("198.51.100.9", 80)
    await addon.request(second)
    assert second.response is not None
    assert second.response.text == engine.BODY_DENIED
    second.response = None
    await addon.request(second)
    assert len(owner.gated) == 3  # the fresh connection's one gate
    assert second.response is not None
    assert second.response.text == engine.BODY_DENIED


async def test_a_duplicate_marked_tls_connection_re_gates(authority) -> None:
    """The hello-time marker answers final denials for the
    connection's life; a duplicate marker re-gates per request, so
    a decision that lands after the hello reaches the next request
    (#472 review)."""
    owner = FakeOwner({}, authority, verdict=WebVerdict(False, "duplicate"))
    addon = engine.InterceptorAddon(owner)
    client = FakeClient(sni="dup.example.com")
    await addon.tls_clienthello(hello_data(client, "dup.example.com"))
    flow = swap_flow(entry().sentinel, sni="dup.example.com")
    flow.client_conn = client
    await addon.request(flow)
    assert flow.response.text == engine.BODY_PENDING
    owner.verdict = WebVerdict(False, "verdict")
    flow.response = None
    await addon.request(flow)
    assert flow.response is not None
    assert flow.response.text == engine.BODY_DENIED
    flow.response = None
    await addon.request(flow)  # final now: the answer caches
    assert flow.response is not None
    assert flow.response.text == engine.BODY_DENIED
    assert len(owner.gated) == 3


# --- the leaf ----------------------------------------------------------------


def test_tls_start_client_serves_a_leaf_from_the_workspace_ca(
    authority,
) -> None:
    owner = FakeOwner({entry().sentinel: entry()}, authority)
    data = tls_data(FakeClient())
    engine.InterceptorAddon(owner).tls_start_client(data)
    assert data.ssl_conn is not None
    assert owner.leaf_snis == [SNI]


def test_tls_start_client_ignores_a_foreign_listener(authority) -> None:
    addon = engine.InterceptorAddon(FakeOwner({}, authority))
    data = tls_data(FakeClient(tap=OTHER_TAP))
    addon.tls_start_client(data)
    assert data.ssl_conn is None


def test_tls_start_client_skips_a_disarmed_workspace(authority) -> None:
    owner = FakeOwner({entry().sentinel: entry()}, authority)
    owner.authority = None
    data = tls_data(FakeClient())
    engine.InterceptorAddon(owner).tls_start_client(data)
    assert data.ssl_conn is None


# --- the swap ----------------------------------------------------------------


async def test_request_swaps_headers_and_query(authority) -> None:
    sentinel = entry().sentinel
    owner = FakeOwner({sentinel: entry()}, authority)
    flow = swap_flow(sentinel)
    await engine.InterceptorAddon(owner).request(flow)
    assert flow.request.headers.get("authorization") == "Bearer real-one"
    assert flow.request.headers.get("x_custom") == "real-one"
    # Duplicate query keys survive the pair-list rewrite.
    assert flow.request.query.assigned == [
        ("api_key", "real-one"),
        ("api_key", "other"),
    ]
    assert owner.swaps == [("ws-a", "api", SNI)]
    assert owner.sightings == []
    # HTTPS keeps the dialed address: the SNI already bound the
    # connection's name.
    assert flow.request.host == "198.51.100.7"


async def test_request_pins_a_plain_http_swap_to_the_name(authority) -> None:
    sentinel = entry().sentinel
    owner = FakeOwner({sentinel: entry()}, authority)
    flow = swap_flow(sentinel, tls=False, pretty="api.example.com")
    await engine.InterceptorAddon(owner).request(flow)
    assert flow.request.host == "api.example.com"


async def test_request_sights_an_off_allowlist_carrier(authority) -> None:
    """The entry exists, its own allowlist misses the host: decrypted,
    unrewritten, announced — even though the sentinel rode along."""
    sentinel = entry(dests=("api.example.com",)).sentinel
    owner = FakeOwner({sentinel: entry(dests=("api.example.com",))}, authority)
    flow = swap_flow(sentinel, sni="elsewhere.example.net")
    await engine.InterceptorAddon(owner).request(flow)
    assert owner.sightings == [("ws-a", "api", "elsewhere.example.net")]
    assert owner.swaps == []
    assert flow.request.headers.get("authorization").startswith("Bearer msks")


async def test_request_sights_a_detection_only_entry(authority) -> None:
    """#339: a sentinel a workspace holds no covering row for — a
    daemon-wide sentinel from a scoped workspace, another
    workspace's scoped sentinel — arrives as a detection-only
    entry with empty dests: every destination misses it, so the
    carrier publishes an off-allowlist sighting even toward the
    host its own row would have covered, and nothing swaps."""
    daemon_sentinel = "mskssec2_" + "b" * 43
    detection = entry(sentinel=daemon_sentinel, dests=())
    owner = FakeOwner({daemon_sentinel: detection}, authority)
    flow = swap_flow(daemon_sentinel)  # toward SNI, its row's dest
    await engine.InterceptorAddon(owner).request(flow)
    assert owner.sightings == [("ws-a", "api", SNI)]
    assert owner.swaps == []
    assert flow.request.headers.get("authorization").startswith(
        f"Bearer {daemon_sentinel[:9]}"
    )


async def test_request_passes_a_revoked_sentinel_through(authority) -> None:
    sentinel = entry().sentinel
    owner = FakeOwner({sentinel: entry()}, authority, live=False)
    flow = swap_flow(sentinel)
    await engine.InterceptorAddon(owner).request(flow)
    assert flow.response is None
    assert owner.swaps == []
    assert sentinel in flow.request.headers.get("authorization")


async def test_request_answers_the_named_locked_refusal_when_cold(
    authority,
) -> None:
    """#514: a cold plaintext cache refuses the connection outright
    — 423, the named body, no swap, no hang, and the sentinel
    never passes through as a value."""
    from msks.secretcache import SecretLockedError

    sentinel = entry().sentinel
    owner = FakeOwner(
        {sentinel: entry()}, authority, secret=SecretLockedError(sentinel)
    )
    flow = swap_flow(sentinel)
    await engine.InterceptorAddon(owner).request(flow)
    assert flow.response is not None
    assert flow.response.status_code == 423
    assert flow.response.get_text() == engine.BODY_LOCKED
    assert "locked: no operator session" in flow.response.get_text()
    assert owner.swaps == []
    assert sentinel in flow.request.headers.get("authorization")


async def test_request_fails_closed_when_the_store_cannot_serve(
    authority,
) -> None:
    sentinel = entry().sentinel
    owner = FakeOwner(
        {sentinel: entry()}, authority, secret=RuntimeError("store down")
    )
    flow = swap_flow(sentinel)
    await engine.InterceptorAddon(owner).request(flow)
    assert flow.response is not None
    assert flow.response.status_code == 502
    assert owner.swaps == []


async def test_request_ignores_a_foreign_listener(authority) -> None:
    owner = FakeOwner({entry().sentinel: entry()}, authority)
    flow = swap_flow(entry().sentinel, tap=OTHER_TAP)
    await engine.InterceptorAddon(owner).request(flow)
    assert owner.swaps == []


async def test_request_ignores_a_sentinelless_request(authority) -> None:
    owner = FakeOwner({entry().sentinel: entry()}, authority)
    # FakeFlow is a structural stand-in for mitmproxy's HTTPFlow:
    # the addon reads the client/request surface, and the framework
    # class cannot be built cheaply outside a live proxy run.
    flow = FakeFlow(
        FakeClient(),
        FakeHeaders(authorization="Bearer something-else"),
        FakeQuery([("k", "v")]),
    )
    await engine.InterceptorAddon(owner).request(
        flow  # ty: ignore[invalid-argument-type]
    )
    assert owner.swaps == []


def test_destination_name_prefers_the_sni() -> None:
    # FakeFlow is a structural stand-in for mitmproxy's HTTPFlow —
    # destination_name reads the client/request surface only.
    flow = FakeFlow(
        FakeClient(sni="sni.example.com", tls=True),
        FakeHeaders(host="header.example.com"),
        FakeQuery([]),
        pretty_host="header.example.com",
    )
    assert engine.destination_name(flow) == "sni.example.com"  # ty: ignore[invalid-argument-type]
    plain = FakeFlow(
        FakeClient(tls=False),
        FakeHeaders(host="header.example.com"),
        FakeQuery([]),
        pretty_host="header.example.com",
    )
    assert engine.destination_name(plain) == "header.example.com"  # ty: ignore[invalid-argument-type]


def test_carried_entry_finds_a_sentinel_in_a_query_key(authority) -> None:
    sentinel = entry().sentinel
    # FakeFlow is a structural stand-in for mitmproxy's HTTPFlow —
    # carried_entry reads the request's headers and query only.
    flow = FakeFlow(
        FakeClient(),
        FakeHeaders(authorization="Bearer none"),
        FakeQuery([(f"{sentinel}-x", "v")]),
    )
    assert (
        engine.carried_entry(
            {sentinel: entry()},
            flow,  # ty: ignore[invalid-argument-type]
        )
        is not None
    )


def test_log_bridge_maps_levels(caplog) -> None:
    bridge = engine.LogBridge()
    with caplog.at_level(logging.DEBUG, logger="msks.interceptor.engine"):
        bridge.log(SimpleNamespace(level="warn", msg="careful"))
        bridge.log(SimpleNamespace(level="mystery", msg="huh"))
    assert "careful" in caplog.text
    assert "huh" in caplog.text


async def test_a_swapped_https_request_pins_its_host_header(authority) -> None:
    """Fronting exfiltration (#260 review): a guest may send an
    allowlisted SNI with a Host header naming its own vhost on
    shared infrastructure. The swap pins the header to the matched
    name, so the request routes to the allowlisted service's vhost —
    the dialed, SNI-verified connection is untouched."""
    sentinel = entry().sentinel
    owner = FakeOwner({sentinel: entry()}, authority)
    flow = swap_flow(sentinel)
    flow.request.host_header = "attacker-vhost.example.net"
    await engine.InterceptorAddon(owner).request(flow)
    assert flow.request.host_header == "api.example.com"
    assert flow.request.host == "198.51.100.7"  # the dial is pinned by SNI


async def test_matching_is_case_insensitive(authority) -> None:
    """DNS names compare case-insensitively: a mixed-case Host or
    SNI still swaps (lowercase stays the stored form)."""
    assert engine.host_matches("API.Example.COM", ("api.example.com",))
    sentinel = entry().sentinel
    owner = FakeOwner({sentinel: entry()}, authority)
    flow = swap_flow(sentinel, tls=False, pretty="API.Example.COM")
    await engine.InterceptorAddon(owner).request(flow)
    assert owner.swaps == [("ws-a", "api", "API.Example.COM")]
    assert flow.request.host == "API.Example.COM"


def connect_data(client, server):
    """The server_connect hook's payload."""
    return SimpleNamespace(client=client, server=server)


class FakeServer:
    """The upstream connection the dial repoint rewrites."""

    def __init__(self, address) -> None:
        self.address = address


class PortOwner(FakeOwner):
    """The manager surface plus the probe port (#532): the running
    listener's when one serves (keyed by workspace), else the
    setting's fallback."""

    def __init__(self, authority, port, running=None) -> None:
        super().__init__({}, authority)
        self.probe_service_port = port
        self.running = running or {}

    def probe_listener_port(self, workspace_id):
        return self.running.get(workspace_id, self.probe_service_port)


def test_the_probes_dial_repoints_to_the_service_port(authority) -> None:
    """The probe's upstream dial lands on the service's own port,
    not the 443 the redirect preserved (#532): the address — the
    tap itself, the resolver's own answer — is unchanged, and
    only the port moves, so a host wildcard on 443 cannot divert
    or squat the service."""
    addon = engine.InterceptorAddon(PortOwner(authority, 8644))
    server = FakeServer((TAP, 443))
    addon.server_connect(
        connect_data(FakeClient(sni="secretprobe.msks"), server)
    )
    assert server.address == (TAP, 8644)


def test_every_other_destination_dials_what_the_guest_aimed_at(
    authority,
) -> None:
    """The repoint is the probe's alone: any other SNI — and a
    sentinelless plain-HTTP connection — keeps the original
    destination's port exactly as transparent mode computed it."""
    addon = engine.InterceptorAddon(PortOwner(authority, 8644))
    other = FakeServer(("198.51.100.7", 443))
    addon.server_connect(connect_data(FakeClient(), other))
    assert other.address == ("198.51.100.7", 443)
    plain = FakeServer((TAP, 80))
    addon.server_connect(connect_data(FakeClient(sni=None, tls=False), plain))
    assert plain.address == (TAP, 80)


def test_the_probes_dial_case_matches_and_guards_a_blank_address(
    authority,
) -> None:
    """The name compares case-insensitively (DNS semantics), and
    a connection whose address is not yet known stays untouched
    rather than rewritten to a half-formed pair."""
    addon = engine.InterceptorAddon(PortOwner(authority, 8644))
    mixed = FakeServer((TAP, 443))
    addon.server_connect(
        connect_data(FakeClient(sni="SecretProbe.MSKS"), mixed)
    )
    assert mixed.address == (TAP, 8644)
    blank = FakeServer(None)
    addon.server_connect(
        connect_data(FakeClient(sni="secretprobe.msks"), blank)
    )
    assert blank.address is None


def test_the_dial_follows_the_running_listener_not_the_setting(
    authority,
) -> None:
    """A reload that changes the setting cannot tear a standing
    chain (#532 review): the dial aims at the workspace's running
    listener's port until its next start rebinds the new number,
    whatever the setting says now."""
    addon = engine.InterceptorAddon(
        PortOwner(authority, 8644, running={"ws-a": 9000})
    )
    server = FakeServer((TAP, 443))
    addon.server_connect(
        connect_data(FakeClient(sni="secretprobe.msks"), server)
    )
    assert server.address == (TAP, 9000)


# --- the framing tier (#600) -------------------------------------------------


def translated_flow(
    version: bytes = b"HTTP/2.0",
    status: int = 200,
    content: bytes = b"payload",
    method: str = "GET",
):
    """A response-facing flow with mitmproxy's own message objects:
    an HTTP/2-sourced response carries no length (the stream framed
    it), and the request names its method."""
    from mitmproxy import http

    flow = SimpleNamespace(
        request=http.Request.make(method, "https://api.example.com/echo"),
        response=http.Response.make(status, content),
    )
    flow.response.http_version = version
    # make() sets a length of its own; the translation case this tier
    # patches carries none (the stream framed the body).
    if "content-length" in flow.response.headers:
        del flow.response.headers["content-length"]
    return flow


def test_response_frames_a_translated_body_with_a_length(authority) -> None:
    addon = engine.InterceptorAddon(FakeOwner({}, authority))
    flow = translated_flow(content=b"x" * 4096)
    addon.response(flow)
    assert flow.response.headers["content-length"] == "4096"


def test_response_frames_an_empty_translated_body(authority) -> None:
    """The GitHub root shape (#600): a 200 whose body is empty still
    needs a length — without one the guest reads to connection
    close and takes the close mid-stream."""
    addon = engine.InterceptorAddon(FakeOwner({}, authority))
    flow = translated_flow(content=b"")
    addon.response(flow)
    assert flow.response.headers["content-length"] == "0"


def test_response_leaves_http1_responses_alone(authority) -> None:
    addon = engine.InterceptorAddon(FakeOwner({}, authority))
    flow = translated_flow(version=b"HTTP/1.1", content=b"x" * 10)
    addon.response(flow)
    assert "content-length" not in flow.response.headers


def test_response_frames_an_h3_response_too(authority) -> None:
    """The same translation gap for an HTTP/3 origin's responses."""
    addon = engine.InterceptorAddon(FakeOwner({}, authority))
    flow = translated_flow(version=b"HTTP/3", content=b"x" * 10)
    addon.response(flow)
    assert flow.response.headers["content-length"] == "10"


def test_response_leaves_a_streamed_response_alone(authority) -> None:
    """A streamed response's head is already on the wire and its
    body never buffers (review round 1): no length exists to name,
    and stamping one would corrupt the already-started transfer."""
    addon = engine.InterceptorAddon(FakeOwner({}, authority))
    flow = translated_flow(content=b"x" * 10)
    flow.response.stream = True
    flow.response.raw_content = None
    addon.response(flow)
    assert "content-length" not in flow.response.headers


@pytest.mark.parametrize(
    "status,method,headers",
    [
        (204, "GET", {}),
        (304, "GET", {}),
        (100, "GET", {}),
        (200, "HEAD", {}),
        (200, "GET", {"content-length": "7"}),
        (200, "GET", {"transfer-encoding": "chunked"}),
    ],
)
def test_response_leaves_framed_or_bodiless_responses_alone(
    authority, status, method, headers
) -> None:
    addon = engine.InterceptorAddon(FakeOwner({}, authority))
    flow = translated_flow(status=status, method=method)
    for name, value in headers.items():
        flow.response.headers[name] = value
    addon.response(flow)
    for name in headers:
        assert flow.response.headers[name] == headers[name]
    # No length rides alongside a transfer coding or a bodiless
    # status — the smuggling shape the inbound validator rejects
    # elsewhere.
    if "content-length" not in headers:
        assert "content-length" not in flow.response.headers
