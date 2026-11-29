"""The host-side venv: the shared install the brew-prefix links
point at (#1118, #1080's macOS follow-along).

The daemon lives in the VM; the client runs on the Mac, and the
brew-prefix links used to point at the installing user's uv tool
dir — a second user's bare ``msks`` resolved and died on the
permissions of a home it could not cross. The shared install at
``/opt/msks`` (the venv, the uv-managed 3.14 beside it, the
bootstrap uv) serves every account the same way the Linux tools'
does. ``/opt`` is root-owned ground on macOS, so the tool takes a
privileged step at each end of the shared install: sudo creates
the tree owned by the installing user, and the uninstall
mirror's ``sudo rmdir`` takes the emptied root back out (#1248).
The tree's contents are the user's own, so they go without sudo.
Everything under the root stays user-writable and
world-readable, and the rest of the tool keeps its no-sudo
shape.
"""

from __future__ import annotations

import grp
import os
import pwd
from pathlib import Path

from ..hostsetup.venv import (
    VENV_MARKER,
    VENV_ROOT,
    check_wheel,
    landed_venv,
    refuse_dev_build,
    rmtree,
)
from .base import MacSetupError, run, say


def ensure_shared_root() -> None:
    """sudo creates ``/opt/msks`` owned by the installing user,
    once: the directory is root-owned ground on macOS, and the
    tool owns everything under it afterwards (a tree already
    writable takes no sudo — the re-run's shape). A sudo that
    cannot answer is run()'s own named refusal."""
    if Path(VENV_ROOT).is_dir() and os.access(VENV_ROOT, os.W_OK):
        return
    account = pwd.getpwuid(os.getuid())
    group = grp.getgrgid(os.getgid()).gr_name
    say(f"creating {VENV_ROOT} through sudo (/opt is root-owned on macOS)")
    run(
        [
            "sudo",
            "install",
            "-d",
            "-o",
            account.pw_name,
            "-g",
            group,
            "-m",
            "0755",
            VENV_ROOT,
        ]
    )


def install_host_venv(wheel: str | None) -> str:
    """The host-side half of the venv phase (#1118): the refusals
    that precede every side effect (a dev build without a wheel,
    a wheel that disagrees with the tool's version), the shared
    root, then the same landed middle the Linux tools run — over
    MacSetupError and this tool's own say. Returns the summary's
    venv line."""

    def tell(message: str) -> None:
        say(message)

    refuse_dev_build(wheel, MacSetupError)
    check_wheel(wheel, MacSetupError)
    ensure_shared_root()
    return landed_venv(wheel, MacSetupError, tell)


def sweep_root_contents(root: Path) -> None:
    """The tree's contents, as the installing user: every entry
    under the root goes — a directory through the shared rmtree
    seam, a file or a link by name. An entry that will not leave
    is the named refusal (the sweep needs write on the root only,
    the user's own ground, so a failure here is a real one, never
    the root-owned parent's permissions)."""
    try:
        for entry in root.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                rmtree(entry)
            else:
                entry.unlink()
    except OSError as exc:
        raise MacSetupError(f"cannot remove {VENV_ROOT} ({exc})") from exc


def is_strangers_root(root: Path, held: bool) -> bool:
    """Whether the root is a stranger's: a path that is not this
    tool's directory shape (a file where the root stands), or a
    directory holding no venv and something of the operator's.
    Ground the probe cannot read answers foreign the same way —
    dictation's ``is_ours`` law, never a claim on unreadable
    ground. An empty directory is not a stranger's: it is the
    state a pre-#1248 uninstall left behind, and it goes."""
    if not root.is_dir():
        return True
    if held:
        return False
    try:
        return any(root.iterdir())
    except OSError:
        return True


def remove_host_venv() -> str:
    """The uninstall arm's mirror (#1248): the tree's contents
    are the installing user's own (ensure_shared_root's chown),
    so they go without sudo — but the root directory itself is
    an entry on /opt, root-owned ground, and removing an entry
    needs write on its parent: the install's privileged step
    comes back as its mirror, ``sudo rmdir`` on the emptied root
    (an empty directory only, so the step never removes an
    operator's stray file). A stranger's root is left as-is and
    named; an absent root is already gone."""
    root = Path(VENV_ROOT)
    if not root.exists():
        return f"{VENV_ROOT} already absent"
    held = Path(VENV_MARKER).exists()
    if is_strangers_root(root, held):
        return f"{VENV_ROOT} holds no venv (left as-is)"
    sweep_root_contents(root)
    say(f"removing {VENV_ROOT} through sudo (/opt is root-owned on macOS)")
    run(["sudo", "rmdir", VENV_ROOT])
    if held:
        return f"{VENV_ROOT} removed (the venv, the provisioned Python, uv)"
    return f"{VENV_ROOT} removed (empty)"
