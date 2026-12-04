"""The plain mixins' host bases (#1382): the GUI's mixins —
:mod:`msks.client.gui.dialogs`' Centered and BridgeClose,
:mod:`msks.client.gui.statusflash`'s StatusFlash,
:mod:`msks.client.gui.feedpage`'s FeedPage, and
:mod:`msks.client.gui.images.buttons`' ButtonRows — ride a
host class that mixes them in beside a Qt base: a ``QDialog``
for the dialogs' hosts, a ``QWidget`` for the tabs'. The
checker cannot see that base: it arrives through the host's
own class statement, and the mixin modules hold no import that
names it. Each mixin subclasses the base it borrows from here,
so the checker reads the base the host really carries — the
parent a button takes, the ``isVisible`` a feed reads, the
``super()`` a centered dialog's ``exec`` climbs, the receiver
a timeout takes.

At runtime both names are ``object`` and the typing-only import
never runs: the mixins stay the plain classes they always were,
mixed in beside the host's own Qt base, and this module stays
importable with no binding — the dialogs' module keeps its
"plain Python, no Qt" contract through it.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PySide6 import QtWidgets

    #: The dialogs' host base: the ``QDialog`` every dialog
    #: mixin's host mixes it in beside.
    HostDialog = QtWidgets.QDialog

    #: The tabs' host base: the ``QWidget`` every tab mixin's
    #: host mixes it in beside.
    HostWidget = QtWidgets.QWidget
else:
    HostDialog = object
    HostWidget = object
