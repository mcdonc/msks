"""The nftables rulesets behind guest egress (#52, #69).

Tables:

- ``msks-egress`` — the shared base, installed once at daemon start:
  a postrouting NAT chain masquerading everything leaving the
  configured uplink, so guest traffic appears as host traffic.
- ``msks-e-<digest>`` — one per egress workspace: the forward hook
  that gates that workspace's traffic and the input hook that pins
  what the guest may reach on the host. The chain shape
  follows the workspace's egress mode (#69):

  - ``allow`` — the #52 posture plus the DNS lockout: established
    traffic and new flows toward the uplink pass; ports 53/853
    toward anywhere but this daemon's resolver drop, so the naming
    layer cannot be routed around.
  - ``static`` — established passes, the allowlist's address specs
    accept, everything else new drops. Off-list *names* never
    resolve (the resolver NXDOMAINs them); off-list addresses never
    forward.
  - ``interactive`` — established passes, the address specs accept,
    then the consent sets (rejected destination ports get a TCP
    RST; allowed destinations pass), then every NEW flow queues to
    this workspace's own NFQUEUE number for a verdict, and the
    default is drop.

Each per-VM table hooks ``forward`` and ``input`` on its own, so
teardown is a whole-table delete — no handle bookkeeping, no
jump-rule residue. Install converges by deleting any previous table
of the same name first (absence tolerated), then adding the fresh
one.

Fail-closed by construction (#69): the queue rule carries no
``bypass`` flag, so a queue with no listener (msksd down, the
consumer not yet bound) and a full queue both *drop* — the opposite
default of klangk's sidecar startup window, documented in
docs/networking.md.
"""

import asyncio
import json
import logging
import os
import tempfile
from pathlib import Path

from ..spec.egress import EgressPolicy, IpSpec
from ..spec.failures import MicrovmError
from .alloc import table_name

logger = logging.getLogger(__name__)

BASE_TABLE = "msks-egress"

# nft's error text for a missing table or set element on delete —
# tolerated (idempotent deletes).
ABSENT_TABLE = b"No such file or directory"

# The ports the naming layer owns: plain DNS and DNS-over-TLS. The
# guest's only path to them is this daemon's resolver on the tap;
# everything else to these ports drops before any allow.
DNS_PORTS = "{ 53, 853 }"

# One queue per workspace, numbered from its pool slice: a queue
# number is 16 bits, so the pool must leave room above the base.
QUEUE_MAX = 65535


def base_ruleset(uplink: str, llm: tuple[str, int] | None = None) -> str:
    """The shared NAT table — masquerade out the host uplink — and,
    when the daemon serves an LLM model list, the proxy's
    loopback guard (#483).

    The guard answers the one path neither the device pin nor the
    per-VM tables cover: a host process connecting to a tap
    address travels the loopback route, and the kernel's weak-host
    delivery hands it to the listener even through a socket pinned
    to its tap (``SO_BINDTODEVICE`` filters ingress interfaces —
    loopback matches the local route, not the arriving device the
    pin names). One static rule closes it for every tap at once:
    loopback traffic to the tap pool's proxy port drops. Guest
    traffic arrives on its tap, so the rule never touches it, and
    the per-VM input chain — whose final drop is keyed to its own
    tap — was never in a position to drop ``lo`` traffic at all.
    The guard rides the daemon-lifetime table the manager applies
    once per run, beside the masquerade."""
    guard = ""
    if llm is not None:
        pool, port = llm
        guard = (
            "  chain llm_loopback_guard {\n"
            "    type filter hook input priority filter; policy accept;\n"
            f'    iifname "lo" ip daddr {pool} tcp dport {port} drop\n'
            "  }\n"
        )
    return (
        f"table inet {BASE_TABLE} {{\n"
        "  chain nat_out {\n"
        "    type nat hook postrouting priority srcnat; policy accept;\n"
        f'    oifname "{uplink}" masquerade\n'
        "  }\n"
        f"{guard}"
        "}\n"
    )


def dns_lockout_rules(tap: str) -> str:
    """The naming-layer lockout: ports 53/853 toward anywhere but
    this daemon's own resolver (which the guest reaches through the
    input chain, not forward) drop, in both TCP and UDP."""
    return (
        f'    iifname "{tap}" tcp dport {DNS_PORTS} drop\n'
        f'    iifname "{tap}" udp dport {DNS_PORTS} drop\n'
    )


def ip_spec_rules(tap: str, specs: tuple[IpSpec, ...]) -> str:
    """One accept per address spec (CIDR or literal), port-scoped
    when the spec is. Static infra given by address never prompts
    and never queues."""
    lines = []
    for spec in specs:
        port = f" tcp dport {spec.port}" if spec.port is not None else ""
        lines.append(
            f'    iifname "{tap}" ip daddr {spec.network}{port} accept\n'
        )
    return "".join(lines)


def consent_sets(policy: EgressPolicy) -> str:
    """The per-VM consent sets (gated modes): all-ports allows and
    port-scoped allows — a static workspace's allowlisted names pin
    their resolved addresses into the same sets an interactive
    verdict does, so both modes share one enforcement shape. The
    rejects sets are deny-verdict machinery and ship only with the
    queue: ``rejects`` answers a destination port, and
    ``rejects_flow`` (address . source port . destination port)
    answers one connection of a NAME verdict on a shared address
    — a co-resident's connection must not inherit its neighbor's
    refusal (#304). Each element carries its own kernel-side
    timeout — verdict durations are enforced by the kernel, not
    a userspace sweeper."""
    if not policy.gated:
        return ""
    sets = (
        "  set allows_any {\n"
        "    type ipv4_addr; flags timeout;\n"
        "  }\n"
        "  set allows_port {\n"
        "    type ipv4_addr . inet_service; flags timeout;\n"
        "  }\n"
    )
    if policy.interactive:
        sets += (
            "  set rejects {\n"
            "    type ipv4_addr . inet_service; flags timeout;\n"
            "  }\n"
            "  set rejects_flow {\n"
            "    type ipv4_addr . inet_service . inet_service; "
            "flags timeout;\n"
            "  }\n"
        )
    return sets


def allow_matches(tap: str, policy: EgressPolicy) -> str:
    """The allow-set matches (gated modes): a destination pinned
    by the resolver's allowlist learn or a verdict's enforcement
    passes here — both static and interactive pin into the same
    sets, so both modes must match them."""
    if not policy.gated:
        return ""
    return (
        f'    iifname "{tap}" ip daddr @allows_any accept\n'
        f'    iifname "{tap}" ip daddr . tcp dport @allows_port accept\n'
    )


def queue_gate(tap: str, guest_ip: str, queue_num: int | None) -> str:
    """The deny-match and hold queue (interactive only): rejected
    destination ports answer a SYN with a TCP RST (a dropped SYN
    alone leaves connect() hanging on the kernel's retransmit
    timer — the RST is the fast refusal) — the per-flow set
    first, so a name verdict on a shared address refuses only its
    own connection (#304) — and everything else NEW queues for a
    verdict — the queue match carries ``ct state new``, so an
    established flow's later packets never re-enter consent (a
    ``once`` verdict guards the connection it released for the
    connection's whole life, not the cache window). The queue
    carries no ``bypass``: an unbound or full queue drops
    (fail-closed)."""
    if queue_num is None:
        return ""
    return (
        f'    iifname "{tap}" ip daddr . tcp sport . tcp dport '
        "@rejects_flow reject with tcp reset\n"
        f'    iifname "{tap}" ip daddr . tcp dport @rejects '
        "reject with tcp reset\n"
        f'    iifname "{tap}" ip saddr {guest_ip} ct state new '
        f"queue num {queue_num}\n"
    )


# The ports the interceptor owns while armed (#199): the guest's
# web egress redirects to the per-tap listener, and QUIC dies so
# nothing routes around the TCP-only redirect.
WEB_PORTS = "{ 80, 443 }"
QUIC_PORT = "443"


def intercept_prerouting(tap: str, port: int) -> str:
    """The armed interceptor's NAT half (#199): every TCP flow the
    guest sends to ports 80/443 redirects to the per-tap listener —
    the destination address becomes the tap's own address, which is
    where that listener binds."""
    return (
        "  chain intercept {\n"
        "    type nat hook prerouting priority dstnat; policy accept;\n"
        f'    iifname "{tap}" tcp dport {WEB_PORTS} redirect to :{port}\n'
        "  }\n"
    )


def intercept_forward_drop(tap: str) -> str:
    """QUIC stays dead while armed (#199): UDP 443 toward the uplink
    drops, so the guest's browser falls back to the TCP flow the
    redirect owns."""
    return f'    iifname "{tap}" udp dport {QUIC_PORT} drop\n'


def intercept_input_accept(
    tap: str, guest_ip: str, tap_ip: str, port: int
) -> str:
    """The widened input rule (#199): a redirected flow's destination
    is the tap address, so the interceptor's port on it must accept
    — pinned to this guest's source and this tap's address."""
    return (
        f'    iifname "{tap}" ip saddr {guest_ip} ip daddr {tap_ip} '
        f"tcp dport {port} accept\n"
    )


def llm_admission(tap: str, guest_ip: str, tap_ip: str, port: int) -> str:
    """The LLM proxy's input admission (#259): the proxy port,
    pinned to this tap's address and this guest's source, TCP only
    — the same scoping the resolver rule carries."""
    return (
        f'    iifname "{tap}" ip saddr {guest_ip} ip daddr {tap_ip} '
        f"tcp dport {port} accept\n"
    )


def armed_rules(
    tap: str, guest_ip: str, tap_ip: str, port: int | None
) -> tuple[str, str, str]:
    """The interceptor's three rule pieces when armed — prerouting
    chain, forward line, input line — or three empty strings when
    not; ``vm_ruleset`` splices them in (#199)."""
    if port is None:
        return "", "", ""
    return (
        intercept_prerouting(tap, port),
        intercept_forward_drop(tap),
        intercept_input_accept(tap, guest_ip, tap_ip, port),
    )


def proxy_admissions(
    tap: str, guest_ip: str, tap_ip: str, ports: list[int]
) -> str:
    """The remote proxies' input admissions (#807): one accept
    line per listen port, each pinned to this tap's address and
    this guest's source — the same scoping the LLM proxy's rule
    carries, so a remote proxy's port on the tap answers this
    workspace's connections and nothing else."""
    return "".join(
        f'    iifname "{tap}" ip saddr {guest_ip} ip daddr {tap_ip} '
        f"tcp dport {port} accept\n"
        for port in ports
    )


def established_accept(tap: str, policy: EgressPolicy) -> str:
    """The outbound established accept (gated modes): a flow that
    passed the gates once (its SYN carried a verdict, or it hit a
    pin) keeps flowing for the connection's life — consent is once
    per flow, and the queue match's ``ct state new`` sends only new
    flows to it."""
    if not policy.gated:
        return ""
    return f'    iifname "{tap}" ct state established,related accept\n'


def vm_ruleset(
    workspace_id: str,
    tap: str,
    guest_ip: str,
    tap_ip: str,
    uplink: str,
    policy: EgressPolicy | None = None,
    queue_num: int | None = None,
    interceptor_port: int | None = None,
    llm_port: int | None = None,
    proxy_ports: list[int] | None = None,
) -> str:
    """One workspace's enforcement tables.

    Two hooked chains, scoped to this workspace's tap:

    - ``egress`` (forward): the mode-shaped gate above; whatever the
      mode, traffic not sourced as this guest drops, replies to
      connections the guest established return, and everything else
      toward the tap (inbound that nothing inside asked for) drops —
      which is also what blocks guest-to-guest hops across taps.
    - ``ingress`` (input): the guest may reach a fixed set of
      ports on the host through this tap — DHCP (67), the resolver
      (53), the LLM proxy port when one is configured (#259), the
      interceptor's listener while armed (#199), and the workspace's
      remote proxy ports (#807) — and
      the replies to connections the host itself
      opened into the guest (the forward endpoint's dial, #109)
      return on their conntrack state. Everything else from the tap
      drops before the host's own wildcard-bound services (the
      API among them): a guest-initiated connection arrives state
      NEW and does not match the established rule.

    With ``interceptor_port`` set (#199) the workspace is armed: a
    prerouting chain redirects the guest's TCP 80/443 to the
    per-tap interceptor listener, the input chain widens to that
    listener's port, and the forward chain drops the guest's QUIC
    so nothing routes around the redirect.
    """
    mode = policy or EgressPolicy(workspace_id, "allow", ())
    gated = mode.gated
    final = "drop" if gated else "accept"
    prerouting, quic_drop, input_widen = armed_rules(
        tap, guest_ip, tap_ip, interceptor_port
    )
    # The LLM proxy's admission (#259): present only when a listener
    # binds — the caller passes the port under the same condition.
    llm_rules = (
        llm_admission(tap, guest_ip, tap_ip, llm_port)
        if llm_port is not None
        else ""
    )
    # The remote proxies' admissions (#807): present only for the
    # ports the caller's set carries — the caller passes the
    # ports whose listeners are up, so the rule and the service
    # agree.
    proxy_rules = proxy_admissions(tap, guest_ip, tap_ip, proxy_ports or [])
    return (
        f"table inet {table_name(workspace_id)} {{\n"
        f"{consent_sets(mode)}"
        f"{prerouting}"
        "  chain egress {\n"
        "    type filter hook forward priority filter; policy accept;\n"
        f'    oifname "{tap}" ct state established,related accept\n'
        f"{dns_lockout_rules(tap)}"
        f"{quic_drop}"
        f"{established_accept(tap, mode)}"
        f"{ip_spec_rules(tap, mode.ip_specs)}"
        f"{allow_matches(tap, mode)}"
        f"{queue_gate(tap, guest_ip, queue_num)}"
        f'    iifname "{tap}" ip saddr {guest_ip} '
        f'oifname "{uplink}" {final}\n'
        f'    oifname "{tap}" drop\n'
        f'    iifname "{tap}" drop\n'
        "  }\n"
        "  chain ingress {\n"
        "    type filter hook input priority filter; policy accept;\n"
        # DHCP speaks broadcast (discover to 255.255.255.255), so
        # port 67 from the tap is accepted without a daddr match; the
        # resolver rule stays unicast to the tap address and pinned to
        # the guest's source (the forwarder checks per datagram, the
        # kernel rule is free defense-in-depth). The resolver speaks
        # UDP only — TCP/53 has no listener, so the chain does not
        # accept it.
        f'    iifname "{tap}" udp dport 67 accept\n'
        f'    iifname "{tap}" ip saddr {guest_ip} ip daddr {tap_ip} '
        f"udp dport 53 accept\n"
        f"{llm_rules}"
        f"{proxy_rules}"
        # The forward's dial is host-originated: its replies —
        # and only those, per conntrack — come home here (#109).
        f'    iifname "{tap}" ip saddr {guest_ip} '
        f"ct state established,related accept\n"
        # The interceptor's listener (#199) — present only while
        # armed, ahead of the tap's final drop.
        f"{input_widen}"
        f'    iifname "{tap}" drop\n'
        "  }\n"
        "}\n"
    )


def timeout_text(ttl_s: float) -> str:
    """An nft element timeout in whole seconds."""
    return f"{max(1, int(round(ttl_s)))}s"


async def allow_element(
    settings,
    workspace_id: str,
    ip: str,
    port: int | None,
    ttl_s: float,
) -> None:
    """Pin one destination IP (optionally port-scoped) as allowed
    for ``ttl_s``; the kernel expires it."""
    table = table_name(workspace_id)
    target = "allows_any" if port is None else "allows_port"
    scope = ip if port is None else f"{ip} . {port}"
    await nft_run(
        settings,
        [
            "add",
            "element",
            "inet",
            table,
            target,
            f"{{ {scope} timeout {timeout_text(ttl_s)} }}",
        ],
        what=f"nft allow {ip}:{port or '*'} for {workspace_id}",
    )


async def reject_element(
    settings, workspace_id: str, ip: str, port: int, ttl_s: float
) -> None:
    """Answer SYNs to one destination port with a TCP RST for
    ``ttl_s`` — the fast refusal a dropped SYN cannot give."""
    table = table_name(workspace_id)
    await nft_run(
        settings,
        [
            "add",
            "element",
            "inet",
            table,
            "rejects",
            f"{{ {ip} . {port} timeout {timeout_text(ttl_s)} }}",
        ],
        what=f"nft reject {ip}:{port} for {workspace_id}",
    )


async def reject_flow_element(
    settings,
    workspace_id: str,
    ip: str,
    sport: int,
    port: int,
    ttl_s: float,
) -> None:
    """Answer ONE connection's SYNs (its source port) to a
    destination port with a TCP RST for ``ttl_s`` — the per-flow
    refusal a name verdict on a shared address pins, so the
    co-resident's connections never see it (#304)."""
    table = table_name(workspace_id)
    await nft_run(
        settings,
        [
            "add",
            "element",
            "inet",
            table,
            "rejects_flow",
            f"{{ {ip} . {sport} . {port} timeout {timeout_text(ttl_s)} }}",
        ],
        what=f"nft reject flow {ip}:{sport}:{port} for {workspace_id}",
    )


async def clear_elements(
    settings, workspace_id: str, ip: str, port: int | None
) -> None:
    """Drop every consent element for one destination (revocation);
    an already-expired element is success. A port-scoped verdict
    clears its port sets; an all-ports verdict clears the
    all-ports allow (any stray port-scoped elements self-expire —
    the table dies with the workspace stop regardless)."""
    table = table_name(workspace_id)
    targets = [("allows_any", ip)]
    if port is not None:
        targets.append(("allows_port", f"{ip} . {port}"))
        targets.append(("rejects", f"{ip} . {port}"))
    for target, scope in targets:
        await nft_run(
            settings,
            [
                "delete",
                "element",
                "inet",
                table,
                target,
                f"{{ {scope} }}",
            ],
            what=f"nft clear {target} {scope} for {workspace_id}",
            absent_ok=True,
        )


async def clear_ip_elements(settings, workspace_id: str, ip: str) -> None:
    """Drop every consent element naming one address — the
    co-residency retraction (#304): a second name just resolved to
    the address, so the verdict pins and learned allows it
    carries (keyed by address alone) now cover a name they were
    never given for. Port-keyed sets are listed and destroyed per
    element; an address with no elements is a no-op."""
    table = table_name(workspace_id)
    await nft_run(
        settings,
        ["delete", "element", "inet", table, "allows_any", f"{{ {ip} }}"],
        what=f"nft clear allows_any {ip} for {workspace_id}",
        absent_ok=True,
    )
    for name in ("allows_port", "rejects", "rejects_flow"):
        await clear_listed_elements(settings, workspace_id, name, ip)


async def clear_listed_elements(
    settings, workspace_id: str, name: str, ip: str
) -> None:
    """Destroy one port-keyed set's elements naming ``ip``, found by
    listing (an element's whole key is needed to destroy it). A
    set that cannot be listed (absent, or the invocation failed)
    holds nothing to destroy — the fail-open direction, bounded by
    the elements' own timeouts."""
    table = table_name(workspace_id)
    payload = await nft_json(
        settings, ["-j", "list", "set", "inet", table, name]
    )
    if payload is None:
        logger.debug("nft: %s listing failed in the retraction", name)
        return
    for scope, _seconds in element_scopes(payload):
        if scope != ip and not scope.startswith(f"{ip} . "):
            continue
        await nft_run(
            settings,
            ["delete", "element", "inet", table, name, f"{{ {scope} }}"],
            what=f"nft clear {name} {scope} for {workspace_id}",
            absent_ok=True,
        )


async def flush_set(settings, workspace_id: str, name: str) -> None:
    """Empty one consent set wholesale (revocation's per-flow RST
    clear): the elements cannot be attributed to a name, and a
    dropped one re-pins on the flow's next retransmit through the
    session gate — self-healing, so the flush is safe."""
    await nft_run(
        settings,
        ["flush", "set", "inet", table_name(workspace_id), name],
        what=f"nft flush {name} for {workspace_id}",
        absent_ok=True,
    )


def base_guard_shape(settings) -> tuple[str, int] | None:
    """The loopback guard's shape in the live settings (#483): the
    tap pool and proxy port when a model list is configured, None
    when it is not. The manager compares this against the shape its
    running ruleset carries — the shape, not the stamp-time
    settings, says whether an attach re-applies the base table (a
    SIGHUP that added ``llm_models`` must not leave a listener
    bound behind a guard-less table).

    A re-apply merges into the running table: a guard for a retired
    shape lingers as a dead rule on a port no listener binds, and
    cannot refuse anything the current shape serves."""
    if not settings.llm.models:
        return None
    return (str(settings.net.pool), settings.llm.port)


async def apply_base(settings) -> None:
    """Install the shared NAT table, replacing any prior one whole.

    Runs once at manager start and again from the manager's attach
    path whenever the loopback guard's shape drifted from the live
    settings (a SIGHUP that configured a model list — see the
    manager's ensure_base_guard). A re-apply replaces the table in
    one delete-and-add transaction — the same shape the per-VM
    install uses — so a daemon restart leaves one masquerade rule
    and one guard instead of merging a second copy of each (#1278;
    the observed duplicate after a unit restart), and a retired
    shape's guard leaves with the table instead of lingering as a
    dead rule. The proxy's loopback guard rides with it when a
    model list is configured (#483); an unconfigured daemon serves
    no proxy, so the guard names no port."""
    prior = b""
    if await table_exists(settings, BASE_TABLE):
        prior = f"delete table inet {BASE_TABLE}\n".encode()
    await nft_run(
        settings,
        input_text=(
            prior
            + base_ruleset(
                settings.net.uplink, base_guard_shape(settings)
            ).encode()
        ),
        what="nft base ruleset apply",
    )


# The consent sets a whole-table swap must carry across itself
# (#260 review): their kernel-side elements — verdict pins and
# resolver-learned allows with their remaining timeouts — die with
# the table otherwise, and a static workspace's learned egress
# would drop until its DNS cache expired.
CONSENT_SETS = ("allows_any", "allows_port", "rejects", "rejects_flow")


def posture_sets(policy: EgressPolicy) -> tuple[str, ...]:
    """The consent set names a posture's table carries — the mode
    switch's carry filter (#280): both gated postures pin allows,
    only interactive keeps the reject machinery. A carried element
    naming a set the fresh table does not define fails the whole
    swap transaction."""
    if not policy.gated:
        return ()
    if policy.interactive:
        return CONSENT_SETS
    return ("allows_any", "allows_port")


def element_scopes(payload: bytes) -> list[tuple[str, int | None]]:
    """One set's ``-j list set`` output as ``(scope, seconds)``
    pairs — scope is the element's value (an address, or ``addr .
    port`` for the concatenated sets), seconds its remaining
    timeout. Anything unparseable yields [] (the swap proceeds
    without that set's elements — the fail-closed direction)."""
    try:
        entries = json.loads(payload)["nftables"]
    except ValueError, KeyError, TypeError:
        return []
    found: list[tuple[str, int | None]] = []
    for entry in entries:
        found.extend(element_pairs(entry))
    return found


def element_pairs(entry: dict) -> list[tuple[str, int | None]]:
    """One nftables JSON entry's elements, as pairs."""
    elems = (entry.get("set") or {}).get("elem")
    if not isinstance(elems, list):
        return []
    pairs = []
    for item in elems:
        pair = element_pair(item)
        if pair is not None:
            pairs.append(pair)
    return pairs


def timed_pair(item: dict) -> tuple[str, int | None] | None:
    """The timed wrapper's (``{"elem": {...}}``) pair."""
    data = item.get("elem") or {}
    scope = element_scope(data)
    if scope is None:
        return None
    return (scope, element_timeout(data))


def element_pair(item) -> tuple[str, int | None] | None:
    """One element as ``(scope, seconds)``, None when it has no
    value to render. A timed element dumps as an ``{"elem": {...}}``
    wrapper; a permanent one dumps as its bare value — a scalar
    plain, a concatenation still as a ``concat`` object (probed,
    1.1.6) — so both bare shapes render with no timeout and
    anything unrecognized is skipped (fail-closed)."""
    if isinstance(item, str):
        return (item, None)
    if not isinstance(item, dict):
        return None
    if "elem" in item:
        return timed_pair(item)
    scope = concat_scope(item)
    return None if scope is None else (scope, None)


def concat_scope(value: dict) -> str | None:
    """A ``concat`` object's rendered scope, None when malformed."""
    parts = value.get("concat")
    if not isinstance(parts, list):
        return None
    return " . ".join(str(part) for part in parts)


def element_scope(data: dict) -> str | None:
    """One element's rendered scope, as nft spells it: a plain
    value as itself, a concatenation (the address . port sets)
    joined with ``.`` — nft's JSON wraps those in a ``concat``
    object, which a bare ``str()`` would render as a Python dict
    and poison the restore file with. An unrecognized shape is
    None (skipped, fail-closed)."""
    value = data.get("val")
    if isinstance(value, dict):
        return concat_scope(value)
    if isinstance(value, list):
        return " . ".join(str(part) for part in value)
    if value is None:
        return None
    return str(value)


def element_timeout(data: dict) -> int | None:
    """One element's **remaining** seconds: ``expires`` is the
    countdown nft keeps per element, while ``timeout`` is the
    constant the element was added with — reading the latter would
    renew every verdict to its full window on each swap. Absent
    both, the element carries no timeout."""
    remaining = data.get("expires", data.get("timeout"))
    return None if remaining is None else int(remaining)


def element_text(scope: str, seconds: int | None) -> str:
    """One element's restore text: the scope with its remaining
    timeout when it has one."""
    if seconds is None:
        return scope
    return f"{scope} timeout {timeout_text(seconds)}"


def element_statements(
    table: str, dumped: dict[str, list[tuple[str, int | None]]]
) -> str:
    """The restore file's body: one ``add element`` per set, one
    transaction — the timeouts ride as they were read."""
    blocks = []
    for name, scopes in dumped.items():
        if not scopes:
            continue
        rendered = ", ".join(
            element_text(scope, seconds) for scope, seconds in scopes
        )
        blocks.append(f"add element inet {table} {name} {{ {rendered} }}\n")
    return "".join(blocks)


async def nft_json(settings, args: list[str]) -> bytes | None:
    """One ``nft -j`` invocation's stdout; None on any failure (an
    absent set is simply not dumped)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            settings.net.nft_tool,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return None
    out, _err = await proc.communicate()
    return out if proc.returncode == 0 else None


async def dump_consent_elements(
    settings, workspace_id: str
) -> dict[str, list[tuple[str, int | None]]]:
    """The live consent sets' elements, ready to restore after a
    whole-table swap."""
    table = table_name(workspace_id)
    dumped: dict[str, list[tuple[str, int | None]]] = {}
    for name in CONSENT_SETS:
        payload = await nft_json(
            settings, ["-j", "list", "set", "inet", table, name]
        )
        if payload:
            scopes = element_scopes(payload)
            if scopes:
                dumped[name] = scopes
    return dumped


async def table_exists(settings, table: str) -> bool:
    """Whether one named table is installed (the swap's probe)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            settings.net.nft_tool,
            "list",
            "table",
            "inet",
            table,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        # The tool's absence names itself on the apply below; the
        # probe treats it as "no table" so that error is the one
        # raised.
        return False
    await proc.wait()
    return proc.returncode == 0


async def install_vm(
    settings,
    workspace_id: str,
    tap: str,
    guest_ip: str,
    tap_ip: str,
    policy: EgressPolicy | None = None,
    queue_num: int | None = None,
    interceptor_port: int | None = None,
    proxy_ports: list[int] | None = None,
    elements: str = "",
) -> None:
    """Install one workspace's tables as **one nft transaction**
    when a previous table exists: the delete and the add ride the
    same ``-f`` invocation, so an armed↔disarmed swap never leaves
    a window where the table is absent — a guest SYN that slips
    between two runs would carry its sentinel past the redirect.
    A failed transaction aborts whole, leaving the previous table
    enforcing. The LLM proxy port is admitted only when a model
    list is configured — the same condition that binds a listener,
    so the rule and the service agree; the remote proxies' ports
    (#807) arrive as the caller's set, under the same agreement.

    ``elements`` (pre-rendered ``add element`` statements — the
    consent carry, #260 review) rides the same transaction: the
    fresh table's sets exist by the time the statements apply, so
    the swap and the element restore commit or abort together — an
    unparseable statement loses nothing, the previous table keeps
    its elements."""
    ruleset = vm_ruleset(
        workspace_id,
        tap,
        guest_ip,
        tap_ip,
        settings.net.uplink,
        policy=policy,
        queue_num=queue_num,
        interceptor_port=interceptor_port,
        proxy_ports=proxy_ports,
        llm_port=settings.llm.port if settings.llm.models else None,
    )
    prior = ""
    if await table_exists(settings, table_name(workspace_id)):
        prior = f"delete table inet {table_name(workspace_id)}\n"
    await nft_run(
        settings,
        input_text=(prior + ruleset + elements).encode(),
        what=f"nft ruleset apply for {workspace_id}",
    )


async def delete_vm_table(settings, workspace_id: str) -> None:
    """Drop one workspace's table; an absent table is success."""
    table = table_name(workspace_id)
    await nft_run(
        settings,
        ["delete", "table", "inet", table],
        what=f"nft table delete {table}",
        absent_ok=True,
    )


def ruleset_file(settings, text: bytes) -> Path:
    """One ruleset's private file under the state directory (#641):
    mode 0600 from the moment it exists (``mkstemp`` creates it
    so) and a unique name, so two applies the daemon runs
    concurrently never share a file. The caller removes it when
    its invocation ends; a write that cannot land removes it here
    and names itself."""
    settings.vmm.state_dir.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(
        prefix="nft-ruleset-", suffix=".nft", dir=settings.vmm.state_dir
    )
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(text)
    except OSError as exc:
        Path(name).unlink(missing_ok=True)
        raise MicrovmError(
            f"nft ruleset file write failed: {name}: {exc}"
        ) from exc
    return Path(name)


async def run_invocation(
    settings, argv: list[str], what: str, absent_ok: bool
) -> None:
    """One exec'd ``nft`` invocation; a failure becomes a named
    error, and an absent table answers success when ``absent_ok``."""
    try:
        proc = await asyncio.create_subprocess_exec(
            settings.net.nft_tool,
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise MicrovmError(
            f"{what}: tool not found: {settings.net.nft_tool}"
        ) from exc
    output, err = await proc.communicate(None)
    if proc.returncode == 0:
        return
    if absent_ok and ABSENT_TABLE in output + err:
        return
    detail = (output + err).decode(errors="replace").strip()[:400]
    raise MicrovmError(f"{what} failed ({proc.returncode}): {detail}")


async def nft_run(
    settings,
    args: list[str] | None = None,
    *,
    what: str,
    input_text: bytes | None = None,
    absent_ok: bool = False,
) -> None:
    """Run one ``nft`` invocation; a failure becomes a named error.

    ``input_text`` rides a private file under the state directory
    and the invocation names it by path (``nft -f <file>``): a
    regular file passes every nft release's input check, while a
    ruleset on stdin asks the host's nft to accept whatever file
    type fd 0 carries — nftables 1.0.9 refuses a socket with
    ``Not a regular file: "/dev/stdin"``, and a system without a
    ``/dev/stdin`` symlink cannot serve the placeholder at all
    (#641). The file is removed when the invocation ends, whatever
    its outcome. ``None`` leaves the invocation argv-driven alone.
    """
    argv = list(args or [])
    path: Path | None = None
    if input_text is not None:
        path = ruleset_file(settings, input_text)
        argv += ["-f", str(path)]
    try:
        await run_invocation(settings, argv, what, absent_ok)
    finally:
        if path is not None:
            path.unlink(missing_ok=True)
