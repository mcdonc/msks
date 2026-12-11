"""The version pair and the update window (#1461): the app's
own word beside the daemon's, the marker the connection bar
carries, and the Update-daemon action over the #1455 seam.

The leaf tests pin the vocabulary: the direction over the
ordering rule, the marker's two words, the pair line, and the
daemon's word out of a health document. The flow tests drive
:mod:`msks.client.hostsetup_macos.update` with a fake runner —
no Qt, no real subprocess — and pin the contract the issue
names: the carried wheel alone installs (never a PyPI release),
the running workspaces are read ahead and started back, a stop
mid-phase cancels cleanly, and a start that refuses names the
workspace. The window tests build the dialog offscreen and
drive its slots directly, the house GUI-suite way.
"""

from __future__ import annotations

import concurrent.futures
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6", reason="the window needs the binding")

from msks.client import hostsetup_macos as mac  # noqa: E402
from msks.client.gui import skew  # noqa: E402
from msks.client.hostsetup_macos import appflow  # noqa: E402
from msks.client.hostsetup_macos.update import (  # noqa: E402
    BOOTSTRAP_ROW,
    NO_WHEEL_REFUSAL,
    PHASE_NAMES,
    RESTORE_ROW,
    VERIFY_ROW,
    UpdateFlow,
)

FAKE_LIMACTL = "/bundle/msks.app/Contents/Resources/bin/limactl"


class FakeRunner(mac.Runner):
    """The runner over a fake subprocess seam: every command
    answered 0 and recorded, the in-VM shell scripts recorded
    whole — the bootstrap runs its real body against canned
    answers, and the argv log stays whole for the contract
    assertions."""

    def __init__(self) -> None:
        super().__init__(limactl=FAKE_LIMACTL)
        self.scripts: list[str] = []

    def run(self, command, *, capture: bool = False) -> str:
        argv = self.argv(command)
        if self.stop is not None and self.stop():
            raise mac.SetupCancelled(f"the run stopped {argv[0]}")
        self.commands.append(mac.Command(argv, 0))
        if self.stream is not None:
            self.stream(" ".join(argv))
        return ""

    def shell(self, script: str) -> str:
        argv = self.argv(["limactl", "shell", mac.VM_NAME, "--", "bash", "-s"])
        if self.stop is not None and self.stop():
            raise mac.SetupCancelled("the run stopped limactl shell")
        self.commands.append(mac.Command(argv, 0))
        self.scripts.append(script)
        if self.stream is not None:
            self.stream(f"limactl shell {mac.VM_NAME}")
        return ""


class Recorder:
    """The events sink the suite answers with: every event
    recorded for the assertions, the flow's own order pinned."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.landed: list[tuple[str, str, str | None]] = []
        self.lines: list[tuple[str, str]] = []
        self.ended: tuple[bool, str | None] | None = None

    def phase_started(self, phase: str) -> None:
        self.started.append(phase)

    def phase_done(self, phase: str, outcome, remedy) -> None:
        self.landed.append((phase, outcome.value, remedy))

    def line(self, phase: str, text: str) -> None:
        self.lines.append((phase, text))

    def flow_finished(self, ok: bool, failed: str | None) -> None:
        self.ended = (ok, failed)


@pytest.fixture
def ground(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The update flow's ground, faked: the home relocated (the
    VM's forward reads under it), the bundle's wheel resolved
    away (the refusal arm's), and the verify probe stubbed
    answered — a test run never touches the host's network or
    limactl."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    monkeypatch.setattr(appflow, "bundled_wheel", lambda: None)
    monkeypatch.setattr(appflow, "bundled_limactl", lambda: FAKE_LIMACTL)
    monkeypatch.setattr(
        mac.verify_module, "verify_daemon", lambda port, timeout_s=90.0: None
    )
    return home


def state_root(home: Path) -> Path:
    """The record's relocated tree: the ground fixture's own
    home, so no test run touches the operator's."""
    root = home / "state"
    root.mkdir(exist_ok=True)
    return root


def flow_over(
    home: Path,
    *,
    wheel: str | None = "/builds/wheel.whl",
    running=None,
    restarter=None,
    runner: FakeRunner | None = None,
    root: Path | None = None,
) -> UpdateFlow:
    """One flow over the fake runner, the caller's own seams and
    record tree."""
    return UpdateFlow(
        runner=runner or FakeRunner(),
        wheel=wheel,
        home=str(home),
        running=running,
        restarter=restarter,
        state_root=root if root is not None else state_root(home),
    )


# --- the leaf ---------------------------------------------------------


def test_the_direction_orders_the_pair() -> None:
    """The pair's direction (#1461): equal words agree, the
    ordering rule names the newer side, and a dev marker orders
    by the release it is becoming — the same rule the CLI's
    skew remedy takes."""
    mine = "0.16.0"
    assert skew.direction(mine, mine) == skew.AGREE
    assert skew.direction("0.15.2", mine) == skew.APP_NEWER
    assert skew.direction("0.17.0", mine) == skew.DAEMON_NEWER
    assert skew.direction("0.16.0.dev0", "0.15.2") == skew.DAEMON_NEWER


def test_the_marker_word_follows_the_direction() -> None:
    """The marker's two words (#1461): the app-newer direction
    says an update is available, the daemon-newer direction
    says the app wants updating, and agreement carries no
    word."""
    assert skew.marker_word(skew.APP_NEWER) == "update available"
    assert skew.marker_word(skew.DAEMON_NEWER) == "the app wants updating"
    assert skew.marker_word(skew.AGREE) == ""


def test_the_pair_line_names_both_words() -> None:
    """The Settings page's pair line (#1461): both words named,
    the direction's own words after them; agreement reads as
    the one word both sides run."""
    assert (
        skew.pair_line("0.16.0", "0.16.0")
        == "this app and the daemon both run 0.16.0"
    )
    line = skew.pair_line("0.15.2", "0.16.0")
    assert "0.15.2" in line and "0.16.0" in line
    assert line.endswith("update available")
    line = skew.pair_line("0.17.0", "0.16.0")
    assert line.endswith("the app wants updating")


def test_the_daemon_word_takes_the_printable_form() -> None:
    """The daemon's word out of a health document (#1461): the
    version with control codes dropped and its edges trimmed;
    every silent side — no document, no key, a non-string word,
    a word only control codes — answers None, the caller's
    signal to keep whatever pair it held."""
    assert skew.daemon_word({"version": "0.15.2"}) == "0.15.2"
    assert skew.daemon_word({"version": " 0.15.2 \n"}) == "0.15.2"
    assert skew.daemon_word({}) is None
    assert skew.daemon_word(None) is None
    assert skew.daemon_word({"version": 2}) is None
    assert skew.daemon_word({"version": "\x07 \x1b"}) is None


# --- the flow ---------------------------------------------------------


def test_the_flow_updates_over_the_carried_wheel(ground: Path) -> None:
    """The update's contract (#1461): the three rows land done
    (the restore stood down with nothing running), and the
    bootstrap installs the carried wheel — the copy's argv and
    the in-VM script's install line both name the wheel's file,
    never the PyPI release the version names."""
    events = Recorder()
    runner = FakeRunner()
    flow = flow_over(ground, runner=runner)
    assert flow.run(events) is True
    assert events.started == list(PHASE_NAMES)
    assert [row[1] for row in events.landed] == ["done", "done", "skipped"]
    copied = [
        command.argv for command in runner.commands if "copy" in command.argv
    ]
    assert copied and copied[0][-1] == f"{mac.VM_NAME}:/tmp/"
    assert "/builds/wheel.whl" in copied[0]
    script = "".join(runner.scripts)
    assert "/tmp/wheel.whl" in script
    assert "msks==" not in script


def test_the_flow_refuses_without_a_wheel(ground: Path) -> None:
    """The no-PyPI rule (#1461): a caller with no wheel in hand
    — the bundle carries none — hears the refusal on the
    bootstrap's row before anything runs; the PyPI release the
    version names is never the update's path."""
    events = Recorder()
    runner = FakeRunner()
    flow = flow_over(ground, wheel=None, runner=runner)
    assert flow.run(events) is False
    assert events.landed == [(BOOTSTRAP_ROW, "failed", NO_WHEEL_REFUSAL)]
    assert runner.commands == []
    assert runner.scripts == []


def test_the_running_workspaces_come_back(ground: Path) -> None:
    """The update's promise (#1461): the rows that run are read
    ahead and started back through the caller's restarter, one
    at a time, each start's line crossing as it happens."""
    started: list[str] = []

    def restarter(workspace: str) -> None:
        started.append(workspace)
        return None

    events = Recorder()
    flow = flow_over(
        ground, running=lambda: ["ws-1", "ws-2"], restarter=restarter
    )
    assert flow.run(events) is True
    assert started == ["ws-1", "ws-2"]
    assert events.landed[2] == (RESTORE_ROW, "done", None)
    assert (RESTORE_ROW, "starting ws-1 again") in events.lines
    assert (RESTORE_ROW, "ws-2 started again") in events.lines


def test_no_running_workspaces_stands_the_restore_down(
    ground: Path,
) -> None:
    """The empty restore row (#1461): nothing runs, the row
    stands down with its own line in the stream."""
    events = Recorder()
    flow = flow_over(ground, running=lambda: [])
    assert flow.run(events) is True
    assert events.landed[2] == (RESTORE_ROW, "skipped", None)
    assert (RESTORE_ROW, "no running workspaces to bring back") in (
        events.lines
    )


def test_a_refused_start_names_the_workspace(ground: Path) -> None:
    """The restore row's refusal shape (#1461): a start that
    refuses names the workspace and the run continues past it —
    the row lands failed with the by-hand remedy, the run
    answers False, and the workspace that started stands."""
    started: list[str] = []

    def restarter(workspace: str) -> str | None:
        started.append(workspace)
        return None if workspace == "ws-1" else "the NIC is gone"

    events = Recorder()
    flow = flow_over(
        ground, running=lambda: ["ws-1", "ws-2"], restarter=restarter
    )
    assert flow.run(events) is False
    row = events.landed[2]
    assert row[0] == RESTORE_ROW and row[1] == "failed"
    remedy = row[2]
    assert remedy is not None  # the failure's own remedy
    assert "ws-2" in remedy
    assert "workspaces list" in remedy
    assert started == ["ws-1", "ws-2"]
    assert (RESTORE_ROW, "ws-2 did not start: the NIC is gone") in (
        events.lines
    )


def test_a_stop_mid_bootstrap_cancels_cleanly(ground: Path) -> None:
    """The close path (#1461): a stop flag the runner answers
    mid-command cancels the flow at the bootstrap's row — the
    verify and restore rows never ran, and the flow's end names
    the row that stopped."""
    runner = FakeRunner()
    runner.stop = lambda: True
    started: list[str] = []
    flow = flow_over(
        ground,
        runner=runner,
        running=lambda: ["ws-1"],
        restarter=started.append,
    )
    events = Recorder()
    assert flow.run(events) is False
    assert events.ended == (False, BOOTSTRAP_ROW)
    assert started == []
    assert VERIFY_ROW not in events.started


def test_a_stop_between_starts_stands_the_rest_down(
    ground: Path,
) -> None:
    """The restore row's stop contract (#1461): a stop that
    lands between one workspace's start and the next stands the
    rest down — the flow's end names the restore row, the row
    itself never lands, and the workspace that started
    stands."""
    started: list[str] = []
    runner = FakeRunner()

    def restarter(workspace: str) -> None:
        started.append(workspace)
        runner.stop = lambda: True  # the stop lands after the first start
        return None

    flow = UpdateFlow(
        runner=runner,
        wheel="/builds/wheel.whl",
        home=str(ground),
        running=lambda: ["ws-1", "ws-2"],
        restarter=restarter,
    )
    events = Recorder()
    assert flow.run(events) is False
    assert events.ended == (False, RESTORE_ROW)
    assert started == ["ws-1"]
    assert RESTORE_ROW in events.started
    assert RESTORE_ROW not in [row[0] for row in events.landed]
    # The record holds the un-started remainder (#1461): the
    # workspaces the interrupted update stopped and has not
    # started back.
    assert flow.read_record() == ["ws-2"]


def test_a_daemon_that_never_answers_fails_the_verify_row(
    ground: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verify row's refusal (#1461): a daemon that never
    answers after the restart fails the row with the probe's
    own remedy, and the restore never runs — the workspaces the
    update stopped stay stopped, named for the operator."""

    def refused(port: int, timeout_s: float = 90.0) -> None:
        raise mac.MacSetupError(
            f"the daemon never answered https://127.0.0.1:{port}/"
        )

    monkeypatch.setattr(mac.verify_module, "verify_daemon", refused)
    started: list[str] = []
    events = Recorder()
    flow = flow_over(
        ground, running=lambda: ["ws-1"], restarter=started.append
    )
    assert flow.run(events) is False
    row = events.landed[1]
    assert row[0] == VERIFY_ROW and row[1] == "failed"
    remedy = row[2]
    assert remedy is not None  # the probe's own remedy
    assert "never answered" in remedy
    assert started == []
    assert RESTORE_ROW not in events.started


def test_the_verify_talks_through_the_vm_forward(
    ground: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The update's port (#1461): the verify pass talks through
    the standing VM's own forward, fixed at creation — the same
    port the client config dials, read from the instance config
    Lima wrote."""
    seen: list[int] = []
    monkeypatch.setattr(
        mac.verify_module,
        "verify_daemon",
        lambda port, timeout_s=90.0: seen.append(port),
    )
    config = ground / ".lima" / mac.VM_NAME
    config.mkdir(parents=True)
    config.joinpath("lima.yaml").write_text(
        f"guestPort: {mac.VM_PORT}\n        hostPort: 9661\n"
    )
    flow = flow_over(ground)
    assert flow.port() == 9661
    assert flow.run(Recorder()) is True
    assert seen == [9661]


def test_the_completed_run_clears_its_record(ground: Path) -> None:
    """The record's life (#1461): written ahead of the
    bootstrap, shrunk as each start lands, and cleared when the
    restore row lands — the promise is kept, the file is gone."""
    root = state_root(ground)
    flow = flow_over(ground, running=lambda: ["ws-1", "ws-2"], root=root)
    started: list[str] = []

    def restarter(workspace: str) -> None:
        started.append(workspace)
        return None

    flow.restarter = restarter
    assert flow.run(Recorder()) is True
    assert started == ["ws-1", "ws-2"]
    assert flow.read_record() == []


def test_an_interrupted_run_restores_its_recorded_rows(
    ground: Path,
) -> None:
    """The promise survives its own interruption (#1461): a run
    stopped between starts leaves the un-started rows recorded,
    and the next open unions them with the fresh read — the
    stranded rows first, ahead of what runs now."""
    root = state_root(ground)
    interrupted = flow_over(ground, running=lambda: ["ws-1"], root=root)
    interrupted.restarter = lambda _workspace: "the daemon was down"
    interrupted.run(Recorder())  # the restore refused; the record cleared
    stranded = UpdateFlow(
        runner=FakeRunner(),
        wheel="/builds/wheel.whl",
        home=str(ground),
        running=lambda: [],
        restarter=lambda _workspace: None,
        state_root=root,
    )
    stranded.write_record(["ws-9"])  # a close left them standing
    flow = flow_over(ground, running=lambda: ["ws-1"], root=root)
    assert flow.planned() == ["ws-9", "ws-1"]
    assert flow.run(Recorder()) is True
    assert flow.read_record() == []


def test_the_record_reads_nothing_from_a_broken_file(
    ground: Path,
) -> None:
    """The record's honest fallbacks (#1461): no file, an
    unparseable one, or a shape that is not the record's reads
    as no record — the run proceeds, the phases idempotent."""
    root = state_root(ground)
    flow = flow_over(ground, root=root)
    assert flow.read_record() == []
    flow.record_path().write_text("{not json")
    assert flow.read_record() == []
    flow.record_path().write_text('["not", "the", "record"]')
    assert flow.read_record() == []  # a parsed document that is no dict
    flow.record_path().write_text('{"workspaces": "no"}')
    assert flow.read_record() == []
    flow.record_path().write_text('{"workspaces": [1, null]}')
    assert flow.read_record() == []


def test_the_record_writes_are_best_effort(ground: Path) -> None:
    """The record's own rule (#1461): a state root that refuses
    the write (read-only, unwritable) is the flow's silent loss
    — the run proceeds, the phases idempotent, and the read
    answers what stands."""
    root = state_root(ground)
    flow = flow_over(ground, root=root)
    flow.write_record(["ws-1"])
    assert flow.read_record() == ["ws-1"]
    flow.record_path().chmod(0o500)
    root.chmod(0o500)
    try:
        flow.write_record(["ws-1", "ws-2"])  # the refusal is absorbed
        flow.clear_record()
    finally:
        root.chmod(0o700)
        flow.record_path().chmod(0o600)
    assert flow.read_record() == ["ws-1"]
    flow.clear_record()
    assert flow.read_record() == []


def test_the_pre_run_refusal_leaves_a_standing_record(
    ground: Path,
) -> None:
    """The refusal arm (#1461): a caller with no wheel hears the
    refusal before anything runs, and a record a close left
    stands untouched — the run that can finish it comes
    later."""
    root = state_root(ground)
    flow = flow_over(ground, running=lambda: ["ws-1"], root=root)
    flow.wheel = None
    assert flow.run(Recorder()) is False
    flow.write_record(["ws-9"])
    refused = flow_over(ground, wheel=None, root=root)
    assert refused.run(Recorder()) is False
    assert refused.read_record() == ["ws-9"]


def test_the_confirmation_counts_the_planned_rows(
    ground: Path, pin_version
) -> None:
    """The confirmation's preview (#1461): the count the window
    confirms is the union the run will take — a standing
    record's stranded rows included, not the fresh read
    alone."""
    from msks.client.gui.updatedaemon import pair_lines

    pin_version("0.16.0")
    flow = flow_over(ground, running=lambda: ["ws-1"])
    flow.write_record(["ws-9"])
    lines = pair_lines("0.15.2", flow)
    assert "2 running workspaces stop" in lines[1]
    assert flow.planned() == ["ws-9", "ws-1"]


def test_the_standing_dial_reads_the_materialized_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The standing dial (#1461): the URL the launch materialized
    or a pick wrote, trimmed the way the client's env seam trims
    it; unset or socket-dialed reads empty."""
    monkeypatch.delenv("MSKSC_URL", raising=False)
    assert updatedaemon.standing_dial() == ""
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:8660/")
    assert updatedaemon.standing_dial() == "https://127.0.0.1:8660"


def test_the_timed_out_start_carries_its_own_word() -> None:
    """The timeout's own word (#1461 review): the builtin's str
    is empty, so the wait catches it apart and answers its own
    named reason — never a refusal line with nothing in it."""
    hung = concurrent.futures.Future()
    hung.set_exception(TimeoutError())
    bridge = SimpleNamespace(call=lambda key, method, *args: hung)
    word = updatedaemon.start_through(bridge, "ws-1")
    assert word == f"the start did not answer within {START_TIMEOUT_S:.0f}s"


# --- the window -------------------------------------------------------

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from msks.client.gui import updatedaemon  # noqa: E402
from msks.client.gui.updatedaemon import (  # noqa: E402
    CANCEL_TEXT,
    CLOSE_TEXT,
    SKEW_KEY,
    START_TIMEOUT_S,
    TITLE,
    UPDATE_TEXT,
    UpdateDialog,
    VersionPair,
    update_ground,
)
from PySide6 import QtWidgets  # noqa: E402
from test_gui_dictatepill import controller, launched  # noqa: E402
from test_gui_dictatepill import qt as qt  # noqa: E402


@pytest.fixture
def qapp() -> QtWidgets.QApplication:
    """The offscreen application the dialog tests build on."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(
        sys.argv[:1]
    )
    assert isinstance(app, QtWidgets.QApplication)
    return app


@pytest.fixture
def pin_version(monkeypatch: pytest.MonkeyPatch):
    """The app's own version word pinned for a test's span —
    the leaf reads its module global, the suite's seam."""

    def pin(word: str) -> None:
        monkeypatch.setattr(skew, "__version__", word)

    yield pin


@pytest.fixture
def window(qapp, ground: Path, pin_version) -> UpdateDialog:
    """One dialog over the fake ground: the app's own version
    pinned for the pair's wording, two running workspaces read
    ahead, the carriage's wheel named."""
    pin_version("0.16.0")
    flow = flow_over(ground, running=lambda: ["ws-1", "ws-2"])
    return UpdateDialog(flow=flow, theirs="0.15.2")


def test_the_confirmation_names_the_pair_the_workspaces_and_the_wheel(
    window: UpdateDialog,
) -> None:
    """The confirmation page (#1461): the pair from the standing
    word to this app's, the running workspaces that stop and
    start again — the update's own promise, the words the
    operator confirms — and the carried wheel the update
    installs, named by its file."""
    texts = [label.text() for label in window.confirm_labels]
    assert window.windowTitle() == TITLE
    assert "from 0.15.2 to 0.16.0" in texts[0]
    assert "2 running workspaces stop" in texts[1]
    assert "start again when it finishes" in texts[1]
    assert "wheel.whl" in texts[2]
    assert window.update_button.text() == UPDATE_TEXT


def test_the_confirmation_uses_its_own_lines_when_none_runs(
    qapp, ground: Path, pin_version
) -> None:
    """The empty confirmation (#1461): nothing runs, nothing
    stops; a pair without a standing word names this app's
    version alone. One running workspace reads its own singular
    line, and a flow without a wheel in hand names none — the
    refusal's own confirmation."""
    pin_version("0.16.0")
    dialog = UpdateDialog(flow=flow_over(ground), theirs=None)
    texts = [label.text() for label in dialog.confirm_labels]
    assert (
        texts[0] == "The update brings the daemon to 0.16.0, "
        "this app's version."
    )
    assert texts[1] == "No workspace runs, so nothing stops for the update."
    assert len(texts) == 3  # the wheel's line still stands

    one = UpdateDialog(
        flow=flow_over(ground, running=lambda: ["ws-1"]), theirs="0.15.2"
    )
    texts = [label.text() for label in one.confirm_labels]
    assert texts[1] == (
        "1 running workspace stops for the update and starts "
        "again when it finishes."
    )

    refusal = UpdateDialog(flow=flow_over(ground, wheel=None))
    texts = [label.text() for label in refusal.confirm_labels]
    assert len(texts) == 2  # no wheel in hand: no wheel line


def test_the_dialog_runs_the_update_on_a_thread_and_closes(
    qapp, window: UpdateDialog
) -> None:
    """The worker arc: begin() drives the flow on a thread, the
    events cross as queued signals (the rows paint as the loop
    processes them, the commands' lines streaming into the
    detail), the flow lands, and the one button turns Close —
    which accepts the dialog as a success."""
    window.begin()
    assert window.worker_thread is not None
    window.worker_thread.join(timeout=30)
    for _ in range(200):
        qapp.processEvents()
        if window.landed:
            break
    assert window.landed is True
    assert window.succeeded is True
    assert window.rows[BOOTSTRAP_ROW].glyph.text() == "✓"
    assert window.rows[RESTORE_ROW].glyph.text() == "✓"
    assert "limactl shell msksd" in window.detail.toPlainText()
    assert "starting ws-1 again" in window.detail.toPlainText()
    assert window.action.text() == CLOSE_TEXT
    window.on_action()
    assert window.result() == QtWidgets.QDialog.DialogCode.Accepted


def test_a_refused_update_lands_the_remedy_and_closes_not_ok(
    qapp, ground: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal arc (#1461): a verify that never answers
    fails its row with the probe's remedy in the detail, the run
    answers not-ok, and Close stands the dialog down — the
    marker stays, the Settings button re-opens the flow."""

    def refused(port: int, timeout_s: float = 90.0) -> None:
        raise mac.MacSetupError("the daemon never answered")

    monkeypatch.setattr(mac.verify_module, "verify_daemon", refused)
    dialog = UpdateDialog(flow=flow_over(ground))
    dialog.begin()
    assert dialog.worker_thread is not None
    dialog.worker_thread.join(timeout=30)
    for _ in range(200):
        qapp.processEvents()
        if dialog.landed:
            break
    assert dialog.landed is True
    assert dialog.succeeded is False
    assert "never answered" in dialog.detail.toPlainText()
    dialog.on_action()
    assert dialog.result() == QtWidgets.QDialog.DialogCode.Accepted


def test_a_raising_flow_is_named_not_a_silent_thread(
    qapp, ground: Path
) -> None:
    """The worker thread's own rule: a flow that raises ends the
    run as a failure the window names in its detail — never a
    thread that dies silent with the window waiting."""

    def boom(events) -> bool:
        raise RuntimeError("kaboom")

    dialog = UpdateDialog(flow=flow_over(ground))
    dialog.flow.run = boom
    dialog.begin()
    assert dialog.worker_thread is not None
    dialog.worker_thread.join(timeout=30)
    for _ in range(200):
        qapp.processEvents()
        if dialog.landed:
            break
    assert dialog.landed is True
    assert dialog.succeeded is False
    assert "internal error" in dialog.detail.toPlainText()
    assert "kaboom" in dialog.detail.toPlainText()


def test_the_dialog_paints_the_rows_as_they_land(
    window: UpdateDialog,
) -> None:
    """The rows' arc: a phase starting turns its glyph running,
    landing done checks it, a refusal paints the cross with its
    remedy in the detail."""
    from msks.client.gui.onboarding import DONE, FAILED, RUNNING

    window.on_started(RESTORE_ROW)
    assert window.rows[RESTORE_ROW].glyph.text() == RUNNING
    window.on_line(RESTORE_ROW, "starting ws-1 again")
    assert "starting ws-1 again" in window.detail.toPlainText()
    window.on_done(RESTORE_ROW, mac.Outcome.DONE, None)
    assert window.rows[RESTORE_ROW].glyph.text() == DONE
    window.on_done(RESTORE_ROW, mac.Outcome.FAILED, "start ws-1 by hand")
    assert window.rows[RESTORE_ROW].glyph.text() == FAILED
    assert "start ws-1 by hand" in window.detail.toPlainText()


def test_the_dialog_close_sets_the_stop_flag(window: UpdateDialog) -> None:
    """The close path: reject() sets the cancel flag the runner
    polls, so a close mid-update terminates the running command
    — the flow's own stop contract, the onboarding window's."""
    window.reject()
    assert window.cancel.is_set()


def test_the_cancel_button_closes_while_the_update_runs(
    window: UpdateDialog,
) -> None:
    """The one button's running word: before the flow lands, the
    button cancels — the stop flag set, the dialog closed under
    it, never an accept."""
    window.on_action()
    assert window.cancel.is_set()
    assert window.result() != QtWidgets.QDialog.DialogCode.Accepted
    assert window.action.text() == CANCEL_TEXT


# --- the controller ---------------------------------------------------


class StubBridge:
    """The bridge's surface for the controller's tests: the
    three signals the controller reads and the one verb it
    calls, every call recorded — no worker, no network. The
    signal hub is a plain QObject, the signals the real bridge
    carries."""

    def __init__(self) -> None:
        from PySide6 import QtCore

        class Hub(QtCore.QObject):
            succeeded = QtCore.Signal(str, object)
            failed = QtCore.Signal(str, object)
            feed_served = QtCore.Signal()

        self.hub = Hub()
        self.calls: list[tuple] = []

    @property
    def succeeded(self):
        return self.hub.succeeded

    @property
    def failed(self):
        return self.hub.failed

    @property
    def feed_served(self):
        return self.hub.feed_served

    def call(self, key: str, method: str, *args: object) -> None:
        self.calls.append((key, method, args))


def test_the_controller_reads_on_every_landing_and_serve() -> None:
    """The controller's cadence (#1461): the first read goes out
    at the retarget, a read already out asks nothing until its
    answer lands, and every serve cycle — the feed's reconnect
    after a daemon restart among them — re-reads."""
    pair = VersionPair()
    bridge = StubBridge()
    pair.retarget(bridge)
    assert bridge.calls == [(SKEW_KEY, "health", ())]
    bridge.feed_served.emit()  # a read already out: carried
    assert bridge.calls == [(SKEW_KEY, "health", ())]

    def served(key, result):
        bridge.hub.succeeded.emit(key, result)

    served(SKEW_KEY, {"version": "0.15.2"})
    bridge.feed_served.emit()  # the answer re-armed it
    assert bridge.calls == [(SKEW_KEY, "health", ())] * 2


def test_the_controller_lands_the_word_and_keeps_the_silence() -> None:
    """The pair's landing (#1461): a word the daemon answered
    crosses to both surfaces; an answer with no word is the
    probe's silence — nothing crosses, the standing pair keeps;
    a refused ask re-arms silently."""
    pair = VersionPair()
    bridge = StubBridge()
    words: list[str] = []
    pair.skew_landed.connect(words.append)
    pair.retarget(bridge)
    bridge.hub.succeeded.emit(SKEW_KEY, {"version": "0.15.2"})
    assert words == ["0.15.2"]
    bridge.hub.succeeded.emit(SKEW_KEY, None)  # the silence
    bridge.hub.succeeded.emit(SKEW_KEY, {})
    assert words == ["0.15.2"]
    bridge.hub.failed.emit(SKEW_KEY, SimpleNamespace())
    bridge.feed_served.emit()
    assert bridge.calls == [(SKEW_KEY, "health", ())] * 2


def test_the_controller_ignores_the_bridge_s_other_flights() -> None:
    """The bridge's other answers are not the pair's (#1461): a
    key that is not the pair's own crosses on_succeeded and
    on_failed untouched — no landing, no re-read, the controller
    answering only its own flight."""
    pair = VersionPair()
    bridge = StubBridge()
    words: list[str] = []
    pair.skew_landed.connect(words.append)
    pair.retarget(bridge)
    bridge.hub.succeeded.emit("workspaces-list", [{"id": "ws-1"}])
    bridge.hub.failed.emit("workspaces-start", SimpleNamespace())
    assert words == []
    assert len(bridge.calls) == 1  # the retarget's read alone
    bridge.hub.succeeded.emit(SKEW_KEY, {"version": "0.15.2"})
    assert words == ["0.15.2"]


def test_the_controller_follows_the_fresh_bridge_only() -> None:
    """The retarget's rule (#1461): a landed tree's answers land
    and the retired bridge's never — the late health answer of
    a stopped tree reaches no one, the unlock flow's own
    rule."""
    pair = VersionPair()
    old = StubBridge()
    pair.retarget(old)
    fresh = StubBridge()
    pair.retarget(fresh)
    assert fresh.calls == [(SKEW_KEY, "health", ())]
    assert old.calls == [(SKEW_KEY, "health", ())]  # nothing more
    old.hub.succeeded.emit(SKEW_KEY, {"version": "9.9.9"})
    words: list[str] = []
    pair.skew_landed.connect(words.append)
    assert words == []
    fresh.hub.succeeded.emit(SKEW_KEY, {"version": "0.15.2"})
    assert words == ["0.15.2"]


def test_one_workspace_start_through_the_bridge() -> None:
    """The restarter seam (#1461): the start crosses the bridge
    under the update's own key and blocks until the route
    answers — a landed start answers None, a refused one the
    refusal's own text, a stopped bridge its own named word."""
    landed = concurrent.futures.Future()
    landed.set_result({})
    calls: list[tuple] = []

    def answering(key, method, *args):
        calls.append((key, method, args))
        return landed

    assert (
        updatedaemon.start_through(SimpleNamespace(call=answering), "ws-1")
        is None
    )
    assert calls == [(updatedaemon.RESTORE_KEY, "start", ("ws-1",))]

    refused = concurrent.futures.Future()
    refused.set_exception(RuntimeError("the launch refused"))
    bridge = SimpleNamespace(call=lambda key, method, *args: refused)
    assert updatedaemon.start_through(bridge, "ws-2") == "the launch refused"
    stopped = SimpleNamespace(call=lambda key, method, *args: None)
    assert (
        updatedaemon.start_through(stopped, "ws-3")
        == "the GUI's bridge is stopped"
    )


def test_the_ground_requires_the_wheel_and_the_managed_dial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ground gate (#1461): the bundle's own wheel and the
    standing dial the managed VM's own forward — the one daemon
    the bootstrap restarts and the restore starts through. A
    window without a wheel (a pip-installed client), or one
    re-dialed to another daemon or a local socket, holds no
    ground and never offers this VM's update."""
    url = updatedaemon.managed_url()
    assert url.startswith("https://127.0.0.1:")
    monkeypatch.setattr(
        updatedaemon, "bundled_wheel", lambda: "/bundle/wheels/msks.whl"
    )
    monkeypatch.setattr(updatedaemon, "standing_dial", lambda: url)
    assert update_ground() is True
    monkeypatch.setattr(updatedaemon, "bundled_wheel", lambda: None)
    assert update_ground() is False
    monkeypatch.setattr(
        updatedaemon, "bundled_wheel", lambda: "/bundle/wheels/msks.whl"
    )
    monkeypatch.setattr(
        updatedaemon, "standing_dial", lambda: "https://10.0.0.9:9660"
    )
    assert update_ground() is False
    monkeypatch.setattr(updatedaemon, "standing_dial", lambda: "")
    assert update_ground() is False  # a socket dial is not the VM


def test_the_start_wait_clears_the_route_budget() -> None:
    """The wait's own budget (#1461): the start route makes two
    sequential requests, each with the shared 120s read budget,
    and the wait clears past both — the route's own refusal
    lands first, never the wait's own timeout."""
    assert START_TIMEOUT_S > 2 * 120.0


# --- the connection bar's marker -------------------------------------


def test_the_button_carries_the_marker(qt, pin_version) -> None:
    """The connection bar's marker (#1461): a disagreement
    appends the direction's word to the standing name and names
    both words in the tooltip; an agreement returns the plain
    label and tip; a re-host over fresh presets keeps the
    marker the pair left standing."""
    from msks.client.gui.connection import ALIAS, ConnectionPreset
    from msks.client.gui.connectionbar import ConnectionButton

    pin_version("0.16.0")
    button = ConnectionButton()
    button.host([ConnectionPreset("msksd-vm", ALIAS, "u", active=True)])
    assert button.text() == "msksd-vm"
    button.show_skew("0.15.2")
    assert button.text() == "msksd-vm ⚠ update available"
    assert "it runs 0.15.2" in button.toolTip()
    assert "this app 0.16.0" in button.toolTip()
    button.show_skew("0.16.0")  # the pair agrees
    assert button.text() == "msksd-vm"
    assert button.toolTip() == "The daemon this window talks to"
    button.show_skew("0.17.0")  # the daemon is newer
    assert button.text() == "msksd-vm ⚠ the app wants updating"
    button.host(
        [ConnectionPreset("farm", ALIAS, "u", active=True)]
    )  # a re-host keeps the marker
    assert button.text() == "farm ⚠ the app wants updating"


def test_the_markers_word_reads_the_two_directions(pin_version) -> None:
    """The marker's wording (#1461): the app-newer direction
    says an update is available, the daemon-newer direction
    says the app wants updating — the pair's own words, never a
    downgrade offer."""
    assert skew.marker_word(skew.APP_NEWER) == "update available"
    assert skew.marker_word(skew.DAEMON_NEWER) == "the app wants updating"


# --- the Settings page ------------------------------------------------


@pytest.fixture
def page(qt, monkeypatch: pytest.MonkeyPatch, pin_version):
    """The Settings page on a Mac, the app's own version pinned
    and the bundle's wheel in hand — the update action's own
    ground."""
    from msks.client.gui import settingspage

    pin_version("0.16.0")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(settingspage, "update_ground", lambda: True)
    conf = launched(qt)
    held, _fake = controller(qt, conf.doc)
    return settingspage.SettingsPage(held, conf)


def test_the_pair_row_reads_until_the_word_lands(page, pin_version) -> None:
    """The pair row (#1461): the reading line before the first
    health answer, the pair's own line after — both words with
    the direction's words when they disagree, the one word when
    they agree."""
    from msks.client.gui.skew import READING

    assert page.pair.text() == READING
    page.land_pair("0.15.2")
    assert page.pair.text() == (
        "this app runs 0.16.0; the daemon 0.15.2 — update available"
    )
    page.land_pair("0.16.0")
    assert page.pair.text() == "this app and the daemon both run 0.16.0"
    page.land_pair("0.17.0")
    assert page.pair.text() == (
        "this app runs 0.16.0; the daemon 0.17.0 — the app wants updating"
    )


def test_the_update_button_stands_only_for_the_newer_app(
    page, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The button's gate (#1461): hidden until a landed pair
    says this app is the newer side; a daemon newer than the
    app never stands the button — the pair's words name the
    app-update direction, never a downgrade; and no wheel in
    hand leaves the button down even on the newer side."""
    from msks.client.gui import settingspage

    assert page.update_button is not None
    assert page.update_button.isHidden()
    page.land_pair("0.15.2")
    assert not page.update_button.isHidden()
    assert page.update_button.isEnabled()
    page.land_pair("0.16.0")  # agreement
    assert page.update_button.isHidden()
    page.land_pair("0.17.0")  # the daemon is newer: no button
    assert page.update_button.isHidden()
    page.land_pair("0.15.2")
    monkeypatch.setattr(settingspage, "update_ground", lambda: False)
    page.land_pair("0.15.2")  # no ground: the re-land re-reads the gate
    assert page.update_button.isHidden()


def test_no_update_button_elsewhere(qt, monkeypatch, pin_version) -> None:
    """Every other platform's page: the button never seats — the
    update is the macOS app's own action, and a Linux or
    Windows window never shows it. The pair row still stands:
    the version pair is the connection's own fact."""
    from msks.client.gui import settingspage

    monkeypatch.setattr(sys, "platform", "linux")
    pin_version("0.16.0")
    conf = launched(qt)
    held, _fake = controller(qt, conf.doc)
    other = settingspage.SettingsPage(held, conf)
    assert other.update_button is None
    assert not other.pair.isHidden()  # the pair row stands
    other.land_pair("0.15.2")  # the row paints; the button never seats
    assert other.pair.text().endswith("update available")
    other.refresh_listing()  # no ground seated: nothing re-read
    assert other.update_listing is None


def test_the_page_seats_the_update_ground_and_builds_the_flow(
    page,
) -> None:
    """The seated ground (#1461): the flow's running seam reads
    the listing's last answer — the rows that run and the rows
    whose launch the update interrupts — and its restarter
    drives the bridge's start route under the update's own
    key."""
    rows = {
        "ws-1": {"id": "ws-1", "status": "stopped"},
        "ws-2": {"id": "ws-2", "status": "running"},
        "ws-3": {"id": "ws-3", "status": "starting"},
        "ws-4": {"id": "ws-4", "status": "paused"},
    }
    refreshed: list[bool] = []
    listing = SimpleNamespace(
        daemon_rows=rows, refresh=lambda: refreshed.append(True)
    )
    calls: list[tuple] = []

    def call(key, method, *args):
        calls.append((key, method, args))
        future = concurrent.futures.Future()
        future.set_result({})
        return future

    bridge = SimpleNamespace(call=call)
    page.seat_update(listing, bridge)
    flow = page.build_flow()
    assert flow.running() == ["ws-2", "ws-3"]
    assert flow.restarter("ws-2") is None
    assert calls == [("update-restore", "start", ("ws-2",))]
    page.refresh_listing()
    assert refreshed == [True]


def test_the_update_click_opens_the_window_over_the_page(
    page, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The click's reach (#1461): the update window opens over
    the page's window, the flow the seated ground builds, and
    the standing pair's word — and a successful run repaints
    the pair as agreeing (the bootstrap's coherence guard proved
    it) and re-reads the listing; any other outcome leaves the
    pair as it stood."""
    from msks.client.gui import settingspage

    built: list = []
    refreshed: list[bool] = []

    class StubDialog:
        succeeded = False

        def __init__(self, parent, *, flow, theirs) -> None:
            built.append({"parent": parent, "flow": flow, "theirs": theirs})

        def exec(self) -> int:
            return 0

        def deleteLater(self) -> None:
            built.append("released")

    monkeypatch.setattr(settingspage, "UpdateDialog", StubDialog)
    page.land_pair("0.15.2")
    rows = {"ws-2": {"id": "ws-2", "status": "running"}}
    page.seat_update(
        SimpleNamespace(
            daemon_rows=rows, refresh=lambda: refreshed.append(True)
        ),
        SimpleNamespace(call=lambda *a: None),
    )
    page.update_button.click()
    assert built[0]["parent"] is page.window()
    assert built[0]["theirs"] == "0.15.2"
    assert built[0]["flow"].running() == ["ws-2"]
    assert built[1] == "released"
    assert refreshed == []  # nothing landed: no refresh, no repaint
    assert page.pair.text().endswith("update available")

    class Succeeded(StubDialog):
        def __init__(self, parent, *, flow, theirs) -> None:
            super().__init__(parent, flow=flow, theirs=theirs)
            self.succeeded = True

    monkeypatch.setattr(settingspage, "UpdateDialog", Succeeded)
    page.update_button.click()
    assert page.pair.text() == "this app and the daemon both run 0.16.0"
    assert page.update_button.isHidden()
    assert refreshed == [True]


def test_the_landing_wires_the_pair_to_both_surfaces(qt, pin_version) -> None:
    """The tree's wiring (#1461): the controller follows the
    fresh bridge, its word landing the connection bar's marker
    and the Settings page's pair row — the surfaces the issue
    names, one signal driving both."""
    from msks.client.gui import app as gui_app

    pin_version("0.16.0")
    bridge = StubBridge()
    words: list[str] = []
    marks: list[str] = []

    class StubPair:
        def retarget(self, fresh) -> None:
            words.append("retargeted")

        skew_landed = SimpleNamespace(connect=lambda slot: slots.append(slot))

    slots: list = []

    class StubPage:
        def land_pair(self, theirs: str) -> None:
            words.append(theirs)

        def seat_update(self, listing, fresh) -> None:
            words.append("seated")

    listing = SimpleNamespace(
        host_presets=lambda rows: None,
        connection_picked=SimpleNamespace(connect=lambda fn: None),
        connection=SimpleNamespace(show_skew=marks.append),
    )
    shell = SimpleNamespace(
        listing=listing,
        hub=object(),
        detail=SimpleNamespace(
            chrome_hidden=SimpleNamespace(connect=lambda fn: None)
        ),
    )
    tabs = SimpleNamespace(set_bar_hidden=lambda hidden: None)
    unlock = SimpleNamespace(retarget=lambda *a: None)
    pair = StubPair()
    gui_app.wire_tree(
        shell,
        tabs,
        None,
        bridge,
        SimpleNamespace(presets=lambda: []),
        lambda *a: None,
        unlock,
        {"pair": pair, "settings": StubPage()},
    )
    assert words == ["retargeted", "seated"]
    for slot in slots:
        slot("0.15.2")
    assert marks == ["0.15.2"]  # the marker's connection painted
    assert words == ["retargeted", "seated", "0.15.2"]
    # A tree without a settings page wires the marker alone: one
    # more connection, the page's own wiring being the page's
    # presence.
    wired = len(slots)
    gui_app.wire_tree(
        shell,
        tabs,
        None,
        StubBridge(),
        SimpleNamespace(presets=lambda: []),
        lambda *a: None,
        unlock,
        {"pair": pair},
    )
    assert words == ["retargeted", "seated", "0.15.2", "retargeted"]
    assert len(slots) == wired + 1  # the marker's connection alone
    slots[-1]("0.15.2")
    assert marks == ["0.15.2", "0.15.2"]
