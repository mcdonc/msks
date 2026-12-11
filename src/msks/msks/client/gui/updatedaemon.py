"""The update window and the version pair's controller (#1461):
the Settings page's Update-daemon action and the pair it reads.

The controller (:class:`VersionPair`) stands over the window's
whole life, retargeted at each landing: it re-reads the
daemon's ``/health`` word on every landing and every serve
cycle, and its ``skew_landed`` signal drives both surfaces the
issue names — the connection bar's marker and the Settings
page's pair row with the Update button. The window
(:class:`UpdateDialog`) is one modal dialog over the main
window with two pages: the confirmation names the pair, the
running workspaces that stop and start again, and the wheel the
update installs; the progress page paints the update flow's
rows in the onboarding's own row shape, the phases' streamed
lines beside them. Closing mid-phase sets the runner's stop
flag and the flow cancels cleanly; the update is idempotent,
so the next open finishes what a close left standing.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time, and the window
path loads it beside its Qt-bearing siblings.
"""

from __future__ import annotations

import os
from pathlib import Path

from PySide6 import QtCore, QtWidgets

from ..hostsetup_macos import VM_NAME
from ..hostsetup_macos.appflow import bundled_wheel
from ..hostsetup_macos.update import PHASE_NAMES, UpdateFlow
from ..hostsetup_macos.vm import forward_host_port, resolved_port
from . import skew
from .flowdialog import FlowDialog
from .onboarding import PhaseSlots, Row, SignalSink, Worker

#: The bridge call's key for the pair's health read (#1461):
#: the controller answers only its own key, whatever else
#: shares the bridge.
SKEW_KEY = "version-skew"

#: The bridge call's key for the restore row's starts (#1461):
#: one flight per workspace, the flow reading the futures the
#: bridge hands back — the key routes nothing.
RESTORE_KEY = "update-restore"

#: How long the restore row waits on one workspace's start
#: (#1461): the start route makes two sequential requests (the
#: boot's POST, then the proxies' GET), each with the shared
#: 120s read budget, so the wait clears past both — the route's
#: own refusal lands first, never the wait's own timeout.
START_TIMEOUT_S = 300.0

#: The window's own title (#1461).
TITLE = "Update the daemon"

#: The confirmation's pair line (#1461): what the update brings
#: the daemon to.
PAIR_LINE = "The update brings the daemon to {mine}, this app's version."

#: The confirmation's pair line when the standing word is known
#: (#1461): both words named, the direction plain.
PAIR_FROM_LINE = (
    "The update brings the daemon from {theirs} to {mine}, this app's version."
)

#: The confirmation's workspaces line (#1461): the running rows
#: stop for the update and start again when it finishes — the
#: update's own promise, the words the operator confirms.
ONE_WORKSPACE_LINE = (
    "1 running workspace stops for the update and starts again "
    "when it finishes."
)

#: The confirmation's workspaces line for several rows
#: (#1461).
MANY_WORKSPACES_LINE = (
    "{count} running workspaces stop for the update and start "
    "again when it finishes."
)

#: The confirmation's line when nothing runs (#1461).
NO_WORKSPACES_LINE = "No workspace runs, so nothing stops for the update."

#: The confirmation's wheel line (#1461): the carried wheel the
#: update installs — the PyPI release the version names is never
#: the update's path.
WHEEL_LINE = (
    "The update installs the wheel this app carries ({name}) "
    "and restarts the daemon's unit."
)

#: The one button's two words: Update on the confirmation page,
#: Cancel while the update runs, Close after it lands.
UPDATE_TEXT = "Update"
CANCEL_TEXT = "Cancel"
CLOSE_TEXT = "Close"


def managed_url() -> str:
    """The managed VM's own dial (#1461): the forward's URL,
    ``https://127.0.0.1:<port>`` — the daemon the update's
    bootstrap restarts and the restore row starts through."""
    port = resolved_port(None, forward_host_port(VM_NAME))
    return f"https://127.0.0.1:{port}"


def standing_dial() -> str:
    """The window's standing dial as the environment holds it
    (#1461): the URL a launch materialized or a picker pick
    wrote, trimmed the way the client's own env seam trims it.
    Read directly (the env module sits at the fan-in ceiling),
    the connection presenter's own precedent."""
    return (os.environ.get("MSKSC_URL", "") or "").rstrip("/")


def update_ground() -> bool:
    """Whether the update's ground stands (#1461): a wheel in
    hand, and the window's standing dial the managed VM's own
    forward — the one daemon the bootstrap updates, the verify
    pass waits for, and the restore row starts through. A
    window re-dialed to another daemon keeps the pair row's own
    facts and never offers this VM's update: the action would
    stop this VM's workspaces while reading and starting
    another daemon's rows."""
    return bundled_wheel() is not None and standing_dial() == managed_url()


def start_through(bridge, workspace: str) -> str | None:
    """One workspace's start through the bridge (#1461): the
    update flow's restarter seam, blocked until the start lands
    (the route's answer awaits the launch) or the wait's own
    budget ends. None on a start that landed; the refusal's own
    text otherwise. The bridge's call is threadsafe by design,
    so the update's worker thread may drive it."""
    future = bridge.call(RESTORE_KEY, "start", workspace)
    if future is None:
        return "the GUI's bridge is stopped"
    try:
        future.result(timeout=START_TIMEOUT_S)
    except TimeoutError:
        # The empty word of the builtin's own str() names nothing
        # (#1461 review): the wait's timeout carries its own.
        return f"the start did not answer within {START_TIMEOUT_S:.0f}s"
    except Exception as exc:
        return str(exc)
    return None


class VersionPair(QtCore.QObject):
    """The window's version-pair state (#1461): one controller
    over the window's whole life, retargeted at each landing's
    bridge. It re-reads the daemon's health word on every
    landing and every serve cycle — the feed's reconnect after
    a daemon restart among them, so a finished update clears the
    marker from the daemon's own answer — and each word that
    lands crosses as ``skew_landed(word)``, the empty never
    riding (an answer without a word is the probe's silence, and
    the standing pair keeps). The surfaces that paint connect to
    the signal: the connection bar's marker, the Settings page's
    pair row and Update button."""

    #: One health answer landed (#1461): the daemon's version
    #: word — agreeing or not, the surfaces decide.
    skew_landed = QtCore.Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.bridge = None
        self.pending = False

    def retarget(self, bridge) -> None:
        """A landed tree (#1461): the fresh bridge's answers and
        serve pokes drive the pair's reads, the stopped tree's
        hooks let go first — the unlock flow's own rule, so a
        retired bridge's late answer lands on no one. The first
        read goes out at once, before any serve cycle fires."""
        if self.bridge is not None:
            self.bridge.succeeded.disconnect(self.on_succeeded)
            self.bridge.failed.disconnect(self.on_failed)
            self.bridge.feed_served.disconnect(self.read)
        self.bridge = bridge
        self.pending = False
        bridge.succeeded.connect(self.on_succeeded)
        bridge.failed.connect(self.on_failed)
        bridge.feed_served.connect(self.read)
        self.read()

    def read(self) -> None:
        """One health ask (#1461): a read already out asks
        nothing — the answer re-arms it, the one-flight rule the
        listing's own reads take."""
        if self.pending or self.bridge is None:
            return
        self.pending = True
        self.bridge.call(SKEW_KEY, "health")

    def on_succeeded(self, key: str, result: object) -> None:
        """The health answer landed: the daemon's word out of the
        document, the pair's answer crossing when one stands. A
        document with no word is the probe's silence — the
        standing pair keeps, the next serve cycle re-asks."""
        if key != SKEW_KEY:
            return
        self.pending = False
        word = skew.daemon_word(result if isinstance(result, dict) else None)
        if word is not None:
            self.skew_landed.emit(word)

    def on_failed(self, key: str, failure: object) -> None:
        """The health ask refused: the probe's own silence — the
        standing pair keeps, and the next serve cycle re-asks.
        The refusal names nothing on any screen: the daemon-down
        state the listing itself owns is the outage's own
        surface."""
        if key != SKEW_KEY:
            return
        self.pending = False


def workspaces_line(count: int) -> str:
    """The confirmation's workspaces line for one count
    (#1461): one row its own singular line, several their count,
    and none its own line."""
    if not count:
        return NO_WORKSPACES_LINE
    if count == 1:
        return ONE_WORKSPACE_LINE
    return MANY_WORKSPACES_LINE.format(count=count)


def pair_lines(theirs: str | None, flow: UpdateFlow) -> list[str]:
    """The confirmation's lines (#1461): the pair, the running
    workspaces that stop and start again, and the wheel the
    update installs — everything the operator confirms, named
    before anything runs."""
    mine = skew.app_version()
    lines = []
    if theirs:
        lines.append(PAIR_FROM_LINE.format(theirs=theirs, mine=mine))
    else:
        lines.append(PAIR_LINE.format(mine=mine))
    lines.append(workspaces_line(len(flow.planned())))
    if flow.wheel:
        lines.append(WHEEL_LINE.format(name=Path(flow.wheel).name))
    return lines


class UpdateDialog(PhaseSlots, FlowDialog):
    """The update window (#1461): the confirmation page that
    names the pair, the workspaces, and the wheel, and the
    progress page that drives the flow. A close mid-phase sets
    the flow's stop flag — the running command terminates and
    the rows after it never run. Every row is idempotent, so the
    next open re-runs the update and lands what a close left
    standing."""

    #: The progress page's one button's running word, and the
    #: worker thread's own name (#1461).
    cancel_word = CANCEL_TEXT
    thread_name = "msks-update"

    def __init__(
        self,
        parent=None,
        *,
        flow: UpdateFlow | None = None,
        theirs: str | None = None,
    ) -> None:
        super().__init__(parent, title=TITLE)
        self.flow = flow if flow is not None else UpdateFlow()
        self.theirs = theirs
        self.seat_pages(self.build_confirm(), self.build_progress())

    # --- the confirmation page ------------------------------------------

    def build_confirm(self) -> QtWidgets.QWidget:
        """The page that names what the update does before
        anything runs: the pair, the running workspaces that
        stop and start again, the wheel the update installs, and
        Cancel beside Update."""
        confirm = QtWidgets.QWidget(self)
        rows = QtWidgets.QVBoxLayout(confirm)
        self.confirm_labels: list[QtWidgets.QLabel] = []
        for text in pair_lines(self.theirs, self.flow):
            label = QtWidgets.QLabel(text, confirm)
            label.setWordWrap(True)
            rows.addWidget(label)
            self.confirm_labels.append(label)
        self.update_button = QtWidgets.QPushButton(UPDATE_TEXT, confirm)
        self.update_button.clicked.connect(self.begin)
        cancel = QtWidgets.QPushButton(CANCEL_TEXT, confirm)
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self.update_button)
        rows.addLayout(buttons)
        return confirm

    # --- the progress page ----------------------------------------------

    def build_progress(self) -> QtWidgets.QWidget:
        """The page the update runs on: one row per phase over the
        shared construction's streamed lines and one button — the
        onboarding window's own row shape."""
        rows = QtWidgets.QVBoxLayout()
        self.rows = {name: Row(name) for name in PHASE_NAMES}
        for name in PHASE_NAMES:
            rows.addWidget(self.rows[name])
        return self.progress_page(rows)

    def begin(self) -> None:
        """Run the update on a worker thread: the wiring armed
        and the worker wired over the shared construction's
        thread."""
        self.arm()
        self.launch(self.wire_worker())

    def wire_worker(self) -> Worker:
        """The worker the thread drives, its signals connected to
        this dialog's slots — the phase event shape the
        onboarding window's own Worker carries."""
        worker = Worker()
        worker.phase_started.connect(self.on_started)
        worker.phase_done.connect(self.on_done)
        worker.line.connect(self.on_line)
        worker.flow_finished.connect(self.on_finished)
        return worker

    def arm(self) -> None:
        """The wiring the thread reads, landed before it starts:
        the runner's stop flag tied to this dialog's close."""
        self.flow.runner.stop = self.cancel.is_set

    def drive(self, worker: Worker) -> None:
        """The update flow over the signal sink."""
        self.flow.run(SignalSink(worker))

    def internal_error(self, worker: Worker, exc: Exception) -> None:
        """A raising flow ends the run as a failure whose reason
        lands in the detail's stream — never a thread that dies
        silent."""
        worker.flow_finished.emit(False, None)
        worker.line.emit("the flow", f"an internal error: {exc}")

    def on_finished(self, ok: bool, failed: object) -> None:
        """The flow ended: the one button turns Close. Success
        remembers itself for the caller — the Settings page
        repaints the pair over the answer — and a failure or a
        stop leaves the remedy in the detail for the read."""
        self.landed = True
        self.succeeded = ok
        self.action.setText(CLOSE_TEXT)
