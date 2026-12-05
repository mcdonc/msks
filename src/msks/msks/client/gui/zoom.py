"""The terminal zoom (#976, retargeted by #1425): Ctrl+Plus,
Ctrl+Equal, and Ctrl+Minus step the terminal faces, and Ctrl+0
sets them back — the keys answer wherever the focus stands, on
the terminal or on any screen's chrome. The chrome's text keeps
the size the window opened with: the zoom writes no application
font, so every screen's chrome and every popup a fresh dialog
inherits stand at the chrome's size while the terminals' faces
move (#1425). The window resizes around the visible terminal
so its cell grid holds at the new size.

The module imports PySide6 at module scope, the same contract
as the screen modules: the window path (``app.open_window``)
loads it, nothing at CLI parse time (#927).
"""

from PySide6 import QtCore, QtGui

from .terminal import fonts


class Zoom(QtCore.QObject):
    """The terminals' zoom state (#976, #1425): the face every
    live shell runs. The shortcuts sit on the window with
    application scope, so a focused list, editor, or terminal
    swallows none of them; the visible terminal's window
    resizes around its grid, keeping its columns and rows, and
    the chrome's font never moves."""

    def __init__(self, hub, window) -> None:
        super().__init__(window)
        self.hub = hub
        self.term_pt = fonts.DEFAULT_PT
        self.hub.shell_opened.connect(self.shell_joined)
        self.install(window)

    def retarget(self, hub) -> None:
        """Point the zoom at a reconnected window's terminals
        (#1009): the hub the old shell owned closed with its
        connection, and the new hub's shells join the standing
        zoom — the steps the operator set survive the daemon
        switch instead of resetting to the defaults. A re-ask
        for the same hub changes nothing."""
        if hub is self.hub:
            return
        self.hub.shell_opened.disconnect(self.shell_joined)
        self.hub = hub
        hub.shell_opened.connect(self.shell_joined)

    def install(self, window) -> None:
        """Stand the zoom keys on the window (#976): one
        shortcut per action, application scope — the focus
        never gates them. Three spellings grow: the numpad's
        plus (``Ctrl++`` matches the keypad key), the bare
        equal (``Ctrl+=``, the same key without the shift a
        plus asks), and the shifted equal (``Ctrl+Shift++`` —
        a sequence match wants the shift named, and a
        keyboard with no numpad has no other plus)."""
        for keys, slot in (
            (("Ctrl++", "Ctrl+=", "Ctrl+Shift++"), self.grow),
            (("Ctrl+-",), self.shrink),
            (("Ctrl+0",), self.reset),
        ):
            shortcut = QtGui.QShortcut(window)
            shortcut.setKeys([QtGui.QKeySequence(k) for k in keys])
            shortcut.setContext(QtCore.Qt.ShortcutContext.ApplicationShortcut)
            shortcut.activated.connect(slot)

    @QtCore.Slot()
    def grow(self) -> None:
        """Ctrl+Plus and Ctrl+Equal: one step up the faces."""
        self.scale(1)

    @QtCore.Slot()
    def shrink(self) -> None:
        """Ctrl+Minus: one step down the faces."""
        self.scale(-1)

    def scale(self, direction: int) -> None:
        """One keypress on the terminal faces (#976, #1425):
        the clamp is the terminals' own 7–28 pt window, and the
        chrome's font never moves — a press with the faces
        standing at their clamp changes nothing."""
        term = fonts.stepped(self.term_pt, direction)
        if term == self.term_pt:
            return  # the faces stand at their clamp
        self.term_pt = term
        self.apply_terminals()

    def apply_terminals(self) -> None:
        """The stepped face on every live terminal (#976): the
        visible one resizes the window around its held grid; a
        hidden one re-faces and re-derives its grid when its
        tab next shows it."""
        for widget in self.hub.terminals():
            if widget.face.pointSize() != self.term_pt:
                widget.apply_font_size(self.term_pt)

    @QtCore.Slot()
    def reset(self) -> None:
        """Ctrl+0: the terminal faces back to their default —
        the chrome keeps the size the window opened with
        (#1425), so nothing else stands to restore. A reset
        over the default changes nothing."""
        if self.term_pt == fonts.DEFAULT_PT:
            return
        self.term_pt = fonts.DEFAULT_PT
        self.apply_terminals()

    @QtCore.Slot(str, int)
    def shell_joined(self, workspace_id: str, no: int) -> None:
        """A shell opened after a zoom joins it (#976): the
        hub's fresh terminal carries the default, and a
        default-sized one beside the zoomed terminals would
        read against them. The walk takes any live terminal the
        face has not reached — the fresh shell, wherever the
        hub's own signal order seats its tab — and the window
        stays put: the new shell's own layout sizes it."""
        if self.term_pt == fonts.DEFAULT_PT:
            return
        for widget in self.hub.terminals():
            if widget.face.pointSize() != self.term_pt:
                widget.set_face(self.term_pt)
