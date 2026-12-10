"""The listing's daemon-outage affordances (#1457).

The outage state behind a failed refresh — the state
:mod:`msks.client.gui.statusflash` paints on the status line —
carries its own affordances here: the outage signal the window
path hooks (the onboarding window's startup auto-open, and the
re-dial's fresh wiring), and the connection picker's **Set up
this Mac…** menu entry, seated while no daemon answers and
resolved when one does. A mixin riding the listing's host
beside the flash, so the listing's own module keeps its
listing responsibilities alone.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time, and the listing
loads it beside its Qt-bearing imports.
"""

import sys
from typing import TYPE_CHECKING

from PySide6 import QtCore

from .hostbases import HostWidget

if TYPE_CHECKING:
    from .connectionbar import ConnectionButton


class OutageOffer(HostWidget):
    """The listing's outage affordances (#1457): the signal that
    crosses when a refresh fails unreachable, and the picker's
    menu entry the standing outage seats. The listing's failure
    slot calls :meth:`note_outage` with the failure's reach;
    a landed listing calls :meth:`resolve_outage`."""

    #: The first unanswered refresh (#1457): the window path's
    #: own hook — the probe the CLI's ``msks ls`` makes is this
    #: same listing refresh, and an outage on it (the daemon
    #: answered nothing) is the caller's cue to offer the
    #: onboarding window.
    daemon_outage = QtCore.Signal()

    #: The listing's connection picker — the host screen's own
    #: child, seated in the status row's bar (the
    #: ``connection`` attribute every listing carries, typed on
    #: the screen). The mixin reaches the button's offer arm
    #: through it; the declaration stays the screen's, so the
    #: override the host's widget write would carry never
    #: forms.
    connection: ConnectionButton

    def note_outage(self, unreachable: bool) -> None:
        """One failed refresh's reach arm: an unreachable daemon
        seats the picker's offer — the macOS app's alone, the one
        platform whose window owns the setup — and crosses the
        outage for the window path to act on; a refusal that
        answers touches nothing. The word carries
        :attr:`RestFailure.reach`'s own meaning: True is the
        daemon that answered nothing."""
        if not unreachable:
            return
        self.connection.offer_setup(sys.platform == "darwin")
        self.daemon_outage.emit()

    def resolve_outage(self) -> None:
        """An answer landed: the standing outage's offer leaves
        the picker's menu with it."""
        self.connection.offer_setup(False)
