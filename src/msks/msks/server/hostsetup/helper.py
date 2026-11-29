"""The owner-exec helper phase.

The setuid copy of the wheel-bundled ``virtiofsd-as`` at
``/usr/local/libexec/msks/virtiofsd-as``, root:msksd 4750 — the
privilege boundary a cross-owner share's virtiofsd execs through
as the workspace's owner (#1087, #1088): the setuid bit makes
every exec privileged, and the daemon's own group alone can exec
it. The copy's source is the binary the platform wheel the venv
phase just installed bundles (``msks/bin/virtiofsd-as``), located
through the venv interpreter in isolated mode: a copy under
libexec, not the setuid bit on the site-packages file, because
``pip install --upgrade`` replaces that file with a plain copy
and the lane would break at the next upgrade with no change to
the config. A venv whose wheel carried no binary — the pure
wheel, every dev build — stands down with a summary line: the
shortcut lane needs no helper, and the daemon's own refusal
names the install when a cross-owner share finds none.

The landing proofs mirror the phases' own shapes. The privileged
shape reads the landed file back — mode 4750, owner root, group
the msksd account's, and a mount that honors the setuid bit —
because ``install`` can land a file whose privilege is missing or
dead text. The target proof mirrors ``verify_daemon_binary`` and
the daemon's own coherence probe: the helper answers
``--print-target`` with one line, and that line is the virtiofsd
the daemon's settings will resolve on this host — the value its
config file carries over the default — so a helper built against
a different virtiofsd refuses here, at install time, with both
paths named. A refusal removes what it landed. The uninstall
mirror removes the file and, best effort, the directory it landed
in.
"""

from __future__ import annotations

import os
from pathlib import Path

from ...config import file_env_overrides
from ...settings import VmmSettings, resolve_virtiofsd
from .configfile import CONFIG_FILE
from .profile import DEBIAN_PROFILE, HostProfile
from .users import DAEMON_USER, group_gid
from .util import (
    HostSetupError,
    file_exists,
    remove_file,
    say,
    sh,
    silent_rmdir,
    silent_unlink,
    which,
)
from .venv import VENV_PYTHON, VENV_ROOT

#: Where the owner-exec helper lands (#1080's distribution shape,
#: the NixOS wrapper's install twin): the location the daemon's
#: own resolution checks after the PATH names, so the default
#: bare name finds it with no unit env line.
HELPER_DIR = "/usr/local/libexec/msks"
HELPER_PATH = "/usr/local/libexec/msks/virtiofsd-as"

#: The mount table the nosuid probe reads — a seam the suite rigs.
MOUNTS_FILE = "/proc/self/mounts"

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

#: The stat the shape proof reads back — a seam the suite rigs.
file_stat = os.stat


def bundled_helper_path() -> str | None:
    """The virtiofsd-as the venv's installed msks bundles, or None
    when the venv's interpreter answers nothing — the copy's
    source. The probe runs the venv python in isolated mode
    (``-I``): no working directory and no ``PYTHON*`` environment
    reach it (#1261 review — a plain ``-c`` puts the cwd first on
    ``sys.path``, and this answer feeds a setuid-root install)."""
    rc, out, _err = sh([VENV_PYTHON, "-I", "-c", BUNDLED_PROBE])
    if rc != 0:
        return None
    answer = out.strip()
    return answer or None


def check_probe_answer(answer: str) -> None:
    """The probe's answer must name a path inside the venv
    (#1261 review): ``-I`` keeps the working directory and
    ``PYTHON*`` out, so an answer outside the venv's root is a
    refusal, never a copy source — the answer feeds a setuid-root
    install, and the venv's own package is the only acceptable
    source."""
    root = os.path.realpath(VENV_ROOT)
    if not os.path.realpath(answer).startswith(root + os.sep):
        raise HostSetupError(
            f"the venv's probe answered {answer}, outside {VENV_ROOT} — "
            "refusing to install a setuid copy from it"
        )


def config_overrides() -> dict:
    """The daemon's config-file layer (#1261 review): the
    ``MSKSD_*`` overrides the daemon's own settings load reads
    from ``/etc/msks/msksd.yaml``. The unit passes no
    ``MSKSD_VIRTIOFSD``, so the file over the default is the
    whole answer for the key the target proof needs. A file that
    will not read or parse answers {} — the daemon refuses it at
    its own startup, and this phase is not the file's validator
    (the best-effort probe shape AGENTS.md names)."""
    if not file_exists(CONFIG_FILE):
        return {}
    try:
        return file_env_overrides(CONFIG_FILE)
    except OSError, ValueError:
        return {}


def configured_virtiofsd() -> str:
    """The virtiofsd the daemon's settings will hold on this host:
    the value its config file carries over the default — the
    value the runtime coherence probe compares the helper's
    target against at every cross-owner start."""
    return config_overrides().get("MSKSD_VIRTIOFSD", VmmSettings.virtiofsd)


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


def ensure_group() -> None:
    """The msksd group the 4750 install execs by: ``useradd -r``
    creates it with the account, but a hand-provisioned account
    can hold no matching group, and the refusal names the fix
    instead of the installer's raw stderr."""
    if group_gid(DAEMON_USER) is None:
        raise HostSetupError(
            f"the {DAEMON_USER} group is absent — the helper's 4750 "
            "install execs by it; create it (groupadd -r "
            f"{DAEMON_USER}), then re-run"
        )


def mount_line_for(path: str, line: str) -> tuple[int, str] | None:
    """One mount-table line's (prefix length, options) when its
    mountpoint holds *path*, else None. The fixed install path
    carries no spaces, so the table's octal escapes never enter
    the comparison."""
    parts = line.split()
    if len(parts) < 4:
        return None
    mountpoint = parts[1]
    if not path.startswith(mountpoint):
        return None
    return len(mountpoint), parts[3]


def better_mount(entry: tuple[int, str], best: tuple[int, str] | None) -> bool:
    """Whether *entry* takes over *best*: a longer mountpoint wins,
    and an equal length takes the later line (an overmount —
    /proc/self/mounts lists the topmost mount last, and the
    topmost is the one the path resolves through)."""
    if best is None:
        return True
    return entry[0] >= best[0]


def longest_mount_options(path: str, lines: list[str]) -> str | None:
    """The options of the mount with the longest mountpoint holding
    *path*, or None when no line's mountpoint holds it."""
    best: tuple[int, str] | None = None
    for line in lines:
        found = mount_line_for(path, line)
        if found is not None and better_mount(found, best):
            best = found
    if best is None:
        return None
    return best[1]


def mount_honors_setuid(path: str) -> bool:
    """Whether the filesystem holding *path* honors the setuid bit
    (#1261 review): the mount with the longest matching prefix
    decides, and a ``nosuid`` option makes every setuid bit on it
    dead text — the landed file reads 4750 and the lane still
    refuses at every exec. A mount table that cannot be read
    answers yes: the mode and owner readback already proved the
    install, and a missing table is a shape the exec itself will
    name."""
    try:
        lines = Path(MOUNTS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return True
    options = longest_mount_options(path, lines)
    if options is None:
        return True
    return "nosuid" not in options.split(",")


def shape_refusal(stat) -> str | None:
    """Why the landed file's shape cannot serve the setuid lane,
    or None when it can: the owner triple first, then the mode —
    each refusal names its own half."""
    gid = group_gid(DAEMON_USER)
    if gid is None or stat.st_uid != 0 or stat.st_gid != gid:
        return (
            f"{HELPER_PATH} did not land root:{DAEMON_USER} — the "
            "setuid lane cannot run; re-run the tool to reinstall it"
        )
    mode = stat.st_mode & 0o7777
    if mode != 0o4750:
        return (
            f"{HELPER_PATH} landed mode {mode:04o}, not 4750 — the "
            f"setuid bit is the lane; check the filesystem under {HELPER_DIR}"
        )
    return None


def verify_install_shape() -> None:
    """The privileged shape read back (#1261 review): mode 4750,
    owner root, group the msksd account's, and a mount that honors
    the setuid bit. ``install`` can land the file with the
    privilege missing (a filesystem that drops it) or dead (a
    nosuid mount ignores the bit at exec), and a green summary
    line over either leaves a lane that refuses at every start.
    The refusal names which half failed."""
    try:
        stat = file_stat(HELPER_PATH)
    except OSError as exc:
        raise HostSetupError(
            f"cannot read {HELPER_PATH} back ({exc}) — the install "
            "did not land"
        ) from exc
    refusal = shape_refusal(stat)
    if refusal is not None:
        raise HostSetupError(refusal)
    if not mount_honors_setuid(HELPER_PATH):
        raise HostSetupError(
            f"the filesystem holding {HELPER_PATH} is mounted nosuid — "
            "the setuid bit never applies there; remount without "
            "nosuid or point MSKSD_VIRTIOFSD_AS at a setuid-capable "
            "install"
        )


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
    """The target proof: the helper's ``--print-target`` answer is
    the virtiofsd the daemon's settings will resolve on this host
    — the value its config file carries over the default, resolved
    the same way the runtime coherence probe resolves it at every
    cross-owner start. The run's PATH carries the profile's admin
    directories first — the same directories the unit's daemon
    searches — and the packages phase installed virtiofsd into
    them before this phase, so the two resolutions agree. A helper
    whose compiled target differs refuses here, at install time,
    with both paths named (the daemon would otherwise refuse each
    cross-owner share at start). Returns the verified target."""
    target = helper_target_answer()
    resolved = resolve_virtiofsd(configured_virtiofsd(), which)
    if os.path.realpath(target) != os.path.realpath(resolved):
        raise HostSetupError(
            f"the helper's virtiofsd target is {target}, but the daemon "
            f"resolves {resolved} on this host — point the daemon's "
            f"virtiofsd (the virtiofsd key in {CONFIG_FILE}, or the "
            "unit's MSKSD_VIRTIOFSD line) at the helper's target, or "
            "install a helper built with the same virtiofsd"
        )
    return target


def stand_down_note() -> str:
    """The summary's line when the venv's release shipped no
    bundled helper: a named absence, not a refusal — the pure
    wheel is a release the operator chose."""
    return (
        "not installed (the venv's msks release ships no bundled "
        "virtiofsd-as — the platform wheel carries it, and "
        "cross-owner shares need one)"
    )


def install_note(target: str) -> str:
    """The summary's line for one landed helper."""
    return f"{HELPER_PATH} (setuid, root:{DAEMON_USER} 4750, execs {target})"


def install_helper(profile: HostProfile = DEBIAN_PROFILE) -> str:
    """Land the helper: a fresh copy each run (the wrapper's own
    rule — an upgrade's plain site-packages copy never lingers at
    the setuid path), root:msksd 4750, then the landing proofs. A
    venv whose release carried no bundled binary stands down with
    the summary's line. A refusal at either proof removes what it
    landed. Returns the summary's line."""
    bundled = bundled_helper_path()
    if bundled is None:
        return stand_down_note()
    check_probe_answer(bundled)
    if not file_exists(bundled):
        return stand_down_note()
    say(profile.tool, f"installing the owner-exec helper at {HELPER_PATH}")
    ensure_group()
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
        # The copy can half-land (copied, then the chown refused):
        # the residue leaves now, and the next re-run's fresh copy
        # is the heal either way.
        silent_unlink(HELPER_PATH)
        raise HostSetupError(f"installing {HELPER_PATH} failed: {err}")
    try:
        verify_install_shape()
        target = verify_helper()
    except HostSetupError:
        silent_unlink(HELPER_PATH)
        raise
    return install_note(target)


def drop_helper() -> str:
    """The phase's mirror: the setuid copy goes, and the directory
    it landed in goes best-effort after it — a stranger's file in
    there keeps the directory, and the sweep never refuses the
    phase over residue."""
    if not remove_file(HELPER_PATH):
        return f"{HELPER_PATH} already absent"
    silent_rmdir(HELPER_DIR)
    return f"{HELPER_PATH} removed"
