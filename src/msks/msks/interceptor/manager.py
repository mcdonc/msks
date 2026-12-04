"""The interceptor manager: one embedded mitmproxy, per-tap
listeners (#199).

One master serves every workspace in the daemon's process. Each
armed workspace contributes one transparent-mode listener bound to
its own tap address — a ``transparent@<tap ip>:<port>`` mode spec —
and the addon dispatches by that listener. Arming is placeholder-
driven: a workspace arms while at least one live placeholder
(minted, unrevoked, unexpired) covers it — a scoped row listing
it, or an owner-wide row its owner holds while the workspace's
``secret_coverage`` accepts one (#339, #1083) — **and** it has a
live egress attachment, and
disarms when either half goes away. The nft side is a
whole-table swap on every arm/disarm, so the redirect and the
listener always appear and disappear together.

The master starts lazily — a daemon that never arms a workspace
never pays mitmproxy's bring-up — and its mode list is the armed
set: adding or removing a spec reconfigures the listeners in
place.
"""

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from mitmproxy import options
from mitmproxy.addons import default_addons
from mitmproxy.master import Master

from ..spec.failures import MicrovmError
from ..spec.time import deadline_passed
from . import ca, egress, probe
from .engine import InterceptorAddon, LogBridge, host_matches

logger = logging.getLogger(__name__)

#: How long a shutting-down master gets to land its done() pass.
SHUTDOWN_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class PlaceholderEntry:
    """One live placeholder, as the addon's hot path sees it.

    ``dests`` doubles as the covers marker (#339): an entry that
    covers this workspace carries its allowlist (a covered host
    swaps); an entry held for detection only — a sentinel this
    workspace holds no covering row for — carries an empty tuple,
    so no SNI ever matches it and a carried sighting never swaps.
    """

    sentinel: str
    name: str
    #: The placeholder row's id — the event stream's durable handle
    #: (#201); the row itself retires on revoke/expiry.
    placeholder_id: int
    #: The row's owner (#1090) — the uid the wire events (swap and
    #: sighting alike) publish to, so the live tail reaches the
    #: row's owner alone on a multi-owner daemon.
    owner_uid: int
    dests: tuple[str, ...]
    backend_ref: str


@dataclass(frozen=True)
class Armed:
    """One armed workspace's listener identity."""

    workspace_id: str
    tap_ip: str
    port: int

    @property
    def spec(self) -> str:
        """The mitmproxy mode spec: transparent mode on this
        workspace's tap address."""
        return f"transparent@{self.tap_ip}:{self.port}"


def row_covers(row: dict, workspace: dict | None, accepts_wide: bool) -> bool:
    """Whether a live row's coverage includes one workspace (#339,
    #1083): the row's owner must own the workspace — an owner-wide
    row reaches its own owner's workspaces alone, and a scoped row
    keeps its workspace array under the same owner match — and a
    scoped row covers its members while the owner-wide row covers
    the workspace when the workspace's own posture accepts it. A
    workspace with no row covers nothing."""
    if workspace is None or row["owner_uid"] != workspace["owner_uid"]:
        return False
    scoped = row["workspaces"]
    return workspace["id"] in scoped if scoped else accepts_wide


def row_entry(row: dict, covers: bool) -> PlaceholderEntry:
    """One live row as the addon's hot path sees it: its allowlist
    when it covers the workspace, an empty tuple held for
    detection alone (#339) — no SNI matches an empty dests tuple,
    so a foreign sentinel never decrypts or swaps on its own.
    The row's owner (#1090) rides along for the wire events."""
    return PlaceholderEntry(
        sentinel=row["sentinel"],
        name=row["name"],
        placeholder_id=row["id"],
        owner_uid=row["owner_uid"],
        dests=tuple(row["dests"]) if covers else (),
        backend_ref=row["backend_ref"],
    )


def build_master(owner, trust_bundle: str) -> Master:
    """The embedded master: no listener of its own — one mode spec
    per armed workspace joins ``options.mode`` at arm time.

    The addon registers before the default addons (registration
    order is hook dispatch order — the spike's round one), and the
    confdir points into the daemon state so mitmproxy never touches
    ``~/.mitmproxy``. Upstream verification loads *trust_bundle*
    (the probe service's CA appended to the platform roots, #424):
    the option replaces mitmproxy's default lookup with exactly the
    named file, so the bundle carries both — the daemon's own
    service and every real public-CA service verify alike. The
    caller owns the file's mint (the service's serialized path).
    """
    confdir = owner.confdir()
    confdir.mkdir(parents=True, exist_ok=True)
    master = Master(options.Options(mode=[], confdir=str(confdir)))
    master.addons.add(InterceptorAddon(owner), LogBridge(), *default_addons())
    # lazy: the splice tier must relay before any upstream dial;
    # keep_host_header: the Host the swap pinned is the Host the
    # origin sees — mitmproxy's own rewrite stays off.
    master.options.update(
        connection_strategy="lazy",
        keep_host_header=True,
        ssl_verify_upstream_trusted_ca=trust_bundle,
    )
    return master


def log_dead_master(task: asyncio.Task) -> None:
    """Name why a finished run task ended, when it can be named at
    all (a cancelled task carries no exception to read)."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error("the interceptor's master run ended: %s", error)


class Interceptor:
    """Owns the embedded master and every workspace's armed state."""

    def __init__(self, app, *, master_factory=build_master) -> None:
        self.app = app
        self._master_factory = master_factory
        self._master: Master | None = None
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._armed: dict[str, Armed] = {}
        self._by_tap: dict[str, str] = {}
        self._entries: dict[str, dict[str, PlaceholderEntry]] = {}
        self._authority: ca.Authority | None = None

    # --- the addon's surface (sync: the hot path never awaits) ------

    async def web_verdict(
        self,
        workspace_id: str,
        host: str,
        port: int,
        address: str,
        named: str | None,
    ) -> egress.WebVerdict:
        """The egress-consent gate for one redirected web flow
        (#452): the addon's hot path reaches the workspace's
        posture, the consent session memory, the durable verdict
        rows, and the consent engine through this seam."""
        return await egress.decide(
            self.app, workspace_id, host, port, address, named
        )

    def host_for(self, workspace_id: str, address: str) -> str | None:
        """The name the daemon's resolver last learned for an
        address (the naming memory), None when the address never
        resolved — the web gate's name-binding check (#452)."""
        net = getattr(self.app.state, "net", None)
        lookup = getattr(net, "host_for", None)
        return None if lookup is None else lookup(workspace_id, address)

    def workspace_for_tap(self, tap_ip: str | None) -> str | None:
        """The workspace whose tap address this is, None when the
        listener is not one of ours."""
        return self._by_tap.get(tap_ip)

    @property
    def probe_service_port(self) -> int:
        """The setting's per-tap port (#532) — the fallback the
        dial repoint aims at when no running listener names one
        (a stripped-down host with no probe service; a workspace
        whose listener is between bind and registry). The live
        answer is the running listener's own port
        (``probe_listener_port``), so a reload that changes the
        setting cannot tear a standing chain."""
        return self.app.state.settings.net.probe_port

    def probe_listener_port(self, workspace_id: str | None) -> int:
        """The port the workspace's probe dial aims at (#532): its
        running listener's when one serves, else the setting's."""
        service = getattr(self.app.state, "probe", None)
        if service is not None and workspace_id is not None:
            port = service.listener_port(workspace_id)
            if port is not None:
                return port
        return self.probe_service_port

    def entries_for(self, workspace_id: str) -> dict[str, PlaceholderEntry]:
        """The workspace's live entries (sentinel-keyed): its
        covering rows first, then every other live row's sentinel
        held for detection only (#339)."""
        return self._entries.get(workspace_id, {})

    def matching_entry(
        self, workspace_id: str, host: str
    ) -> PlaceholderEntry | None:
        """Any entry of this workspace whose allowlist covers *host*
        (the splice tier's question)."""
        for entry in self.entries_for(workspace_id).values():
            if host_matches(host, entry.dests):
                return entry
        return None

    async def authority(self) -> ca.Authority:
        """The daemon's interceptor CA, single-flighted (#485).

        Two subsystems mint lazily against the same state-root pair
        — arms (which run under this lock through refresh) and the
        microvm seam's seed path, routed here for exactly that
        reason: two unguarded mint sites racing the absent pair
        interleave two authorities (the manager caching one, the
        seed staging the other's certificate — a workspace whose
        interception then never validates). One lock, one load, one
        cached identity; every caller shares it.
        """
        async with self._lock:
            return await self._authority_locked()

    async def _authority_locked(self) -> ca.Authority:
        """The load half, for callers already holding the lock
        (arm, under refresh's) — the outer form would deadlock on
        the non-reentrant lock."""
        if self._authority is None:
            self._authority = await asyncio.to_thread(
                ca.load_or_mint, self.app.state.settings.vmm.state_dir
            )
        return self._authority

    def ca_for(self, workspace_id: str) -> ca.Authority | None:
        """The daemon's interceptor CA for an armed workspace, or
        None when this workspace is disarmed mid-handshake — the
        handshake then fails visibly on the default context. One
        CA serves every workspace (#485); the armed check keeps the
        per-workspace disarmed-fast-path the engine's TLS hook
        reads."""
        if workspace_id not in self._armed:
            return None
        return self._authority

    def mint_leaf(self, workspace_id: str, sni: str):
        """One connection's leaf from the daemon CA (SNI-keyed)."""
        authority = self.ca_for(workspace_id)
        # The only caller (the engine's TLS hook) checks armed
        # first, and no await runs between that check and this
        # fetch — the invariant holds by the call order, and the
        # assert names a broken caller instead of crashing on a
        # half-built leaf later.
        assert authority is not None
        return ca.mint_leaf(authority, sni)

    def confdir(self) -> Path:
        """mitmproxy's own scratch inside the daemon state."""
        return self.app.state.settings.vmm.state_dir / "interceptor"

    async def sentinel_live(self, sentinel: str) -> bool:
        """The per-request swap gate: the row exists and its expiry
        is in the future (#198's predicate)."""
        return await self.app.state.model.placeholder_valid(sentinel)

    async def secret_for(self, entry: PlaceholderEntry) -> str:
        """The real secret behind the entry, from the unlock-time
        plaintext cache (#514): cold raises the named locked error
        the engine answers with a refusal — the daemon holds no
        plaintext of its own anymore."""
        return self.app.state.secrets.plain.read(entry.backend_ref)

    async def publish_swap(
        self, workspace_id: str, entry: PlaceholderEntry, host: str
    ) -> None:
        """A swap reached the wire: one event per swapped request."""
        await self.publish("secret.swap", workspace_id, entry, host)

    async def publish_sighting(
        self, workspace_id: str, entry: PlaceholderEntry, host: str
    ) -> None:
        """An off-allowlist sighting: decrypted, unrewritten,
        announced — the blind spot's complement (#194)."""
        await self.publish("secret.sighting", workspace_id, entry, host)

    async def publish(
        self, event: str, workspace_id: str, entry: PlaceholderEntry, host: str
    ) -> None:
        """One wire event's payload (#201): the placeholder's row id,
        the workspace, the destination the wire named, and the time —
        the sighting carries the same shape, so the stream's readers
        treat the two alike. The frame publishes to the row's owner
        (#1090): the swap's workspace is the owner's own (coverage
        matches owners), and a sighting — a foreign sentinel caught
        on another owner's wire — is a fact about the row it names."""
        await self.app.state.hub.publish(
            event,
            {
                "placeholder_id": entry.placeholder_id,
                "workspace_id": workspace_id,
                "name": entry.name,
                "host": host,
                "ts": time.time(),
            },
            owner=entry.owner_uid,
        )

    # --- lifecycle ---------------------------------------------------

    def armed_port(self, workspace_id: str) -> int | None:
        """The armed listener's port for a workspace, None while
        disarmed (#280): a live table swap re-applies the chain
        with the redirect half exactly as it stands."""
        armed = self._armed.get(workspace_id)
        return None if armed is None else armed.port

    async def refresh(self, workspace_id: str) -> None:
        """Re-evaluate one workspace's armed state — after any
        placeholder change (mint, renew, revoke, expiry, a coverage
        flip) or as the last step of an egress attach."""
        async with self._lock:
            self.retire_dead_master()
            attachment = self.app.state.net.attachment_for(workspace_id)
            if attachment is None:
                return  # not running: arming happens at attach
            covering, table = await self.entry_tables(workspace_id)
            if not covering:
                if workspace_id in self._armed:
                    await self.disarm(workspace_id)
                return
            if workspace_id in self._armed:
                self._entries[workspace_id] = table
                return
            await self.arm(workspace_id, attachment, table)

    def retire_dead_master(self) -> None:
        """Drop a master whose run task ended: it serves nothing,
        and armed bookkeeping over a dead listener would let every
        later refresh "succeed" while redirected flows hit a closed
        port. Clearing the books makes the next arm rebuild the
        master and its listeners whole (#260 review, round 5)."""
        if self._master is None or self._task is None:
            return
        if not self._task.done():
            return
        log_dead_master(self._task)
        self._armed.clear()
        self._by_tap.clear()
        self._entries.clear()
        self._authority = None
        self._master = None
        self._task = None

    async def entry_tables(
        self, workspace_id: str
    ) -> tuple[dict[str, PlaceholderEntry], dict[str, PlaceholderEntry]]:
        """The workspace's live entries as two tables (#339,
        #1083): ``(covering, table)``.

        ``covering`` holds the rows whose coverage includes this
        workspace — rows its owner holds: scoped rows listing it,
        and owner-wide rows while the workspace's
        ``secret_coverage`` accepts them — with their allowlists;
        these are the rows that arm and swap. ``table`` adds every
        other live row's sentinel as a detection-only entry (empty
        dests): a sentinel a workspace holds no covering row for
        rides toward the wire as an off-allowlist sighting, never
        a swap — a cross-workspace leak is announced, not
        serviced, whatever owner's row leaked it. Covering rows
        order first, so a request carrying both its own and a
        foreign sentinel answers to its own. Minted, unrevoked
        (the row exists), unexpired (the deadline is checked here
        — the watcher's sweep is only the cleanup half).
        """
        rows = await self.app.state.model.list_placeholders()
        workspace = await self.app.state.model.get_workspace(workspace_id)
        accepts_wide = (workspace or {}).get("secret_coverage") != ("scoped")
        now = datetime.now(UTC)
        covering: dict[str, PlaceholderEntry] = {}
        detection: dict[str, PlaceholderEntry] = {}
        for row in rows:
            if deadline_passed(row["expires_at"], now):
                continue
            covers = row_covers(row, workspace, accepts_wide)
            entry = row_entry(row, covers)
            (covering if covers else detection)[row["sentinel"]] = entry
        return covering, {**covering, **detection}

    async def active_entries(
        self, workspace_id: str
    ) -> dict[str, PlaceholderEntry]:
        """The workspace's swap-eligible entries: the covering half
        of :meth:`entry_tables` — the rows that arm it (#199/#339)."""
        covering, _ = await self.entry_tables(workspace_id)
        return covering

    async def arm(self, workspace_id, attachment, entries) -> None:
        """Add this workspace's listener and swap its table in. A
        failure after registration rolls the registration back, so
        the armed set never claims a listener that did not come up."""
        port = self.app.state.settings.net.interceptor_port
        armed = Armed(workspace_id, attachment.tap_ip, port)
        await self.ensure_master()
        # One CA for the daemon lifetime (#485): the first arm
        # mints it into the state root, every later arm reuses it —
        # a second workspace must not mint a second identity. The
        # locked form: arm runs under refresh's hold of the lock.
        await self._authority_locked()
        # Register before the listener exists: a connection can
        # arrive the moment the port binds.
        self._armed[workspace_id] = armed
        self._by_tap[armed.tap_ip] = workspace_id
        self._entries[workspace_id] = entries
        try:
            await self.apply_modes()
            await self.app.state.net.apply_interception(workspace_id, port)
        except BaseException:
            with contextlib.suppress(Exception):
                await self.disarm(workspace_id)
            raise

    async def ensure_master(self) -> None:
        """Start the embedded master once, lazily.

        The trust bundle is minted through the probe service's
        serialized path before the master builds (#424 review):
        the file is written once under the service's lock, never
        raced by a concurrent first attach.

        ``Master.run`` sets two process-wide loop attributes from
        here until shutdown: an eager task factory and mitmproxy's
        own exception handler for otherwise-unhandled loop errors
        (they log through the LogBridge instead of the default
        lastResort stderr). The daemon's other tasks keep running
        under both — the first arm is the moment the loop's
        semantics change, which is why the master starts once and
        lives for the daemon's lifetime, never per workspace."""
        if self._master is not None:
            return
        service = self.app.state.probe
        if service is not None:
            bundle = await service.upstream_trust_bundle()
        else:
            # A stripped-down host with no probe service still
            # verifies upstreams against the same bundle shape.
            bundle = await asyncio.to_thread(
                probe.upstream_bundle, self.app.state.settings
            )
        self._master = self._master_factory(self, bundle)
        self._task = asyncio.create_task(self._master.run())

    async def apply_modes(self) -> None:
        """Bind the armed set: one transparent listener per tap. A
        failed bring-up is a named refusal — mitmproxy logs the bind
        error and answers False rather than raising."""
        assert self._master is not None
        specs = sorted(armed.spec for armed in self._armed.values())
        self._master.options.update(mode=specs)
        server = self._master.addons.get("proxyserver")
        if server is None or not await server.setup_servers():
            raise MicrovmError("the interceptor's listener failed to start")

    async def disarm(self, workspace_id: str, swap_table: bool = True) -> None:
        """Drop this workspace's listener and (unless the table dies
        with the attachment anyway) swap its table back."""
        armed = self._armed.pop(workspace_id, None)
        self._entries.pop(workspace_id, None)
        if armed is not None:
            self._by_tap.pop(armed.tap_ip, None)
        if self._master is not None:
            await self.apply_modes()
        if swap_table and armed is not None:
            await self.app.state.net.apply_interception(workspace_id, None)

    async def on_detach(self, workspace_id: str) -> None:
        """The attachment is going away: drop the listener and the
        maps; the per-VM table dies with the attachment, so no table
        swap runs here."""
        async with self._lock:
            await self.disarm(workspace_id, swap_table=False)

    async def stop(self) -> None:
        """Shut the embedded master down (daemon shutdown;
        idempotent)."""
        async with self._lock:
            for workspace_id in list(self._armed):
                await self.disarm(workspace_id, swap_table=False)
            master, task = self._master, self._task
            self._master = self._task = None
        if master is None:
            return
        # _master and _task are set together (start arms both)
        # and cleared together (the swap above clears both), so a
        # live master implies its run task.
        assert task is not None
        master.shutdown()
        await await_shutdown(task)


async def await_shutdown(task: asyncio.Task) -> None:
    """Gather the master's run task within the shutdown bound,
    tolerating a dead master (a failure is logged; the close-out
    continues — daemon shutdown must not go down with it)."""
    try:
        await asyncio.wait_for(task, SHUTDOWN_TIMEOUT_S)
    except TimeoutError:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    except Exception:  # noqa: BLE001 - a dead master must not
        # take daemon shutdown down with it: the run task's own
        # error is logged here, and the close-out below continues.
        logger.exception("the interceptor's master run ended in error")
