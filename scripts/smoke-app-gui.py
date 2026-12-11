#!/usr/bin/env python
"""The bundle's GUI smoke (#1464, phase 3 of #1449): the window
path built offscreen over a stopped bridge, painted to PNGs.

``scripts/smoke-app.sh`` runs this under the bundle's own
interpreter (``Contents/Resources/Python/bin/python3.14``) with
``QT_QPA_PLATFORM=offscreen`` and a throwaway ``HOME``: the
acceptance is that everything the window needs is inside the
bundle — the offscreen platform plugin the prune keeps, the
fonts, the terminal faces, and pyghostty's library through the
real binding. A GUI that lost any of it fails here, not at the
user's first launch.

Two passes:

- the main window, through ``open_window`` with the bridge's
  ``start``/``stop`` stubbed (the suite's own window-test
  shape): the whole tree builds — the menu bar, the dictation,
  the tabs, the app's own update check — over a bridge that
  answers every ask with its stopped-refusal, and ``grab()``
  paints it to ``gui-window.png``. The event loop never runs
  (``exec`` answers 0 at once), so no modal can open and the
  return path runs its own teardown.
- one terminal, built directly: ``TerminalWidget`` over a
  ``sh`` child — pyghostty loads through the binding, the pty
  pair opens, the child's words parse and paint, and the grab
  lands in ``gui-terminal.png``.

Usage (the way smoke-app.sh drives it):

    python scripts/smoke-app-gui.py REPORT_DIR

The report dir receives the two PNGs. A failing step exits 1
with one stderr line, the smoke's own convention.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import NoReturn, cast

# The platform plugin resolves at the QApplication constructor,
# so the override lands before the binding imports below.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtWidgets  # noqa: E402 — after the env pin

#: The terminal child's argv: a line of words to parse and
#: paint, then a sleep the close path hangs up on — the pty
#: pair, the fork, and the paint are the point, not the program.
CHILD_ARGV = [
    "/bin/sh",
    "-c",
    "printf 'msks bundle smoke\\r\\nthe terminal paints\\r\\n'; sleep 300",
]

#: How many processEvents rounds the terminal pass gives the
#: child's words to land (the suite's own settle shape).
SETTLE_ROUNDS = 24

#: How many rounds the window pass gives the opening settle
#: (the content holds at zero opacity until the window's first
#: paint stands and the bridge's first refreshes answer — the
#: stopped bridge answers at once, and the settle's own cap is
#: 1500 ms, so 40 rounds of 50 ms outrun it).
WINDOW_ROUNDS = 40

#: The watchdog's budget, seconds: the whole pass measured
#: single-digit seconds on the runner, and a hang past this
#: names itself instead of burning the job's timeout.
WATCHDOG_S = 180.0


def fail(message: str) -> NoReturn:
    """One stderr line and exit 1 — the smoke's convention."""
    print(f"smoke-app-gui: {message}", file=sys.stderr)
    raise SystemExit(1)


def note(message: str) -> None:
    """One stdout line — the smoke's own note shape."""
    print(f"   {message}")


class HeadlessApp(QtWidgets.QApplication):
    """The application whose ``exec`` answers at once: the smoke
    never runs the event loop, so no modal can open, and
    ``open_window``'s return path runs its own teardown while
    the widgets still live — the suite's window-test shape over
    the real binding."""

    def exec(self) -> int:
        return 0


def stop_the_bridge() -> None:
    """Stub the bridge's worker-thread seam: the window's whole
    tree builds and wires, every screen hears the stopped-bridge
    refusal at its first ask, and no thread dials anything — a
    smoke machine has no daemon. The suite's own window tests
    patch this same pair."""
    from msks.client.gui import bridge

    bridge.Bridge.start = lambda self: None
    bridge.Bridge.stop = lambda self: None


def standing_app() -> QtWidgets.QApplication:
    """The application the window path built: ours — the wrapper
    the path received constructs the headless subclass — and
    the None arm names the break (a constructor that failed to
    stand one)."""
    application = QtWidgets.QApplication.instance()
    if application is None:
        fail("no QApplication stands after the window path")
    return cast(QtWidgets.QApplication, application)


def main_window(
    application: QtWidgets.QApplication,
) -> QtWidgets.QMainWindow:
    """The window the path built, by its title: the one main
    window — a tree that built a different count is the break,
    named here."""
    from msks.client.gui.rows import WINDOW_TITLE

    windows = [
        widget
        for widget in application.topLevelWidgets()
        if isinstance(widget, QtWidgets.QMainWindow)
        and widget.windowTitle() == WINDOW_TITLE
    ]
    if len(windows) != 1:
        fail(
            f"the window path built {len(windows)} main windows "
            f"titled {WINDOW_TITLE!r}"
        )
    return windows[0]


def paint(grabbed, png: Path) -> None:
    """One grabbed image saved as the report's PNG — the
    save's own refusal (a null pixmap, an unwritable dir) is
    the failure."""
    if not grabbed.save(str(png)) or not png.is_file():
        fail(f"the grab did not save {png.name}")


def window_pass(report: Path) -> None:
    """Build the main window through ``open_window`` and paint
    it. A GUI that lost a plugin, a font, or an import fails
    here — the constructor aborts, or the module import raises,
    or the grab refuses to save."""
    from msks.client.gui import app as gui_app

    wrapper = ModuleType("QtWidgets")
    wrapper.QApplication = HeadlessApp  # ty: ignore[unresolved-attribute]
    wrapper.QMainWindow = QtWidgets.QMainWindow  # ty: ignore[unresolved-attribute]
    if gui_app.open_window(wrapper) != 0:
        fail("the window path returned nonzero")
    application = standing_app()
    for _ in range(WINDOW_ROUNDS):
        application.processEvents()
        time.sleep(0.05)
    window = main_window(application)
    png = report / "gui-window.png"
    paint(window.grab(), png)
    note(f"the main window built and painted ({png.name})")


def terminal_pass(report: Path) -> None:
    """Build one terminal and prove it painted: pyghostty's
    library loads through the binding, the pty pair opens, the
    child's words parse and land on the grid — a blank terminal
    is the failure, named here instead of at the user's first
    shell."""
    from msks.client.gui.terminal import TerminalWidget

    widget = TerminalWidget(list(CHILD_ARGV))
    widget.resize(640, 400)
    widget.show()
    blank = widget.grab().toImage()
    application = standing_app()
    for _ in range(SETTLE_ROUNDS):
        application.processEvents()
        time.sleep(0.05)
    painted = widget.grab().toImage()
    if painted == blank:
        fail("the terminal painted nothing (pyghostty or the pty broke)")
    png = report / "gui-terminal.png"
    paint(painted, png)
    widget.close()
    note(f"the terminal painted its child's words ({png.name})")


def arm_watchdog(seconds: float) -> None:
    """The pass's own hang guard: a modal the window path opened
    (a regression the offscreen suite cannot see) runs a nested
    event loop no Python signal reaches, and an unattended
    nightly would burn its whole job timeout on it — the
    watchdog names the stage and fails the pass here instead.
    A pass that finishes exits the process before the thread
    fires."""

    def expired() -> None:
        time.sleep(seconds)
        print(
            "smoke-app-gui: the pass never finished (a modal or a "
            "hang one of the passes opened)",
            file=sys.stderr,
        )
        os._exit(1)

    threading.Thread(target=expired, daemon=True).start()


def main() -> int:
    if len(sys.argv) != 2:
        fail("usage: smoke-app-gui.py REPORT_DIR (smoke-app.sh drives it)")
    report = Path(sys.argv[1])
    report.mkdir(parents=True, exist_ok=True)
    arm_watchdog(WATCHDOG_S)
    stop_the_bridge()
    window_pass(report)
    terminal_pass(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
