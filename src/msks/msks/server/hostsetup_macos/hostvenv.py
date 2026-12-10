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

The #1455 callable: :func:`host_venv` — the sudo step is a
caller-chosen parameter. The CLI's caller takes it (the shared
install's own shape); the app's caller never does (the bundle
is the Python, and the per-user root #1458 names needs no
privileged step — the phase stands down and the landed middle's
own mkdir covers user ground).
"""

from __future__ import annotations

import grp
import os
import pwd
import subprocess
from pathlib import Path

from ..hostsetup.venv import (
    VENV_MARKER,
    VENV_ROOT,
    check_wheel,
    landed_venv,
    refuse_dev_build,
    rmtree,
)
from .base import (
    Command,
    Lines,
    MacSetupError,
    PhaseResult,
    Runner,
    Tell,
    phase_done,
    phase_failed,
    say,
    tell_or_say,
)


def runner_sh(runner: Runner):
    """The shared venv middle's ``sh`` seam over the runner
    (#1455): every child the phase runs — uv itself, the venv
    build, the wheel install, the interpreter probes — lands in
    the runner's command log with its argv and exit, beside
    every other subprocess the phases run; a binary the host
    does not carry or a timeout answers the sh contract's own
    (-1, "", reason) shape, unrecorded (nothing ran)."""

    def sh(cmd, timeout=10.0, env=None):
        try:
            done = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return -1, "", f"{cmd[0]}: {exc}"
        runner.commands.append(Command(list(cmd), done.returncode))
        return done.returncode, done.stdout, done.stderr

    return sh


def host_venv(
    runner: Runner,
    *,
    wheel: str | None,
    sudo: bool = True,
    tell: Tell | None = None,
) -> PhaseResult:
    """The host-venv phase callable (#1455): the refusals that
    precede every side effect (a dev build without a wheel, a
    wheel that disagrees with the tool's version), the shared
    root, then the landed middle — the summary's venv line as the
    result's line. The sudo step runs only for a caller that
    takes it; one that never escalates stands the step down
    (user ground needs none)."""
    lines = Lines(tell)
    start = len(runner.commands)
    try:
        note = install_host_venv(runner, wheel, tell=lines, sudo=sudo)
    except MacSetupError as exc:
        return phase_failed(runner, lines, start, exc)
    lines(note)
    return phase_done(runner, lines, start, payload=note)


def ensure_shared_root(
    runner: Runner, tell: Tell | None = None, sudo: bool = True
) -> None:
    """sudo creates ``/opt/msks`` owned by the installing user,
    once: the directory is root-owned ground on macOS, and the
    tool owns everything under it afterwards (a tree already
    writable takes no sudo — the re-run's shape). A sudo that
    cannot answer is the runner's own named refusal. A caller
    that never escalates (the app's per-user path, #1458) stands
    the privileged step down: the landed middle's own mkdir
    covers user ground, and a caller that points the phase at
    root-owned ground without sudo hears the mkdir's refusal —
    the phase never escalates on its own."""
    tell = tell_or_say(tell)
    if Path(VENV_ROOT).is_dir() and os.access(VENV_ROOT, os.W_OK):
        return
    if not sudo:
        return
    account = pwd.getpwuid(os.getuid())
    group = grp.getgrgid(os.getgid()).gr_name
    tell(f"creating {VENV_ROOT} through sudo (/opt is root-owned on macOS)")
    runner.run(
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


def install_host_venv(
    runner: Runner,
    wheel: str | None,
    tell: Tell | None = None,
    sudo: bool = True,
) -> str:
    """The host-side half of the venv phase (#1118): the refusals
    that precede every side effect (a dev build without a wheel,
    a wheel that disagrees with the tool's version), the shared
    root, then the same landed middle the Linux tools run — over
    MacSetupError and this tool's own say. Returns the summary's
    venv line."""
    tell = tell_or_say(tell)

    def tell_line(message: str) -> None:
        tell(message)

    refuse_dev_build(wheel, MacSetupError)
    check_wheel(wheel, MacSetupError)
    ensure_shared_root(runner, tell, sudo)
    return landed_venv(wheel, MacSetupError, tell_line, runner_sh(runner))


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


def remove_host_venv(runner: Runner) -> str:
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
    runner.run(["sudo", "rmdir", VENV_ROOT])
    if held:
        return f"{VENV_ROOT} removed (the venv, the provisioned Python, uv)"
    return f"{VENV_ROOT} removed (empty)"
