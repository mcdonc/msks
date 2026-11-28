"""The Files subtab (#1226): the paths and the manifest the client
reads around its own config — the cache root, the state root, and
the published channel's manifest URL. The two directories carry
**Browse…** buttons beside their fields (the platform's own picker,
:func:`msks.client.gui.settingspage.fields.pick_directory`); a path
types free as well. The key files stand on the Identity subtab
(#1234).

This module imports PySide6 at module scope, the screens' own
contract: nothing imports it at CLI parse time (#927).
"""

from __future__ import annotations

from .fields import Panel
from .vocabulary import FILES_LABEL


class FilesPanel(Panel):
    """The Files subtab (#1226): two directory fields with a
    directory picker, and the manifest URL."""

    def __init__(self, page, parent=None) -> None:
        super().__init__(page, FILES_LABEL, parent)
        self.text("cache_dir", browse="dir")
        self.text("state_dir", browse="dir")
        self.text("image_manifest_url")
        self.load()
