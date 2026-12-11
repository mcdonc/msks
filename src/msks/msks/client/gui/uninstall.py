"""The uninstall window (#1460): the Settings page's removal
action.

One modal dialog over the main window, two pages: the
confirmation page lists every item the removal will take, each
with its path and size, the client-config checkbox off by
default, and the typed-name confirmation the VM's row requires —
the workspace disks go with it, so a click alone never takes
them. **Remove** runs the flow on a worker thread (the GUI never
blocks on it) and the progress page paints a row per item as it
lands, the spawned limactl's output streaming beside them; the
flow's summary names what remains by hand. Closing mid-removal
sets the runner's stop flag and the flow cancels cleanly.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time, and the window
path loads it beside its Qt-bearing siblings.
"""

from __future__ import annotations

import threading

from PySide6 import QtCore, QtWidgets

from ..hostsetup_macos import VM_NAME, Outcome
from ..hostsetup_macos.uninstall import (
    ITEM_NAMES,
    UninstallFlow,
    item_line,
    kept_lines,
)

#: The window's own title (#1460): the Settings page's button
#: carries the same words.
TITLE = "Remove msks from this Mac"

#: The status glyphs a progress row carries: nothing for pending
#: (#1475's own rule — a column of circles reads as clickable
#: controls), the running arrow, the done check, the failed
#: cross, the stood-down dash.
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

#: The running row's word, the one state the outcomes table
#: cannot carry (it is not an outcome).
RUNNING_WORD = "running"

#: The typed-name row's label: the VM's own name is the
#: confirmation (#1460) — the workspace disks go with it.
TYPED_LABEL = f"Type {VM_NAME} to confirm the VM's removal:"

#: The client-config checkbox's label (#1460), and the note that
#: says why it stands off: the msks command on this Mac may
#: still read the tree.
CONFIG_LABEL = (
    "Also remove the client config: msks.yaml, the CA, and the token"
)
CONFIG_NOTE = "off by default: the msks command on this Mac may still use it"

#: The one button's two words: Cancel while the removal runs,
#: Close after it lands.
CANCEL_TEXT = "Cancel"
CLOSE_TEXT = "Close"

#: The confirmation's own verb, the button the typed field
#: gates.
REMOVE_TEXT = "Remove"

#: How many lines the progress detail keeps, the tail the window
#: shows — the same cap the onboarding window holds: the removal's
#: lines are few, but a limactl that talks keeps the window's
#: memory bounded the way every stream in the GUI stays.
DETAIL_LINES = 200


class Worker(QtCore.QObject):
    """The flow's thread-side voice: the worker thread runs
    :class:`UninstallFlow` with the :class:`_SignalSink` over
    this object, and every event crosses to the GUI thread as a
    queued signal — PySide6 queues cross-thread emits, so the
    window paints while the VM's deletion runs."""

    item_started = QtCore.Signal(str)
    item_done = QtCore.Signal(str, object, str)
    line = QtCore.Signal(str)
    flow_finished = QtCore.Signal(bool, str)


class _SignalSink:
    """The events sink the flow writes through on its own
    thread: one event in, one cross-thread signal out — the
    GUI's slots answer them on the window's thread."""

    def __init__(self, worker: Worker) -> None:
        self.worker = worker

    def item_started(self, name: str) -> None:
        self.worker.item_started.emit(name)

    def item_done(self, name: str, outcome: Outcome, note: str) -> None:
        self.worker.item_done.emit(name, outcome, note)

    def line(self, text: str) -> None:
        self.worker.line.emit(text)

    def flow_finished(self, ok: bool, summary: str) -> None:
        self.worker.flow_finished.emit(ok, summary)


class ResultRow(QtWidgets.QWidget):
    """One removal's row: the status glyph, the item's name, and
    the note the removal left — the removed paths, the skip's
    reason, or the failure's by-hand word. Plain labels in a box
    layout; the row paints its own state on the calls the window
    makes."""

    def __init__(self, name: str, parent=None) -> None:
        super().__init__(parent)
        self.glyph = QtWidgets.QLabel(PENDING)
        self.glyph.setFixedWidth(20)
        self.name = QtWidgets.QLabel(name)
        self.note = QtWidgets.QLabel(WORDS[None])
        self.note.setWordWrap(True)
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.glyph)
        layout.addWidget(self.name)
        layout.addStretch(1)
        layout.addWidget(self.note)

    def paint_state(self, glyph: str, note: str) -> None:
        """One row's state, painted: the glyph and the note."""
        self.glyph.setText(glyph)
        self.note.setText(note)


class RemoveDialog(QtWidgets.QDialog):
    """The removal window (#1460): the confirmation page that
    names every item, and the progress page that drives them. A
    close mid-removal sets the flow's stop flag — the running
    command terminates and the rows after it never run. Every
    item is idempotent, so the next open re-runs the removal
    and lands what a close left standing."""

    def __init__(
        self,
        parent=None,
        *,
        flow: UninstallFlow | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(TITLE)
        self.setModal(True)
        self.flow = flow if flow is not None else UninstallFlow()
        self.cancel = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.worker: Worker | None = None
        self.landed = False
        self.succeeded = False
        self.items = self.flow.plan()
        self.stack = QtWidgets.QStackedWidget(self)
        self.stack.addWidget(self.build_confirm())
        self.stack.addWidget(self.build_progress())
        page = QtWidgets.QVBoxLayout(self)
        page.addWidget(self.stack)

    # --- the confirmation page ------------------------------------------

    def build_confirm(self) -> QtWidgets.QWidget:
        """The page that names every item before anything is
        deleted: one row per plan item with its path and size,
        the warning lines under the rows that carry them, the
        kept lines, the config checkbox with its note, the
        typed-name field, and Cancel beside a Remove that stands
        dark until the field reads the VM's name."""
        confirm = QtWidgets.QWidget(self)
        rows = QtWidgets.QVBoxLayout(confirm)
        self.plan_labels: list[QtWidgets.QLabel] = []
        self.warning_labels: list[QtWidgets.QLabel] = []
        for item in self.items:
            label = QtWidgets.QLabel(item_line(item), confirm)
            label.setWordWrap(True)
            rows.addWidget(label)
            self.plan_labels.append(label)
            if item.warning is not None:
                warn = QtWidgets.QLabel(item.warning, confirm)
                warn.setWordWrap(True)
                rows.addWidget(warn)
                self.warning_labels.append(warn)
        kept = QtWidgets.QLabel("\n".join(kept_lines()), confirm)
        kept.setWordWrap(True)
        rows.addWidget(kept)
        self.kept_label = kept
        self.config = QtWidgets.QCheckBox(CONFIG_LABEL, confirm)
        self.config.setChecked(False)
        self.config_note = QtWidgets.QLabel(CONFIG_NOTE, confirm)
        self.config_note.setWordWrap(True)
        rows.addWidget(self.config)
        rows.addWidget(self.config_note)
        typed_row = QtWidgets.QHBoxLayout()
        typed_row.addWidget(QtWidgets.QLabel(TYPED_LABEL, confirm))
        self.typed = QtWidgets.QLineEdit(confirm)
        self.typed.textChanged.connect(self.on_typed)
        typed_row.addWidget(self.typed, stretch=1)
        rows.addLayout(typed_row)
        self.remove = QtWidgets.QPushButton(REMOVE_TEXT, confirm)
        self.remove.setEnabled(False)
        self.remove.clicked.connect(self.begin)
        cancel = QtWidgets.QPushButton(CANCEL_TEXT, confirm)
        cancel.setDefault(True)
        cancel.clicked.connect(self.reject)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self.remove)
        rows.addLayout(buttons)
        return confirm

    def on_typed(self, text: str) -> None:
        """The typed-name confirmation (#1460): Remove stands
        dark until the field reads the VM's own name — the
        workspace disks go with it, and a click alone never takes
        them."""
        self.remove.setEnabled(text == VM_NAME)

    # --- the progress page ----------------------------------------------

    def build_progress(self) -> QtWidgets.QWidget:
        """The page the removal runs on: one row per item, the
        streamed lines beside them, and the one button whose word
        turns with the flow's end."""
        progress = QtWidgets.QWidget(self)
        rows = QtWidgets.QVBoxLayout(progress)
        self.rows = {name: ResultRow(name, progress) for name in ITEM_NAMES}
        for name in ITEM_NAMES:
            rows.addWidget(self.rows[name])
        self.detail = QtWidgets.QPlainTextEdit(progress)
        self.detail.setReadOnly(True)
        self.detail.setMaximumBlockCount(DETAIL_LINES)
        rows.addWidget(self.detail, stretch=1)
        self.action = QtWidgets.QPushButton(CANCEL_TEXT, progress)
        self.action.clicked.connect(self.on_action)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.action)
        rows.addLayout(buttons)
        return progress

    def begin(self) -> None:
        """Run the removal on a worker thread: the checkbox's
        state into the flow before the thread starts, the
        runner's stop flag tied to this dialog's close, and the
        events crossing as queued signals. The typed-name gate
        holds here too, the destructive invariant local to the
        begin and not the button's enablement alone."""
        assert self.typed.text() == VM_NAME  # the gated button is
        # the only caller; the gate holds at the source
        self.arm()
        self.stack.setCurrentIndex(1)
        self.worker = Worker()
        self.worker.item_started.connect(self.on_started)
        self.worker.item_done.connect(self.on_done)
        self.worker.line.connect(self.on_line)
        self.worker.flow_finished.connect(self.on_finished)
        self.worker_thread = threading.Thread(
            target=self._drive, daemon=True, name="msks-uninstall"
        )
        self.worker_thread.start()

    def arm(self) -> None:
        """The wiring the thread reads, landed before it starts:
        the checkbox's state into the flow, the runner's stop
        flag tied to this dialog's close."""
        self.flow.remove_config = self.config.isChecked()
        self.flow.runner.stop = self.cancel.is_set

    def _drive(self) -> None:
        """The worker thread's body: the flow over the signal
        sink, its exceptions the thread's own — a raising flow
        ends the run as a failure the window names, never a
        thread that dies silent."""
        worker = self.worker
        assert worker is not None  # begin set it before the start
        try:
            self.flow.run(_SignalSink(worker))
        except Exception as exc:  # the thread must not die silent
            worker.flow_finished.emit(False, f"an internal error: {exc}")

    def on_started(self, name: str) -> None:
        """One removal began: its row turns running, its note the
        running word."""
        self.rows[name].paint_state(RUNNING, RUNNING_WORD)

    def on_done(self, name: str, outcome: Outcome, note: str) -> None:
        """One removal landed: its row's glyph and note — the
        note the flow's result carries, the word the outcome
        names."""
        glyph = {
            Outcome.DONE: DONE,
            Outcome.FAILED: FAILED,
            Outcome.SKIPPED: SKIPPED,
        }[outcome]
        self.rows[name].paint_state(glyph, note)

    def on_line(self, text: str) -> None:
        """One progress line from the running removal: appended
        to the tail, the window's proof it is alive."""
        self.detail.appendPlainText(text)

    def on_finished(self, ok: bool, summary: str) -> None:
        """The flow ended: the summary appended — what remains by
        hand, what stays on purpose — and the one button turns
        Close, the removal behind it."""
        self.landed = True
        self.succeeded = ok
        self.detail.appendPlainText(summary)
        self.action.setText(CLOSE_TEXT)

    def on_action(self) -> None:
        """The one button's two words: Close after the removal
        lands, Cancel while it runs — the stop flag set and the
        dialog closed under it, the way the onboarding window
        closes."""
        if self.landed:
            self.accept()
            return
        self.reject()

    def reject(self) -> None:
        """The window closing on the operator's own path: the
        stop flag set — the running command terminates at the
        flag's next poll — and the platform's own close under
        it."""
        self.cancel.set()
        super().reject()
