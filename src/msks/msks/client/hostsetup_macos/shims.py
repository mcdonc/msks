"""The optional CLI link (#1458): the app's terminal command.

The bundle carries the client from phase 1 (#1452) —
``Contents/MacOS/msks --cli`` beside
``Contents/Resources/bin/{msks,msks-term-popup}`` — and this
phase offers the terminal command the app's own way: two small
shims at ``~/.local/bin`` (user-writable ground, created if
missing, no sudo anywhere) that exec the bundle's entry points
by absolute path. Each shim carries :data:`SENTINEL` — the
mark the re-run refreshes, the uninstall (#1460) will
recognise, and a foreign file at a path never carries: the
dictation shims' own shape (#1216). A foreign file is kept and
named, never overwritten.

The ``/opt/msks`` shared install never enters the app's path
(#1458): the CLI's caller keeps it for the shell user who ran
``msks-setup-macos-host`` (#1118's reason — a second user's
bare ``msks`` on a brew-linked machine resolves through it),
and an install that already stands is left alone. The app adds
beside it; the removal question is #1460's, and it names what
it would remove.

The PATH is the operator's own (the Homebrew shape, decided in
#1458): the app never edits a shell profile. When
``~/.local/bin`` is not on the shell's ``PATH``, the row's
line prints the export line to add by hand.

The translocation rule (#1459): a first launch opened through
the Gatekeeper wall may run the app from the randomized
read-only mount macOS builds for it (a path under
``…/AppTranslocation/<uuid>/d/`` that dies with the process).
A shim written from that run would exec a dead path, and the
criterion is stricter — the translocated path appears in
nothing the app persists — so the row stands down while the
bundle runs translocated, its note naming the move-and-rerun
remedy. The login item needs no such guard: its plist names
``open``, never a path.

The CLI's identity holds through both doors: the GUI's
spawned shells re-invoke the client through
:func:`msks.client.reinvoke.module_argv` — ``sys.executable
-m msks.client.cli`` — and inside the bundle ``sys.executable``
is the bundled interpreter under ``Contents/Resources/Python``
whose site-packages carry ``msks`` (the launcher execs the
interpreter with its own path as ``argv[0]``, so
``sys.executable`` resolves to it, and the build's smoke pins
that exec argv, #1496; the GUI's own door was verified live
against the running VM's daemon), so a
shell the GUI
opens and a shim-opened CLI are the same client over the same
config.
"""

from __future__ import annotations

import os
import shlex
from pathlib import Path

from .base import (
    Lines,
    MacSetupError,
    Outcome,
    PhaseResult,
    Runner,
    Tell,
    phase_done,
    phase_failed,
    phase_skipped,
)

#: The commands the link lands (#1458): the client's own pair,
#: a bare ``msks`` for every shell and the consent-terminal
#: launcher beside it.
SHIM_COMMANDS = ("msks", "msks-term-popup")

#: The line every landed shim carries: the app's own mark — a
#: re-run refreshes it, the uninstall (#1460) recognises it,
#: and a foreign file never carries it. The dictation shims'
#: own shape (#1216), the app's own word.
SENTINEL = "Landed by the msks app"

#: The shims' ground (#1458): the per-user bin dir the FHS
#: convention names, user-writable, created if missing.
LOCAL_BIN = Path("~/.local/bin").expanduser()

#: The path segment Gatekeeper's randomized mount carries
#: (#1459): a quarantined app opened through the right-click →
#: Open wall may run from
#: ``/private/var/folders/…/AppTranslocation/<uuid>/d/msks.app``,
#: a read-only copy that vanishes when the app quits. Nothing
#: the app persists may name it.
TRANSLOCATION_MARK = "AppTranslocation"


def translocated(contents: Path | None) -> bool:
    """Whether the bundle runs from Gatekeeper's randomized
    read-only mount (#1459) — the translocation rule's own
    question, asked before the shims land: a path recorded
    from the mount is dead by the next launch."""
    return contents is not None and TRANSLOCATION_MARK in str(contents)


def shim_path(command: str) -> Path:
    """One command's shim path under ``~/.local/bin``."""
    return LOCAL_BIN / command


def is_ours(path: Path) -> bool:
    """Whether a standing file carries the app's sentinel —
    unreadable ground reads as foreign, never as a claim (the
    dictation shims' own rule)."""
    try:
        return path.exists() and SENTINEL in path.read_text(
            errors="surrogateescape"
        )
    except OSError:
        return False


def shim_body(contents: Path, command: str) -> str:
    """One shim's script: the bundle's entry point exec'd by
    absolute path — the GUI's own binary under ``--cli`` for
    ``msks``, the shipped bin stub for the popup. The path is
    shell-quoted and byte-faithful for every path a bundle's
    location can carry: quoted names stay a literal exec,
    expanded names never spell a command, and non-UTF-8 bytes
    land as the bytes they are (the write reads the read's
    surrogateescape mirror)."""
    entry = (
        contents / "MacOS" / "msks"
        if command == "msks"
        else contents / "Resources" / "bin" / command
    )
    flags = " --cli" if command == "msks" else ""
    quoted = shlex.quote(str(entry))
    return f'#!/bin/sh\n# {SENTINEL}\nexec {quoted}{flags} "$@"\n'


def local_bin_on_path() -> bool:
    """Whether this process's ``PATH`` carries ``~/.local/bin``:
    each entry compared after ``expanduser`` (a ``..``-carrying
    or symlinked entry can miss — the note errs to printing).
    The GUI process inherits launchd's PATH, which never
    carries the dir; the note is advisory either way."""
    entries = [
        Path(entry).expanduser()
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry
    ]
    return LOCAL_BIN in entries


def path_line() -> str:
    """The export line the row prints when ``~/.local/bin`` is
    not on the shell's ``PATH``: the line to paste into the
    shell profile by hand — the app never edits the profile
    (the Homebrew shape, #1458's decision)."""
    return 'export PATH="$HOME/.local/bin:$PATH"'


def land_one_shim(contents: Path, command: str, tell: Tell) -> str:
    """One shim's landing: the script written 0755 — fresh, or
    refreshed when the app's own sentinel already stands there
    (a re-run's upgrade shape). A foreign file at the path is
    kept and named, never overwritten; the row's line names it
    and the terminal command stays whatever it was."""
    path = shim_path(command)
    if path.exists() and not is_ours(path):
        tell(
            f"kept {path} — a foreign file, not the app's; the "
            f"{command} command stays whatever it is"
        )
        return f"kept a foreign {command}"
    try:
        LOCAL_BIN.mkdir(parents=True, exist_ok=True)
        # surrogateescape on the write mirrors the read's: a
        # bundle path carrying a non-UTF-8 byte (a shell mv's
        # raw bytes; Finder cannot make one) lands those bytes
        # in the shim as-is — /bin/sh is byte-oriented and execs
        # the right path — never a UnicodeEncodeError climbing
        # raw out of the flow.
        path.write_text(shim_body(contents, command), errors="surrogateescape")
        path.chmod(0o755)
    except OSError as exc:
        raise MacSetupError(
            f"could not write {path} ({exc}); fix the path or "
            "its permissions, then re-run"
        ) from None
    return f"landed {path}"


def land_the_link(
    runner: Runner, lines: Lines, start: int, contents: Path | None
) -> PhaseResult:
    """The row's body after the checkbox arm (#1458, #1459):
    the shims land over the bundle — or the row stands down
    when no bundle stands behind the flow (a checkout's
    terminal command is the CLI installer's own business) or
    the bundle runs translocated (#1459: the mount dies with
    the run, and its path is recorded nowhere). No command runs
    through the runner: the phase is a pair of file writes on
    user-owned ground. A write the filesystem refuses is the
    named refusal every sibling phase answers with. The PATH
    note rides the lines when this process's PATH does not
    carry the dir."""
    if contents is None:
        return stand_down(runner, lines, start)
    if translocated(contents):
        return stand_down_translocated(runner, lines, start)
    try:
        notes = [
            land_one_shim(contents, command, lines)
            for command in SHIM_COMMANDS
        ]
    except MacSetupError as exc:
        return phase_failed(runner, lines, start, exc)
    note_the_path(lines)
    return phase_done(runner, lines, start, payload="; ".join(notes))


def cli_link(
    runner: Runner,
    *,
    contents: Path | None,
    install: bool = True,
    tell: Tell | None = None,
) -> PhaseResult:
    """The CLI-link phase callable (#1458): the two shims
    offered by the onboarding's checkbox, landed at
    ``~/.local/bin`` — or stood down when the checkbox is off
    (nothing written), when no bundle stands behind the flow
    (a checkout's terminal command is the CLI installer's own
    business), or when the bundle runs translocated (#1459:
    the mount dies with the run, and its path is recorded
    nowhere)."""
    lines = Lines(tell)
    start = len(runner.commands)
    if not install:
        return phase_skipped(runner, lines, start)
    return land_the_link(runner, lines, start, contents)


def stand_down(runner: Runner, lines: Lines, start: int) -> PhaseResult:
    """The no-bundle arm (#1458): a stand-down that carries its
    one note line — the phase's own vocabulary for "the row
    left its step alone, and said why" (the plain phase_skipped
    prints nothing; this arm's whole point is the note the
    operator reads)."""
    lines(
        "no bundle behind this run; the terminal command is "
        "the CLI installer's"
    )
    return PhaseResult(Outcome.SKIPPED, lines.lines)


def stand_down_translocated(
    runner: Runner, lines: Lines, start: int
) -> PhaseResult:
    """The translocated arm (#1459): the row stands down rather
    than land a shim whose exec path dies with the randomized
    read-only mount a Gatekeeper first launch runs from — the
    translocated path is recorded nowhere the app persists.
    The note names the remedy whole: the drag to
    ``/Applications`` (a Finder move ends translocation), then
    the connection picker's **Set up this Mac…** entry — the
    one route back into a finished flow — lands the shims from
    the app's real home."""
    lines(
        "the app runs from the temporary location macOS gives a "
        "first launch; move it to /Applications, then choose Set "
        "up this Mac… in the connection picker and run the setup "
        "again for the terminal command"
    )
    return PhaseResult(Outcome.SKIPPED, lines.lines)


def note_the_path(lines: Lines) -> None:
    """The PATH note (#1458): this process's PATH (launchd's
    own, for a GUI launch) is not the terminal's — the note
    says when the dir is missing here and names the line the
    operator adds by hand where it belongs."""
    if local_bin_on_path():
        return
    lines(
        f"~/.local/bin is not on this process's PATH; when the "
        f"terminal's PATH does not carry it, add the line to "
        f"the shell profile by hand: {path_line()}"
    )
