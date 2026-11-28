"""The Identity subtab (#1234): the operator's ssh key files. The
identity file is the private half, read in place: ``msks create``
derives the public half from it and copies nothing. The public key
file is the half a bare create plants instead, the form for a key
kept encrypted or held by a hardware token. Both carry **Browse…**
buttons beside their fields (the platform's own picker,
:func:`msks.client.gui.settingspage.fields.pick_file`); a path types
free as well.

This module imports PySide6 at module scope, the screens' own
contract: nothing imports it at CLI parse time (#927).
"""

from __future__ import annotations

from .fields import Panel
from .vocabulary import IDENTITY_LABEL


class IdentityPanel(Panel):
    """The Identity subtab (#1234): the identity file and the public
    key file, each with a file picker."""

    def __init__(self, page, parent=None) -> None:
        super().__init__(page, IDENTITY_LABEL, parent)
        self.text("identity_file", browse="file")
        self.text("pubkey_file", browse="file")
        self.load()
