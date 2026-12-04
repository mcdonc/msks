"""The per-VM NFQUEUE consumer (#69).

One consumer per interactive workspace, bound to that workspace's
own queue number (derived from its pool slice): the kernel hands
the first packet of every NEW flow to this loop, which holds it
(:meth:`msks.consent.ConsentEngine.hold`) until a verdict — allow,
deny, timeout — then applies it:

- allow → pin the destination in the per-VM ``allows`` set (the
  kernel expires it at the verdict's duration) and accept the SYN;
  conntrack carries the connection from there.
- deny → drop the SYN and pin a short REJECT (tcp-reset) element
  so the *retransmit* is answered with an RST — a dropped SYN alone
  leaves the guest's ``connect()`` hanging on the kernel's ~127 s
  retransmit timer, and the RST is what makes the refusal fast.
  (klangk's sidecar forged the RST itself through a raw socket; the
  daemon service user holds only CAP_NET_ADMIN and
  CAP_NET_BIND_SERVICE, so here the kernel forges it via the
  REJECT rule instead — same effect, no extra capability.)

Deferred verdicts: the callback never blocks — each held SYN is
retained and handed to a task, so distinct flows hold concurrently
and one slow decider cannot serialize another workspace's
verdicts. Retransmits of a held SYN drop (the in-flight set); of a
decided flow, they reuse the cached verdict (the verdict cache,
keyed by the connection tuple — which is what makes ``once``
per-connection: a new source port is a cache miss and re-prompts).

Name scoping on shared addresses (#304): a destination two live
names resolve to carries no address-keyed allow pin (the manager
skips it), and a deny on such a destination refuses only its own
connection — the RST element is keyed by the connection's source
port, so the co-resident's connections never see it.

The vendored ctypes binding (#542) loads the platform's
``libnetfilter_queue`` at import — the binding ships inside the
wheel, so nothing compiles at install time; a host without the
library (every non-Linux one) fails that load, and the guard
keeps such an install fail-closed at bind time as a named refusal
(the workspace boot refuses rather than running an unanswered
queue), never silently.
"""

import asyncio
import contextlib
import logging
import time

from ..spec.egress import ONCE_REJECT_S
from ..spec.failures import MicrovmError

logger = logging.getLogger(__name__)

# The verdict cache bound: a denied-flow flood accumulates entries
# (allowed flows get pinned in the kernel and stop queueing), so
# the cache clears wholesale past the bound (klangk's blunt cap).
VERDICT_CACHE_MAX = 4096

VERDICT_CACHE_TTL = 120.0

try:
    # allow-deferred-import — the guard is OSError, not
    # ImportError: nfqbind's loader raises it, and the checker's
    # exemption list names only the import errors.
    from .nfqbind import NetfilterQueue
except OSError:  # pragma: no cover — a host without
    # libnetfilter_queue (every non-Linux one); the guard keeps
    # that install fail-closed at bind time instead of crashing
    # import.
    NetfilterQueue = None


def ipv4_offsets(payload: bytes) -> tuple[int, int] | None:
    """(offset, ihl) of the IPv4 header, or None when the payload is
    not IPv4. NFQUEUE hands the loop L3 payloads; an Ethernet
    prefix (14 bytes) is sniffed the way klangk's sidecar did, in
    case a hook ever feeds L2."""
    off = ethernet_offset(payload)
    if not ipv4_header(payload, off):
        return None
    return off, (payload[off] & 0x0F) * 4


def ethernet_offset(payload: bytes) -> int:
    """14 when the payload carries an Ethernet header before the
    IPv4 packet (a hook that ever feeds L2), else 0."""
    if (
        len(payload) > 14
        and (payload[0] >> 4) != 4
        and (payload[14] >> 4) == 4
    ):
        return 14
    return 0


def ipv4_header(payload: bytes, off: int) -> bool:
    """Whether a well-formed IPv4 header starts at ``off``: the
    version nibble, a sane IHL, and the whole header in bounds."""
    if off + 20 > len(payload) or (payload[off] >> 4) != 4:
        return False
    ihl = (payload[off] & 0x0F) * 4
    return ihl >= 20 and off + ihl <= len(payload)


def parse_packet(
    payload: bytes,
) -> tuple[str, int, str, int, int] | None:
    """``(src_ip, src_port, dst_ip, dst_port, proto)`` of a queued
    packet, or None when unparseable (dropped — fail-closed). A
    non-TCP/UDP packet reports ports 0 (the portless verdict
    key)."""
    hdr = ipv4_offsets(payload)
    if hdr is None:
        return None
    off, ihl = hdr
    proto = payload[off + 9]
    src = ".".join(str(b) for b in payload[off + 12 : off + 16])
    dst = ".".join(str(b) for b in payload[off + 16 : off + 20])
    sport, dport = l4_ports(payload, off + ihl, proto)
    return src, sport, dst, dport, proto


def l4_ports(payload: bytes, l4: int, proto: int) -> tuple[int, int]:
    """The (source, destination) ports of a TCP/UDP payload, or
    (0, 0) for anything else (the portless verdict key)."""
    if proto not in (6, 17) or l4 + 4 > len(payload):
        return 0, 0
    sport = int.from_bytes(payload[l4 : l4 + 2], "big")
    dport = int.from_bytes(payload[l4 + 2 : l4 + 4], "big")
    return sport, dport


class FlowConsumer:
    """Drives one workspace's queue on the daemon's event loop."""

    def __init__(self, workspace_id: str, queue_num: int, net) -> None:
        self.workspace_id = workspace_id
        self.queue_num = queue_num
        self._net = net
        self._nfq = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # (src_port, dst_ip, dst_port) -> ("allow"|"deny", expire,
        # named): the named flag rides the cache so a retransmit's
        # re-pin keeps the connection's own scope (#304).
        self._verdicts: dict[
            tuple[int, str, int], tuple[str, float, bool]
        ] = {}
        self._inflight: set[tuple[int, str, int]] = set()
        self._tasks: set[asyncio.Task] = set()

    def start(self) -> None:
        """Bind the queue and drive it from the loop.

        Binding precedes the chain install that references the
        queue (the manager's order), so no packet ever lands in an
        unbound queue — the fail-closed gap stays closed."""
        if NetfilterQueue is None:
            raise MicrovmError(
                f"consent for {self.workspace_id}: the NFQUEUE "
                "binding's libnetfilter_queue did not load on this "
                "host (msksd doctor names the package); refusing to "
                "run an unanswered queue"
            )
        self._nfq = NetfilterQueue()
        self._nfq.bind(self.queue_num, self.on_packet)
        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(self._nfq.get_fd(), self.drain)

    def stop(self) -> None:
        """Unbind; queued packets the kernel still holds drop (a
        queue without a listener is a drop, not a pass)."""
        nfq = self._nfq
        self._nfq = None
        if nfq is None:
            return
        if self._loop is not None:
            self._loop.remove_reader(nfq.get_fd())
            self._loop = None
        nfq.unbind()
        for task in list(self._tasks):
            task.cancel()

    def drain(self) -> None:
        """Process pending queue messages (readability callback).

        The slot is empty only before ``start`` or after ``stop``
        clears it — the reader is gone by then, so only a
        hand-driven drain can meet the cleared slot, and it does
        nothing.
        """
        nfq = self._nfq
        if nfq is None:
            return
        try:
            nfq.run()
        except Exception:
            logger.exception("nfq: drain failed for queue %s", self.queue_num)

    # --- per-packet --------------------------------------------------------

    def on_packet(self, pkt) -> None:
        """Classify and route one queued packet — non-blocking.

        The entire body is guarded: netfilterqueue's C callback
        propagates Python exceptions into :meth:`drain`, whose
        catch-all used to swallow them — turning any bug here into a
        silent hang (the packet stays in the kernel queue unacted on,
        the SYN retransmit timer is the only escape).  A fail-closed
        drop and a logged traceback are strictly better.
        """
        try:
            self.route_packet(pkt)
        except Exception:
            logger.exception(
                "nfq: on_packet failed for queue %s; dropping",
                self.queue_num,
            )
            with contextlib.suppress(Exception):
                pkt.drop()

    def route_packet(self, pkt) -> None:
        """The classification and routing body that :meth:`on_packet`
        guards."""
        parsed = parse_packet(pkt.get_payload())
        if parsed is None:
            pkt.drop()  # unparseable: fail-closed
            return
        _src, sport, dst, dport, _proto = parsed
        flow = (sport, dst, dport)
        now = time.time()
        cached = self.cached_verdict(flow, now)
        if cached is not None:
            self.apply_cached(pkt, cached, flow)
            return
        if flow in self._inflight:
            # A retransmit of a SYN still being held: the in-flight
            # task owns it; a second hold per retransmit would pile
            # up duplicates. Drop — the verdict's retransmit hits
            # the cache.
            pkt.drop()
            return
        if self.session_gate(pkt, flow, dst, dport, now):
            return
        pkt.retain()
        self._inflight.add(flow)
        self.spawn(self.decide(pkt, flow, dst, dport))

    def cached_verdict(
        self, flow: tuple[int, str, int], now: float
    ) -> tuple[str, float, bool] | None:
        """The still-valid cached verdict for a flow, if any."""
        cached = self._verdicts.get(flow)
        if cached is not None and cached[1] > now:
            return cached
        return None

    def apply_cached(
        self,
        pkt,
        cached: tuple[str, float, bool],
        flow: tuple[int, str, int],
    ) -> None:
        """Reuse a decided connection's verdict for its retransmit.
        A cached deny also refreshes the fail-fast RST pin: the
        original pin may have lapsed inside the cache window, and a
        retry that only drops hangs on the kernel's retransmit
        timer — the exact hang the RST exists to prevent. The pin
        keeps the connection's own scope (a named deny on a shared
        address re-pins per-flow, #304)."""
        if cached[0] == "allow":
            pkt.accept()
            return
        dst, dport = flow[1], flow[2]
        if dport:
            self.spawn(
                self._net.consent_reject(
                    self.workspace_id,
                    dst,
                    dport,
                    ONCE_REJECT_S,
                    sport=flow[0],
                    named=cached[2],
                )
            )
        pkt.drop()

    def spawn(self, coro) -> None:
        """Track one background task (the held SYN's decide task, or
        a fire-and-forget rule pin from the packet callback, which
        must not await); errors are logged, and the strong ref
        keeps the task alive to that point."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def reaped(done: asyncio.Task) -> None:
            self._tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:
                logger.error("nfq enforcement failed: %s", done.exception())

        task.add_done_callback(reaped)

    def session_gate(
        self,
        pkt,
        flow: tuple[int, str, int],
        dst: str,
        dport: int,
        now: float,
    ) -> bool:
        """The name-scoped gates before prompting (klangk's
        #2372/#2434/#2446): a SYN to a host an in-effect verdict
        already covers — including a CDN-rotated IP no fresh
        resolution learned — never re-prompts. On a shared address
        the most recent resolution names the flow (#304): that is
        the only attribution the network layer has — a flow whose
        guest-side cached resolution is stale is indistinguishable
        and rides the latest name's verdict (separating those needs
        the connection's own hostname, which no L3 packet carries).
        Allow wins over deny (checked first). Returns True when the
        packet was handled."""
        engine = self._net.app.state.consent
        host = self._net.host_for(self.workspace_id, dst) or dst
        named = host != dst
        if dport:
            remaining = engine.session.allow_ttl(
                self.workspace_id, host, dport
            )
            if remaining is not None:
                self.accept_with_pin(
                    pkt, flow, dst, dport, now, remaining, named
                )
                return True
            denied = engine.session.deny_ttl(self.workspace_id, host, dport)
            if denied is not None:
                self.deny_fast(pkt, flow, dst, dport, now, denied, named)
                return True
        return False

    def accept_with_pin(
        self,
        pkt,
        flow: tuple[int, str, int],
        dst: str,
        dport: int,
        now: float,
        remaining: float,
        named: bool,
    ) -> None:
        """Accept a session-covered SYN and pin its IP for the
        verdict's remaining window (port-scoped — the consented
        port), so future connections skip the queue entirely. A
        shared address pins nothing (#304): future connections
        gate at the queue under the naming memory instead."""
        self.spawn(
            self._net.consent_allow(
                self.workspace_id, dst, dport or None, remaining, named=named
            )
        )
        pkt.accept()
        self._verdicts[flow] = ("allow", now + VERDICT_CACHE_TTL, named)

    def deny_fast(
        self,
        pkt,
        flow: tuple[int, str, int],
        dst: str,
        dport: int,
        now: float,
        remaining: float,
        named: bool,
    ) -> None:
        """Deny a session-covered SYN fast: RST element for the
        deny's remaining window, cached verdict, drop. The caller
        guarantees a ported flow (an RST needs a port). A named
        deny on a shared address pins the per-flow element — the
        refusal reaches only this connection (#304)."""
        self.spawn(
            self._net.consent_reject(
                self.workspace_id,
                dst,
                dport,
                remaining,
                sport=flow[0],
                named=named,
            )
        )
        pkt.drop()
        self._verdicts[flow] = ("deny", now + VERDICT_CACHE_TTL, named)

    async def decide(
        self,
        pkt,
        flow: tuple[int, str, int],
        dst: str,
        dport: int,
    ) -> None:
        """Hold the SYN for a verdict, then apply it (deferred).
        The verdict's scope rides along: a destination the naming
        memory holds a name for is NAMED (its pins honor shared
        addresses, #304); a raw-IP connect is address-literal."""
        engine = self._net.app.state.consent
        host = self._net.host_for(self.workspace_id, dst) or dst
        named = host != dst
        try:
            future = await engine.hold(self.workspace_id, host, dport)
            verdict = await future
        except asyncio.CancelledError:
            # Teardown cancelled the hold task: the queue is going
            # away; drop the retained SYN and let the cancel run.
            with contextlib.suppress(Exception):
                pkt.drop()
            raise
        except Exception:
            # The engine's own gate never raises (it fail-closes),
            # but a bug there must not eat the packet: deny.
            verdict = {
                "decision": "deny",
                "reason": "error",
                "pin_ttl_s": ONCE_REJECT_S,
            }
        try:
            await self.apply_verdict(pkt, flow, dst, dport, verdict, named)
        except Exception:
            # An enforcement failure (a racing table teardown, a
            # transient nft error) must not eat the retained packet
            # either: deny it now and say so.
            logger.exception(
                "nfq: applying a verdict for %s:%s failed; dropping",
                dst,
                dport,
            )
            pkt.drop()
        finally:
            # Always discard, even if enforcement raised: a stuck
            # key would silently drop that flow's retransmits
            # forever.
            self._inflight.discard(flow)

    async def apply_verdict(
        self,
        pkt,
        flow: tuple[int, str, int],
        dst: str,
        dport: int,
        verdict: dict,
        named: bool,
    ) -> None:
        """Apply one verdict to its held SYN (and cache it). The
        verdict arrives decided (#401): consent resolved its
        duration to the enforcement TTL the chain installs
        (``pin_ttl_s`` — None when the verdict pins nothing, an
        allow given ``once``), so this side applies final values
        and re-derives none."""
        now = time.time()
        if len(self._verdicts) > VERDICT_CACHE_MAX:
            self._verdicts.clear()
        ttl = verdict.get("pin_ttl_s")
        self._verdicts[flow] = (
            "allow" if verdict["decision"] == "allow" else "deny",
            now + VERDICT_CACHE_TTL,
            named,
        )
        if verdict["decision"] == "allow":
            await self.apply_allow(pkt, dst, dport, ttl, named)
            return
        await self.apply_deny(pkt, flow, dst, dport, ttl, named)

    async def apply_allow(
        self, pkt, dst: str, dport: int, ttl: float | None, named: bool
    ) -> None:
        """Accept the SYN, pinning the destination for the decided
        TTL when the verdict pins at all (``once`` pins nothing —
        a reconnect re-prompts; a named verdict on a shared
        address pins nothing either, #304 — the session gate
        covers it)."""
        if ttl is not None:
            await self._net.consent_allow(
                self.workspace_id, dst, dport or None, ttl, named=named
            )
        pkt.accept()

    async def apply_deny(
        self,
        pkt,
        flow: tuple[int, str, int],
        dst: str,
        dport: int,
        ttl: float | None,
        named: bool,
    ) -> None:
        """Drop the SYN and pin a fail-fast RST for the retransmit
        (TCP only — an RST is meaningless for anything else) for
        the decided TTL. A verdict that arrives without one still
        RSTs within the once window — the RST is what keeps a
        refused connect() off the kernel's ~127 s retransmit
        timer, so a malformed verdict must not lose it. A named
        deny on a shared address pins the per-flow element
        (#304): the co-resident's connections keep gating."""
        reject_ttl = ONCE_REJECT_S if ttl is None else ttl
        if dport:
            await self._net.consent_reject(
                self.workspace_id,
                dst,
                dport,
                reject_ttl,
                sport=flow[0],
                named=named,
            )
        pkt.drop()
