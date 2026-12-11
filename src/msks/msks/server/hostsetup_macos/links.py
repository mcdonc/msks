"""Phase 6: the client links (#719, #734).

``msks`` and ``msks-term-popup`` linked into the brew prefix's
bin, pointing into the shared host-side install's bin —
``/opt/msks/venv/bin``, the host venv phase's landing (#1118) —
with the sibling the install shipped as the fallback. The #1455
callable: :func:`client_links` — the claims over the caller's
runner, the note as the result's line.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from ...client.hostsetup_macos import (
    TOOL,
    Lines,
    MacSetupError,
    PhaseResult,
    Runner,
    Tell,
    phase_done,
    phase_failed,
)
from ..hostsetup import claim_link
from ..hostsetup.venv import VENV_BIN

# --- phase 6: the client links (#719, #734) ------------------------------


#: The client's console commands the link phase lands (#719,
#: #734): a bare ``msks`` for every shell, and
#: ``msks-term-popup`` beside it — the consent-terminal
#: launcher an ``open``-opened window resolves on its fresh
#: login PATH, where nothing from the spawning shell carries.
CLIENT_COMMANDS = ("msks", "msks-term-popup")

#: The brew prefixes the uninstall arm sweeps in brew's absence
#: (#701's lesson: the uninstall never requires a tool the
#: install needed) — the arm tries brew first for the truth.
FALLBACK_BREW_BINS = ("/opt/homebrew/bin", "/usr/local/bin")


def client_links(runner: Runner, *, tell: Tell | None = None) -> PhaseResult:
    """The client-links phase callable (#1455): both commands'
    claims over the caller's runner — the brew prefix through it
    — with the summary note as the result's line."""
    lines = Lines(tell)
    start = len(runner.commands)
    try:
        note = link_client_mac(runner)
    except MacSetupError as exc:
        return phase_failed(runner, lines, start, exc)
    lines(note)
    return phase_done(runner, lines, start, payload=note)


def brewed_prefix(runner: Runner) -> str:
    """The brew prefix when brew answers, empty when it does
    not (a missing binary, a failing call — the uninstall never
    requires brew, #701's lesson)."""
    try:
        return runner.run(["brew", "--prefix"], capture=True).strip()
    except FileNotFoundError, MacSetupError:
        return ""


def client_link_path(runner: Runner, command: str) -> str:
    """One command's link path: the brew prefix's bin dir. The
    tool already requires Homebrew for Lima (#699), the prefix
    is user-owned, and its bin dir is
    on PATH for every brew user. A brew that will not answer
    refuses by name — the install's own remedy is the same
    brew line #699 prints."""
    prefix = brewed_prefix(runner)
    if not prefix:
        raise MacSetupError(
            f"brew did not answer `brew --prefix`; the {command} "
            "client link needs Homebrew (the tool installs Lima "
            "through it)"
        )
    return f"{prefix}/bin/{command}"


def client_sibling(command: str) -> str | None:
    """One command's console script: the shared install's bin
    first (#1118 — ``/opt/msks/venv/bin``, the host venv phase's
    landing, where a second user's ``msks`` resolves through the
    same links), then the script beside this tool's own (the
    Python environment that shipped this tool shipped every
    client command with it), or None when neither exists: the
    deployment runs its client from elsewhere, and the phase
    stands down for that command with a note."""
    shared = Path(VENV_BIN) / command
    if shared.exists():
        return str(shared)
    sibling = Path(sys.argv[0]).resolve().parent / command
    return str(sibling) if sibling.exists() else None


def link_client_mac(runner: Runner) -> str:
    """The client's commands onto every Mac PATH (#719, #734):
    a symlink per command at the brew prefix's bin dir pointing
    at this tool's bin sibling. A command without a sibling
    skips with a note; the arms at each path are the shared
    :func:`claim_link`'s — the Linux tools' own phase, the same
    arms."""
    return "; ".join(
        link_one_client(runner, command) for command in CLIENT_COMMANDS
    )


def link_one_client(runner: Runner, command: str) -> str:
    """One command's link note: the claim arms over its path, or
    the stand-down note when this deployment's bin dir ships no
    such sibling beside the tool."""
    sibling = client_sibling(command)
    if sibling is None:
        return (
            f"the client link: skipped, no {command} beside the "
            "tool (the deployment's client lives elsewhere)"
        )
    return claim_link(
        client_link_path(runner, command), sibling, MacSetupError
    )


def client_link_row(runner: Runner) -> str:
    """The links' --check row (#719, #734): where a bare ``msks``
    and a bare ``msks-term-popup`` answer from, green when each
    link stands and its target answers; anything else refuses
    with the re-run remedy."""
    return "; ".join(
        client_link_answer(runner, command) for command in CLIENT_COMMANDS
    )


def client_link_answer(runner: Runner, command: str) -> str:
    """One command's --check answer, green naming the link path
    and its target (``Path.exists`` resolves the target from
    the link's own directory — a relative brew-style target
    reads correctly); a missing link refuses with the re-run
    remedy."""
    path = client_link_path(runner, command)
    link = Path(path)
    if link.is_symlink() and link.exists():
        return f"{command} answers at {path} (-> {os.readlink(path)})"
    raise MacSetupError(
        f"the {command} client link at {path} is missing; re-run {TOOL}"
    )


def remove_client_link(runner: Runner) -> str:
    """The uninstall arm's mirror: the symlinks go whatever they
    pointed at, and a regular file at a path stays — the
    uninstall never removes an operator's own file. The arm
    never requires brew (#701's lesson): it asks brew for the
    prefix first and sweeps the brew uses when brew is gone."""
    removed = [
        swept
        for command in CLIENT_COMMANDS
        if (swept := remove_one_client_link(runner, command)) is not None
    ]
    if not removed:
        return "no client link found"
    if len(removed) == 1:
        return f"the client link {removed[0]} is gone"
    return f"the client links {' and '.join(removed)} are gone"


def remove_one_client_link(runner: Runner, command: str) -> str | None:
    """One command's sweep: the first brew-shaped path holding a
    link names it, and a path holding nothing link-shaped leaves
    the command unswept."""
    paths: list[str] = []
    prefix = brewed_prefix(runner)
    if prefix:
        paths.append(f"{prefix}/bin/{command}")
    paths.extend(f"{bin_}/{command}" for bin_ in FALLBACK_BREW_BINS)
    for path in dict.fromkeys(paths):
        link = Path(path)
        if link.is_symlink():
            link.unlink()
            return str(path)
    return None


# --- the entry --------------------------------------------------------
