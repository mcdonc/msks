"""The shared base: constants and the command helpers.

The VM's names, ports, floors, and URLs; the wheel-side paths
the in-VM bootstrap writes; and the #1455 seam everything
composes through: :class:`Runner`, the phases' subprocess way —
the commands a caller observes or points at a bundled binary
(limactl, brew, uv, launchctl's load steps, the in-VM
``limactl shell``) run through it, recorded argv-and-exit —
beside the phase vocabulary (:class:`Outcome`,
:class:`PhaseResult`, :class:`Lines`) the CLI and the app's
onboarding window both drive, and :class:`MacSetupError`, the
named refusal.
"""

from __future__ import annotations

import enum
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from ...spec.hosts import DEFAULT_CONFIG_PATH


def app_support_root() -> Path:
    """The app's per-user state root (#1457): the macOS
    application-support tree — every user's own, beside their
    own ``~/.lima`` VM and their own ``~/.config/msks``. The
    same root #1458 formalizes for the shims and the dictation
    engines' tree reads (#1465)."""
    return Path.home() / "Library" / "Application Support" / "msks"


TOOL = "msks-setup-macos-host"

#: The Lima instance name. The course VM (#649) is ``msks``; the
#: daemon VM keeps its own name so the two never collide.
VM_NAME = "msksd"

#: The daemon's port inside the VM (its own default) and on the
#: Mac — the forward binds both loopbacks (the daemon binds the
#: guest's 127.0.0.1, Lima forwards the host's 127.0.0.1; the
#: course VM verified the shape live). The host port is a
#: ``--port`` choice: anything else on the Mac already answering
#: there — another VM's forward, a local daemon — makes the
#: verify pass name the collision and the operator picks
#: another. A run without ``--port`` adopts the forward the
#: existing VM carries (#699); a fresh creation renders this
#: default.
VM_PORT = 8660

PORT = 8660

#: The template's Lima floor (#671) — the version whose mount
#: expansions (``~`` host-side, ``{{.User}}`` guest-side) were
#: verified. Older Limas render the mountPoint literally.
LIMA_FLOOR = (2, 2, 1)

#: The sizing floors (#721): below these the VM cannot hold the
#: daemon and a workspace (the state dir, the image store, and a
#: workspace's two sparse disks — 40 GiB at the create defaults,
#: filled on demand; the daemon and a workspace's guest under
#: 4 GiB of memory; two vCPUs).
SHAPE_FLOORS = {"cpus": 2, "memory": 4, "disk": 20}

#: Where the wheel installs inside the VM and the paths the unit
#: and the config read. The venv is uv-managed Python: the wheel
#: targets the project's Python floor (3.14) and Debian trixie
#: ships 3.13, so the bootstrap provisions the standalone 3.14
#: through uv rather than fighting the distro's interpreter.
VM_PREFIX = "/opt/msks"

#: The daemon's own tool set — the packages a Debian deployment
#: host installs (hostsetup's map): the egress plumbing (nft,
#: ip, conntrack), the consent stack's queue library (the NFQUEUE
#: soname's package, #1440 — interactive and static egress load
#: it at arm time), the volume trio, the seed's iso tooling, the
#: client workflows' pair, and the console's multiplexer. The
#: daemon execs them by name; a missing one is a workspace-start
#: refusal naming it.
VM_PACKAGES = (
    "python3-venv virtiofsd nftables iproute2 conntrack "
    "libnetfilter-queue1 e2fsprogs qemu-utils genisoimage "
    "openssh-client rsync tmux"
)

#: The VMM the daemon boots workspaces with: upstream's static
#: aarch64 release (the tool is Apple-Silicon-only, one arch),
#: pinned by sha256 the way the repro suites pin theirs — Debian
#: carries cloud-hypervisor in no suite.
CH_URL = (
    "https://github.com/cloud-hypervisor/cloud-hypervisor/"
    "releases/download/v54.0/cloud-hypervisor-static-aarch64"
)

CH_SHA256 = "e8a6d9786ea678e739f1a386682846e93742dcb9c7b6e3e0c62e3bda6cff0ef3"

#: The uv release the bootstrap installs from PyPI — pinned like
#: every fetched artifact; uv provisions the VM's Python 3.14
#: from its own standalone builds. The pin lives in the shared
#: venv phase (hostsetup.venv): the host-side install of #1118
#: provisions through the same one.

#: The daemon's config inside the VM: the one path a bare msksd
#: reads (#1227), shared with the Linux setup tools so the two
#: cannot drift. The unit passes it to --config as well.
VM_CONF = DEFAULT_CONFIG_PATH

VM_UNIT = "/etc/systemd/system/msksd.service"

VM_STATE = "/var/lib/msksd"


class MacSetupError(Exception):
    """A named refusal: the message prints with the tool's name."""


class SetupCancelled(Exception):
    """The caller's stop flag answered mid-run (#1457): the
    onboarding window closed while a phase stood. Not a refusal —
    the phase callables' ``except MacSetupError`` arms let it
    climb out untouched, and the flow that drove the runner
    records where it stopped for the resume. A running child is
    terminated first (the phases are idempotent; a re-run from
    the stopped phase finishes what the child started)."""


#: One progress line a phase emits (#1455): the CLI's ``say``
#: prints it as it happens; the app's onboarding window updates
#: its row. The phases never print.
Tell = Callable[[str], None]


class Outcome(enum.Enum):
    """One phase's answer (#1455): it finished, it refused (the
    result carries the remedy), or it stood down — a phase whose
    step the caller's choices leave alone (the CLI's guest-image
    callable: limactl downloads the image at creation)."""

    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class Command:
    """One subprocess the runner ran: the argv as this runner ran
    it (a bundled limactl head swapped in, #1456) and its exit."""

    argv: list[str]
    exit: int


@dataclass
class PhaseResult:
    """One phase's answer (#1455): the outcome, the lines the
    phase would have printed (they reached the caller's callback
    as they happened), the remedy on failure (the refusal's own
    text), the commands the phase ran, and the payload later
    phases read — the port the VM phases share, the preset block
    the entry prints."""

    outcome: Outcome
    lines: list[str] = field(default_factory=list)
    remedy: str | None = None
    commands: list[Command] = field(default_factory=list)
    payload: object = None


class PipeReaders:
    """A streaming command's pipe drain (#1457): one reader
    thread per pipe, forwarding each line to the caller's stream
    as it arrives and accumulating the whole text for the
    command's answer — the window's rows stream while the
    minutes-long phases run, and no pipe fills against a reader
    that is not reading."""

    def __init__(self, child, stream: Callable[[str], None]) -> None:
        self.child = child
        self.stream = stream
        self.parts: dict[str, list[str]] = {"out": [], "err": []}
        self.threads: list[threading.Thread] = []

    def start(self) -> None:
        """The readers running: one thread per pipe."""
        pipes = (("out", self.child.stdout), ("err", self.child.stderr))
        self.threads = [
            threading.Thread(target=self.pump, args=(pipe, key), daemon=True)
            for key, pipe in pipes
        ]
        for thread in self.threads:
            thread.start()

    def pump(self, pipe, key: str) -> None:
        """One pipe drained: every line forwarded to the caller's
        stream and kept for the answer."""
        if pipe is None:
            return
        for line in pipe:
            self.parts[key].append(line)
            self.stream(line.rstrip("\n"))

    def join(self) -> tuple[str, str]:
        """The readers finished: the accumulated stdout and
        stderr."""
        for thread in self.threads:
            thread.join(timeout=5.0)
        return "".join(self.parts["out"]), "".join(self.parts["err"])


class Runner:
    """The phases' subprocess seam (#1455): the commands a
    caller observes or points at a bundled binary — limactl
    (PATH's own, or the caller's bundled absolute path under
    ``Contents/Resources/bin/``, #1456), brew, uv, sudo,
    launchctl's load steps, and the in-VM ``limactl shell`` — run
    through here, and each command's argv and exit land in the
    log the phase results carry. Through :meth:`run` and
    :meth:`shell` a nonzero exit is the named refusal carrying
    the command's tail, and a binary the host does not carry
    raises FileNotFoundError unchanged — the caller decides what
    it means; the host venv phase's uv children run through the
    shared sh seam instead (a runner-backed adapter, whose
    failure shape is that seam's own). The tolerant probes stay
    direct (the chip-class sysctl read, launchd's loaded check
    and the agent's bootout): a nonzero answer there is an
    answer, not a refusal, and nothing the caller needs to see
    ran."""

    def __init__(
        self, limactl: str | None = None, stop=None, stream=None
    ) -> None:
        #: The limactl the runner runs: None means PATH's own
        #: (the CLI's flow); an absolute path points at a caller's
        #: bundled binary (the app's, #1456).
        self.limactl = limactl
        #: The caller's stop flag (#1457), or None for none: asked
        #: before every command and polled while one runs — an
        #: answer of True terminates the child (a limactl that
        #: will not die inside five seconds is killed) and raises
        #: :class:`SetupCancelled`. The CLI passes none; the
        #: onboarding window passes its close flag.
        self.stop = stop
        #: The caller's output line sink (#1457), or None for
        #: none: with one, every spawned command's pipes drain
        #: through reader threads, each line forwarded as it
        #: arrives and the whole text kept for the answer — the
        #: onboarding window's rows stream while the minutes-long
        #: phases run, and no pipe fills against a reader that
        #: is not reading. The flow sets it per phase; the CLI
        #: passes none and keeps the plain shapes.
        self.stream = stream
        #: Every command this runner completed, argv and exit —
        #: the log the phase results slice from.
        self.commands: list[Command] = []

    def argv(self, command: list[str]) -> list[str]:
        """The argv as this runner runs it: a limactl head the
        caller pointed at a bundled binary swaps for its path."""
        if self.limactl and command[:1] == ["limactl"]:
            return [self.limactl, *command[1:]]
        return list(command)

    def run(self, command: list[str], *, capture: bool = False) -> str:
        """One host subprocess; a nonzero exit is a named refusal
        carrying the command's tail. A caller's stop flag
        (#1457) is asked first and polled while the command
        runs: a stop mid-command terminates the child (killed
        after five unheeding seconds) and raises
        :class:`SetupCancelled`, the command's exit recorded as
        it left."""
        argv = self.argv(command)
        self.guard_stop("the run stopped before " + argv[0])
        done = (
            self._plain_run(argv, capture=capture)
            if self.stop is None and self.stream is None
            else self._spawn_and_poll(argv, capture=capture)
        )
        if done.returncode != 0:
            # A streamed command carries its stderr even
            # uncaptured — the refusal names the tail there too.
            raise MacSetupError(
                command_refusal(argv, done, reads_tail(capture, self.stream))
            )
        return done.stdout if capture else ""

    def _plain_run(self, argv: list[str], *, capture: bool):
        """The unstopppable shape: one plain subprocess, recorded."""
        done = subprocess.run(
            argv,
            capture_output=capture,
            text=True,
        )
        self.commands.append(Command(argv, done.returncode))
        return done

    def _plain_shell(self, argv: list[str], script: str):
        """The unstopppable in-VM shape: the script on stdin,
        recorded."""
        done = subprocess.run(
            argv,
            input=script,
            capture_output=True,
            text=True,
        )
        self.commands.append(Command(argv, done.returncode))
        return done

    def guard_stop(self, before: str) -> None:
        """The caller's stop flag asked before a command runs:
        a True answer is the cancel, the name it carries."""
        if self.stop is not None and self.stop():
            raise SetupCancelled(before)

    def shell(self, script: str) -> str:
        """Run one bash snippet inside the VM as root, stdin to
        stdout — the one in-VM seam every phase drives. A nonzero
        exit is a named refusal carrying the stderr tail; a
        caller's stop flag (#1457) lands the same way as
        :meth:`run`'s."""
        argv = self.argv(
            ["limactl", "shell", VM_NAME, "--", "sudo", "bash", "-s"]
        )
        self.guard_stop("the run stopped before limactl shell")
        done = (
            self._plain_shell(argv, script)
            if self.stop is None and self.stream is None
            else self._spawn_and_poll(argv, stdin=script, capture=True)
        )
        if done.returncode != 0:
            raise MacSetupError(shell_refusal(done.stderr))
        return done.stdout

    def _spawn_and_poll(
        self, argv: list[str], *, capture: bool, stdin: str | None = None
    ):
        """One stoppable, streamable command (#1457): the child
        runs piped, the stop flag polled every tenth of a second,
        and a stop terminates it (killed after five unheeding
        seconds) with :class:`SetupCancelled` raised beside the
        recorded exit. With a caller's stream the pipes drain
        through reader threads — each line forwarded as it
        arrives, the whole text kept for the answer — so the
        window's rows stream while a minutes-long phase runs and
        no pipe fills against a reader that is not reading."""
        piped = capture or self.stream is not None
        child = spawn_child(argv, capture=piped, stdin=stdin)
        feed_stdin(child, stdin)
        if self.stream is None:
            return self._watch(child, argv)
        readers = PipeReaders(child, self.stream)
        readers.start()
        self._poll_for_stop(child, argv)
        out, err = readers.join()
        self.commands.append(Command(argv, child.returncode))
        return SimpleNamespace(
            returncode=child.returncode, stdout=out, stderr=err
        )

    def _watch(self, child, argv: list[str]):
        """The stoppable shape without a stream: the pipes stay
        as the caller asked, the poll loop waits, and the child's
        own exit answers the communicate."""
        self._poll_for_stop(child, argv)
        out, err = child.communicate()
        self.commands.append(Command(argv, child.returncode))
        return SimpleNamespace(
            returncode=child.returncode,
            stdout=out or "",
            stderr=err or "",
        )

    def _poll_for_stop(self, child, argv: list[str]) -> None:
        """Wait for the child while polling the stop flag: a
        stop terminates it through :meth:`_stop_child`, else the
        poll sleeps until the child answers on its own."""
        while child.poll() is None:
            if self.stop is not None and self.stop():
                self._stop_child(child, argv)
            time.sleep(0.1)

    def _stop_child(self, child, argv: list[str]) -> None:
        """Terminate a stoppable command's child (killed after
        five unheeding seconds), record its exit, and raise the
        cancel — the command the phases let climb (#1457)."""
        child.terminate()
        try:
            child.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        self.commands.append(Command(argv, child.returncode))
        raise SetupCancelled(
            f"the run stopped {argv[0]} mid-command"
        ) from None


def command_refusal(argv: list[str], done, reads: bool) -> str:
    """One refused command's refusal text: the argv's head and
    the tail its captured stderr ended with, the runner's own
    shape for every host command."""
    tail = ""
    if reads and done.stderr:
        tail = ": " + done.stderr.strip().splitlines()[-1]
    return f"`{' '.join(argv[:3])}...` failed{tail}"


def reads_tail(capture: bool, stream) -> bool:
    """Whether a refused command's tail reads: captured by the
    caller's ask, or piped by the streaming shape — an
    uncaptured, unstreamed command inherited its stderr, and
    there is no tail to read."""
    return capture or stream is not None


def shell_refusal(stderr: str) -> str:
    """One refused in-VM command's refusal text: the stderr
    tail's last line, the runner's own shape for every in-VM
    command."""
    tail = stderr.strip().splitlines()[-1] if stderr else ""
    return f"in-VM command failed{': ' + tail if tail else ''}"


def spawn_child(argv: list[str], *, capture: bool, stdin: str | None):
    """One stoppable command's child: the pipes the caller's
    arms need — capture holds the streams, stdin opens the
    write side the in-VM script sends."""
    return subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if stdin is not None else None,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
    )


def feed_stdin(child, stdin: str | None) -> None:
    """Write the in-VM script to the child's stdin and close it:
    the scripts are small, so the write cannot deadlock against
    the child's reader."""
    if stdin is not None and child.stdin is not None:
        child.stdin.write(stdin)
        child.stdin.close()


def tell_or_say(tell: Tell | None) -> Tell:
    """The CLI's own line printer when the caller named none,
    resolved at call time (the suite patches ``say`` on the
    modules, so a default bound at definition time would not see
    the patch)."""
    return tell if tell is not None else say


class Lines:
    """One phase's progress seam (#1455): every line the phase
    would have printed, recorded for the result object and
    forwarded to the caller's callback as it happens — the CLI's
    callback is ``say`` (the output stays byte-for-byte), the
    app's updates its onboarding row."""

    def __init__(self, tell: Tell | None = None) -> None:
        self.lines: list[str] = []
        self.forward = tell

    def __call__(self, message: str) -> None:
        self.lines.append(message)
        if self.forward is not None:
            self.forward(message)


def phase_done(
    runner: Runner, lines: Lines, start: int, payload: object = None
) -> PhaseResult:
    """The finished phase's result: its lines, the commands it
    ran, and the payload later phases read."""
    return PhaseResult(
        Outcome.DONE,
        lines.lines,
        commands=runner.commands[start:],
        payload=payload,
    )


def phase_failed(
    runner: Runner, lines: Lines, start: int, exc: MacSetupError
) -> PhaseResult:
    """The refused phase's result: the refusal's own text as the
    remedy (every refusal in this tool names what the operator
    does next), the lines printed before it, and the commands
    that ran."""
    return PhaseResult(
        Outcome.FAILED,
        lines.lines,
        remedy=str(exc),
        commands=runner.commands[start:],
    )


def phase_skipped(runner: Runner, lines: Lines, start: int) -> PhaseResult:
    """The stood-down phase's result: nothing ran, nothing
    printed — the outcome alone says the phase left its step
    alone."""
    return PhaseResult(
        Outcome.SKIPPED, lines.lines, commands=runner.commands[start:]
    )


def demand(result: PhaseResult) -> object:
    """A phase's payload, refusing the run on its failure (#1455):
    the CLI raises the remedy as the named refusal, so main's
    print and exit code stay byte-for-byte what the pre-seam run
    printed."""
    if result.outcome is Outcome.FAILED:
        assert result.remedy is not None  # phase_failed always carries it
        raise MacSetupError(result.remedy)
    return result.payload


def say(message: str) -> None:
    """One progress line on stderr, the hostsetup tools' shape."""
    print(f"{TOOL}: {message}", file=sys.stderr)


# --- phase 1: the host check -----------------------------------------


def fetch_vm_file(runner: Runner, path: str, timeout_s: float = 20.0) -> str:
    """One file out of the VM, retried while the daemon's first
    startup may not have written it yet (the restart returns
    before the CA lands)."""
    deadline = time.monotonic() + timeout_s
    last = ""
    while time.monotonic() < deadline:
        last = runner.shell(f"cat {path} 2>/dev/null || true")
        if last.strip():
            return last
        time.sleep(2.0)
    return last
