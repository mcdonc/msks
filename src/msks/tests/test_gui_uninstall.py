"""The uninstall flow and window (#1460): the app's one reach
that removes the VM, the login item, the app's files, the
shims, and (a checkbox, off by default) the client config.

The flow tests drive
:mod:`msks.client.hostsetup_macos.uninstall` against faked
ground — a relocated home carrying every file the app created, a
fake runner over a scripted limactl, launchctl's probes answered
from a table — and pin the contract the issue names: nothing of
the app's remains after the action, the config checkbox off
leaves the CLI's tree standing, ``/opt/msks`` and a foreign
shim stay and are named, the workspaces' host-share folders
stay, a failed item is named while the run continues, and the
typed-name confirmation gates the window's Remove button. The
window tests build the dialog offscreen and drive its slots
directly, the house GUI-suite way.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6", reason="the window needs the binding")

from msks.client import hostsetup_macos as mac  # noqa: E402
from msks.client.hostsetup_macos import uninstall  # noqa: E402
from msks.client.hostsetup_macos.uninstall import (  # noqa: E402
    APP_FILES_ITEM,
    COMMAND_ITEM,
    CONFIG_ITEM,
    ITEM_NAMES,
    LOGIN_ITEM,
    VM_ITEM,
    UninstallFlow,
    item_line,
    kept_lines,
    plan,
)


class FakeRunner(mac.Runner):
    """The runner over a scripted limactl: every command recorded
    and answered 0, the VM's deletion optionally refused (the
    named refusal) or refused at the exec (the host's OSError),
    the delete's filesystem effect mirrored — the argv log
    stays whole for the contract assertions."""

    def __init__(
        self,
        limactl: str,
        *,
        fail_delete: bool = False,
        exec_refusal: bool = False,
    ):
        super().__init__(limactl=limactl)
        self.fail_delete = fail_delete
        self.exec_refusal = exec_refusal

    def run(self, command, *, capture: bool = False) -> str:
        argv = self.argv(command)
        if self.stop is not None and self.stop():
            raise mac.SetupCancelled(f"the run stopped {argv[0]}")
        if self.exec_refusal and "delete" in argv:
            raise OSError(f"cannot execute {argv[0]}")
        self.commands.append(mac.Command(argv, 0))
        if self.stream is not None:
            # The real runner streams each command's output; the
            # fake streams the argv, so the window's line path
            # runs its real body.
            self.stream(" ".join(argv))
        if "delete" not in argv:
            return ""
        if self.fail_delete:
            raise mac.MacSetupError("`limactl delete` failed: boom")
        # The real limactl takes the VM's tree with it; the fake
        # mirrors the filesystem effect so the acceptance reads
        # the ground, not the argv log alone.
        shutil.rmtree(uninstall.vm_dir(), ignore_errors=True)
        return ""


def fake_runner(
    tmp_path: Path,
    *,
    fail_delete: bool = False,
    exec_refusal: bool = False,
) -> FakeRunner:
    """One fake runner whose bundled limactl is a real file on
    the test tree — the flow's missing-limactl check reads the
    path's existence before it ever spawns."""
    limactl = tmp_path / "limactl"
    limactl.write_text("#!/bin/sh\nexit 0\n")
    return FakeRunner(
        str(limactl), fail_delete=fail_delete, exec_refusal=exec_refusal
    )


class Recorder:
    """The events sink the suite answers with: every event
    recorded for the assertions, the flow's own order pinned."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.landed: list[tuple[str, str, str]] = []
        self.lines: list[str] = []
        self.ended: tuple[bool, str] | None = None

    def item_started(self, name: str) -> None:
        self.started.append(name)

    def item_done(self, name: str, outcome, note) -> None:
        self.landed.append((name, outcome.value, note))

    def line(self, text: str) -> None:
        self.lines.append(text)

    def flow_finished(self, ok: bool, summary: str) -> None:
        self.ended = (ok, summary)


@pytest.fixture
def ground(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """The app's install ground, faked: a relocated home, a
    relocated client-config tree, the agent's and the shims'
    paths relocated with them, and every direct probe (the
    agent's launchctl) answered from a table — a test run never
    touches the host's own launchd or limactl."""
    monkeypatch.setattr(sys, "platform", "darwin")
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "config"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("MSKSC_CONFIG_DIR", str(config))
    monkeypatch.setattr(
        mac.agent, "AGENT_PLIST", home / "Library" / "LaunchAgents" / "a.plist"
    )
    monkeypatch.setattr(
        mac.agent, "AGENT_LOG", home / "Library" / "Logs" / "a.log"
    )
    monkeypatch.setattr(mac.agent, "MAC_CA", config / "msksd-vm-ca.pem")
    monkeypatch.setattr(mac.agent, "MAC_TOKEN", config / "msksd-vm.token")
    monkeypatch.setattr(mac.shims, "LOCAL_BIN", home / ".local" / "bin")

    def probes(command, **_kwargs):
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mac.subprocess, "run", probes)
    return home, config


def plant(home: Path, config: Path) -> None:
    """The standing install: every file the app created — the
    login item's pair, the VM's tree, the app's own two shims,
    the app-support tree, and the client config's three
    files."""
    plist = mac.agent.AGENT_PLIST
    plist.parent.mkdir(parents=True)
    plist.write_text("the plist")
    log = mac.agent.AGENT_LOG
    log.parent.mkdir(parents=True)
    log.write_text("the log")
    vm = home / ".lima" / "msksd"
    vm.mkdir(parents=True)
    (vm / "disk.img").write_text("x" * 4096)
    local = home / ".local" / "bin"
    local.mkdir(parents=True)
    for command in mac.SHIM_COMMANDS:
        (local / command).write_text(f"# {mac.SENTINEL}\n")
    root = home / "Library" / "Application Support" / "msks"
    root.mkdir(parents=True)
    (root / "onboarding.json").write_text("{}")
    config.mkdir(parents=True)
    (config / "msks.yaml").write_text("daemons: {}\n")
    (config / "msksd-vm-ca.pem").write_text("the CA")
    (config / "msksd-vm.token").write_text("the token")


def flow_over(
    tmp_path: Path, home: Path, *, remove_config: bool = False
) -> UninstallFlow:
    """One flow over the fake runner, the config checkbox in the
    caller's state."""
    return UninstallFlow(
        runner=fake_runner(tmp_path), remove_config=remove_config
    )


# --- the plan ---------------------------------------------------------


def test_the_plan_names_every_item_with_its_paths_and_size(
    ground, tmp_path
) -> None:
    """The confirmation window's inventory (#1460): every item
    named with its paths, the standing ones carrying a size, and
    the VM's row carrying the disk-loss words the typed-name
    confirmation stands on."""
    home, config = ground
    plant(home, config)
    rows = {item.name: item for item in plan()}
    assert set(rows) == set(ITEM_NAMES)
    assert rows[LOGIN_ITEM].present
    assert str(mac.agent.AGENT_PLIST) in item_line(rows[LOGIN_ITEM])
    assert rows[VM_ITEM].paths == (home / ".lima" / "msksd",)
    assert rows[VM_ITEM].size >= 4096
    warning = rows[VM_ITEM].warning
    assert warning is not None
    assert "workspace" in warning
    assert "lost" in warning
    assert rows[APP_FILES_ITEM].paths == (
        home / "Library" / "Application Support" / "msks",
    )
    assert rows[COMMAND_ITEM].present
    assert rows[CONFIG_ITEM].present
    for item in plan():
        assert item_line(item).startswith(item.name)


def test_the_plan_marks_absent_items_and_hides_their_size(
    ground,
) -> None:
    """A bare machine's inventory: every item named with its
    paths, none present, no size claimed."""
    _home, _config = ground
    rows = {item.name: item for item in plan()}
    assert all(not item.present for item in rows.values())
    assert all(item.size == 0 for item in rows.values())
    assert all("not present" in item_line(item) for item in rows.values())


def test_the_plan_names_a_foreign_shim_as_kept(
    ground,
) -> None:
    """The foreign file (#1460): a ``~/.local/bin/msks`` that is
    not the app's own is named in the window as kept, never
    removed."""
    home, _config = ground
    local = home / ".local" / "bin"
    local.mkdir(parents=True)
    (local / "msks").write_text("#!/bin/sh\n# someone else's\n")
    rows = {item.name: item for item in plan()}
    assert rows[COMMAND_ITEM].present
    warning = rows[COMMAND_ITEM].warning
    assert warning is not None
    assert str(local / "msks") in warning
    assert "kept" in warning


# --- the removal ------------------------------------------------------


def test_the_removal_takes_every_item_and_nothing_remains(
    ground, tmp_path
) -> None:
    """The acceptance (#1460): with both choices on — the removal
    itself and the config checkbox — nothing remains under
    ``~/.lima/msksd``, the LaunchAgents plist, the
    application-support tree, ``~/.local/bin``'s two shims, or
    the client config's tree."""
    home, config = ground
    plant(home, config)
    events = Recorder()
    assert flow_over(tmp_path, home, remove_config=True).run(events) is True
    assert not (home / ".lima" / "msksd").exists()
    assert not mac.agent.AGENT_PLIST.exists()
    assert not mac.agent.AGENT_LOG.exists()
    assert not (home / "Library" / "Application Support" / "msks").exists()
    assert not mac.shims.LOCAL_BIN.joinpath("msks").exists()
    assert not mac.shims.LOCAL_BIN.joinpath("msks-term-popup").exists()
    assert not config.exists()
    ended = events.ended
    assert ended is not None
    assert ended[0] is True
    assert events.started == list(ITEM_NAMES)


def test_the_config_checkbox_off_leaves_the_cli_working(
    ground, tmp_path
) -> None:
    """The checkbox off (#1460): the client config survives the
    removal whole — the three files stand as they were, so the
    ``msks`` command on this Mac keeps working — and the flow's
    end says so."""
    home, config = ground
    plant(home, config)
    before = (config / "msks.yaml").read_text()
    events = Recorder()
    flow = flow_over(tmp_path, home)
    assert flow.run(events) is True
    assert (config / "msks.yaml").read_text() == before
    assert (config / "msksd-vm-ca.pem").exists()
    assert (config / "msksd-vm.token").exists()
    assert events.landed[ITEM_NAMES.index(CONFIG_ITEM)][1] == "skipped"
    assert (
        "checkbox was off" in events.landed[ITEM_NAMES.index(CONFIG_ITEM)][2]
    )
    ended = events.ended
    assert ended is not None
    assert "stays" in ended[1]


def test_the_vm_deletion_runs_through_the_bundled_limactl(
    ground, tmp_path
) -> None:
    """The VM goes through the runner the app owns (#1456):
    ``limactl delete -f msksd`` with the bundled binary's
    absolute head, never a PATH lookup."""
    home, _config = ground
    plant(home, _config)
    runner = fake_runner(tmp_path)
    limactl = runner.limactl
    assert limactl is not None
    flow = UninstallFlow(runner=runner)
    flow.run(Recorder())
    assert [command.argv for command in runner.commands] == [
        [limactl, "delete", "-f", "msksd"]
    ]


def test_a_foreign_shim_survives_and_is_named(ground, tmp_path) -> None:
    """The acceptance (#1460): a foreign ``~/.local/bin/msks``
    survives the removal with its bytes whole, and the row and
    the summary both name it as kept."""
    home, _config = ground
    plant(home, _config)
    foreign = mac.shims.LOCAL_BIN / "msks"
    foreign.write_text("#!/bin/sh\n# someone else's\n")
    events = Recorder()
    assert flow_over(tmp_path, home).run(events) is True
    assert foreign.read_text() == "#!/bin/sh\n# someone else's\n"
    row = events.landed[ITEM_NAMES.index(COMMAND_ITEM)]
    assert row[1] == "done"
    assert str(foreign) in row[2]
    assert "kept the foreign" in row[2]


def test_a_foreign_shim_alone_stands_the_row_down(ground, tmp_path) -> None:
    """The foreign-only arm (#1460): a ``~/.local/bin`` holding
    nothing of the app's answers the row as a skip with its
    kept word — the command stays whatever it is."""
    home, _config = ground
    local = home / ".local" / "bin"
    local.mkdir(parents=True)
    (local / "msks").write_text("#!/bin/sh\n# someone else's\n")
    events = Recorder()
    assert flow_over(tmp_path, home).run(events) is True
    row = events.landed[ITEM_NAMES.index(COMMAND_ITEM)]
    assert row[1] == "skipped"
    assert "kept the foreign" in row[2]
    assert "stays whatever it is" in row[2]


def test_a_refusing_bin_dir_fails_the_shims_row(ground, tmp_path) -> None:
    """The shims' refusal shape (#1460): a ``~/.local/bin`` the
    filesystem refuses to write fails the row with its by-hand
    word, and the run's answer names it."""
    home, _config = ground
    plant(home, _config)
    local = mac.shims.LOCAL_BIN
    local.chmod(0o500)
    try:
        events = Recorder()
        assert flow_over(tmp_path, home).run(events) is False
        row = events.landed[ITEM_NAMES.index(COMMAND_ITEM)]
        assert row[1] == "failed"
        assert "by hand" in row[2]
    finally:
        local.chmod(0o700)


def test_a_refusing_state_tree_fails_the_app_files_row(
    ground, tmp_path
) -> None:
    """The app files' refusal shape (#1460): an
    application-support root the filesystem refuses fails the
    row with its by-hand word."""
    home, _config = ground
    plant(home, _config)
    root = home / "Library" / "Application Support" / "msks"
    root.chmod(0o500)
    try:
        events = Recorder()
        assert flow_over(tmp_path, home).run(events) is False
        row = events.landed[ITEM_NAMES.index(APP_FILES_ITEM)]
        assert row[1] == "failed"
        assert "by hand" in row[2]
        assert root.exists()
    finally:
        root.chmod(0o700)


def test_a_refusing_config_dir_fails_the_config_row(ground, tmp_path) -> None:
    """The config arm's refusal shape (#1460): a config tree the
    filesystem refuses to write fails the row with the paths
    that still stand as its by-hand word."""
    home, config = ground
    plant(home, config)
    config.chmod(0o500)
    try:
        events = Recorder()
        assert (
            flow_over(tmp_path, home, remove_config=True).run(events) is False
        )
        row = events.landed[ITEM_NAMES.index(CONFIG_ITEM)]
        assert row[1] == "failed"
        assert str(config / "msks.yaml") in row[2]
        assert "by hand" in row[2]
    finally:
        config.chmod(0o700)


def test_no_login_item_standing_answers_the_skip(ground, tmp_path) -> None:
    """The tolerance (#1460): a machine with no login item
    standing — the state after a first install that stopped
    before the login-item row, or after an uninstall — answers
    the row as a skip, and the run still finishes ok."""
    home, _config = ground
    events = Recorder()
    assert flow_over(tmp_path, home).run(events) is True
    row = events.landed[ITEM_NAMES.index(LOGIN_ITEM)]
    assert row[1] == "skipped"
    assert "no login item" in row[2]


def test_a_bootout_that_answers_nonzero_never_fails_the_row(
    ground, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bootout's own tolerance (#1460): the tolerant probe
    the install path already uses — a launchctl that answers
    nonzero (no agent loaded) never fails the row, and the
    files still go."""
    home, _config = ground
    mac.agent.AGENT_PLIST.parent.mkdir(parents=True)
    mac.agent.AGENT_PLIST.write_text("the plist")
    mac.agent.AGENT_LOG.parent.mkdir(parents=True)
    mac.agent.AGENT_LOG.write_text("the log")

    def refused(command, **_kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="no service")

    monkeypatch.setattr(mac.subprocess, "run", refused)
    events = Recorder()
    assert flow_over(tmp_path, home).run(events) is True
    row = events.landed[ITEM_NAMES.index(LOGIN_ITEM)]
    assert row[1] == "done"
    assert not mac.agent.AGENT_PLIST.exists()
    assert not mac.agent.AGENT_LOG.exists()


def test_a_failed_item_is_named_and_the_run_continues(
    ground, tmp_path
) -> None:
    """The continuation rule (#1460): a limactl that refuses the
    deletion fails the VM's row alone — the shims, the app's
    files, and the config checkbox's item still ran, the answer
    is not ok, and the summary names the VM as what remains by
    hand."""
    home, config = ground
    plant(home, config)
    runner = fake_runner(tmp_path, fail_delete=True)
    flow = UninstallFlow(runner=runner, remove_config=True)
    events = Recorder()
    assert flow.run(events) is False
    assert events.landed[ITEM_NAMES.index(VM_ITEM)][1] == "failed"
    assert events.landed[ITEM_NAMES.index(APP_FILES_ITEM)][1] == "done"
    assert events.landed[ITEM_NAMES.index(CONFIG_ITEM)][1] == "done"
    assert (home / "Library" / "Application Support" / "msks").exists() is (
        False
    )
    summary = events.ended
    assert summary is not None
    assert "remains" in summary[1]
    assert "by hand" in summary[1]
    assert (home / ".lima" / "msksd").exists()  # the failure's own proof


def test_a_limactl_the_host_refuses_to_exec_fails_the_row_and_continues(
    ground, tmp_path
) -> None:
    """The continue-past-failure contract over the exec arm
    (#1460): a limactl the host refuses to execute (a file with
    no exec bit, a truncated download) fails the VM's row alone
    — the later items still ran, flow_finished fires with the
    by-hand summary, and the VM's tree stands."""
    home, config = ground
    plant(home, config)
    flow = UninstallFlow(
        runner=fake_runner(tmp_path, exec_refusal=True), remove_config=True
    )
    events = Recorder()
    assert flow.run(events) is False
    row = events.landed[ITEM_NAMES.index(VM_ITEM)]
    assert row[1] == "failed"
    assert "cannot execute" in row[2]
    assert "by hand" in row[2]
    assert events.landed[ITEM_NAMES.index(APP_FILES_ITEM)][1] == "done"
    assert events.landed[ITEM_NAMES.index(CONFIG_ITEM)][1] == "done"
    summary = events.ended
    assert summary is not None
    assert VM_ITEM in summary[1]
    assert (home / ".lima" / "msksd").exists()


def test_the_missing_bundled_limactl_is_the_apps_own_refusal(
    ground, tmp_path
) -> None:
    """The app's own word (#1460): a bundled limactl that has
    gone missing (the app dragged to the Trash mid-session)
    refuses with the re-install remedy and the by-hand removal
    of ``~/.lima/msksd``, never the CLI's brew word."""
    home, _config = ground
    plant(home, _config)
    flow = UninstallFlow(runner=FakeRunner("/gone/limactl"))
    events = Recorder()
    assert flow.run(events) is False
    row = events.landed[ITEM_NAMES.index(VM_ITEM)]
    assert row[1] == "failed"
    assert "re-install the app" in row[2]
    assert str(home / ".lima" / "msksd") in row[2]
    assert "brew" not in row[2]


def test_the_config_tree_keeps_foreign_files_and_names_them(
    ground, tmp_path
) -> None:
    """The config arm's border (#1460): a file the app never
    wrote under the config tree stays, the directory stays with
    it, and the row's note names both."""
    home, config = ground
    plant(home, config)
    (config / "mine.txt").write_text("the operator's own")
    events = Recorder()
    assert flow_over(tmp_path, home, remove_config=True).run(events) is True
    assert (config / "mine.txt").read_text() == "the operator's own"
    assert config.exists()
    row = events.landed[ITEM_NAMES.index(CONFIG_ITEM)]
    assert "other files" in row[2]
    assert str(config) in row[2]


def test_the_workspaces_host_share_folders_stay(ground, tmp_path) -> None:
    """The acceptance (#1460): the workspaces' mounted folders
    under the home — the host shares — keep their files through
    the removal, and the summary names them as staying."""
    home, _config = ground
    plant(home, _config)
    share = home / "msks-shares" / "w1"
    share.mkdir(parents=True)
    (share / "a file").write_text("the operator's work")
    events = Recorder()
    assert flow_over(tmp_path, home).run(events) is True
    assert (share / "a file").read_text() == "the operator's work"
    assert any("mounted folders" in line for line in kept_lines())
    summary = events.ended
    assert summary is not None
    assert "mounted folders" in summary[1]


def test_the_summary_names_the_shell_install_and_the_app(
    ground, tmp_path
) -> None:
    """The kept lines (#1460): every summary names ``/opt/msks``
    and the brew links as the shell install's with the CLI's
    ``--uninstall`` for them, and says the app itself stays for
    the Trash."""
    home, _config = ground
    events = Recorder()
    flow_over(tmp_path, home).run(events)
    summary = events.ended
    assert summary is not None
    assert "/opt/msks" in summary[1]
    assert "msks-setup-macos-host --uninstall" in summary[1]
    assert "Trash" in summary[1]


def test_a_second_run_skips_every_absent_item(ground, tmp_path) -> None:
    """The idempotence (#1460): a removal over a machine the
    removal already cleaned answers every row as a skip and
    finishes ok — the repeated action is a report, never a
    refusal."""
    home, config = ground
    plant(home, config)
    flow_over(tmp_path, home, remove_config=True).run(Recorder())
    events = Recorder()
    assert flow_over(tmp_path, home, remove_config=True).run(events) is True
    assert all(row[1] == "skipped" for row in events.landed)
    assert events.landed[ITEM_NAMES.index(VM_ITEM)][2] == "no VM stands"


def test_a_stop_mid_removal_cancels_cleanly(ground, tmp_path) -> None:
    """The close path (#1460): a stop flag the runner answers
    mid-command cancels the flow at the VM's row — the rows
    after it never ran, the answer is not ok, and the summary
    names the item that stopped."""
    home, config = ground
    plant(home, config)
    runner = fake_runner(tmp_path)
    runner.stop = lambda: True
    flow = UninstallFlow(runner=runner)
    events = Recorder()
    assert flow.run(events) is False
    assert events.landed[ITEM_NAMES.index(LOGIN_ITEM)][1] == "done"
    assert len(events.landed) == 1
    summary = events.ended
    assert summary is not None
    assert "stopped at" in summary[1]
    assert VM_ITEM in summary[1]
    assert (home / "Library" / "Application Support" / "msks").exists()


def test_tree_size_walks_the_tree_and_tolerates_the_unreadable(
    ground, tmp_path
) -> None:
    """The size probe: a tree sums its files' own sizes, a file
    answers its own, a missing path answers nothing, and a
    piece the walk cannot stat (a dangling symlink) sums
    nothing — the size is advisory, never a refusal."""
    home, _config = ground
    tree = home / "tree"
    tree.mkdir()
    (tree / "one").write_text("x" * 100)
    (tree / "sub").mkdir()
    (tree / "sub" / "two").write_text("y" * 50)
    assert uninstall.tree_size(tree) == 150
    assert uninstall.tree_size(tree / "one") == 100
    assert uninstall.tree_size(home / "gone") == 0
    (tree / "dangling").symlink_to(tree / "gone-target")
    assert uninstall.tree_size(tree) == 150


def test_the_flow_builds_its_own_runner_from_the_bundle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flow's own construction: no runner named means the
    app's shape — the bundle's limactl when one stands behind
    the run, PATH's own outside one (the CLI's own way)."""
    monkeypatch.setattr(
        uninstall.appflow, "bundled_limactl", lambda: "/bundled/limactl"
    )
    assert UninstallFlow().runner.limactl == "/bundled/limactl"
    monkeypatch.setattr(uninstall.appflow, "bundled_limactl", lambda: None)
    assert UninstallFlow().runner.limactl is None


def test_a_refusing_filesystem_fails_the_row_by_name(ground, tmp_path) -> None:
    """The refusal shape (#1460): a filesystem that refuses the
    removal (a read-only LaunchAgents directory) fails the login
    item's row with its by-hand word, and the run's answer names
    it while the later rows still ran."""
    home, _config = ground
    plant(home, _config)
    agents = mac.agent.AGENT_PLIST.parent
    agents.chmod(0o500)
    try:
        events = Recorder()
        assert flow_over(tmp_path, home).run(events) is False
        row = events.landed[ITEM_NAMES.index(LOGIN_ITEM)]
        assert row[1] == "failed"
        assert "by hand" in row[2]
        assert events.landed[ITEM_NAMES.index(APP_FILES_ITEM)][1] == "done"
    finally:
        agents.chmod(0o700)


# --- the window -------------------------------------------------------

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from msks.client.gui.uninstall import (  # noqa: E402
    CONFIG_LABEL,
    CONFIG_NOTE,
    TITLE,
    TYPED_LABEL,
    RemoveDialog,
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
def window(qapp, ground, tmp_path) -> RemoveDialog:
    """One dialog over the faked ground and the fake runner —
    its confirmation page painted from the standing install."""
    home, config = ground
    plant(home, config)
    return RemoveDialog(flow=flow_over(tmp_path, home))


def test_the_dialog_lists_every_item_with_path_and_size(
    window: RemoveDialog,
) -> None:
    """The confirmation page (#1460): the window's title, one
    line per plan item carrying its path, the VM's warning under
    its row, and the kept lines — everything named before
    anything is deleted."""
    texts = [label.text() for label in window.plan_labels]
    warns = [label.text() for label in window.warning_labels]
    assert window.windowTitle() == TITLE
    assert len(texts) == len(ITEM_NAMES)
    assert any(str(mac.agent.AGENT_PLIST) in text for text in texts)
    assert any("workspace" in text for text in warns)
    assert "/opt/msks" in window.kept_label.text()
    assert "Trash" in window.kept_label.text()


def test_the_typed_name_gates_the_remove_button(window: RemoveDialog) -> None:
    """The destructive confirmation (#1460): Remove stands dark
    until the field reads the VM's own name — a near miss or an
    empty field never arms it, because the workspace disks go
    with the VM."""
    assert window.remove.isEnabled() is False
    window.typed.setText("msks")
    assert window.remove.isEnabled() is False
    window.typed.setText("MSKSD")
    assert window.remove.isEnabled() is False
    window.typed.setText("msksd")
    assert window.remove.isEnabled() is True
    window.typed.setText("")
    assert window.remove.isEnabled() is False
    assert TYPED_LABEL.startswith("Type msksd")


def test_the_config_checkbox_stands_off_with_its_note(
    window: RemoveDialog,
) -> None:
    """The checkbox (#1460): off by default with its note naming
    the CLI that may still use the tree, and its flip lands in
    the flow before the thread starts — the wiring the arm
    answers, never the thread itself (a begun thread runs the
    whole removal; the wiring is all this test needs)."""
    assert window.config.isChecked() is False
    assert window.config.text() == CONFIG_LABEL
    assert window.config_note.text() == CONFIG_NOTE
    window.config.setChecked(True)
    window.arm()
    assert window.flow.remove_config is True
    assert window.flow.runner.stop is not None
    assert window.flow.runner.stop() is False  # the unset cancel


def test_the_dialog_runs_the_removal_on_a_thread_and_closes(
    qapp, window: RemoveDialog
) -> None:
    """The worker arc: begin() drives the flow on a thread, the
    events cross as queued signals (the rows paint as the loop
    processes them, the limactl line streaming into the
    detail), the summary lands, and the one button turns Close
    — which accepts the dialog."""
    window.typed.setText("msksd")  # the gate begin holds at the source
    window.begin()
    assert window.worker_thread is not None
    window.worker_thread.join(timeout=30)
    for _ in range(200):
        qapp.processEvents()
        if window.landed:
            break
    assert window.landed is True
    assert window.succeeded is True
    assert "Trash" in window.detail.toPlainText()
    assert "delete -f msksd" in window.detail.toPlainText()
    assert window.action.text() == "Close"
    window.on_action()
    assert window.result() == QtWidgets.QDialog.DialogCode.Accepted


def test_a_raising_flow_is_named_not_a_silent_thread(
    qapp, window: RemoveDialog
) -> None:
    """The worker thread's own rule: a flow that raises ends the
    run as a failure the window names in its detail — never a
    thread that dies silent with the window waiting."""

    def boom(events) -> bool:
        raise RuntimeError("kaboom")

    window.flow.run = boom
    window.typed.setText("msksd")
    window.begin()
    assert window.worker_thread is not None
    window.worker_thread.join(timeout=30)
    for _ in range(200):
        qapp.processEvents()
        if window.landed:
            break
    assert window.landed is True
    assert window.succeeded is False
    assert "internal error" in window.detail.toPlainText()
    assert "kaboom" in window.detail.toPlainText()


def test_the_dialog_paints_the_rows_as_they_land(
    qapp, window: RemoveDialog
) -> None:
    """The rows' arc: an item starting turns its glyph running,
    landing done checks it with the note beside it, and a
    refusal paints the cross with its by-hand word in the
    detail."""
    from msks.client.gui.uninstall import DONE, FAILED, RUNNING, RUNNING_WORD

    window.on_started(LOGIN_ITEM)
    assert window.rows[LOGIN_ITEM].glyph.text() == RUNNING
    assert window.rows[LOGIN_ITEM].note.text() == RUNNING_WORD
    window.on_line("deleting the VM")
    assert "deleting the VM" in window.detail.toPlainText()
    window.on_done(LOGIN_ITEM, mac.Outcome.DONE, "removed the pair")
    assert window.rows[LOGIN_ITEM].glyph.text() == DONE
    assert window.rows[LOGIN_ITEM].note.text() == "removed the pair"
    window.on_done(VM_ITEM, mac.Outcome.FAILED, "remove it by hand")
    assert window.rows[VM_ITEM].glyph.text() == FAILED
    assert window.rows[VM_ITEM].note.text() == "remove it by hand"


def test_the_dialog_close_sets_the_stop_flag(window: RemoveDialog) -> None:
    """The close path: reject() sets the cancel flag the runner
    polls, so a close mid-removal terminates the running
    command — the flow's own stop contract."""
    window.reject()
    assert window.cancel.is_set()


def test_the_cancel_button_closes_while_the_removal_runs(
    window: RemoveDialog,
) -> None:
    """The one button's running word: before the flow lands,
    the button cancels — the stop flag set, the dialog closed
    under it, never an accept."""
    window.on_action()
    assert window.cancel.is_set()
    assert window.result() != QtWidgets.QDialog.DialogCode.Accepted


# --- the settings page's button ---------------------------------------


def test_the_settings_page_seats_the_remove_button_on_darwin(
    qt, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Settings page's own button (#1460): on the Mac it
    stands right of the stretch in the button row, and its click
    opens the removal window over the page's window — the modal
    loop owned by the page, the dialog released after it."""

    from msks.client.gui import settingspage

    monkeypatch.setattr(sys, "platform", "darwin")
    built: list = []

    class StubDialog:
        def __init__(self, parent) -> None:
            built.append(parent)

        def exec(self) -> int:
            return 0

        def deleteLater(self) -> None:
            built.append("released")

    monkeypatch.setattr(settingspage, "RemoveDialog", StubDialog)
    conf = launched(qt)
    held, _fake = controller(qt, conf.doc)
    page = settingspage.SettingsPage(held, conf)
    assert page.remove_button is not None
    assert page.remove_button.text() == settingspage.REMOVE_LABEL
    page.remove_button.click()
    assert built == [page.window(), "released"]


def test_the_settings_page_has_no_remove_button_elsewhere(
    qt, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every other platform's page: the button never seats — the
    removal is the macOS app's own action, and a Linux or
    Windows window never shows it."""

    from msks.client.gui import settingspage

    monkeypatch.setattr(sys, "platform", "linux")
    conf = launched(qt)
    held, _fake = controller(qt, conf.doc)
    page = settingspage.SettingsPage(held, conf)
    assert page.remove_button is None
