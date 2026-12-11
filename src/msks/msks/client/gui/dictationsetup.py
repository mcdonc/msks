"""The engines' first-use setup (#1465): the consent ask, the
download, and the landing.

The bundled app's dictate pill wears its no-engines state until
this flow runs. The first click asks — a message box in the
house shape naming what will be downloaded and under which
licenses, the size and the host it comes from; a refusal leaves
the pill as it stands. The accept fetches the pinned tarball on
a worker thread (the settings page's model download shape: the
bar follows the chunks, Cancel abandons) and lands the tree
through the leaf's :func:`download`. A failure or a cancel
shows its named reason and leaves the pill as it stood; a
landing tells the controller, whose state reads the tree again.

This module imports PySide6 at module scope, the screens' own
contract: nothing imports it at CLI parse time.
"""

from __future__ import annotations

import threading

from PySide6 import QtCore, QtWidgets

from ..dictate import DictateFailure
from ..dictateengines import download, engines_root

#: The ask's own title.
TITLE = "Download the dictation engines?"


def consent_text(pins) -> str:
    """The ask's body (#1465): what the download carries, its
    licenses, and where it comes from — the license inventory
    before the download starts, the issue's own contract. One
    sentence per engine, plain words, the ffmpeg configuration
    named as its own line so the LGPL build's shape is on the
    record the user consented to."""
    lines = [
        "Dictation on this Mac needs two small programs the app",
        "does not carry. They are downloaded once, from this",
        "app's own release, and verified against a digest before",
        "they run:",
        "",
    ]
    for engine in pins.engines:
        lines.append(f"• {engine.source} ({engine.license}) — {engine.file}")
    lines += [
        "",
        f"The FFmpeg build is configured with: {pins.ffmpeg_configuration}",
        "",
        f"They install under {engines_root()} and the licenses",
        "land beside them.",
    ]
    return "\n".join(lines)


class EnginesFlight(QtCore.QObject):
    """The download's worker and its voice (#1465): the leaf's
    blocking :func:`download` on a daemon thread, the progress
    crossing to the GUI thread as a signal, and the outcome the
    same way — the settings page's model download shape, the
    engines' own."""

    progressed = QtCore.Signal(int, int)
    finished = QtCore.Signal(bool, str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.cancel = threading.Event()
        #: The live worker thread, or None between flights. The
        #: name avoids QObject's own ``thread``.
        self.worker: threading.Thread | None = None

    def start(self, pins) -> None:
        """Begin the flight: one worker, one cancel flag."""
        if self.worker is not None:
            return
        self.cancel.clear()
        self.worker = threading.Thread(
            target=self.fetch, args=(pins,), daemon=True
        )
        self.worker.start()

    def fetch(self, pins) -> None:
        """The worker's body: the leaf's download with this
        flight's progress and cancel, the outcome over a signal —
        a failure names itself, a bare exception is named too,
        and nothing the thread raises reaches the loop."""
        try:
            download(
                pins,
                progress=self.progressed.emit,
                cancel=self.cancel.is_set,
            )
        except DictateFailure as exc:
            self.finished.emit(False, str(exc))
        except Exception as exc:  # a best-effort worker: the box
            # must not hang on its bar because the thread died
            # — the failure is shown.
            self.finished.emit(False, f"{type(exc).__name__}: {exc}")
        else:
            self.finished.emit(True, "")

    def abandon(self) -> None:
        """Cancel: the worker sees the flag before its next chunk
        and raises; the landing closes the box."""
        self.cancel.set()


def seat(window, dictation) -> None:
    """Wire the controller's ask to the window (#1465): the
    no-engines click runs the setup flow — the consent ask, the
    pinned download, the landing — over the main window as the
    asking parent, whichever window's pill was clicked. A
    controller without pins never asks, so the wiring stands
    down outside the bundle."""
    if dictation.pins is None:
        return
    dictation.engines_requested.connect(
        lambda: run(window, dictation, dictation.pins)
    )


def ask(parent, pins) -> bool:
    """The consent ask (#1465): the license inventory in the
    house message-box shape, Yes the default — the pointer's
    own word for a download the user asked for by the click.
    False on any refusal; the pill keeps its no-engines
    state."""
    box = QtWidgets.QMessageBox(parent)
    box.setWindowTitle(TITLE)
    box.setText(consent_text(pins))
    box.setIcon(QtWidgets.QMessageBox.Icon.Question)
    box.setStandardButtons(
        QtWidgets.QMessageBox.StandardButton.Yes
        | QtWidgets.QMessageBox.StandardButton.No
    )
    box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.Yes)
    return box.exec() == QtWidgets.QMessageBox.StandardButton.Yes


def run(parent, dictation, pins) -> None:
    """The whole flow over one ask (#1465): the consent, then the
    download under a progress dialog with Cancel, then the
    controller's landing — the failure or cancel names itself
    and leaves the state as it stood."""
    if not ask(parent, pins):
        return
    flight = EnginesFlight(parent)
    bar = QtWidgets.QProgressDialog(
        "Downloading the dictation engines…", "Cancel", 0, 100, parent
    )
    bar.setWindowTitle(TITLE)
    bar.setAutoClose(False)
    bar.setAutoReset(False)
    bar.setMinimumDuration(0)
    bar.show()

    def progressed(done: int, total: int) -> None:
        if total:
            bar.setRange(0, 100)
            bar.setValue(done * 100 // total)
        else:
            bar.setRange(0, 0)

    def landed(ok: bool, error: str) -> None:
        flight.worker = None
        bar.close()
        bar.deleteLater()
        if ok:
            dictation.engines_installed()
            return
        QtWidgets.QMessageBox.warning(
            parent, TITLE, f"The engines did not install: {error}"
        )
        dictation.engines_installed()

    flight.progressed.connect(progressed)
    flight.finished.connect(landed)
    bar.canceled.connect(flight.abandon)
    flight.start(pins)
