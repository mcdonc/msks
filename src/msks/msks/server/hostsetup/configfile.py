"""The daemon's config-file phase.

``/etc/msks/msksd.yaml`` is the one path a bare ``msksd`` reads
(#1227). The daemon never writes the file itself: the ``msksd``
account cannot write ``/etc/msks``, and a missing file means
environment variables and defaults. The setup lands the commented
template there (root, 0644) so the location is discoverable, an
existing file is the operator's and stays, and ``--uninstall``
leaves it: the tool keeps no record of which run wrote the file,
and an operator's settings survive the uninstall like
``/var/lib/msksd`` does.
"""

from __future__ import annotations

from ...config import render_template
from ...spec.hosts import DEFAULT_CONFIG_PATH
from .util import file_exists, write_file

#: Where the setup lands the template: the daemon's own default
#: path, imported from the module that defines it so the two
#: cannot drift.
CONFIG_FILE = DEFAULT_CONFIG_PATH


def land_config_file() -> str:
    """The daemon's config file, landed when missing. A file already
    there is the operator's edits and stays (a re-run never clobbers
    it); the summary line says which happened."""
    if file_exists(CONFIG_FILE):
        return f"{CONFIG_FILE} present (kept)"
    write_file(CONFIG_FILE, render_template())
    return (
        f"{CONFIG_FILE} written (the commented template; edit it, "
        "then restart msksd)"
    )


def kept_config_note() -> str:
    """The uninstall summary's line: the config file stays, written
    by the setup or by the operator, and the line says how to remove
    it."""
    if not file_exists(CONFIG_FILE):
        return f"{CONFIG_FILE} already absent"
    return (
        f"{CONFIG_FILE} stays (the daemon's settings; remove it by "
        "hand when you want it gone)"
    )
