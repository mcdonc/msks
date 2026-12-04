"""The tree's root screen (#309): the workspaces listing —
extracted from the app shell so :mod:`msks.client.tui.main_app`
composes it. Create, start, stop, and remove happen here; Enter
opens the focused workspace's page, and ``e`` opens the secrets
page (#431). A two-line detail strip at the listing's bottom
(#849) carries the focused row's quick facts — identity,
topology, egress, mounts, storage — painted from the standing
rows and a storage cache the events-poked refresh refills; the
strip is display-only, so it takes no focus and no width from
the table.

The listing follows the daemon through the events socket
(#1019): a plain-subscriber connection pokes one refresh at
every frame that moves the listing, and a daemon at rest reads
nothing periodic from an attached idle client — the standing
interval the listing kept is gone. The host's own facts (the
shell counts, the status line's paint) stay on local timers:
they read no daemon state. The bridge frames the connection
lands cross to the re-hold watch, :mod:`msks.client.tui.rehold`'s
mixin over the screen (#1127).

Spatial navigation: arrows walk the rows in reading order, the
page keys act on the focused row, and ``q`` or Escape quits the
tree — no trap.
"""

import asyncio

from rich.markup import escape
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.css.query import NoMatches
from textual.events import Click, Resize
from textual.screen import ModalScreen, Screen
from textual.widgets import Footer, Input, ListView, Static

from ..frames import decode_frame, listing_frame
from ..sshsessions import count_sessions
from .consent_ui import (
    ConfirmScreen,
    FailurePanel,
    flash_safe,
    focus_attr,
    focused_attr,
    guarded_power,
)
from .data import RestFailure  # through the TUI's door
from .detail import (
    DAEMON_DOWN_MARKER,
    detail_strip,
    skew_marker,
    state_summary,
    status_content,
)
from .forms import CreateScreen
from .help import HelpKeys
from .importer import ImagesScreen
from .items import RowItem
from .link import CONNECTED, AuditLink
from .rehold import ReholdWatch
from .rows import (
    DEFAULT_SORT,
    LIST_COLUMNS,
    LIST_FRAME_CELLS,
    NATURAL_DESCENDING,
    column_at,
    expanded_columns,
    list_header,
    row_content,
    sort_rows,
    status_class,
    workspace_label,
)
from .secrets import SecretsScreen
from .workspace import WorkspaceScreen, action_label, action_note


def created_note(row: dict) -> str:
    """The create's flash: the created line."""
    return f"created {escape(workspace_label(row))} (id {row['id']})"


async def guarded_flash(app, label: str, work):
    """Await one screen action, flashing the failure instead of
    tearing the screen's state down (the seam's RestFailure, the
    daemon's named refusal among them). The refusal text is
    escaped for a status-line flash (``flash_safe`` — the daemon
    echoes operator-typed references, a workspace name among
    them, back, and one carrying rich markup — a truncated
    closing tag included — would otherwise crash the screen)."""
    try:
        return await work
    except Exception as exc:
        app.flash(f"{label} failed: {flash_safe(str(exc))}")
        return None


#: The listing's local watch (#1019): the seconds between the
#: client-side reads — the link's health and the host's shell
#: counts. Both read no daemon state (a link attribute, the
#: session records on disk), so the timer keeps its cadence
#: whatever the events socket does.
LOCAL_WATCH_S = 1.0

#: The worker group of the listing's two flights (#1179): the rows
#: read and the standing re-sort. A group of their own keeps the
#: power keys' exclusive workers — the screen's default group —
#: from cancelling a flight in progress. An exclusive worker
#: cancels every worker its node started in its group, and a
#: cancelled flight lands no rows and serves no armed poke: one
#: cancelled inside the swap strands the tree (#776's shape), and
#: one cancelled before its first step leaves the in-flight mark
#: standing, since the coroutine's ``finally`` never ran.
LISTING_FLIGHTS = "listing"


class ListingLink(AuditLink):
    """The listing's plain-subscriber connection (#1019): the
    events socket without registration, the proxies page's own
    lifecycle — this screen holds no decider authority, and the
    socket's relay carries every published frame to every
    subscriber. Each listing-affecting frame pokes the listing's
    refresh, every connection that comes to serve pokes one
    too (frames published while no connection stood never
    landed), and each bridge-relevant frame crosses to the
    re-hold watch (#1127) — the screen's ``on_bridge`` callback;
    nothing else lands anywhere — the rows come from the REST
    listing, refetched whole."""

    def __init__(self, on_event, on_bridge=None, *, ws_factory=None) -> None:
        super().__init__(ws_factory=ws_factory)
        self.on_event = on_event
        self.on_bridge = on_bridge
        self.on_connect = on_event

    def land_frame(self, raw: str) -> bool:
        """One frame's landing: a listing-affecting transition
        pokes the refresh, and a bridge-relevant one crosses to
        the re-hold watch; the rest is not this screen's state,
        and no registration was sent, so no rejection can
        arrive."""
        msg = decode_frame(raw)
        if msg is None:
            return False
        if listing_frame(msg):
            self.on_event()
        if self.on_bridge is not None:
            self.on_bridge(msg)
        return False


class SearchScreen(ModalScreen):
    """The listing's typeahead (#470 L4): ``/`` opens a one-line
    input over the list; each keystroke hands the term to the
    host's jump, Enter closes the modal with the match in place,
    Escape closes it with nothing decided. The input owns the
    keys while it stands, so a term sharing a letter with the
    footer's bindings still types whole."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("enter", "close", show=False),
    ]

    def __init__(self, jump) -> None:
        super().__init__()
        self.jump = jump

    def compose(self) -> ComposeResult:
        yield Input(placeholder="jump to a workspace", id="search-input")

    def on_mount(self) -> None:
        self.query_one("#search-input", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Each keystroke jumps: the list beneath keeps its rows
        and takes the focus move."""
        self.jump(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter closes the modal with the match standing — the
        input owns the key while it is focused."""
        self.dismiss()

    def action_close(self) -> None:
        self.dismiss()


class ColumnsHeader(Static):
    """The listing's header row, clickable per column (#854): a
    click reports its cell offset to the screen, which maps it to
    the column under it through the live column widths and
    re-sorts. The widget stays display-only — it takes no focus,
    adds no binding, and the spatial navigation is untouched: the
    sort is a click, not a key."""

    def __init__(self, renderable, pick) -> None:
        super().__init__(renderable, id="columns")
        self.pick = pick

    def on_click(self, event: Click) -> None:
        """The click's offset reaches the screen in content cells:
        the widget's own padding (#columns pads a cell left, the
        frame's gutter) sits before the first column's first
        character, and the mapping reads cell offsets from there
        (#854 review — a raw widget offset would skew every
        column's hit region one cell left of its drawn one)."""
        gutter = self.content_region.x - self.region.x
        self.pick(event.x - gutter)


class MainScreen(ReholdWatch, HelpKeys, Screen):
    """The tree's root (#309): every workspace one row over a
    two-line detail strip at the listing's bottom (#849) that
    carries the focused row's quick facts; create, start, stop,
    and remove happen here;
    Enter opens the workspace's page, ``e`` the secrets page
    (#431), ``/`` the typeahead jump (#470 L4), ``?`` the key
    overlay (#851). The
    footer's descriptions stay short (#524): every binding must
    fit the 80-column footer a 24-row terminal shows — the longer
    words (``Jmp`` for the typeahead, ``Del`` for remove,
    ``Rload`` for the standing refresh) abbreviate their actions
    without hiding a binding; ``?`` stays off the footer for the
    same budget and lists itself in the overlay it opens."""

    #: The ``?`` overlay's title (#851): the docs' name for the
    #: list.
    help_title = "workspaces list"

    BINDINGS = [
        Binding("enter", "open", "Open", priority=True),
        Binding("/", "search", "Jmp"),
        Binding("c", "create", "New"),
        Binding("i", "image", "Img"),
        Binding("s", "start", "Strt"),
        Binding("S", "stop", "Stp"),
        Binding("D", "remove", "Del"),
        Binding("e", "secrets", "Scrts"),
        Binding("r", "refresh", "Rload"),
        Binding("q", "quit", "Quit"),
        Binding("escape", "quit", "Quit", show=False),
        Binding("question_mark", "help", "Help", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[dict] = []
        # The listing's subscriber connection (#1019): None until
        # the screen mounts it, stopped at unmount — typed at the
        # shared link base the re-hold watch's mixin declares.
        self.link: AuditLink | None = None
        # The link's last watched state (#1019): the local watch
        # reads the transition off it — a socket that dropped is
        # the outage's earliest signal.
        self.link_state: str | None = None
        # The standing column sort (#854): CREATED newest-first is
        # the order the tree opens with; a header click changes
        # it, and every later refresh re-sorts through it.
        self.sort = DEFAULT_SORT
        # The listing's columns at the terminal's width: the fixed
        # minimums until the first resize event lands, then the
        # widened shape (#347) — the header and every row render
        # through this one tuple, so their offsets stay shared.
        self.columns = LIST_COLUMNS
        self.shown_once = False
        # The listing refresh's in-flight mark (#776): a skip, not
        # a cancel — see refresh_rows. The poke a skip arms
        # (#1019): the landing flight serves it.
        self.rows_loading = False
        self.rows_pending = False
        # The row a swap returns to (#1179): the workspace id the
        # fresh list highlights once it mounts, standing for it
        # while the old list is gone and the fresh one is not —
        # a key pressed in that window reaches the row. None
        # outside a swap.
        self.swap_focus: str | None = None
        # The detail strip's storage cache (#849): the last
        # capacity report's per-workspace root-plus-home cost,
        # refreshed with the listing — a selection move
        # reads it and pays no roundtrip.
        self.storage_used: dict[str, int] = {}
        # The version-skew marker (#852): the last /health
        # answer's both-words form, standing on the status line
        # beside the URL until the versions agree again.
        self.version_skew: str | None = None
        # The listing's reach state (#904): True while the daemon
        # answers nothing — the marker stands on the status line,
        # and the link's reconnect ladder keeps the retries coming
        # (#1019): each reconnect pokes one refresh. The first
        # failing refresh flashes its reason and the recovery
        # flashes once; the marker carries the state between them.
        self.daemon_down = False

    def compose(self) -> ComposeResult:
        yield Static(id="status")
        with Vertical(id="listing"):
            yield ColumnsHeader(self.header_content(), self.pick_column)
            yield Static(id="empty")
            # The detail strip (#849): the focused row's quick facts
            # pinned at the listing's bottom — the rows list fills
            # the box above it, so the strip keeps its place at the
            # bottom whatever the fleet's size.
            yield Static(id="detail")
        yield Footer()

    def header_content(self) -> str:
        """The header line at the live widths, the active sort's
        arrow on its column (#854)."""
        return list_header(self.columns, self.sort)

    def pick_column(self, offset: int) -> None:
        """A header click picked the column under ``offset`` (#854):
        the active column flips its direction, a new column starts
        at its natural one (CREATED descends, the others ascend),
        and the standing rows re-sort through the same swap the
        refresh uses — focus kept by row, the arrow repainted."""
        column = column_at(self.columns, offset)
        active, descending = self.sort
        if column == active:
            self.sort = (column, not descending)
        else:
            self.sort = (column, column in NATURAL_DESCENDING)
        try:
            self.query_one("#columns", Static).update(self.header_content())
        except NoMatches:
            pass
        self.resort_rows()

    def resort_rows(self) -> None:
        """Re-sort the standing rows through the listing's one
        rebuild flight (#854): a click landing while a refresh is
        in flight arms the landing flight instead of dropping —
        its sort state stands and the header carries it, and the
        armed read serves the order (#1019 — the interval that
        once served a dropped click is gone)."""
        if self.rows_loading:
            self.rows_pending = True
            return
        self.rows_loading = True
        self.run_worker(self.resort_standing_rows(), group=LISTING_FLIGHTS)

    async def resort_standing_rows(self) -> None:
        try:
            await self.rebuild_rows(self.rows)
        finally:
            self.rows_loading = False
        self.serve_pending()

    def on_mount(self) -> None:
        self.link = self.make_link()
        self.link.start()
        self.set_interval(0.5, self.sync_status)
        # The client-side watch (#1019): the link's health and the
        # host's shell counts, both read off the daemon's wires.
        self.set_interval(LOCAL_WATCH_S, self.local_tick)
        # call_after_refresh: the first rebuild waits for the
        # screen's compose stream to settle — a worker racing it
        # queries widgets that are not mounted yet.
        self.call_after_refresh(self.refresh_rows)

    def on_unmount(self) -> None:
        """The screen is gone: the subscriber closes with it."""
        if self.link is not None:
            self.link.stop()

    def make_link(self) -> ListingLink:
        """The listing's subscriber connection — the tests' seam
        for a scripted one."""
        return ListingLink(self.refresh_rows, self.bridge_frame)

    async def weigh_rehold(self, workspace_id: str) -> None:
        """One weighed signal's rows read (#1127), the watch's
        daemon call kept beside the screen's other reads: the
        refreshed rows gate the spawn — a listening row means a
        holder stands and a failed row with another cause means a
        holder cannot serve it. A refusal decides nothing: the
        window stands, the row's cause stays visible, and the
        next signal weighs again."""
        try:
            rows = await self.app.data.workspace_proxies(workspace_id)
        except RestFailure:
            return
        self.app.data.reholder.rehold(workspace_id, rows)

    def local_tick(self) -> None:
        """The client-side watch (#1019): the link's health, the
        re-hold deferrals (#1127), then the shell counts. The
        first two read the wires the daemon owns — a socket that
        dropped pokes one refresh, and a deferred bridge signal
        whose window closed re-rules on the spot — and the last
        reads the host's session records."""
        self.watch_link()
        self.watch_rehold()
        self.sync_shells()

    def watch_link(self) -> None:
        """The link's health transition (#904 over #1019): a
        socket that dropped pokes one refresh — the probe's own
        reach outcome owns the down marker, the same hand the
        refresh answers always took — and a socket that came back
        pokes its own through the link's connect hook (frames
        were missed while it was down). The marker needs no
        further probes while it stands: the link's ladder keeps
        reconnecting, and each reconnect pokes again."""
        if self.link is None:
            return
        state = self.link.state
        if state == self.link_state:
            return
        was, self.link_state = self.link_state, state
        if was == CONNECTED and state != CONNECTED:
            self.refresh_rows()

    def sync_shells(self) -> None:
        """Land the host's open-shell counts on the standing rows
        (#858 over #1019): the counts are per-host session records
        the daemon never holds, so the local watch repaints the
        rows whose count moved — a shell opened in another
        terminal reads within a second, with no daemon read
        behind it."""
        counts = count_sessions()
        moved = False
        for row in self.rows:
            fresh = counts.get(row["id"], 0)
            if row.get("shells") != fresh:
                row["shells"] = fresh
                moved = True
        if moved:
            self.paint_rows()
            self.paint_detail()

    def on_screen_resume(self) -> None:
        """Refresh on every return to the list (a page's actions
        changed statuses); the first resume rides on_mount's own
        refresh (on_show fires only when a screen is first pushed —
        the resume event is what a pop back down delivers)."""
        if self.shown_once:
            self.refresh_rows()
        self.shown_once = True

    def on_resize(self, event: Resize) -> None:
        """The terminal's width moved (#347): the listing's columns
        re-width to the frame — the name and image columns share the
        cells a wider terminal brings, and the header and rows
        repaint together so their offsets stay shared. A resize
        that leaves the widths where they were (a height-only move,
        a terminal under the fixed span) repaints nothing."""
        columns = expanded_columns(event.size.width - LIST_FRAME_CELLS)
        if columns == self.columns:
            return
        self.columns = columns
        try:
            self.query_one("#columns", Static).update(self.header_content())
        except NoMatches:
            # Compose has not built the listing yet: the first rows
            # build at these widths when they land.
            return
        self.paint_rows()

    # -- the listing -------------------------------------------------------

    def refresh_rows(self) -> None:
        """Reload the listing; one flight at a time, a skip and not
        a cancel. An exclusive worker cancels the running refresh,
        and a cancellation landing inside the swap (#776's mac-lane
        data: a poke landing while the first build still
        awaits on a starved runner) strands the tree — the old list
        removed, the fresh one never mounted — while the rows
        recorded say the swap finished, so every later refresh
        skips against a listing that never painted. The in-flight
        mark skips instead; a skipped poke arms the landing flight
        (#1019 — the standing interval that once served the skip
        is gone), so a frame that lands mid-flight still gets its
        read. The flight runs in :data:`LISTING_FLIGHTS`, out of
        the power keys' exclusive reach (#1179).
        """
        if self.rows_loading:
            self.rows_pending = True
            return
        self.rows_loading = True
        self.run_worker(self.load_rows, group=LISTING_FLIGHTS)

    def serve_pending(self) -> None:
        """The poke a flight skipped (#1019): served the moment no
        flight stands — one more read, no frame lost to a skip. No
        await stands between a flight's ``finally`` and this call,
        so the mark it reads is that flight's own and no other
        flight can take the flag in between (#1179 ruled the
        shared flag out); an arm left standing is a cancelled
        flight's, and the ``[tui-wait]`` line's two marks say
        so."""
        if self.rows_pending and not self.rows_loading:
            self.rows_pending = False
            self.refresh_rows()

    async def load_rows(self) -> None:
        failure: str | None = None
        reach = False
        try:
            rows, _, _ = await asyncio.gather(
                self.app.data.workspaces(),
                self.load_storage(),
                self.load_skew(),
            )
            await self.rebuild_rows(self.with_shell_counts(rows))
        except Exception as exc:
            failure = flash_safe(str(exc))
            reach = isinstance(exc, RestFailure) and exc.reach
        finally:
            self.rows_loading = False
        self.land_reach(failure, reach)
        self.serve_pending()

    def land_reach(self, failure: str | None, reach: bool) -> None:
        """Land one refresh's reach outcome (#904): a daemon that
        answers nothing enters the down state — the marker stands
        on the status line, the transition's flash naming the
        reason — and a refresh that answers leaves it, the flash
        naming the recovery. A refresh that finds the state
        standing decides nothing: the marker is the report, and
        the same line every few seconds is noise beside it. The
        link's reconnect ladder keeps the retries coming (#1019):
        each reconnect pokes one refresh, and the first that
        answers lands the recovery. A failure
        that is not an outage — a daemon that answers with a
        refusal, a listing the client cannot build — owns no
        marker: the daemon is answering, the refusal names
        itself, and a marker that stood from an outage before
        this answer leaves with the refusal's own flash.

        An answered refresh also serves the start unlock's armed
        re-run (#920): the arm and the marker are two states — a
        fetch that failed between two answered listings (the
        daemon arriving mid-tick) still wants its re-run — so the
        app's own arm decides, and every answered refresh hands
        it the moment. The arm clears when it fires, so the
        handoff on a later tick decides nothing."""
        if failure is None:
            self.land_recovery()
            self.app.unlock_daemon_back()
        elif reach:
            self.land_outage(failure)
        else:
            self.daemon_down = False
            self.app.flash(f"listing failed: {failure}")
            self.sync_status()

    def land_recovery(self) -> None:
        """A refresh that answered while the marker stood: the
        marker leaves and the recovery flashes once."""
        if not self.daemon_down:
            return
        self.daemon_down = False
        self.app.flash("daemon back — listing resumed")
        self.sync_status()

    def land_outage(self, failure: str) -> None:
        """A refresh the daemon did not answer: the down state on
        the transition, quiet while it stands — the marker is the
        report between flashes."""
        if self.daemon_down:
            return
        self.daemon_down = True
        self.app.flash(f"listing failed: {failure}")
        self.sync_status()

    def with_shell_counts(self, rows: list[dict]) -> list[dict]:
        """Land the host's open-shell counts on the rows (#858):
        the session records' fresh count per workspace rides each
        row as its ``shells`` field — the row marker and the
        detail strip read it — keyed by the workspace's id, the
        alias every session record pins under. The count is
        client-side, per-host state, so it lands here on the
        listing's refresh rather than in the daemon's
        row (the local watch keeps it moving between refreshes,
        #1019); a changed count changes the row, and the standing
        comparison repaints it."""
        counts = count_sessions()
        return [dict(row, shells=counts.get(row["id"], 0)) for row in rows]

    async def load_storage(self) -> None:
        """Refresh the strip's storage cache (#849) off the
        daemon's capacity report — the listing's own refresh,
        fetched beside the rows so the listing's repaint
        never waits on the disk walk behind it (the daemon runs
        the walk off its event loop; a parked list costs it a
        background stat pass, not a stall). A report that will
        not come (a daemon away) or will not read (one predating
        the endpoint or its per-row fields answers another shape)
        keeps the standing figures; the strip's storage cell reads
        its honest dash until one lands. The silence is
        deliberate: the strip is a detail beside a listing that
        reports its own failures."""
        try:
            report = await self.app.data.storage()
            self.storage_used = {
                ws["id"]: ws["root_bytes"] + ws["home_bytes"]
                for ws in report.get("workspaces") or []
            }
        except RestFailure:
            return
        except AttributeError, KeyError, TypeError:
            # A daemon predating the endpoint or its per-row fields
            # answers another shape; the standing figures stay.
            return

    async def load_skew(self) -> None:
        """Land the version-skew marker (#852): the daemon's
        /health version against this client's, on the listing's
        own refresh — the marker refreshes with the rows
        and leaves when the versions agree. A dial that will not
        come answers None (:func:`fetch_health` owns the
        every-failure-is-None contract) and keeps the standing
        marker, the same silence :func:`load_storage` keeps its
        figures for — a probe timeout is not an all-clear. Only a
        document that answers moves the marker: to a new word, or
        off the line when the versions agree."""
        health = await self.app.data.health()
        if health is not None:
            self.version_skew = skew_marker(health)

    async def rebuild_rows(self, rows: list[dict]) -> None:
        """Swap in a freshly-built list (its mount awaited), the
        rows in the standing sort (#470 L1, #854), preserving the
        focused row by key (the top when it left) — the consent
        queue's rebuild rule, carried to the listing. An unchanged
        listing keeps its list (#470 L2): the comparison reads in
        the display order (the daemon serves oldest-first — plain
        equality with the daemon's list would differ by order
        alone and never skip), so the standing refresh repaints
        nothing while the daemon serves the same rows, and focus
        and scroll never blip on the interval.

        The swap's window stays answerable (#1179): between the old
        list's removal and the fresh one's focus no widget holds
        the focus, and a key pressed there reaches the screen's
        bindings with no row to act on. :attr:`swap_focus` stands
        in for the row the fresh list will highlight — the focused
        row's when the fresh rows keep it, else the top — from the
        removal to the focus, so :meth:`focused_row` answers a
        press in the window: ahead of the list in the window's
        head (no list answers) and ahead of the list's own top-row
        highlight in its tail (the fresh list registered, its kept
        row not yet highlighted)."""
        ordered = sort_rows(rows, self.sort)
        if ordered == self.rows and self.rows_widget() is not None:
            self.sync_status()
            self.paint_detail()
            return
        self.rows = ordered
        listing = self.query_one("#listing", Vertical)
        old = self.rows_widget()
        focused = focused_attr(old, "row_key")
        items = [self.row_item(row) for row in self.rows]
        fresh = ListView(*items, id="rows")
        self.swap_focus = self.swap_target(focused, items)
        try:
            if old is not None:
                await old.remove()  # frees the id before the fresh list mounts
            await listing.mount(
                fresh, before=self.query_one("#detail", Static)
            )
            fresh.focus()
            focus_attr(fresh, "row_key", focused)
        finally:
            self.swap_focus = None
        self.paint_rows()  # the bold cue lands on the row focus kept
        self.sync_status()
        self.paint_detail()

    def swap_target(self, focused, items: list[RowItem]) -> str | None:
        """The workspace id the fresh list highlights once it
        mounts (#1179): the focused row's when a fresh item carries
        its key, else the top item's — :func:`focus_attr`'s rule,
        read ahead of the mount. None for an empty listing."""
        keys = [item.row_key for item in items]
        kept = focused if focused in keys else (keys[0] if keys else None)
        return None if kept is None else kept[1]

    def row_item(self, row: dict) -> RowItem:
        """One listing row at the terminal's column widths, tagged
        with the workspace's id and a class from its status
        (#348)."""
        item = RowItem(
            Static(
                row_content(
                    row, self.app.theme_variables, columns=self.columns
                )
            )
        )
        item.workspace_id = row["id"]
        item.row_key = ("workspace", row["id"])
        item.status_class = status_class(row["status"])
        item.add_class(item.status_class)
        return item

    def paint_rows(self) -> None:
        """Repaint the standing rows in place (#470 S3): the
        focused row's name takes the bold cue a theme's weak
        highlight bar cannot carry — identity and focus stay put,
        the swap never runs."""
        rows = self.rows_widget()
        if rows is None:
            return
        highlighted = rows.highlighted_child
        by_id = {row["id"]: row for row in self.rows}
        for child in rows.children:
            row = by_id.get(getattr(child, "workspace_id", None))
            if row is not None:
                self.paint_row(child, row, focused=child is highlighted)

    def paint_row(self, child, row: dict, focused: bool) -> None:
        """Repaint one standing row; teardown may have unmounted
        its Static under the walk — noise, not a crash. The status
        class follows the row (#1187): a power reply moves the
        status with no swap, and the mount-time class goes stale."""
        fresh = status_class(row["status"])
        if fresh != child.status_class:
            child.remove_class(child.status_class)
            child.add_class(fresh)
            child.status_class = fresh
        try:
            child.query_one(Static).update(
                row_content(
                    row,
                    self.app.theme_variables,
                    focused=focused,
                    columns=self.columns,
                )
            )
        except NoMatches:
            pass

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        """The focused row moved: repaint so the bold cue follows
        it (#470 S3), and the detail strip with it (#849) — the
        strip reads the standing rows and the storage cache, so
        the move pays no roundtrip."""
        self.paint_rows()
        self.paint_detail()

    def rows_widget(self) -> ListView | None:
        """The listing list, or None during a rebuild's swap
        window."""
        try:
            return self.query_one("#rows", ListView)
        except NoMatches:
            return None

    def sync_status(self) -> None:
        """The status line (#349, #853): the workspace count in the
        bold default foreground, the fleet's state summary after
        it (the rows the listing holds, no roundtrip), and the
        daemon's URL in muted text — the version-skew marker
        after it in the warning color while the daemon's version
        and this client's differ (#852); a flash owns the line
        until its TTL lapses. The
        bar stands one row whatever the flash carries (#359): the
        #status CSS crops a long message at the terminal's edge,
        an ellipsis marking the cut, so the listing below holds
        its place. The
        listing's header row shows while rows stand; the empty
        state takes its place when they do not. A screen going
        away under the timer or a worker leaves the query empty —
        teardown noise, not a crash."""
        try:
            count = len(self.rows)
            summary = state_summary(self.rows)
            default = status_content(
                count,
                self.app.url,
                summary,
                skew=self.version_skew,
                down=DAEMON_DOWN_MARKER if self.daemon_down else None,
            )
            text = self.app.flash_line.text(default)
            self.query_one("#status", Static).update(text)
            # The header row owns the listing's top; the empty
            # state takes its place when the last row leaves.
            columns = self.query_one("#columns", Static)
            columns.display = bool(self.rows)
            empty = self.query_one("#empty", Static)
            empty.display = not self.rows
            empty.update("No workspaces — c creates one.")
        except NoMatches:
            pass

    def paint_detail(self) -> None:
        """The detail strip (#849): the focused row's quick facts
        at the listing's bottom, painted from the standing rows
        and the storage cache. The strip hides while no row stands
        focused — the empty state owns that space — and starts
        hidden (#1179): the status line paints the empty state on
        its own timer and on a refused refresh, both before any
        paint here, and a strip showing beside ``No workspaces``
        was a blank two-line box. A screen going
        away under the timer or a worker leaves the query empty —
        teardown noise, not a crash."""
        try:
            strip = self.query_one("#detail", Static)
        except NoMatches:
            return
        row = self.focused_row()
        strip.display = row is not None
        if row is not None:
            strip.update(
                detail_strip(
                    row,
                    self.storage_used.get(row["id"]),
                    self.app.theme_variables,
                )
            )

    # -- the typeahead jump (#470 L4) ------------------------------------

    def action_search(self) -> None:
        """``/``: the typeahead over the list — typing a name moves
        the list's focus to the first row that starts with it."""
        self.app.push_screen(SearchScreen(self.jump_to))

    def jump_to(self, term: str) -> None:
        """Move the list's focus to the first row whose label
        starts with ``term`` (case-folded — the daemon's ids count
        beside their names); a term nothing matches names itself
        on the status line and the list keeps its place."""
        rows = self.rows_widget()
        if rows is None or not term:
            return
        wanted = term.casefold()
        for position, row in enumerate(self.rows):
            if workspace_label(row).casefold().startswith(wanted):
                rows.index = position
                return
        self.app.flash(flash_safe(f"no workspace starts with {term!r}"))

    # -- the focused row into actions ---------------------------------------

    def focused_row(self) -> dict | None:
        """The focused listing row's dict, or None when nothing is
        focused (an empty listing). A rebuild's swap window answers
        the row the swap returns to (#1179): the old list is gone
        and the fresh one not yet focused, and the press that
        lands there still has a row to act on. The stand-in answers
        before the list does: in the window's tail the fresh list
        stands registered with the top row highlighted — its mount
        event's doing — while the kept row is still a call away,
        and the list's own answer there is not the final one."""
        ws_id = self.swap_focus
        if ws_id is None:
            ws_id = focused_attr(self.rows_widget(), "workspace_id")
        if ws_id is None:
            return None
        return next((row for row in self.rows if row["id"] == ws_id), None)

    def action_open(self) -> None:
        """Enter: the focused workspace's page."""
        row = self.focused_row()
        if row is None:
            self.app.flash("no workspace focused")
            return
        self.app.push_screen(WorkspaceScreen(row))

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Enter on a row opens its workspace's page (the list owns
        the key — the binding is the same action for a focused
        footer walk)."""
        self.action_open()

    def action_refresh(self) -> None:
        self.refresh_rows()

    def action_secrets(self) -> None:
        """`e`: the secrets page (#431)."""
        self.app.push_screen(SecretsScreen())

    def action_start(self) -> None:
        """`s`: start the focused workspace."""
        self.run_worker(self.start_focused, exclusive=True)

    def action_stop(self) -> None:
        self.run_worker(self.stop_focused, exclusive=True)

    async def start_focused(self) -> None:
        """Boot the focused workspace."""
        await self.power_focused("start")

    async def stop_focused(self) -> None:
        """Power off the focused workspace."""
        await self.power_focused("stop")

    async def power_focused(self, verb: str) -> None:
        """Boot or power off the focused workspace; the flash names
        the outcome, the listing refreshes. A verb the row's own
        status makes pointless names the same client-side note the
        workspace page's dimmed row carries (#470 L5) — the
        refusal costs no round-trip and reads identically on both
        screens. A refused start opens the failure panel (#1139);
        a refused stop flashes. The reply's status lands on the
        standing row before the refresh flies (#1187)."""
        row = self.focused_row()
        if row is None:
            self.app.flash("no workspace focused")
            return
        note = action_note(verb, row["status"])
        if note is not None:
            self.app.flash(f"{action_label(verb)} skipped: {note}")
            return
        call = self.app.data.start if verb == "start" else self.app.data.stop
        reply = await guarded_power(
            self.app,
            verb,
            workspace_label(row),
            call(row["id"]),
            self.app.flash,
        )
        if reply is not None:
            self.land_power_reply(row["id"], reply["status"])
            self.app.flash(f"{escape(workspace_label(row))} {reply['status']}")
            self.refresh_rows()

    def land_power_reply(self, ws_id: str, status: str) -> None:
        """Write a power reply's status onto the standing row and
        repaint the rows and the detail strip from it (#1187): the
        row used to keep the prior status until the re-read landed,
        and the opposite key pressed in that window skipped against
        it. Found by id at reply time — a refresh may have swapped
        the rows in while the call flew. The refresh still follows:
        the reply carries the status alone (#912)."""
        standing = next((row for row in self.rows if row["id"] == ws_id), None)
        if standing is None:
            return
        standing["status"] = status
        self.paint_rows()
        self.paint_detail()

    def action_remove(self) -> None:
        """Ask, then delete the focused workspace and its data."""
        row = self.focused_row()
        if row is None:
            self.app.flash("no workspace focused")
            return
        question = (
            f"remove {workspace_label(row)} ({row['id']}) and all "
            "its persistent data?"
        )
        self.app.push_screen(
            ConfirmScreen(question, self.remove_answered(row))
        )

    def remove_answered(self, row: dict):
        """The confirmation's callback: a yes deletes, a no decides
        nothing."""

        async def answered(yes: bool) -> None:
            if not yes:
                return
            reply = await guarded_flash(
                self.app, "remove", self.app.data.remove(row["id"])
            )
            if reply is not None:
                self.app.flash(f"{escape(workspace_label(row))} deleted")
                self.refresh_rows()

        return answered

    def action_create(self) -> None:
        self.app.push_screen(CreateScreen(self.created))

    def action_image(self) -> None:
        """``i``: the image page (#565, #571) — the catalog and
        the published channel, the pick POSTed to the daemon's
        import endpoint, the modal holding the terminal through
        the download."""
        self.app.push_screen(ImagesScreen())

    async def created(self, body: dict | None) -> None:
        """The create form's callback: a body creates, a cancel
        (None) decides nothing. A refused create lands on the
        failure panel (#426) — a detail worth acting on outlives
        a five-second flash — and dismissing it returns here, to
        the list."""
        if body is None:
            return
        try:
            result = await self.app.data.create(body)
        except Exception as exc:
            self.app.push_screen(
                FailurePanel("create", body.get("name"), str(exc))
            )
            return
        self.app.flash(created_note(result))
        self.refresh_rows()

    def action_quit(self) -> None:
        self.app.exit()
