"""The onboarding window (#1457): the first run with no
terminal, no Homebrew, no sudo.

One modal dialog over the main window, a row per phase with its
status glyph and streamed lines, and Resume from a failed
phase. The phases run on a worker thread — the GUI never blocks
on them — driven through the #1455 seam by
:mod:`msks.client.hostsetup_macos.appflow`; closing the window
mid-phase sets the runner's stop flag and the phase cancels
cleanly, the state remembering the row for the resume.

The module also hosts the window path's onboarding hooks —
:func:`offer_onboarding` (the dialog's open and the successful
run's re-dial) and the two seating helpers that wire the first
outage and the picker's menu entry — the wiring for the window
this module owns (#1457's hooks, moved home when app.py
crossed the lines ceiling).

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time, and the window
path loads it beside its Qt-bearing siblings.
"""

from __future__ import annotations

import sys
import threading

from PySide6 import QtCore, QtWidgets

from ..hostsetup_macos import MANAGED_ALIAS, Outcome, appflow
from ..hostsetup_macos.appflow import PHASE_NAMES, AppFlow

#: The status glyphs a row carries: the running arrow, the done
#: check, the failed cross, the stood-down dash — and nothing
#: for pending (#1475): a column of circles read as clickable
#: controls on the first-run screen, so the pending row paints
#: no glyph at all; the empty column and the row's own word
#: carry the "nothing has happened yet".
PENDING = ""
RUNNING = "➜"
DONE = "✓"
FAILED = "✗"
SKIPPED = "–"

#: The status words beside the glyphs.
WORDS = {
    None: "pending",
    Outcome.DONE: "done",
    Outcome.FAILED: "failed",
    Outcome.SKIPPED: "skipped",
}

#: The window's own title.
TITLE = "Set up this Mac for msks"

#: The terminal-command checkbox's label (#1458): the row's own
#: offer, on by default.
COMMAND_LABEL = "Also install the msks command for the terminal"

#: How many lines the streamed detail keeps, the tail the window
#: shows: the phases' lines are the CLI's own progress words,
#: minutes-long in the VM phases — the tail proves the run is
#: alive without holding every line the phase printed.
DETAIL_LINES = 200


#: The outcome values a row's paint takes, by the state's
#: own word — the resume painting's one table (#1457).
PAINTS = {
    Outcome.DONE.value: (DONE, WORDS[Outcome.DONE]),
    Outcome.SKIPPED.value: (SKIPPED, WORDS[Outcome.SKIPPED]),
    Outcome.FAILED.value: (FAILED, WORDS[Outcome.FAILED]),
}


def resume_paints(state: dict) -> list:
    """The rows a standing state paints, as ``(name, (glyph,
    word))`` pairs — the rows the last run left behind, the
    pending ones left for the run itself."""
    phases = state.get("phases", {})
    return [
        (name, PAINTS[phases[name]])
        for name in PHASE_NAMES
        if phases.get(name) in PAINTS
    ]


class Worker(QtCore.QObject):
    """The flow's thread-side voice (#1457): the worker thread
    runs :class:`AppFlow` with the :class:`SignalSink` over this
    object, and every event crosses to the GUI thread as a
    queued signal — PySide6 queues cross-thread emits, so the
    window paints while the minutes-long phases run."""

    phase_started = QtCore.Signal(str)
    phase_done = QtCore.Signal(str, object, object)
    line = QtCore.Signal(str, str)
    flow_finished = QtCore.Signal(bool, object)


class SignalSink:
    """The events sink a flow writes through on its own thread:
    one event in, one cross-thread signal out — the GUI's slots
    answer them on the window's thread. The update window's
    flow drives the same event shape, and imports this sink
    with the Worker and Row it adapts (#1461)."""

    def __init__(self, worker: Worker) -> None:
        self.worker = worker

    def phase_started(self, phase: str) -> None:
        self.worker.phase_started.emit(phase)

    def phase_done(
        self, phase: str, outcome: Outcome, remedy: str | None
    ) -> None:
        self.worker.phase_done.emit(phase, outcome, remedy)

    def line(self, phase: str, text: str) -> None:
        self.worker.line.emit(phase, text)

    def flow_finished(self, ok: bool, failed: str | None) -> None:
        self.worker.flow_finished.emit(ok, failed)


class Row(QtWidgets.QWidget):
    """One phase's row: the status glyph, the phase's name, and
    the status word beside it. Plain labels in a box layout —
    the row paints its own state on the calls the window
    makes."""

    def __init__(self, phase: str, parent=None) -> None:
        super().__init__(parent)
        self.phase = phase
        self.glyph = QtWidgets.QLabel(PENDING)
        self.glyph.setFixedWidth(20)
        self.name = QtWidgets.QLabel(phase)
        self.word = QtWidgets.QLabel(WORDS[None])
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.glyph)
        layout.addWidget(self.name)
        layout.addStretch(1)
        layout.addWidget(self.word)

    def paint_state(self, glyph: str, word: str) -> None:
        """One row's state, painted: the glyph and the word."""
        self.glyph.setText(glyph)
        self.word.setText(word)


class PhaseSlots:
    """The phase-painting slots a flow dialog's rows take
    (#1461's extraction): the dialog that drives a phase-shaped
    flow mixes these in beside its own construction — the
    onboarding window and the update window, one row per phase
    each. The contract the mixin reads: ``rows``, the phase's
    name keyed to its :class:`Row`, and ``detail``, the streamed
    lines' tail."""

    rows: dict[str, Row]
    detail: QtWidgets.QPlainTextEdit

    def on_started(self, phase: str) -> None:
        """One phase began: its row turns running, its lines the
        detail's stream."""
        self.rows[phase].paint_state(RUNNING, "running")

    def on_done(self, phase: str, outcome: Outcome, remedy: object) -> None:
        """One phase landed: its row's glyph and word, the
        refusal's remedy beside the phase's own lines when it
        refused."""
        glyph = {
            Outcome.DONE: DONE,
            Outcome.FAILED: FAILED,
            Outcome.SKIPPED: SKIPPED,
        }[outcome]
        self.rows[phase].paint_state(glyph, WORDS[outcome])
        if remedy is not None:
            self.detail.appendPlainText(f"{phase}: {remedy}")

    def on_line(self, phase: str, text: str) -> None:
        """One progress line from the running phase: appended to
        the tail, the window's proof it is alive."""
        self.detail.appendPlainText(text)


class OnboardingDialog(PhaseSlots, QtWidgets.QDialog):
    """The first-run flow's window (#1457): a row per phase, the
    streamed lines of the running one, and Resume from the
    phase that refused.
    A close mid-phase sets the flow's stop flag — the running
    command terminates and the state keeps the row for the next
    open. On success the dialog closes and the caller re-dials
    the main window over the config the flow wrote."""

    def __init__(
        self,
        parent=None,
        *,
        flow: AppFlow | None = None,
        resume_row: int | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(TITLE)
        self.setModal(True)
        self.flow = flow if flow is not None else AppFlow()
        self.resume_row = resume_row
        self.cancel = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.worker: Worker | None = None
        self.succeeded = False
        self.rows = {name: Row(name, self) for name in PHASE_NAMES}
        self.command = QtWidgets.QCheckBox(COMMAND_LABEL, self)
        self.command.setChecked(True)
        self.detail = QtWidgets.QPlainTextEdit(self)
        self.detail.setReadOnly(True)
        self.detail.setMaximumBlockCount(DETAIL_LINES)
        self.start = QtWidgets.QPushButton("Start")
        self.start.setDefault(True)
        self.quit = QtWidgets.QPushButton("Quit")
        self.start.clicked.connect(self.begin)
        self.quit.clicked.connect(self.reject)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.quit)
        buttons.addWidget(self.start)
        rows = QtWidgets.QVBoxLayout()
        for name in PHASE_NAMES:
            rows.addWidget(self.rows[name])
        rows.addWidget(self.command)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(rows)
        layout.addWidget(self.detail, stretch=1)
        layout.addLayout(buttons)
        self.paint_resume()

    def paint_resume(self) -> None:
        """The rows the last run left behind, painted from the
        flow's state — a half-finished onboarding opens with its
        done rows standing and its failed row named, so the
        window answers the state before Start is pressed."""
        state = self.flow.state.doc
        for name, paint in resume_paints(state):
            self.rows[name].paint_state(*paint)
        failed = state.get("failed")
        if failed in PHASE_NAMES:
            # A stale file (a hand edit, a future version's row
            # names) never crashes the paint: the membership
            # check the resume index already makes.
            self.start.setText("Resume")
            self.rows[failed].paint_state(FAILED, WORDS[Outcome.FAILED])

    def begin(self) -> None:
        """Start (or resume) the flow on a worker thread: the
        runner's stop flag tied to this dialog's close, the
        events crossing as queued signals, and the buttons
        standing down while it runs. The command checkbox rides
        into the flow before the thread starts — the choice the
        Terminal-command row reads (#1458)."""
        self.flow.install_command = self.command.isChecked()
        self.start.setEnabled(False)
        self.detail.clear()
        self.worker = Worker()
        self.worker.phase_started.connect(self.on_started)
        self.worker.phase_done.connect(self.on_done)
        self.worker.line.connect(self.on_line)
        self.worker.flow_finished.connect(self.on_finished)
        self.flow.runner.stop = self.cancel.is_set
        self.worker_thread = threading.Thread(
            target=self._drive, daemon=True, name="msks-onboarding"
        )
        self.worker_thread.start()

    def _drive(self) -> None:
        """The worker thread's body: the flow over the signal
        sink, its exceptions the thread's own — a raising flow
        ends the run as a failure the window names, never a
        thread that dies silent."""
        worker = self.worker
        assert worker is not None  # begin set it before the start
        try:
            self.flow.run(SignalSink(worker), from_row=self.resume_row)
        except Exception as exc:  # the thread must not die silent
            worker.flow_finished.emit(False, None)
            worker.line.emit("the flow", f"an internal error: {exc}")

    def on_finished(self, ok: bool, failed: object) -> None:
        """The flow ended: success accepts the dialog (the caller
        re-dials), a failure stands the Resume button back up —
        the state's failed row the next begin re-runs from. The
        first row's refusal is the machine's own fact (an Intel
        Mac, an old macOS): there is nothing to resume, so only
        Quit stands."""
        if ok:
            self.succeeded = True
            self.accept()
            return
        name = failed if isinstance(failed, str) else None
        if name == PHASE_NAMES[0]:
            self.start.setEnabled(False)
            return
        self.start.setText("Resume")
        self.start.setEnabled(True)

    def reject(self) -> None:
        """The window closing on the operator's own path: the
        stop flag set — the running command terminates at the
        flag's next poll — and the platform's own close under
        it."""
        self.cancel.set()
        super().reject()


def offer_onboarding(window, connections, landing) -> None:
    """Open the onboarding window (#1457) over the main window:
    the modal flow the first run takes — a row per phase, the
    streamed lines, Resume from a refusal — and a successful
    run re-dials over the config it wrote: the managed alias
    the flow landed is the connection the fresh tree dials,
    exactly the pick the operator could make by hand. A run
    that ended any other way leaves the standing tree alone —
    the outage it showed stands, and the picker's menu entry
    stays as the route back in."""
    dialog = OnboardingDialog(window)
    try:
        dialog.exec()
        if dialog.succeeded:
            redial_managed(window, connections, landing)
    finally:
        # Repeated opens never accumulate dead dialogs: the
        # modal loop ends here and the dialog leaves with it
        # (the window's own close takes whatever stands).
        dialog.deleteLater()


def redial_managed(window, connections, landing) -> None:
    """The successful run's re-dial (#1457): the managed alias
    the client-config phase landed — the connection the fresh
    tree dials, exactly the pick the operator could make by
    hand. A config that landed no alias the menu can name (the
    phase's own kept-config arm) flashes the listing instead,
    the operator told to relaunch rather than left on a dead
    tree."""
    for row in connections.presets():
        if row.name == MANAGED_ALIAS:
            landing.reconnect(row)
            return
    listing = landing.tree.get("shell")
    if listing is not None:
        listing.flash(
            "the setup finished, but the connection menu carries no "
            "msksd-vm entry to dial — relaunch the app"
        )


def seat_app_onboarding(window, conf, connections, landing, tree) -> None:
    """The onboarding hooks (#1457) on the one platform whose
    app owns the setup: the macOS app alone — every other
    platform's window keeps its listing plain."""
    if sys.platform == "darwin":
        seat_onboarding(window, conf, connections, landing, tree)


def seat_onboarding(window, conf, connections, landing, tree: dict) -> None:
    """The onboarding hooks the window path takes (#1457): the
    first unanswered refresh opens the flow when no finished
    install stands — the app opens so the refusal it may end in
    reads — and the picker's **Set up this Mac…** entry re-opens
    it any time after. The startup hook fires once per window;
    a finished install never sees it again while the daemon
    answers, the outage that breaks later answered by the menu
    entry alone.

    The wiring rides every landing: the opener lands in
    ``tree["onboarding"]`` and :func:`wire_tree` applies it to
    each fresh tree, so a re-dial's new listing carries the
    offer too. The dialog itself opens deferred — a
    zero-interval timer, never inside the failure's own
    emission — and one at a time: a modal loop that re-entered
    the emission would stack itself on every failure that
    landed inside it."""
    opened: list[bool] = []
    standing: list[bool] = []

    def offer() -> None:
        if standing:
            return
        standing.append(True)
        try:
            offer_onboarding(window, connections, landing)
        finally:
            standing.clear()

    def on_outage() -> None:
        if opened:
            return
        opened.append(True)
        if appflow.finished():
            # A working install broke: the menu entry is the
            # route, never the auto-open.
            return
        if appflow.machine_configured() and not (
            appflow.state_stands_unfinished()
        ):
            # A machine that names a daemon — the CLI's own
            # install, an onboarding that wrote its config and
            # finished — keeps the main window plain (#1457's
            # present-config acceptance); the half-finished
            # state beside the config is the resume's own
            # marker, and it auto-opens.
            return
        # The timer is the window's own (#1457): scoped to the
        # parent, a destroyed window severs the pending open the
        # way every window-scoped callback is severed — a retired
        # tree's late outage cannot open a dialog over a window
        # that is gone.
        QtCore.QTimer.singleShot(0, window, offer)

    def wire(shell) -> None:
        shell.listing.daemon_outage.connect(on_outage)
        shell.listing.connection.setup_requested.connect(offer)

    tree["onboarding"] = wire
