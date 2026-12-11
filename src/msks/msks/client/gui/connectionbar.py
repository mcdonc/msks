"""The connection picker's button (phase 5 of #924, #1009): the
tool button the workspace list's bottom bar carries — the
standing connection's name beside a menu of the presenter's
presets, the standing one checked. The button is the bar's own
child, never a pane of its own: its menu opens above the bar it
rides in, at the window's bottom edge (#1177). The widget stays
thin — it renders
:class:`msks.client.gui.connection.ConnectionPreset` rows and
forwards picks as ``picked(preset)``; the application and the
re-dial belong to the presenter and the window path.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time, and the
workspace list (itself lazily imported on the window path) owns
the import.
"""

from PySide6 import QtCore, QtWidgets

from .connection import ConnectionPreset

#: The button's plain label (#1009): no preset marking itself
#: reads as this — the dial still stands, the menu still offers
#: every preset.
NO_STANDING = "connection"

#: The connection glyph the button draws (#1009): the style's
#: own network-drive emblem, the stock icon every platform
#: ships for a link.
LINK_ICON = QtWidgets.QStyle.StandardPixmap.SP_DriveNetIcon

#: The daemon-down state's own menu entry (#1457): the route back
#: into onboarding when a working install later breaks — the
#: picker's menu carries it while the listing's connection stands
#: unreachable, on the one platform whose app owns the setup.
SETUP_OFFER = "Set up this Mac…"


class ConnectionButton(QtWidgets.QToolButton):
    """The standing connection's button (#1009): the name beside
    a menu of the presenter's presets, a pick crossing as
    ``picked(preset)`` — the button itself holds no connection
    state."""

    picked = QtCore.Signal(object)

    #: The route back into onboarding (#1457): the menu entry the
    #: daemon-down state carries, clicked where a working install
    #: broke and the operator wants the setup again.
    setup_requested = QtCore.Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._setup_offered = False
        self.setText(NO_STANDING)
        self.setIcon(self.style().standardIcon(LINK_ICON))
        self.setToolButtonStyle(
            QtCore.Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.setPopupMode(
            QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup
        )
        self.setToolTip("The daemon this window talks to")

    def host(self, presets: list[ConnectionPreset]) -> None:
        """The menu from the presenter's rows (#1009): one action
        per preset, its text the name beside the address and a
        check on the standing one, the button's own label naming
        the standing connection."""
        gone = self.menu()
        menu = QtWidgets.QMenu(self)
        standing = NO_STANDING
        for preset in presets:
            action = menu.addAction(f"{preset.name} — {preset.address}")
            action.setObjectName(f"preset-{preset.kind}-{preset.name}")
            action.setCheckable(True)
            action.setChecked(preset.active)
            action.triggered.connect(
                lambda _=False, row=preset: self.picked.emit(row)
            )
            if preset.active:
                standing = preset.name
        self._seat_setup_offer(menu)
        self.setMenu(menu)
        if gone is not None:
            gone.deleteLater()  # the replaced menu leaves with its lambdas
        self.setText(standing)

    def offer_setup(self, standing: bool) -> None:
        """The daemon-down state's affordance (#1457): while the
        listing's connection stands unreachable, the menu carries
        **Set up this Mac…** as the route back into onboarding;
        an answer resolves the outage and the entry leaves. The
        caller says whether the platform owns the offer at all —
        the macOS app's own gate, never a Linux window's."""
        self._setup_offered = standing
        menu = self.menu()
        if menu is not None:
            self._seat_setup_offer(menu)

    def _seat_setup_offer(self, menu: QtWidgets.QMenu) -> None:
        """The offer seated on the menu as it stands: dropped and
        re-added, so a re-hosted menu keeps the state the outage
        left, the entry always last (below the presets, a
        separator ahead of it)."""
        for action in list(menu.actions()):
            if action.text() == SETUP_OFFER:
                menu.removeAction(action)
                action.deleteLater()
        if not self._setup_offered:
            return
        menu.addSeparator()
        action = menu.addAction(SETUP_OFFER)
        action.setObjectName("connection-setup")
        action.triggered.connect(lambda _=False: self.setup_requested.emit())
