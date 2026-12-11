"""The app's caller (#1457): the flow the onboarding window drives.

The #1455 seam's third caller beside the CLI's entry: the GUI's
onboarding window runs the eight phases whose rows it shows
(host check, VM image, VM create, bootstrap, verify, client
config, login item, the terminal command #1458 offers) over one
runner pointed at the bundle's own
limactl (#1456) — brew off the install path, sudo never taken,
the wheel the bundle carries. The login item's plist launches
``open`` over the bundle's identifier (#1459), so the login
boot survives the app's later moves. Qt-free by design: the
window module adapts the events to signals; the suite drives
this module with a fake runner and nothing Qt-bound.

The resume contract (#1457): the flow records how far the last
run got — one JSON file under the app-support tree
(``~/Library/Application Support/msks/onboarding.json``, a
per-user root beside the per-user VM and config) — and a
half-finished run resumes at the phase it failed or was stopped
at (the phases are idempotent, so the earlier rows re-run
harmlessly when the state is gone). A finished run is never
shown again while the daemon answers; the caller asks
:func:`finished` before it opens the window.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path

from ...spec.hosts import refuse_dev_build
from ..config import default_config_path, parse_config_doc
from .agent import login_agent
from .base import (
    PORT,
    VM_NAME,
    MacSetupError,
    Outcome,
    Runner,
    SetupCancelled,
)
from .bootstrap import bootstrap
from .hostcheck import host_check
from .shims import cli_link
from .verify import client_config, verify
from .vm import (
    forward_host_port,
    resolved_port,
    vm_create,
    vm_entry,
    vm_image,
)

#: The onboarding rows' names, in the order the window shows
#: them — the machine, the VM, the daemon inside it, the proof
#: it answers, the client's files, the login item that brings
#: it back after a reboot, and the terminal command the app
#: offers (#1458).
PHASE_NAMES = (
    "Host check",
    "VM image",
    "VM create",
    "Daemon bootstrap",
    "Verify",
    "Client config",
    "Login item",
    "Terminal command",
)

#: The phase callables the rows drive, by the name this module
#: binds them — the suite's injection point (a stub on the
#: module's own name is the row the flow runs).
PHASE_CALLABLES = (
    "host_check",
    "vm_image",
    "vm_create",
    "bootstrap",
    "verify",
    "client_config",
    "login_agent",
    "cli_link",
)

#: The onboarding state's file name under the app-support root.
STATE_FILE = "onboarding.json"


def app_support_root() -> Path:
    """The app's per-user state root (#1457): the macOS
    application-support tree — every user's own, beside their
    own ``~/.lima`` VM and their own ``~/.config/msks``. The
    same root #1458 formalizes for the shims."""
    return Path.home() / "Library" / "Application Support" / "msks"


def state_path(root: Path | None = None) -> Path:
    """The onboarding state's path — the caller's root (the
    suite's relocated tree) or the per-user default."""
    base = root if root is not None else app_support_root()
    return base / STATE_FILE


def bundle_contents() -> Path | None:
    """The running bundle's ``Contents`` dir when the client
    runs from one (#1456): the site-packages tree the bundled
    interpreter loads sits under
    ``msks.app/Contents/Resources/Python``, so the walk up from
    this module finds it. A wheel or checkout install answers
    None — the flow then runs the CLI's own way, limactl from
    PATH and the PyPI release the version names."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if parent.name == "Resources" and parent.parent.name == "Contents":
            return parent.parent
    return None


def bundled_limactl() -> str | None:
    """The bundle's limactl (#1456), or None outside a bundle."""
    contents = bundle_contents()
    if contents is None:
        return None
    limactl = contents / "Resources" / "bin" / "limactl"
    return str(limactl) if limactl.is_file() else None


def bundled_wheel() -> str | None:
    """The wheel the bundle carries (#1456) — the same build the
    release published, installed into the VM as the daemon — or
    None outside a bundle (the PyPI release the version names,
    the CLI's own path, with the dev-build refusal guarding a
    dev tree)."""
    contents = bundle_contents()
    if contents is None:
        return None
    wheels = sorted((contents / "Resources" / "wheels").glob("msks-*.whl"))
    return str(wheels[0]) if wheels else None


def free_host_port() -> int:
    """A host port nothing answers on (#1457's port-collision
    pick): the tool's default when both loopbacks can bind it,
    else the first above it that both can (the forward Lima
    writes binds 127.0.0.1 and ::1 together, so a port half-free
    would refuse inside limactl with less to say). Bounded —
    fifty candidates past the default — and the default itself
    when none answers (the creation then names its own
    refusal)."""
    for port in range(PORT, PORT + 50):
        if both_loopbacks_free(port):
            return port
    return PORT


def both_loopbacks_free(port: int) -> bool:
    """Whether both loopbacks can bind the port: each bind made
    and released at once, so a listener that grabs it between
    the probe and the creation is the creation's own refusal to
    name."""
    for family, address in (
        (socket.AF_INET, "127.0.0.1"),
        (socket.AF_INET6, "::1"),
    ):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.bind((address, port))
        except OSError:
            return False
    return True


class OnboardingState:
    """How far the last run got (#1457): the phases' outcomes as
    they land, the failed phase's name, and the finished flag.
    A file that cannot be read or parsed reads as a fresh start
    — the phases are idempotent, so the worst a lost state costs
    is the re-run of rows that were already done."""

    def __init__(self, root: Path | None = None) -> None:
        self.path = state_path(root)
        self.doc: dict = {"phases": {}, "failed": None, "finished": False}

    def load(self) -> OnboardingState:
        """The last run's record, or the fresh start a missing or
        unreadable file leaves standing."""
        try:
            doc = json.loads(self.path.read_text())
        except OSError, ValueError:
            return self
        if isinstance(doc, dict) and isinstance(doc.get("phases"), dict):
            self.doc = doc
        return self

    def save(self) -> None:
        """The record written, atomically — a write the state
        root refuses (read-only, unwritable) is the flow's own
        silent loss: the phases stay idempotent, and a lost
        record costs only the re-run."""
        part = self.path.with_suffix(".json.part")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            part.write_text(json.dumps(self.doc, indent=2))
            part.replace(self.path)
        except OSError:
            pass

    def record(self, phase: str, outcome: Outcome) -> None:
        """One phase's landing recorded; a failure names the
        phase for the resume, anything else clears the name."""
        self.doc["phases"][phase] = outcome.value
        self.doc["failed"] = phase if outcome is Outcome.FAILED else None
        self.save()

    def mark_finished(self) -> None:
        """The run that finished: no failed phase, the flag the
        caller reads before it ever opens the window again."""
        self.doc["failed"] = None
        self.doc["finished"] = True
        self.save()

    def resume_index(self) -> int:
        """Where a new run starts: the failed phase's own row
        (the re-run that answers the remedy), else the first row
        the last run never finished, else the beginning."""
        if self.doc.get("failed") in PHASE_NAMES:
            return PHASE_NAMES.index(self.doc["failed"])
        for index, name in enumerate(PHASE_NAMES):
            if self.doc["phases"].get(name) not in (
                Outcome.DONE.value,
                Outcome.SKIPPED.value,
            ):
                return index
        return 0


def finished(root: Path | None = None) -> bool:
    """Whether a past run finished — the caller's question
    before it opens the onboarding window (#1457: a finished
    install is never shown the window again while the daemon
    answers; the connection bar's offer is the route back when
    one later breaks)."""
    return OnboardingState(root).load().doc.get("finished") is True


def machine_configured() -> bool:
    """Whether the client's config names a daemon (#1457): the
    file's own ``daemons:`` entries or its active pick — the
    dial a bare ``msks`` resolves. The file's existence alone
    answers nothing: the CLI's bootstrap writes the first-run
    template at launch (a stock machine's own shape), and that
    template names no daemon — so the stock machine still
    auto-opens. A machine that names a daemon — the CLI's
    managed alias (#676), an onboarding that reached the
    client-config row — holds a dial, and its outages never
    auto-open the window: the issue's present-config acceptance
    keeps the main window plain, the picker's menu entry the
    route back in."""
    try:
        text = Path(default_config_path()).read_text()
    except OSError:
        return False
    try:
        doc = parse_config_doc(text, default_config_path())
    except ValueError:
        return False  # the client's own loader names the refusal
    return bool(doc.get("daemons") or doc.get("active_daemon"))


def state_stands_unfinished(root: Path | None = None) -> bool:
    """Whether an onboarding state file stands and its run never
    finished (#1457): the half-finished marker. A run that
    reached the client-config row and stopped holds a config
    beside its state — the config's dial reads as configured,
    but the state is the run that wrote it, and its resume is
    the auto-open's own business (the issue's idempotent
    re-entry arm)."""
    state = OnboardingState(root)
    if not state.path.exists():
        return False
    return not state.load().doc.get("finished", False)


class FlowEvents:
    """What the flow tells its caller as it runs — the window's
    Qt signals adapt these; the suite's recorder answers them.
    The lines a phase emits arrive as they happen (#1455's
    callback), so a minutes-long phase shows it is alive."""

    def phase_started(self, phase: str) -> None:
        """One phase began."""

    def phase_done(
        self, phase: str, outcome: Outcome, remedy: str | None
    ) -> None:
        """One phase landed: its outcome, and its refusal's own
        remedy text when it failed."""

    def line(self, phase: str, text: str) -> None:
        """One progress line from the running phase."""

    def flow_finished(self, ok: bool, failed: str | None) -> None:
        """The flow ended: every phase done, or the named phase
        that refused (or was stopped — the state carries which)."""


class AppFlow:
    """The onboarding flow over the #1455 seam: the eight phases
    in the window's row order, one runner, the app's own choices
    — brew never the install path, sudo never taken, the
    bundled limactl and wheel when a bundle holds them. The
    caller supplies the events sink and reads the state for the
    resume."""

    def __init__(
        self,
        *,
        runner: Runner | None = None,
        wheel: str | None = None,
        home: str | None = None,
        state_root: Path | None = None,
        state: OnboardingState | None = None,
        port_picker=None,
        install_command: bool = True,
    ) -> None:
        #: The runner the phases share: the caller's own (the
        #: suite's fake, a stop-flagged real one), or one over
        #: the bundle's limactl — PATH's own outside a bundle,
        #: the CLI's own way.
        self.runner = runner or Runner(limactl=bundled_limactl())
        #: The wheel the bootstrap installs into the VM: the
        #: bundle's own (#1456) unless the caller named one; None
        #: names the PyPI release the version matches.
        self.wheel = resolve_wheel(wheel)
        #: The invoking user's home — the daemon's default
        #: allowed mount root.
        self.home = home or str(Path.home())
        #: How far the last run got.
        self.state = state or OnboardingState(state_root)
        self.state.load()
        #: The fresh-creation port pick (the suite's stub): the
        #: both-loopback probe by default.
        self.port_picker = port_picker or free_host_port
        #: Whether the onboarding offers the terminal command
        #: (#1458): the window's checkbox, on by default — the
        #: shims land at ``~/.local/bin`` over the bundle's own
        #: entry points, and off leaves nothing written.
        self.install_command = install_command
        #: The bundle the shims exec (#1456's Contents dir), or
        #: None outside one (the row stands down). The login
        #: item's row reads it too (#1459): with a bundle the
        #: plist launches ``open`` over the bundle's identifier
        #: — the app-move-proof shape — and without one it names
        #: the limactl the runner runs, the CLI's own shape.
        self.contents = bundle_contents()

    def phase_callables(self) -> list:
        """The rows' callables, each one taking the phase's line
        sink and closing over this flow's own choices; the port
        the VM phases share threads from ``vm_create``'s payload
        to the phases after it, carried by the run loop."""

        def host_check_row(sink, runner, port):
            return host_check(runner, brew=False, tell=sink)

        def vm_image_row(sink, runner, port):
            return vm_image(runner, tell=sink)

        def vm_create_row(sink, runner, port):
            return vm_create(runner, host_port=self._fresh_port(), tell=sink)

        def bootstrap_row(sink, runner, port):
            return bootstrap(
                runner, wheel=self.wheel, home=self.home, tell=sink
            )

        def verify_row(sink, runner, port):
            return verify(runner, port=port, tell=sink)

        def client_config_row(sink, runner, port):
            return client_config(runner, port=port, tell=sink)

        def login_agent_row(sink, runner, port):
            return login_agent(runner, contents=self.contents, tell=sink)

        def cli_link_row(sink, runner, port):
            return cli_link(
                runner,
                contents=self.contents,
                install=self.install_command,
                tell=sink,
            )

        return [
            host_check_row,
            vm_image_row,
            vm_create_row,
            bootstrap_row,
            verify_row,
            client_config_row,
            login_agent_row,
            cli_link_row,
        ]

    def _fresh_port(self) -> int | None:
        """The host port a fresh creation takes: None when the VM
        exists (the run adopts the forward it carries, #699),
        else the both-loopback probe's pick."""
        if vm_entry(self.runner, VM_NAME) is not None:
            return None
        return self.port_picker()

    def run(self, events, *, from_row: int | None = None) -> bool:
        """Drive the phases in order from the resume point (or
        the caller's own row), telling the caller as each lands;
        the answer is whether every phase finished. The
        development-build refusal names itself before any phase
        runs (the app's own #704 preflight — minutes of VM work
        never spent on a run that cannot finish). A phase that
        refuses stops the run with its name in the state; a stop
        flag's answer mid-command raises :class:`SetupCancelled`
        out through the phase callables' refusal arms and leaves
        the state at the row it stopped on for the resume. The
        events sink is any object the four callback names
        answer on — the suite's recorder, the window's signal
        sink — the structural shape :class:`FlowEvents`
        documents. The runner's stream is the running phase's
        line sink (#1457): the spawned commands' output streams
        to the caller while they run."""
        refusal = self.preflight()
        if refusal is not None:
            return self.refused(events, refusal)
        rows, port = self.run_rows(from_row)
        try:
            for name, phase in rows:
                sink = _LineSink(events, name)
                self.runner.stream = sink
                events.phase_started(name)
                try:
                    result = phase(sink, self.runner, port)
                except SetupCancelled:
                    return self.stopped(name, events)
                self.state.record(name, result.outcome)
                events.phase_done(name, result.outcome, result.remedy)
                if result.outcome is Outcome.FAILED:
                    events.flow_finished(False, name)
                    return False
                port = carried_port(result, port)
            self.state.mark_finished()
            events.flow_finished(True, None)
            return True
        finally:
            self.runner.stream = None

    def preflight(self) -> str | None:
        """The development-build refusal (#704's shape) before
        any phase runs: a build with no wheel to install spends
        minutes of VM work to fail inside the VM, so the refusal
        lands first — the released app's own wording, its
        remedy the released app itself. None when the run may
        proceed."""
        try:
            refuse_dev_build(self.wheel, MacSetupError)
        except MacSetupError:
            return (
                "this is a development build with no release to "
                "install; run the released app (its bundle carries "
                "the wheel), or build one and run the CLI with "
                "--wheel"
            )
        return None

    def refused(self, events, refusal: str) -> bool:
        """The pre-run refusal's landing: the Daemon bootstrap
        row — the phase the refusal guards — failed before
        anything ran, its remedy the refusal's own text. The
        state records nothing: a refusal before any phase ran
        leaves no row to resume, and a later run with a wheel in
        hand starts from the beginning (a recorded row would
        skip the three rows that never ran — the wedge the
        review's probe named)."""
        name = "Daemon bootstrap"
        events.phase_started(name)
        events.phase_done(name, Outcome.FAILED, refusal)
        events.flow_finished(False, name)
        return False

    def run_rows(self, from_row: int | None) -> tuple[list, int | None]:
        """The rows a run drives and the port it starts from:
        the caller's own row or the state's resume point, and —
        when that skips the VM-create row, whose int payload is
        the run's only other port source — the standing VM's
        own forward (#699, fixed at creation; a resume never
        re-derives it from a row it does not run)."""
        start = from_row if from_row is not None else self.state.resume_index()
        rows = list(zip(PHASE_NAMES, self.phase_callables(), strict=True))[
            start:
        ]
        port = None
        if start > PHASE_NAMES.index("VM create"):
            port = self.standing_port()
        return rows, port

    def standing_port(self) -> int:
        """The port a resumed run talks through: the standing
        VM's own forward — fixed at creation, this deployment's
        port — falling to the tool's default when the forward
        reads nothing (the verify pass then catches a wrong
        port, the CLI's own shape)."""
        return resolved_port(None, forward_host_port(VM_NAME))

    def stopped(self, name: str, events) -> bool:
        """A stop mid-phase: the row's name kept in the state
        for the resume, the flow's end told as the row that
        stopped — the answer the window reads as a close, not a
        refusal."""
        self.state.doc["failed"] = name
        self.state.save()
        events.flow_finished(False, name)
        return False


def resolve_wheel(wheel: str | None) -> str | None:
    """The flow's wheel: the caller's own, else the bundle's —
    the one distinction None from empty carries (a named empty
    string is the caller's own answer, never re-resolved)."""
    return wheel if wheel is not None else bundled_wheel()


def carried_port(result, port):
    """The port the next phase takes from a landed result: the
    int payload a done row carries (the VM's creation answer),
    else the port the phases already share."""
    if result.outcome is Outcome.DONE and isinstance(result.payload, int):
        return result.payload
    return port


class _LineSink:
    """The sink a phase's ``tell`` callback writes through: one
    line in, one event out, the phase's name riding beside it."""

    def __init__(self, events: FlowEvents, phase: str) -> None:
        self.events = events
        self.phase = phase

    def __call__(self, text: str) -> None:
        self.events.line(self.phase, text)
