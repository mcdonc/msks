"""The shared shell-and-filesystem vocabulary.

Every phase speaks these: ``sh`` runs a command and names its
failure, the file helpers write and remove atomically, the
os-release readers carry the platform gate's evidence, and
:class:`HostSetupError` is the named refusal every phase raises.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from stat import S_ISDIR

OS_RELEASE = "/etc/os-release"


class HostSetupError(Exception):
    """A named refusal: what is needed and why, before (or at) the
    step that cannot proceed."""


def sh(
    cmd: list[str], timeout: float = 10.0, env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """Run one command, capturing its answer — doctor's run shape,
    exceptions included: a timeout or a missing binary answers
    (-1, "", reason) so every caller reports one shape of failure."""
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
    return done.returncode, done.stdout, done.stderr


def say(tool: str, message: str) -> None:
    print(f"{tool}: {message}")


def am_root() -> bool:
    return os.geteuid() == 0


def os_release_id() -> str:
    """The os-release ID (``debian`` on the targeted hosts), or ""
    when the file is missing or carries no ID."""
    try:
        lines = Path(OS_RELEASE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        if line.startswith("ID="):
            return line[3:].strip().strip('"')
    return ""


def os_release_version_id() -> str:
    """The os-release VERSION_ID (``24.04`` on Ubuntu noble), or
    "" under the same absences os_release_id answers "" for."""
    try:
        lines = Path(OS_RELEASE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        if line.startswith("VERSION_ID="):
            return line[len("VERSION_ID=") :].strip().strip('"')
    return ""


def version_tuple(text: str) -> tuple[int, ...] | None:
    """Dot-separated integers as a comparable tuple, or None when
    the text carries anything else (rolling releases ship no
    VERSION_ID; a nonnumeric one compares as unknown)."""
    try:
        return tuple(int(part) for part in text.split("."))
    except ValueError:
        return None


def write_file(path: str, text: str) -> None:
    """Install one root-owned config file (mode 0644). The parent
    is created when absent (a minimal Debian (a slim image, a
    container) ships without /etc/sysctl.d until procps lands) as
    0755 whatever the caller's umask: a directory the run creates
    must stay traversable by the service account that reads the
    file, and `sudo` hands the tool the caller's umask (#1227). A
    parent already there keeps its mode."""
    target = Path(path)
    if not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.parent.chmod(0o755)
    target.write_text(text, encoding="utf-8")
    os.chown(target, 0, 0)
    target.chmod(0o644)


def read_file(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def file_exists(path: str) -> bool:
    """Whether one landed file is there — the existence probe the
    uninstall phases gate on (write_file's read-side twin). A
    dangling symlink counts as present: the tool lands real
    files, so a link at a landed path is a stranger's, and the
    unlink that follows removes the link itself, never its
    target."""
    target = Path(path)
    return target.exists() or target.is_symlink()


def remove_file(path: str) -> bool:
    """Remove one landed file — write_file's mirror, the seam the
    tests rig. True when the file was there, False when it was
    already gone (the idempotent re-run — including a file that
    vanishes between the probe and the unlink); an unlink that
    itself fails is a named refusal."""
    if not file_exists(path):
        return False
    try:
        Path(path).unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise HostSetupError(
            f"cannot remove {path} ({exc.strerror or exc})"
        ) from None
    return True


def replace_file(source: Path, target: Path) -> None:
    """One atomic rename — the seam the tests rig."""
    os.replace(source, target)


def which(tool: str) -> str | None:
    return shutil.which(tool)


#: Debian's admin directories: the systemd user manager's default
#: PATH carries them (the daemon's own search path), while a
#: non-root login shell's may not (#601).
PATH_EXTRA_DIRS = ("/usr/local/sbin", "/usr/sbin", "/sbin")


def silent_unlink(path: str) -> None:
    """Best-effort cleanup on the refusal paths; the error that
    caused the refusal is the message, not the cleanup's."""
    try:
        os.unlink(path)
    except OSError:
        pass


def silent_rmdir(path: str) -> None:
    """Best-effort removal of one empty directory — the parent a
    landed file's own removal can leave behind. A directory that
    holds anything stays; the phase that calls this never refuses
    over residue."""
    try:
        os.rmdir(path)
    except OSError:
        pass


def invoked_as() -> str:
    """The entrypoint's own absolute path, for the sudo hint: an
    install root's PATH does not carry (a venv's bin, above all),
    so the bare name cannot work there — the hint names the path
    that does."""
    return str(Path(sys.argv[0]).resolve())


def chown_path(path: Path, uid: int, gid: int) -> None:
    """os.chown, as a seam the suite can pin."""
    os.chown(path, uid, gid)


def chmod_path(path: str, mode: int) -> None:
    """os.chmod, as a seam the suite can pin (chown_path's twin
    — the .deb's postinst grants the helper's setuid shape with
    it, #1513)."""
    os.chmod(path, mode)


def tree_size(path: str) -> int:
    """The apparent size of one tree's files, in bytes — the
    uninstall summary's kept-state evidence. Symlinks count
    their own size, a walk that cannot read an entry counts
    what it could (a summary never refuses), and a missing tree
    is empty."""
    total = 0
    stack: list[str] = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    stat = entry.stat(follow_symlinks=False)
                    if S_ISDIR(stat.st_mode):
                        stack.append(entry.path)
                    else:
                        total += stat.st_size
        except OSError:
            continue
    return total


def human_size(count: int) -> str:
    """Bytes as the summary's word: the largest binary unit the
    count fills, one decimal, plain bytes under a KiB."""
    size = float(count)
    unit = "B"
    steps = {"B": "KiB", "KiB": "MiB", "MiB": "GiB", "GiB": "TiB"}
    while size >= 1024 and unit != "TiB":
        size /= 1024
        unit = steps[unit]
    if unit == "B":
        return f"{int(size)} B"
    return f"{size:.1f} {unit}"
