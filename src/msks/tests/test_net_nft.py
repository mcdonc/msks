"""The nftables rulesets and their application (#52)."""

import json
import os
from pathlib import Path

import pytest
from msks.microvm.errors import MicrovmError
from msks.net import nft
from msks.net.alloc import table_name
from msks.settings import NetSettings, Settings, VmmSettings
from netstubs import NFT_FAIL_AT, NFT_STDERR, log_lines, stub_nft


@pytest.fixture
def tools(tmp_path: Path):
    log = tmp_path / "nft.log"
    settings = Settings(
        net=NetSettings(nft_tool=str(stub_nft(tmp_path, log))),
        vmm=VmmSettings(state_dir=tmp_path / "state"),
    )
    return settings, log


def test_vm_ruleset_admits_the_llm_proxy_port_when_configured() -> None:
    """The #259 admission: the proxy port, pinned to this tap's
    address and this guest's source, TCP only — present exactly
    when a port was named, and ahead of the chain's final drop."""
    plain = nft.vm_ruleset(
        "ws-a", "msks-tap", "172.31.0.1", "172.31.0.2", "eth0"
    )
    assert "8770" not in plain
    ruleset = nft.vm_ruleset(
        "ws-a",
        "msks-tap",
        "172.31.0.1",
        "172.31.0.2",
        "eth0",
        llm_port=8770,
    )
    admission = (
        'iifname "msks-tap" ip saddr 172.31.0.1 '
        "ip daddr 172.31.0.2 tcp dport 8770 accept"
    )
    assert admission in ruleset
    ingress = ruleset[ruleset.index("chain ingress") :]
    assert ingress.index(admission) < ingress.index('iifname "msks-tap" drop')


def test_base_ruleset_masquerades_the_uplink() -> None:
    ruleset = nft.base_ruleset("eth0")
    assert f"table inet {nft.BASE_TABLE}" in ruleset
    assert "type nat hook postrouting priority srcnat" in ruleset
    assert 'oifname "eth0" masquerade' in ruleset
    # An unconfigured daemon ships the guard's chain nowhere: no
    # model list, no proxy port to protect.
    assert "llm_loopback_guard" not in ruleset


def test_base_ruleset_guards_the_proxy_port_from_loopback() -> None:
    """#483: one static drop answers a host process reaching a tap
    address through lo — the path neither the device pin (loopback
    matches the local route, not the arriving device) nor a
    per-VM chain (its final drop keys to its own tap) covers."""
    # The shipped shape: base_guard_shape hands the pool as a string
    # (str(settings.net.pool)).
    ruleset = nft.base_ruleset("eth0", ("172.31.0.0/16", 8770))
    assert 'iifname "lo" ip daddr 172.31.0.0/16 tcp dport 8770 drop' in ruleset
    # The masquerade stands beside the guard.
    assert 'oifname "eth0" masquerade' in ruleset


async def test_apply_base_ships_the_guard_only_with_models(
    tools, monkeypatch
) -> None:
    """apply_base threads the pool and port into the base table
    when a model list is configured, and names no guard chain when
    it is not."""
    settings, _log = tools
    seen: list[bytes] = []

    async def capture(
        settings, argv=None, *, what, input_text=None, absent_ok=False
    ):
        if input_text is not None:
            seen.append(input_text)

    monkeypatch.setattr(nft, "nft_run", capture)
    settings.llm.models = ("*:http://up.stream/v1:sk-x",)
    await nft.apply_base(settings)
    assert len(seen) == 1
    assert b"llm_loopback_guard" in seen[0]
    assert f"tcp dport {settings.llm.port} drop".encode() in seen[0]
    assert str(settings.net.pool).encode() in seen[0]
    settings.llm.models = ()
    await nft.apply_base(settings)
    assert len(seen) == 2
    assert b"llm_loopback_guard" not in seen[1]


async def test_apply_base_replaces_the_prior_table(tools, monkeypatch) -> None:
    """A daemon restart re-applies the shared table: the apply must
    replace the live table, not merge into it — two applies leave
    one masquerade rule each, not a merged pair (the observed
    duplicate masquerade after a unit restart, #1278)."""
    settings, _log = tools
    seen: list[bytes] = []

    async def capture(
        settings, argv=None, *, what, input_text=None, absent_ok=False
    ):
        if input_text is not None:
            seen.append(input_text)

    monkeypatch.setattr(nft, "nft_run", capture)
    # The stub tool answers success, so the probe finds the table
    # live both times: each apply must open with its delete.
    await nft.apply_base(settings)
    await nft.apply_base(settings)
    assert len(seen) == 2
    for text in seen:
        assert text.startswith(b"delete table inet msks-egress\n")
        assert text.count(b"masquerade") == 1


async def test_apply_base_and_install_vm(tools, monkeypatch) -> None:
    settings, log = tools
    await nft.apply_base(settings)
    # The stub answers success for everything by default, so the
    # base apply's probe finds the shared table live and replaces
    # it; the workspace install below must be told the table is
    # absent for a fresh install.
    monkeypatch.setenv(NFT_FAIL_AT, "list table")
    await nft.install_vm(
        settings, "ws-a", "msks-tap", "172.31.0.1", "172.31.0.2"
    )
    lines = log_lines(log)
    assert len(lines) == 4
    assert lines[0] == f"list table inet {nft.BASE_TABLE}"
    assert lines[1].startswith("-f ")  # the base apply names a file
    assert lines[2] == f"list table inet {table_name('ws-a')}"
    assert lines[3].startswith("-f ")  # so does the workspace apply
    stdin = Path(str(log) + ".stdin").read_text()
    blocks = stdin.split("--- -f -\n")
    # The base apply replaced the live table in one transaction.
    assert blocks[1].startswith(f"delete table inet {nft.BASE_TABLE}\n")
    # A fresh workspace install applies the ruleset alone.
    assert f"table inet {table_name('ws-a')} {{" in blocks[2]
    assert "delete table" not in blocks[2]


async def test_install_vm_swaps_atomically(tools) -> None:
    """A table that exists is replaced in ONE nft transaction
    (#199): the delete and the re-add ride the same ``-f`` file, so
    no guest SYN slips between them past the redirect."""
    settings, log = tools
    await nft.install_vm(
        settings, "ws-a", "msks-tap", "172.31.0.1", "172.31.0.2"
    )
    lines = log_lines(log)
    assert len(lines) == 2
    assert lines[0] == f"list table inet {table_name('ws-a')}"
    assert lines[1].startswith("-f ")
    stdin = Path(str(log) + ".stdin").read_text()
    applies = [
        block
        for block in stdin.split("--- -f -\n")
        if block.startswith("delete table")
    ]
    assert len(applies) == 1
    assert applies[0].startswith(
        f"delete table inet {table_name('ws-a')}\n"
        f"table inet {table_name('ws-a')} {{"
    )


async def test_delete_vm_table_tolerates_absence(tools, monkeypatch) -> None:
    settings, log = tools
    monkeypatch.setenv(NFT_FAIL_AT, "delete table")
    monkeypatch.setenv(
        NFT_STDERR,
        "netlink: Error: cache initialization failed: "
        "No such file or directory",
    )
    await nft.delete_vm_table(settings, "ws-a")
    assert log_lines(log) == [f"delete table inet {table_name('ws-a')}"]


async def test_nft_run_surfaces_real_failures(tools, monkeypatch) -> None:
    settings, _log = tools
    monkeypatch.setenv(NFT_FAIL_AT, "-f -")
    monkeypatch.setenv(NFT_STDERR, "syntax error")
    with pytest.raises(MicrovmError, match="nft base ruleset apply failed"):
        await nft.apply_base(settings)


async def test_nft_run_names_a_missing_tool(tmp_path: Path) -> None:
    settings = Settings(
        net=NetSettings(nft_tool=str(tmp_path / "not-there")),
        vmm=VmmSettings(state_dir=tmp_path / "state"),
    )
    with pytest.raises(MicrovmError, match="tool not found"):
        await nft.apply_base(settings)
    # The ruleset file died with the refused run (#641).
    assert list((tmp_path / "state").glob("nft-ruleset-*")) == []


async def test_nft_run_applies_through_a_private_file(tools) -> None:
    """#641: a ruleset apply names a file by path — created under
    the state directory with mode 0600, removed when the run ends —
    and the ruleset text reaches nft through that file, never
    stdin, whose fd type the host's nft may refuse."""
    settings, log = tools
    await nft.apply_base(settings)
    (apply_line,) = [line for line in log_lines(log) if line.startswith("-f ")]
    path = Path(apply_line[len("-f ") :])
    assert path.is_relative_to(settings.vmm.state_dir)
    assert not path.exists()  # removed once the invocation ended
    modes = log.with_name(log.name + ".mode").read_text().splitlines()
    assert modes == ["600"]
    applied = log.with_name(log.name + ".stdin").read_text()
    assert f"table inet {nft.BASE_TABLE}" in applied


async def test_nft_run_removes_the_ruleset_file_on_failure(
    tools, monkeypatch
) -> None:
    """#641: the file's removal does not wait on success — a
    failed apply leaves the state directory clean."""
    settings, log = tools
    monkeypatch.setenv(NFT_FAIL_AT, "-f -")
    monkeypatch.setenv(NFT_STDERR, "syntax error")
    with pytest.raises(MicrovmError, match="nft base ruleset apply failed"):
        await nft.apply_base(settings)
    assert list(settings.vmm.state_dir.glob("nft-ruleset-*")) == []


async def test_ruleset_file_dies_with_its_own_write_failure(
    tools, monkeypatch
) -> None:
    """#641 (review): a write that cannot land leaves no file
    behind — the failure names itself as a MicrovmError, and the
    state directory stays clean, so a disk-full retry loop cannot
    accumulate debris."""
    settings, _log = tools

    def refusing(fd, mode):
        os.close(fd)  # the descriptor mkstemp made dies with the refusal
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fdopen", refusing)
    with pytest.raises(MicrovmError, match="ruleset file write failed"):
        await nft.apply_base(settings)
    assert list(settings.vmm.state_dir.glob("nft-ruleset-*")) == []


async def test_install_vm_pins_the_workspace_ruleset(tools) -> None:
    """The ruleset that reaches nft names THIS workspace's tap and
    guest address (#70 review) — chain↔workspace scoping, end to end
    through the stub's captured stdin."""
    settings, log = tools
    await nft.install_vm(
        settings, "ws-pin", "msks-pinned", "172.31.0.1", "172.31.0.2"
    )
    applied = log.with_name(log.name + ".stdin").read_text()
    assert 'iifname "msks-pinned" ip saddr 172.31.0.1' in applied
    assert "msks-e-" in applied


async def test_install_vm_admits_the_llm_port_with_models_configured(
    tools,
) -> None:
    """The admission and the listener agree (#259): the ruleset a
    configured daemon ships names the proxy port; an unconfigured
    one admits nothing beyond DHCP and the resolver."""
    settings, log = tools
    await nft.install_vm(
        settings, "ws-llm", "msks-tap", "172.31.0.1", "172.31.0.2"
    )
    applied = log.with_name(log.name + ".stdin").read_text()
    assert "tcp dport 8770" not in applied
    settings.llm.models = ("*:http://up:9",)
    await nft.install_vm(
        settings, "ws-llm", "msks-tap", "172.31.0.1", "172.31.0.2"
    )
    applied = log.with_name(log.name + ".stdin").read_text()
    assert "tcp dport 8770 accept" in applied


async def test_install_vm_admits_the_remote_proxy_ports(tools) -> None:
    """The admission and the listener agree (#807): each remote
    proxy port the caller's set carries gains one accept line,
    pinned to the tap's address and the guest's source; an empty
    set admits nothing beyond the standing services."""
    settings, log = tools
    await nft.install_vm(
        settings,
        "ws-px",
        "msks-tap",
        "172.31.0.1",
        "172.31.0.2",
        proxy_ports=[9200, 9443],
    )
    applied = log.with_name(log.name + ".stdin").read_text()
    assert (
        'iifname "msks-tap" ip saddr 172.31.0.1 ip daddr 172.31.0.2 '
        "tcp dport 9200 accept" in applied
    )
    assert "tcp dport 9443 accept" in applied
    await nft.install_vm(
        settings, "ws-px", "msks-tap", "172.31.0.1", "172.31.0.2"
    )
    applied = log.with_name(log.name + ".stdin").read_text()
    assert "tcp dport 9200" not in applied.split("delete table")[-1]


# --- consent chain shapes and flow elements (#69) ----------------------------


def test_armed_ruleset_redirects_web_egress() -> None:
    """The armed shape (#199): a prerouting redirect of the guest's
    TCP 80/443 to the per-tap listener, the input chain widened to
    that listener ahead of the tap's drop, and the guest's QUIC
    dead so nothing routes around the redirect."""
    ruleset = nft.vm_ruleset(
        "ws-a",
        "msks-tap",
        "172.31.0.1",
        "172.31.0.2",
        "eth0",
        interceptor_port=8643,
    )
    prerouting = ruleset[
        ruleset.index("chain intercept") : ruleset.index("chain egress")
    ]
    assert (
        "type nat hook prerouting priority dstnat; policy accept;"
        in prerouting
    )
    assert (
        'iifname "msks-tap" tcp dport { 80, 443 } redirect to :8643'
        in prerouting
    )
    egress = ruleset[
        ruleset.index("chain egress") : ruleset.index("chain ingress")
    ]
    assert 'iifname "msks-tap" udp dport 443 drop' in egress
    assert egress.index("udp dport 443 drop") < egress.index(
        'oifname "eth0" accept'
    )
    ingress = ruleset[ruleset.index("chain ingress") :]
    assert (
        'iifname "msks-tap" ip saddr 172.31.0.1 ip daddr 172.31.0.2 '
        "tcp dport 8643 accept" in ingress
    )
    assert ingress.index("tcp dport 8643 accept") < ingress.index(
        'iifname "msks-tap" drop'
    )


def test_disarmed_ruleset_carries_no_interception() -> None:
    """The default shape keeps #52's posture: no redirect, no input
    widening, no QUIC drop."""
    ruleset = nft.vm_ruleset(
        "ws-a", "msks-tap", "172.31.0.1", "172.31.0.2", "eth0"
    )
    assert "redirect" not in ruleset
    assert "8643" not in ruleset
    assert "udp dport 443" not in ruleset


def policy(mode: str, specs=()):
    from msks.spec.egress import EgressPolicy

    return EgressPolicy("ws-a", mode, tuple(specs))


def test_allow_mode_keeps_the_52_posture_plus_lockout() -> None:
    ruleset = nft.vm_ruleset(
        "ws-a",
        "msks-tap",
        "172.31.0.1",
        "172.31.0.2",
        "eth0",
        policy=policy("allow"),
    )
    assert "queue num" not in ruleset
    assert "set " not in ruleset
    # The DNS lockout precedes the uplink accept.
    egress = ruleset[
        ruleset.index("chain egress") : ruleset.index("chain ingress")
    ]
    assert egress.index("tcp dport { 53, 853 } drop") < egress.index(
        'oifname "eth0" accept'
    )
    assert egress.index("udp dport { 53, 853 } drop") < egress.index(
        'oifname "eth0" accept'
    )


def test_static_mode_drops_unmatched_new_traffic() -> None:

    ruleset = nft.vm_ruleset(
        "ws-a",
        "msks-tap",
        "172.31.0.1",
        "172.31.0.2",
        "eth0",
        policy=policy("static", ("10.0.0.0/8", "203.0.113.7:5432")),
    )
    assert "queue num" not in ruleset
    assert 'iifname "msks-tap" ip daddr 10.0.0.0/8 accept' in ruleset
    assert (
        'iifname "msks-tap" ip daddr 203.0.113.7/32 tcp dport 5432'
        " accept" in ruleset
    )
    # The allow-set matches must render in the static shape too, and
    # ahead of the terminal drop: a name-spec allowlist entry pins
    # through them (the KVM smoke caught their absence once — the
    # resolver pinned into sets nothing matched).
    assert "ip daddr @allows_any accept" in ruleset
    assert "ip daddr . tcp dport @allows_port accept" in ruleset
    assert ruleset.index("ip daddr @allows_any accept") < ruleset.index(
        'oifname "eth0" drop'
    )
    # The default for unmatched new traffic is the drop.
    assert 'oifname "eth0" drop' in ruleset
    assert 'oifname "eth0" accept' not in ruleset


def test_interactive_mode_queues_new_flows() -> None:
    ruleset = nft.vm_ruleset(
        "ws-a",
        "msks-tap",
        "172.31.0.1",
        "172.31.0.2",
        "eth0",
        policy=policy("interactive"),
        queue_num=1107,
    )
    egress = ruleset[
        ruleset.index("chain egress") : ruleset.index("chain ingress")
    ]
    # Established beats the gates; the allow matches beat the
    # reject match (an allow pin outranks a lingering reject — the
    # supersede rule); everything beats the queue and the final
    # drop.
    assert egress.index("ct state established,related accept") < egress.index(
        "@allows_any accept"
    )
    assert egress.index("@allows_any accept") < egress.index(
        "@allows_port accept"
    )
    assert egress.index("@allows_port accept") < egress.index("@rejects")
    assert egress.index("@rejects reject with tcp reset") < egress.index(
        "queue num"
    )
    assert egress.index("queue num 1107") < egress.index('oifname "eth0" drop')
    # Only NEW flows queue: an established flow's later packets
    # never re-enter consent (once per flow, not per cache window).
    assert "ct state new queue num 1107" in ruleset
    # No bypass flag: an unbound or full queue drops (fail-closed).
    assert "queue bypass" not in ruleset
    # The timeout-bearing sets exist.
    assert "type ipv4_addr; flags timeout;" in ruleset
    assert "type ipv4_addr . inet_service; flags timeout;" in ruleset


async def test_flow_elements_round_trip(tools) -> None:
    settings, log = tools
    await nft.allow_element(settings, "ws-el", "10.1.2.3", None, 300)
    await nft.allow_element(settings, "ws-el", "10.1.2.3", 443, 90)
    await nft.reject_element(settings, "ws-el", "10.1.2.3", 443, 10)
    await nft.clear_elements(settings, "ws-el", "10.1.2.3", 443)
    lines = log_lines(log)
    assert (
        f"add element inet {table_name('ws-el')} allows_any "
        "{ 10.1.2.3 timeout 300s }" in lines
    )
    assert (
        f"add element inet {table_name('ws-el')} allows_port "
        "{ 10.1.2.3 . 443 timeout 90s }" in lines
    )
    assert (
        f"add element inet {table_name('ws-el')} rejects "
        "{ 10.1.2.3 . 443 timeout 10s }" in lines
    )
    assert (
        f"delete element inet {table_name('ws-el')} allows_any "
        "{ 10.1.2.3 }" in lines
    )
    assert (
        f"delete element inet {table_name('ws-el')} allows_port "
        "{ 10.1.2.3 . 443 }" in lines
    )


async def test_clear_elements_tolerates_absence(tools, monkeypatch) -> None:
    settings, _log = tools
    monkeypatch.setenv(NFT_FAIL_AT, "delete element")
    monkeypatch.setenv(NFT_STDERR, "netlink: Error: No such file or directory")
    await nft.clear_elements(settings, "ws-el", "10.1.2.3", None)


async def test_install_vm_passes_the_policy_shape(tools) -> None:
    settings, log = tools
    await nft.install_vm(
        settings,
        "ws-gated",
        "msks-tap",
        "172.31.0.1",
        "172.31.0.2",
        policy=policy("interactive"),
        queue_num=4242,
    )
    applied = log.with_name(log.name + ".stdin").read_text()
    assert "queue num 4242" in applied
    assert "allows_any" in applied


async def test_table_exists_tolerates_a_missing_tool(tmp_path) -> None:
    """The probe reports no table when the tool is absent, so the
    apply below is the call that names the missing binary."""
    settings = Settings(net=NetSettings(nft_tool=str(tmp_path / "absent")))
    assert await nft.table_exists(settings, "ws-a") is False


# --- consent elements across a swap (#260 review) ---------------------------


def json_set(name: str, elems: list) -> bytes:
    import json as json_mod

    return json_mod.dumps(
        {"nftables": [{"set": {"name": name, "elem": elems}}]}
    ).encode()


def test_element_scopes_reads_both_set_kinds() -> None:
    """The real `nft -j` shapes: concatenations arrive as ``concat``
    objects with ``expires`` counting down — ``timeout`` is the
    constant the element was added with, and reading it would renew
    every verdict on each swap. A bare list renders the same; an
    unrecognized object is skipped (fail-closed)."""
    payload = json_set(
        "allows_port",
        [
            {
                "elem": {
                    "val": {"concat": ["10.1.2.3", 443]},
                    "timeout": 300,
                    "expires": 89,
                }
            },
            # A bare list (the defensive shape) falls back to
            # ``timeout`` when ``expires`` is absent.
            {"elem": {"val": ["10.3.4.5", 853], "timeout": 12}},
            {"elem": {"val": "10.9.9.9"}},
            {"elem": {"val": {"weird": 1}}},
        ],
    )
    assert nft.element_scopes(payload) == [
        ("10.1.2.3 . 443", 89),
        ("10.3.4.5 . 853", 12),
        ("10.9.9.9", None),
    ]


def test_element_pairs_read_permanent_elements() -> None:
    """Permanent elements (added without a timeout) dump as bare
    values — a scalar plain, a concatenation still as a ``concat``
    object with NO wrapper (#260 review, round 5 re-probed the
    shapes; round 4's fixture certified one nft never emits)."""
    payload = json_set(
        "allows_any", ["10.9.9.9", {"concat": ["10.7.7.7", 53]}]
    )
    assert nft.element_scopes(payload) == [
        ("10.9.9.9", None),
        ("10.7.7.7 . 53", None),
    ]


def test_element_scopes_tolerates_garbage() -> None:
    assert nft.element_scopes(b"not json") == []
    assert nft.element_scopes(b"{}") == []
    assert nft.element_scopes(json_set("x", [{"elem": {"timeout": 5}}])) == []
    # A non-list elem block, and bare non-string items: skipped,
    # never raised (#260 review, round 4).
    assert (
        nft.element_scopes(
            json.dumps({"nftables": [{"set": {"elem": {"val": 1}}}]}).encode()
        )
        == []
    )
    assert nft.element_scopes(json_set("x", [7])) == []


def test_element_statements_render_the_restore_file() -> None:
    body = nft.element_statements(
        "msks-e-x",
        {
            "allows_any": [("10.1.2.3", 45)],
            "rejects": [("10.2.3.4 . 25", None)],
            "allows_port": [],
        },
    )
    assert (
        body
        == "add element inet msks-e-x allows_any { 10.1.2.3 timeout 45s }\n"
        "add element inet msks-e-x rejects { 10.2.3.4 . 25 }\n"
    )


async def test_dump_reads_the_live_sets(tools) -> None:
    settings, log = tools
    dumped = await nft.dump_consent_elements(settings, "ws-a")
    assert dumped == {}  # the stub answers nothing for list set
    assert [line.split()[5] for line in log_lines(log)] == [
        "allows_any",
        "allows_port",
        "rejects",
        "rejects_flow",
    ]


def test_rejects_flow_ships_with_the_queue() -> None:
    """#304: the per-flow reject set and its match ride only the
    interactive posture — a name verdict on a shared address
    refuses just its own connection."""
    from msks.spec.egress import EgressPolicy

    interactive = nft.vm_ruleset(
        "ws-a",
        "msks-tap",
        "172.31.0.1",
        "172.31.0.2",
        "eth0",
        policy=EgressPolicy("ws-a", "interactive", ()),
        queue_num=1107,
    )
    assert "set rejects_flow" in interactive
    assert (
        "ip daddr . tcp sport . tcp dport @rejects_flow "
        "reject with tcp reset" in interactive
    )
    static = nft.vm_ruleset(
        "ws-a",
        "msks-tap",
        "172.31.0.1",
        "172.31.0.2",
        "eth0",
        policy=EgressPolicy("ws-a", "static", ()),
    )
    assert "rejects_flow" not in static


async def test_reject_flow_element_pins_one_connection(tools) -> None:
    """The per-flow RST element: address . source port . destination
    port with the verdict's timeout."""
    settings, log = tools
    await nft.reject_flow_element(settings, "ws-a", "10.1.2.3", 40000, 443, 5)
    line = log_lines(log)[0]
    assert line.split()[4] == "rejects_flow"
    assert "10.1.2.3 . 40000 . 443 timeout 5s" in line


async def test_clear_ip_elements_destroys_only_that_address(
    tools, monkeypatch
) -> None:
    """The co-residency retraction (#304): the address's elements
    die across every consent set — the all-ports allow directly,
    the port-keyed sets by listing — and another address's
    elements stay."""
    settings, log = tools

    async def fake_json(settings, args):
        if args[5] == "allows_port":
            return json_set(
                "allows_port",
                [
                    {
                        "elem": {
                            "val": {"concat": ["10.1.2.3", 443]},
                            "timeout": 60,
                        }
                    },
                    {
                        "elem": {
                            "val": {"concat": ["10.9.9.9", 80]},
                            "timeout": 60,
                        }
                    },
                ],
            )
        if args[5] == "rejects_flow":
            return json_set(
                "rejects_flow",
                [
                    {
                        "elem": {
                            "val": {"concat": ["10.1.2.3", 40000, 443]},
                            "timeout": 60,
                        }
                    }
                ],
            )
        return None

    monkeypatch.setattr(nft, "nft_json", fake_json)
    await nft.clear_ip_elements(settings, "ws-a", "10.1.2.3")
    lines = log_lines(log)
    assert any(
        "delete element" in line and "allows_any { 10.1.2.3 }" in line
        for line in lines
    )
    cleared = [line for line in lines if "delete element" in line]
    assert any(
        "allows_port" in line and "10.1.2.3" in line for line in cleared
    )
    assert any("rejects_flow" in line for line in cleared)
    assert not any("10.9.9.9" in line for line in cleared)


async def test_flush_set_empties_one_set(tools) -> None:
    """Revocation's per-flow RST clear: one wholesale flush."""
    settings, log = tools
    await nft.flush_set(settings, "ws-a", "rejects_flow")
    line = log_lines(log)[0]
    assert line.split()[:5] == [
        "flush",
        "set",
        "inet",
        table_name("ws-a"),
        "rejects_flow",
    ]


async def test_dump_reads_a_real_listing(tools, monkeypatch) -> None:
    """The dump path end to end against a JSON listing: the elements
    parse into the snapshot restore consumes."""
    settings, _log = tools

    async def fake_json(settings, args):
        # The JSON flag is load-bearing: without it nft answers in
        # its human format and the parse silently empties (#260
        # review, round 4).
        assert args[:5] == ["-j", "list", "set", "inet", table_name("ws-a")]
        if args[5] == "allows_any":
            return json_set(
                "allows_any", [{"elem": {"val": "10.1.2.3", "timeout": 60}}]
            )
        if args[5] == "allows_port":
            # A set that exists but holds nothing: the dump skips it.
            return json_set("allows_port", [])
        return None  # the third set is absent

    monkeypatch.setattr(nft, "nft_json", fake_json)
    assert await nft.dump_consent_elements(settings, "ws-a") == {
        "allows_any": [("10.1.2.3", 60)]
    }


async def test_dump_tolerates_a_missing_tool(tmp_path) -> None:
    settings = Settings(net=NetSettings(nft_tool=str(tmp_path / "absent")))
    assert await nft.dump_consent_elements(settings, "ws-a") == {}


def test_posture_sets_name_the_sets_each_mode_carries() -> None:
    """The mode switch's carry filter (#280): both gated postures
    pin allows, only interactive keeps the reject machinery, and
    allow carries nothing."""
    from msks.net.nft import CONSENT_SETS, posture_sets
    from msks.spec.egress import EgressPolicy

    assert posture_sets(EgressPolicy("w", "allow", ())) == ()
    assert posture_sets(EgressPolicy("w", "static", ())) == (
        "allows_any",
        "allows_port",
    )
    assert posture_sets(EgressPolicy("w", "interactive", ())) == CONSENT_SETS


def test_the_tap_admits_no_direct_443_and_the_redirect_owns_it() -> None:
    from msks.spec.egress import EgressPolicy

    """The probe service's containment, pinned (#424 review): the
    input chain admits no tcp/443 from the tap in any posture — a
    guest cannot dial the service directly, armed or not — and the
    armed prerouting redirect claims every guest TCP 80/443 flow,
    which is the only path to the service."""
    for policy in (
        EgressPolicy("ws-x", "allow", ()),
        EgressPolicy("ws-x", "static", ()),
        EgressPolicy("ws-x", "interactive", ()),
    ):
        ruleset = nft.vm_ruleset(
            "ws-x",
            "msks-tap",
            "172.31.0.1",
            "172.31.0.2",
            "eth0",
            policy=policy,
        )
        assert "dport 443 accept" not in ruleset
    armed = nft.vm_ruleset(
        "ws-x",
        "msks-tap",
        "172.31.0.1",
        "172.31.0.2",
        "eth0",
        policy=EgressPolicy("ws-x", "allow", ()),
        interceptor_port=8643,
    )
    assert "tcp dport { 80, 443 } redirect to :8643" in armed
    # The armed input widen names the interceptor's port alone.
    assert "tcp dport 8643 accept" in armed
