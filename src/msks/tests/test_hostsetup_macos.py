"""The macOS host setup (#676): the tool that takes a Mac to a
running msksd-VM.

Covers the host check's refusals (the platform, the Silicon, the
Lima floor with its remedies, the brew self-install's arms), the
instance config (the shipped template plus the port forward this
tool owns — the forward a run without ``--port`` adopts, #699),
the bootstrap
script's contract with the config and unit it writes, the token's
survival across reruns, the verify pass's any-answer and
chain-proof shapes, the preset's two shapes (the config line
when the file on disk reaches the daemon, the exports and the
paste hint when it does not), the check rows'
refusals, and the two subprocess seams' failure tails — against
one fake at ``subprocess.run`` (the whole tool is subprocesses;
the fakes answer at that boundary so every real body runs).
"""

import argparse
import grp
import json
import os
import pwd
import shlex
import subprocess
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from msks.client import hostsetup_macos as mac
from msks.server import hostsetup_macos as cli
from msks.server.doctor.checks import NFQ_LOAD_SOURCE
from msks.server.hostsetup import CONFIG_FILE
from msks.server.hostsetup import venv as host_venv
from msks.server.hostsetup_macos import dictation
from msks.spec import hosts as spec_hosts


def patch_phase(
    monkeypatch: pytest.MonkeyPatch, name: str, value: object
) -> None:
    """Patch *name* on every hostsetup_macos submodule that carries it.

    The split package binds each phase helper in the submodule that
    defines or imports it, so a patch on the package root reaches
    nothing a phase calls; walking SUBMODULES with ``raising=False``
    rebinds every copy the phases see."""
    for sub in (*mac.SUBMODULES, *cli.SUBMODULES):
        monkeypatch.setattr(sub, name, value, raising=False)
    monkeypatch.setattr(mac, name, value, raising=False)
    monkeypatch.setattr(cli, name, value, raising=False)


# --- the one fake: subprocess.run -------------------------------------


class FakeProcesses:
    """Answers at the subprocess boundary: a table of command
    prefixes to outputs, a table of commands that fail, and a
    table of in-VM scripts to outputs (vm_shell sends the script
    on stdin)."""

    def __init__(self):
        self.listing = '[{"name":"msksd","status":"Running"}]'
        self.version = "limactl version 2.2.1"
        self.fail: list[str] = []
        self.fail_output: dict = {}
        self.absent: list[str] = []
        self.absent_first: list[str] = []
        self.vm: dict[str, str] = {}
        self.vm_fail: str | None = None
        self.calls: list[list[str]] = []
        # The host venv phase's dial (#1118): the msks version
        # the shared venv's probe answers (None answers absent
        # or broken — the create step's cue).
        self.host_venv_msks: str | None = None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeProcesses:
        monkeypatch.setattr(mac.subprocess, "run", self._run)
        return self

    def _run(self, command, **_kwargs):
        self.calls.append(command)
        script = _kwargs.get("input")
        if script is not None:
            if self.vm_fail is not None and self.vm_fail in script:
                return completed(1, "", "boom: the VM said no")
            for needle, out in self.vm.items():
                if needle in script:
                    return completed(0, out, "")
            return completed(0, "", "")
        joined = " ".join(command)
        for missing in self.absent:
            if missing in joined:
                raise FileNotFoundError(
                    2, "No such file or directory", missing
                )
        for missing in list(self.absent_first):
            if missing in joined:
                self.absent_first.remove(missing)
                raise FileNotFoundError(
                    2, "No such file or directory", missing
                )
        for bad, output in self.fail_output.items():
            if bad in joined:
                return completed(1, "", output)
        if command[:2] == ["sudo", "rmdir"]:
            # The uninstall mirror's privileged step (#1248): the
            # fake answers with the filesystem the real rmdir
            # would — an emptied directory leaves, anything else
            # fails — granting itself the write on the parent the
            # real sudo carries (the relocated tree's parent
            # stands in for root-owned /opt, and the arm must take
            # the root off it either way).
            path = Path(command[2])
            try:
                mode = path.parent.stat().st_mode & 0o777
                try:
                    path.parent.chmod(mode | 0o200)
                    os.rmdir(path)
                    return completed(0, "", "")
                finally:
                    path.parent.chmod(mode)
            except OSError as exc:
                return completed(1, "", f"rmdir: {exc.strerror}\n")
        if Path(command[0]).name == "limactl" and command[1:2] == [
            "--version"
        ]:
            # The version word answers whatever limactl head ran —
            # PATH's own or a caller's bundled binary (#1455's
            # runner) — so the app-path tests drive the same arm.
            return completed(0, self.version + "\n", "")
        if Path(command[0]).name == "limactl" and command[1:2] == ["list"]:
            return completed(0, self.listing, "")
        if command[0].endswith("/venv/bin/python"):
            # The host venv's probes (#1118): the installed msks
            # the venv holds, and the interpreter's own word.
            if any("importlib.metadata" in arg for arg in command):
                if self.host_venv_msks is None:
                    return completed(1, "", "no module named msks\n")
                return completed(0, f"{self.host_venv_msks}\n", "")
            return completed(0, "Python 3.14.10\n", "")
        if Path(command[0]).name == "uv" and command[1:2] == ["pip"]:
            # The wheel's install lands: the probe answers the
            # tool's own version from here on.
            self.host_venv_msks = mac.vm_version()
        return completed(0, "", "")


def completed(rc: int, out: str, err: str) -> subprocess.CompletedProcess:
    """The shape run() and vm_shell() read."""
    return subprocess.CompletedProcess([], rc, out, err)


def write_forward(home: Path, host_port: int) -> None:
    """The instance config Lima wrote at creation, carrying the
    daemon's forward — the file ``forward_host_port`` reads."""
    lima = home / ".lima" / mac.VM_NAME
    lima.mkdir(parents=True)
    (lima / "lima.yaml").write_text(
        f"portForwards:\n- guestPort: {mac.VM_PORT}\n"
        '  guestIP: "127.0.0.1"'
        f"\n  hostPort: {host_port}\n"
    )


def write_sizing(home: Path, host_port: int, sizing: str = "") -> None:
    """The instance config with the sizing lines beside the
    forward — the file ``instance_shape`` reads (#721); the
    defaults mirror the shipped template's own three lines."""
    body = sizing or "cpus: 4\nmemory: 8GiB\ndisk: 60GiB\n"
    lima = home / ".lima" / mac.VM_NAME
    lima.mkdir(parents=True, exist_ok=True)
    (lima / "lima.yaml").write_text(
        body + f"portForwards:\n- guestPort: {mac.VM_PORT}\n"
        '  guestIP: "127.0.0.1"'
        f"\n  hostPort: {host_port}\n"
    )


@pytest.fixture
def procs(monkeypatch: pytest.MonkeyPatch) -> FakeProcesses:
    fake = FakeProcesses()
    fake.install(monkeypatch)
    fake.vm = {
        # The bootstrap script's version probe (#706): the whole
        # script answers with the word the probe's $() captures —
        # first in the map, so the other needles (answers for the
        # later one-liner probes) keep their own scripts.
        "importlib.metadata": f"{mac.vm_version()}\n",
        "msks-ca.pem": "-----BEGIN CERTIFICATE-----\nxyz\n"
        "-----END CERTIFICATE-----\n",
        "bootstrap-token": "the-token\n",
        "nVHE|nv: [0-9]+ coarse": (
            "kvm [1]: nv: 554 coarse grained trap handlers\n"
        ),
        "dpkg -s virtiofsd": "present\n",
        # #1440: the NFQUEUE soname-load probe answers ok — the
        # script carries the soname the doctor's probe dlopens.
        "libnetfilter_queue.so.1": "ok\n",
    }
    return fake


@pytest.fixture
def venv_tree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The host venv phase's tree, relocated (#1118): the shared
    paths under tmp_path, a uv the phase's probe finds, and a
    wheel of this tool's own version in hand — a test run never
    touches the host's real /opt/msks."""
    root = tmp_path / "opt" / "msks"
    paths = {
        "VENV_ROOT": str(root),
        "VENV_DIR": str(root / "venv"),
        "VENV_BIN": str(root / "venv" / "bin"),
        "VENV_PYTHON": str(root / "venv" / "bin" / "python"),
        "VENV_MARKER": str(root / "venv" / "pyvenv.cfg"),
        "UV_VENV": str(root / "uv"),
        "UV_PYTHON": str(root / "uv" / "bin" / "python"),
        "UV_BIN": str(root / "uv" / "bin" / "uv"),
        "PYTHON_INSTALL_DIR": str(root / "python"),
    }
    for name, value in paths.items():
        # The shared phase's own globals, and the mac submodules'
        # imported copies (hostvenv's ensure_shared_root, links'
        # client_sibling) — both arms resolve the same tree.
        monkeypatch.setattr(host_venv, name, value)
        patch_phase(monkeypatch, name, value)
    monkeypatch.setattr(
        host_venv,
        "which",
        lambda tool: str(root / "uv" / "bin" / "uv") if tool == "uv" else None,
    )
    builds = tmp_path / "builds"
    builds.mkdir()
    (builds / f"msks-{mac.vm_version()}-py3-none-any.whl").write_bytes(
        b"PK\x03\x04"
    )
    return tmp_path


def wheel_in_hand(tree: Path) -> str:
    """The build in hand the full runs ride (#1118): a wheel of
    this tool's own version, under the relocated tree."""
    return str(tree / "builds" / f"msks-{mac.vm_version()}-py3-none-any.whl")


@pytest.fixture
def client_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, venv_tree: Path
) -> Path:
    """The client's config tree and the agent's paths, relocated:
    the entry paths write these, and a test run must never reach
    the operator's real files."""
    monkeypatch.setenv("MSKSC_CONFIG_DIR", str(tmp_path / "config"))
    patch_phase(monkeypatch, "MAC_CA", tmp_path / "config" / "ca.pem")
    patch_phase(monkeypatch, "MAC_TOKEN", tmp_path / "config" / "vm.token")
    patch_phase(
        monkeypatch, "AGENT_PLIST", tmp_path / "LaunchAgents" / "agent.plist"
    )
    patch_phase(monkeypatch, "AGENT_LOG", tmp_path / "Logs" / "agent.log")
    # The client links' surfaces (#719, #734): the brew-prefix
    # paths, the siblings, and the uninstall sweep's fallback
    # dirs all relocate under tmp_path — a test run never
    # reaches the host's brew prefix or /usr/local, and both
    # links stand already-made so the check rows answer green.
    brew_bin = tmp_path / "brewbin"
    brew_bin.mkdir()
    sibling = brew_bin / "msks-sibling"
    sibling.write_text("#!/bin/sh\n")
    for command in cli.CLIENT_COMMANDS:
        (brew_bin / command).symlink_to(sibling)
    patch_phase(
        monkeypatch,
        "client_link_path",
        lambda runner, command: str(brew_bin / command),
    )
    patch_phase(monkeypatch, "client_sibling", lambda command: str(sibling))
    patch_phase(
        monkeypatch,
        "FALLBACK_BREW_BINS",
        (str(tmp_path / "fb1"), str(tmp_path / "fb2")),
    )
    # The dictation phase's surfaces (#1216): the shims' dir and
    # the engine probe relocate under tmp_path — a test run
    # never brews and never reaches the host's brew prefix, and
    # the shims stand already-made so the check row answers
    # green.
    for name in cli.SHIM_NAMES:
        shim = brew_bin / name
        shim.write_text(f"#!/bin/sh\n# {cli.SENTINEL}\n")
        shim.chmod(0o755)
    patch_phase(monkeypatch, "dictation_bin_dir", lambda runner: str(brew_bin))
    patch_phase(monkeypatch, "missing_engines", lambda: [])
    return tmp_path


# --- the host check ---------------------------------------------------


def test_the_platform_refusals(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    monkeypatch.setattr(mac.sys, "platform", "linux")
    with pytest.raises(mac.MacSetupError, match="runs on macOS"):
        mac.check_host(mac.Runner())
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="x86_64")
    )
    with pytest.raises(mac.MacSetupError, match="Apple Silicon"):
        mac.check_host(mac.Runner())


def test_a_missing_lima_installs_through_brew(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    """#699: a Lima the Mac does not carry — limactl raises
    FileNotFoundError, a stock Mac's answer, not a nonzero exit —
    installs through brew, then the floor check reads the
    installed version."""
    procs.absent_first = ["limactl"]
    monkeypatch.setattr(
        mac.shutil, "which", lambda name: "/opt/homebrew/bin/brew"
    )
    assert mac.require_lima(mac.Runner()) == "2.2.1"
    assert any(c[:2] == ["brew", "install"] for c in procs.calls)


def test_a_mac_without_brew_names_the_homebrew_line(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    """The install step refuses on a Mac without brew — the tool
    installs through brew, never around it."""
    procs.absent = ["limactl"]
    monkeypatch.setattr(mac.shutil, "which", lambda name: None)
    with pytest.raises(mac.MacSetupError, match="brew.sh"):
        mac.require_lima(mac.Runner())
    assert not any(c[:2] == ["brew", "install"] for c in procs.calls)


def test_a_lima_the_install_leaves_unfindable_names_the_fresh_shell(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    """A brew install that leaves limactl off this shell's PATH
    (brew's bin dir joined PATH only in fresh shells) names the
    fresh-shell remedy, never a bare floor refusal."""
    procs.absent = ["limactl"]
    monkeypatch.setattr(
        mac.shutil, "which", lambda name: "/opt/homebrew/bin/brew"
    )
    with pytest.raises(mac.MacSetupError, match="fresh shell"):
        mac.require_lima(mac.Runner())


def test_a_broken_limactl_refuses_by_name_without_installing(
    procs: FakeProcesses,
) -> None:
    """A limactl that is present but answers nonzero is a broken
    install — the refusal carries the command's tail, and another
    brew install is never the remedy."""
    procs.fail_output = {"limactl --version": "state is corrupt"}
    with pytest.raises(mac.MacSetupError, match="state is corrupt"):
        mac.require_lima(mac.Runner())
    assert not any(c[:2] == ["brew", "install"] for c in procs.calls)


@pytest.mark.parametrize(
    ("version", "refuses"),
    [
        ("2.2.1", False),
        ("2.3.0", False),
        ("2.1.0", True),
    ],
)
def test_the_lima_floor(
    procs: FakeProcesses, version: str, refuses: bool
) -> None:
    procs.version = f"limactl version {version}"
    if refuses:
        with pytest.raises(mac.MacSetupError, match="upgrade"):
            mac.require_lima(mac.Runner())
    else:
        assert mac.require_lima(mac.Runner()) == version


def test_a_failed_run_without_a_tail_still_names_the_command(
    procs: FakeProcesses,
) -> None:
    """A failing command whose stderr is empty (or runs uncaptured)
    refuses naming the command alone — the no-tail arm."""
    procs.fail_output = {"limactl list": ""}
    with pytest.raises(mac.MacSetupError, match="`limactl list"):
        mac.Runner().run(["limactl", "list", "--json"], capture=True)


def test_a_failed_run_carries_the_tail(procs: FakeProcesses) -> None:
    procs.fail_output = {"limactl list": "the daemon is angry"}
    with pytest.raises(mac.MacSetupError, match="the daemon is angry"):
        mac.Runner().run(["limactl", "list", "--json"], capture=True)


def test_a_failed_vm_command_carries_its_tail(
    procs: FakeProcesses,
) -> None:
    procs.vm_fail = "apt-get"
    with pytest.raises(mac.MacSetupError, match="the VM said no"):
        mac.Runner().shell("apt-get install nothing")


# --- the instance config ----------------------------------------------


def test_the_instance_config_appends_the_forward() -> None:
    """The shipped template rides whole — the share roots under
    the reserved prefix, vz, nested virtualization — and the one
    piece this tool owns appends: the port forward, both
    loopbacks, the course VM's verified shape."""
    document = mac.instance_yaml(mac.PORT)
    assert "mountPoint: /mnt/msks/Users/{{.User}}" in document
    assert "nestedVirtualization: true" in document
    assert f"guestPort: {mac.VM_PORT}" in document
    assert document.rstrip().endswith(
        f'hostPort: {mac.PORT}\n  hostIP: "127.0.0.1"'
    )


def test_the_vm_is_created_started_or_left_alone(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    for listing, expect_start in (
        ('[{"name":"other"}]', "creating"),
        ('[{"name":"msksd","status":"Stopped"}]', "starting"),
        ('[{"name":"msksd","status":"Running"}]', None),
    ):
        procs.calls.clear()
        procs.listing = listing
        patch_phase(monkeypatch, "say", lambda _message: None)
        patch_phase(monkeypatch, "forward_host_port", lambda name: None)
        # With no --port and no readable forward, every arm returns
        # the tool's default — the run's port for the phases after.
        assert mac.ensure_vm(mac.Runner()) == mac.PORT
        starts = [c for c in procs.calls if c[1] == "start"]
        if expect_start is None:
            assert not starts
        else:
            assert starts


# --- the sizing flags (#721) -----------------------------------------


def test_the_instance_config_renders_the_flagged_sizing() -> None:
    """The flags render over the template's own three lines at
    creation — the forward still appends after them."""
    document = mac.instance_yaml(
        mac.PORT, {"cpus": 8, "memory": 16, "disk": 200}
    )
    assert "cpus: 8" in document
    assert "memory: 16GiB" in document
    assert "disk: 200GiB" in document
    assert "cpus: 4" not in document
    assert "disk: 60GiB" not in document
    assert f"guestPort: {mac.VM_PORT}" in document


def test_creation_carries_the_flagged_sizing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The create branch renders the flagged sizing into the
    instance config limactl starts from."""

    class Reading(FakeProcesses):
        def __init__(self):
            super().__init__()
            self.rendered = ""

        def _run(self, command, **kwargs):
            out = super()._run(command, **kwargs)
            if command[:2] == ["limactl", "start"] and len(command) == 5:
                self.rendered = Path(command[4]).read_text()
            return out

    reading = Reading().install(monkeypatch)
    assert isinstance(reading, Reading)  # install answers the fake itself
    patch_phase(monkeypatch, "say", lambda _message: None)
    monkeypatch.setattr(mac.Path, "home", lambda: tmp_path)
    reading.listing = ""
    assert mac.ensure_vm(mac.Runner(), shape={"disk": 200}) == mac.PORT
    assert "disk: 200GiB" in reading.rendered


@pytest.mark.parametrize(
    "flag,value,floor",
    [("--cpus", 1, 2), ("--memory", 3, 4), ("--disk", 19, 20)],
)
def test_below_floor_flags_refuse_by_name(
    flag: str, value: int, floor: int
) -> None:
    """The floors refuse at validation time — before the host
    check, the install, or the VM — naming the floor and the
    flag's own value."""
    args = cli.parse_args([flag, str(value)])
    with pytest.raises(mac.MacSetupError) as raised:
        cli.validate_shape(cli.shape_from_args(args))
    assert str(floor) in str(raised.value)
    assert str(value) in str(raised.value)


def test_the_floors_check_every_flag_in_one_run() -> None:
    """A run carrying several flags checks them all: the passing
    ones fall through, and the first one below its floor refuses
    with that flag's own floor."""
    args = cli.parse_args(["--cpus", "8", "--memory", "3"])
    with pytest.raises(mac.MacSetupError, match="--memory 3"):
        cli.validate_shape(cli.shape_from_args(args))


def test_a_rerun_with_equal_values_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path: Path
) -> None:
    """The no-op: flags equal to the instance's own sizing run no
    stop, edit, or start — safe in scripts and in cron."""
    says = []
    patch_phase(monkeypatch, "say", says.append)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    write_sizing(home, 8661)
    procs.listing = '[{"name":"msksd","status":"Running"}]'
    assert mac.ensure_vm(mac.Runner()) == 8661
    assert (
        mac.ensure_vm(mac.Runner(), shape={"cpus": 4, "memory": 8, "disk": 60})
        == 8661
    )
    assert not [c for c in procs.calls if c[1] in ("stop", "edit", "start")]


def test_a_changed_value_stops_edits_and_starts(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path: Path
) -> None:
    """A changed value stops the running VM, edits the instance
    with only the changed flags, and starts it again — the say
    line names the restart's workspace consequence."""
    says = []
    patch_phase(monkeypatch, "say", says.append)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    write_sizing(home, 8661)
    procs.listing = '[{"name":"msksd","status":"Running"}]'
    assert (
        mac.ensure_vm(
            mac.Runner(), shape={"cpus": 8, "memory": 8, "disk": 200}
        )
        == 8661
    )
    assert [c for c in procs.calls if c[:2] == ["limactl", "edit"]] == [
        ["limactl", "edit", "msksd", "--cpus", "8", "--disk", "200"]
    ]
    verbs = [c[1] for c in procs.calls if c[0] == "limactl"]
    assert verbs.index("stop") < verbs.index("edit") < verbs.index("start")
    assert any("restarts" in message for message in says)


def test_a_stopped_vm_skips_the_stop(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path: Path
) -> None:
    """A stopped VM takes the edit and the start without the
    stop — there is nothing to stop — and exactly one start: the
    apply's own, with the ensure pass standing down after it."""
    patch_phase(monkeypatch, "say", lambda _message: None)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    write_sizing(home, 8661)
    procs.listing = '[{"name":"msksd","status":"Stopped"}]'
    assert mac.ensure_vm(mac.Runner(), shape={"disk": 200}) == 8661
    assert [
        c[1:] for c in procs.calls if c[0] == "limactl" and c[1] != "list"
    ] == [
        ["edit", "msksd", "--disk", "200"],
        ["start", "msksd"],
    ]


def test_a_disk_shrink_refuses_naming_both_sizes(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path: Path
) -> None:
    """The disk only grows: a smaller value refuses naming the
    current and the requested sizes, with the reclaim remedy —
    never a stop or an edit."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    write_sizing(home, 8661)
    procs.listing = '[{"name":"msksd","status":"Running"}]'
    with pytest.raises(mac.MacSetupError, match="60 GiB") as raised:
        mac.ensure_vm(mac.Runner(), shape={"disk": 40})
    assert "40" in str(raised.value)
    assert "msks storage" in str(raised.value)
    assert not [c for c in procs.calls if c[1] in ("stop", "edit")]


def test_shape_flags_without_a_readable_sizing_refuse(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path: Path
) -> None:
    """A rerun's flags need the instance's own sizing (the
    grow-only rule reads it); a config without the sizing lines
    refuses naming the file instead of guessing."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    write_forward(home, 8661)  # the forward, none of the sizing lines
    procs.listing = '[{"name":"msksd","status":"Running"}]'
    with pytest.raises(mac.MacSetupError, match="lima.yaml"):
        mac.ensure_vm(mac.Runner(), shape={"cpus": 8})


def test_shape_flags_without_an_instance_config_refuse(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path: Path
) -> None:
    """A home without the instance config at all — the unreadable
    read — refuses the same way, never a traceback."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)  # no .lima tree
    procs.listing = '[{"name":"msksd","status":"Running"}]'
    with pytest.raises(mac.MacSetupError, match="could not be read"):
        mac.ensure_vm(mac.Runner(), shape={"memory": 16})


def test_a_port_mismatch_refuses_before_the_resize(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path: Path
) -> None:
    """The port policy is a pure read, so its recreation refusal
    lands before the sizing's stop/edit/start — a mismatched
    --port costs no restart (#721 review)."""
    patch_phase(monkeypatch, "say", lambda _message: None)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    write_sizing(home, 8661)
    procs.listing = '[{"name":"msksd","status":"Running"}]'
    with pytest.raises(mac.MacSetupError, match="limactl delete -f"):
        mac.ensure_vm(mac.Runner(), host_port=8662, shape={"disk": 200})
    assert not [c for c in procs.calls if c[1] in ("stop", "edit", "start")]


def test_the_floors_refuse_before_the_host_check(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    """A below-floor flag refuses before any phase runs — the
    host check included, so a mistyped flag never spends a brew
    install first (#721 review)."""
    checked = []
    patch_phase(
        monkeypatch, "check_host", lambda runner: checked.append("host")
    )
    args = cli.parse_args(["--disk", "5"])
    with pytest.raises(mac.MacSetupError, match="below the floor"):
        cli.run_setup(args)
    assert checked == []


def test_a_failed_edit_names_the_recovery(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path: Path
) -> None:
    """A limactl edit that fails mid-resize leaves the VM
    stopped; the refusal names both the failure and the way back
    (#721 review)."""
    patch_phase(monkeypatch, "say", lambda _message: None)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    write_sizing(home, 8661)
    procs.listing = '[{"name":"msksd","status":"Running"}]'
    procs.fail_output = {"limactl edit": "the edit said no"}
    with pytest.raises(mac.MacSetupError, match="limactl start msksd"):
        mac.ensure_vm(mac.Runner(), shape={"disk": 200})


def test_the_read_only_passes_refuse_the_sizing_flags(capsys) -> None:
    """--check and --uninstall mutate nothing; a sizing flag on
    either is the named refusal, before any phase runs."""
    assert cli.main(["--check", "--disk", "200"]) == 1
    assert cli.main(["--uninstall", "--memory", "16"]) == 1
    assert "sizing flags" in capsys.readouterr().err


def test_the_uninstall_takes_no_wheel(capsys) -> None:
    """#1118: the wheel the uninstall arm would never install
    refuses beside the sizing flags — the tree the wheel targets
    is what --uninstall removes."""
    assert cli.main(["--uninstall", "--wheel", "/builds/w.whl"]) == 1
    assert "--uninstall takes no --wheel" in capsys.readouterr().err


def test_a_root_run_refuses_before_any_phase(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """#1421: a run under sudo refuses before the first side
    effect of every arm, printing the remedy — the phases record
    themselves and stay empty, or a reordered guard would
    reintroduce the bug on a dev Mac: an --uninstall under sudo
    removed the login agent and then died at limactl's root
    refusal, leaving the VM, the client links, the venv, and the
    shims behind."""
    phases: list[str] = []
    for name in ("remove_agent", "check_host", "run_setup"):
        patch_phase(monkeypatch, name, lambda name=name: phases.append(name))
    monkeypatch.setattr(mac.os, "geteuid", lambda: 0)
    for argv in (["--uninstall"], ["--check"], []):
        assert cli.main(argv) == 1
        words = capsys.readouterr().err
        assert "re-run without sudo" in words
        assert "escalates itself for /opt/msks" in words
    assert phases == []


# --- the bootstrap ----------------------------------------------------


def test_the_bootstrap_writes_the_geometry_and_survives_reruns() -> None:
    """The script installs the wheel, writes the config with the
    prefix-mode geometry (the template's reserved prefix, the
    user's home the default allowed root), the unit with
    --config, and keeps the token file across runs — a rerun
    refreshes, never re-mints."""
    script = mac.bootstrap_script(None, "/Users/probe")
    assert "mount_host_mode: prefix" in script
    assert 'mount_host_roots: ["/Users/probe"]' in script
    assert f"port: {mac.VM_PORT}" in script
    assert 'socket: ""' in script
    assert "egress_enabled: true" in script
    # The daemon's tool set, its kernel routing setting, and the
    # pinned VMM — the pieces a workspace start execs or checks.
    assert "nftables iproute2 conntrack" in script
    # #1440: the consent stack's queue library ships with the
    # egress plumbing — interactive and static egress load it at
    # arm time.
    assert "libnetfilter-queue1" in script
    assert "net.ipv4.ip_forward=1" in script
    assert mac.CH_SHA256 in script
    assert mac.CH_URL in script
    assert "bootstrap-token" in script
    assert "if [ ! -s" in script
    assert f"msks=={mac.vm_version()}" in script
    assert "systemctl restart msksd.service" in script
    assert f"--config {mac.VM_CONF}" in script
    # #1227: the config lands under /etc/msks, the daemon's default
    # path shared with the Linux setup tools, and the directory is
    # created ahead of the write (a fresh VM carries none).
    assert mac.VM_CONF == "/etc/msks/msksd.yaml"
    assert mac.VM_CONF == CONFIG_FILE
    assert script.index("mkdir -p /etc/msks\n") < script.index(
        f"cat >{mac.VM_CONF}"
    )
    # The pre-#1227 file in a VM bootstrapped before the move goes.
    assert script.index(f"cat >{mac.VM_CONF}") < script.index(
        "rm -f /etc/msksd.yaml\n"
    )


def test_the_bootstrap_guards_the_installed_pair() -> None:
    """#706 (and #704's shape): the script refuses, with the
    version pair named, when the install landed anything but
    this tool's own version — a dev tree whose pyproject number
    matches an already-released wheel — and again when the
    installed daemon rejects the config the same script writes,
    ahead of the unit restart and its crash loop. Content pins:
    the fake answers whole scripts, so the guards' bash never
    runs in tests — the wording and the ordering are the
    contract."""
    script = mac.bootstrap_script(None, "/Users/probe")
    probe = "print(m.version('msks'))"
    assert probe in script
    assert f'if [ "$installed" != "{mac.vm_version()}" ]' in script
    assert "not this" in script
    # Both refusals carry the same remedy (#706 review): the
    # config half fires in exactly the shape where the version
    # half reads equal (a stale release under the same number).
    assert script.count("pass --wheel") == 2
    assert "can carry the same number" in script
    # The plumbing the wording rides on (#706 review): the parse
    # error's tail lands as the refusal's last stderr line.
    assert "2>/tmp/msksd-config.err" in script
    assert "$(tail -1 /tmp/msksd-config.err)" in script
    assert f"load_settings('{mac.VM_CONF}')" in script
    assert "config this tool" in script
    # Each refusal silences the xtrace before its echo (#712, and
    # #712's family — the download, the checksum, the probe): under
    # `set -x` the exit's own trace is stderr's last line, and
    # vm_shell's tail would carry "+ exit 1" over the message —
    # the shape the refusals exist to name.
    lines = script.splitlines()
    assert sum(1 for line in lines if line.strip() == "set +x") == 5
    phrases = (
        "not this",
        "config this tool",
        "the installed-version probe failed",
        "download failed",
        "checksum did not",
    )
    for phrase in phrases:
        at = next(i for i, line in enumerate(lines) if phrase in line)
        assert any(
            line.strip() == "set +x" for line in lines[max(at - 4, 0) : at]
        )
    install = script.index("uv_bin pip install")
    version_guard = script.index(probe)
    config_guard = script.index("load_settings")
    restart = script.index("systemctl restart msksd.service")
    assert install < version_guard < config_guard < restart


def test_the_xtrace_buries_an_unquieted_exit() -> None:
    """#712's mechanics, pinned in real bash: under `set -x` the
    exit's own trace is stderr's last line (the burial the guards'
    `set +x` prevents), and a quieted exit leaves the refusal as
    the last line — the invariant vm_shell's tail extraction
    reads."""
    loud = subprocess.run(
        ["bash", "-c", 'set -eux; echo "the refusal" >&2; exit 1'],
        capture_output=True,
        text=True,
        env={**os.environ, "PS4": "+ "},
    )
    assert loud.returncode == 1
    assert loud.stderr.splitlines()[-1] == "+ exit 1"
    quiet = subprocess.run(
        [
            "bash",
            "-c",
            'set -eux; true; set +x; echo "the refusal" >&2; exit 1',
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PS4": "+ "},
    )
    assert quiet.returncode == 1
    assert quiet.stderr.splitlines()[-1] == "the refusal"


def test_a_named_wheel_installs_the_file() -> None:
    script = mac.bootstrap_script(
        "/builds/msks-0.5.0-py3-none-any.whl", "/Users/p"
    )
    assert "/tmp/msks-0.5.0-py3-none-any.whl" in script


def test_the_bootstrap_copies_a_named_wheel(procs: FakeProcesses) -> None:
    procs.vm = {}
    mac.bootstrap_vm(mac.Runner(), "/builds/w.whl", "/Users/p")
    copied = [c for c in procs.calls if c[:2] == ["limactl", "copy"]]
    assert copied


def test_a_dev_build_without_a_wheel_refuses_by_name(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    """#704's root cause: a dev tree whose version number was the
    released one silently installed that release from PyPI — a
    daemon predating the config the same script writes. A dev
    marker refuses the PyPI path up front with the --wheel
    remedy; a wheel and a release word ride through."""
    patch_phase(monkeypatch, "vm_version", lambda: "9.9.9.dev0")
    monkeypatch.setattr(spec_hosts, "tool_version", lambda: "9.9.9.dev0")
    with pytest.raises(
        mac.MacSetupError, match="build one .uv build. and pass --wheel"
    ):
        mac.refuse_dev_build(None)
    assert not procs.calls  # nothing touched the host or the VM
    mac.refuse_dev_build("/builds/w.whl")  # a wheel rides through
    patch_phase(monkeypatch, "vm_version", lambda: "9.9.9")
    monkeypatch.setattr(spec_hosts, "tool_version", lambda: "9.9.9")
    mac.refuse_dev_build(None)  # a release word rides the PyPI path
    mac.bootstrap_vm(
        mac.Runner(), None, "/Users/p"
    )  # ... and reaches the script


def test_a_dev_build_preflights_before_the_mutating_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal sits between the platform gate and the VM
    creation (#704 review): the host check runs, and the phases
    that build anything never do — the host-venv phase carries
    the preflight as its own first step, so the #1455 seam's
    composition keeps the ordering (#704) without a separate
    entry-level call."""
    order = []
    for phase in (
        "check_host",
        "ensure_vm",
        "bootstrap_vm",
        "verify_daemon",
        "client_preset",
        "ensure_agent",
    ):
        patch_phase(
            monkeypatch,
            phase,
            lambda phase=phase, *args, **kwargs: order.append(phase),
        )
    patch_phase(monkeypatch, "vm_version", lambda: "9.9.9.dev0")
    monkeypatch.setattr(spec_hosts, "tool_version", lambda: "9.9.9.dev0")
    with pytest.raises(mac.MacSetupError, match="--wheel"):
        cli.run_setup(
            argparse.Namespace(
                wheel=None, port=None, cpus=None, memory=None, disk=None
            )
        )
    assert order == ["check_host"]


# --- the verify pass and the preset -----------------------------------


def test_any_http_answer_proves_the_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 401 through the forward proves the forward, the
    listener, and the daemon's TLS at once — the urlopen raising
    an HTTPError carries a code and passes."""
    opened = []

    def fake_urlopen(url, timeout, context=None):
        opened.append(url)
        # None headers: the 401 the forward answers carries no
        # message worth modeling beyond the code.
        raise HTTPError(
            url,
            401,
            "no token",
            None,  # ty: ignore[invalid-argument-type]
            None,
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    mac.verify_daemon(mac.PORT, timeout_s=1.0)
    assert opened == [f"https://127.0.0.1:{mac.PORT}/"]


def test_listing_entries_skips_noise_lines() -> None:
    """The listing parser skips blank and non-JSON lines — the
    dmesg-grade noise a limactl burp can interleave."""
    entries = mac.listing_entries(
        ' {"name":"msksd","status":"Running"}\n'
        "\n"
        "not json at all\n"
        '[{"name":"other"}]'
    )
    assert entries == [
        {"name": "msksd", "status": "Running"},
        {"name": "other"},
    ]


def test_a_two_xx_answer_proves_the_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 200-level answer returns on the urlopen return path."""
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda url, timeout, context=None: object(),
    )
    mac.verify_daemon(mac.PORT, timeout_s=1.0)


def test_a_retry_then_answer_proves_the_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first refused dial that answers on retry covers the
    loop's retry arm — the daemon coming up mid-verify."""
    attempts = []

    def flaky(url, timeout, context=None):
        attempts.append(url)
        if len(attempts) == 1:
            raise OSError("refused")
        # None headers: the same minimal 401 shape.
        raise HTTPError(
            url,
            401,
            "no token",
            None,  # ty: ignore[invalid-argument-type]
            None,
        )

    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    monkeypatch.setattr(mac.time, "sleep", fake_sleep)
    monkeypatch.setattr(mac.time, "monotonic", lambda: 0.0)
    mac.verify_daemon(mac.PORT, timeout_s=30.0)
    assert len(attempts) == 2 and sleeps


def test_the_chain_holds_on_a_verified_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wrap-socket return path: a real context over a real
    local listener is CI-hostile, so the socket layers fake and
    the context is real over a self-owned CA pair."""
    import http.server
    import ssl as ssl_mod
    import tempfile
    import threading

    # A one-shot TLS server answering on a random loopback port,
    # self-signed through the same CA the check reads.
    ca_dir = tempfile.mkdtemp()
    from msks.server.tls import load_or_generate

    cert, key, _fp = load_or_generate(Path(ca_dir), "127.0.0.1", None, None)
    ca_pem = (Path(ca_dir) / "msks-ca.pem").read_text()
    context = ssl_mod.SSLContext(ssl_mod.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    # A None handler: verify_chain dials the TLS handshake and
    # never completes an HTTP request, so no handler is built.
    server = http.server.HTTPServer(
        ("127.0.0.1", 0),
        None,  # ty: ignore[invalid-argument-type]
    )
    server.socket = context.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        mac.verify_chain(port, ca_pem)
    finally:
        server.shutdown()


def test_a_silent_listener_refuses_with_the_journal_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def silent(url, timeout, context=None):
        raise OSError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", silent)
    with pytest.raises(mac.MacSetupError, match="journalctl"):
        mac.verify_daemon(mac.PORT, timeout_s=0.0)


def test_a_chain_mismatch_names_the_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mac.ssl, "create_default_context", lambda **_kwargs: None
    )

    def fake_connect(address, timeout=None):
        raise OSError("refused")

    monkeypatch.setattr(mac.socket, "create_connection", fake_connect)
    with pytest.raises(mac.MacSetupError, match="--port"):
        mac.verify_chain(8660, "-----BEGIN CERTIFICATE-----\nMIIabc\n")


def test_an_empty_ca_refuses_before_the_context_is_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#738: a CA fetch that came back empty (the daemon still
    writing the file) refuses by name before any context is
    built — ``cadata=""`` silently loads the system trust store,
    and the chain would hold for any publicly-trusted listener
    on the port, so a port-colliding imposter reads green."""

    def boomed(**_kwargs):
        raise AssertionError("the context was built")

    monkeypatch.setattr(mac.ssl, "create_default_context", boomed)
    with pytest.raises(mac.MacSetupError, match="CA did not come back"):
        mac.verify_chain(8660, "")


def test_the_preset_names_the_config_when_the_file_is_the_dial(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, client_tree: Path
) -> None:
    """#1238: a config that reaches this daemon is the dial, and
    the preset names that file — no exports. The file the run
    wrote, the same file on a rerun (current), and an operator's
    own alias that dials this forward under a name of their own
    (already pointing) all take the one-line shape; the CA, the
    token, and the config land beside it whatever the print."""
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    # The suite's autouse preset exports MSKSC_URL (#555); this
    # arm is a shell that carries none of the three.
    monkeypatch.delenv("MSKSC_URL", raising=False)
    config = Path(mac.default_config_path())
    line = "a bare msks reaches the daemon at https://127.0.0.1:8660"
    clean = line + f" through {config}; the shell needs no exports"
    preset = mac.client_preset(mac.Runner(), mac.PORT)
    assert preset == clean
    assert "export MSKSC" not in preset
    assert mac.MAC_CA.read_text().startswith("-----BEGIN")
    assert mac.MAC_TOKEN.read_text() == "the-token\n"
    assert mac.MAC_TOKEN.stat().st_mode & 0o777 == 0o600
    assert config.read_text() == mac.client_config_body(mac.PORT)
    from msks.client.config import parse_config_doc

    doc = parse_config_doc(config.read_text(), str(config))
    entry = doc["daemons"][mac.MANAGED_ALIAS]
    assert entry["url"] == "https://127.0.0.1:8660"
    assert entry["token_file"] == str(mac.MAC_TOKEN)
    assert entry["cafile"] == str(mac.MAC_CA)
    assert doc["active_daemon"] == mac.MANAGED_ALIAS
    # The rerun finds the file current: the same line, still no
    # exports.
    assert mac.client_preset(mac.Runner(), mac.PORT) == clean
    # An operator's own file whose active alias dials this forward
    # under their name: kept byte-for-byte, named the same way.
    active = f"active_daemon: {mac.MANAGED_ALIAS}"
    theirs = (
        config.read_text()
        .replace(f"  {mac.MANAGED_ALIAS}:", "  theirs:")
        .replace(active, "active_daemon: theirs")
    )
    config.write_text(theirs)
    assert mac.client_preset(mac.Runner(), mac.PORT) == clean
    assert config.read_text() == theirs
    # A shell that carries a connection variable: the line says
    # so, since the environment outranks the file — one variable
    # reads as one, several as several, the socket beside the
    # three (it outranks the alias's url), and an empty export
    # counts as none.
    monkeypatch.setenv("MSKSC_CAFILE", "")
    assert mac.client_preset(mac.Runner(), mac.PORT) == clean
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:9999")
    assert mac.client_preset(mac.Runner(), mac.PORT) == (
        line + f" through {config} once this shell's MSKSC_URL is unset "
        "(it outranks the file)"
    )
    monkeypatch.setenv("MSKSC_SOCKET", "/tmp/other.sock")
    assert mac.client_preset(mac.Runner(), mac.PORT) == (
        line + f" through {config} once this shell's MSKSC_URL, MSKSC_SOCKET "
        "are unset (each outranks the file)"
    )
    monkeypatch.setenv("MSKSC_TOKEN", "another-token")
    monkeypatch.setenv("MSKSC_CAFILE", "/elsewhere/ca.pem")
    assert mac.client_preset(mac.Runner(), mac.PORT) == (
        line + f" through {config} once this shell's MSKSC_URL, MSKSC_TOKEN, "
        "MSKSC_CAFILE, MSKSC_SOCKET are unset (each outranks the file)"
    )
    # The variables leave the config's verdict alone: the file
    # still dials this daemon, and no exports print.
    assert "export MSKSC" not in mac.client_preset(mac.Runner(), mac.PORT)
    assert mac.config_is_the_dial(mac.PORT)


def test_the_config_is_the_dial_answers_false_off_the_dial(
    client_tree: Path,
) -> None:
    """The dial question reads the file as it stands: no file, a
    file that will not load, and a file pointing elsewhere all
    answer False — the exports are then the shell's fallback."""
    assert not mac.config_is_the_dial(mac.PORT)
    config = Path(mac.default_config_path())
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("daemons: [not, a, mapping]\n")
    assert not mac.config_is_the_dial(mac.PORT)
    config.unlink()
    mac.ensure_client_config(8661)
    assert not mac.config_is_the_dial(mac.PORT)
    assert mac.config_is_the_dial(8661)


def test_a_missing_ca_retries_then_refuses(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    clock = [0.0]
    monkeypatch.setattr(mac.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        mac.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)
    )
    procs.vm = {"msks-ca.pem": ""}
    patch_phase(monkeypatch, "MAC_CA", mac.MAC_CA)
    with pytest.raises(mac.MacSetupError, match="CA did not come back"):
        mac.client_preset(mac.Runner(), mac.PORT)


def test_a_torn_ca_refuses_before_any_file_lands(
    procs: FakeProcesses, client_tree: Path
) -> None:
    """#733: a torn read inside the daemon's write window — text
    that parses far enough to pass the BEGIN guard but holds no
    certificate — refuses before any file lands: the CA a
    working client reads stays byte-for-byte, the token is never
    written, and client runs keep working between the refused
    setup and the re-run (the 29-byte shape observed live)."""
    procs.vm = {"msks-ca.pem": "-----BEGIN CERTIFICATE-----x"}
    mac.MAC_CA.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    mac.MAC_CA.write_text("the previous CA\n")
    with pytest.raises(mac.MacSetupError, match="did not parse"):
        mac.client_preset(mac.Runner(), mac.PORT)
    assert mac.MAC_CA.read_text() == "the previous CA\n"
    assert not mac.MAC_TOKEN.exists()
    assert not Path(mac.default_config_path()).exists()


# --- the check rows ---------------------------------------------------


def test_the_check_rows_answer_the_doctor_questions(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    client_tree: Path,
) -> None:
    patch_phase(
        monkeypatch, "verify_daemon", lambda port, timeout_s=15.0: None
    )
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    patch_phase(monkeypatch, "daemon_version", lambda port: mac.vm_version())
    mac.ensure_client_config(mac.PORT)
    rows = cli.check_rows(mac.Runner(), mac.PORT)
    assert rows[0] == "lima 2.2.1 at the template's floor"
    assert any("nested virtualization is on" in row for row in rows)
    assert any("nv: 554 coarse" in row for row in rows)
    assert any("virtiofsd present" in row for row in rows)
    # #1440: the consent stack's binding row, green on a load.
    assert any("NFQUEUE binding loads" in row for row in rows)
    assert any("chained to the VM's CA" in row for row in rows)
    # The skew row (#706): the pair side by side, green on a match.
    assert any(
        f"the VM's daemon and this tool both run {mac.vm_version()}" in row
        for row in rows
    )


def test_m1_and_m2_refuse_at_the_gate(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    """#676's gate: an M1 or M2 boots the daemon VM but its
    workspaces can never start — the tool refuses before
    provisioning; newer, unrecognized chips pass."""
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="arm64")
    )
    for brand, refuses in (
        ("Apple M2 Pro", True),
        ("Apple M1", True),
        ("Apple M3", False),
        ("Apple M4 Max", False),
        ("Some Future Chip", False),
    ):
        procs.calls.clear()
        procs.vm_fail = None
        procs.fail_output = {}
        procs.version = "limactl version 2.2.1"

        def fake_sysctl(command, **kwargs):
            if command[:1] == ["sysctl"]:
                return completed(0, brand + "\n", "")
            return procs._run(command, **kwargs)

        monkeypatch.setattr(mac.subprocess, "run", fake_sysctl)
        if refuses:
            with pytest.raises(mac.MacSetupError, match="nested"):
                mac.check_host(mac.Runner())
        else:
            mac.check_host(mac.Runner())


def test_the_not_found_nested_row_reports_truthfully(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    client_tree: Path,
) -> None:
    """A VM whose markers have not landed yet (kvm loads on
    demand) reports the not-found row and the pass continues."""
    procs.vm = {
        "msks-ca.pem": "-----BEGIN CERTIFICATE-----\nxyz\n"
        "-----END CERTIFICATE-----\n",
        "bootstrap-token": "the-token\n",
        "dpkg -s virtiofsd": "present\n",
        "libnetfilter_queue.so.1": "ok\n",
    }
    patch_phase(
        monkeypatch, "verify_daemon", lambda port, timeout_s=15.0: None
    )
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    patch_phase(monkeypatch, "daemon_version", lambda port: mac.vm_version())
    mac.ensure_client_config(mac.PORT)
    rows = cli.check_rows(mac.Runner(), mac.PORT)
    assert any("marker not found" in row for row in rows)


def test_a_missing_virtiofsd_refuses_the_check(
    procs: FakeProcesses,
) -> None:
    """virtiofsd's absence is a refusal, not a degraded pass —
    shares are this VM's headline feature."""
    procs.vm["dpkg -s virtiofsd"] = "missing\n"
    with pytest.raises(mac.MacSetupError, match="re-run the tool"):
        cli.check_rows(mac.Runner(), mac.PORT)


def test_a_broken_nfq_binding_refuses_the_check(
    procs: FakeProcesses,
) -> None:
    """#1440: a VM whose libnetfilter_queue did not load (the
    bootstrap predating the package) is a refusal — the probe is
    the doctor's own soname load under the VM's daemon
    interpreter, and the refusal carries the re-run remedy that
    lands the package beside the pasteable hand fix."""
    procs.vm["libnetfilter_queue.so.1"] = "miss\n"
    with pytest.raises(
        mac.MacSetupError,
        match="re-run the tool to install the package.*"
        "limactl shell msksd -- sudo apt install libnetfilter-queue1",
    ):
        cli.check_rows(mac.Runner(), mac.PORT)


def test_the_nfq_probe_runs_the_doctors_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1440: the in-VM probe is the doctor's own probe source
    (NFQ_LOAD_SOURCE) under the VM's daemon interpreter, carried
    shell-quoted onto the wrapper's -c — one contract, the same
    sonames, the same load, and a payload bash cannot
    reinterpret."""
    seen: list[str] = []

    def fake_vm_shell(script: str) -> str:
        seen.append(script)
        return "ok\n"

    monkeypatch.setattr(
        mac.Runner, "shell", lambda self, script: fake_vm_shell(script)
    )
    assert cli.nfq_binding_state(mac.Runner()) == "ok"
    assert any(
        shlex.quote(NFQ_LOAD_SOURCE) in script
        and f"{mac.VM_PREFIX}/bin/python" in script
        for script in seen
    )


def test_the_nfq_probe_survives_the_bash_wrapper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#1440: the probe source is shell-quoted onto the wrapper's
    -c, so the VM's python receives it byte for byte. The stub
    interpreter echoes the payload real bash handed it; a probe
    edit that grows a quote, a dollar, or a backtick fails here,
    at the quoting seam, instead of mangling the source inside
    the VM."""
    stub = tmp_path / "python"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$2"\n')
    stub.chmod(0o755)
    seen: list[str] = []

    def fake_vm_shell(script: str) -> str:
        seen.append(script)
        return "ok\n"

    monkeypatch.setattr(
        mac.Runner, "shell", lambda self, script: fake_vm_shell(script)
    )
    cli.nfq_binding_state(mac.Runner())
    real = f"{mac.VM_PREFIX}/bin/python"
    wrapped = [s.replace(real, str(stub)) for s in seen if real in s]
    assert wrapped
    done = subprocess.run(
        ["bash", "-c", wrapped[0]], capture_output=True, text=True
    )
    assert done.returncode == 0
    assert done.stdout == NFQ_LOAD_SOURCE + "\nok\n"


class HealthAnswer:
    """The urlopen answer's shape daemon_version reads: bytes in,
    a context manager out."""

    def __init__(self, body: dict) -> None:
        self._body = json.dumps(body).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


def test_daemon_version_reads_health(monkeypatch: pytest.MonkeyPatch) -> None:
    """#706: the skew row's word comes from the public /health
    over the forward — the same unverified TLS the listener row
    already proved chains to this daemon's CA."""
    opened = []

    def fake_urlopen(url, timeout, context=None):
        opened.append(url)
        return HealthAnswer({"status": "ok", "version": "0.5.0"})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert cli.daemon_version(mac.PORT) == "0.5.0"
    assert opened == [f"https://127.0.0.1:{mac.PORT}/api/v1/health"]


def test_daemon_version_refuses_a_wordless_or_dead_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A /health without a version word, or one that never
    answers, refuses by name with the rerun remedy — the row's
    whole job is stale daemons."""
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda url, timeout, context=None: HealthAnswer({"status": "ok"}),
    )
    with pytest.raises(mac.MacSetupError, match="carried no version"):
        cli.daemon_version(mac.PORT)

    def dead(url, timeout, context=None):
        raise OSError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", dead)
    with pytest.raises(mac.MacSetupError, match="re-run"):
        cli.daemon_version(mac.PORT)


def test_a_version_skew_refuses_the_check(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    client_tree: Path,
) -> None:
    """#706: the skew row stays red until a rerun lands the tool's
    version in the VM — the pair ships from one wheel, and a
    drift otherwise surfaces one feature at a time. A dev tool's
    remedy names the wheel path (#704 review): the plain rerun is
    exactly what a dev build without a wheel refuses. The dev
    arms name their own tool word: the tree's ambient word is a
    dev build between releases and the release's number at a
    cut, and neither may the test assume."""
    patch_phase(
        monkeypatch, "verify_daemon", lambda port, timeout_s=15.0: None
    )
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    patch_phase(
        monkeypatch, "vm_version", lambda: "0.7.0.dev0"
    )  # a dev tree's own word
    patch_phase(monkeypatch, "daemon_version", lambda port: "9.9.9")
    mac.ensure_client_config(mac.PORT)
    # #715: the daemon leads — the plain rerun would downgrade
    # it, so the remedy names this tool's own update.
    with pytest.raises(mac.MacSetupError, match="update this tool"):
        cli.check_rows(
            mac.Runner(), mac.PORT
        )  # the tool's own word carries .dev
    # A newer dev-marked daemon names the tree no release matches.
    patch_phase(monkeypatch, "daemon_version", lambda port: "9.9.9.dev0")
    with pytest.raises(mac.MacSetupError, match="development build"):
        cli.check_rows(mac.Runner(), mac.PORT)
    # A dev tool behind a release daemon names the wheel path
    # (#704 review): the plain rerun is what it refuses.
    patch_phase(monkeypatch, "daemon_version", lambda port: "0.5.0")
    with pytest.raises(mac.MacSetupError, match="--wheel"):
        cli.check_rows(mac.Runner(), mac.PORT)
    # A release tool behind a release daemon names the rerun.
    patch_phase(monkeypatch, "vm_version", lambda: "0.6.0")
    with pytest.raises(mac.MacSetupError, match="update the VM's daemon"):
        cli.check_rows(mac.Runner(), mac.PORT)
    # An equal-base dev daemon under a release tool does too
    # (#715 review): the plain rerun lands the shipped release
    # over the older dev build.
    patch_phase(monkeypatch, "daemon_version", lambda port: "0.6.0.dev0")
    with pytest.raises(mac.MacSetupError, match="update the VM's daemon"):
        cli.check_rows(mac.Runner(), mac.PORT)


def test_a_mismatched_chain_refuses_with_the_port_remedy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listener that answers with another daemon's certificate
    (the port-collision case) refuses naming --port — the
    verification-error arm, distinct from a torn CA's parse
    failure."""
    import ssl as ssl_mod

    class VerifiedSocket:
        def __enter__(self):
            raise ssl_mod.SSLCertVerificationError("certificate verify failed")

        def __exit__(self, *exc):
            return False

    class RawSocket:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(
        mac.ssl,
        "create_default_context",
        lambda **kwargs: SimpleNamespace(
            wrap_socket=lambda *a, **kw: VerifiedSocket()
        ),
    )

    class Connect:
        def __enter__(self):
            return RawSocket()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(
        mac.socket, "create_connection", lambda a, timeout=None: Connect()
    )
    with pytest.raises(mac.MacSetupError, match="--port"):
        mac.verify_chain(8660, "-----BEGIN CERTIFICATE-----\nMIIabc\n")


def test_the_nested_marker_skips_blank_lines(
    procs: FakeProcesses,
) -> None:
    """A probe whose output is blank lines yields the empty
    marker — the loop's skip arm."""
    procs.vm = {"VHE": "\n   \n"}
    assert cli.nested_marker(mac.Runner()) == ""


def test_a_torn_ca_read_refuses_with_the_rerun_remedy() -> None:
    """A CA that will not parse (a torn read inside the daemon's
    write window) refuses by name, never a raw traceback."""
    with pytest.raises(mac.MacSetupError, match="re-run the tool"):
        mac.verify_chain(8660, "-----BEGIN CERTIFICATE-----\nMIIabc\n")


def test_a_missing_vm_names_the_tool(procs: FakeProcesses) -> None:
    procs.listing = "[]"
    with pytest.raises(mac.MacSetupError, match=f"run {mac.TOOL}"):
        cli.check_rows(mac.Runner(), mac.PORT)


def test_a_stopped_vm_names_the_start(procs: FakeProcesses) -> None:
    procs.listing = '[{"name":"msksd","status":"Stopped"}]'
    with pytest.raises(mac.MacSetupError, match="limactl start msksd"):
        cli.check_rows(mac.Runner(), mac.PORT)


def test_the_check_pass_refuses_when_the_ca_never_lands(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    """#738: the check pass against a daemon that has not
    written its CA yet — the fetch retries through its window,
    comes back empty, and the row refuses with the re-run
    remedy instead of verifying against the system trust store
    (which would report another listener's publicly-trusted
    certificate green). The clock fakes the fetch window so the
    retry deadline passes without wall-clock sleeps."""
    clock = [0.0]
    monkeypatch.setattr(mac.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        mac.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)
    )
    patch_phase(
        monkeypatch, "verify_daemon", lambda port, timeout_s=15.0: None
    )
    procs.vm["msks-ca.pem"] = ""
    with pytest.raises(mac.MacSetupError, match="CA did not come back"):
        cli.check_rows(mac.Runner(), mac.PORT, install=False)


# --- the entry ---------------------------------------------------------


def test_creation_writes_the_rendered_instance(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path
) -> None:
    """The create branch: limactl start reads the rendered
    instance config (template plus this tool's forward) from a
    temp path."""
    patch_phase(monkeypatch, "say", lambda _message: None)
    monkeypatch.setattr(mac.Path, "home", lambda: tmp_path)
    procs.listing = ""
    assert mac.ensure_vm(mac.Runner(), host_port=8662) == 8662
    starts = [c for c in procs.calls if c[:2] == ["limactl", "start"]]
    assert starts and len(starts[0]) == 5


def test_a_port_change_on_an_existing_vm_names_the_recreation(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path
) -> None:
    """The forward is fixed at creation: a mid-life --port is a
    named refusal with the delete-and-recreate remedy, never a
    silent wrong port."""
    patch_phase(monkeypatch, "say", lambda _message: None)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    write_forward(home, 8661)
    with pytest.raises(mac.MacSetupError, match="limactl delete -f"):
        mac.ensure_vm(mac.Runner(), host_port=8662)


def test_a_run_without_a_port_adopts_the_existing_forward(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path
) -> None:
    """#699: with no --port, the VM's own forward (fixed at
    creation) is the run's port — the run continues on it instead
    of demanding a recreation; an explicit --port that agrees
    with the forward passes too."""
    says = []
    patch_phase(monkeypatch, "say", says.append)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    write_forward(home, 8661)
    assert mac.ensure_vm(mac.Runner()) == 8661
    assert any("8661" in message for message in says)
    assert mac.ensure_vm(mac.Runner(), host_port=8661) == 8661


def test_a_default_forward_returns_without_a_word(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path
) -> None:
    """A VM already forwarding the default port returns it with
    nothing said — the everyday rerun, distinct from adopting a
    non-default forward."""
    says = []
    patch_phase(monkeypatch, "say", says.append)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    write_forward(home, mac.PORT)
    assert mac.ensure_vm(mac.Runner()) == mac.PORT
    assert not says


def test_the_check_only_entry_prints_rows(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """--check runs the platform gate and the rows, prints them
    on stdout, mutates nothing."""
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="arm64")
    )
    monkeypatch.setattr(
        mac.subprocess,
        "run",
        lambda command, **kwargs: (
            completed(0, "Apple M3\n", "")
            if command[:1] == ["sysctl"]
            else procs._run(command, **kwargs)
        ),
    )
    patch_phase(
        monkeypatch, "verify_daemon", lambda port, timeout_s=15.0: None
    )
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    patch_phase(monkeypatch, "daemon_version", lambda port: mac.vm_version())
    # Path.home pinned: the check's port resolution reads the
    # VM's forward — a dev Mac's real ~/.lima/msksd must not
    # answer it.
    monkeypatch.setattr(mac.Path, "home", lambda: client_tree)
    mac.ensure_client_config(8661)
    assert cli.main(["--check", "--port", "8661"]) == 0
    out = capsys.readouterr().out
    assert "  ok  " in out and "chained to the VM's CA" in out
    assert "a bare msks reaches the daemon" in out
    assert "login agent brings the msksd VM up at login" in out


def test_the_check_adopts_the_forward_too(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """--check without --port reads the VM's own forward — the
    same policy the setup run applies (#699), so the doctor rows
    answer for the deployment's real port."""
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="arm64")
    )
    monkeypatch.setattr(
        mac.subprocess,
        "run",
        lambda command, **kwargs: (
            completed(0, "Apple M3\n", "")
            if command[:1] == ["sysctl"]
            else procs._run(command, **kwargs)
        ),
    )
    patch_phase(
        monkeypatch, "verify_daemon", lambda port, timeout_s=15.0: None
    )
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    patch_phase(monkeypatch, "daemon_version", lambda port: mac.vm_version())
    monkeypatch.setattr(mac.Path, "home", lambda: client_tree)
    write_forward(client_tree, 8661)
    mac.ensure_client_config(8661)
    assert cli.main(["--check"]) == 0
    out = capsys.readouterr().out
    assert "the daemon answers https://127.0.0.1:8661/" in out


def test_the_check_installs_nothing_on_a_lima_less_mac(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """--check's own contract ("verify only, nothing mutated"):
    a Lima the Mac does not carry is the run-the-tool refusal —
    the check pass never runs brew install."""
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="arm64")
    )
    monkeypatch.setattr(
        mac.subprocess,
        "run",
        lambda command, **kwargs: (
            completed(0, "Apple M3\n", "")
            if command[:1] == ["sysctl"]
            else procs._run(command, **kwargs)
        ),
    )
    procs.absent = ["limactl"]
    assert cli.main(["--check"]) == 1
    assert "run the tool" in capsys.readouterr().err
    assert not any(c[:2] == ["brew", "install"] for c in procs.calls)


def test_the_check_names_the_recreation_refusal_on_a_port_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """--check with an explicit --port that disagrees with the
    VM's forward answers what the setup run answers — the named
    recreation refusal, before the 15s listener probe ever
    runs."""
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="arm64")
    )
    monkeypatch.setattr(
        mac.subprocess,
        "run",
        lambda command, **kwargs: (
            completed(0, "Apple M3\n", "")
            if command[:1] == ["sysctl"]
            else procs._run(command, **kwargs)
        ),
    )
    probes = []
    patch_phase(
        monkeypatch,
        "verify_daemon",
        lambda port, timeout_s=15.0: probes.append(port),
    )
    monkeypatch.setattr(mac.Path, "home", lambda: client_tree)
    write_forward(client_tree, 8661)
    assert cli.main(["--check", "--port", str(mac.PORT)]) == 1
    assert "limactl delete -f" in capsys.readouterr().err
    assert not probes


def test_the_entry_prints_the_preset(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    patch_phase(monkeypatch, "verify_daemon", lambda port: None)
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="arm64")
    )
    monkeypatch.setattr(
        mac.shutil, "which", lambda name: "/opt/homebrew/bin/limactl"
    )
    # Path.home pinned: run_setup's home and the instance-config
    # read stay in the test tree (a dev Mac's real ~/.lima/msksd
    # would answer the port read and break the run's hermeticity).
    monkeypatch.setattr(mac.Path, "home", lambda: client_tree)
    # A shell carrying none of the connection variables: the
    # suite's autouse MSKSC_URL preset (#555) leaves for this run.
    monkeypatch.delenv("MSKSC_URL", raising=False)
    # The tree's dev marker refuses the PyPI path (#704); a full
    # run rides a wheel — the dev tool's own contract.
    assert (
        cli.main(["--wheel", wheel_in_hand(client_tree), "--port", "8661"])
        == 0
    )
    out = capsys.readouterr().out
    # The wrote arm names the config and prints no exports
    # (#1238); the paste hint is the kept arm's, and a reworded
    # status must not leak it onto a run that wrote the file
    # (#730 review).
    assert out.strip() == (
        "a bare msks reaches the daemon at https://127.0.0.1:8661 through "
        f"{mac.default_config_path()}; the shell needs no exports"
    )
    assert "export MSKSC" not in out
    assert "daemons: mapping" not in out
    # The config and the login agent the run installed beside the
    # preset: the file a bare msks reads, and the plist launchd
    # loads (both under the relocated tree, never the real home).
    assert Path(mac.default_config_path()).is_file()
    assert mac.AGENT_PLIST.is_file()
    bootstraps = [
        c for c in procs.calls if c[:2] == ["launchctl", "bootstrap"]
    ]
    assert bootstraps and str(mac.AGENT_PLIST) in bootstraps[0]


def test_a_default_run_reaches_the_client_config_on_the_adopted_port(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """#699's repro shape: an existing VM forwarding 8661, a bare
    run with no --port. The run finishes — the preset, the client
    config, and the CA/token pair all point at 8661, so a bare
    msks reaches the daemon through the forward the VM carries."""
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    patch_phase(monkeypatch, "verify_daemon", lambda port: None)
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="arm64")
    )
    monkeypatch.setattr(
        mac.subprocess,
        "run",
        lambda command, **kwargs: (
            completed(0, "Apple M3\n", "")
            if command[:1] == ["sysctl"]
            else procs._run(command, **kwargs)
        ),
    )
    monkeypatch.setattr(
        mac.shutil, "which", lambda name: "/opt/homebrew/bin/limactl"
    )
    monkeypatch.setattr(mac.Path, "home", lambda: client_tree)
    write_forward(client_tree, 8661)
    # The dev marker refuses the PyPI path (#704); the run rides
    # a wheel, the dev tool's own contract.
    assert cli.main(["--wheel", wheel_in_hand(client_tree)]) == 0
    out = capsys.readouterr().out
    assert "a bare msks reaches the daemon at " in out
    assert "https://127.0.0.1:8661" in out
    assert "export MSKSC" not in out
    # The safety property the issue's title carries: an adopted
    # run never deletes the VM — the old remedy stays refused.
    assert not any(c[:2] == ["limactl", "delete"] for c in procs.calls)
    from msks.client.config import parse_config_doc

    config = Path(mac.default_config_path())
    doc = parse_config_doc(config.read_text(), str(config))
    entry = doc["daemons"][mac.MANAGED_ALIAS]
    assert entry["url"] == "https://127.0.0.1:8661"
    assert entry["token_file"] == str(mac.MAC_TOKEN)
    assert entry["cafile"] == str(mac.MAC_CA)


def test_the_uninstall_mirror(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """The arm through ``main``: the sweeps run in teardown
    order — agent, VM, links, the shared host install, the
    dictation shims — and the closing line carries each one's
    departure. #1248's reported run died at the venv arm's rmdir
    and never reached the shims; this run reaches them all."""
    patch_phase(monkeypatch, "say", lambda _message: None)
    mac.AGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)
    mac.AGENT_PLIST.write_bytes(b"stale plist")
    marker = Path(host_venv.VENV_MARKER)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("home = /python\n")
    assert cli.main(["--uninstall"]) == 0
    assert any(c[:2] == ["limactl", "delete"] for c in procs.calls)
    assert any(c[:2] == ["launchctl", "bootout"] for c in procs.calls)
    assert not mac.AGENT_PLIST.exists()
    assert ["sudo", "rmdir", host_venv.VENV_ROOT] in procs.calls
    assert not Path(host_venv.VENV_ROOT).exists()
    out = capsys.readouterr().out
    assert "Lima itself" in out and "login agent" in out
    assert "the shared /opt/msks host install with them" in out
    assert "the dictation shims went with them" in out


def test_the_uninstall_names_a_missing_limactl(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """#701: --uninstall on a Mac without limactl on PATH (a
    stock Mac, or a Lima removed by hand) answers the named
    install-again remedy and exits 1 — the FileNotFoundError the
    subprocess raises never escapes main as a traceback. The
    agent teardown still runs first (the refusing step is the
    delete; the agent is the half of the uninstall that needs no
    limactl, and a rerun after installing Lima finishes the
    rest)."""
    patch_phase(monkeypatch, "say", lambda _message: None)
    procs.absent = ["limactl"]
    assert cli.main(["--uninstall"]) == 1
    err = capsys.readouterr().err
    assert "limactl is not on PATH" in err
    assert "brew install lima" in err
    assert any(c[:2] == ["launchctl", "bootout"] for c in procs.calls)


def test_a_named_refusal_exits_one(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, capsys
) -> None:
    monkeypatch.setattr(mac.sys, "platform", "linux")
    assert cli.main([]) == 1
    assert "runs on macOS" in capsys.readouterr().err


# --- phase 5: the client config and the login agent ---------------------


def test_the_config_write_policies(
    monkeypatch: pytest.MonkeyPatch, client_tree: Path
) -> None:
    """One policy per prior state: a missing file is written, the
    current body is a no-op; the client's own first-run
    template is written over (#1477) — the launch's placeholder,
    not the operator's edits; and any other existing file stays
    byte-for-byte (#730). The run names the choice."""
    from msks.client.config import render_template

    path = Path(mac.default_config_path())
    body = mac.client_config_body(mac.PORT)
    assert mac.ensure_client_config(mac.PORT).startswith("wrote")
    assert path.read_text() == body
    # The identity pair rides commented (#730): present to
    # uncomment, setting nothing until an operator does.
    assert "# identity_file: ~/.ssh/id_ed25519" in body
    assert "# pubkey_file: ~/.ssh/id_ed25519.pub" in body
    assert "is current" in mac.ensure_client_config(mac.PORT)
    # This tool's own file, from an earlier run on another port:
    # kept exactly as it stands — the run prints what to paste.
    stale = mac.client_config_body(8661)
    path.write_text(stale)
    assert mac.ensure_client_config(mac.PORT).startswith("kept")
    assert path.read_text() == stale
    # The client's own first-run template is written over
    # (#1477): the launch's placeholder — every line commented,
    # nothing set — is the app's own ground, not an operator's
    # edits; the app's first run lands the alias the launch's
    # placeholder pre-empted.
    path.write_text(render_template())
    status = mac.ensure_client_config(mac.PORT)
    assert "over the first-run template" in status
    assert path.read_text() == body
    path.write_text("# the operator's own config\nurl: https://elsewhere\n")
    assert mac.ensure_client_config(mac.PORT).startswith("kept")
    assert "elsewhere" in path.read_text()
    # A config a past release wrote — its header prose predates
    # #730 — whose entry already dials this run's port: named as
    # already pointing, byte-for-byte kept, no hand edit asked.
    entry = (
        f"  {mac.MANAGED_ALIAS}:\n"
        f"    url: https://127.0.0.1:{mac.PORT}\n"
        f"    token_file: {mac.MAC_TOKEN}\n"
        f"    cafile: {mac.MAC_CA}\n"
    )
    past_release = (
        f"{mac.MANAGED_HEADER} (#689); re-run the tool\n"
        "# to refresh this file — a rerun rewrites what this tool\n"
        "# wrote, edits included.\n"
        "daemons:\n" + entry + f"active_daemon: {mac.MANAGED_ALIAS}\n"
    )
    path.write_text(past_release)
    status = mac.ensure_client_config(mac.PORT)
    assert "already points" in status
    # The status's own wording pin: an already-pointing file is
    # named as such, never under "kept …" — the hand-edit path
    # belongs to a file that does not reach this daemon (#730
    # delta review; the preset itself keys on the file, #1238).
    assert not status.startswith("kept")
    assert path.read_text() == past_release
    # A file that will not load takes the kept arm's hand path —
    # the pointing check answers False, never a refusal.
    path.write_text("daemons: [not, a, mapping]\n")
    assert mac.ensure_client_config(mac.PORT).startswith("kept")


def test_the_config_file_is_private(client_tree: Path) -> None:
    mac.ensure_client_config(mac.PORT)
    mode = Path(mac.default_config_path()).stat().st_mode & 0o777
    assert mode == 0o600


def test_the_config_row_refusals(
    monkeypatch: pytest.MonkeyPatch, client_tree: Path
) -> None:
    path = Path(mac.default_config_path())
    with pytest.raises(mac.MacSetupError, match="does not exist"):
        mac.client_config_row(mac.PORT)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("daemons: [not, a, mapping]\n")
    with pytest.raises(mac.MacSetupError, match="does not load"):
        mac.client_config_row(mac.PORT)
    # A green file pointed at another port: the wrong-daemon arm.
    path.unlink()
    mac.ensure_client_config(8661)
    with pytest.raises(mac.MacSetupError, match="does not point"):
        mac.client_config_row(mac.PORT)
    # An operator file whose active daemon names this forward with
    # the VM's token and CA passes — the alias name is theirs.
    # (The config is removed first: a rerun keeps an existing
    # file #730, so the re-pointed file comes from the write arm.)
    path.unlink()
    mac.ensure_client_config(mac.PORT)
    body = (
        path.read_text()
        .replace(f"  {mac.MANAGED_ALIAS}:", "  theirs:")
        .replace(
            f"active_daemon: {mac.MANAGED_ALIAS}", "active_daemon: theirs"
        )
    )
    path.write_text(body)
    assert mac.client_config_row(mac.PORT)


def test_an_unreadable_config_refuses_by_name(
    client_tree: Path,
) -> None:
    """A config the read cannot reach (a directory in the way) is
    a named refusal — never the missing-file arm's overwrite, and
    never a traceback through main()."""
    path = Path(mac.default_config_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.mkdir()
    with pytest.raises(mac.MacSetupError, match="cannot be read"):
        mac.ensure_client_config(mac.PORT)
    with pytest.raises(mac.MacSetupError, match="cannot be read"):
        mac.client_config_row(mac.PORT)


def test_a_refused_write_is_a_named_refusal(
    monkeypatch: pytest.MonkeyPatch, client_tree: Path
) -> None:
    """A write the filesystem refuses surfaces as this tool's own
    refusal naming the path — the house rule over raw
    tracebacks."""

    def refused(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(mac.os, "open", refused)
    with pytest.raises(mac.MacSetupError, match="could not write"):
        mac.ensure_client_config(mac.PORT)


def test_a_kept_config_rides_the_entry_beside_the_exports(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    client_tree: Path,
) -> None:
    """Any existing file the run keeps and cannot vouch for: the
    preset prints the paste-able entry (indented, no top-level
    key — the loader refuses duplicates, so a verbatim paste
    cannot corrupt a file that already carries a daemons:
    mapping) beside the shell exports, and the file stands
    untouched."""
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    path = Path(mac.default_config_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# the operator's own config\n"
        "daemons:\n"
        "  lab:\n"
        "    url: https://hv-1.lab.example.com:8660\n"
        "active_daemon: lab\n"
    )
    preset = mac.client_preset(mac.Runner(), mac.PORT)
    assert "export MSKSC_URL=https://127.0.0.1:8660" in preset
    assert "needs no exports" not in preset
    assert "update this entry under the daemons: mapping" in preset
    assert "when the file carries none" in preset
    assert "once the edit lands" in preset
    assert "set active_daemon: " + mac.MANAGED_ALIAS in preset
    assert mac.alias_entry(mac.PORT) in preset
    # No top-level key rides the print: a verbatim paste cannot
    # duplicate one, and the managed header stays out (the entry
    # names no author; the operator's file stays theirs).
    assert "\ndaemons:\n" not in preset
    assert "\nactive_daemon:" not in preset
    assert mac.MANAGED_HEADER not in preset
    assert "lab" in path.read_text()


def test_the_agent_plist_wraps_the_callers_program(
    client_tree: Path,
) -> None:
    """The plist's own contract (#1459): the caller's program
    rides whole as ``ProgramArguments`` — the CLI's limactl
    argv, the app's open argv — with ``RunAtLoad`` on and both
    streams in one log under ~/Library/Logs, the file a silent
    login failure reads."""
    import plistlib

    doc = plistlib.loads(
        mac.agent_plist(["/opt/homebrew/bin/limactl", "start", mac.VM_NAME])
    )
    assert doc["Label"] == mac.AGENT_LABEL
    assert doc["ProgramArguments"] == [
        "/opt/homebrew/bin/limactl",
        "start",
        mac.VM_NAME,
    ]
    assert doc["RunAtLoad"] is True
    assert doc["StandardOutPath"] == str(mac.AGENT_LOG)
    assert doc["StandardErrorPath"] == str(mac.AGENT_LOG)


def test_the_open_program_resolves_the_bundle_identifier(
    tmp_path: Path,
) -> None:
    """The app's login program (#1459): ``open -n -g -b <id>
    --args --start-vm`` over the bundle's own identifier, read
    from the Info.plist in hand (never a second copy of the
    build's constant, so plist and bundle cannot drift apart).
    The flags are the spike's pinned set: ``-n`` — without it
    ``--args`` reach nothing while the app is running, and the
    install-time kickstart would prove nothing — and ``-g``,
    the background launch a login boot must take."""
    import plistlib

    contents = tmp_path / "msks.app" / "Contents"
    (contents / "Info.plist").parent.mkdir(parents=True)
    (contents / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleIdentifier": "sh.msks.client"})
    )
    assert mac.open_program(contents) == [
        "/usr/bin/open",
        "-n",
        "-g",
        "-b",
        "sh.msks.client",
        "--args",
        mac.START_VM,
    ]


def test_a_bundle_without_an_identifier_refuses(
    tmp_path: Path,
) -> None:
    """The identifier read's refusals: a bundle whose
    Info.plist cannot be read, cannot be parsed, parses to a
    non-dictionary, carries no CFBundleIdentifier, or carries
    an empty one is the named MacSetupError — the row's
    remedy, never a raw climb out of the phase."""
    import plistlib

    contents = tmp_path / "msks.app" / "Contents"
    contents.mkdir(parents=True)
    with pytest.raises(mac.MacSetupError, match="Info.plist"):
        mac.bundle_identifier(contents)
    (contents / "Info.plist").write_text("not a plist at all")
    with pytest.raises(mac.MacSetupError, match="Info.plist"):
        mac.bundle_identifier(contents)
    (contents / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleName": "msks"})
    )
    with pytest.raises(mac.MacSetupError, match="CFBundleIdentifier"):
        mac.bundle_identifier(contents)
    (contents / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleIdentifier": ""})
    )
    with pytest.raises(mac.MacSetupError, match="CFBundleIdentifier"):
        mac.bundle_identifier(contents)
    (contents / "Info.plist").write_bytes(plistlib.dumps(["a list"]))
    with pytest.raises(mac.MacSetupError, match="CFBundleIdentifier"):
        mac.bundle_identifier(contents)


def test_login_program_prefers_the_bundle_over_the_path_lookup(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    tmp_path: Path,
) -> None:
    """The program the login runs (#1459): a bundle standing
    behind the run names open's LaunchServices resolution — no
    path anywhere, the app-move-proof shape — and no bundle
    names the limactl the runner runs (the PATH lookup the CLI's
    own flow takes, never the agent's run-time lookup)."""
    import plistlib

    contents = tmp_path / "msks.app" / "Contents"
    (contents / "Info.plist").parent.mkdir(parents=True)
    (contents / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleIdentifier": "sh.msks.client"})
    )
    program = mac.login_program(
        mac.Runner(limactl="/bundle/limactl"), contents
    )
    assert program[0] == "/usr/bin/open"
    assert "AppTranslocation" not in " ".join(program)
    monkeypatch.setattr(
        mac.shutil, "which", lambda name: "/opt/homebrew/bin/limactl"
    )
    assert mac.login_program(mac.Runner()) == [
        "/opt/homebrew/bin/limactl",
        "start",
        mac.VM_NAME,
    ]


def test_ensure_agent_rewrites_reloads_and_creates_the_log_dir(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    client_tree: Path,
) -> None:
    patch_phase(monkeypatch, "say", lambda _message: None)
    monkeypatch.setattr(
        mac.shutil, "which", lambda name: "/opt/homebrew/bin/limactl"
    )
    mac.ensure_agent(mac.Runner())
    mac.ensure_agent(
        mac.Runner()
    )  # idempotent: rewritten, booted out, reloaded
    assert mac.AGENT_PLIST.is_file()
    assert mac.AGENT_LOG.parent.is_dir()
    # The launchctl argv shapes, pinned whole: the gui/<uid> domain
    # is load-bearing (a domain-less bootout or bootstrap errors on
    # a real Mac while every substring check stays green).
    domain = f"gui/{os.getuid()}"
    bootout_argv = ["launchctl", "bootout", f"{domain}/{mac.AGENT_LABEL}"]
    bootstrap_argv = [
        "launchctl",
        "bootstrap",
        domain,
        str(mac.AGENT_PLIST),
    ]
    kickstart_argv = [
        "launchctl",
        "kickstart",
        f"{domain}/{mac.AGENT_LABEL}",
    ]
    assert procs.calls.count(bootout_argv) == 2
    assert procs.calls.count(bootstrap_argv) == 2
    # The VM starts through the agent immediately — one kickstart
    # per install, right behind its bootstrap.
    assert procs.calls.count(kickstart_argv) == 2
    # Each bootstrap follows its bootout, and each kickstart its
    # bootstrap — the reload-then-run triple, never a duplicate
    # load of one label.
    assert procs.calls.index(bootout_argv) < procs.calls.index(bootstrap_argv)
    assert procs.calls.index(bootstrap_argv) < procs.calls.index(
        kickstart_argv
    )


def test_a_missing_limactl_refuses_the_agent(
    monkeypatch: pytest.MonkeyPatch, client_tree: Path
) -> None:
    monkeypatch.setattr(mac.shutil, "which", lambda name: None)
    with pytest.raises(mac.MacSetupError, match="brew install lima"):
        mac.ensure_agent(mac.Runner())


def test_agent_loaded_reads_the_print_exit(
    procs: FakeProcesses,
) -> None:
    assert mac.agent_loaded() is True
    assert procs.calls[-1] == [
        "launchctl",
        "print",
        f"gui/{os.getuid()}/{mac.AGENT_LABEL}",
    ]
    procs.fail_output = {"launchctl print": "not loaded"}
    assert mac.agent_loaded() is False


def test_the_check_refuses_when_the_agent_is_not_loaded(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    client_tree: Path,
) -> None:
    patch_phase(
        monkeypatch, "verify_daemon", lambda port, timeout_s=15.0: None
    )
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    patch_phase(monkeypatch, "daemon_version", lambda port: mac.vm_version())
    mac.ensure_client_config(mac.PORT)
    procs.fail_output = {"launchctl print": "not loaded"}
    with pytest.raises(mac.MacSetupError, match="re-run"):
        cli.check_rows(mac.Runner(), mac.PORT)


def test_the_client_link_lands_idempotently(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#719/#734: the phase links every client command into the
    brew prefix's bin — fresh, then already-linked on the
    re-run; the dangling link of a moved venv re-points instead
    of refusing."""
    brew_bin = tmp_path / "brew"
    brew_bin.mkdir()
    sibling = tmp_path / "venv" / "scripts"
    sibling.mkdir(parents=True)
    paths = {}
    for command in cli.CLIENT_COMMANDS:
        (sibling / command).write_text("#!/bin/sh\n")
        paths[command] = brew_bin / command
    patch_phase(
        monkeypatch,
        "client_link_path",
        lambda runner, command: str(brew_bin / command),
    )
    patch_phase(
        monkeypatch, "client_sibling", lambda command: str(sibling / command)
    )
    fresh = "; ".join(
        f"{path} -> {sibling / command}" for command, path in paths.items()
    )
    assert cli.link_client_mac(mac.Runner()) == fresh
    assert all(path.is_symlink() for path in paths.values())
    assert cli.link_client_mac(mac.Runner()) == "; ".join(
        f"{path} -> {sibling / command} (already linked)"
        for command, path in paths.items()
    )
    stale = tmp_path / "gone" / "msks"
    (brew_bin / "msks-term-popup").unlink()
    (brew_bin / "msks-term-popup").symlink_to(stale)
    assert cli.link_client_mac(mac.Runner()) == "; ".join(
        [
            f"{paths['msks']} -> {sibling / 'msks'} (already linked)",
            f"{paths['msks-term-popup']} -> {sibling / 'msks-term-popup'}",
        ]
    )


def test_a_foreign_thing_at_the_client_link_refuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A live link to another target and a regular file at the
    path both refuse by name — the run never clobbers what it did
    not land — for either command (#734)."""
    brew_bin = tmp_path / "brew"
    brew_bin.mkdir()
    sibling = tmp_path / "venv" / "scripts"
    sibling.mkdir(parents=True)
    for command in cli.CLIENT_COMMANDS:
        (sibling / command).write_text("#!/bin/sh\n")
    patch_phase(
        monkeypatch,
        "client_link_path",
        lambda runner, command: str(brew_bin / command),
    )
    patch_phase(
        monkeypatch, "client_sibling", lambda command: str(sibling / command)
    )
    other = brew_bin / "my-own-msks"
    other.write_text("#!/bin/sh\n")
    (brew_bin / "msks").symlink_to(other)
    with pytest.raises(mac.MacSetupError, match="is a link to"):
        cli.link_client_mac(mac.Runner())
    (brew_bin / "msks").unlink()
    (brew_bin / "msks").write_text("an operator's script\n")
    with pytest.raises(mac.MacSetupError, match="not this tool's link"):
        cli.link_client_mac(mac.Runner())
    # The popup command takes the same arms on its own path
    # (#734): a regular file there refuses by name too.
    (brew_bin / "msks").unlink()
    (brew_bin / "msks").symlink_to(sibling / "msks")
    (brew_bin / "msks-term-popup").write_text("an operator's script\n")
    with pytest.raises(mac.MacSetupError, match="not this tool's link"):
        cli.link_client_mac(mac.Runner())


# --- phase 8: the dictation prerequisites (#1216) ---------------------


def test_the_dictation_phase_brews_the_missing_and_lands_the_shims(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    tmp_path: Path,
) -> None:
    """#1216: the phase brews the engines the PATH does not
    answer and lands the three shims at the brew prefix's bin —
    executable, sentinel-carrying — and the rerun with the
    engines answering brews nothing and refreshes its own."""
    brew_bin = tmp_path / "brewbin"
    brew_bin.mkdir()
    patch_phase(monkeypatch, "dictation_bin_dir", lambda runner: str(brew_bin))
    patch_phase(
        monkeypatch, "missing_engines", lambda: ["whisper-cli", "ffmpeg"]
    )
    note = cli.install_dictation(mac.Runner())
    assert ["brew", "install", "whisper.cpp", "ffmpeg"] in procs.calls
    assert "the dictation engines answer" in note
    for name in cli.SHIM_NAMES:
        path = brew_bin / name
        assert f"{path} landed" in note
        assert cli.SENTINEL in path.read_text()
        assert path.stat().st_mode & 0o777 == 0o755
        assert path.read_text().startswith("#!/bin/sh")
    brewed = list(procs.calls)
    patch_phase(monkeypatch, "missing_engines", lambda: [])
    again = cli.install_dictation(mac.Runner())
    assert procs.calls == brewed
    for name in cli.SHIM_NAMES:
        assert f"{brew_bin / name} refreshed" in again


def test_a_foreign_file_at_a_shim_path_refuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The claim arms (#1216 review): a regular file without
    the sentinel at a shim path refuses by name — the run never
    clobbers what it did not land."""
    brew_bin = tmp_path / "brewbin"
    brew_bin.mkdir()
    (brew_bin / "pw-record").write_text("#!/bin/sh\n# the operator's own\n")
    patch_phase(monkeypatch, "dictation_bin_dir", lambda runner: str(brew_bin))
    patch_phase(monkeypatch, "missing_engines", lambda: [])
    with pytest.raises(mac.MacSetupError, match="not this tool's shim"):
        cli.install_dictation(mac.Runner())


def test_the_dictation_row_answers_green_and_refuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The --check row (#1216): green naming the engines and
    the shims' dir, a missing engine refuses with the brew
    remedy, and a missing shim refuses with the re-run one."""
    brew_bin = tmp_path / "brewbin"
    brew_bin.mkdir()
    for name in cli.SHIM_NAMES:
        path = brew_bin / name
        path.write_text(f"#!/bin/sh\n# {cli.SENTINEL}\n")
        path.chmod(0o755)
    patch_phase(monkeypatch, "dictation_bin_dir", lambda runner: str(brew_bin))
    patch_phase(monkeypatch, "missing_engines", lambda: [])
    row = cli.dictation_row(mac.Runner())
    assert "whisper-cli and ffmpeg on PATH" in row
    assert str(brew_bin) in row
    patch_phase(monkeypatch, "missing_engines", lambda: ["whisper-cli"])
    with pytest.raises(mac.MacSetupError, match="brew the dictation"):
        cli.dictation_row(mac.Runner())
    patch_phase(monkeypatch, "missing_engines", lambda: [])
    (brew_bin / "pw-cat").unlink()
    with pytest.raises(mac.MacSetupError, match="pw-cat shim"):
        cli.dictation_row(mac.Runner())


def test_a_brew_that_will_not_answer_refuses_the_shims(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
) -> None:
    """A brew whose --prefix answers nothing refuses by name
    (#1216): the same Homebrew line the client links' own path
    refusal carries, the tool's Lima requirement behind it."""
    patch_phase(monkeypatch, "missing_engines", lambda: [])
    with pytest.raises(mac.MacSetupError, match="brew did not answer"):
        cli.install_dictation(mac.Runner())


def test_the_uninstall_removes_only_the_tools_own_shims(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The sweep's mirror (#1216): the sentinel shims go over
    the brew dir first and the fallback bins behind it, a
    foreign file at a path stays — the uninstall never removes
    an operator's own file — and the note names what left."""
    brew_bin = tmp_path / "brewbin"
    brew_bin.mkdir()
    for name in cli.SHIM_NAMES:
        (brew_bin / name).write_text(f"#!/bin/sh\n# {cli.SENTINEL}\n")
    foreign = brew_bin / "notify-send"
    foreign.write_text("#!/bin/sh\n# the operator's own\n")
    patch_phase(monkeypatch, "dictation_bin_dir", lambda runner: str(brew_bin))
    patch_phase(
        monkeypatch,
        "FALLBACK_BREW_BINS",
        (str(tmp_path / "fb1"), str(tmp_path / "fb2")),
    )
    note = cli.remove_dictation_shims(mac.Runner())
    assert "are gone" in note
    for name in ("pw-record", "pw-cat"):
        assert not (brew_bin / name).exists()
    assert foreign.exists()


def test_the_client_link_without_a_sibling_stands_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A deployment whose bin dir ships a command's console
    script nowhere beside the tool skips that command with the
    note (#734: one command can stand down while its sibling
    links)."""
    patch_phase(monkeypatch, "client_sibling", lambda command: None)
    note = cli.link_client_mac(mac.Runner())
    for command in cli.CLIENT_COMMANDS:
        assert f"skipped, no {command} beside the tool" in note


def test_the_client_link_row_answers_green_and_refuses(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    tmp_path: Path,
) -> None:
    """The --check row: green naming each command's path and
    target, a missing link refuses with the re-run remedy, and a
    brew that will not answer names the Homebrew line. A
    RELATIVE target — the shape brew's own bin links carry —
    pins the liveness rule: the target resolves from the link's
    directory, and a rule that resolves it against the process
    CWD reads the live link missing (#720 review)."""
    brew_bin = tmp_path / "brew"
    brew_bin.mkdir()
    real_path = cli.client_link_path
    target = brew_bin / "sibling"
    target.write_text("#!/bin/sh\n")
    for command in cli.CLIENT_COMMANDS:
        (brew_bin / command).symlink_to(target)
    patch_phase(
        monkeypatch,
        "client_link_path",
        lambda runner, command: str(brew_bin / command),
    )
    row = cli.client_link_row(mac.Runner())
    assert str(brew_bin / "msks") in row and "sibling" in row
    assert str(brew_bin / "msks-term-popup") in row
    rel_dir = tmp_path / "rel"
    rel_dir.mkdir()
    (rel_dir / "sib").write_text("#!/bin/sh\n")
    (rel_dir / "msks").symlink_to("sib")
    (rel_dir / "msks-term-popup").symlink_to("sib")
    patch_phase(
        monkeypatch,
        "client_link_path",
        lambda runner, command: str(rel_dir / command),
    )
    row = cli.client_link_row(mac.Runner())
    assert "msks answers at" in row
    assert "msks-term-popup answers at" in row
    (rel_dir / "msks-term-popup").unlink()
    with pytest.raises(mac.MacSetupError, match="re-run"):
        cli.client_link_row(mac.Runner())
    patch_phase(
        monkeypatch,
        "client_link_path",
        lambda runner, command: str(brew_bin / command),
    )
    (brew_bin / "msks").unlink()
    with pytest.raises(mac.MacSetupError, match="re-run"):
        cli.client_link_row(mac.Runner())
    patch_phase(monkeypatch, "client_link_path", real_path)
    procs.absent.append("brew")
    with pytest.raises(mac.MacSetupError, match="Homebrew"):
        cli.client_link_row(mac.Runner())


def test_the_uninstall_sweep_takes_the_link_without_brew(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path: Path
) -> None:
    """The uninstall arm never requires brew (#701's lesson): a
    silent brew sweeps the fallback prefixes, an absent brew the
    same, and a foreign regular file at a path stays. Both
    links go in one sweep (#734); an install that landed only
    one names it singular."""
    fb1 = tmp_path / "fb1"
    fb1.mkdir()
    gone = tmp_path / "swept" / "scripts"
    for command in cli.CLIENT_COMMANDS:
        (fb1 / command).symlink_to(gone / command)
    patch_phase(monkeypatch, "FALLBACK_BREW_BINS", (str(fb1),))
    assert cli.remove_client_link(mac.Runner()) == (
        f"the client links {fb1 / 'msks'} and "
        f"{fb1 / 'msks-term-popup'} are gone"
    )
    assert all(not (fb1 / command).exists() for command in cli.CLIENT_COMMANDS)
    assert cli.remove_client_link(mac.Runner()) == "no client link found"
    procs.absent.append("brew")
    (fb1 / "msks").symlink_to(gone / "msks")
    assert (
        cli.remove_client_link(mac.Runner())
        == f"the client link {fb1 / 'msks'} is gone"
    )
    (fb1 / "msks").write_text("an operator's script\n")
    assert cli.remove_client_link(mac.Runner()) == "no client link found"
    assert (fb1 / "msks").read_text() == "an operator's script\n"


def test_the_brewed_prefix_answers_and_falls_silent(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tmp_path: Path
) -> None:
    """The prefix dial: brew answers the prefix, a silent brew
    answers empty, and the uninstall sweep uses the answer for
    its first candidate (#719)."""
    brewed = tmp_path / "brewed"
    bin_dir = brewed / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "msks").symlink_to(tmp_path / "gone")
    patch_phase(monkeypatch, "FALLBACK_BREW_BINS", (str(tmp_path / "fb1"),))

    monkeypatch.setattr(
        mac.Runner,
        "run",
        lambda self, command, *, capture=False: f"{brewed}\n",
    )
    assert cli.brewed_prefix(mac.Runner()) == str(brewed)
    assert cli.client_link_path(mac.Runner(), "msks-term-popup") == (
        f"{brewed}/bin/msks-term-popup"
    )
    assert (
        cli.remove_client_link(mac.Runner())
        == f"the client link {bin_dir / 'msks'} is gone"
    )
    monkeypatch.setattr(
        mac.Runner,
        "run",
        lambda self, command, *, capture=False: "",
    )
    assert cli.brewed_prefix(mac.Runner()) == ""
    assert cli.remove_client_link(mac.Runner()) == "no client link found"


def test_the_client_sibling_reads_the_tool_s_bin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The sibling is the command's console script beside the
    tool's own; a bin dir without one answers None, per command
    (#734). The shared install's rung (#1118) is neutralized
    first: a host that ran the setup tool really has
    ``/opt/msks/venv/bin/msks``, and that rung would answer before
    the sibling were reached (#1145). The shared-first order is
    ``test_the_client_links_resolve_the_shared_install``'s."""
    patch_phase(monkeypatch, "VENV_BIN", str(tmp_path / "no-shared" / "bin"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "msks").write_text("#!/bin/sh\n")
    monkeypatch.setattr(mac.sys, "argv", [str(bin_dir / "the-tool")])
    assert cli.client_sibling("msks") == str(bin_dir / "msks")
    assert cli.client_sibling("msks-term-popup") is None
    monkeypatch.setattr(
        mac.sys, "argv", [str(tmp_path / "elsewhere" / "the-tool")]
    )
    assert cli.client_sibling("msks") is None


def test_the_uninstall_closing_line_gates_on_the_note() -> None:
    """Both arms of the closing print (#720 review): a sweep
    that removed a link claims them gone — singular or plural
    (#734) — and a sweep that found nothing names that in the
    parenthetical instead of claiming a removal that did not
    happen. The shared host install's departure rides its own
    note's word (#1118), the dictation shims' on theirs
    (#1216)."""
    gone = cli.uninstall_closing_line(
        "the client link /opt/brew/msks is gone",
        "/opt/msks already absent",
        "no dictation shim found",
    )
    assert "and the brew-prefix client links are gone" in gone
    assert "no client link" not in gone
    assert "/opt/msks host install" not in gone
    assert "dictation shims" not in gone
    plural = cli.uninstall_closing_line(
        "the client links /opt/brew/msks and /opt/brew/msks-term-popup "
        "are gone",
        "/opt/msks already absent",
        "no dictation shim found",
    )
    assert "and the brew-prefix client links are gone" in plural
    found_none = cli.uninstall_closing_line(
        "no client link found", "x", "no dictation shim found"
    )
    assert "and its login agent are gone" in found_none
    assert "brew-prefix client links are gone" not in found_none
    assert "(no client link found)" in found_none
    vmm = cli.uninstall_closing_line(
        "the client links /opt/brew/msks are gone",
        "/opt/msks removed (the venv, the provisioned Python, uv)",
        "no dictation shim found",
    )
    assert "the shared /opt/msks host install with them" in vmm
    shims = cli.uninstall_closing_line(
        "the client links /opt/brew/msks are gone",
        "/opt/msks removed (the venv, the provisioned Python, uv)",
        "the dictation shims /opt/brew/pw-record, /opt/brew/pw-cat, "
        "/opt/brew/notify-send are gone",
    )
    assert "the dictation shims went with them" in shims
    assert "brew packages the run installed stay" in shims


# --- the host-side venv (#1118) --------------------------------------


def test_the_host_venv_lands_the_shared_install(
    procs: FakeProcesses, venv_tree: Path, capsys
) -> None:
    """The brew-prefix links' new target (#1118): /opt/msks is
    root-owned ground, so sudo creates it owned by the installing
    user once, then the shared middle runs — the managed 3.14,
    the wheel pinned to the tool's version, the landing proof —
    and the phase says its line."""
    assert cli.install_host_venv(mac.Runner(), None) == (
        f"{host_venv.VENV_DIR}: Python 3.14.10, msks {mac.vm_version()}"
    )
    user = pwd.getpwuid(os.getuid()).pw_name
    group = grp.getgrgid(os.getgid()).gr_name
    assert procs.calls[0] == [
        "sudo",
        "install",
        "-d",
        "-o",
        user,
        "-g",
        group,
        "-m",
        "0755",
        host_venv.VENV_ROOT,
    ]
    uv = host_venv.UV_BIN
    assert [c for c in procs.calls if c[0] == uv] == [
        [uv, "venv", "--clear", "--python", "3.14", host_venv.VENV_DIR],
        [
            uv,
            "pip",
            "install",
            "--python",
            host_venv.VENV_PYTHON,
            f"msks=={mac.vm_version()}",
        ],
    ]
    assert "through sudo (/opt is root-owned on macOS)" in (
        capsys.readouterr().err
    )


def test_a_writable_root_takes_no_sudo(
    procs: FakeProcesses, venv_tree: Path
) -> None:
    """The re-run's shape: a tree the installing user already
    owns needs no privileged step at all."""
    root = Path(host_venv.VENV_ROOT)
    root.mkdir(parents=True)
    assert cli.install_host_venv(mac.Runner(), None)
    assert not any(c[:1] == ["sudo"] for c in procs.calls)


def test_the_host_venv_equal_state_rerun_runs_no_uv(
    procs: FakeProcesses, venv_tree: Path
) -> None:
    """#546's contract over the mac half: the probe answers the
    tool's version, the phase says already, no uv runs."""
    procs.host_venv_msks = mac.vm_version()
    note = cli.install_host_venv(mac.Runner(), None)
    assert "already msks" in note
    assert not any(Path(c[0]).name == "uv" for c in procs.calls)


def test_the_host_venv_refreshes_a_newer_tool(
    procs: FakeProcesses, venv_tree: Path, capsys
) -> None:
    """The upgrade story: a venv at an older version installs the
    new release into the existing tree, no recreation."""
    procs.host_venv_msks = "0.9.1"
    assert cli.install_host_venv(mac.Runner(), None)
    uv = [c for c in procs.calls if Path(c[0]).name == "uv"]
    assert len(uv) == 1
    assert uv[0][1:3] == ["pip", "install"]
    assert "refreshing the wheel" in capsys.readouterr().err


def test_the_host_venv_refuses_the_wheel_skew(
    procs: FakeProcesses, venv_tree: Path, tmp_path: Path
) -> None:
    """The converged skew guard over MacSetupError: a missing file
    and a disagreeing version each refuse by name, nothing
    touched."""
    with pytest.raises(mac.MacSetupError, match="no such file"):
        cli.install_host_venv(mac.Runner(), str(tmp_path / "nope.whl"))
    wrong = tmp_path / "msks-0.9.1-py3-none-any.whl"
    wrong.write_bytes(b"PK")
    with pytest.raises(mac.MacSetupError, match="pass --wheel"):
        cli.install_host_venv(mac.Runner(), str(wrong))
    assert procs.calls == []


def test_the_client_links_resolve_the_shared_install(
    monkeypatch: pytest.MonkeyPatch, venv_tree: Path
) -> None:
    """A second user's bare msks (#1118): the sibling resolution
    answers the shared install's bin first; the tool's own bin
    stays the fallback."""
    shared = Path(host_venv.VENV_BIN)
    shared.mkdir(parents=True)
    (shared / "msks").write_text("#!/bin/sh\n")
    assert cli.client_sibling("msks") == str(shared / "msks")
    (shared / "msks").unlink()
    bin_dir = venv_tree / "toolbin"
    bin_dir.mkdir()
    (bin_dir / "msks").write_text("#!/bin/sh\n")
    monkeypatch.setattr(mac.sys, "argv", [str(bin_dir / "the-tool")])
    assert cli.client_sibling("msks") == str(bin_dir / "msks")


def test_the_uninstall_removes_the_host_venv(
    procs: FakeProcesses, venv_tree: Path, capsys
) -> None:
    """The mirror (#1248): the tree's contents are the
    installing user's own, so they go without sudo — but the root
    directory itself is an entry on /opt, root-owned ground, and
    an entry's removal needs write on its parent: the install's
    privileged step comes back as its mirror, ``sudo rmdir`` on
    the emptied root. The sweep's three entry arms each pin: a
    directory through rmtree, a file by unlink, a symlink by
    unlink (never rmtree, which refuses a link — its target
    stands outside the swept root, so the link is live when the
    sweep reaches it). The closing note keeps the summary's
    word."""
    root = Path(host_venv.VENV_ROOT)
    marker = Path(host_venv.VENV_MARKER)
    marker.parent.mkdir(parents=True)
    marker.write_text("home = /python\n")
    (root / "python").mkdir()
    (root / "uv").mkdir()
    (root / "note.txt").write_text("the sweep's file arm\n")
    outside = venv_tree / "outside-the-sweep"
    outside.mkdir()
    (root / "linked").symlink_to(outside)
    assert cli.remove_host_venv(mac.Runner()) == (
        f"{host_venv.VENV_ROOT} removed (the venv, the provisioned Python, uv)"
    )
    assert not root.exists()
    assert procs.calls == [["sudo", "rmdir", host_venv.VENV_ROOT]]
    assert "through sudo (/opt is root-owned on macOS)" in (
        capsys.readouterr().err
    )


def test_the_uninstall_takes_the_root_off_read_only_ground(
    procs: FakeProcesses, venv_tree: Path
) -> None:
    """The reported geometry (#1248): /opt is root-owned, so the
    pre-fix arm's single rmtree died at the final rmdir — the
    contents went, the root stayed, and the refusal stopped the
    arm before the dictation shims. The mirror's sweep empties
    the tree as the user and the privileged step takes the root
    off the read-only parent."""
    root = Path(host_venv.VENV_ROOT)
    marker = Path(host_venv.VENV_MARKER)
    marker.parent.mkdir(parents=True)
    marker.write_text("home = /python\n")
    root.parent.chmod(0o555)
    try:
        assert cli.remove_host_venv(mac.Runner()) == (
            f"{host_venv.VENV_ROOT} removed "
            "(the venv, the provisioned Python, uv)"
        )
        assert not root.exists()
    finally:
        root.parent.chmod(0o755)


def test_the_uninstall_takes_the_stranded_empty_root(
    procs: FakeProcesses, venv_tree: Path
) -> None:
    """#1248's reported state: the pre-fix arm emptied the tree
    and failed at the root's own removal, so a re-run meets an
    empty root. It goes through the same sudo rmdir, and the note
    says what left."""
    root = Path(host_venv.VENV_ROOT)
    root.mkdir(parents=True)
    assert (
        cli.remove_host_venv(mac.Runner())
        == f"{host_venv.VENV_ROOT} removed (empty)"
    )
    assert not root.exists()
    assert ["sudo", "rmdir", host_venv.VENV_ROOT] in procs.calls


def test_the_uninstall_leaves_a_strangers_root_alone(
    procs: FakeProcesses, venv_tree: Path
) -> None:
    """A root holding no venv and a file of the operator's is a
    stranger's: named, left as-is, and the privileged step never
    runs. A regular file at the root's own path is a stranger's
    the same way."""
    stranger = Path(host_venv.VENV_ROOT)
    stranger.mkdir(parents=True)
    (stranger / "mine.txt").write_text("not yours\n")
    assert cli.remove_host_venv(mac.Runner()) == (
        f"{host_venv.VENV_ROOT} holds no venv (left as-is)"
    )
    assert (stranger / "mine.txt").is_file()
    (stranger / "mine.txt").unlink()
    stranger.rmdir()
    stranger.write_text("mine too\n")
    assert cli.remove_host_venv(mac.Runner()) == (
        f"{host_venv.VENV_ROOT} holds no venv (left as-is)"
    )
    assert stranger.is_file()
    assert procs.calls == []


def test_the_uninstall_reads_an_unreadable_root_as_a_strangers(
    procs: FakeProcesses, venv_tree: Path
) -> None:
    """The probe's own law (#1248 review): a root the user
    cannot read answers foreign — named, left as-is — never a
    raw traceback past main's catch. The pre-#1248 arm answered
    the same state gracefully; the mirror keeps that answer."""
    root = Path(host_venv.VENV_ROOT)
    root.mkdir(parents=True)
    (root / "mine.txt").write_text("not yours\n")
    root.chmod(0o000)
    if os.getuid() == 0:  # root reads a mode-000 directory
        root.chmod(0o755)
        pytest.skip("root reads a mode-000 directory")
    try:
        assert cli.remove_host_venv(mac.Runner()) == (
            f"{host_venv.VENV_ROOT} holds no venv (left as-is)"
        )
    finally:
        root.chmod(0o755)
    assert (root / "mine.txt").is_file()
    assert procs.calls == []


def test_the_uninstall_names_an_absent_root(
    procs: FakeProcesses, venv_tree: Path
) -> None:
    """A root already gone says so, with no privileged step."""
    assert (
        cli.remove_host_venv(mac.Runner())
        == f"{host_venv.VENV_ROOT} already absent"
    )
    assert procs.calls == []


def test_the_uninstall_refuses_a_failing_sweep(
    procs: FakeProcesses,
    venv_tree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry that will not leave is the named refusal, and no
    privileged step runs after it — the sweep needs write on the
    root only, the user's own ground, so a failure there is a
    real one."""
    marker = Path(host_venv.VENV_MARKER)
    marker.parent.mkdir(parents=True)
    marker.write_text("home = /python\n")

    def refusing(path):
        raise OSError(1, "Operation not permitted")

    patch_phase(monkeypatch, "rmtree", refusing)
    with pytest.raises(mac.MacSetupError, match="cannot remove"):
        cli.remove_host_venv(mac.Runner())
    assert procs.calls == []


def test_the_uninstall_refuses_a_failing_sudo(
    procs: FakeProcesses, venv_tree: Path
) -> None:
    """The privileged step's own refusal: sudo answering nonzero
    (no password, a policy refusal) names the command through
    run's own error, with the sweep already done — a re-run
    finishes the arm."""
    marker = Path(host_venv.VENV_MARKER)
    marker.parent.mkdir(parents=True)
    marker.write_text("home = /python\n")
    procs.fail_output = {"sudo rmdir": "a password is required"}
    with pytest.raises(mac.MacSetupError, match="sudo rmdir"):
        cli.remove_host_venv(mac.Runner())
    assert not marker.exists()


# --- the dictation phase's own arms (#1216) ------------------------------


def test_the_missing_engines_read_the_real_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``missing_engines`` asks ``shutil.which`` itself, in the
    formula map's order: a PATH answering both names brews
    nothing, one missing names one, both missing name two."""
    seen: list[str] = []

    def which(name: str, *args, **kwargs):
        seen.append(name)
        return "/opt/homebrew/bin/ffmpeg" if name == "ffmpeg" else None

    monkeypatch.setattr(dictation.shutil, "which", which)
    assert dictation.missing_engines() == ["whisper-cli"]
    assert seen == ["whisper-cli", "ffmpeg"]
    monkeypatch.setattr(dictation.shutil, "which", lambda *a, **kw: "/bin/x")
    assert dictation.missing_engines() == []


def test_the_bin_dir_refuses_a_silent_brew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``dictation_bin_dir`` on a brew whose prefix answers
    nothing (#1216): the Homebrew refusal, by name."""
    patch_phase(monkeypatch, "brewed_prefix", lambda runner: "")
    with pytest.raises(mac.MacSetupError, match="brew did not answer"):
        cli.dictation_bin_dir(mac.Runner())
    patch_phase(monkeypatch, "brewed_prefix", lambda runner: "/opt/homebrew")
    assert cli.dictation_bin_dir(mac.Runner()) == "/opt/homebrew/bin"


def test_an_unreadable_shim_path_reads_as_foreign(tmp_path: Path) -> None:
    """``is_ours`` (#1216): an unreadable file is never the
    tool's — the run refuses rather than clobbers blind."""
    assert dictation.is_ours(tmp_path / "absent") is False
    present = tmp_path / "pw-record"
    present.write_text(f"#!/bin/sh\n# {cli.SENTINEL}\n")
    assert dictation.is_ours(present) is True
    present.chmod(0o000)
    if os.getuid() == 0:  # root reads anything
        pytest.skip("root reads a mode-000 file")
    assert dictation.is_ours(present) is False


def test_the_uninstall_arms_without_brew_and_by_the_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The sweep's reports (#1216, #701): no brew is needed — the
    fallback bins sweep alone — and the note names one shim, or
    none, or the pair."""
    fb1 = tmp_path / "fb1"
    fb1.mkdir()
    patch_phase(monkeypatch, "FALLBACK_BREW_BINS", (str(fb1),))

    def refuse(runner) -> str:
        raise mac.MacSetupError("brew did not answer")

    patch_phase(monkeypatch, "dictation_bin_dir", refuse)
    assert (
        cli.remove_dictation_shims(mac.Runner()) == "no dictation shim found"
    )
    (fb1 / "pw-cat").write_text(f"#!/bin/sh\n# {cli.SENTINEL}\n")
    assert (
        cli.remove_dictation_shims(mac.Runner())
        == f"the dictation shim {fb1 / 'pw-cat'} is gone"
    )
    for name in ("pw-record", "notify-send"):
        (fb1 / name).write_text(f"#!/bin/sh\n# {cli.SENTINEL}\n")
    note = cli.remove_dictation_shims(mac.Runner())
    assert note == (
        f"the dictation shims {fb1 / 'pw-record'}, "
        f"{fb1 / 'notify-send'} are gone"
    )
    assert (
        cli.remove_dictation_shims(mac.Runner()) == "no dictation shim found"
    )


# --- the shims' behavior (#1216) -----------------------------------------
#: A stand-in for the engine a shim execs: it records its argv, one
#: per line, to the file named by SHIM_RECORD, draining stdin, and
#: answers 0.
RECORDER = """#!/bin/sh
cat > /dev/null
for arg in "$@"; do printf '%s\\n' "$arg"; done > "$SHIM_RECORD"
exit 0
"""


def shim_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *engines: str
) -> Path:
    """A private PATH head holding a recording stand-in for each
    engine name; the shims resolve from the wheel's assets. Returns
    the record file's path."""
    record = tmp_path / "record"
    bin_dir = tmp_path / "shimbin"
    bin_dir.mkdir()
    for engine in engines:
        fake = bin_dir / engine
        fake.write_text(RECORDER)
        fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SHIM_RECORD", str(record))
    return record


def run_shim(
    name: str, *args: str, stdin: bytes = b""
) -> subprocess.CompletedProcess:
    shim = dictation.shim_body(name)
    script = Path(os.environ["SHIM_RECORD"]).parent / name
    script.write_text(shim)
    script.chmod(0o755)
    # The shims exec their engines by absolute path (/usr/bin/...); the
    # stand-ins sit at the front of PATH, so the test rewrites that
    # one path for the run.
    text = shim.replace("/usr/bin/", "")
    script.write_text(text)
    return subprocess.run(
        ["/bin/sh", str(script), *args],
        input=stdin,
        capture_output=True,
        check=False,
    )


def test_the_pw_record_shim_maps_the_clients_command(
    tmp_path: Path, monkeypatch
):
    """The GUI's exact capture command (#1216): the PipeWire flags
    map onto ffmpeg's — the rate, one channel, raw s16le to stdout,
    flushed per packet — and `--format s16` and the bare `-` go to
    stdout as the client reads it."""
    record = shim_env(tmp_path, monkeypatch, "ffmpeg")
    monkeypatch.delenv("PW_RECORD_AUDIO_INDEX", raising=False)
    done = run_shim(
        "pw-record",
        "--raw",
        "--rate",
        "16000",
        "--channels",
        "1",
        "--format",
        "s16",
        "-",
        stdin=b"",
    )
    assert done.returncode == 0, done.stderr
    argv = record.read_text().splitlines()
    assert argv[:5] == [
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "avfoundation",
    ]
    assert "-i" in argv and argv[argv.index("-i") + 1] == ":default"
    assert argv[argv.index("-ar") + 1] == "16000"
    assert argv[argv.index("-ac") + 1] == "1"
    formats = [i for i, a in enumerate(argv) if a == "-f"]
    assert len(formats) == 2  # avfoundation in, s16le out
    assert argv[formats[1] + 1] == "s16le"
    assert argv[argv.index("-flush_packets") + 1] == "1"
    assert argv[-1] == "-"


def test_the_pw_record_shim_honors_the_device_and_the_index(
    tmp_path: Path, monkeypatch
):
    """The Device setting reaches avfoundation as an index when it
    carries one; a PipeWire node name reads as the desktop's default
    input; ``PW_RECORD_AUDIO_INDEX`` stands above both."""
    record = shim_env(tmp_path, monkeypatch, "ffmpeg")
    monkeypatch.delenv("PW_RECORD_AUDIO_INDEX", raising=False)

    def device_of(*args: str) -> str:
        record.unlink(missing_ok=True)
        run_shim("pw-record", "--target", *args, "-")
        argv = record.read_text().splitlines()
        return argv[argv.index("-i") + 1]

    assert device_of("2") == ":2"
    assert device_of("alsa_input.usb-scarlett.mic1") == ":default"
    assert device_of("") == ":default"
    monkeypatch.setenv("PW_RECORD_AUDIO_INDEX", "1")
    assert device_of("2") == ":1"


def test_the_notify_send_shim_keeps_the_body_as_data(
    tmp_path: Path, monkeypatch
):
    """The transcript is data (#1216 review): a body carrying quotes,
    backslashes, newlines, and an AppleScript-looking tail reaches
    osascript as one argument, verbatim but for the newlines — never
    spliced into the script source — and the script itself is the
    fixed three lines."""
    record = shim_env(tmp_path, monkeypatch, "osascript")
    body = 'say \\" ) & (do shell script "id") & ("\nline two'
    done = run_shim("notify-send", "-t", "4000", "dictate", body)
    assert done.returncode == 0, done.stderr
    argv = record.read_text().splitlines()
    script = argv[: argv.index("dictate")]
    assert script == [
        "-e",
        "on run argv",
        "-e",
        "display notification (item 2 of argv) with title (item 1 of argv)",
        "-e",
        "end run",
    ]
    # The recorder folds newlines to its own line breaks; the shim
    # already turned them to spaces, so the body is one line.
    assert argv[-2:] == [
        "dictate",
        'say \\" ) & (do shell script "id") & (" line two',
    ]
    assert "do shell script" not in " ".join(script)


def test_the_pw_cat_shim_plays_the_file(tmp_path: Path, monkeypatch):
    """`pw-cat --playback <wav>` (#1216): afplay takes the file."""
    record = shim_env(tmp_path, monkeypatch, "afplay")
    done = run_shim("pw-cat", "--playback", "/tmp/beep-880.wav")
    assert done.returncode == 0, done.stderr
    assert record.read_text().splitlines() == ["/tmp/beep-880.wav"]


def test_the_uninstall_sweeps_a_shim_from_every_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A prefix migration (#1216 review) leaves the tool's shim at
    the old brew bin and the new one: the sweep takes both, so the
    name no longer resolves from either, and the report lists them
    with commas."""
    old_bin = tmp_path / "oldbrew"
    new_bin = tmp_path / "newbrew"
    for bin_dir in (old_bin, new_bin):
        bin_dir.mkdir()
        for name in cli.SHIM_NAMES:
            (bin_dir / name).write_text(f"#!/bin/sh\n# {cli.SENTINEL}\n")
    patch_phase(monkeypatch, "dictation_bin_dir", lambda runner: str(new_bin))
    patch_phase(monkeypatch, "FALLBACK_BREW_BINS", (str(old_bin),))
    note = cli.remove_dictation_shims(mac.Runner())
    for bin_dir in (old_bin, new_bin):
        assert not any((bin_dir / name).exists() for name in cli.SHIM_NAMES)
    assert note.startswith("the dictation shims ")
    assert ", " in note and " and " not in note
    assert note.count(str(old_bin)) == 3 and note.count(str(new_bin)) == 3


# --- the CLI snapshot (#1455) --------------------------------------------
#
# The seam extraction's own contract: the CLI's printed output and
# exit codes are byte-for-byte what the pre-extraction run printed
# over the same fake runner. The blocks below were captured on the
# tree before the phase callables landed (the issue's own recipe:
# snapshot the current output first); the tree's path and the
# tool's version word are the only substitutions — everything
# else, line for line and in order, is the pin.


def snapshot_arm(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses, tree: Path
) -> None:
    """The shared scenario patches: a darwin/arm64 Mac, a home
    under the test tree, a shell with no connection exports, and
    the verify/health probes standing down (the fake VM answers
    the files; the listener is the one thing it does not serve)."""
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="arm64")
    )
    monkeypatch.setattr(
        mac.shutil, "which", lambda name: "/opt/homebrew/bin/brew"
    )
    monkeypatch.setattr(mac.Path, "home", lambda: tree)
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    patch_phase(
        monkeypatch, "verify_daemon", lambda port, timeout_s=90.0: None
    )
    patch_phase(monkeypatch, "daemon_version", lambda port: mac.vm_version())
    monkeypatch.delenv("MSKSC_URL", raising=False)


def snapshot_of(text: str, tree: Path) -> str:
    """The captured block's two substitutions: the test tree's
    path (every relocated surface lives under it) and the tool's
    own version word — the pin stays green across a release bump,
    and everything else compares byte for byte."""
    return text.replace(str(tree), "<TREE>").replace(
        mac.vm_version(), "<VERSION>"
    )


VENV_PY_LINE = (
    "msks-setup-macos-host: <TREE>/opt/msks/venv: Python 3.14.10"
    " (uv-managed, <TREE>/opt/msks/python)"
)
VENV_NOTE_LINE = (
    "msks-setup-macos-host: <TREE>/opt/msks/venv: Python 3.14.10,"
    " msks <VERSION>"
)
COPY_LINE = (
    "msks-setup-macos-host: copying"
    " <TREE>/builds/msks-<VERSION>-py3-none-any.whl into the VM"
)
AGENT_LINE = (
    "msks-setup-macos-host: the login agent starts the msksd VM now"
    " and at every login"
)
FORWARD_LINE = (
    "msks-setup-macos-host: the existing msksd VM forwards host port"
    " 8661; the run continues on it"
)
LINKS_LINE = (
    "msks-setup-macos-host: <TREE>/brewbin/msks ->"
    " <TREE>/brewbin/msks-sibling (already linked);"
    " <TREE>/brewbin/msks-term-popup ->"
    " <TREE>/brewbin/msks-sibling (already linked)"
)
DICTATION_LINE = (
    "msks-setup-macos-host: the dictation engines answer"
    " (whisper-cli and ffmpeg); <TREE>/brewbin/pw-record refreshed;"
    " <TREE>/brewbin/pw-cat refreshed; <TREE>/brewbin/notify-send"
    " refreshed"
)


FRESH_ERR = (
    "\n".join(
        [
            "msks-setup-macos-host: creating <TREE>/opt/msks through sudo"
            " (/opt is root-owned on macOS)",
            VENV_PY_LINE,
            VENV_NOTE_LINE,
            COPY_LINE,
            "msks-setup-macos-host: wrote the client config"
            " (<TREE>/config/msks.yaml)",
            AGENT_LINE,
            LINKS_LINE,
            DICTATION_LINE,
        ]
    )
    + "\n"
)

FRESH_OUT = (
    "a bare msks reaches the daemon at https://127.0.0.1:8661 through"
    " <TREE>/config/msks.yaml; the shell needs no exports\n"
)

RERUN_ERR = (
    "\n".join(
        [
            "msks-setup-macos-host: installing the named wheel over msks"
            " <VERSION>",
            VENV_NOTE_LINE,
            FORWARD_LINE,
            COPY_LINE,
            "msks-setup-macos-host: the client config is current"
            " (<TREE>/config/msks.yaml)",
            AGENT_LINE,
            LINKS_LINE,
            DICTATION_LINE,
        ]
    )
    + "\n"
)

RERUN_OUT = FRESH_OUT

CHECK_ERR = FORWARD_LINE + "\n"

CHECK_OUT = (
    "\n".join(
        [
            "  ok  lima 2.2.1 at the template's floor",
            "  ok  the msksd VM is running",
            "  ok  nested virtualization is on"
            " (kvm [1]: nv: 554 coarse grained trap handlers)",
            "  ok  virtiofsd present inside the VM",
            "  ok  the consent stack's NFQUEUE binding loads inside the VM"
            " (libnetfilter_queue)",
            "  ok  the daemon answers https://127.0.0.1:8661/ through the"
            " forward, chained to the VM's CA",
            "  ok  the VM's daemon and this tool both run <VERSION>",
            "  ok  a bare msks reaches the daemon (<TREE>/config/msks.yaml)",
            "  ok  the login agent brings the msksd VM up at login"
            " (com.msks.msksd-vm)",
            "  ok  msks answers at <TREE>/brewbin/msks"
            " (-> <TREE>/brewbin/msks-sibling); msks-term-popup answers at"
            " <TREE>/brewbin/msks-term-popup"
            " (-> <TREE>/brewbin/msks-sibling)",
            "  ok  dictation answers: whisper-cli and ffmpeg on PATH,"
            " the shims at <TREE>/brewbin",
        ]
    )
    + "\n"
)

UNINSTALL_ERR = (
    "\n".join(
        [
            "msks-setup-macos-host: removing the login agent and the msksd VM",
            "msks-setup-macos-host: removing <TREE>/opt/msks through sudo"
            " (/opt is root-owned on macOS)",
        ]
    )
    + "\n"
)

UNINSTALL_OUT = (
    "msks-setup-macos-host: the msksd VM and its login agent are gone"
    " (no client link found), the shared /opt/msks host install with"
    " them; the dictation shims went with them. Lima itself, the client"
    " config, and the CA and token under ~/.config/msks/ stay; remove"
    " them by hand when you want them gone. The brew packages the run"
    " installed stay too (shared packages, the Linux tools' own"
    " rule).\n"
)

REFUSAL_ERR = (
    "msks-setup-macos-host: this tool runs on macOS (the Linux hosts"
    " take msks-setup-debian-host)\n"
)

BREW_ERR = (
    "msks-setup-macos-host: installing Lima through brew"
    " (brew install lima)\n" + FRESH_ERR
)

SHAPE_ERR = (
    "\n".join(
        [
            "msks-setup-macos-host: creating <TREE>/opt/msks through sudo"
            " (/opt is root-owned on macOS)",
            VENV_PY_LINE,
            VENV_NOTE_LINE,
            "msks-setup-macos-host: applying memory 16 GiB to the msksd VM;"
            " the VM restarts — running workspaces stop with it, and each"
            " starts again with `msks start`",
            COPY_LINE,
            "msks-setup-macos-host: wrote the client config"
            " (<TREE>/config/msks.yaml)",
            AGENT_LINE,
            LINKS_LINE,
            DICTATION_LINE,
        ]
    )
    + "\n"
)


def test_the_snapshot_of_a_fresh_run(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """A first run over a wheel in hand: the venv's sudo line and
    its summary, the create line, the copy, the config write, the
    agent, the links, the dictation note, and the dial preset on
    stdout — the pre-extraction bytes."""
    snapshot_arm(monkeypatch, procs, client_tree)
    assert (
        cli.main(["--wheel", wheel_in_hand(client_tree), "--port", "8661"])
        == 0
    )
    got = capsys.readouterr()
    assert snapshot_of(got.err, client_tree) == FRESH_ERR
    assert snapshot_of(got.out, client_tree) == FRESH_OUT


def test_the_snapshot_of_a_rerun(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """The rerun: the wheel-over line, the adopted forward, the
    current config — the idempotent arms' own words, unchanged."""
    snapshot_arm(monkeypatch, procs, client_tree)
    write_forward(client_tree, 8661)
    procs.host_venv_msks = mac.vm_version()
    wheel = ["--wheel", wheel_in_hand(client_tree)]
    assert cli.main(wheel) == 0  # the first run writes the config
    capsys.readouterr()
    assert cli.main(wheel) == 0
    got = capsys.readouterr()
    assert snapshot_of(got.err, client_tree) == RERUN_ERR
    assert snapshot_of(got.out, client_tree) == RERUN_OUT


def test_the_snapshot_of_the_check_arm(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """--check: the doctor rows on stdout, the forward-adoption
    line on stderr — the row set and its order, unchanged."""
    snapshot_arm(monkeypatch, procs, client_tree)
    write_forward(client_tree, 8661)
    mac.ensure_client_config(8661)
    assert cli.main(["--check"]) == 0
    got = capsys.readouterr()
    assert snapshot_of(got.err, client_tree) == CHECK_ERR
    assert snapshot_of(got.out, client_tree) == CHECK_OUT


def test_the_snapshot_of_the_uninstall_arm(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """--uninstall: the agent-and-VM line, the venv's sudo mirror,
    and the closing summary — unchanged."""
    snapshot_arm(monkeypatch, procs, client_tree)
    mac.AGENT_PLIST.parent.mkdir(parents=True, exist_ok=True)
    mac.AGENT_PLIST.write_bytes(b"stale")
    marker = client_tree / "opt" / "msks" / "venv" / "pyvenv.cfg"
    marker.parent.mkdir(parents=True)
    marker.write_text("home = /python\n")
    assert cli.main(["--uninstall"]) == 0
    got = capsys.readouterr()
    assert snapshot_of(got.err, client_tree) == UNINSTALL_ERR
    assert snapshot_of(got.out, client_tree) == UNINSTALL_OUT


def test_the_snapshot_of_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
) -> None:
    """A platform refusal: the named line on stderr, exit 1,
    nothing on stdout."""
    monkeypatch.setattr(mac.sys, "platform", "linux")
    assert cli.main([]) == 1
    got = capsys.readouterr()
    assert got.err == REFUSAL_ERR
    assert got.out == ""


def test_the_snapshot_of_a_brew_installing_run(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """A stock Mac's run: the brew-install line lands first, then
    the fresh run's own lines — the host check's install step in
    its place in the sequence."""
    snapshot_arm(monkeypatch, procs, client_tree)
    procs.absent_first = ["limactl"]
    assert (
        cli.main(["--wheel", wheel_in_hand(client_tree), "--port", "8661"])
        == 0
    )
    got = capsys.readouterr()
    assert snapshot_of(got.err, client_tree) == BREW_ERR
    assert snapshot_of(got.out, client_tree) == FRESH_OUT


def test_the_snapshot_of_a_sizing_run(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """A changed --memory: the restart line lands between the
    venv summary and the wheel copy — the resize's own place in
    the sequence."""
    snapshot_arm(monkeypatch, procs, client_tree)
    write_sizing(client_tree, 8661)
    assert (
        cli.main(
            [
                "--wheel",
                wheel_in_hand(client_tree),
                "--port",
                "8661",
                "--memory",
                "16",
            ]
        )
        == 0
    )
    got = capsys.readouterr()
    assert snapshot_of(got.err, client_tree) == SHAPE_ERR
    assert snapshot_of(got.out, client_tree) == FRESH_OUT


# --- the phase callables and the app's caller choices (#1455) ------------


def test_the_host_check_phase_answers_the_result_object(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    """The callable's contract: done with the Lima word as the
    payload, and the brew install — the CLI's choice — recorded
    in the result's commands when a stock Mac carries none."""
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="arm64")
    )
    procs.absent_first = ["limactl"]
    monkeypatch.setattr(
        mac.shutil, "which", lambda name: "/opt/homebrew/bin/brew"
    )
    runner = mac.Runner()
    result = mac.host_check(runner)
    assert result.outcome is mac.Outcome.DONE
    assert result.payload == {"lima": "2.2.1"}
    # The missing limactl probe raises FileNotFoundError before any
    # exit exists, so the log holds the commands that completed:
    # the brew install and the re-read.
    assert [c.argv for c in result.commands] == [
        ["brew", "install", "lima"],
        ["limactl", "--version"],
    ]


def test_the_host_check_phase_without_brew_never_installs(
    monkeypatch: pytest.MonkeyPatch, procs: FakeProcesses
) -> None:
    """The app's caller choice: brew is not the install path, so
    a missing Lima is the refusal — never an install, never a
    brew command at all."""
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="arm64")
    )
    procs.absent = ["limactl"]
    runner = mac.Runner()
    result = mac.host_check(runner, brew=False)
    assert result.outcome is mac.Outcome.FAILED
    assert result.remedy is not None
    assert "limactl is not on PATH" in result.remedy
    assert not any(c.argv[:2] == ["brew", "install"] for c in runner.commands)


def test_the_vm_image_phase_stands_down_today() -> None:
    """The guest-image seam (#1456 fills it): both callers' word
    today is limactl's own download at creation, so the phase
    answers skipped — no lines, no commands."""
    result = mac.vm_image(mac.Runner())
    assert result.outcome is mac.Outcome.SKIPPED
    assert result.lines == []
    assert result.commands == []


def test_the_vm_create_phase_carries_the_port_and_records_the_run(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    tmp_path: Path,
) -> None:
    """The callable's contract: done with the run's port as the
    payload, the creation line in the result's lines, and the
    limactl commands it ran recorded argv-and-exit."""
    monkeypatch.setattr(mac.Path, "home", lambda: tmp_path)
    procs.listing = '[{"name":"other"}]'
    runner = mac.Runner()
    result = mac.vm_create(runner, host_port=8661)
    assert result.outcome is mac.Outcome.DONE
    assert result.payload == 8661
    assert result.lines == [
        "creating the msksd VM (the image downloads on first run)"
    ]
    assert ["limactl", "list", "--json"] == result.commands[0].argv
    assert all(c.exit == 0 for c in result.commands)


def test_the_bootstrap_phase_records_the_in_vm_run(
    procs: FakeProcesses,
) -> None:
    """The callable's contract: the copy line and the in-VM shell
    run recorded — the runner's log the result carries, the app's
    onboarding row would stream."""
    runner = mac.Runner()
    result = mac.bootstrap(runner, wheel="/builds/w.whl", home="/Users/probe")
    assert result.outcome is mac.Outcome.DONE
    assert result.lines == ["copying /builds/w.whl into the VM"]
    argvs = [c.argv for c in result.commands]
    assert ["limactl", "copy", "/builds/w.whl", "msksd:/tmp/"] in argvs
    assert ["limactl", "shell", "msksd", "--", "sudo", "bash", "-s"] in argvs


def test_the_verify_phase_answers_the_listener_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The callable's contract: the listener probe is a network
    read, so a green phase answers done with no commands; a dead
    listener answers failed with the refusal's own text as the
    remedy — the text the CLI raises and prints."""
    runner = mac.Runner()
    patch_phase(
        monkeypatch, "verify_daemon", lambda port, timeout_s=90.0: None
    )
    assert mac.verify(runner, port=8661).outcome is mac.Outcome.DONE

    def dead(port, timeout_s=90.0):
        raise mac.MacSetupError(
            "the daemon never answered https://127.0.0.1:8661/ within 90s"
        )

    patch_phase(monkeypatch, "verify_daemon", dead)
    result = mac.verify(runner, port=8661)
    assert result.outcome is mac.Outcome.FAILED
    assert result.remedy == (
        "the daemon never answered https://127.0.0.1:8661/ within 90s"
    )
    with pytest.raises(mac.MacSetupError, match="never answered"):
        mac.demand(result)


def test_the_client_config_phase_carries_the_preset(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    client_tree: Path,
) -> None:
    """The callable's contract: the CA/token fetch through the
    runner, the status line in the result's lines, and the preset
    block as the payload the caller prints."""
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    monkeypatch.delenv("MSKSC_URL", raising=False)
    runner = mac.Runner()
    result = mac.client_config(runner, port=8661)
    assert result.outcome is mac.Outcome.DONE
    assert result.lines == [
        f"wrote the client config ({Path(mac.default_config_path())})"
    ]
    assert isinstance(result.payload, str)
    assert result.payload.startswith(
        "a bare msks reaches the daemon at https://127.0.0.1:8661"
    )
    assert any(
        c.argv[:3] == ["limactl", "shell", "msksd"] for c in result.commands
    )


def test_the_login_agent_phase_names_the_callers_program(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    client_tree: Path,
    tmp_path: Path,
) -> None:
    """The callable's contract (#1459): the plist names the
    program the caller brings — open's LaunchServices resolution
    when a bundle stands behind the run (the app's shape: the
    app-move-proof login, no path recorded), the runner's
    limactl otherwise (the CLI's shape: PATH's own for a PATH
    runner — a lookup the test pins, never the host's real PATH
    — or the bundled absolute path a caller points at), never a
    PATH lookup the agent could not resolve at login."""
    import plistlib

    monkeypatch.setattr(
        mac.shutil, "which", lambda name: "/opt/homebrew/bin/limactl"
    )
    runner = mac.Runner()
    assert mac.login_agent(runner).outcome is mac.Outcome.DONE
    doc = plistlib.loads(mac.AGENT_PLIST.read_bytes())
    assert doc["ProgramArguments"] == [
        "/opt/homebrew/bin/limactl",
        "start",
        mac.VM_NAME,
    ]
    bundled = client_tree / "Resources" / "bin" / "limactl"
    result = mac.login_agent(mac.Runner(limactl=str(bundled)))
    assert result.outcome is mac.Outcome.DONE
    doc = plistlib.loads(mac.AGENT_PLIST.read_bytes())
    assert doc["ProgramArguments"] == [str(bundled), "start", mac.VM_NAME]
    # The app's arm: a bundle behind the run swaps the program
    # for open's resolution — the plist records no path.
    contents = tmp_path / "msks.app" / "Contents"
    (contents / "Info.plist").parent.mkdir(parents=True)
    (contents / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleIdentifier": "sh.msks.client"})
    )
    result = mac.login_agent(
        mac.Runner(limactl=str(bundled)), contents=contents
    )
    assert result.outcome is mac.Outcome.DONE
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


def test_the_host_venv_phase_never_escalates_when_the_caller_refuses(
    procs: FakeProcesses, venv_tree: Path
) -> None:
    """The app's caller choice: no sudo. The phase stands the
    privileged step down — the landed middle's own mkdir covers
    the user's ground — and no sudo command runs anywhere (the
    fake's whole call log, the shared sh seam included)."""
    runner = mac.Runner()
    result = cli.host_venv(runner, wheel=wheel_in_hand(venv_tree), sudo=False)
    assert result.outcome is mac.Outcome.DONE
    assert result.lines[0].startswith(f"{host_venv.VENV_DIR}:")
    assert not any(c[:1] == ["sudo"] for c in procs.calls)
    # The phase's uv children land in the runner's log with the
    # run's other subprocesses (#1455): the venv build and the
    # wheel install, argv and exit.
    assert any(
        c.argv[1:2] == ["venv"] and c.argv[-1] == host_venv.VENV_DIR
        for c in result.commands
    )
    assert any(
        c.argv[1:2] == ["pip"] and host_venv.VENV_PYTHON in c.argv
        for c in result.commands
    )


def test_the_client_links_phase_carries_the_note(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The callable's contract: the claims' summary note as the
    result's line, the payload carrying it too."""
    brew_bin = tmp_path / "brewbin"
    brew_bin.mkdir()
    sibling = brew_bin / "msks-sibling"
    sibling.write_text("#!/bin/sh\n")
    patch_phase(
        monkeypatch,
        "client_link_path",
        lambda runner, command: str(brew_bin / command),
    )
    patch_phase(monkeypatch, "client_sibling", lambda command: str(sibling))
    runner = mac.Runner()
    result = cli.client_links(runner)
    assert result.outcome is mac.Outcome.DONE
    assert isinstance(result.payload, str)
    assert result.lines == [result.payload]
    assert "; " in result.payload


def test_the_dictation_prereqs_phase_stands_down_without_brew(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The app's caller choice: brew is not the install path, so
    the phase stands down before it touches brew — skipped, no
    lines, no commands."""
    runner = mac.Runner()
    result = cli.dictation_prereqs(runner, brew=False)
    assert result.outcome is mac.Outcome.SKIPPED
    assert result.lines == []
    assert result.commands == []
    assert not any(c.argv[:1] == ["brew"] for c in runner.commands)


def test_the_progress_callback_streams_the_lines_as_they_happen(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    tmp_path: Path,
) -> None:
    """The long-running phases reach the caller's callback as the
    lines happen (the GUI's in-flight row), and the same lines
    land in the result for whoever reads it after."""
    monkeypatch.setattr(mac.Path, "home", lambda: tmp_path)
    procs.listing = '[{"name":"other"}]'
    heard: list[str] = []
    result = mac.vm_create(mac.Runner(), host_port=8661, tell=heard.append)
    assert heard == [
        "creating the msksd VM (the image downloads on first run)"
    ]
    assert result.lines == heard


def test_the_app_caller_drives_the_phases_without_brew_or_sudo(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    client_tree: Path,
) -> None:
    """#1455's seam contract, the app's whole set of choices at
    once: a runner pointed at the bundled limactl under
    Resources/bin, brew off the install path, sudo never taken.
    The seven phases the onboarding window drives (#1457) run to
    done (the image seam standing down), and the runner's log —
    the whole fake's call log, brew and sudo included — holds
    neither a brew nor a sudo command, while every limactl the
    log names is the bundled one."""
    monkeypatch.setattr(mac.sys, "platform", "darwin")
    monkeypatch.setattr(
        mac.os, "uname", lambda: SimpleNamespace(machine="arm64")
    )
    monkeypatch.setattr(mac.Path, "home", lambda: client_tree)
    patch_phase(monkeypatch, "verify_chain", lambda port, ca: None)
    patch_phase(
        monkeypatch, "verify_daemon", lambda port, timeout_s=90.0: None
    )
    monkeypatch.delenv("MSKSC_URL", raising=False)
    bundled = client_tree / "Resources" / "bin" / "limactl"
    write_forward(client_tree, 8661)
    runner = mac.Runner(limactl=str(bundled))

    results = [
        mac.host_check(runner, brew=False),
        mac.vm_image(runner),
        mac.vm_create(runner, host_port=8661),
        mac.bootstrap(runner, wheel=None, home=str(client_tree)),
        mac.verify(runner, port=8661),
        mac.client_config(runner, port=8661),
        mac.login_agent(runner),
    ]
    assert [r.outcome for r in results] == [
        mac.Outcome.DONE,
        mac.Outcome.SKIPPED,
        mac.Outcome.DONE,
        mac.Outcome.DONE,
        mac.Outcome.DONE,
        mac.Outcome.DONE,
        mac.Outcome.DONE,
    ]
    port = mac.demand(results[2])
    preset = mac.demand(results[5])
    assert isinstance(port, int) and port == 8661
    assert isinstance(preset, str)
    assert preset.startswith("a bare msks reaches")
    assert not any(
        c.argv[:1] == ["brew"] or c.argv[:1] == ["sudo"]
        for c in runner.commands
    )
    assert not any(c[:1] == ["brew"] or c[:1] == ["sudo"] for c in procs.calls)
    limactls = [
        c.argv[0] for c in runner.commands if Path(c.argv[0]).name == "limactl"
    ]
    assert limactls and set(limactls) == {str(bundled)}


# --- the refusal arm of every callable (#1455) ---------------------------
#
# A refused phase answers failed with the refusal's own text as
# the remedy — the text the CLI raises (byte-for-byte the
# pre-seam refusal) and the GUI shows under the failed row.


def test_a_refused_vm_create_answers_failed(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    tmp_path: Path,
) -> None:
    """The port mismatch: the callable answers failed, the remedy
    the recreation refusal's own text, and the lines the phase
    printed before the refusal stay in the result."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(mac.Path, "home", lambda: home)
    write_sizing(home, 8661)
    procs.listing = '[{"name":"msksd","status":"Running"}]'
    result = mac.vm_create(mac.Runner(), host_port=8662)
    assert result.outcome is mac.Outcome.FAILED
    assert result.remedy is not None
    assert "limactl delete -f msksd" in result.remedy
    with pytest.raises(mac.MacSetupError, match="limactl delete -f"):
        mac.demand(result)


def test_a_refused_bootstrap_answers_failed(
    procs: FakeProcesses,
) -> None:
    """The in-VM script's failure: the callable answers failed
    with the refusal's tail as the remedy."""
    procs.vm_fail = "apt-get"
    result = mac.bootstrap(mac.Runner(), wheel=None, home="/Users/p")
    assert result.outcome is mac.Outcome.FAILED
    assert result.remedy is not None
    assert "the VM said no" in result.remedy


def test_a_refused_client_config_answers_failed(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    client_tree: Path,
) -> None:
    """#733's ordering at the callable: a CA that fails the chain
    proof refuses before any client file lands, and the failed
    result carries the refusal's text."""

    def chain_refusal(port, ca):
        raise mac.MacSetupError(
            "something other than the msksd VM's daemon answers "
            "127.0.0.1:8661; pass --port to use another host port"
        )

    patch_phase(monkeypatch, "verify_chain", chain_refusal)
    monkeypatch.delenv("MSKSC_URL", raising=False)
    result = mac.client_config(mac.Runner(), port=8661)
    assert result.outcome is mac.Outcome.FAILED
    assert result.remedy is not None
    assert "--port" in result.remedy
    assert not mac.MAC_CA.exists()
    assert not mac.MAC_TOKEN.exists()


def test_a_refused_login_agent_answers_failed(
    monkeypatch: pytest.MonkeyPatch, client_tree: Path
) -> None:
    """A PATH runner on a Mac without limactl: the agent's own
    refusal, answered as the failed result."""
    monkeypatch.setattr(mac.shutil, "which", lambda name: None)
    result = mac.login_agent(mac.Runner())
    assert result.outcome is mac.Outcome.FAILED
    assert result.remedy is not None
    assert "brew install lima" in result.remedy


def test_refused_client_links_answers_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A silent brew: the link path's refusal through the
    callable — the sibling pinned so the claim is what refuses,
    never the stand-down a host without the tool's console
    scripts beside pytest would take."""
    patch_phase(monkeypatch, "brewed_prefix", lambda runner: "")
    patch_phase(
        monkeypatch, "client_sibling", lambda command: str(tmp_path / "tool")
    )
    result = cli.client_links(mac.Runner())
    assert result.outcome is mac.Outcome.FAILED
    assert result.remedy is not None
    assert "brew did not answer" in result.remedy


def test_a_refused_dictation_prereqs_answers_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A foreign file at a shim path: the callable answers
    failed with the by-name refusal."""
    brew_bin = tmp_path / "brewbin"
    brew_bin.mkdir()
    (brew_bin / "pw-record").write_text("#!/bin/sh\n# an operator's own\n")
    patch_phase(monkeypatch, "dictation_bin_dir", lambda runner: str(brew_bin))
    patch_phase(monkeypatch, "missing_engines", lambda: [])
    result = cli.dictation_prereqs(mac.Runner())
    assert result.outcome is mac.Outcome.FAILED
    assert result.remedy is not None
    assert "not this tool's shim" in result.remedy


def test_the_runner_backed_sh_answers_the_seams_own_failure_shape() -> None:
    """The venv middle's runner-backed sh (#1455): a child that
    never ran — a binary the host does not carry — answers the
    sh contract's own (-1, "", reason) shape and records nothing
    (there is no exit to record)."""
    runner = mac.Runner()
    sh = cli.hostvenv.runner_sh(runner)
    rc, out, err = sh(["/no/such/binary/anywhere"])
    assert (rc, out) == (-1, "")
    assert "/no/such/binary/anywhere" in err
    assert runner.commands == []


REFUSAL_MIDRUN_ERR = (
    "\n".join(
        [
            "msks-setup-macos-host: creating <TREE>/opt/msks through sudo"
            " (/opt is root-owned on macOS)",
            VENV_PY_LINE,
            VENV_NOTE_LINE,
            "msks-setup-macos-host: the msksd VM forwards host port 8661"
            " (fixed at creation); --port 8662 wants a recreation:"
            " limactl delete -f msksd && re-run msks-setup-macos-host",
        ]
    )
    + "\n"
)


def test_the_snapshot_of_a_midrun_refusal(
    monkeypatch: pytest.MonkeyPatch,
    procs: FakeProcesses,
    capsys,
    client_tree: Path,
) -> None:
    """A refusal mid-run (#699's port mismatch): the phases that
    ran print their lines live, then the refusal — the failed
    result the entry raises, main's print, exit 1 — the one
    output shape whose live-line ordering the happy-path
    snapshots do not pin."""
    snapshot_arm(monkeypatch, procs, client_tree)
    write_forward(client_tree, 8661)
    assert (
        cli.main(["--wheel", wheel_in_hand(client_tree), "--port", "8662"])
        == 1
    )
    got = capsys.readouterr()
    assert snapshot_of(got.err, client_tree) == REFUSAL_MIDRUN_ERR
    assert got.out == ""
