"""The owner-exec helper phase.

The setuid copy of the wheel-bundled ``virtiofsd-as`` at
``/usr/local/libexec/msks/virtiofsd-as``, root:msksd 4750 — the
privilege boundary a cross-owner share's virtiofsd execs through
as the workspace's owner (#1087, #1088): the setuid bit makes
every exec privileged, and the daemon's own group alone can exec
it. The copy's source is the binary the platform wheel the venv
phase just installed bundles (``msks/bin/virtiofsd-as``): a copy
under libexec, not the setuid bit on the site-packages file,
because ``pip install --upgrade`` replaces that file with a
plain copy and the lane would break at the next upgrade with no
change to the config. A venv whose wheel carried no binary —
the pure wheel, every dev build — stands down with a summary
line: the shortcut lane needs no helper, and the daemon's own
refusal names the install when a cross-owner share finds none.

The landing proof mirrors ``verify_daemon_binary``: the landed
helper answers ``--print-target`` with one line, and that line is
the virtiofsd the daemon resolves on this host, so the coherence
probe at every cross-owner start passes — a helper built against
a different virtiofsd refuses here, at install time, with both
paths named. The uninstall mirror removes the file and, best
effort, the directory it landed in.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .profile import HostProfile

from ...settings import VmmSettings, resolve_virtiofsd
from .profile import DEBIAN_PROFILE, HostProfile
from .users import DAEMON_USER
from .util import (
    HostSetupError,
    file_exists,
    remove_file,
    say,
    sh,
    silent_rmdir,
    which,
)
from .venv import VENV_PYTHON

#: Where the owner-exec helper lands (#1080's distribution shape,
#: the NixOS wrapper's install twin): the location the daemon's
#: own resolution checks after the PATH names, so the default
#: bare name finds it with no unit env line.
HELPER_DIR = "/usr/local/libexec/msks"
HELPER_PATH = "/usr/local/libexec/msks/virtiofsd-as"

#: The probe that names the helper binary the venv's installed
#: package bundles: find_spec locates the package without
#: importing it, and the probe prints the msks/bin path the
#: platform wheel ships (an empty line when the package is
#: absent — the create step's own probe shape).
BUNDLED_PROBE = (
    "import importlib.util, pathlib; "
    "spec = importlib.util.find_spec('msks'); "
    "print(pathlib.Path(spec.origin).parent / 'bin' / 'virtiofsd-as' "
    "if spec and spec.origin else '')"
)


def bundled_helper_path() -> str | None:
    """The virtiofsd-as the venv's installed msks bundles, or None
    when the venv's interpreter answers nothing — the copy's
    source, over the same ``sh`` seam installed_version()
    probes."""
    rc, out, _err = sh([VENV_PYTHON, "-c", BUNDLED_PROBE])
    if rc != 0:
        return None
    answer = out.strip()
    return answer or None


def ensure_helper_dir() -> None:
    """The directory the helper lands in, 0755 whatever the
    caller's umask — the traversal chain the msksd group crosses
    to reach the exec (write_file's own parent rule, one level
    deeper: /usr/local/libexec itself may be absent on a minimal
    host). A directory already there keeps its mode."""
    saved = os.umask(0o022)
    try:
        Path(HELPER_DIR).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HostSetupError(f"cannot create {HELPER_DIR} ({exc})") from exc
    finally:
        os.umask(saved)


def install_helper(profile: HostProfile = DEBIAN_PROFILE) -> str:
    """Land the helper: a fresh copy each run (the wrapper's own
    rule — an upgrade's plain site-packages copy never lingers at
    the setuid path), root:msksd 4750, then the landing proof. A
    venv whose release carried no bundled binary stands down with
    the summary's line instead of refusing — the pure wheel is a
    release the operator chose, and the daemon names the missing
    install when a cross-owner share needs it. Returns that
    line."""
    bundled = bundled_helper_path()
    if bundled is None or not file_exists(bundled):
        return (
            "not installed (the venv's msks release ships no bundled "
            "virtiofsd-as — the platform wheel carries it, and "
            "cross-owner shares need one)"
        )
    say(profile.tool, f"installing the owner-exec helper at {HELPER_PATH}")
    ensure_helper_dir()
    rc, _out, err = sh(
        [
            "install",
            "-o",
            "root",
            "-g",
            DAEMON_USER,
            "-m",
            "4750",
            bundled,
            HELPER_PATH,
        ]
    )
    if rc != 0:
        raise HostSetupError(f"installing {HELPER_PATH} failed: {err}")
    target = verify_helper()
    return f"{HELPER_PATH} (setuid, root:{DAEMON_USER} 4750, execs {target})"


def probe_refusal_detail(err: str, out: str) -> str:
    """What a failed or empty ``--print-target`` answer left:
    stderr first, then stdout, then the no-output word."""
    if err.strip():
        return err.strip()
    if out.strip():
        return out.strip()
    return "no output"


def helper_target_answer() -> str:
    """The landed helper's ``--print-target`` answer: one line —
    anything else (a nonzero exit, no line, many lines) is a
    named refusal, because a copy that does not answer the probe
    is not the helper."""
    rc, out, err = sh([HELPER_PATH, "--print-target"])
    lines = [line for line in out.splitlines() if line.strip()]
    if rc != 0 or len(lines) != 1:
        detail = probe_refusal_detail(err, out)
        raise HostSetupError(
            f"{HELPER_PATH} --print-target did not answer one line "
            f"({detail}) — the landed copy is not the helper"
        )
    return lines[0].strip()


def verify_helper() -> str:
    """The landing proof: the helper's ``--print-target`` answer
    is the virtiofsd the daemon resolves on this host — the same
    comparison the daemon's coherence probe makes at every
    cross-owner start, so a helper whose compiled target differs
    from the host's resolved virtiofsd refuses here, at install
    time, with both paths named (the daemon would otherwise
    refuse each cross-owner share at start). Returns the verified
    target."""
    target = helper_target_answer()
    resolved = resolve_virtiofsd(VmmSettings.virtiofsd, which)
    if os.path.realpath(target) != os.path.realpath(resolved):
        raise HostSetupError(
            f"the helper's virtiofsd target is {target}, but the daemon "
            f"resolves {resolved} on this host — set MSKSD_VIRTIOFSD to "
            "the helper's target, or install a helper built with the "
            "same virtiofsd"
        )
    return target


def drop_helper() -> str:
    """The phase's mirror: the setuid copy goes, and the directory
    it landed in goes best-effort after it — a stranger's file in
    there keeps the directory, and the sweep never refuses the
    phase over residue."""
    if not remove_file(HELPER_PATH):
        return f"{HELPER_PATH} already absent"
    silent_rmdir(HELPER_DIR)
    return f"{HELPER_PATH} removed"
