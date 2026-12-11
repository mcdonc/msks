"""The worker-thread flow dialog's shared construction (#1461).

The removal window and the update window share one shape: a
modal dialog over the main window whose confirmation page names
what the flow will do and whose progress page runs it — the
flow driven on a worker thread (the GUI never blocks on it),
its events crossing as queued signals so the window paints
while the minutes-long phases run, a close setting the stop
flag the runner polls, and one button whose word turns with
the flow's end. This module holds that construction once; each
window owns its confirmation's words, its rows, its events
sink, and its end's words.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time, and the window
path loads it beside its Qt-bearing siblings.
"""

from __future__ import annotations

import threading

from PySide6 import QtWidgets

#: How many lines the progress detail keeps, the tail the window
#: shows: the flows' lines are the CLI's own progress words,
#: minutes-long in the VM phases — the tail proves the run is
#: alive without holding every line the flow printed.
DETAIL_LINES = 200


class FlowDialog(QtWidgets.QDialog):
    """The stacked flow dialog: two pages, the flow on a worker
    thread between them. The subclass seats its pages
    (:meth:`seat_pages`), builds its progress page's rows
    (:meth:`build_progress` takes the rows layout), arms the
    wiring its thread reads (:meth:`arm`), wires its worker
    (:meth:`wire_worker`), and drives its flow
    (:meth:`drive`); the base owns the thread, the stop flag,
    the one button, and the close — the construction every flow
    window shares.
    """

    #: The progress page's one button's running word, and the
    #: worker thread's own name — the subclass's own.
    cancel_word = "Cancel"
    thread_name = "msks-flow"

    def __init__(self, parent=None, *, title: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.cancel = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.worker = None
        self.landed = False
        self.succeeded = False

    def seat_pages(
        self, confirm: QtWidgets.QWidget, progress: QtWidgets.QWidget
    ) -> None:
        """The two pages under one stack, the dialog's whole
        layout: the confirmation page the flow's begin turns
        away from, the progress page it runs on."""
        self.stack = QtWidgets.QStackedWidget(self)
        self.stack.addWidget(confirm)
        self.stack.addWidget(progress)
        page = QtWidgets.QVBoxLayout(self)
        page.addWidget(self.stack)

    def progress_page(self, rows: QtWidgets.QLayout) -> QtWidgets.QWidget:
        """The progress page's shared tail (#1461): the
        subclass's rows at the top, the streamed lines below
        them, and the one button whose word turns with the
        flow's end. The subclass's ``build_progress`` builds its
        rows and hands them here."""
        progress = QtWidgets.QWidget(self)
        page = QtWidgets.QVBoxLayout(progress)
        page.addLayout(rows)
        self.detail = QtWidgets.QPlainTextEdit(progress)
        self.detail.setReadOnly(True)
        self.detail.setMaximumBlockCount(DETAIL_LINES)
        page.addWidget(self.detail, stretch=1)
        self.action = QtWidgets.QPushButton(self.cancel_word, progress)
        self.action.clicked.connect(self.on_action)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.action)
        page.addLayout(buttons)
        return progress

    def launch(self, worker) -> None:
        """Run the flow on a worker thread over a wired worker:
        the page turned to the progress one and the thread
        started — begin's tail, the subclass's begin having
        armed its wiring and wired its worker."""
        self.stack.setCurrentIndex(1)
        self.worker = worker
        self.worker_thread = threading.Thread(
            target=self._drive, daemon=True, name=self.thread_name
        )
        self.worker_thread.start()

    def arm(self) -> None:
        """The wiring the thread reads, landed before it starts —
        the subclass's own: the flow's runner stop flag tied to
        this dialog's close, the choices its confirmation
        carries."""
        raise NotImplementedError  # pragma: no cover — abstract hook

    def wire_worker(self):
        """The worker the thread drives, its signals connected to
        this dialog's slots — the subclass's own event shape."""
        raise NotImplementedError  # pragma: no cover — abstract hook

    def drive(self, worker) -> None:
        """The flow's run over its sink — the subclass's own
        call."""
        raise NotImplementedError  # pragma: no cover — abstract hook

    def internal_error(self, worker, exc) -> None:
        """A raising flow's landing, the subclass's own sink
        shape: the end told as a failure, the reason named in
        the window."""
        raise NotImplementedError  # pragma: no cover — abstract hook

    def _drive(self) -> None:
        """The worker thread's body: the subclass's drive over
        the wired worker, its exceptions the thread's own — a
        raising flow ends the run as a failure the window names,
        never a thread that dies silent."""
        worker = self.worker
        assert worker is not None  # launch set it before the start
        try:
            self.drive(worker)
        except Exception as exc:  # the thread must not die silent
            self.internal_error(worker, exc)

    def on_action(self) -> None:
        """The one button's two words: it closes the dialog after
        the flow lands, cancels it while the flow runs — the
        stop flag set and the dialog closed under it, the way the
        onboarding window closes."""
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
