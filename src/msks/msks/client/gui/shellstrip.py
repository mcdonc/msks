"""The shell strip's window- and drag-facing seam (#1382): the
session record and the strip surface the torn-off window
(:mod:`msks.client.gui.shellwindow`) and the drag controller
(:mod:`msks.client.gui.shelldrag`) read. Both reach the strip
through classes whose modules import them — the strip
(:class:`~msks.client.gui.shells.ShellTabs`) creates the windows
it tears shells off into, and the strip the windows fill is the
drag's drop target — so a module that named the strip's own
class would close a cycle. The window and the controller type
their seams against :class:`ShellStrip` here instead, and the
strip subclasses it; the checker resolves every member the
window and the controller read, and the runtime class graph is
unchanged.

:class:`ShellSession` — one active ssh connection's record —
moved here with it: the seam's methods answer it, and the
record's holder is typed as the ``QMainWindow`` the torn-off
window is (the window's own class sits behind the cycle this
leaf breaks; the hub and the strips compare holders by
identity, and never call on one).

:class:`ShellBar` — the strip's own tab bar, with the insertion
marker the drag paints and the tab-width floors — moved here
for the same reason: the controller writes the marker on bars
it watches, and the bar rode in the strip's module behind the
cycle. The marker's width (:data:`MARKER_PX`) and the tab
width bounds came with it.
"""

from typing import TYPE_CHECKING

from PySide6 import QtGui, QtWidgets

#: The insertion marker's width, pixels (#1203): the accent line
#: the bar paints where a dragged shell will land. Rode in the
#: drag controller's module before the bar moved here; the bar
#: paints it and the controller never reads it.
MARKER_PX = 2


#: A shell tab's minimum text width, characters (#969): a tab
#: titled with a one-digit session number stays wide enough to
#: read and grab — three digits of the tab's own font beside
#: the tab's close button.
MIN_TAB_CHARS = 3

#: A shell tab's maximum text width, characters (#1163): a
#: program's title runs as long as a path or a command line,
#: and an uncapped tab would push the other shells and the "+"
#: off the strip. A title past the ceiling elides at the tab's
#: right edge, and the tab's tooltip carries it whole.
MAX_TAB_CHARS = 24


class ShellBar(QtWidgets.QTabBar):
    """The strip's own bar (#969, #1163): a shell tab never
    shrinks under three characters of text beside its close
    button — the default hint squeezes a one-digit title into a
    sliver the pointer cannot grab — and never grows past the
    title ceiling."""

    #: The strip's "+" tab's index (#971): the one tab that is
    #: not a shell and takes its natural width. The strip
    #: recomputes it on every structural change; -1 holds only
    #: between an unhost and the next host.
    plus_index = -1

    #: Where a dragged shell will land (#1203), the index among
    #: the shell tabs the strip paints its insertion marker at —
    #: None when no drag hovers over the bar. The setter repaints:
    #: during a drag the bar under the pointer gets no hover event
    #: of its own, and a marker nobody asked to paint shows nothing.
    _insertion: int | None = None

    @property
    def insertion(self) -> int | None:
        """The insertion marker's index among the shell tabs
        (#1203), or None with no marker standing."""
        return self._insertion

    @insertion.setter
    def insertion(self, index: int | None) -> None:
        if index == self._insertion:
            return
        self._insertion = index
        self.update()

    def tabSizeHint(self, index):  # noqa: N802
        """The platform's own hint, floored and ceiled for the
        shell tabs — every tab but the "+" itself."""
        size = super().tabSizeHint(index)
        if index != self.plus_index:
            size.setWidth(
                min(max(size.width(), self.min_tab_px()), self.max_tab_px())
            )
        return size

    def paintEvent(self, event) -> None:  # noqa: N802
        """The bar's own paint, then the insertion marker (#1203):
        an accent line where a dragged shell would land — the
        palette's highlight, the tab marks' own accent (#1012)."""
        super().paintEvent(event)
        if self.insertion is None:
            return
        x = self.insertion_x()
        accent = QtGui.QGuiApplication.palette().color(
            QtGui.QPalette.ColorRole.Highlight
        )
        painter = QtGui.QPainter(self)
        painter.setPen(QtGui.QPen(accent, MARKER_PX))
        painter.drawLine(x, 0, x, self.height() - 1)

    def insertion_x(self) -> int:
        """The marker's place (#1203): the left edge of the tab at
        the insertion index — the "+" once the index is past the
        last shell, since the "+" sits directly after it."""
        # paintEvent's None check holds a marker standing here.
        assert self._insertion is not None
        index = min(self._insertion, max(0, self.plus_index))
        return self.tabRect(index).left()

    def tab_px(self, chars: int) -> int:
        """A tab's width for ``chars`` digits of the bar's font
        beside the tab's close button, both sides' padding
        included."""
        digits = self.fontMetrics().horizontalAdvance("0" * chars)
        button = self.style().pixelMetric(
            QtWidgets.QStyle.PixelMetric.PM_SmallIconSize, None, self
        )
        padding = 2 * self.style().pixelMetric(
            QtWidgets.QStyle.PixelMetric.PM_TabBarTabHSpace, None, self
        )
        return digits + button + padding

    def min_tab_px(self) -> int:
        """The floor (#969): three digits of the bar's font beside
        the tab's close button, both sides' padding included."""
        return self.tab_px(MIN_TAB_CHARS)

    def max_tab_px(self) -> int:
        """The ceiling (#1163): the floor's own measure at
        :data:`MAX_TAB_CHARS` — the bar elides a title past it
        at paint."""
        return self.tab_px(MAX_TAB_CHARS)


class ShellSession:
    """One active ssh connection's record (#954): the session's
    number per workspace, its custom title once renamed, the
    title the program inside set last (#1163), and the terminal
    widget running it. The number never repeats inside
    a workspace — a closed session's number is not reused — so
    a title names one session for its whole life."""

    def __init__(self, no: int, widget) -> None:
        self.no = no
        self.title: str | None = None
        #: The program's own title (#1163): what the program
        #: inside set last through OSC 0/2 — the empty string
        #: until it sets one, and again once it clears it.
        self.program_title = ""
        self.widget = widget
        #: The torn-off window holding the shell (#1203), None
        #: while the shell sits in the page's strip: the hub's
        #: one word on where the shell shows, and each strip's
        #: leave to host the shell or let another. A window, not
        #: the window's own class: the strip and the hub compare
        #: holders by identity alone.
        self.holder: QtWidgets.QMainWindow | None = None

    @property
    def label(self) -> str:
        """The tab's title text (#954, #1163): the custom name
        once one stands, else the program's own title while one
        stands, else the session's number."""
        if self.title is not None:
            return self.title
        return self.program_title or str(self.no)


class ShellStrip(QtWidgets.QTabWidget):
    """The strip's window- and drag-facing surface (#1382):
    the strip's own class
    (:class:`~msks.client.gui.shells.ShellTabs`) subclasses
    this seam and answers every member. The attributes are
    annotation-only; the methods are checker-only stubs whose
    shapes the strip's own methods carry exactly."""

    #: The workspace the strip hosts — blank before a host.
    hosted: str

    #: The "+" page: the tab that opens one more shell.
    plus_page: QtWidgets.QWidget

    if TYPE_CHECKING:
        # The strip's own reads and actions, borrowed for the
        # checker: the strip defines them all.

        def bar(self) -> ShellBar: ...

        def sessions(self) -> list[ShellSession]: ...

        def shell_count(self) -> int: ...

        def current_session(self) -> ShellSession | None: ...

        def session_at(self, index: int) -> ShellSession | None: ...

        def restore_tab(self, session: ShellSession, index: int) -> None: ...

        def tear_off(self, no: int, at=None): ...
