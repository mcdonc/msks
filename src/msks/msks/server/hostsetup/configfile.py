"""The daemon's config-file phase.

``/etc/msks/msksd.yaml`` is the one path a bare ``msksd`` reads
(#1227). The daemon never writes the file itself: the ``msksd``
account cannot write ``/etc/msks``, and a missing file means
environment variables and defaults. The setup lands the commented
template there (root, 0644) so the location is discoverable, an
existing file is the operator's and stays, and ``--uninstall``
removes what the run landed.
"""

from __future__ import annotations

from ...config import DEFAULT_CONFIG_PATH, render_template
from .util import file_exists, remove_file, write_file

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


def drop_config_file() -> str:
    """The uninstall's mirror: the landed file leaves. An operator's
    edited file leaves with it, the sysctl and modules files' rule:
    the run removes what sits at the path it owns."""
    if not remove_file(CONFIG_FILE):
        return f"{CONFIG_FILE} already absent"
    return f"{CONFIG_FILE} removed"
