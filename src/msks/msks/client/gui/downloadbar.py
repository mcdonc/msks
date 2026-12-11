"""The download's progress bar over a worker flight (#1465,
#1462): the construction the dictation engines' download and
the app zip's route share — the bar with Cancel under the
asking surface's own title, the flight's chunked progress
painting the bar's value, and Cancel setting the flight's stop
flag. Each route keeps its own landing: what a finished
download does belongs to the surface that asked for it.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time.
"""

from __future__ import annotations

from PySide6 import QtWidgets


def seat_bar(parent, flight, title: str, line: str):
    """The bar over one flight (#1465, #1462): constructed,
    shown, and wired — the flight's chunked progress painting
    the bar's value (a server that names no total holds the bar
    busy), and Cancel setting the flight's stop flag. The route
    connects its own landing to ``flight.finished`` and closes
    the bar in it."""
    bar = QtWidgets.QProgressDialog(line, "Cancel", 0, 100, parent)
    bar.setWindowTitle(title)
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

    flight.progressed.connect(progressed)
    bar.canceled.connect(flight.abandon)
    return bar


def close_bar(flight, bar) -> None:
    """The flight's end (#1465, #1462): the worker reference let
    go and the bar closed and queued for deletion — the landing
    every route runs, whatever its own outcome does after."""
    flight.worker = None
    bar.close()
    bar.deleteLater()
