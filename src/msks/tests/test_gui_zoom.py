"""The terminal zoom's suite (#976, retargeted by #1425, phase
6 of #924): the application shortcuts that step the terminal
faces, the clamp the faces hold, the window's resize around
the visible terminal's grid, and the chrome that stands still
— the application font the zoom never writes — offscreen, over
real sleeper children through the hub's injected argv factory
(the widget suite's own pattern)."""

import os
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

#: A child that announces itself and then waits for its parent
#: to hang up: the zoom never reads the child's bytes, but the
#: sessions it steps are real children on real ptys.
SLEEPER = textwrap.dedent(
    """
    import time
    print("ready", flush=True)
    time.sleep(30)
    """
)

# The hub's pty children spawn through ``fork()`` on Qt's own
# threads (termsession's pty design, #951); Python 3.14 warns
# on the multi-threaded fork by design of the spawn, and the
# warning is the suite's own noise, not a defect to fix here.
pytestmark = pytest.mark.filterwarnings(
    "ignore:This process.*multi-threaded.*:DeprecationWarning"
)


@pytest.fixture()
def qt(tmp_path: Path):
    """The offscreen ``QApplication`` the screens need — the
    terminal suite's own fixture shape (the host's fontconfig
    intact: the terminal faces measure against the database),
    with the zoom module imported inside (the window path's
    contract, #927)."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from msks.client.gui import zoom as zoom_mod
    from PySide6 import QtCore, QtGui, QtWidgets

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(
        ["msks-test"]
    )
    # instance() answers the base class; the app is the
    # QApplication the widgets need.
    assert isinstance(app, QtWidgets.QApplication)
    yield SimpleNamespace(
        app=app,
        QtCore=QtCore,
        QtGui=QtGui,
        QtWidgets=QtWidgets,
        zoom=zoom_mod,
    )
    for widget in app.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(
        None, QtCore.QEvent.Type.DeferredDelete
    )
    app.processEvents()


@pytest.fixture()
def zoomed(qt):
    """One zoom over a real hub and a shown window: the hub's
    shells are sleeper children, the window hosts the first
    one's terminal laid out at its grid. The zoom writes no
    application font, so the shared test app's own stands
    untouched through every step."""
    from msks.client.gui.shells import ShellHub

    hub = ShellHub(
        argv_factory=lambda workspace_id: [
            sys.executable,
            "-c",
            SLEEPER,
        ]
    )
    window = qt.QtWidgets.QMainWindow()
    zoom = qt.zoom.Zoom(hub, window)
    window.show()
    qt.app.processEvents()
    yield SimpleNamespace(hub=hub, window=window, zoom=zoom)
    hub.shutdown()
    window.close()


def hosted(qt, zoomed):
    """The hub's first shell's terminal inside the window, laid
    out at its grid: the shape the zoom's window resize pins
    read."""
    session = zoomed.hub.open_shell("ws")
    zoomed.window.setCentralWidget(session.widget)
    zoomed.window.resize(session.widget.sizeHint())
    qt.app.processEvents()
    return session.widget


def test_one_step_moves_the_terminal_faces_only(qt, zoomed):
    """Ctrl+Plus then Ctrl+Minus (#976, #1425): every live
    terminal's face steps one point each way, in every
    workspace the hub holds — and the application font behind
    the chrome and the popups never moves."""
    from msks.client.gui.terminal import fonts

    first = hosted(qt, zoomed)
    zoomed.hub.open_shell("other")
    chrome = qt.app.font().pointSizeF()
    zoomed.zoom.grow()
    assert qt.app.font().pointSizeF() == chrome
    for session in [
        *zoomed.hub.shells("ws"),
        *zoomed.hub.shells("other"),
    ]:
        assert session.widget.face.pointSize() == fonts.DEFAULT_PT + 1
    zoomed.zoom.shrink()
    assert qt.app.font().pointSizeF() == chrome
    assert first.face.pointSize() == fonts.DEFAULT_PT


def test_the_window_resizes_around_the_visible_terminal(qt, zoomed):
    """A step on a visible terminal (#976): the window takes the
    grid's own growth — new cell metrics against old ones — and
    the terminal's columns and rows hold at the new size."""
    widget = hosted(qt, zoomed)
    cols, rows = widget.cols, widget.rows
    before = zoomed.window.size()
    old_grid = widget.sizeHint()
    zoomed.zoom.grow()
    qt.app.processEvents()
    new_grid = widget.sizeHint()
    assert zoomed.window.size() == qt.QtCore.QSize(
        before.width() + new_grid.width() - old_grid.width(),
        before.height() + new_grid.height() - old_grid.height(),
    )
    assert (widget.cols, widget.rows) == (cols, rows)
    # A re-apply at the same size moves nothing (#976): the
    # widget's pixels already answer its grid — no step, no
    # slack — and the window holds.
    steady = zoomed.window.size()
    widget.apply_font_size(widget.face.pointSize())
    qt.app.processEvents()
    assert zoomed.window.size() == steady
    assert (widget.cols, widget.rows) == (cols, rows)


def test_a_hidden_terminal_re_faces_without_the_window(qt, zoomed):
    """A terminal the window does not show (#976): a step
    re-faces it and resizes nothing — the window moves only
    around a terminal it shows, and the hidden one re-derives
    its grid at the new cell size when its own pixels hold."""
    from msks.client.gui.terminal import fonts

    zoomed.hub.open_shell("ws")
    zoomed.hub.open_shell("ws")
    before = zoomed.window.size()
    zoomed.zoom.grow()
    for session in zoomed.hub.shells("ws"):
        assert session.widget.face.pointSize() == fonts.DEFAULT_PT + 1
    assert zoomed.window.size() == before
    hidden = zoomed.hub.shells("ws")[0].widget
    hidden.resize(hidden.sizeHint())  # its own pixels at the new cells
    hidden.resizeEvent(qt.QtGui.QResizeEvent(hidden.size(), hidden.size()))
    assert (hidden.cols, hidden.rows) == (80, 24)


def test_the_faces_hold_their_own_clamp(qt, zoomed):
    """Steps past the ends (#976, #1425): the terminals hold
    their own window (7–28) and the application font never
    moves — a press with the faces at their clamp changes
    nothing."""
    from msks.client.gui.terminal import fonts

    hosted(qt, zoomed)
    zoom = zoomed.zoom
    chrome = qt.app.font().pointSizeF()
    for _ in range(64):
        zoom.grow()
    assert zoom.term_pt == fonts.MAX_PT
    assert qt.app.font().pointSizeF() == chrome
    for _ in range(128):
        zoom.shrink()
    assert zoom.term_pt == fonts.MIN_PT
    assert qt.app.font().pointSizeF() == chrome


def test_reset_restores_the_terminal_default(qt, zoomed):
    """Ctrl+0 (#976, #1425): the terminal faces back to their
    default — the application font untouched throughout — and
    a reset over the default changes nothing."""
    from msks.client.gui.terminal import fonts

    hosted(qt, zoomed)
    chrome = qt.app.font().pointSizeF()
    zoomed.zoom.grow()
    zoomed.zoom.grow()
    assert qt.app.font().pointSizeF() == chrome
    zoomed.zoom.reset()
    assert zoomed.zoom.term_pt == fonts.DEFAULT_PT
    assert qt.app.font().pointSizeF() == chrome
    zoomed.zoom.reset()  # over the default: the no-op arm
    assert zoomed.zoom.term_pt == fonts.DEFAULT_PT
    assert qt.app.font().pointSizeF() == chrome


def test_a_shell_opened_after_a_zoom_joins_it(qt, zoomed):
    """A shell opened while the zoom stands (#976): the fresh
    terminal takes the zoomed face, not the default — one read
    against the zoomed terminals beside it."""
    from msks.client.gui.terminal import fonts

    hosted(qt, zoomed)
    zoomed.zoom.grow()
    zoomed.zoom.grow()
    session = zoomed.hub.open_shell("ws")
    assert session.widget.face.pointSize() == fonts.DEFAULT_PT + 2
    zoomed.hub.open_shell("plain")  # a fresh shell joins the zoom too
    joined = zoomed.hub.find("plain", 1)
    assert joined.widget.face.pointSize() == fonts.DEFAULT_PT + 2


def test_a_re_apply_at_the_standing_size_moves_nothing(qt, zoomed):
    """A re-apply over the standing size (#976): the zoom's own
    walk skips a terminal whose face already answers the
    standing step — the widget-level idempotence at the zoom's
    level — and neither the window nor any face moves."""
    from msks.client.gui.terminal import fonts

    hosted(qt, zoomed)
    zoomed.zoom.grow()
    steady = zoomed.window.size()
    zoomed.zoom.apply_terminals()
    qt.app.processEvents()
    assert zoomed.zoom.term_pt == fonts.DEFAULT_PT + 1
    assert zoomed.window.size() == steady
    for session in zoomed.hub.shells("ws"):
        assert session.widget.face.pointSize() == fonts.DEFAULT_PT + 1


def test_the_keys_sit_on_the_window_application_wide(qt, zoomed):
    """The zoom's shortcuts (#976): three of them on the window,
    application scope — the focus never gates them — with
    every plus spelling on the grow one (the numpad plus, the
    bare equal, and the shifted equal a main-row plus asks
    on a keyboard with no numpad)."""
    Qt = qt.QtCore.Qt
    zooms = [
        shortcut
        for shortcut in zoomed.window.findChildren(qt.QtGui.QShortcut)
        if shortcut.context() == Qt.ShortcutContext.ApplicationShortcut
    ]
    keys = sorted(
        tuple(sorted(key.toString() for key in shortcut.keys()))
        for shortcut in zooms
    )
    assert keys == [
        ("Ctrl++", "Ctrl+=", "Ctrl+Shift++"),
        ("Ctrl+-",),
        ("Ctrl+0",),
    ]


def test_the_grid_holds_through_the_windows_real_chrome(qt, zoomed):
    """A step with the window's real chrome around the
    terminal (#976, #1425): the chrome's own metrics stand
    still through the step (the zoom writes no application
    font), and the window's settle pass takes the terminal's
    growth alone — the terminal's grid holds exactly, and a
    zoom round trip ends where it began."""
    session = zoomed.hub.open_shell("ws")
    widget = session.widget
    from msks.client.gui.consent import ConsentRow
    from msks.client.gui.shells import ShellsTab
    from test_gui_consentpanel import FakePresenter
    from test_gui_workspace import StubBridge

    shells = ShellsTab(zoomed.hub, StubBridge())
    shells.host(
        "ws",
        FakePresenter([ConsentRow("req", "api.github.com:443", 20, "20s")]),
    )
    page = qt.QtWidgets.QTabWidget()
    page.addTab(shells, "Shells")
    page.addTab(qt.QtWidgets.QWidget(), "Info")
    outer = qt.QtWidgets.QTabWidget()
    outer.addTab(page, "Workspaces")
    zoomed.window.setCentralWidget(outer)
    # The client's real opening size (#939): a sliver of a
    # window cannot lose a row to test with — the pin must
    # hold at the size the window really opens at.
    zoomed.window.resize(1280, 720)
    zoomed.window.show()
    qt.app.processEvents()
    assert widget.rows > 1  # a real grid to hold, not a sliver
    held = (widget.cols, widget.rows)
    zoomed.zoom.grow()
    qt.app.processEvents()
    assert (widget.cols, widget.rows) == held
    action = shells.findChild(qt.QtWidgets.QToolButton, "allow-req")
    assert action is not None  # the hosted row carries one
    assert action.isVisible()
    assert (
        action.mapTo(shells, action.rect().bottomRight()).x() < shells.width()
    )
    zoomed.zoom.shrink()
    qt.app.processEvents()
    assert (widget.cols, widget.rows) == held
    # Three steps and a reset (#976, the round the review
    # probed): the zoom's own round trip ends where it began —
    # same grid, the window's own height follows the chrome's
    # font rounding and is not the contract.
    for _ in range(3):
        zoomed.zoom.grow()
        qt.app.processEvents()
        assert (widget.cols, widget.rows) == held
    zoomed.zoom.reset()
    qt.app.processEvents()
    assert (widget.cols, widget.rows) == held


def test_the_headers_stand_through_a_zoom(qt, zoomed):
    """The tables' bold headers (#1425): the zoom writes no
    application font, so the explicit bold faces the headers
    carry never go stale — their size and weight hold through
    every step."""
    from msks.client.gui.listtable import bold_header

    tables = [qt.QtWidgets.QTableWidget() for _ in range(2)]
    for table in tables:
        bold_header(table)
    before = tables[0].horizontalHeader().font().pointSizeF()
    zoomed.zoom.grow()
    for table in tables:
        header = table.horizontalHeader()
        assert header.font().pointSizeF() == before
        assert header.font().bold()
    zoomed.zoom.shrink()
    for table in tables:
        header = table.horizontalHeader()
        assert header.font().pointSizeF() == before
        assert header.font().bold()


def test_a_popup_inherits_the_untouched_application_font(qt, zoomed):
    """A dialog the window builds mid-session (#1425): it
    inherits the application font at creation, and the zoom
    never writes that font — the label keeps the chrome's size
    however many steps land before the dialog opens and
    however many land after. The images suite pins the same
    inheritance on the real import dialog
    (``test_activation_on_a_published_row_imports_behind_the_dialog``)."""
    from msks.client.gui.images.cells import importing_label

    hosted(qt, zoomed)
    zoomed.zoom.grow()
    dialog = qt.QtWidgets.QProgressDialog(
        importing_label("alpine:3.21", 0), None, 0, 0, zoomed.window
    )
    label = dialog.findChild(qt.QtWidgets.QLabel)
    assert label is not None
    before = label.font().pointSizeF()
    chrome = qt.app.font().pointSizeF()
    assert before == chrome  # the popup opens at the chrome's size
    zoomed.zoom.grow()
    zoomed.zoom.shrink()
    zoomed.zoom.shrink()
    assert label.font().pointSizeF() == before
    assert qt.app.font().pointSizeF() == chrome
    dialog.close()


def test_a_retarget_carries_the_steps_to_a_new_hub(qt, zoomed):
    """The zoom across a reconnect (#1009): the hub the old
    shell owned closes with its connection, the zoom points at
    the fresh tree's hub, and the steps the operator set carry
    — a shell the new hub opens joins the standing zoom instead
    of resetting it, and the application font the chrome reads
    stands untouched throughout. A re-ask for the same hub
    changes nothing."""
    from msks.client.gui.shells import ShellHub

    chrome = qt.app.font().pointSizeF()
    zoomed.zoom.grow()
    stepped = zoomed.zoom.term_pt
    fresh = ShellHub(
        argv_factory=lambda workspace_id: [
            sys.executable,
            "-c",
            SLEEPER,
        ]
    )
    try:
        zoomed.zoom.retarget(fresh)
        assert zoomed.zoom.hub is fresh
        assert zoomed.zoom.term_pt == stepped
        session = fresh.open_shell("ws-new")
        qt.app.processEvents()
        assert session.widget.face.pointSizeF() == stepped
        assert qt.app.font().pointSizeF() == chrome
        # The old hub no longer feeds the zoom, and a re-ask for
        # the standing hub changes nothing.
        zoomed.zoom.retarget(fresh)
        assert zoomed.zoom.hub is fresh
        assert qt.app.font().pointSizeF() == chrome
    finally:
        fresh.shutdown()
