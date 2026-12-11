"""The daemon update (#1461): the app's second caller over the
#1455 seam.

The **Update daemon** action's flow: the in-VM bootstrap over
the wheel the bundle carries — never the PyPI release the
version names, because the pair ships from one wheel and the
app's own is in hand — the verify pass that waits for the
restarted daemon to answer, and the running workspaces started
back, the update's own promise and the confirmation's own
words. The running rows are read ahead through the caller's
``running`` seam and started again through ``restarter``, one
workspace at a time; the GUI crosses the bridge's start route
over both, and the suite crosses fakes.

The read-ahead is recorded under the app-support root before
the bootstrap runs and shrunk as each start lands, so a close
mid-update leaves the workspaces it stopped in the record and
the next open starts them again — the promise survives its own
interruption. A record the run completes (every start
attempted, the refusals named) is cleared.

Qt-free by design, the onboarding flow's own shape: the update
window adapts the events to signals; the suite drives this
module with a fake runner and faked ground.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

# The base vocabulary and the VM's name come through the package
# root (the declared facade): base's seam vocabulary sits at the
# fan-in ceiling, and the root is the module every side of this
# package already reaches — the same relief the GUI's window and
# the server's CLI modules take.
from . import (
    VM_NAME,
    Lines,
    MacSetupError,
    Outcome,
    PhaseResult,
    Runner,
    SetupCancelled,
    Tell,
    app_support_root,
    appflow,
    phase_done,
    phase_failed,
    phase_skipped,
)
from .bootstrap import bootstrap
from .verify import verify
from .vm import forward_host_port, resolved_port

#: The update rows' names, in the order the window runs them:
#: the bootstrap (the wheel in, the unit restarted), the verify
#: pass (the daemon answering again), and the running
#: workspaces started back.
BOOTSTRAP_ROW = "Daemon bootstrap"
VERIFY_ROW = "Verify"
RESTORE_ROW = "Start the running workspaces"

PHASE_NAMES = (BOOTSTRAP_ROW, VERIFY_ROW, RESTORE_ROW)

#: The statuses whose workspaces come back after the update
#: (#1461): the ones that run now and the ones whose launch the
#: daemon's restart interrupts — both are rows the operator
#: left running.
RUNNING_STATES = ("running", "starting")

#: The no-wheel refusal (#1461): the update installs the wheel
#: the app's bundle carries, and a caller with none in hand
#: hears it before anything runs.
NO_WHEEL_REFUSAL = (
    "no wheel stands behind this update: the update installs the "
    "wheel the app's bundle carries, and this client runs outside "
    "one — run the update from the app, or re-run "
    "msks-setup-macos-host --wheel from a terminal"
)

#: The restore row's remedy (#1461): the update brought the
#: daemon level, and the named workspaces answer their starts
#: with a refusal — the operator starts each by hand.
RESTORE_REFUSED = (
    "the daemon is at this app's version, but {names} did not "
    "start again — start {each} from the workspaces list"
)

#: The interrupted update's record, under the app-support root:
#: the workspaces an update read ahead and has not started back
#: yet (#1461). A close mid-update leaves them here; the next
#: open unions them with the fresh read and starts them again.
RECORD_FILE = "update.json"

#: One workspace's start through the caller's seam: None when
#: the start landed, the refusal's own text otherwise.
Restarter = Callable[[str], str | None]

#: The ids that run now, read ahead of the update: the rows the
#: restore row starts back.
Running = Callable[[], list[str]]


class UpdateFlow:
    """The update flow over the app's own runner: the three rows
    the window shows, the wheel the bundle carries, and the
    running workspaces started back. The caller supplies the
    events sink — the window's signal sink, the suite's
    recorder — with the onboarding flow's own event names."""

    def __init__(
        self,
        *,
        runner: Runner | None = None,
        wheel: str | None = None,
        home: str | None = None,
        running: Running | None = None,
        restarter: Restarter | None = None,
        state_root: Path | None = None,
    ) -> None:
        #: The record's root — the app-support tree, or the
        #: caller's own (the suite's relocated tree).
        self.state_root = state_root
        #: The runner the bootstrap runs through: the bundle's
        #: own limactl (#1456) — PATH's own outside a bundle,
        #: the CLI's own way.
        self.runner = runner or Runner(limactl=appflow.bundled_limactl())
        #: The wheel the update installs: the bundle's own
        #: (#1456) unless the caller named one. None stands for
        #: no wheel in hand, and the flow refuses on it — the
        #: PyPI release the version names is never the update's
        #: path.
        self.wheel = appflow.resolve_wheel(wheel)
        #: The invoking user's home — the daemon's default
        #: allowed mount root, the same one the onboarding's
        #: bootstrap row writes.
        self.home = home or str(Path.home())
        #: The ids that run now, read ahead of the update.
        self.running = running or (lambda: [])
        #: One workspace's start: None when it landed, the
        #: refusal's text otherwise.
        self.restarter = restarter or (lambda _workspace: None)

    def run(self, events) -> bool:
        """Drive the update's rows in order, telling the caller
        as each lands; the answer is whether the update finished.
        The running rows are read before the bootstrap runs —
        the standing record's interrupted workspaces unioned with
        the fresh read, the union recorded before anything stops
        — and started back after the verify pass, the record
        shrinking as each start lands. A stop flag's answer
        mid-command — or between one workspace's start and the
        next — cancels cleanly, the row it stopped on named in
        the flow's end, the record holding the un-started rows
        for the next open. The spawned commands' output streams
        to the caller while they run. The no-wheel refusal lands
        on the bootstrap's row before anything runs, the
        standing record untouched for a later run that can
        finish it."""
        refusal = self.preflight()
        if refusal is not None:
            return self.refused(events, refusal)
        workspaces = self.planned()
        self.write_record(workspaces)
        rows = (
            (BOOTSTRAP_ROW, self.bootstrap_row),
            (VERIFY_ROW, self.verify_row),
            (RESTORE_ROW, lambda tell: self.restore_row(workspaces, tell)),
        )
        failed: str | None = None
        try:
            for name, row in rows:
                events.phase_started(name)

                def sink(text: str, _name=name) -> None:
                    events.line(_name, text)

                self.runner.stream = sink
                try:
                    result = row(sink)
                except SetupCancelled:
                    failed = name
                    break
                finally:
                    self.runner.stream = None
                events.phase_done(name, result.outcome, result.remedy)
                if result.outcome is Outcome.FAILED:
                    failed = name
                    break
        finally:
            self.runner.stream = None
        ok = failed is None
        events.flow_finished(ok, failed)
        return ok

    def preflight(self) -> str | None:
        """The pre-run refusal (#1461): the update installs the
        wheel the bundle carries, and a caller with none in hand
        — a pip-installed client outside a bundle — hears it
        before any phase runs, the same shape the onboarding
        flow's dev-build refusal takes. None when the update may
        proceed."""
        if self.wheel is None:
            return NO_WHEEL_REFUSAL
        return None

    def refused(self, events, refusal: str) -> bool:
        """The pre-run refusal's landing: the bootstrap row —
        the row the refusal guards — failed before anything
        ran, its remedy the refusal's own text."""
        events.phase_started(BOOTSTRAP_ROW)
        events.phase_done(BOOTSTRAP_ROW, Outcome.FAILED, refusal)
        events.flow_finished(False, BOOTSTRAP_ROW)
        return False

    def port(self) -> int:
        """The host port the update's verify pass talks through:
        the standing VM's own forward, fixed at creation — the
        same port the client config dials."""
        return resolved_port(None, forward_host_port(VM_NAME))

    def planned(self) -> list[str]:
        """The workspaces the restore row will start (#1461):
        the standing record's interrupted rows unioned with the
        fresh read, the record's own order first — the promise
        an interrupted update left, ahead of what runs now."""
        pending = self.read_record()
        fresh = [row for row in self.running() if row not in pending]
        return [*pending, *fresh]

    def record_path(self) -> Path:
        """The record's path under the flow's state root."""
        base = (
            self.state_root
            if self.state_root is not None
            else (app_support_root())
        )
        return base / RECORD_FILE

    def read_record(self) -> list[str]:
        """The interrupted update's un-started rows, or none: a
        missing or unreadable file reads as no record — the
        promise is lost, not the run (the phases re-run
        idempotently either way)."""
        try:
            doc = json.loads(self.record_path().read_text())
        except OSError, ValueError:
            return []
        return record_rows(doc)

    def write_record(self, workspaces: list[str]) -> None:
        """The record written, atomically — a write the state
        root refuses (read-only, unwritable) is the flow's own
        silent loss, the onboarding state's own rule: the phases
        stay idempotent, and a lost record costs the re-run's
        restore alone."""
        part = self.record_path().with_suffix(".json.part")
        try:
            self.record_path().parent.mkdir(parents=True, exist_ok=True)
            part.write_text(json.dumps({"workspaces": workspaces}, indent=2))
            part.replace(self.record_path())
        except OSError:
            pass

    def clear_record(self) -> None:
        """The record a completed run leaves behind: gone, so
        the next open reads a clean promise. Best-effort, the
        write's own rule."""
        try:
            self.record_path().unlink(missing_ok=True)
        except OSError:
            pass

    # --- the rows -------------------------------------------------------

    def bootstrap_row(self, tell: Tell) -> PhaseResult:
        """The bootstrap row: the #1455 callable over this
        flow's runner, wheel, and home — the wheel copied in,
        the venv, the config, the unit restarted. Idempotent,
        the same row the onboarding runs."""
        return bootstrap(
            self.runner, wheel=self.wheel, home=self.home, tell=tell
        )

    def verify_row(self, tell: Tell) -> PhaseResult:
        """The verify row: the listener probe — the daemon
        answering through the VM's forward again, the wait the
        unit's restart needs before it binds the port."""
        return verify(self.runner, port=self.port(), tell=tell)

    def restore_row(self, workspaces: list[str], tell: Tell) -> PhaseResult:
        """The restore row: the running workspaces started back,
        one at a time through the caller's restarter — the
        update's own promise. A stop between starts stands the
        rest down, the flow's stop contract the runner's own
        guard answers; a start that refuses names the workspace
        and the run continues, the closing remedy naming every
        one the operator starts by hand."""
        lines = Lines(tell)
        start = len(self.runner.commands)
        if not workspaces:
            lines("no running workspaces to bring back")
            self.clear_record()
            return phase_skipped(self.runner, lines, start)
        refused: list[str] = []
        remaining = list(workspaces)
        for workspace in workspaces:
            self.runner.guard_stop(
                f"the update stopped before {workspace} started again"
            )
            lines(f"starting {workspace} again")
            note = self.restarter(workspace)
            remaining.remove(workspace)
            # The record shrinks as each start lands (#1461): a
            # close between starts leaves the un-started rows
            # standing for the next open.
            self.write_record(remaining)
            if note is None:
                lines(f"{workspace} started again")
            else:
                lines(f"{workspace} did not start: {note}")
                refused.append(workspace)
        # The row's landing ends the promise either way: every
        # start was attempted, the refusals named for the
        # by-hand starts the remedy carries.
        self.clear_record()
        if refused:
            return phase_failed(
                self.runner,
                lines,
                start,
                MacSetupError(restore_refusal(refused)),
            )
        return phase_done(self.runner, lines, start)


def restore_refusal(refused: list[str]) -> str:
    """The restore row's remedy text: the workspaces that
    refused their starts named, each started by hand."""
    names = ", ".join(refused)
    each = "it" if len(refused) == 1 else "them"
    return RESTORE_REFUSED.format(names=names, each=each)


def record_rows(doc: object) -> list[str]:
    """One parsed record document's rows (#1461): the
    workspaces list's string rows. A document that is not the
    record's shape (another file's JSON, a hand-edited word)
    answers no rows — the honest fallback, never a refusal: the
    phases re-run idempotently either way."""
    if not isinstance(doc, dict):
        return []
    rows = doc.get("workspaces")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, str)]
