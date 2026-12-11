"""Phase 5b: the login agent and the managed credentials.

The LaunchAgent that starts the VM at login, and the CA and
token paths under ``~/.config/msks`` the preset pins. The #1455
callable: :func:`login_agent` — the plist written and the agent
loaded over the caller's runner. The program the plist names is
the caller's own (#1459): the app's caller hands the bundle's
``Contents`` dir and the plist launches ``open`` over the
bundle's identifier, so LaunchServices resolves the app at
every login wherever the operator dragged it; the CLI's caller
(no bundle) names the limactl the runner runs, the PATH
lookup's absolute answer. The #1459 spike record
(``spikes/macos-app/login-item.md``) holds the open-vs-rewrite
decision and the live probes behind it.

"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from .base import (
    VM_NAME,
    Lines,
    MacSetupError,
    PhaseResult,
    Runner,
    Tell,
    phase_done,
    phase_failed,
    tell_or_say,
)

#: Where the CA lands on the Mac — beside the client config the
#: preset's CAFILE names.
MAC_CA = Path("~/.config/msks/msksd-vm-ca.pem").expanduser()

#: Where the bootstrap token lands, beside the CA: the managed
#: config's ``token_file`` names it (the config tree stays free
#: of inline credentials — a file is the client's own shape).
MAC_TOKEN = Path("~/.config/msks/msksd-vm.token").expanduser()

#: The daemon alias the managed client config defines — the name
#: a bare ``msks`` addresses through ``active_daemon``.
MANAGED_ALIAS = "msksd-vm"
#: The managed config's first line: names the tool that wrote the
#: file — provenance for the operator; no code reads it
#: (#730 — a rerun keeps any existing file, marker or not).
MANAGED_HEADER = "# Written by msks-setup-macos-host"

#: The login agent (launchd): ``RunAtLoad`` runs the login
#: program at login, so the VM — and with it the daemon —
#: answers after a reboot with no manual step. The plist lives
#: in the user's own LaunchAgents: a user agent, no root,
#: matching the VM it owns.
AGENT_LABEL = "com.msks.msksd-vm"

AGENT_PLIST = Path(f"~/Library/LaunchAgents/{AGENT_LABEL}.plist").expanduser()

AGENT_LOG = Path("~/Library/Logs/msksd-vm-agent.log").expanduser()

#: The argument ``open --args`` hands the app binary (#1459):
#: the launcher's GUI stub (``scripts/app/launcher.c``) maps
#: this first argument to
#: ``python -m msks.client.hostsetup_macos.startvm``, the arm
#: that runs the bundled ``limactl start`` headless and exits.
#: The same literal appears in the launcher's C source and in
#: ``scripts/smoke-app.sh``'s arm check; the three must agree,
#: and the kickstart at install time proves the whole chain.
START_VM = "--start-vm"


def login_agent(
    runner: Runner,
    *,
    contents: Path | None = None,
    tell: Tell | None = None,
) -> PhaseResult:
    """The login-agent phase callable (#1455): the plist written
    and the agent loaded, kickstarted, through the caller's
    runner. ``contents`` names the running bundle when the app
    drives the flow: the plist then launches ``open`` over the
    bundle's identifier (#1459) — LaunchServices resolves the
    app at every login, so a Mac whose app was dragged out of
    ``/Applications`` still boots the VM — while a flow without
    a bundle (the CLI's entry) names the limactl the runner
    runs, so a PATH that carries no brew prefix never matters
    at login either."""
    lines = Lines(tell)
    start = len(runner.commands)
    try:
        ensure_agent(runner, contents=contents, tell=lines)
    except MacSetupError as exc:
        return phase_failed(runner, lines, start, exc)
    return phase_done(runner, lines, start)


def limactl_path(runner: Runner) -> str:
    """The absolute limactl path the CLI's plist names —
    launchd's own environment carries none of the brew
    prefixes, so the agent cannot look the binary up by name at
    run time. The runner's own limactl stands first (a caller
    that points at one); a PATH runner falls back to the
    lookup, refusing by name when PATH answers nothing."""
    if runner.limactl is not None:
        return runner.limactl
    found = shutil.which("limactl")
    if found is None:
        raise MacSetupError(
            "limactl is not on PATH; re-run the tool (it installs "
            "Lima itself through brew) or run brew install lima"
        )
    return found


def bundle_identifier(contents: Path) -> str:
    """The bundle's own ``CFBundleIdentifier`` — the name the
    login program's ``open`` resolves the app by (#1459). Read
    from the bundle in hand (``scripts/build-app.sh`` writes
    the key), never from a second copy of the build's constant,
    so the plist the app writes and the bundle it is cannot
    drift apart. A bundle whose identifier cannot be read is
    the named refusal; the row's remedy names the reinstall."""
    try:
        doc = plistlib.loads((contents / "Info.plist").read_bytes())
    except (OSError, ValueError) as exc:
        raise MacSetupError(
            f"could not read the bundle's Info.plist ({exc}); "
            "re-install the app and run the setup again"
        ) from None
    ident = doc.get("CFBundleIdentifier") if isinstance(doc, dict) else None
    if not isinstance(ident, str) or not ident:
        raise MacSetupError(
            "the bundle's Info.plist carries no CFBundleIdentifier; "
            "re-install the app and run the setup again"
        )
    return ident


def open_program(contents: Path) -> list[str]:
    """The app's login program (#1459): ``open -n -g -b <id>
    --args --start-vm``. ``-b`` resolves the app by bundle
    identifier — LaunchServices follows the app wherever it is
    dragged or renamed, and never records a path the move would
    strand. ``-n`` launches a fresh instance: without it
    ``--args`` reach nothing while the GUI is running, and the
    install-time kickstart (which runs while the onboarding
    window stands) would prove nothing. ``-g`` keeps the launch
    in the background: the start arm never opens a window, and
    the login boot must not steal focus from whatever the
    operator is doing. ``open``'s own output lands in the
    plist's stream paths — the log a resolution failure reads
    (a deleted app answers ``open`` with a named error, exit 1,
    both logged)."""
    return [
        "/usr/bin/open",
        "-n",
        "-g",
        "-b",
        bundle_identifier(contents),
        "--args",
        START_VM,
    ]


def login_program(runner: Runner, contents: Path | None = None) -> list[str]:
    """The program the plist runs at login: the app's ``open``
    launch when a bundle stands behind the run (#1459), the
    runner's own limactl otherwise (the CLI's shape — the brew
    prefix never moves, and launchd's environment carries no
    PATH to look a name up in)."""
    if contents is not None:
        return open_program(contents)
    return [limactl_path(runner), "start", VM_NAME]


def agent_plist(program: Sequence[str]) -> bytes:
    """The agent's plist over the caller's program:
    ``RunAtLoad`` brings the VM up at login — the app's shape
    starts the arm, which runs the bundled ``limactl start``;
    the CLI's shape runs ``limactl start`` itself (on an
    already-running VM that is a quick no-op, so a login into
    a live session costs one command). Both streams land in one
    log under ~/Library/Logs — the file a silent login failure
    reads."""
    return plistlib.dumps(
        {
            "Label": AGENT_LABEL,
            "ProgramArguments": list(program),
            "RunAtLoad": True,
            "StandardOutPath": str(AGENT_LOG),
            "StandardErrorPath": str(AGENT_LOG),
        }
    )


def unload_agent() -> None:
    """Boot the agent out of launchd, tolerant of nothing being
    loaded — the state after a first install and after an
    uninstall alike."""
    subprocess.run(
        ["launchctl", "bootout", f"gui/{os.getuid()}/{AGENT_LABEL}"],
        capture_output=True,
    )


def agent_loaded() -> bool:
    """Whether launchd carries the agent: ``launchctl print`` on
    the label answers 0 only for a loaded service."""
    done = subprocess.run(
        ["launchctl", "print", f"gui/{os.getuid()}/{AGENT_LABEL}"],
        capture_output=True,
    )
    return done.returncode == 0


def ensure_agent(
    runner: Runner,
    *,
    contents: Path | None = None,
    tell: Tell | None = None,
) -> None:
    """Install and load the login agent, idempotently: the plist
    is rewritten every run (the agent is updated, never
    duplicated — one label, one file), the old service boots out,
    and the new one bootstraps in loaded. The kickstart that
    follows runs the agent's job immediately — the same program
    every login runs — so the VM starts through the agent now
    (the app's shape: the ``open`` launch spawns the start arm
    beside the running window, a second instance that runs the
    bundled limactl headless and exits), and a green install
    has already proven the login path instead of discovering a
    broken one at the next login."""
    tell = tell_or_say(tell)
    program = login_program(runner, contents)
    AGENT_LOG.parent.mkdir(parents=True, exist_ok=True)
    AGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)
    AGENT_PLIST.write_bytes(agent_plist(program))
    unload_agent()
    runner.run(
        ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(AGENT_PLIST)]
    )
    runner.run(
        [
            "launchctl",
            "kickstart",
            f"gui/{os.getuid()}/{AGENT_LABEL}",
        ]
    )
    tell(f"the login agent starts the {VM_NAME} VM now and at every login")


def remove_agent() -> None:
    """The uninstall mirror: boot the agent out and remove its
    plist — idempotent, an absent agent uninstalls cleanly."""
    unload_agent()
    AGENT_PLIST.unlink(missing_ok=True)
