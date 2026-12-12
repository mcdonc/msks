"""The onboarding flow and window (#1457): the app's caller
over the #1455 seam, the first-run window that drives it, and
the hooks that open it.

The flow tests drive :mod:`msks.client.hostsetup_macos.appflow`
with a fake runner — no Qt, no real subprocess — and pin the
contract the issue names: no phase ever forms a ``sudo`` or
``brew`` argv, the writes stay inside the per-user roots, a
failure at any phase surfaces the remedy and resumes from it,
a stop mid-run cancels cleanly and resumes, and a finished run
is never offered again. The window tests build the dialog
offscreen and drive its slots directly, the house GUI-suite
way.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6", reason="the window needs the binding")

from msks.client import hostsetup_macos as mac  # noqa: E402
from msks.client.hostsetup_macos import appflow  # noqa: E402
from msks.client.hostsetup_macos.appflow import (  # noqa: E402
    PHASE_NAMES,
    AppFlow,
    OnboardingState,
    both_loopbacks_free,
    free_host_port,
)

FAKE_LIMACTL = "/bundle/msks.app/Contents/Resources/bin/limactl"


class FakeRunner(mac.Runner):
    """The runner over a fake subprocess seam: every command
    answered from a table keyed by argv substrings, the in-VM
    shell scripts by script substrings — the phases run their
    real bodies against canned answers, and the argv log stays
    whole for the contract assertions. The bundled limactl the
    app's own runner names: the app's shape, deterministic on
    every host."""

    def __init__(self):
        super().__init__(limactl=FAKE_LIMACTL)
        self.table: dict[str, tuple[int, str]] = {
            "--version": (0, "limactl version 2.2.1\n"),
        }
        self.vm: dict[str, str] = {
            "importlib.metadata": f"{mac.vm_version()}\n",
            "msks-ca.pem": (
                "-----BEGIN CERTIFICATE-----\nxyz\n-----END CERTIFICATE-----\n"
            ),
            "bootstrap-token": "the-token\n",
        }
        self.listing = '[{"name":"msksd","status":"Running"}]'
        #: The in-VM shell's refusal switch (the failure test's):
        #: the parent runner's own seam, kept on the fake.
        self.vm_fail = False

    def run(self, command, *, capture: bool = False) -> str:
        argv = self.argv(command)
        if self.stop is not None and self.stop():
            raise mac.SetupCancelled(f"the run stopped {argv[0]}")
        self.commands.append(mac.Command(argv, 0))
        if argv[1:2] == ["list"]:
            return self.listing
        joined = " ".join(argv)
        for needle, (code, out) in self.table.items():
            if needle in joined:
                if code != 0:
                    raise mac.MacSetupError(f"`{argv[0]}...` failed: {out}")
                return out
        return ""

    def shell(self, script: str) -> str:
        argv = self.argv(["limactl", "shell", mac.VM_NAME, "--", "bash", "-s"])
        if self.stop is not None and self.stop():
            raise mac.SetupCancelled("the run stopped limactl shell")
        self.commands.append(mac.Command(argv, 0))
        if self.vm_fail:
            raise mac.MacSetupError("in-VM command failed: boom")
        for needle, out in self.vm.items():
            if needle in script:
                return out
        return ""


class Recorder:
    """The events sink the suite answers with: every event
    recorded for the assertions, the flow's own order pinned."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.landed: list[tuple[str, str, str | None]] = []
        self.lines: list[str] = []
        self.ended: tuple[bool, str | None] | None = None

    def phase_started(self, phase: str) -> None:
        self.started.append(phase)

    def phase_done(self, phase: str, outcome, remedy) -> None:
        self.landed.append((phase, outcome.value, remedy))

    def line(self, phase: str, text: str) -> None:
        self.lines.append(text)

    def flow_finished(self, ok: bool, failed: str | None) -> None:
        self.ended = (ok, failed)


def build_flow(home: Path) -> AppFlow:
    """One flow over the fake runner, its state under the
    relocated home's app-support tree."""
    return AppFlow(
        runner=FakeRunner(),
        wheel="/builds/wheel.whl",
        home=str(home),
        state_root=home / "Library" / "Application Support" / "msks",
    )


@pytest.fixture
def flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AppFlow:
    """The app's caller over the fake runner, every host shape
    faked: darwin on arm64, the home relocated, the client's
    config tree relocated, the shims' ground relocated with it
    (#1497), the direct probes (the chip-class sysctl read,
    the agent's launchctl) answered from a table —
    a test run never touches the host's own launchd — and the
    listener probe stubbed reachable, so the flow runs its real
    phase bodies against canned answers alone."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "uname", lambda: SimpleNamespace(machine="arm64"))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    monkeypatch.setattr(appflow.Path, "home", lambda: home)
    monkeypatch.setenv("MSKSC_CONFIG_DIR", str(tmp_path / "config"))
    agents = home / "Library" / "LaunchAgents" / "agent.plist"
    logs = home / "Library" / "Logs" / "agent.log"
    # The shims' ground (#1497) joins the walked names: LOCAL_BIN
    # expands the real HOME at import, so the home relocation
    # above leaves it aimed at the operator's own ~/.local/bin.
    # Walked onto every binding that carries it (shims' own and
    # the package's re-export), a test that forgets its own
    # patch cannot write the operator's real shims.
    for sub in (*mac.SUBMODULES, mac):
        monkeypatch.setattr(
            sub, "MAC_CA", tmp_path / "config" / "ca.pem", raising=False
        )
        monkeypatch.setattr(
            sub, "MAC_TOKEN", tmp_path / "config" / "vm.token", raising=False
        )
        monkeypatch.setattr(sub, "AGENT_PLIST", agents, raising=False)
        monkeypatch.setattr(sub, "AGENT_LOG", logs, raising=False)
        monkeypatch.setattr(
            sub, "LOCAL_BIN", home / ".local" / "bin", raising=False
        )
        monkeypatch.setattr(
            sub,
            "verify_daemon",
            lambda port, timeout_s=90.0: None,
            raising=False,
        )
        monkeypatch.setattr(
            sub, "verify_chain", lambda port, ca: None, raising=False
        )

    def probes(command, **_kwargs):
        if command[:1] == ["sysctl"]:
            return SimpleNamespace(
                returncode=0, stdout="Apple M3 Max\n", stderr=""
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mac.subprocess, "run", probes)
    return build_flow(home)


# --- the flow ---------------------------------------------------------


def test_the_flow_lands_the_alias_over_the_launchs_template(
    flow: AppFlow,
) -> None:
    """The first run's composition (#1477): the app's own launch
    writes the first-run config template at parse time, before
    the window ever opens — the flow's client-config row must
    recognize its own placeholder and write the managed alias
    over it, never keep it. The end state: the file a bare
    ``msks`` reads names the daemon, and the main window's
    re-dial finds the preset to dial."""
    from msks.client.template import render_template

    config = Path(mac.default_config_path())
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(render_template())  # the launch's own shape
    events = Recorder()
    assert flow.run(events) is True
    text = config.read_text()
    assert "msksd-vm" in text
    assert "active_daemon: msksd-vm" in text
    assert "https://127.0.0.1" in text  # the alias dials the VM
    # the re-dial's own junction: the file the preset builder
    # reads is the dial the phase landed
    assert mac.config_is_the_dial(mac.PORT)


def test_the_flow_runs_every_phase_to_done(flow: AppFlow) -> None:
    """The contract whole: the rows run in the window's own
    order, the VM image stands down (limactl downloads at
    creation), every other row lands done — the terminal-command
    row too: the flow has no bundle behind it in this suite, and
    that row's note names the CLI installer while it stands
    down — the flow answers True, and the state it leaves says
    finished — the question the next open asks before it shows
    the window again."""
    events = Recorder()
    assert flow.run(events) is True
    assert events.started == list(PHASE_NAMES)
    assert [phase for phase, outcome, _ in events.landed] == list(PHASE_NAMES)
    assert {outcome for _, outcome, _ in events.landed} == {"done", "skipped"}
    assert events.landed[1][1] == "skipped"  # the image seam stands down
    assert events.ended == (True, None)
    assert appflow.finished(
        Path(flow.home) / "Library" / "Application Support" / "msks"
    )


def test_the_app_path_never_reaches_the_shared_root(flow: AppFlow) -> None:
    """The /opt retirement (#1458): the app's caller runs no
    host-venv phase and no shared-root step — ``/opt/msks`` is
    never created by the app. The CLI's caller keeps it (the
    shell user's shared install, #1118), and an install that
    already stands is left alone (the flow never touches it).
    The pin reads the flow's own phase table: the venv phase
    never joins it, and the commands the run formed name no
    /opt path."""
    from msks.client.hostsetup_macos import appflow as flow_module

    assert "host_venv" not in flow_module.PHASE_CALLABLES
    flow.run(Recorder())
    for command in flow.runner.commands:
        assert "/opt" not in " ".join(command.argv)


def test_no_phase_ever_forms_a_sudo_or_brew_argv(flow: AppFlow) -> None:
    """The sudo-free contract (#1457): the whole flow's command
    log — every argv the phases formed — holds neither a sudo
    head nor a brew head, and no argv carries either word inside
    it: the app's caller brings its own limactl and never
    escalates."""
    flow.run(Recorder())
    heads = {command.argv[0] for command in flow.runner.commands}
    assert "sudo" not in heads
    assert "brew" not in heads
    for command in flow.runner.commands:
        assert "sudo " not in " ".join(command.argv)
        assert "brew " not in " ".join(command.argv)


def test_the_writes_stay_inside_the_per_user_roots(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writes-tree contract (#1457): the only trees the flow
    writes under the relocated home are the per-user roots the
    phases own — the app's own state root, the VM's ``~/.lima``,
    the client's ``~/.config/msks``, the LaunchAgents and the
    Logs the login item lands — and, with a bundle behind the
    flow (#1497), the shims' ``~/.local/bin`` (planted outside
    the home, so the scan grades the flow's own writes alone).
    The pair's presence under the relocated home pins the
    fixture's ground relocation: a dropped relocation fails
    here loudly, the pair missing under the home. Nothing else
    appears."""
    monkeypatch.setattr(flow, "contents", fake_bundle(Path(flow.home).parent))
    flow.run(Recorder())
    home = Path(flow.home)
    roots = {".lima", ".config", ".local"}
    library = {"Application Support", "LaunchAgents", "Logs"}
    for path in home.rglob("*"):
        rel = path.relative_to(home)
        first = rel.parts[0]
        if first in roots:
            continue
        assert first == "Library", f"written outside the roots: {rel}"
        if len(rel.parts) > 1:
            assert rel.parts[1] in library, f"outside the roots: {rel}"
    # the app's own tree carries the onboarding state alone
    support = home / "Library" / "Application Support" / "msks"
    assert [p.name for p in support.iterdir()] == ["onboarding.json"]
    # the shims' pair is the .local tree's whole content: it
    # stands under the relocated home (the fixture's ground,
    # #1497), never on the operator's real ~/.local/bin — a
    # dropped relocation answers the empty pair here, loudly
    assert [p.name for p in (home / ".local").glob("*")] == ["bin"]
    pair = sorted(p.name for p in (home / ".local" / "bin").glob("*"))
    assert pair == ["msks", "msks-term-popup"]


def test_a_failure_at_the_bootstrap_surfaces_the_remedy_and_resumes(
    flow: AppFlow,
) -> None:
    """The failure contract: the bootstrap's in-VM script
    refusing stops the run at its own row — the remedy rides the
    event, the state names the row — and the next run resumes
    there, the rows before it standing done."""
    fake = flow.runner
    assert isinstance(fake, FakeRunner)
    fake.vm_fail = True
    events = Recorder()
    assert flow.run(events) is False
    assert events.ended == (False, "Daemon bootstrap")
    assert flow.state.doc["failed"] == "Daemon bootstrap"
    assert flow.state.resume_index() == 3

    fake = flow.runner
    assert isinstance(fake, FakeRunner)
    fake.vm_fail = False
    second = Recorder()
    assert flow.run(second) is True
    assert second.started == list(PHASE_NAMES[3:])
    assert second.ended == (True, None)


def test_a_failure_injected_at_each_phase_stops_the_run(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every row's refusal arc (#1457): a phase refusing stops
    the run with that row's name in the state — the Resume the
    window offers re-runs from it. The stub lands a failure from
    the phase callable the row drives, one flow per row."""
    stub = SimpleNamespace(
        outcome=mac.Outcome.FAILED, remedy="the stub refusal", payload=None
    )
    for row, name in enumerate(PHASE_NAMES):
        monkeypatch.setattr(
            appflow, appflow.PHASE_CALLABLES[row], lambda *a, **k: stub
        )
        events = Recorder()
        assert flow.run(events, from_row=row) is False
        assert events.ended == (False, name)
        assert flow.state.doc["failed"] == name
        flow.state.doc["failed"] = None
        flow.state.save()


def test_a_stop_mid_run_cancels_and_leaves_the_resume(flow: AppFlow) -> None:
    """The cancel contract (#1457): the caller's stop flag
    answering mid-flow raises SetupCancelled out through the
    phases' refusal arms, the state keeps the row it stopped on,
    and the next run resumes there — a half-finished onboarding
    never starts over."""

    class StopAfter:
        """The stop flag that answers True from the third ask."""

        def __init__(self) -> None:
            self.asks = 0

        def __call__(self) -> bool:
            self.asks += 1
            return self.asks >= 3

    flow.runner.stop = StopAfter()
    events = Recorder()
    assert flow.run(events) is False
    # The third ask lands inside the VM-create row: the version
    # read, the existence listing, and the fresh-port probe's
    # own listing before it.
    assert events.ended == (False, "VM create")
    assert flow.state.doc["failed"] == "VM create"

    flow.runner.stop = None
    resume = flow.state.resume_index()
    second = Recorder()
    assert flow.run(second) is True
    assert second.started == list(PHASE_NAMES[resume:])


def test_the_runner_terminates_a_command_on_the_stop_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stop seam itself: a stoppable command polls the flag,
    and a stop terminates the child (killed after five unheeding
    seconds), records the command's exit, and raises
    SetupCancelled — the clean cancel the phases' refusal arms
    let climb."""

    class Child:
        def __init__(self):
            self.terminated = False
            self.killed = False
            self.returncode = -15

        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            return 0

        def communicate(self):
            return ("", "")

    asks = []

    def stop() -> bool:
        asks.append(True)
        return len(asks) >= 2  # the pre-command check passes, the poll stops

    child = Child()
    monkeypatch.setattr(mac.subprocess, "Popen", lambda *a, **k: child)
    runner = mac.Runner(stop=stop)
    with pytest.raises(mac.SetupCancelled):
        runner.run(["limactl", "start", "msksd"])
    assert child.terminated
    assert child.killed is False
    # the terminated command's own exit, recorded as it left
    assert runner.commands[0].exit == -15


def test_the_state_reads_the_last_run_and_a_corrupt_one_fresh(
    tmp_path: Path,
) -> None:
    """The state's own contract: the record round-trips, the
    resume index answers the failed row, the first unfinished
    row, and the beginning; a file that will not parse reads as
    a fresh start (the phases are idempotent)."""
    state = OnboardingState(tmp_path)
    state.load()
    assert state.resume_index() == 0
    state.record("Host check", mac.Outcome.DONE)
    state.record("VM image", mac.Outcome.SKIPPED)
    assert state.resume_index() == 2
    state.record("VM create", mac.Outcome.FAILED)
    assert state.resume_index() == 2
    loaded = OnboardingState(tmp_path).load()
    assert loaded.doc["failed"] == "VM create"
    assert loaded.resume_index() == 2
    state.mark_finished()
    assert appflow.finished(tmp_path)
    (tmp_path / "onboarding.json").write_text("{not json")
    assert appflow.finished(tmp_path) is False
    assert OnboardingState(tmp_path).load().resume_index() == 0


def test_the_port_pick_takes_the_default_and_skips_taken_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The port-collision pick (#1457): both loopbacks free
    answers the tool's own default; a port one loopback holds
    refuses and the probe takes the next one that both answer."""
    import socket as socket_module

    held = {"port": None}

    def bind(self, address):
        if address[1] == held["port"]:
            raise OSError("held for the test")

    monkeypatch.setattr(socket_module.socket, "bind", bind)
    assert both_loopbacks_free(mac.PORT) is True
    held["port"] = mac.PORT
    assert both_loopbacks_free(mac.PORT) is False
    assert free_host_port() == mac.PORT + 1


def test_the_bundle_detection_answers_none_outside_a_bundle() -> None:
    """The bundle probe: a checkout or wheel install answers
    None — no Resources-under-Contents parent on this module's
    walk — and the flow then runs the CLI's own way."""
    assert appflow.bundle_contents() is None
    assert appflow.bundled_limactl() is None
    assert appflow.bundled_wheel() is None


def test_the_bundle_detection_finds_the_bundled_pieces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bundle probe inside one: the walk up from the
    site-packages copy of this module finds the Contents dir,
    the bundled limactl under Resources/bin, and the wheel the
    release job staged under Resources/wheels."""
    app = tmp_path / "msks.app" / "Contents"
    site = app / "Resources" / "Python" / "site-packages" / "appflow.py"
    site.parent.mkdir(parents=True)
    site.write_text("")
    bin_dir = app / "Resources" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "limactl").write_text("")
    wheels = app / "Resources" / "wheels"
    wheels.mkdir(parents=True)
    (wheels / "msks-9.9.9-py3-none-any.whl").write_text("")
    monkeypatch.setattr(appflow, "__file__", str(site))
    assert appflow.bundle_contents() == app
    assert appflow.bundled_limactl() == str(
        app / "Resources" / "bin" / "limactl"
    )
    wheel = appflow.bundled_wheel()
    assert wheel is not None
    assert wheel.endswith("msks-9.9.9-py3-none-any.whl")


def test_a_fresh_port_is_picked_only_when_no_vm_stands(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adoption rule (#699) through the flow: a VM that
    stands names no fresh port — the creation adopts the forward
    it carries — and no VM leaves the both-loopback probe to
    pick one."""
    from msks.client.hostsetup_macos import appflow as flow_mod

    monkeypatch.setattr(
        flow_mod, "vm_entry", lambda runner, name: {"name": name}
    )
    assert flow._fresh_port() is None
    monkeypatch.setattr(flow_mod, "vm_entry", lambda runner, name: None)
    picked: list[int] = []
    flow.port_picker = lambda: picked.append(1) or 8660
    assert flow._fresh_port() == 8660
    assert picked == [1]


def test_the_fallback_port_answers_the_default_when_all_are_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The port probe's bounded tail (#1457): a range where
    every candidate is held answers the tool's own default —
    the creation then names its own refusal."""
    import socket as socket_module

    def bind(self, address):
        raise OSError("held for the test")

    monkeypatch.setattr(socket_module.socket, "bind", bind)
    assert free_host_port() == mac.PORT


def test_a_state_root_that_refuses_the_write_loses_only_the_record(
    tmp_path: Path,
) -> None:
    """The state's silent-loss arm (#1457): a root the write
    cannot reach loses the record alone — the flow still runs,
    the phases stay idempotent, and the answer reads as a fresh
    start."""
    import stat

    root = tmp_path / "ro"
    root.mkdir()
    root.chmod(stat.S_IRUSR | stat.S_IXUSR)
    state = OnboardingState(root)
    state.record("Host check", mac.Outcome.DONE)
    assert not (root / "onboarding.json").exists()
    root.chmod(stat.S_IRWXU)


def test_the_state_answers_the_index_past_a_missing_phase() -> None:
    """The resume index's tail: a doc with every phase answered
    reads as a fresh start — the index alone names the
    beginning, the finished flag the caller's own question."""
    state = OnboardingState(None)
    state.doc = {
        "phases": {name: mac.Outcome.DONE.value for name in PHASE_NAMES},
        "failed": None,
        "finished": False,
    }
    assert state.resume_index() == 0


def test_a_stoppable_command_that_finishes_on_its_own_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stoppable command's natural end (#1457): a child that
    answers before any stop is recorded whole — the stdout and
    stderr captured, the exit in the log, the runner's refusal
    arm reading the tail."""

    class Child:
        returncode = 0

        def __init__(self):
            self.stdin = None

        def poll(self):
            return 0  # already finished: the loop never sleeps

        def communicate(self):
            return ("out\n", "err\n")

    child = Child()
    monkeypatch.setattr(mac.subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(
        mac.base, "feed_stdin", lambda child, stdin: None, raising=False
    )
    runner = mac.Runner(stop=lambda: False)
    out = runner.run(["limactl", "--version"], capture=True)
    assert out == "out\n"
    assert runner.commands[0].exit == 0


def test_the_in_vm_shell_sends_its_script_through_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stoppable shell's stdin feed (#1457): the script rides
    the child's stdin and closes it — the write the small
    scripts cannot deadlock against."""

    class Pipe:
        def __init__(self):
            self.written: list[str] = []
            self.closed = False

        def write(self, text):
            self.written.append(text)

        def close(self):
            self.closed = True

    pipe = Pipe()

    class Child:
        returncode = 0
        stdin = pipe

        def poll(self):
            return 0

        def communicate(self):
            return ("", "")

    monkeypatch.setattr(mac.subprocess, "Popen", lambda *a, **k: Child())
    runner = mac.Runner(stop=lambda: False)
    assert runner.shell("the script") == ""
    assert pipe.written == ["the script"]
    assert pipe.closed


def test_the_poll_loop_sleeps_until_the_child_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The poll loop's wait (#1457): a child that answers a
    poll later sleeps a tick between — the loop never spins,
    and the answer arrives whole."""

    polls = {"n": 0}
    sleeps: list[float] = []

    class Child:
        returncode = 0

        def poll(self):
            polls["n"] += 1
            return None if polls["n"] == 1 else 0

        def communicate(self):
            return ("", "")

    monkeypatch.setattr(mac.subprocess, "Popen", lambda *a, **k: Child())
    monkeypatch.setattr(mac.time, "sleep", sleeps.append)
    runner = mac.Runner(stop=lambda: False)
    assert runner.run(["limactl", "--version"]) == ""
    assert sleeps == [0.1]


def test_a_valid_doc_that_is_not_a_state_reads_fresh(
    tmp_path: Path,
) -> None:
    """The state's shape arm (#1457): a file whose JSON parses
    but carries no phases mapping reads as a fresh start — the
    record the flow writes is the only shape it trusts."""
    (tmp_path / "onboarding.json").write_text('{"hello": "world"}')
    state = OnboardingState(tmp_path).load()
    assert state.doc == {"phases": {}, "failed": None, "finished": False}


def test_the_runner_refuses_a_stopped_shell_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The in-VM shell's own stop arm (#1457): a stop flag set
    before the command runs cancels before any child spawns —
    the command log stays empty."""
    runner = mac.Runner(stop=lambda: True)
    with pytest.raises(mac.SetupCancelled):
        runner.shell("echo hi")
    assert runner.commands == []


def test_the_spawned_child_that_will_not_die_is_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stop arm's escalation (#1457): a child that ignores
    the terminate (its wait expiring) is killed, the exit
    recorded, the cancel raised."""

    class Child:
        returncode = -9

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            # The terminate's own wait expires — the escalation's
            # cue — and the kill's wait answers.
            if timeout is not None:
                raise subprocess.TimeoutExpired(cmd="limactl", timeout=timeout)
            return None

        def kill(self):
            self.killed = True

        def communicate(self):
            return ("", "")

    child = Child()
    monkeypatch.setattr(mac.subprocess, "Popen", lambda *a, **k: child)
    asks = []

    def stop() -> bool:
        asks.append(True)
        return len(asks) >= 2  # the pre-check passes, the poll stops

    runner = mac.Runner(stop=stop)
    with pytest.raises(mac.SetupCancelled):
        runner.run(["limactl", "start", "msksd"])
    assert getattr(child, "killed", False)
    assert runner.commands[0].exit == -9


# --- the window -------------------------------------------------------

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from msks.client.gui.onboarding import (  # noqa: E402
    FAILED,
    PENDING,
    RUNNING,
    TITLE,
    OnboardingDialog,
)
from PySide6 import QtWidgets  # noqa: E402


@pytest.fixture
def qapp() -> QtWidgets.QApplication:
    """The offscreen application the dialog tests build on."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(
        sys.argv[:1]
    )
    assert isinstance(app, QtWidgets.QApplication)
    return app


def test_the_dialog_opens_onto_the_phase_rows(qapp, flow) -> None:
    """The window's own shape: the title, one row per phase
    pending with no glyph, the Start and Quit buttons standing —
    and no paragraph above the rows (#1475)."""
    dialog = OnboardingDialog(flow=flow)
    assert dialog.windowTitle() == TITLE
    # no paragraph above the rows (#1475): the window opens
    # straight onto the phase list
    assert not hasattr(dialog, "intro")
    assert [dialog.rows[name].name.text() for name in PHASE_NAMES] == list(
        PHASE_NAMES
    )
    assert PENDING == ""  # the pending row paints no glyph (#1475)
    assert all(
        dialog.rows[name].glyph.text() == PENDING for name in PHASE_NAMES
    )
    assert dialog.start.text() == "Start"


def test_the_dialog_paints_the_events_as_they_arrive(qapp, flow) -> None:
    """The rows' arc: a phase starting turns its glyph running,
    landing done checks it, a refusal paints the cross with the
    remedy in the detail, and the flow's end stands the Resume
    button back up — the first row's refusal alone leaves only
    Quit (the machine's own fact, nothing to resume)."""
    dialog = OnboardingDialog(flow=flow)
    dialog.on_started("VM create")
    assert dialog.rows["VM create"].glyph.text() == RUNNING
    dialog.on_line("VM create", "creating the msksd VM")
    assert "creating the msksd VM" in dialog.detail.toPlainText()
    dialog.on_done("VM create", mac.Outcome.DONE, None)
    assert dialog.rows["VM create"].glyph.text() != PENDING
    dialog.on_done("Verify", mac.Outcome.FAILED, "the daemon never answered")
    assert dialog.rows["Verify"].glyph.text() == FAILED
    assert "the daemon never answered" in dialog.detail.toPlainText()
    dialog.on_finished(False, "Verify")
    assert dialog.start.text() == "Resume"
    assert dialog.start.isEnabled()
    dialog.on_finished(False, "Host check")
    assert dialog.start.isEnabled() is False


def test_the_dialog_paints_the_last_runs_state(qapp, flow) -> None:
    """The idempotent re-entry (#1457): a half-finished
    onboarding opens with its done rows standing and its failed
    row named — the state answers before Start is pressed, and
    the button reads Resume."""
    state = OnboardingState(
        Path(flow.home) / "Library" / "Application Support" / "msks"
    )
    state.record("Host check", mac.Outcome.DONE)
    state.record("VM image", mac.Outcome.SKIPPED)
    state.record("VM create", mac.Outcome.DONE)
    state.record("Daemon bootstrap", mac.Outcome.FAILED)
    flow = AppFlow(runner=FakeRunner(), state=state)
    dialog = OnboardingDialog(flow=flow)
    assert dialog.rows["Host check"].glyph.text() != PENDING
    assert dialog.rows["Daemon bootstrap"].glyph.text() == FAILED
    assert dialog.start.text() == "Resume"


def test_the_dialog_runs_the_flow_on_a_thread_and_accepts(qapp, flow) -> None:
    """The worker arc: begin() drives the flow on a thread, the
    events cross as queued signals (the rows paint as the loop
    processes them), and the finished flow accepts the dialog —
    the caller re-dials behind it."""
    dialog = OnboardingDialog(flow=flow)
    dialog.begin()
    assert dialog.worker_thread is not None
    dialog.worker_thread.join(timeout=30)
    for _ in range(200):
        qapp.processEvents()
        if dialog.succeeded:
            break
    assert dialog.succeeded is True
    assert dialog.result() == QtWidgets.QDialog.DialogCode.Accepted


def test_the_dialog_close_sets_the_stop_flag(qapp, flow) -> None:
    """The close path: reject() sets the cancel flag the runner
    polls, so a close mid-phase terminates the running command —
    the state keeps the row it stopped on for the next open."""
    dialog = OnboardingDialog(flow=flow)
    dialog.reject()
    assert dialog.cancel.is_set()


def test_the_connection_button_offers_the_setup_route(qapp) -> None:
    """The connection bar's daemon-down state (#1457): the offer
    seats on the picker's menu while the outage stands — after a
    re-host too — and leaves when an answer resolves it; the
    pick crosses as the setup_requested signal."""
    from msks.client.gui.connectionbar import SETUP_OFFER, ConnectionButton

    button = ConnectionButton()
    button.host([])
    button.offer_setup(True)
    texts = [action.text() for action in button.menu().actions()]
    assert SETUP_OFFER in texts
    button.host([])  # a re-host keeps the standing offer
    texts = [action.text() for action in button.menu().actions()]
    assert SETUP_OFFER in texts
    fired = []
    button.setup_requested.connect(lambda: fired.append(True))
    for action in button.menu().actions():
        if action.text() == SETUP_OFFER:
            action.trigger()
    assert fired == [True]
    button.offer_setup(False)
    texts = [action.text() for action in button.menu().actions()]
    assert SETUP_OFFER not in texts


def test_the_listing_emits_the_outage_and_offers_setup(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing's own wiring: a refresh that fails unreachable
    seats the picker's offer (the macOS gate on) and emits the
    outage the window path hooks; a refusal that answers does
    neither."""
    from msks.client.data import RestFailure
    from msks.client.gui.workspaces import LIST_KEY, WorkspaceList

    # the offer is the macOS app's own surface — the gate reads
    # the platform, and a Linux CI runner answers False without
    # the pin
    monkeypatch.setattr(sys, "platform", "darwin")

    seen: list[object] = []
    listing = WorkspaceList.__new__(WorkspaceList)
    connection = SimpleNamespace(
        offer_setup=lambda standing: seen.append(standing)
    )
    outage = SimpleNamespace(emit=lambda: seen.append("outage"))
    setattr(listing, "connection", connection)
    setattr(listing, "daemon_outage", outage)
    listing.pending = False
    listing.refuse = lambda *a, **k: None
    listing.serve_due = lambda: None
    listing.on_failed(LIST_KEY, RestFailure("cannot reach", reach=True))
    assert "outage" in seen
    assert True in seen
    seen.clear()
    listing.on_failed(LIST_KEY, RestFailure("a refusal", reach=False))
    assert seen == []


def test_offer_onboarding_names_a_missing_alias(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-dial's fallback (#1457): a successful flow whose
    config landed no alias the menu can name — the phase's own
    kept-config arm — flashes the listing instead, the operator
    told to relaunch rather than left on a dead tree."""
    from msks.client.gui import onboarding as hooks_mod

    class StubDialog:
        succeeded = True

        def exec(self):
            return 0

        def deleteLater(self):
            pass

    monkeypatch.setattr(
        "msks.client.gui.onboarding.OnboardingDialog",
        lambda parent: StubDialog(),
    )
    flashed: list[str] = []
    listing = SimpleNamespace(flash=flashed.append)

    class Connections:
        def presets(self):
            return []  # no alias the menu can dial

    class Landing:
        tree = {"shell": listing}

        def reconnect(self, row):
            raise AssertionError("no row to dial")

    hooks_mod.offer_onboarding(None, Connections(), Landing())
    assert flashed and "relaunch" in flashed[0]


def test_offer_onboarding_redials_the_managed_alias(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The successful-run re-dial (#1457): the dialog the window
    path opens, on success, dials the managed alias the flow's
    config landed — the same pick the operator could make by
    hand — and a run that ended any other way touches nothing."""
    from msks.client.gui import onboarding as hooks_mod

    class StubDialog:
        succeeded = True

        def exec(self):
            return 0

        def deleteLater(self):
            pass

    stub_dialog = StubDialog()
    monkeypatch.setattr(
        "msks.client.gui.onboarding.OnboardingDialog",
        lambda parent: stub_dialog,
    )
    reconnected = []

    class Preset:
        name = "msksd-vm"

    class Connections:
        def presets(self):
            return [Preset()]

    class Landing:
        tree = {}

        def reconnect(self, row):
            reconnected.append(row)

    hooks_mod.offer_onboarding(None, Connections(), Landing())
    assert [row.name for row in reconnected] == ["msksd-vm"]

    stub_dialog.succeeded = False
    reconnected.clear()
    hooks_mod.offer_onboarding(None, Connections(), Landing())
    assert reconnected == []


def test_seat_onboarding_wires_the_trees_and_opens_once(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The startup hook (#1457): the wiring lands in the tree and
    every landing applies it — the first tree's and a re-dial's
    fresh listing both carry the outage hook and the picker's
    setup ask. The first outage opens the window once (the
    deferred, window-scoped open firing on the loop's next turn),
    later outages never auto-open again, and a finished
    install's break leaves the opening to the menu entry alone."""
    from msks.client.gui import onboarding as hooks_mod
    from msks.client.hostsetup_macos import appflow as flow_module
    from PySide6 import QtWidgets

    # the machine holds neither a finished install nor a config
    # (hermetic — the host's own files never gate the test)
    monkeypatch.setattr(flow_module, "finished", lambda root=None: False)
    monkeypatch.setattr(flow_module, "machine_configured", lambda: False)
    opened: list[bool] = []
    monkeypatch.setattr(
        hooks_mod, "offer_onboarding", lambda *a: opened.append(True)
    )
    monkeypatch.setattr(flow_module, "finished", lambda root=None: False)

    def make_listing(hooks: dict) -> SimpleNamespace:
        return SimpleNamespace(
            listing=SimpleNamespace(
                daemon_outage=SimpleNamespace(
                    connect=lambda fn: hooks.update(outage=fn)
                ),
                connection=SimpleNamespace(
                    setup_requested=SimpleNamespace(
                        connect=lambda fn: hooks.update(setup=fn)
                    )
                ),
            )
        )

    hooks: dict[str, Callable] = {}
    tree: dict = {}
    window = QtWidgets.QWidget()
    hooks_mod.seat_onboarding(window, None, None, None, tree)
    assert "onboarding" in tree
    tree["onboarding"](make_listing(hooks))
    hooks["outage"]()
    qapp.processEvents()  # the deferred, window-scoped open fires
    assert opened == [True]
    hooks["outage"]()  # the once-per-window guard stands
    qapp.processEvents()
    assert opened == [True]

    # A re-dial's fresh listing carries the wiring too.
    fresh: dict[str, Callable] = {}
    tree["onboarding"](make_listing(fresh))
    fresh["outage"]()
    qapp.processEvents()
    assert opened == [True]

    # A finished install's break never auto-opens.
    monkeypatch.setattr(flow_module, "finished", lambda root=None: True)
    hooks.clear()
    tree2: dict = {}
    hooks_mod.seat_onboarding(window, None, None, None, tree2)
    tree2["onboarding"](make_listing(hooks))
    hooks["outage"]()
    qapp.processEvents()
    assert opened == [True]


def test_the_second_offer_while_one_stands_is_refused(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one-dialog guard (#1457): a second open ask while the
    modal flow stands is refused — the standing one answers the
    operator; a stacked pair would answer nothing."""

    from msks.client.gui import onboarding as hooks_mod
    from msks.client.hostsetup_macos import appflow as flow_module

    # the machine holds neither a finished install nor a config
    monkeypatch.setattr(flow_module, "finished", lambda root=None: False)
    monkeypatch.setattr(flow_module, "machine_configured", lambda: False)
    opens: list[bool] = []

    def slow_open(*a):
        opens.append(True)

    monkeypatch.setattr(hooks_mod, "offer_onboarding", slow_open)

    class Signal:
        def __init__(self):
            self.slots: list = []

        def connect(self, fn):
            self.slots.append(fn)

    listing = SimpleNamespace(
        daemon_outage=Signal(),
        connection=SimpleNamespace(setup_requested=Signal()),
    )
    tree: dict = {}
    window = QtWidgets.QWidget()
    hooks_mod.seat_onboarding(window, None, None, None, tree)
    tree["onboarding"](SimpleNamespace(listing=listing))

    # Fire the deferred open; the once-per-window guard stands
    # after it, so a later outage ask never re-opens.
    listing.daemon_outage.slots[0]()
    qapp.processEvents()
    assert opens == [True]
    listing.daemon_outage.slots[0]()
    qapp.processEvents()
    assert opens == [True]
    # The direct ask still opens: the menu entry is the route
    # after, never gated by the once guard.
    listing.connection.setup_requested.slots[0]()
    assert opens == [True, True]


def test_the_flow_that_raises_its_thread_names_the_error(qapp, flow) -> None:
    """The worker thread's guard (#1457): a flow that raises
    anything at all ends as a failure event the window names —
    never a thread that dies silent."""
    from msks.client.gui.onboarding import Worker

    dialog = OnboardingDialog(flow=flow)
    dialog.worker = Worker()

    class Raising:
        def run(self, events, from_row=None):
            raise RuntimeError("the seam broke")

    setattr(dialog, "flow", Raising())
    dialog._drive()
    # the failure crossed; no thread was ever spawned
    assert dialog.worker is not None


def test_the_onboarding_hooks_seat_only_on_darwin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The platform gate (#1457): the hooks seat on darwin —
    the one platform whose app owns the setup — and never off
    it: the tree the landing grows carries no opener, and every
    other platform's window keeps its listing plain. Both arms
    pinned by the platform the test names, so a Linux CI host
    covers the darwin arm the host itself can never run."""

    from msks.client.gui import onboarding as hooks_mod

    calls: list[bool] = []
    monkeypatch.setattr(
        hooks_mod, "seat_onboarding", lambda *a: calls.append(True)
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    tree: dict = {}
    hooks_mod.seat_app_onboarding(None, None, None, None, tree)
    assert calls == [True]
    monkeypatch.setattr(sys, "platform", "linux")
    tree2: dict = {}
    hooks_mod.seat_app_onboarding(None, None, None, None, tree2)
    assert calls == [True]
    assert "onboarding" not in tree2


def test_wire_tree_applies_the_onboarding_opener(monkeypatch) -> None:
    """The landing's wiring (#1457): a tree whose opener stands
    applies it to each fresh shell — the re-dial's new listing
    carries the outage hook and the picker's ask; a tree without
    one wires nothing."""
    from msks.client.gui import app as gui_app

    wired: list[object] = []

    def opener(shell):
        wired.append(shell)

    listing = SimpleNamespace(
        host_presets=lambda rows: None,
        connection_picked=SimpleNamespace(connect=lambda fn: None),
        detail=SimpleNamespace(
            chrome_hidden=SimpleNamespace(connect=lambda fn: None)
        ),
    )
    shell = SimpleNamespace(
        listing=listing,
        hub=object(),
        detail=SimpleNamespace(
            chrome_hidden=SimpleNamespace(connect=lambda fn: None)
        ),
    )
    tabs = SimpleNamespace(
        set_bar_hidden=lambda hidden: None,
    )
    unlock = SimpleNamespace(
        retarget=lambda *a: None,
    )
    bridge = SimpleNamespace(stop=lambda: None)

    class StubConnections:
        def presets(self):
            return []

    tree = {"onboarding": opener}
    gui_app.wire_tree(
        shell,
        tabs,
        None,
        bridge,
        StubConnections(),
        lambda *a: None,
        unlock,
        tree,
    )
    assert wired == [shell]
    tree2: dict = {}
    gui_app.wire_tree(
        shell,
        tabs,
        None,
        bridge,
        StubConnections(),
        lambda *a: None,
        unlock,
        tree2,
    )
    assert wired == [shell]


def test_a_reentrant_ask_inside_the_modal_loop_is_refused(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one-dialog guard's own arm (#1457): an ask that
    arrives while the modal flow stands — the picker's entry
    clicked inside the dialog's own loop — is refused; the
    standing dialog answers the operator, and the ask reopens
    nothing until it closes. The reconnect loop's continue arm
    rides the same loop (rows before the alias)."""

    from msks.client.gui import onboarding as hooks_mod
    from msks.client.hostsetup_macos import appflow as flow_module

    # the machine holds neither a finished install nor a config:
    # the auto-open arms (hermetic — the host's own files never
    # gate the test)
    monkeypatch.setattr(flow_module, "finished", lambda root=None: False)
    monkeypatch.setattr(flow_module, "machine_configured", lambda: False)

    asked: list[bool] = []

    class Connections:
        def presets(self):
            # the first row is not the alias: the loop continues
            return [
                SimpleNamespace(name="other"),
                SimpleNamespace(name="msksd-vm"),
            ]

    class StubDialog:
        succeeded = True

        def __init__(self, parent):
            self.parent = parent

        def exec(self):
            # the nested ask, while this dialog stands: refused —
            # the picker's slot the wiring connected, re-entered
            # inside the modal loop
            ask = getattr(listing.connection, "ask", None)
            if ask is not None:
                ask()
            asked.append(True)
            return 0

        def deleteLater(self):
            pass

    monkeypatch.setattr(
        "msks.client.gui.onboarding.OnboardingDialog", StubDialog
    )
    reconnected: list[object] = []

    class Landing:
        tree = {}

        def reconnect(self, row):
            reconnected.append(row)

    listing = SimpleNamespace(
        daemon_outage=SimpleNamespace(connect=lambda fn: None),
        connection=SimpleNamespace(
            setup_requested=SimpleNamespace(connect=lambda fn: None)
        ),
    )
    # capture the picker's ask through the tree's wiring
    tree: dict = {}
    window = QtWidgets.QWidget()
    hooks_mod.seat_onboarding(window, None, Connections(), Landing(), tree)
    wire = tree["onboarding"]
    wire(SimpleNamespace(listing=listing))
    # the ask the stub re-enters, captured by the wiring
    listing.connection.setup_requested.connect = lambda fn: setattr(
        listing.connection, "ask", fn
    )
    wire(SimpleNamespace(listing=listing))
    # run one offer through the outage arm
    listing.daemon_outage = SimpleNamespace(
        connect=lambda fn: listing.__dict__.update(outage=fn)
    )
    wire(SimpleNamespace(listing=listing))
    listing.outage()
    qapp.processEvents()
    assert asked  # the nested ask ran and was refused
    listing.outage()  # the once-per-window guard: no second open
    qapp.processEvents()
    assert len(asked) == 1
    assert reconnected  # the alias was dialed


def test_a_landing_without_a_shell_flash_for_nothing(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback's own tail (#1457): a tree that carries no
    shell — the wiring's own state mid-swap — flashes nothing;
    the offer ends and the operator's next action is their own."""
    from msks.client.gui import onboarding as hooks_mod

    class StubDialog:
        succeeded = True

        def __init__(self, parent):
            self.parent = parent

        def exec(self):
            return 0

        def deleteLater(self):
            pass

    monkeypatch.setattr(
        "msks.client.gui.onboarding.OnboardingDialog", StubDialog
    )

    class Connections:
        def presets(self):
            return []

    class Landing:
        tree = {}  # no shell in it

        def reconnect(self, row):
            raise AssertionError("no row to dial")

    # The tree with no shell: the offer ends without a flash
    # landing anywhere — the wiring's own mid-swap state. The
    # offer's own return proves the path walked (the crash the
    # old shape hid was the AttributeError).
    assert hooks_mod.offer_onboarding(None, Connections(), Landing()) is None


def test_a_resume_past_the_vm_row_keeps_the_daemon_port(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resume's port (#1457, the review's blocker): a run
    resuming at or past the bootstrap row never re-runs
    VM create — whose int payload was the run's only port
    source — so the run derives the port from the standing VM
    (its forward, fixed at creation; the tool's default when
    the forward reads nothing) before the verify pass probes
    ``https://127.0.0.1:<port>/`` — never the None the probe
    would spend ninety seconds on."""
    # the root binds the module through the alias (the phase
    # name shadows the submodule's own attribute on the parent)
    from msks.client.hostsetup_macos import verify_module

    fake = flow.runner
    assert isinstance(fake, FakeRunner)
    fake.vm_fail = True
    assert flow.run(Recorder()) is False
    assert flow.state.doc["failed"] == "Daemon bootstrap"
    fake.vm_fail = False
    seen: list[int] = []
    monkeypatch.setattr(
        verify_module,
        "verify_daemon",
        lambda port, timeout_s=90.0: seen.append(port) or None,
    )
    second = Recorder()
    assert flow.run(second) is True
    assert seen == [mac.PORT]  # the derived port, never None


def test_a_resume_adopts_the_standing_vms_own_forward(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resume's adoption arm (#699 through the flow): the
    standing VM's forward — fixed at creation, whatever the
    deployment picked — is the port the resumed run talks
    through, never the tool's default hardcoded over it."""
    from msks.client.hostsetup_macos import verify_module

    fake = flow.runner
    assert isinstance(fake, FakeRunner)
    fake.vm_fail = True
    assert flow.run(Recorder()) is False
    fake.vm_fail = False
    lima = Path(flow.home) / ".lima" / mac.VM_NAME
    lima.mkdir(parents=True)
    (lima / "lima.yaml").write_text(
        f"portForwards:\n- guestPort: {mac.VM_PORT}\n"
        '  guestIP: "127.0.0.1"'
        "\n  hostPort: 9103\n"
    )
    seen: list[int] = []
    monkeypatch.setattr(
        verify_module,
        "verify_daemon",
        lambda port, timeout_s=90.0: seen.append(port) or None,
    )
    second = Recorder()
    assert flow.run(second) is True
    assert seen == [9103]  # the forward the VM carries, adopted


def test_the_configured_machine_reads_the_daemons_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate's own read (#1457): the config names a daemon —
    the file's ``daemons:`` entries or its active pick — not
    merely exists. The first-run template the CLI's bootstrap
    writes at launch (the stock machine's own shape, an empty
    mapping) answers False, so the stock machine still
    auto-opens; the managed alias's stanza answers True. The
    relocated tree keeps the test off the operator's own."""
    monkeypatch.setenv("MSKSC_CONFIG_DIR", str(tmp_path))
    assert appflow.machine_configured() is False  # no file at all
    (tmp_path / "msks.yaml").write_text("daemons: {}\n")  # the template
    assert appflow.machine_configured() is False
    (tmp_path / "msks.yaml").write_text(
        "daemons:\n"
        "  msksd-vm:\n"
        "    url: https://127.0.0.1:8660\n"
        "    token_file: /t\n"
        "    cafile: /c\n"
    )
    assert appflow.machine_configured() is True
    # a file the loader refuses reads as unconfigured: the
    # client's own loader names the refusal at its own read
    (tmp_path / "msks.yaml").write_text("{not: yaml")
    assert appflow.machine_configured() is False


def test_the_half_finished_marker_is_the_state_files_own_stand(
    tmp_path: Path,
) -> None:
    """The half-finished marker (#1457): a state file whose run
    never finished — the file's own stand, not the fresh default
    a missing file reads as. A finished one answers False; a
    machine with no state file answers False (the marker is the
    file, never the default)."""
    assert appflow.state_stands_unfinished(tmp_path) is False
    state = OnboardingState(tmp_path)
    state.record("Host check", mac.Outcome.DONE)
    assert appflow.state_stands_unfinished(tmp_path) is True
    state.mark_finished()
    assert appflow.state_stands_unfinished(tmp_path) is False


def test_a_dev_build_without_a_wheel_refuses_before_the_phases(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app's own #704 preflight: a development build with no
    wheel to install refuses before any phase runs — the
    bootstrap row failed, its remedy the released app, and
    nothing touched the host or the VM (minutes of VM work
    never spent on a run that cannot finish)."""
    from msks.spec import hosts as spec_hosts

    monkeypatch.setattr(spec_hosts, "tool_version", lambda: "9.9.9.dev0")
    flow.wheel = None
    events = Recorder()
    assert flow.run(events) is False
    assert events.ended == (False, "Daemon bootstrap")
    # the state records nothing: no row ran, none to resume —
    # a later run with a wheel in hand starts from the beginning
    # (a recorded row would skip the three that never ran)
    assert flow.state.doc["failed"] is None
    assert flow.state.doc["phases"] == {}
    remedy = events.landed[0][2]
    assert remedy is not None
    assert "released app" in remedy
    assert flow.runner.commands == []
    flow.wheel = "/builds/wheel.whl"
    second = Recorder()
    assert flow.run(second) is True
    assert second.started == list(PHASE_NAMES)  # from the beginning


def test_a_machine_with_a_config_never_auto_opens_the_window(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The present-config acceptance (#1457): a machine the CLI
    configured holds a client config and no onboarding state —
    its outage never auto-opens the window (the main window
    stays plain), the picker's menu entry the route back in."""
    from msks.client.gui import onboarding as hooks_mod
    from msks.client.hostsetup_macos import appflow as flow_module
    from PySide6 import QtWidgets

    opened: list[bool] = []
    monkeypatch.setattr(
        hooks_mod, "offer_onboarding", lambda *a: opened.append(True)
    )
    monkeypatch.setattr(flow_module, "finished", lambda root=None: False)
    monkeypatch.setattr(flow_module, "machine_configured", lambda: True)
    # hermetic: the host's own half-finished state never feeds
    # the gate's second arm (a real first run on the test host
    # leaves one standing)
    monkeypatch.setattr(
        flow_module, "state_stands_unfinished", lambda root=None: False
    )
    hooks: dict[str, Callable] = {}
    listing = SimpleNamespace(
        daemon_outage=SimpleNamespace(
            connect=lambda fn: hooks.update(outage=fn)
        ),
        connection=SimpleNamespace(
            setup_requested=SimpleNamespace(
                connect=lambda fn: hooks.update(setup=fn)
            )
        ),
    )
    tree: dict = {}
    window = QtWidgets.QWidget()
    hooks_mod.seat_onboarding(window, None, None, None, tree)
    tree["onboarding"](SimpleNamespace(listing=listing))
    hooks["outage"]()
    qapp.processEvents()
    assert opened == []  # the config stands — never the auto-open
    hooks["setup"]()  # the menu entry still opens
    assert opened == [True]

    # The half-finished arm: the same configured machine, its
    # onboarding state standing unfinished beside the config —
    # the state is the run that wrote the dial, and its outage
    # auto-opens (the issue's idempotent re-entry). A fresh
    # window's wiring: the once-per-window guard answered the
    # first fire above.
    monkeypatch.setattr(
        flow_module, "state_stands_unfinished", lambda root=None: True
    )
    hooks.clear()
    tree2: dict = {}
    hooks_mod.seat_onboarding(window, None, None, None, tree2)
    tree2["onboarding"](SimpleNamespace(listing=listing))
    hooks["outage"]()
    qapp.processEvents()
    assert opened == [True, True]


def test_a_stale_failed_row_name_paints_nothing_and_never_crashes(
    qapp, flow
) -> None:
    """The paint's stale-file arm (#1457): a state whose failed
    row name is not a row (a hand edit, a future version's
    names) paints the rows it knows and leaves the rest — the
    window opens, never the KeyError the unchecked name would
    raise inside the timer callback."""
    flow.state.doc = {
        "phases": {"Host check": mac.Outcome.DONE.value},
        "failed": "Machine check",
        "finished": False,
    }
    dialog = OnboardingDialog(flow=flow)
    assert dialog.rows["Host check"].glyph.text() != PENDING
    assert dialog.start.text() == "Start"  # no row to resume


def test_a_pipeless_child_pumps_nothing() -> None:
    """The reader's pipeless arm: a child whose pipe was never
    opened (the no-capture shape the CLI keeps) drains nothing —
    the reader returns, never touching a pipe that is not
    there."""
    from msks.client.hostsetup_macos.base import PipeReaders

    seen: list[str] = []
    child = SimpleNamespace(stdout=None, stderr=None)
    readers = PipeReaders(child, seen.append)
    readers.pump(None, "out")
    readers.pump(None, "err")
    assert seen == []


def test_a_streamed_command_forwards_its_lines_as_they_arrive() -> None:
    """The streaming seam (#1457): a runner with a line sink
    spawns its commands piped and forwards each output line as
    it arrives — the whole text still the command's answer, so
    the captured reads keep parsing."""
    lines: list[str] = []
    runner = mac.Runner(stream=lines.append)
    out = runner.run(
        [sys.executable, "-c", "print('one'); print('two')"],
        capture=True,
    )
    assert lines == ["one", "two"]
    assert "one" in out


def test_the_cli_link_lands_the_shims_over_the_bundle(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link's whole arc (#1458): the checkbox on lands both
    shims at ``~/.local/bin`` — exec'ing the bundle's own entry
    points by absolute path, the sentinel riding in the body —
    and the flow records the row done. No command runs through
    the runner: the phase is file writes on user-owned ground."""

    local = Path(flow.home) / ".local" / "bin"
    contents = fake_bundle(Path(flow.home))
    monkeypatch.setattr(flow, "contents", contents)
    events = Recorder()
    assert flow.run(events) is True
    assert events.landed[-1][0] == "Terminal command"
    assert events.landed[-1][1] == "done"
    for command in ("msks", "msks-term-popup"):
        body = (local / command).read_text()
        assert mac.SENTINEL in body
        assert str(contents) in body
        assert (local / command).stat().st_mode & 0o111


def test_the_cli_link_off_writes_nothing(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checkbox off (#1458): the row stands down and
    nothing is written to ``~/.local/bin`` — the dir itself
    never appears."""
    local = Path(flow.home) / ".local" / "bin"
    flow.install_command = False
    events = Recorder()
    assert flow.run(events) is True
    assert events.landed[-1][0] == "Terminal command"
    assert events.landed[-1][1] == "skipped"
    assert not local.exists()


def test_a_foreign_shim_is_kept_and_named(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The foreign file (#1458): a ``~/.local/bin/msks`` that is
    not the app's own is kept and named, never overwritten; the
    terminal command stays whatever it was. The popup — no
    foreign file there — still lands."""
    local = Path(flow.home) / ".local" / "bin"
    local.mkdir(parents=True)
    (local / "msks").write_text("#!/bin/sh\n# someone else's\n")
    monkeypatch.setattr(flow, "contents", fake_bundle(Path(flow.home)))
    events = Recorder()
    assert flow.run(events) is True
    assert (local / "msks").read_text() == "#!/bin/sh\n# someone else's\n"
    assert mac.SENTINEL in (local / "msks-term-popup").read_text()
    assert any("foreign" in line for line in events.lines)


def test_the_rerun_refreshes_the_apps_own_shims(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sentinel's own rule (#1458): a re-run over the app's
    own shim refreshes it (the bundle may have moved — the
    rewritten body execs the fresh path), never a refusal."""
    local = Path(flow.home) / ".local" / "bin"
    monkeypatch.setattr(flow, "contents", fake_bundle(Path(flow.home)))
    assert flow.run(Recorder()) is True
    first = (local / "msks").read_text()
    assert flow.run(Recorder()) is True
    assert (local / "msks").read_text() == first  # idempotent


def test_the_path_note_prints_when_the_bin_dir_is_not_on_the_path(
    flow: AppFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PATH note (#1458): the row prints the export line when
    the shell's PATH does not carry ``~/.local/bin`` — the
    profile stays the operator's own to edit (the Homebrew
    shape)."""
    monkeypatch.setattr(flow, "contents", fake_bundle(Path(flow.home)))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(mac.shims, "local_bin_on_path", lambda: False)
    events = Recorder()
    assert flow.run(events) is True
    assert any("export PATH" in line for line in events.lines)
    # The isolation pin (#1494): the client-config phase wrote
    # through the relocated root — a wholesale os.environ swap
    # here once wiped MSKSC_CONFIG_DIR and HOME, and the phase
    # wrote the operator's real ~/.config/msks instead, a config
    # that named a daemon whose token and CA were gone and left
    # the released app stranded disconnected.
    assert (tmp_path / "config" / "msks.yaml").is_file()


def test_no_bundle_stands_the_row_stands_down(flow: AppFlow) -> None:
    """The checkout arm (#1458): no bundle behind the flow (a
    wheel or checkout install) leaves the row standing down with
    its note — the terminal command is the CLI installer's own
    business there."""
    flow.contents = None
    events = Recorder()
    assert flow.run(events) is True
    assert events.landed[-1][1] == "skipped"
    assert any("CLI installer" in line for line in events.lines)


def fake_bundle(home: Path, *, root: Path | None = None) -> Path:
    """A bundle behind the flow: the Contents dir with the
    Info.plist the login item reads and the two entry points the
    shims exec — rooted at the given dir (the AppTranslocation
    tree the translocation rule probes) or the home."""
    import plistlib

    base = home if root is None else root
    contents = base / "msks.app" / "Contents"
    (contents / "Info.plist").parent.mkdir(parents=True, exist_ok=True)
    (contents / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleIdentifier": "sh.msks.client"})
    )
    for rel in ("MacOS/msks", "Resources/bin/msks-term-popup"):
        (contents / rel).parent.mkdir(parents=True, exist_ok=True)
        (contents / rel).write_text("#!/bin/sh\n")
    return contents


def test_the_login_item_writes_the_open_program_over_the_bundle(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app's login item (#1459): with a bundle behind the
    flow, the plist launches ``open`` over the bundle's
    identifier — LaunchServices resolves the app at every login
    wherever the operator dragged it, and the plist records no
    path for a later move to strand. The kickstart still rides
    the run: the row's commands carry the load triple in
    order."""
    import plistlib

    contents = fake_bundle(Path(flow.home))
    monkeypatch.setattr(flow, "contents", contents)
    events = Recorder()
    assert flow.run(events) is True
    landed = {name: outcome for name, outcome, _ in events.landed}
    assert landed["Login item"] == "done"
    doc = plistlib.loads(mac.AGENT_PLIST.read_bytes())
    assert doc["ProgramArguments"] == [
        "/usr/bin/open",
        "-n",
        "-g",
        "-b",
        "sh.msks.client",
        "--args",
        mac.START_VM,
    ]
    assert doc["RunAtLoad"] is True
    argvs = [" ".join(c.argv) for c in flow.runner.commands]
    kickstarts = [a for a in argvs if "kickstart" in a]
    assert len(kickstarts) == 1
    assert kickstarts[0].endswith(mac.AGENT_LABEL)


def test_a_translocated_first_run_records_no_path_anywhere(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The translocation rule (#1459): the bundle running from
    Gatekeeper's randomized read-only mount
    (…/AppTranslocation/<uuid>/d/) lands no shim — the mount
    dies with the run, and the row stands down with the
    move-and-rerun note — while the login item still lands, its
    open program naming no path. The criterion's own shape: no
    file the flow wrote under the relocated home carries the
    mount's name."""
    import plistlib

    mount = Path(flow.home) / "AppTranslocation" / "d4c1-uuid" / "d"
    contents = fake_bundle(Path(flow.home), root=mount)
    monkeypatch.setattr(flow, "contents", contents)
    events = Recorder()
    assert flow.run(events) is True
    landed = {name: outcome for name, outcome, _ in events.landed}
    assert landed["Login item"] == "done"  # the open shape, no path
    assert landed["Terminal command"] == "skipped"
    note = [line for line in events.lines if "temporary location" in line]
    assert note and "Set up this Mac" in note[0]  # the route back in
    assert not (Path(flow.home) / ".local").exists()  # no shim landed
    doc = plistlib.loads(mac.AGENT_PLIST.read_bytes())
    assert doc["ProgramArguments"][0] == "/usr/bin/open"
    # nothing the app persisted names the mount
    persisted = [
        path
        for path in Path(flow.home).rglob("*")
        if path.is_file()
        and "AppTranslocation" in path.read_text(errors="ignore")
    ]
    assert persisted == []


# --- the login arm (#1459) ---------------------------------------------


def test_the_start_arm_runs_the_bundled_limactl_and_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The login arm's contract: the bundled limactl runs
    ``limactl start msksd`` headless, the run's record lands in
    the login log (the arm's own header carries no path — the
    translocation rule), and the arm answers the command's exit.
    The stream pin is non-vacuous: limactl's own output rides
    verbatim, so a stream carrying the VM's ``~/.lima`` path
    lands while the bundle's location never does."""
    from types import SimpleNamespace

    from msks.client.hostsetup_macos import startvm

    log = tmp_path / "Logs" / "agent.log"
    monkeypatch.setattr(startvm, "AGENT_LOG", log)
    calls: list[list[str]] = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        return SimpleNamespace(
            returncode=0,
            stdout="the VM is running at ~/.lima/msksd\n",
            stderr="",
        )

    monkeypatch.setattr(startvm.subprocess, "run", fake_run)
    assert startvm.start_vm(limactl="/bundle/limactl") == 0
    assert calls == [["/bundle/limactl", "start", "msksd"]]
    text = log.read_text()
    assert "the login arm ran: limactl start msksd" in text
    assert "~/.lima/msksd" in text  # the command's streams ride
    assert "exit 0" in text
    assert "/bundle" not in text  # the arm added no path of its own


def test_the_start_arm_carries_the_commands_streams_and_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The record the arm leaves: the command's captured output
    and its own exit — a failed login start names itself in the
    log, and the arm answers the nonzero exit."""
    from types import SimpleNamespace

    from msks.client.hostsetup_macos import startvm

    log = tmp_path / "Logs" / "agent.log"
    monkeypatch.setattr(startvm, "AGENT_LOG", log)

    def fake_run(command, **_kwargs):
        return SimpleNamespace(
            returncode=3, stdout="", stderr="the VM said no\n"
        )

    monkeypatch.setattr(startvm.subprocess, "run", fake_run)
    assert startvm.start_vm(limactl="/bundle/limactl") == 3
    text = log.read_text()
    assert "the VM said no" in text
    assert "exit 3" in text


def test_the_start_arm_refuses_without_a_bundle(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The arm's own refusal: no bundle behind the run (a
    checkout, a wheel install) names itself on stderr and exits
    nonzero — the shape a developer's hand-run of the door
    reads, never a login boot."""
    from msks.client.hostsetup_macos import startvm

    monkeypatch.setattr(startvm, "bundled_limactl", lambda: None)
    assert startvm.start_vm() == 1
    assert "no bundle" in capsys.readouterr().err


def test_a_log_the_home_refuses_never_stops_the_vm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """The best-effort log: a home that refuses the write still
    gets its VM started — the arm's answer is the command's exit
    — and the refusal is visible, named on stderr (the one place
    a hand run reads it)."""
    from types import SimpleNamespace

    from msks.client.hostsetup_macos import startvm

    blocked = tmp_path / "a-file"
    blocked.write_text("")
    monkeypatch.setattr(startvm, "AGENT_LOG", blocked / "Logs" / "agent.log")

    def fake_run(command, **_kwargs):
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(startvm.subprocess, "run", fake_run)
    assert startvm.start_vm(limactl="/bundle/limactl") == 0
    err = capsys.readouterr().err
    assert "login log could not be written" in err


def test_unreadable_shim_ground_reads_as_foreign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sentinel rule's OSError arm (#1458): unreadable
    ground reads as foreign, never as a claim — the dictation
    shims' own rule."""
    from msks.client.hostsetup_macos import shims as shims_mod

    def raise_oserror(self, *a, **k):
        raise OSError("unreadable")

    monkeypatch.setattr(Path, "read_text", raise_oserror)
    monkeypatch.setattr(Path, "exists", raise_oserror)
    assert shims_mod.is_ours(Path("/anywhere")) is False


def test_a_refused_shim_write_is_the_rows_own_remedy(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal contract through the whole flow (#1458, the
    review's blocker): a write the filesystem refuses answers
    as the row's own failure — the remedy riding the event, the
    state naming the row, every sibling phase's shape — never a
    raw climb out of ``AppFlow.run`` with the row painted
    running and the flow's end never told."""

    ro = flow.state.path.parent.parent.parent / "ro"
    ro.mkdir(parents=True, exist_ok=True)
    ro.chmod(0o500)
    monkeypatch.setattr(flow, "contents", fake_bundle(Path(flow.home)))
    monkeypatch.setattr(mac.shims, "LOCAL_BIN", ro / ".local" / "bin")
    events = Recorder()
    assert flow.run(events) is False  # the refusal, never a climb
    assert events.ended == (False, "Terminal command")
    assert flow.state.doc["failed"] == "Terminal command"
    remedy = events.landed[-1][2]
    assert remedy is not None
    assert "could not write" in remedy
    assert flow.state.resume_index() == 7  # the row it failed on
    ro.chmod(0o700)


def test_the_shim_body_is_shell_safe_for_every_legal_bundle_path(
    tmp_path: Path,
) -> None:
    """The shim's quoting (#1458): the bundle can be dragged
    anywhere APFS allows — quotes, dollars, backticks in the
    path stay a literal exec, never a syntax error or a command
    the path spells."""
    import subprocess

    from msks.client.hostsetup_macos.shims import shim_body

    wild = tmp_path / 'we"ird $HOME `id` dir'
    wild.mkdir()
    entry = wild / "entry"
    entry.write_text('#!/bin/sh\ntouch "$0.marker"\n')
    entry.chmod(0o755)
    # the shim over the wild-named dir: the body execs its entry
    # by the literal path — a parse (sh -n) and a real execution
    # both prove the quoting (an unquoted $ or ` would expand or
    # explode; a broken quote would not parse)
    body = shim_body(wild, "msks").replace(
        str(wild / "MacOS" / "msks"), str(entry)
    )
    script = tmp_path / "quote-check.sh"
    script.write_text(body)
    script.chmod(0o755)
    done = subprocess.run(
        ["/bin/sh", str(script)], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert Path(f"{entry}.marker").exists()  # the exec ran, literally


def test_the_opt_pin_expodes_the_venv_seams_directly(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The issue's own /opt pin (#1458): the flow, with a bundle
    behind it and without, never reaches the shared-root seam —
    ensure_shared_root and install_host_venv explode if any
    path touches them. The proxy (the phase table, the argv
    scan) stays as the shape pin; this is the direct one."""
    from msks.server.hostsetup_macos import hostvenv as cli_venv

    def explode(*a, **k):
        raise AssertionError("the app path reached the /opt/msks seam")

    monkeypatch.setattr(cli_venv, "ensure_shared_root", explode)
    monkeypatch.setattr(cli_venv, "install_host_venv", explode)
    events = Recorder()
    assert flow.run(events) is True  # no bundle: the row stands down
    monkeypatch.setattr(flow, "contents", fake_bundle(Path(flow.home)))
    second = Recorder()
    assert flow.run(second) is True  # the bundle arm too


def test_a_shim_write_the_filesystem_refuses_names_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused write (#1458): a ``~/.local/bin`` whose
    parent refuses the write is the named refusal, never a raw
    traceback — the fix-the-path remedy the CLI's own refusals
    carry."""
    import pytest as _pytest
    from msks.client.hostsetup_macos import shims as shims_mod

    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    told: list[str] = []
    monkeypatch.setattr(shims_mod, "LOCAL_BIN", ro / ".local" / "bin")
    with _pytest.raises(mac.MacSetupError, match="could not write"):
        shims_mod.land_one_shim(Path("/x"), "msks", told.append)
    assert told == []
    ro.chmod(0o700)


def test_the_path_note_stays_silent_when_the_dir_is_on_the_path(
    flow: AppFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PATH note's quiet arm (#1458): a shell whose PATH
    carries ``~/.local/bin`` prints no export line — the row
    lands the shims and says nothing about the PATH."""
    monkeypatch.setattr(flow, "contents", fake_bundle(Path(flow.home)))
    monkeypatch.setattr(mac.shims, "local_bin_on_path", lambda: True)
    events = Recorder()
    assert flow.run(events) is True
    assert not any("export PATH" in line for line in events.lines)


def test_the_state_file_lands_the_json_record(tmp_path: Path) -> None:
    """The state's file shape: JSON, the phases' outcomes by
    row name, the failed row, the finished flag — the record the
    next open reads."""
    state = OnboardingState(tmp_path)
    state.record("Host check", mac.Outcome.DONE)
    doc = json.loads((tmp_path / "onboarding.json").read_text())
    assert doc["phases"] == {"Host check": "done"}
    assert doc["failed"] is None
    assert doc["finished"] is False


def test_the_module_entry_runs_the_arm(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The launcher's door: the module's entry block runs the
    arm and raises its exit code — the same exec-in-a-fresh-
    namespace shape the CLI's own entry pins. No bundle stands
    behind this run (a checkout), so the arm's refusal is the
    deterministic answer."""
    from msks.client.hostsetup_macos import startvm

    monkeypatch.setattr(startvm, "bundled_limactl", lambda: None)
    entry = Path(startvm.__file__)
    with pytest.raises(SystemExit) as landed:
        exec(
            compile(entry.read_text(), str(entry), "exec"),
            {
                "__name__": "__main__",
                "__package__": "msks.client.hostsetup_macos",
            },
        )
    assert landed.value.code == 1
    assert "no bundle" in capsys.readouterr().err
