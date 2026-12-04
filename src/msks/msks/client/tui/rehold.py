"""The listing's bridge re-hold watch (#1127): the mixin the
main screen composes. Each bridge-relevant frame the listing's
connection lands crosses here — a listener that answers a spawn
this session made says the recovery once, and a failure signal
(the holder died, or a running start left none) goes to the
app's re-hold policy for its ruling: a weigh starts the host's
own rows read (:meth:`weigh_rehold`, the daemon call the screen
keeps beside its other reads) that gates the spawn, and the
give-up line names the remedy the row's cause already carries.
The deferrals the policy's windows swallow drain on the host's
tick. A boot another client makes opens the policy's window
first (#1198), so the running frame waits for the holder the
booting client's start path leaves. The mixin reads its host the
way ``HelpKeys`` does — the app, the standing rows, the
connection — and owns no state of its own.
"""

from typing import TYPE_CHECKING

from textual.dom import DOMNode

from ..bridge import GAVE_UP, became_running, bridge_serving, holder_lost
from .consent_ui import flash_safe
from .link import AuditLink
from .rows import workspace_label
from .tree_app import TreeApp


class ReholdWatch:
    """The re-hold watch's methods over a listing screen (#1127):
    the connection's ``on_bridge`` callback, the rulings, and the
    tick's drain — :class:`~msks.client.tui.main_screen.MainScreen`
    composes them and provides the rows read, ``weigh_rehold``.
    A plain mixin, so its bindings list never reaches the screen
    and its workers start on the host. The seam it borrows is
    declared on the class — the app, the standing rows, the
    connection, the host's worker starter — annotation-only and
    checker-only: the host screen answers every member at
    runtime, and the watch owns no state of its own."""

    #: The tree app the host screen stands in.
    app: TreeApp

    #: The host's standing rows — the re-hold line's label read.
    rows: list[dict]

    #: The host's connection — a screen without one decides
    #: nothing (its signals land on the connection it would
    #: hold).
    link: AuditLink | None

    if TYPE_CHECKING:
        # The host's worker starter, borrowed for the checker: the
        # real method arrives through the host's Screen base (the
        # mixin itself is never a widget).
        run_worker = DOMNode.run_worker

    async def weigh_rehold(self, workspace_id: str) -> None:
        """One weighed signal's rows read — the host screen's own
        (MainScreen keeps the daemon call beside its other reads):
        the refreshed rows gate the spawn."""
        raise NotImplementedError  # pragma: no cover — abstract hook

    def bridge_frame(self, msg: dict) -> None:
        """One bridge-relevant frame to the app's re-hold watch
        (#1127): a listener that answers a spawn this session
        made says the recovery once, and a failure signal (the
        holder died, or a running start left none) goes to the
        policy for its ruling — a weigh runs the rows read, and
        the give-up line names the remedy the row's cause
        already carries. A boot another client makes opens the
        window first (#1198): its running frame is a signal like
        any other, and the window holds it until the holder the
        booting client's start path leaves has had its time to
        connect."""
        serving = bridge_serving(msg)
        if serving is not None:
            self.note_reheld(serving)
            return
        running = became_running(msg)
        if running is not None:
            self.app.data.reholder.note_boot(running)
        lost = holder_lost(msg) or running
        if lost is not None:
            self.weigh_bridge_signal(lost)

    def note_reheld(self, workspace_id: str) -> None:
        """A listener came up (#1127): the one that answers a
        spawn this session made says the recovery once, on the
        surface the operator stands on."""
        if self.app.data.reholder.serving(workspace_id):
            label = flash_safe(self.bridge_label(workspace_id))
            self.app.flash_standing(f"bridge re-held — {label}")

    def weigh_bridge_signal(self, workspace_id: str) -> None:
        """One failure signal's ruling (#1127), landed: the
        shared path decides the give-up line or the weigh."""
        ruling = self.app.data.reholder.signal(workspace_id)
        self.land_ruling(workspace_id, ruling)

    def land_ruling(self, workspace_id: str, ruling: str | None) -> None:
        """One ruling's effect (#1127): the give-up line names the
        remedy the row's cause already carries, and a weigh runs
        the rows read that gates the spawn."""
        if ruling is None:
            return
        if ruling == GAVE_UP:
            label = flash_safe(self.bridge_label(workspace_id))
            self.app.flash_standing(
                f"bridge not re-held — {label}; "
                "the row's cause names 'msks proxy hold'"
            )
            return
        self.run_worker(self.weigh_rehold(workspace_id), group="rehold")

    def watch_rehold(self) -> None:
        """The re-hold deferrals' drain (#1127): the failure
        frames are edge-triggered, so a signal the window
        swallowed waits as a mark — the tick re-rules each one
        whose window closed, exactly as a fresh signal would. A
        screen without its link decides nothing: the signals
        land on the connection it would hold."""
        if self.link is None:
            return
        for workspace_id, ruling in self.app.data.reholder.take_due():
            self.land_ruling(workspace_id, ruling)

    def bridge_label(self, workspace_id: str) -> str:
        """The workspace's label for a re-hold line: the standing
        row's, the id alone for one the listing does not hold."""
        row = next(
            (row for row in self.rows if row["id"] == workspace_id), None
        )
        return workspace_label(row) if row is not None else workspace_id
