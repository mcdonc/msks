"""The dialogs' shared placement seams (#1014): the centering
rule every popup takes — the dialog's frame moved onto its
parent window's center before the modal loop — and the mixin
that runs it on ``exec``. The widgets run under the offscreen
platform on every host, the dialog tests' own fixture shape.
"""

import importlib.util
import os
from types import SimpleNamespace

import pytest

if importlib.util.find_spec("PySide6") is None:
    pytest.skip(
        "PySide6 is not installed on this host",
        allow_module_level=True,
    )

from msks.client.gui.dialogs import (  # noqa: E402
    Centered,
    center_on_parent,
)
from PySide6 import QtWidgets  # noqa: E402


@pytest.fixture()
def qt(tmp_path):
    """The offscreen ``QApplication`` the placement needs, the
    dialog tests' own fixture shape (#962)."""
    fonts = tmp_path / "fonts.conf"
    fonts.write_text("<fontconfig/>\n")
    os.environ["FONTCONFIG_FILE"] = str(fonts)
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6 import QtWidgets

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(
        ["msks-test"]
    )
    # instance() answers the base class; the app is the
    # QApplication the widgets need.
    assert isinstance(app, QtWidgets.QApplication)
    ns = SimpleNamespace(app=app, QtWidgets=QtWidgets, keep=[])
    yield ns
    del ns.keep[:]
    for widget in app.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    from PySide6 import QtCore

    QtCore.QCoreApplication.sendPostedEvents(
        None, QtCore.QEvent.Type.DeferredDelete
    )
    app.processEvents()


def make_window(qt) -> QtWidgets.QMainWindow:
    """A shown window at a known off-screen rect — the parent
    the dialogs center on."""
    window = qt.QtWidgets.QMainWindow()
    window.setGeometry(200, 100, 800, 600)
    window.show()
    qt.keep.append(window)
    return window


def test_centering_moves_a_dialog_onto_the_windows_center(qt) -> None:
    """The placement rule (#1014): a dialog parented to a widget
    of a window moves until its center is the window's center —
    the bottom-right corner a corner-placing manager would
    answer with holds no more."""
    window = make_window(qt)
    dialog = qt.QtWidgets.QDialog(window)
    qt.keep.append(dialog)
    center_on_parent(dialog)
    assert dialog.geometry().center() == window.geometry().center()


def test_a_dialog_deeper_in_the_window_centers_the_same(qt) -> None:
    """The parent chain (#1014): a dialog parented to a widget
    deep in the window — the tab that opens it, not the window
    itself — centers on the window the tab lives in."""
    window = make_window(qt)
    page = qt.QtWidgets.QWidget(window)
    window.setCentralWidget(page)
    dialog = qt.QtWidgets.QDialog(page)
    qt.keep.append(dialog)
    center_on_parent(dialog)
    assert dialog.geometry().center() == window.geometry().center()


def test_a_parentless_dialog_stays_put(qt) -> None:
    """The parentless dialog (#1014): nothing names a window to
    sit on, so the seam moves nothing — the dialog stands where
    the manager put it."""
    dialog = qt.QtWidgets.QDialog()
    qt.keep.append(dialog)
    spot = dialog.geometry()
    center_on_parent(dialog)
    assert dialog.geometry() == spot


def test_the_mixin_centers_on_exec(qt, monkeypatch) -> None:
    """The mixin (#1014): a dialog class that takes ``Centered``
    centers itself on its opener's window when ``exec`` opens
    it, before the modal loop starts — and the loop's own
    answer passes through."""

    class Placed(Centered, qt.QtWidgets.QDialog):
        pass

    window = make_window(qt)
    dialog = Placed(window)
    qt.keep.append(dialog)
    seen: list[object] = []

    def fake_exec(self) -> int:
        seen.append(self.geometry().center())
        return 7

    monkeypatch.setattr(qt.QtWidgets.QDialog, "exec", fake_exec)
    assert dialog.exec() == 7
    assert seen == [window.geometry().center()]


def test_an_untouched_dialog_of_odd_size_centers_exactly(qt) -> None:
    """The pre-show rect (#1244): a window Qt has not yet touched
    answers ``frameGeometry()`` a pixel short on each axis, and the
    placement that centered that rect put a dialog of odd size a
    pixel off the window's center, by the parity of each dimension.
    The dialog's own geometry is the rect centered until the
    native window exists — the question box's path on macOS, where
    its title call is a no-op and nothing else touches the window
    first."""
    window = make_window(qt)
    dialog = qt.QtWidgets.QDialog(window)
    dialog.setFixedSize(277, 119)
    qt.keep.append(dialog)
    center_on_parent(dialog)
    assert dialog.windowHandle() is None
    assert (dialog.width(), dialog.height()) == (277, 119)
    assert dialog.geometry().center() == window.geometry().center()
    box = qt.QtWidgets.QMessageBox(window)
    box.setText("Stop beta?")
    box.setFixedSize(277, 119)
    qt.keep.append(box)
    center_on_parent(box)
    assert box.windowHandle() is None
    assert box.geometry().center() == window.geometry().center()


def test_a_dialog_with_a_native_window_centers_its_frame(qt) -> None:
    """The frame path (#1244): a dialog whose native window exists
    is centered by its frame, the rect the platform's margins live
    in — offscreen adds a two-pixel margin on each side, and the
    frame's center lands exactly."""
    window = make_window(qt)
    dialog = qt.QtWidgets.QDialog(window)
    dialog.setFixedSize(277, 119)
    qt.keep.append(dialog)
    dialog.winId()
    assert dialog.windowHandle() is not None
    center_on_parent(dialog)
    assert dialog.geometry().center() == window.geometry().center()
