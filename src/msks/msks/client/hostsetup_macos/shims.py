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

The CLI's identity holds through both doors: the GUI's
spawned shells re-invoke the client through
:func:`msks.client.reinvoke.module_argv` — ``sys.executable
-m msks.client.cli`` — and inside the bundle ``sys.executable``
is the bundled interpreter under ``Contents/Resources/Python``
whose site-packages carry ``msks`` (the smoke's bundled
interpreter arm pins the resolution live), so a shell the GUI
opens and a shim-opened CLI are the same client over the same
config.
"""

from __future__ import annotations

import os
from pathlib import Path

from .base import (
    Lines,
    MacSetupError,
    PhaseResult,
    Runner,
    Tell,
    phase_done,
    phase_skipped,
    tell_or_say,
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


def shim_path(command: str) -> Path:
    """One command's shim path under ``~/.local/bin``."""
    return LOCAL_BIN / command


def is_ours(path: Path) -> bool:
    """Whether a standing file carries the app's sentinel —
    unreadable ground reads as foreign, never as a claim (the
    dictation shims' own rule)."""
    try:
        return path.exists() and SENTINEL in path.read_text()
    except OSError:
        return False


def shim_body(contents: Path, command: str) -> str:
    """One shim's script: the bundle's entry point exec'd by
    absolute path — the GUI's own binary under ``--cli`` for
    ``msks``, the shipped bin stub for the popup — the app's
    location-proofing the same way the login agent's plist
    is."""
    entry = (
        contents / "MacOS" / "msks"
        if command == "msks"
        else contents / "Resources" / "bin" / command
    )
    flags = " --cli" if command == "msks" else ""
    return f'#!/bin/sh\n# {SENTINEL}\nexec "{entry}"{flags} "$@"\n'


def local_bin_on_path() -> bool:
    """Whether the shell's ``PATH`` carries ``~/.local/bin``:
    each entry resolved beside the dir itself, the question
    the row's PATH note answers."""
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
        path.write_text(shim_body(contents, command))
        path.chmod(0o755)
    except OSError as exc:
        raise MacSetupError(
            f"could not write {path} ({exc}); fix the path or "
            "its permissions, then re-run"
        ) from None
    return f"landed {path}"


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
    (nothing written), or when no bundle stands behind the flow
    (a checkout's terminal command is the CLI installer's own
    business). No command runs through the runner: the phase is
    a pair of file writes on user-owned ground. The PATH note
    rides the lines when the shell does not carry the dir."""
    lines = Lines(tell)
    start = len(runner.commands)
    tell = tell_or_say(tell)
    if not install:
        return phase_skipped(runner, lines, start)
    if contents is None:
        tell(
            "no bundle behind this run; the terminal command is "
            "the CLI installer's"
        )
        return phase_skipped(runner, lines, start)
    notes = [
        land_one_shim(contents, command, tell) for command in SHIM_COMMANDS
    ]
    if not local_bin_on_path():
        tell(
            f"~/.local/bin is not on this shell's PATH; add the "
            f"line to the shell profile by hand: {path_line()}"
        )
    return phase_done(runner, lines, start, payload="; ".join(notes))
