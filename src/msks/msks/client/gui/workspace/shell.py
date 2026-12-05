"""The window's workspace shell (#939, #945, #954): the stack
that swaps the two screens over one bridge — the workspaces
list and the workspace detail page
(:mod:`msks.client.gui.workspace`, the package's own init) —
the list's opened row swapping to the page, the page's back
returning. The shell hub (#954) lives here: the terminals
outlive the detail page, and the quit path closes every
session. The create dialog is the shell's own surface (#1011,
the listing's Add button's ask), and the bridge re-hold watch
(#1127) stands behind the whole stack: a listener that answers
a spawn this session made says the recovery once, and a
failure signal goes to the policy for its ruling.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time, and ``.app``'s
window path imports it lazily after its guards (#927), the
reachability the gate counts.
"""

from PySide6 import QtCore, QtWidgets

from ...bridge import GAVE_UP, became_running, bridge_serving, holder_lost
from ...frames import listing_frame
from ..bridge import Bridge
from ..create import CreateDialog
from ..rows import WINDOW_TITLE
from ..shells import ShellHub, shell_argv
from ..workspaces import WorkspaceList
from . import WorkspaceDetail

#: The re-hold rows read's key prefix (#1127): the shell's
#: flights on the bridge, one workspace per key — the answer
#: feeds the policy's spawn gate.
REHOLD_KEY = "rehold:"

#: The re-hold deferrals' poll, milliseconds (#1127): the
#: failure frames are edge-triggered, so a signal the window
#: swallowed waits as a mark — the shell's timer re-rules each
#: one whose window closed, exactly as a fresh signal would.
#: The TUI's own 1s tick drives its drain; the GUI carries this
#: timer because nothing else in it polls.
REHOLD_POLL_MS = 5000


class WorkspaceShell(QtWidgets.QStackedWidget):
    """The window's two screens (#939, #945, #954): the list
    and the detail page over one bridge — the list's opened row
    swaps to the page, the page's back returns. The shell hub
    (#954) lives here: the terminals outlive the detail page,
    and the quit path closes every session. ``key_setup_requested``
    carries the create dialog's **Set up a key…** (#1240) out to the
    landing, which owns the settings page's opener."""

    key_setup_requested = QtCore.Signal()

    def __init__(
        self,
        bridge: Bridge,
        terminal_cmd: list[str] | None = None,
        hub: ShellHub | None = None,
        dictation=None,
    ) -> None:
        super().__init__()
        self.bridge = bridge
        self.terminal_cmd = terminal_cmd
        self.hub = hub if hub is not None else ShellHub()
        self.listing = WorkspaceList(bridge, dictation)
        self.listing.opened.connect(self.open_detail)
        self.listing.shell_requested.connect(self.open_shell)
        # The listing's Add button (#1011): the create ask lands
        # here — the shell owns the bridge, so the create dialog
        # is the shell's own surface.
        self.listing.create_requested.connect(self.open_create)
        self.detail = WorkspaceDetail(bridge, self.hub, dictation)
        self.detail.back.connect(self.show_listing)
        self.detail.removed.connect(self.listing_removed)
        self.detail.shell_wanted.connect(self.open_shell)
        self.detail.external_wanted.connect(self.open_external)
        bridge.landed.connect(self.frame_landed)
        bridge.succeeded.connect(self.rehold_rows_landed)
        bridge.feed_dropped.connect(self.feed_dropped)
        bridge.feed_reconnected.connect(self.feed_back)
        bridge.feed_served.connect(self.feed_served)
        bridge.decider_rejected.connect(self.decider_refused)
        # The re-hold deferrals' poll (#1127): parented to the
        # shell, so the widget's teardown stops it with it.
        self.rehold_timer = QtCore.QTimer(self)
        self.rehold_timer.timeout.connect(self.drain_rehold)
        self.rehold_timer.start(REHOLD_POLL_MS)
        # The quit path closes every shell (#954): the window's
        # children never see a close event of their own, and a
        # session left open would outlive the loop that reads
        # its master. The window's own close reaches the shells
        # the same way (#1203), through the filter below.
        app = QtWidgets.QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.hub.shutdown)
            app.installEventFilter(self)
        self.addWidget(self.listing)
        self.addWidget(self.detail)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        """The window's close (#1203): every session ends before
        the window goes — the quit path's own shutdown run early
        for a window a torn-off shell would keep from being the
        last. The filter stands on the application: the shell's
        top-level window is whoever ends up holding it — the main
        window's strip here, a bare window in the suite — and it
        is read at the event, not at a parent change the shell may
        take before its window exists."""
        if event.type() == QtCore.QEvent.Type.Close and obj is self.window():
            self.hub.shutdown()
        return False

    def current_screen(self) -> WorkspaceList | WorkspaceDetail:
        """The screen the operator sees: the page when the stack
        shows it, the list otherwise — the stack's own two
        widgets, so one of them always stands."""
        if self.currentWidget() is self.detail:
            return self.detail
        return self.listing

    @QtCore.Slot(str)
    def open_shell(self, workspace_id: str) -> None:
        """A shell action named a workspace (#954, #974): the
        page takes the workspace if it has not already, then
        one more ssh connection opens — the Shells tab's strip
        takes the new subtab and the focus. The page's own open
        creates the first shell of a workspace with none
        standing, so a fresh open's action answers itself."""
        shows = (
            self.detail.workspace_id == workspace_id
            and self.currentWidget() is self.detail
        )
        if shows:
            self.hub.open_shell(workspace_id)
        elif self.hub.shells(workspace_id):
            self.open_detail(workspace_id)
            self.hub.open_shell(workspace_id)
        else:
            self.open_detail(workspace_id)

    @QtCore.Slot(str)
    def open_external(self, workspace_id: str) -> None:
        """The external-terminal action (#954, #972): the same
        shell the TUI's windowed shell action opens — the
        configured launcher with the ssh argv appended —
        detached, beside the running window. The screen the
        operator sees carries the notice (#972): the action
        lives on the detail page now. Without a launcher the
        notice names the setting (``terminal_open_cmd``); the
        GUI has no terminal of its own to hand the session."""
        screen = self.current_screen()
        if not self.terminal_cmd:
            screen.flash("set terminal_open_cmd to open external terminals")
            return
        argv = [*self.terminal_cmd, *shell_argv(workspace_id)]
        # PySide6's static startDetached answers (started, pid)
        # — the started flag alone decides the flash.
        ok, _pid = QtCore.QProcess.startDetached(argv[0], argv[1:])
        label = self.detail_label(workspace_id)
        if ok:
            screen.flash(f"opened an external terminal — {label}")
        else:
            screen.flash(f"the terminal launcher failed — {label}")

    def detail_label(self, workspace_id: str) -> str:
        """The workspace's label for a flash, the page's own
        stand-in when the list holds none."""
        model = self.listing.rows_by_id.get(workspace_id)
        return model.label if model else workspace_id

    @QtCore.Slot()
    def open_create(self) -> None:
        """The listing's Add button (#1011, the plus badge's
        action until the badge left the tab strip, #962): the
        create dialog atop the workspaces — the TUI's create
        popup's counterpart (#309) — a landed create refreshing
        the listing behind it; a cancel or a refusal decides
        nothing. The dialog's key notice (#1240) asks for the
        settings page through the shell's own signal."""
        dialog = CreateDialog(self.bridge, self)
        dialog.accepted.connect(self.listing.refresh)
        dialog.key_setup_requested.connect(self.key_setup_requested)
        dialog.exec()

    @QtCore.Slot(str)
    def open_detail(self, workspace_id: str) -> None:
        """The list opened a row (#945, #971): the page takes the
        workspace — its name in the window title, the label the
        list holds standing in until the row's own answer — and
        the page carries no header of its own."""
        model = self.listing.rows_by_id.get(workspace_id)
        label = model.label if model else workspace_id
        self.detail.open(workspace_id, label)
        self.name_window(label)  # the row's own answer refines it
        self.setCurrentWidget(self.detail)

    def name_window(self, label: str) -> None:
        """The window names the workspace on show (#971): the
        page's header is gone, and the window's own title bar is
        where the operator reads which workspace stands."""
        self.window().setWindowTitle(f"{WINDOW_TITLE} — {label}")

    def unname_window(self) -> None:
        """The window back to the plain title (#971): the list
        owns the window again."""
        self.window().setWindowTitle(WINDOW_TITLE)

    @QtCore.Slot()
    def show_listing(self) -> None:
        """The page returned (#945, #971): the list owns the
        window again, its title with it."""
        self.unname_window()
        self.setCurrentWidget(self.listing)

    @QtCore.Slot(object)
    def frame_landed(self, frame: dict) -> None:
        """One pushed frame (#946, #1019): the page takes it
        whatever screen owns the window — its own row filter
        decides the re-read, and its events tab is the frame's
        own record — and a listing-affecting frame refreshes
        the listing while it owns the window: the listing
        re-reads on the frames the daemon publishes, not on a
        standing tick, the TUI listing's own rule. A hidden
        screen re-reads at its next show. A bridge-relevant
        frame crosses to the re-hold watch first (#1127)."""
        self.bridge_frame(frame)
        self.detail.push_frame(frame)
        if listing_frame(frame) and self.currentWidget() is self.listing:
            self.listing.refresh()

    # -- the bridge re-hold watch (#1127) --------------------------------

    def bridge_frame(self, frame: dict) -> None:
        """One bridge-relevant frame to the shell's re-hold watch
        (#1127): a listener that answers a spawn this window's
        session made says the recovery once — the toast lands on
        the screen the operator sees — and a failure signal (the
        holder died, or a running start left none) goes to the
        policy for its ruling: a weigh is one rows read over the
        bridge, and the give-up line names the remedy the row's
        cause already carries. A boot another client makes opens
        the policy's window first (#1198): the running frame is a
        signal like any other, and the window holds it until the
        holder the booting client's start path leaves has had
        its time to connect."""
        serving = bridge_serving(frame)
        if serving is not None:
            self.note_reheld(serving)
            return
        running = became_running(frame)
        if running is not None:
            self.bridge.reholder.note_boot(running)
        lost = holder_lost(frame) or running
        if lost is not None:
            self.weigh_bridge_signal(lost)

    def note_reheld(self, workspace_id: str) -> None:
        """A listener came up (#1127): the one that answers a
        spawn this session made says the recovery once, on the
        screen the operator sees."""
        if self.bridge.reholder.serving(workspace_id):
            self.current_screen().flash(
                f"bridge re-held — {self.detail_label(workspace_id)}"
            )

    def weigh_bridge_signal(self, workspace_id: str) -> None:
        """One failure signal's ruling (#1127), landed: the
        shared path decides the give-up line or the rows read."""
        ruling = self.bridge.reholder.signal(workspace_id)
        self.land_ruling(workspace_id, ruling)

    def land_ruling(self, workspace_id: str, ruling: str | None) -> None:
        """One ruling's effect (#1127): the give-up line names
        the remedy the row's cause already carries, and a weigh
        is one rows read over the bridge."""
        if ruling is None:
            return
        if ruling == GAVE_UP:
            self.current_screen().flash(
                f"bridge not re-held — {self.detail_label(workspace_id)}; "
                "the row's cause names 'msks proxy hold'"
            )
            return
        self.bridge.call(
            REHOLD_KEY + workspace_id, "workspace_proxies", workspace_id
        )

    @QtCore.Slot()
    def drain_rehold(self) -> None:
        """The re-hold deferrals' drain (#1127): the failure
        frames are edge-triggered, so a signal the window
        swallowed waits as a mark — the poll re-rules each one
        whose window closed, exactly as a fresh signal would."""
        for workspace_id, ruling in self.bridge.reholder.take_due():
            self.land_ruling(workspace_id, ruling)

    @QtCore.Slot(str, object)
    def rehold_rows_landed(self, key: str, result: object) -> None:
        """One re-hold rows read's answer (#1127): the refreshed
        rows gate the spawn — a listening row means a holder
        stands and a failed row with another cause means a
        holder cannot serve it. Every other key belongs to the
        screens' own flights and decides nothing here. A refusal
        never lands on this slot (the bridge's ``failed`` signal
        carries it): the window stands, the row's cause stays
        visible, and the next signal weighs again."""
        if not key.startswith(REHOLD_KEY):
            return
        self.bridge.reholder.rehold(key[len(REHOLD_KEY) :], result or [])

    @QtCore.Slot(str)
    def feed_dropped(self, reason: str) -> None:
        """The events feed's drop (#946): the screen the operator
        sees flashes it, each retry re-telling — the outage's own
        heartbeat while it lasts. The flash runs its own span
        over the screens' daemon-down state without touching
        it: that state belongs to their refresh answers (#904,
        #1129), the standing outage's text returns when this
        flash's span ends, and a REST answer arriving over a
        still-down feed never reads as the feed's recovery."""
        screen = self.current_screen()
        screen.flash(f"the events feed dropped — {reason}")

    @QtCore.Slot()
    def feed_back(self) -> None:
        """The feed's recovery (#946): one flash says the frames
        flow again; the re-read is the serve poke's own — every
        connection that comes to serve refreshes the screen the
        operator sees, because frames published while no
        connection stood never landed."""
        screen = self.current_screen()
        screen.flash("the events feed reconnected")

    @QtCore.Slot()
    def feed_served(self) -> None:
        """A feed connection serves (#1019): the screen the
        operator sees re-reads — first connection included, not
        only reconnects — because frames published before the
        connection stood never landed. The screens' own opening
        reads and this re-read bracket the startup race: a
        frame published between a REST answer and the
        server-side subscribe misses the socket but shows in
        the re-read, whose REST answer postdates the
        subscribe. The poke fires on the connection itself,
        before any frame (#1129): a window opened while the
        daemon was down gets its listing re-read when the
        feed's dial finally connects, with no frame to wait
        for on an idle daemon. At a startup with the daemon up
        the poke lands under the opening read and is carried
        (#1129): a second listing read, and a second capacity
        report behind it, is the bracket's price."""
        self.current_screen().refresh()

    @QtCore.Slot(str)
    def decider_refused(self, reason: str) -> None:
        """The daemon refused the page's decider registration
        (#999): the reason flashes on the screen the operator
        sees — a workspace the daemon cannot resolve stays that
        way, so the link ended itself and one flash is the
        whole tell. The consent panel takes the surface over
        when the phase's later work docks it."""
        screen = self.current_screen()
        screen.flash(f"the decider registration was refused — {reason}")

    @QtCore.Slot(str)
    def listing_removed(self, workspace_id: str) -> None:
        """The page's workspace left the listing (#945, the
        TUI's close_removed shape): the list returns with the
        notice on its status line."""
        model = self.listing.rows_by_id.get(workspace_id)
        label = model.label if model else workspace_id
        # The row's read is a daemon answer: an outage standing
        # on the list resolves behind the notice, which keeps
        # the line (#776's mask).
        self.listing.resolve()
        self.listing.flash(f"{label} removed — closing its page")
        self.unname_window()
        self.setCurrentWidget(self.listing)
