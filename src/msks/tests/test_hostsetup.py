"""Tests over ``msks-setup-debian-host`` (#546).

The privileged actions shell through the ``sh`` seam and the file
touches through ``write_file``/``read_file`` seams (doctor's run
shape), so the suite pins the plan deterministically: the refusal
order, the command sequence, the file contents, and the summary.
The live root path runs on a dev host the way the nfqbind probe
did; CI has no consumer of the retired script.
"""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import msks.server.hostsetup as hostsetup
import pytest
from msks.server.hostsetup import (
    MODULES,
    SYSCTL_FILE,
    SYSCTL_TEXT,
    WRAPPER,
    main,
)
from msks.server.hostsetup_fedora import FEDORA_PROFILE
from msks.spec import hosts as spec_hosts


def patch_phase(
    monkeypatch: pytest.MonkeyPatch, name: str, value: object
) -> None:
    """Patch *name* on every hostsetup submodule that carries it.

    The split package binds each phase helper in the submodule
    that defines or imports it, so a patch on the package root
    reaches nothing a phase calls; walking SUBMODULES with
    ``raising=False`` rebinds every copy the phases see."""
    for sub in hostsetup.SUBMODULES:
        monkeypatch.setattr(sub, name, value, raising=False)
    monkeypatch.setattr(hostsetup, name, value, raising=False)


CAPS = "cap_net_admin,cap_net_bind_service"


class Host:
    """The fake host: every tool present, every command green."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.writes: dict[str, str] = {}
        self.ip_forward = "1\n"
        # trixie's getcap sorts the caps its own way; the fake
        # mirrors that order to pin the order-insensitive readback.
        self.getcap_answer = (
            f"{WRAPPER} cap_net_bind_service,cap_net_admin=ep\n"
        )
        self.modprobe_fails: set[str] = set()
        self.modprobe_absent: set[str] = set()
        self.ambient = "0000000000001400"
        # ldconfig answers with both NFQUEUE sonames present by
        # default (#598); starving it dials the library install.
        self.ldconfig_answer = (
            "        libnetfilter_queue.so.1 "
            "(libc6,x86-64) => /lib/x86_64-linux-gnu/"
            "libnetfilter_queue.so.1\n"
            "        libnfnetlink.so.0 "
            "(libc6,x86-64) => /lib/x86_64-linux-gnu/libnfnetlink.so.0\n"
        )
        # The service phase's dials (#560, reshaped by #1080):
        # is-active's answer, the systemctl subcommands a run
        # must fail on, the account commands', and the binary
        # verification's.
        self.is_active = 0
        self.fail_systemctl: set[str] = set()
        self.adduser_rc = 0
        self.deluser_rc = 0
        self.useradd_rc = 0
        self.groupadd_rc = 0
        self.userdel_rc = 0
        self.groupdel_rc = 0
        self.verify_rc = 0
        self.sysctl_rc = 0
        # The uninstall phases' dials (#604): the landed files the
        # existence probe answers, the removals a run performed,
        # and the paths whose unlink refuses.
        self.files: set[str] = set()
        self.removals: list[str] = []
        self.fail_remove: set[str] = set()
        # The venv phase's dials (#1118): the version the shared
        # venv's probe answers (None answers absent or broken),
        # and the paths the fixture relocates under tmp_path —
        # the uv commands' effects land on the same tree the
        # phase reads back through bin_sibling().
        self.installed_msks: str | None = None
        self.venv_python = "/opt/msks/venv/bin/python"
        self.uv_python = "/opt/msks/uv/bin/python"
        self.uv_bin = "/opt/msks/uv/bin/uv"
        self.venv_dir = Path("/opt/msks/venv")
        self.command_envs: list[dict | None] = []
        self.command_timeouts: list[float] = []
        # The wheel's console scripts the fake's uv install lands
        # — a client-only wheel ships none, and the service phase
        # stands down over the empty resolution (#1118). The
        # length varies with the wheel under test.
        self.venv_scripts: tuple[str, ...] = (
            "python",
            "msks",
            "msksd",
            "msks-term-popup",
        )
        # The helper phase's dials (#1261): whether the venv's
        # wheel carries the bundled virtiofsd-as (the platform
        # wheel lands it; the pure wheel lands none), the
        # site-packages path the venv python's probe answers, the
        # target the landed helper's --print-target probe answers
        # (the virtiofsd the fake's PATH resolves), and a venv
        # python whose probe goes silent (the package gone).
        self.venv_bundles_helper = True
        self.bundled_helper = (
            "/opt/msks/venv/lib/python3.14/site-packages/msks/bin/virtiofsd-as"
        )
        self.helper_target = "/usr/bin/virtiofsd"
        # The helper phase's probe dial (#1261): None answers the
        # site-packages path; a triple overrides the probe itself
        # (a dead interpreter, a silent one, a foreign answer).
        self.helper_probe: tuple[int, str, str] | None = None
        # The shape readback's dials (#1261): the mode, uid, and
        # gid the stat seam answers for the landed helper.
        self.helper_mode = 0o104750
        self.helper_uid = 0
        self.helper_gid = 138
        # The failure dials: a wheel install whose probe never
        # answers (the verify refusal), and a venv interpreter
        # that will not speak its version (the unreadable word).
        self.venv_install_lands = True
        self.venv_python_answers = True
        # The dials the phases' fixtures pin from outside: the
        # mount table the setuid proof walks, and the chowns the
        # login-path phase records.
        self.mounts_file = Path("/proc/mounts")
        self.chowns: list[tuple[str, int, int]] = []
        # The .deb's postinst half (#1513): the chmod seam's
        # recorder, beside the chown's.
        self.chmods: list[tuple[str, int]] = []

    def sh(self, cmd, timeout=10.0, env=None):
        self.commands.append(cmd)
        self.command_envs.append(env)
        self.command_timeouts.append(timeout)
        head = cmd[0]
        if head == "getcap":
            return 0, self.getcap_answer, ""
        if head == "ldconfig":
            return 0, self.ldconfig_answer, ""
        if head == WRAPPER:
            return 0, f"{self.ambient}\n", ""
        if head == "sysctl":
            return self.sysctl_rc, "", ""
        if head == "deluser":
            if self.deluser_rc != 0:
                return self.deluser_rc, "", "deluser: refused\n"
        if head == "modprobe":
            fail_set = (
                self.modprobe_absent
                if "--dry-run" in cmd
                else self.modprobe_fails
            )
            return (1, "", "") if cmd[-1] in fail_set else (0, "", "")
        if head == "ip":
            return 0, "default via 192.0.2.1 dev eno4 proto dhcp\n", ""
        if head == "adduser":
            if self.adduser_rc != 0:
                return self.adduser_rc, "", "adduser: refused\n"
        if head == "systemctl":
            sub = cmd[1]
            if sub in self.fail_systemctl:
                return 1, "", f"systemctl {sub}: refused\n"
            if sub == "is-active":
                state = "inactive" if self.is_active else "active"
                return self.is_active, f"{state}\n", ""
        if head == "useradd":
            if self.useradd_rc != 0:
                return self.useradd_rc, "", "useradd: refused\n"
        if head == "groupadd":
            if self.groupadd_rc != 0:
                return self.groupadd_rc, "", "groupadd: refused\n"
        if head == "userdel":
            if self.userdel_rc != 0:
                return self.userdel_rc, "", "userdel: refused\n"
        if head == "groupdel":
            if self.groupdel_rc != 0:
                return self.groupdel_rc, "", "groupdel: refused\n"
        if head == "setpriv":
            # The binary verification's drop to the msksd account.
            if self.verify_rc != 0:
                return self.verify_rc, "", "test: Permission denied\n"
        if head == self.venv_python:
            # The venv phase's probes (#1118): the installed msks
            # the venv holds, and the interpreter's own word.
            if "importlib.metadata" in cmd[-1]:
                if self.installed_msks is None:
                    return 1, "", f"{head}: no module named msks\n"
                return 0, f"{self.installed_msks}\n", ""
            # The helper phase's probe (#1261): the site-packages
            # path the installed package's bundled binary lives
            # at — the file's presence is the phase's own dial.
            if "find_spec" in cmd[-1]:
                if self.helper_probe is not None:
                    return self.helper_probe
                return 0, f"{self.bundled_helper}\n", ""
            if not self.venv_python_answers:
                return 1, "", f"{head}: bad interpreter\n"
            return 0, "Python 3.14.10\n", ""
        if Path(head).name == "virtiofsd-as":
            # The landed helper's target probe (#1261): one line,
            # the virtiofsd path compiled into the binary.
            return 0, f"{self.helper_target}\n", ""
        if Path(head).name == "uv":
            # The uv calls' effects (PATH's own or the bootstrap
            # one): the venv skeleton, then the console scripts
            # the wheel's install lands — the same tree the
            # later phases resolve against.
            if "venv" in cmd:
                self.venv_dir.mkdir(parents=True, exist_ok=True)
                (self.venv_dir / "pyvenv.cfg").write_text("home = /python\n")
            if cmd[1:2] == ["pip"]:
                bindir = self.venv_dir / "bin"
                bindir.mkdir(parents=True, exist_ok=True)
                for name in self.venv_scripts:
                    (bindir / name).write_text("#!/bin/sh\n")
                if self.venv_bundles_helper:
                    bundled = Path(self.bundled_helper)
                    bundled.parent.mkdir(parents=True, exist_ok=True)
                    bundled.write_text("#!/bin/sh\n")
                    self.files.add(self.bundled_helper)
                if self.venv_install_lands:
                    self.installed_msks = hostsetup.tool_version()
        if head == self.uv_python:
            # The bootstrap uv's install (#1118): the pin lands at
            # the path the phase drives afterwards.
            Path(self.uv_bin).parent.mkdir(parents=True, exist_ok=True)
            Path(self.uv_bin).write_text("#!/bin/sh\n")
        return 0, "", ""

    def write(self, path: str, text: str) -> None:
        self.writes[path] = text
        # A landed write is a landed file: the round-trip test
        # reads the uninstall's probes off the install's own
        # writes instead of hand-seeded state.
        self.files.add(path)

    def remove_file(self, path: str) -> bool:
        if path in self.fail_remove:
            raise hostsetup.HostSetupError(
                f"cannot remove {path} (Permission denied)"
            )
        if path not in self.files:
            return False
        self.files.discard(path)
        self.removals.append(path)
        self.writes.pop(path, None)
        return True

    def read(self, path: str) -> str:
        if path.endswith("ip_forward"):
            return self.ip_forward
        return self.writes.get(path, "")

    def ran(self, head: str) -> list[list[str]]:
        return [c for c in self.commands if c[0] == head]

    def env_of(self, head: str) -> dict | None:
        """The environment the first command under *head* ran with
        (#1118: the uv calls carry the managed-interpreter
        variables)."""
        for cmd, env in zip(self.commands, self.command_envs, strict=True):
            if cmd[0] == head:
                return env
        return None

    def timeout_of(self, head: str) -> float | None:
        """The timeout the first command under *head* ran with
        (#1118 review: the uv children download, so the 10-second
        default would kill a slow link's install)."""
        for cmd, timeout in zip(
            self.commands, self.command_timeouts, strict=True
        ):
            if cmd[0] == head:
                return timeout
        return None


def patch_helper_proofs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: Host
) -> None:
    """The shape and target proofs' seams (#1261): the stat the
    landed helper reads back (the host's mode/owner dials), the
    msksd group's gid, the mount table the nosuid probe walks (a
    real tmp file the nosuid tests rewrite), and the daemon's
    config file — a real tmp path the config-layer tests write,
    so the proofs' real reads never touch the host's /etc."""
    patch_phase(
        monkeypatch,
        "file_stat",
        lambda path: SimpleNamespace(
            st_mode=host.helper_mode,
            st_uid=host.helper_uid,
            st_gid=host.helper_gid,
        ),
    )
    patch_phase(
        monkeypatch, "group_gid", lambda name: 138 if name == "msksd" else None
    )
    mounts = tmp_path / "mounts"
    mounts.write_text("/dev/sda1 / ext4 rw,relatime 0 0\n")
    patch_phase(monkeypatch, "MOUNTS_FILE", str(mounts))
    host.mounts_file = mounts
    patch_phase(
        monkeypatch, "CONFIG_FILE", str(tmp_path / "etc" / "msksd.yaml")
    )


def patch_helper_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Relocate the helper phase's paths under tmp_path (#1261):
    the phase's directory creation and the uninstall's best-effort
    rmdir never touch the host's real /usr/local."""
    patch_phase(monkeypatch, "HELPER_DIR", str(tmp_path / "libexec" / "msks"))
    patch_phase(
        monkeypatch,
        "HELPER_PATH",
        str(tmp_path / "libexec" / "msks" / "virtiofsd-as"),
    )


def patch_venv_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: Host
) -> None:
    """Relocate the venv phase's paths under tmp_path (#1118):
    the phase's uv calls, probes, and the uninstall's rmtree
    never touch the host's real /opt/msks, and the fake's
    effects land on the same tree the later phases read."""
    root = tmp_path / "opt" / "msks"
    patch_phase(monkeypatch, "VENV_ROOT", str(root))
    patch_phase(monkeypatch, "VENV_DIR", str(root / "venv"))
    patch_phase(monkeypatch, "VENV_BIN", str(root / "venv" / "bin"))
    patch_phase(
        monkeypatch, "VENV_PYTHON", str(root / "venv" / "bin" / "python")
    )
    patch_phase(monkeypatch, "VENV_MARKER", str(root / "venv" / "pyvenv.cfg"))
    patch_phase(monkeypatch, "UV_VENV", str(root / "uv"))
    patch_phase(monkeypatch, "UV_PYTHON", str(root / "uv" / "bin" / "python"))
    patch_phase(monkeypatch, "UV_BIN", str(root / "uv" / "bin" / "uv"))
    patch_phase(monkeypatch, "PYTHON_INSTALL_DIR", str(root / "python"))
    host.venv_python = str(root / "venv" / "bin" / "python")
    host.uv_python = str(root / "uv" / "bin" / "python")
    host.uv_bin = str(root / "uv" / "bin" / "uv")
    host.venv_dir = root / "venv"
    host.bundled_helper = str(
        root / "venv/lib/python3.14/site-packages/msks/bin/virtiofsd-as"
    )


@pytest.fixture()
def debian_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    host = Host()
    release = tmp_path / "os-release"
    release.write_text('ID="debian"\n')
    # The deployment's venv: the tool and its msksd sibling share
    # a bin dir, the systemd manager probe finds a live manager,
    # and the system unit runs under the dedicated msksd account
    # (#1080).
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "msksd").write_text("#!/bin/sh\n")
    (bin_dir / "msks").write_text("#!/bin/sh\n")
    (bin_dir / "msks-term-popup").write_text("#!/bin/sh\n")
    monkeypatch.setattr(
        hostsetup.sys, "argv", [str(bin_dir / "msks-setup-debian-host")]
    )
    manager = tmp_path / "systemd"
    manager.mkdir()
    patch_phase(monkeypatch, "SYSTEMD_MANAGER", str(manager))
    # A fresh host: the kvm group came with the KVM stack, the
    # deployment's own account and group have not landed, and
    # the executing user holds neither.
    patch_phase(monkeypatch, "group_present", lambda name: name == "kvm")
    patch_phase(monkeypatch, "user_present", lambda name: False)
    patch_phase(monkeypatch, "in_group", lambda user, name: False)
    home = tmp_path / "home" / "chrism"
    home.mkdir(parents=True)
    patch_phase(
        monkeypatch,
        "executing_user",
        lambda: ("chrism", 1000, 1000, str(home)),
    )
    # chown is root-only; the seam records the handovers instead.
    chowns: list[tuple[str, int, int]] = []
    patch_phase(
        monkeypatch,
        "chown_path",
        lambda path, uid, gid: chowns.append((str(path), uid, gid)),
    )
    host.chowns = chowns
    patch_phase(monkeypatch, "sh", host.sh)
    patch_phase(monkeypatch, "write_file", host.write)
    patch_phase(monkeypatch, "read_file", host.read)
    patch_phase(monkeypatch, "file_exists", lambda p: p in host.files)
    patch_phase(monkeypatch, "remove_file", host.remove_file)
    # The profile phase's atomic rename: the fake write_file
    # records in memory, so the real rename has nothing to move.
    patch_phase(monkeypatch, "replace_file", lambda source, target: None)
    # The VMM's landed path lives under tmp_path: the .part sweep
    # runs a real best-effort unlink, and the suite never touches
    # the host's /usr/local/bin (the fake's one real-FS escape).
    patch_phase(
        monkeypatch, "CLOUD_HYPERVISOR_BIN", str(tmp_path / "cloud-hypervisor")
    )
    # The client links' paths (#719, #755): under tmp_path, like
    # the VMM's — the phase's real symlinks never reach the
    # host's /usr/local/bin.
    patch_phase(monkeypatch, "CLIENT_LINK", str(tmp_path / "client" / "msks"))
    patch_phase(
        monkeypatch, "POPUP_LINK", str(tmp_path / "client" / "msks-term-popup")
    )
    patch_phase(
        monkeypatch,
        "CLIENT_LINKS",
        (
            ("msks", hostsetup.CLIENT_LINK),
            ("msks-term-popup", hostsetup.POPUP_LINK),
        ),
    )
    (tmp_path / "client").mkdir()
    # The venv phase's paths (#1118): under tmp_path like the
    # links', so the phase's uv calls and the uninstall's rmtree
    # never reach the host's real /opt/msks.
    patch_venv_paths(monkeypatch, tmp_path, host)
    # The helper phase's paths (#1261): under tmp_path the same
    # way — the phase's directory creation and the uninstall's
    # best-effort rmdir never reach the host's /usr/local — and
    # the shape and target proofs' seams with them.
    patch_helper_paths(monkeypatch, tmp_path)
    patch_helper_proofs(monkeypatch, tmp_path, host)
    patch_phase(monkeypatch, "OS_RELEASE", str(release))
    monkeypatch.setattr(hostsetup.os, "geteuid", lambda: 0)
    patch_phase(monkeypatch, "which", lambda tool: f"/usr/bin/{tool}")
    yield host


def test_non_root_refuses_before_anything(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """The hint names the invoked path: an install root's PATH
    does not carry (a venv's bin, above all), so the bare name
    cannot work under sudo. The expectation resolves the argv path
    the same way the hint does — on a Mac, /home is a firmlink to
    the data volume, and both spellings name the same file."""
    invoked = "/home/chrism/msks/.venv/bin/msks-setup-debian-host"
    monkeypatch.setattr(hostsetup.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(hostsetup.sys, "argv", [invoked])
    assert main() == 1
    assert f"run me as root (sudo {Path(invoked).resolve()})" in (
        capsys.readouterr().err
    )


def test_non_debian_host_refuses_by_name(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    release = Path(hostsetup.OS_RELEASE)
    release.write_text("ID=fedora\n")
    patch_phase(monkeypatch, "OS_RELEASE", str(release))
    assert main() == 1
    assert "targets Debian hosts (os-release says 'fedora')" in (
        capsys.readouterr().err
    )
    assert debian_host.commands == []


@pytest.mark.parametrize(
    ("release_id", "release_like", "version_id"),
    [
        ("ubuntu", "debian", "24.04"),
        ("ubuntu", "debian", "25.10"),
        ("linuxmint", "ubuntu debian", "22"),
    ],
)
def test_the_derivative_ids_pass_the_gate(
    debian_host: Host,
    capsys: pytest.CaptureFixture,
    release_id: str,
    release_like: str,
    version_id: str,
) -> None:
    """Ubuntu and Linux Mint carry their own os-release IDs
    (ubuntu, ID_LIKE=debian; linuxmint, ID_LIKE=ubuntu debian):
    the gate accepts them at or above the archive floor and the
    run lands every piece (#639)."""
    Path(hostsetup.OS_RELEASE).write_text(
        f'ID="{release_id}"\nID_LIKE="{release_like}"\n'
        f'VERSION_ID="{version_id}"\n'
    )
    assert main() == 0
    # Every tool answered present: apt never ran.
    assert debian_host.ran("apt-get") == []
    assert "consent:    interactive egress consent available" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize(
    ("release_id", "release_text"),
    [
        # jammy predates Ubuntu's virtiofsd package (noble is the
        # floor); Mint 21 is jammy-based.
        ("ubuntu", 'ID="ubuntu"\nVERSION_ID="22.04"\n'),
        ("linuxmint", 'ID="linuxmint"\nVERSION_ID="21.3"\n'),
        # a floored ID without a VERSION_ID compares as unknown
        ("ubuntu", 'ID="ubuntu"\n'),
    ],
)
def test_below_floor_derivative_refuses_by_name(
    debian_host: Host,
    capsys: pytest.CaptureFixture,
    release_id: str,
    release_text: str,
) -> None:
    """A derivative under its archive floor is refused with the
    floor named: the release's archive lacks packages the setup
    installs (#639)."""
    Path(hostsetup.OS_RELEASE).write_text(release_text)
    assert main() == 1
    floor = "24.04" if release_id == "ubuntu" else "22"
    assert f"targets {release_id} {floor} or newer" in (
        capsys.readouterr().err
    )
    assert debian_host.commands == []


def test_kernel_hint_names_the_ubuntu_flavour(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ubuntu and Mint name the generic flavor
    linux-image-generic on every arch; Debian keeps the arch
    names (#639)."""
    release = tmp_path / "os-release"
    release.write_text('ID="ubuntu"\nVERSION_ID="24.04"\n')
    patch_phase(monkeypatch, "OS_RELEASE", str(release))
    assert hostsetup.kernel_package("x86_64", "6.8.0") == (
        "linux-image-generic"
    )
    release.write_text('ID="debian"\n')
    assert hostsetup.kernel_package("x86_64", "6.12") == "linux-image-amd64"


def test_happy_path_lands_every_piece(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    assert main() == 0
    # No tool was missing: apt never ran.
    assert debian_host.ran("apt-get") == []
    # The account phase (#1080): the msksd system account, the
    # msks access group, the executing user's grant — in that
    # order, before the wrapper (which lands root:msks).
    assert debian_host.ran("useradd") == [
        [
            "useradd",
            "-r",
            "--home-dir",
            "/var/lib/msksd",
            "--shell",
            "/usr/sbin/nologin",
            "msksd",
        ]
    ]
    assert debian_host.ran("groupadd") == [["groupadd", "--system", "msks"]]
    assert debian_host.ran("adduser") == [
        ["adduser", "chrism", "msks"],
        ["adduser", "chrism", "kvm"],
    ]
    # The wrapper: fresh copy, root:msks 0750, caps set, read
    # back, ambient proof. The helper lands after it (#1261):
    # fresh copy, root:msksd 4750, target probed.
    install = debian_host.ran("install")
    assert install == [
        [
            "install",
            "-o",
            "root",
            "-g",
            "msks",
            "-m",
            "0750",
            "/usr/bin/setpriv",
            WRAPPER,
        ],
        [
            "install",
            "-o",
            "root",
            "-g",
            "msksd",
            "-m",
            "4750",
            debian_host.bundled_helper,
            hostsetup.HELPER_PATH,
        ],
    ]
    assert debian_host.ran(hostsetup.HELPER_PATH) == [
        [hostsetup.HELPER_PATH, "--print-target"]
    ]
    assert debian_host.ran("setcap") == [["setcap", f"{CAPS}+ep", WRAPPER]]
    proof = debian_host.ran(WRAPPER)
    assert proof[0][1:3] == [
        "--inh-caps=+net_admin,+net_bind_service",
        "--ambient-caps=+net_admin,+net_bind_service",
    ]
    # The routing settings: file text, load, every module.
    assert debian_host.writes[SYSCTL_FILE] == SYSCTL_TEXT
    assert debian_host.ran("sysctl") == [["sysctl", "--load", SYSCTL_FILE]]
    modules_file = debian_host.writes[hostsetup.MODULES_FILE]
    assert modules_file.endswith("\n".join(MODULES) + "\n")
    real_loads = [
        c for c in debian_host.ran("modprobe") if "--dry-run" not in c
    ]
    assert len(real_loads) == len(MODULES)
    # The daemon's config file (#1227): the commented template at the
    # daemon's default path, landed before the unit that starts the
    # daemon reading it.
    config_file = debian_host.writes[hostsetup.CONFIG_FILE]
    assert "# msksd configuration" in config_file
    assert "port: 8660" in config_file
    assert "/etc/msks/msksd.yaml" in config_file
    order = list(debian_host.writes)
    assert order.index(hostsetup.CONFIG_FILE) < order.index(
        hostsetup.UNIT_PATH
    )
    out = capsys.readouterr().out
    assert f"config:     {hostsetup.CONFIG_FILE} written" in out
    assert "consent:    interactive egress consent available" in out
    assert "wrapper:    /usr/local/bin/msks-caps" in out
    assert "dev-daemon use: DEV_CAPS=/usr/local/bin/msks-caps msks-dev" in out
    assert f"helper:     {hostsetup.HELPER_PATH} (setuid" in out
    assert f"root:msksd 4750, execs {debian_host.helper_target})" in out
    assert "the msksd system account created" in out
    assert "chrism added to msks" in out
    assert (
        "uplink:" in out
        and "MSKSD_EGRESS_UPLINK, or DEV_UPLINK for msks-dev" in out
        and "eno4" in out
    )


def test_off_path_virtiofsd_answers_the_probe(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The virtiofsd package installs its binary off PATH (#643):
    a location-carried executable binary answers the probe, so a
    present install is not re-installed."""
    real_which = hostsetup.which

    def lacking(tool):
        return None if tool == "virtiofsd" else real_which(tool)

    patch_phase(monkeypatch, "which", lacking)
    location = tmp_path / "virtiofsd"
    location.write_text("#!/bin/sh\n")
    location.chmod(0o755)
    monkeypatch.setattr("msks.settings.VIRTIOFSD_LOCATIONS", (str(location),))
    debian_host.files.add(str(location))
    assert hostsetup.tool_present("virtiofsd") is True
    assert hostsetup.missing_packages() == []
    # The executable bit gates the probe too: a non-executable
    # regular file at the location names the package again.
    location.chmod(0o644)
    assert hostsetup.missing_packages() == ["virtiofsd"]


def test_absent_everywhere_virtiofsd_names_the_package(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PATH and both archive locations miss the binary (#643):
    the package is named for install like any other absent
    tool."""
    real_which = hostsetup.which

    def lacking(tool):
        return None if tool == "virtiofsd" else real_which(tool)

    patch_phase(monkeypatch, "which", lacking)
    assert hostsetup.missing_packages() == ["virtiofsd"]


def test_missing_tools_install_via_apt(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_which = hostsetup.which

    def lacking(tool):
        return None if tool == "conntrack" else real_which(tool)

    patch_phase(monkeypatch, "which", lacking)
    assert main() == 0
    apt = debian_host.ran("apt-get")
    assert apt[0] == ["apt-get", "-qq", "update"]
    assert apt[1] == ["apt-get", "install", "-y", "conntrack"]


def test_every_doctor_tool_gains_its_package(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon's volume/image tools and the client-side pair
    install through apt like the plumbing set (#598): each tool's
    absence lands the package doctor's fix names."""
    real_which = hostsetup.which

    def lacking(tool):
        return (
            None
            if tool in {"mkfs.ext4", "qemu-img", "tmux"}
            else (real_which(tool))
        )

    patch_phase(monkeypatch, "which", lacking)
    assert main() == 0
    apt = debian_host.ran("apt-get")
    assert apt[1] == [
        "apt-get",
        "install",
        "-y",
        "e2fsprogs",
        "qemu-utils",
        "tmux",
    ]


def test_fetch_upstream_streams_to_disk(tmp_path: Path) -> None:
    """The network seam itself: one source, one destination,
    byte-identical (a file:// URL keeps the test offline)."""
    source = tmp_path / "release"
    source.write_bytes(b"BINARY\n")
    dest = tmp_path / "dest"
    hostsetup.fetch_upstream(source.as_uri(), str(dest))
    assert dest.read_bytes() == b"BINARY\n"


def test_absent_sonames_install_their_packages(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A linker cache without the NFQUEUE sonames lands the
    soname packages; a complete host installs nothing (#598)."""
    debian_host.ldconfig_answer = (
        "        libcap.so.2 (libc6) => /lib/libcap.so.2\n"
    )
    assert main() == 0
    apt = debian_host.ran("apt-get")
    assert apt[1][-2:] == ["libnetfilter-queue1", "libnfnetlink0"]


def test_an_unreadable_linker_cache_installs_the_sonames(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe that cannot run counts as absent: the packages
    land rather than pass silently (#598)."""

    def broken_sh(cmd, timeout=10.0, env=None):
        if cmd[0] == "ldconfig":
            return 1, "", "ldconfig: cannot read"
        return debian_host.sh(cmd, timeout=timeout, env=env)

    patch_phase(monkeypatch, "sh", broken_sh)
    assert main() == 0
    apt = debian_host.ran("apt-get")
    assert "libnetfilter-queue1" in apt[1]


def test_the_login_path_block_lands_once(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The operator's ~/.profile gains the guarded /usr/sbin and
    /sbin additions (#601): once, idempotently, and the summary
    names the next-login application."""
    assert main() == 0
    home = hostsetup.executing_user()[3]
    profile_text = debian_host.writes[f"{home}/.profile.msks-new"]
    assert profile_text.startswith(hostsetup.PROFILE_MARKER + "\n")
    assert 'PATH="$PATH:/usr/sbin"' in profile_text
    assert 'PATH="$PATH:/sbin"' in profile_text
    # The profile stays the operator's own: root wrote it, the
    # phase hands it back (#601 review).
    assert (f"{home}/.profile", 1000, 1000) in debian_host.chowns
    out = capsys.readouterr().out
    assert "login PATH:" in out
    assert "next login" in out


def test_the_login_path_block_never_duplicates(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-run over a profile that already carries the marker
    writes nothing (#601)."""
    home = hostsetup.executing_user()[3]
    debian_host.writes[f"{home}/.profile"] = (
        "export EDITOR=vi\n" + hostsetup.PROFILE_PATH_BLOCK
    )
    written: dict[str, str] = {}
    patch_phase(
        monkeypatch,
        "write_file",
        lambda path, text: written.update({path: text}),
    )
    assert main() == 0
    assert f"{home}/.profile" not in written


def test_an_unreadable_profile_reads_as_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A ~/.profile that cannot be read (absent, or a permission
    the tool cannot see) starts the block from nothing: the text
    lands in the sibling temp, one rename away (#601)."""

    def raising(path: str) -> str:
        raise FileNotFoundError(path)

    patch_phase(monkeypatch, "read_file", raising)
    patch_phase(
        monkeypatch,
        "write_file",
        lambda path, text: Path(path).write_text(text, encoding="utf-8"),
    )
    note = hostsetup.land_user_path(str(tmp_path), os.getuid(), os.getgid())
    assert "gains /usr/sbin and /sbin" in note
    assert (
        (tmp_path / ".profile")
        .read_text()
        .startswith(hostsetup.PROFILE_MARKER)
    )


def test_a_non_utf8_profile_is_a_named_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A ~/.profile the tool cannot decode is left untouched and
    named — never truncated into shape (#601 review)."""

    def raising(path: str) -> str:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    patch_phase(monkeypatch, "read_file", raising)
    with pytest.raises(hostsetup.HostSetupError) as caught:
        hostsetup.land_user_path(str(tmp_path), 1000, 1000)
    assert "not UTF-8" in str(caught.value)
    assert not (tmp_path / ".profile").exists()
    assert not (tmp_path / ".profile.msks-new").exists()


def test_a_profile_that_is_a_directory_refuses_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ~/.profile that is a directory cannot be replaced by the
    file the phase writes: the rename refuses with the path
    named, and nothing partial survives (#601 review)."""
    (tmp_path / ".profile").mkdir()
    patch_phase(
        monkeypatch,
        "write_file",
        lambda path, text: Path(path).write_text(text, encoding="utf-8"),
    )
    with pytest.raises(hostsetup.HostSetupError) as caught:
        hostsetup.land_user_path(str(tmp_path), 1000, 1000)
    assert "cannot write" in str(caught.value)
    assert not (tmp_path / ".profile.msks-new").exists()
    assert (tmp_path / ".profile").is_dir()


def test_a_missing_profile_is_created(
    debian_host: Host, tmp_path: Path
) -> None:
    """No ~/.profile at all (a slim account): the block lands in a
    fresh file (#601)."""
    home = hostsetup.executing_user()[3]
    assert f"{home}/.profile" not in debian_host.writes
    assert main() == 0
    assert debian_host.writes[f"{home}/.profile.msks-new"].startswith(
        hostsetup.PROFILE_MARKER
    )


# --- the venv phase (#1118) ----------------------------------------


def test_the_venv_phase_lands_the_shared_venv(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The first phase (#1118): uv provisions the managed 3.14
    and the wheel installs from PyPI pinned to the tool's own
    version, every uv call carrying the managed-interpreter
    variables, and the summary's venv row names the landing."""
    assert main() == 0
    venv = Path(hostsetup.VENV_DIR)
    uv = debian_host.ran("/usr/bin/uv")
    assert uv[0] == [
        "/usr/bin/uv",
        "venv",
        "--clear",
        "--python",
        "3.14",
        hostsetup.VENV_DIR,
    ]
    assert uv[1] == [
        "/usr/bin/uv",
        "pip",
        "install",
        "--python",
        hostsetup.VENV_PYTHON,
        f"msks=={hostsetup.tool_version()}",
    ]
    env = debian_host.env_of("/usr/bin/uv")
    assert env is not None
    assert env["UV_PYTHON_INSTALL_DIR"] == hostsetup.PYTHON_INSTALL_DIR
    assert env["UV_PYTHON_PREFERENCE"] == "only-managed"
    # The downloads' allowance: the uv children fetch (uv itself,
    # the managed CPython, the wheel and its dependencies), so
    # they carry the packages phase's own timeout, not sh's
    # 10-second default (#1118 review).
    assert debian_host.timeout_of("/usr/bin/uv") == 600.0
    # The phase's effects: the venv the later phases resolve
    # against — the marker, the console scripts, the summary's
    # word for the interpreter.
    assert (venv / "pyvenv.cfg").is_file()
    for name in ("msks", "msksd", "msks-term-popup"):
        assert (venv / "bin" / name).is_file()
    out = capsys.readouterr().out
    assert "Python 3.14.10 (uv-managed," in out
    assert (
        f"venv:       {hostsetup.VENV_DIR}: Python 3.14.10, "
        f"msks {hostsetup.tool_version()}" in out
    )


def test_no_uv_on_the_host_provisions_it(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The by-hand shape: no uv on PATH, so the phase builds the
    bootstrap venv at /opt/msks/uv with the tool's own
    interpreter and installs the pin into it, then drives that
    uv for the landing."""
    real_which = hostsetup.which

    def without_uv(tool):
        return None if tool == "uv" else real_which(tool)

    patch_phase(monkeypatch, "which", without_uv)
    assert main() == 0
    assert hostsetup.sys.executable in [c[0] for c in debian_host.commands]
    bootstrap = debian_host.ran(hostsetup.UV_PYTHON)
    assert bootstrap == [
        [
            hostsetup.UV_PYTHON,
            "-m",
            "pip",
            "install",
            "-q",
            f"uv=={hostsetup.UV_PIN}",
        ]
    ]
    assert debian_host.ran(hostsetup.UV_BIN)


def test_an_equal_state_rerun_runs_no_uv_command(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """#546's contract over the new phase: a re-run at the same
    version probes the venv, answers already, and runs no uv
    command at all."""
    debian_host.installed_msks = hostsetup.tool_version()
    assert main() == 0
    assert debian_host.ran("/usr/bin/uv") == []
    out = capsys.readouterr()
    assert (
        f"venv:       {hostsetup.VENV_DIR}: already msks "
        f"{hostsetup.tool_version()} (Python 3.14.10)" in out.out
    )


def test_a_named_wheel_installs_at_the_same_version(
    debian_host: Host, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """A wheel the operator named is state he asserted (#1118
    review): the equal-state skip is the unnamed release's alone,
    so a rebuild in hand at the same version installs over the
    venv's build instead of silently standing pat."""
    debian_host.installed_msks = hostsetup.tool_version()
    wheel = tmp_path / f"msks-{hostsetup.tool_version()}-py3-none-any.whl"
    wheel.write_bytes(b"PK")
    assert main(["--wheel", str(wheel)]) == 0
    uv = debian_host.ran("/usr/bin/uv")
    assert len(uv) == 1
    assert uv[0][1:3] == ["pip", "install"]
    assert uv[0][-1] == str(wheel)
    # The progress line names the overwrite, not a version
    # change that is not there.
    assert (
        f"installing the named wheel over msks "
        f"{hostsetup.tool_version()}" in capsys.readouterr().out
    )


def test_uninstall_takes_no_wheel(
    debian_host: Host, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """The flags refuse together, by name: the uninstall removes
    the tree the wheel would install into."""
    wheel = tmp_path / f"msks-{hostsetup.tool_version()}-py3-none-any.whl"
    wheel.write_bytes(b"PK")
    assert main(["--uninstall", "--wheel", str(wheel)]) == 1
    assert "--uninstall takes no --wheel" in capsys.readouterr().err


def test_a_newer_tool_refreshes_the_wheel(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The upgrade story (#1118): a re-run whose tool version
    moved past the venv's installs the new release into the
    existing venv — no recreation, no uv venv — and says the
    refresh."""
    debian_host.installed_msks = "0.9.1"
    assert main() == 0
    uv = debian_host.ran("/usr/bin/uv")
    assert len(uv) == 1
    assert uv[0][1:3] == ["pip", "install"]
    assert uv[0][-1] == f"msks=={hostsetup.tool_version()}"
    assert "refreshing the wheel" in capsys.readouterr().out


def test_wheel_flag_installs_the_named_file(
    debian_host: Host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--wheel: the file the operator named installs in place of
    the fetched release, by absolute path."""
    wheel = tmp_path / f"msks-{hostsetup.tool_version()}-py3-none-any.whl"
    wheel.write_bytes(b"PK")
    assert main(["--wheel", str(wheel)]) == 0
    uv = debian_host.ran("/usr/bin/uv")
    assert uv[1][-1] == str(wheel)


def test_a_missing_wheel_file_refuses(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    assert main(["--wheel", "/no/such/wheel.whl"]) == 1
    assert "--wheel /no/such/wheel.whl: no such file" in (
        capsys.readouterr().err
    )
    assert debian_host.ran("/usr/bin/uv") == []


def test_a_wheel_with_the_wrong_version_refuses(
    debian_host: Host, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """The skew guard, converged on the macOS tool's spelling: a
    wheel that disagrees with the tool's version refuses with
    the --wheel remedy and both versions named, before any side
    effect."""
    wheel = tmp_path / "msks-0.9.1-py3-none-any.whl"
    wheel.write_bytes(b"PK")
    assert main(["--wheel", str(wheel)]) == 1
    err = capsys.readouterr().err
    assert "the wheel at" in err and "msks 0.9.1" in err
    assert (
        f"not this tool's {hostsetup.tool_version()} — pass --wheel "
        "with a build of this tree" in err
    )
    assert debian_host.ran("/usr/bin/uv") == []


def test_a_wheel_whose_name_carries_no_version_refuses(
    debian_host: Host, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """A file that is not the project's wheel shape (the name
    carries no msks-version pair) refuses the same way."""
    wheel = tmp_path / "wheel-latest.whl"
    wheel.write_bytes(b"PK")
    assert main(["--wheel", str(wheel)]) == 1
    assert "a name that carries no version" in capsys.readouterr().err


def test_a_dev_build_without_a_wheel_refuses(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """#704's shape on the Linux tools: a dev build has no release
    to install, and the refusal names the flag before any side
    effect — the packages, the accounts, nothing else runs."""
    patch_phase(monkeypatch, "tool_version", lambda: "9.9.9.dev0")
    # #1457: the shared refusal's own read — the spec leaf's seam
    monkeypatch.setattr(spec_hosts, "tool_version", lambda: "9.9.9.dev0")
    assert main() == 1
    assert (
        "this tool is a development build (9.9.9.dev0); the venv "
        "installs a release from PyPI or a wheel in hand — build one "
        "(uv build) and pass --wheel" in capsys.readouterr().err
    )
    assert debian_host.commands == []


def test_a_landing_that_holds_the_wrong_version_refuses(
    debian_host: Host, tmp_path: Path, monkeypatch, capsys
) -> None:
    """The landing proof: an install whose probe answers anything
    but the tool's version refuses with the --wheel spelling —
    a resolution that landed a stale same-numbered release never
    reaches the phases that build on the venv."""
    wheel = tmp_path / f"msks-{hostsetup.tool_version()}-py3-none-any.whl"
    wheel.write_bytes(b"PK")
    debian_host.venv_install_lands = False
    assert main(["--wheel", str(wheel)]) == 1
    assert (
        f"the venv holds msks nothing, not this tool's "
        f"{hostsetup.tool_version()} — pass --wheel with a build of "
        "this tree" in capsys.readouterr().err
    )


def test_a_venv_creation_failure_refuses(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    real_sh = debian_host.sh

    def failing(cmd, timeout=10.0, env=None):
        if cmd[:2] == ["/usr/bin/uv", "venv"]:
            return 1, "", "uv: no managed python\n"
        return real_sh(cmd, timeout, env=env)

    patch_phase(monkeypatch, "sh", failing)
    assert main() == 1
    assert "uv failed: uv: no managed python" in capsys.readouterr().err


def test_a_wheel_install_failure_refuses(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    real_sh = debian_host.sh

    def failing(cmd, timeout=10.0, env=None):
        if cmd[:2] == ["/usr/bin/uv", "pip"]:
            return 1, "", "uv: network is unreachable\n"
        return real_sh(cmd, timeout, env=env)

    patch_phase(monkeypatch, "sh", failing)
    assert main() == 1
    assert "uv failed: uv: network is unreachable" in (capsys.readouterr().err)


def test_a_uv_provisioning_failure_refuses(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """The bootstrap venv's two steps each name their failure —
    the venv build and the pin's install."""
    real_which = hostsetup.which

    def without_uv(tool):
        return None if tool == "uv" else real_which(tool)

    patch_phase(monkeypatch, "which", without_uv)
    real_sh = debian_host.sh

    def failing(cmd, timeout=10.0, env=None):
        if cmd[0] == hostsetup.sys.executable:
            return 1, "", "python: ensurepip missing\n"
        return real_sh(cmd, timeout, env=env)

    patch_phase(monkeypatch, "sh", failing)
    assert main() == 1
    assert "python failed: python: ensurepip missing" in (
        capsys.readouterr().err
    )


def test_a_uv_pin_install_failure_refuses(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    real_which = hostsetup.which

    def without_uv(tool):
        return None if tool == "uv" else real_which(tool)

    patch_phase(monkeypatch, "which", without_uv)
    real_sh = debian_host.sh

    def failing(cmd, timeout=10.0, env=None):
        if cmd[0] == hostsetup.UV_PYTHON:
            return 1, "", "pip: no index\n"
        return real_sh(cmd, timeout, env=env)

    patch_phase(monkeypatch, "sh", failing)
    assert main() == 1
    assert f"{hostsetup.UV_PYTHON} failed: pip: no index" in (
        capsys.readouterr().err
    )


def test_an_unwritable_opt_refuses(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """The root the phase cannot create is a named refusal, not
    a traceback."""

    def refusing(path, mode=0o755, exist_ok=False):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(hostsetup.os, "makedirs", refusing)
    assert main() == 1
    assert (
        f"cannot create {hostsetup.VENV_ROOT} "
        "([Errno 13] Permission denied)" in capsys.readouterr().err
    )


def test_an_unreadable_venv_python_names_itself(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The summary's word degrades, never refuses: an interpreter
    that will not speak its version reads unreadable."""
    debian_host.venv_python_answers = False
    note = hostsetup.install_venv(None)
    assert "an unreadable Python" in note


def test_bin_sibling_resolves_the_venv_first(debian_host: Host) -> None:
    """#1118: the shared venv's bin answers before the tool's own
    sibling — and the sibling remains the fallback when the venv
    holds nothing."""
    venv = Path(hostsetup.VENV_BIN)
    venv.mkdir(parents=True, exist_ok=True)
    (venv / "msksd").write_text("#!/bin/sh\n")
    assert hostsetup.bin_sibling("msksd") == str(venv / "msksd")
    (venv / "msksd").unlink()
    fallback = Path(hostsetup.sys.argv[0]).resolve().parent / "msksd"
    assert hostsetup.bin_sibling("msksd") == str(fallback)


def test_wheel_version_reads_the_name() -> None:
    assert (
        hostsetup.wheel_version("/builds/msks-0.9.2-py3-none-any.whl")
        == "0.9.2"
    )
    assert hostsetup.wheel_version("/builds/other-1.0.whl") is None
    assert hostsetup.wheel_version("/builds/msks.whl") is None


def test_parse_args_gains_the_wheel_flag() -> None:
    args = hostsetup.parse_args(["--wheel", "/builds/w.whl"])
    assert args.wheel == "/builds/w.whl"
    assert not args.uninstall and not args.no_service
    assert hostsetup.parse_args([]).wheel is None


def test_drop_venv_removes_the_shared_tree(
    debian_host: Host, tmp_path: Path
) -> None:
    marker = Path(hostsetup.VENV_MARKER)
    marker.parent.mkdir(parents=True)
    marker.write_text("home = /python\n")
    (Path(hostsetup.VENV_ROOT) / "python" / "cpython").mkdir(parents=True)
    note = hostsetup.drop_venv()
    assert not Path(hostsetup.VENV_ROOT).exists()
    assert note == (
        f"{hostsetup.VENV_ROOT} removed (the venv, the provisioned Python, uv)"
    )


def test_drop_venv_leaves_a_strangers_root_alone(
    debian_host: Host, tmp_path: Path
) -> None:
    stranger = Path(hostsetup.VENV_ROOT)
    stranger.mkdir(parents=True)
    (stranger / "mine.txt").write_text("not yours\n")
    assert hostsetup.drop_venv() == (
        f"{hostsetup.VENV_ROOT} holds no venv (left as-is)"
    )
    assert (stranger / "mine.txt").is_file()


def test_drop_venv_names_an_absent_root(debian_host: Host) -> None:
    assert hostsetup.drop_venv() == f"{hostsetup.VENV_ROOT} already absent"


def test_drop_venv_refuses_a_failing_rmtree(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = Path(hostsetup.VENV_MARKER)
    marker.parent.mkdir(parents=True)
    marker.write_text("home = /python\n")

    def refusing(path):
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(hostsetup.venv, "rmtree", refusing)
    with pytest.raises(hostsetup.HostSetupError, match="cannot remove"):
        hostsetup.drop_venv()


def test_human_size_names_each_unit() -> None:
    assert hostsetup.human_size(0) == "0 B"
    assert hostsetup.human_size(512) == "512 B"
    assert hostsetup.human_size(1024) == "1.0 KiB"
    assert hostsetup.human_size(5 * 1024 * 1024) == "5.0 MiB"
    assert hostsetup.human_size(3 * 1024**3) == "3.0 GiB"
    assert hostsetup.human_size(2 * 1024**4) == "2.0 TiB"
    assert hostsetup.human_size(7 * 1024**5) == "7168.0 TiB"


def test_tree_size_walks_the_tree(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "one").write_bytes(b"12345")
    (tmp_path / "sub" / "two").write_bytes(b"1234567890")
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "one")
    # The files' own bytes plus the symlink's own size (its
    # target string, never the target's bytes).
    expected = 15 + len(os.readlink(link))
    assert hostsetup.tree_size(str(tmp_path)) == expected
    # A walk that cannot read counts what it could; a missing
    # tree is empty.
    assert hostsetup.tree_size(str(tmp_path / "nope")) == 0


def test_kept_state_note_names_the_size_and_the_repair(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = tmp_path / "msksd"
    (state / "images" / "debian13").mkdir(parents=True)
    (state / "images" / "debian13" / "root.img").write_bytes(b"x" * 2048)
    patch_phase(monkeypatch, "DAEMON_HOME", str(state))
    note = hostsetup.kept_state_note()
    assert note.startswith(f"{state} stays (2.0 KiB): ")
    assert "remove it by hand" in note
    assert "chown -R msksd:msksd" in note


def test_cloud_hypervisor_lands_from_upstream_when_absent(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """No VMM on the host: the tool streams the upstream static
    release to /usr/local/bin, executable, atomically (#598)."""
    real_which = hostsetup.which
    fetched: list[str] = []
    target = tmp_path / "cloud-hypervisor"

    def lacking(tool):
        return None if tool == "cloud-hypervisor" else real_which(tool)

    def fake_fetch(url: str, dest: str) -> None:
        fetched.append(url)
        Path(dest).write_bytes(b"CH-BINARY\n")

    patch_phase(monkeypatch, "which", lacking)
    patch_phase(monkeypatch, "fetch_upstream", fake_fetch)
    patch_phase(monkeypatch, "CLOUD_HYPERVISOR_BIN", str(target))
    assert main() == 0
    assert fetched == [hostsetup.cloud_hypervisor_url()]
    assert debian_host.ran(str(target)) == [[str(target), "--version"]]
    assert target.read_bytes() == b"CH-BINARY\n"
    assert target.stat().st_mode & 0o111  # executable
    assert not (tmp_path / "cloud-hypervisor.part").exists()
    assert "cloud-hypervisor: landed" in capsys.readouterr().out


def test_a_present_cloud_hypervisor_stays_untouched(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The host's own VMM install wins: nothing downloads, no
    fetch seam even runs (#598)."""
    fetched: list[str] = []
    patch_phase(
        monkeypatch,
        "fetch_upstream",
        lambda url, dest: fetched.append(url),
    )
    assert main() == 0
    assert fetched == []


def test_the_asset_matches_the_machine(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One static build per architecture: aarch64 hosts fetch
    the -aarch64 asset, everything else the x86-64 default
    (#598)."""
    import collections

    Uname = collections.namedtuple("Uname", "machine")
    monkeypatch.setattr(hostsetup.os, "uname", lambda: Uname("aarch64"))
    assert hostsetup.cloud_hypervisor_url().endswith(
        "cloud-hypervisor-static-aarch64"
    )
    monkeypatch.setattr(hostsetup.os, "uname", lambda: Uname("x86_64"))
    assert hostsetup.cloud_hypervisor_url().endswith("cloud-hypervisor-static")
    # an unknown machine falls back to the x86-64 asset, the
    # release's unsuffixed build
    monkeypatch.setattr(hostsetup.os, "uname", lambda: Uname("riscv64"))
    assert hostsetup.cloud_hypervisor_url().endswith("cloud-hypervisor-static")


def test_the_release_assets_pair_per_machine() -> None:
    """The map carries both release binaries per architecture
    (#831): the (VMM, ch-remote) pair shares one -aarch64 suffix
    on aarch64, and a machine the release carries no build for
    falls back to the x86-64 pair — doctor's fix hint prints the
    same names."""
    assert hostsetup.cloud_hypervisor_assets("x86_64") == (
        "cloud-hypervisor-static",
        "ch-remote-static",
    )
    assert hostsetup.cloud_hypervisor_assets("aarch64") == (
        "cloud-hypervisor-static-aarch64",
        "ch-remote-static-aarch64",
    )
    assert hostsetup.cloud_hypervisor_assets("riscv64") == (
        "cloud-hypervisor-static",
        "ch-remote-static",
    )


def test_a_binary_that_does_not_run_is_removed_and_named(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """The post-landing --version probe: a truncated or
    wrong-architecture download is removed, and the refusal
    names the machine and the URL — the next run downloads
    again instead of defending a broken binary (#598)."""
    real_which = hostsetup.which
    target = tmp_path / "cloud-hypervisor"

    def lacking(tool):
        return None if tool == "cloud-hypervisor" else real_which(tool)

    def broken_sh(cmd, timeout=10.0, env=None):
        if cmd[0] == str(target):
            return 126, "", "cannot execute binary file\n"
        return debian_host.sh(cmd, timeout=timeout, env=env)

    patch_phase(monkeypatch, "which", lacking)
    patch_phase(
        monkeypatch,
        "fetch_upstream",
        lambda url, dest: Path(dest).write_bytes(b"X"),
    )
    patch_phase(monkeypatch, "CLOUD_HYPERVISOR_BIN", str(target))
    patch_phase(monkeypatch, "sh", broken_sh)
    assert main() == 1
    err = capsys.readouterr().err
    assert "does not run" in err
    assert hostsetup.os.uname().machine in err
    assert hostsetup.cloud_hypervisor_url() in err
    assert not target.exists()


def test_the_apt_list_carries_each_package_once(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three tools share e2fsprogs; a slim host missing all of
    them installs the package once (#598)."""
    real_which = hostsetup.which

    def lacking(tool):
        return (
            None
            if tool in {"mkfs.ext4", "resize2fs", "e2fsck"}
            else real_which(tool)
        )

    patch_phase(monkeypatch, "which", lacking)
    assert main() == 0
    apt = debian_host.ran("apt-get")
    assert apt[1].count("e2fsprogs") == 1


def test_cloud_hypervisor_download_failure_names_the_source(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """A network failure is a named refusal carrying the URL,
    after every other host piece landed (#598)."""

    def no_network(url: str, dest: str) -> None:
        raise OSError("connection refused")

    real_which = hostsetup.which

    def lacking(tool):
        return None if tool == "cloud-hypervisor" else real_which(tool)

    patch_phase(monkeypatch, "which", lacking)
    patch_phase(monkeypatch, "fetch_upstream", no_network)
    patch_phase(monkeypatch, "CLOUD_HYPERVISOR_BIN", str(tmp_path / "ch"))
    assert main() == 1
    err = capsys.readouterr().err
    assert "cloud-hypervisor download failed" in err
    assert hostsetup.cloud_hypervisor_url() in err
    # The VMM lands last: every other piece (the wrapper, the
    # sysctl, the modules) landed before the refusal, and the
    # partial download left nothing behind.
    assert debian_host.ran("setcap") == [["setcap", f"{CAPS}+ep", WRAPPER]]
    assert SYSCTL_FILE in debian_host.writes
    assert not (tmp_path / "ch").exists()
    assert not (tmp_path / "ch.part").exists()


def test_getcap_mismatch_refuses(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    debian_host.getcap_answer = f"{WRAPPER} nothing=ep\n"
    assert main() == 1
    assert f"getcap does not read {CAPS}=ep" in capsys.readouterr().err
    # The refusal stopped the run before the kernel settings.
    assert SYSCTL_FILE not in debian_host.writes


def test_zero_ambient_caps_refuse(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    debian_host.ambient = "0000000000000000"
    assert main() == 1
    assert "no ambient capabilities" in capsys.readouterr().err


def test_ip_forward_still_zero_refuses(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    debian_host.ip_forward = "0\n"
    assert main() == 1
    assert "still reads 0" in capsys.readouterr().err


def test_modprobe_failure_warns_without_refusing(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """A module the tree carries whose load fails keeps the plain
    warning; the consent summary marks it missing."""
    debian_host.modprobe_fails = {"nfnetlink_queue"}
    assert main() == 0
    out = capsys.readouterr()
    assert "WARNING modprobe nfnetlink_queue failed" in out.err
    assert "UNAVAILABLE on this kernel — missing: nfnetlink_queue" in (out.out)


def fake_uname(monkeypatch: pytest.MonkeyPatch, release: str, machine: str):
    """A fixed uname for the flavor-gap tests (release and machine
    both read from it)."""
    monkeypatch.setattr(
        hostsetup.os,
        "uname",
        lambda: SimpleNamespace(release=release, machine=machine),
    )


def test_absent_consent_modules_name_the_cause_and_fix(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The trimmed-tree gap (#550): absent modules warn with the
    observation, the cause shape, and the running release; the fix
    names the machine's generic package; the summary marks
    interactive consent unavailable naming every missing module."""
    debian_host.modprobe_absent = {
        "nft_reject",
        "nf_reject_ipv4",
        "nfnetlink_queue",
    }
    fake_uname(monkeypatch, "6.12.107+deb13-cloud-amd64", machine="amd64")
    patch_phase(monkeypatch, "module_tree_present", lambda: True)
    assert main() == 0
    out = capsys.readouterr()
    assert (
        "WARNING nfnetlink_queue is absent from this kernel's module "
        "tree — this kernel's build carries a trimmed module set "
        "(running release 6.12.107+deb13-cloud-amd64)" in out.err
    )
    assert "apt install linux-image-amd64, reboot, re-run" in out.err
    assert (
        "consent:    interactive egress consent UNAVAILABLE on this "
        "kernel — missing: nft_reject, nf_reject_ipv4, nfnetlink_queue"
        in out.out
    )


def test_absent_modules_with_no_tree_name_the_missing_package(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A host with no module tree for its release (a container, a
    pruned image): the cause says so — not a flavor claim the tool
    cannot verify (#550's review)."""
    debian_host.modprobe_absent = {"nfnetlink_queue"}
    fake_uname(monkeypatch, "6.12.107+deb13-amd64", machine="x86_64")
    patch_phase(monkeypatch, "module_tree_present", lambda: False)
    assert main() == 0
    out = capsys.readouterr()
    assert (
        "no module tree is installed on this host "
        "(running release 6.12.107+deb13-amd64)" in out.err
    )
    assert "apt install linux-image-amd64, reboot, re-run" in out.err


def test_the_fix_names_the_machines_own_package(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """An arm64 host gets the arm64 generic package, not amd64's
    (#550's review)."""
    debian_host.modprobe_absent = {"nfnetlink_queue"}
    fake_uname(monkeypatch, "6.12.107+deb13-arm64", machine="aarch64")
    patch_phase(monkeypatch, "module_tree_present", lambda: True)
    assert main() == 0
    assert "apt install linux-image-arm64, reboot, re-run" in (
        capsys.readouterr().err
    )


def test_an_infra_failure_is_a_load_failure_not_an_absence(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """sh's -1 (a timeout, a missing binary) reads as a load
    failure — the plain warning — never as the flavor-gap claim
    (#550's review)."""

    def flaky(cmd, timeout=10.0, env=None):
        debian_host.commands.append(cmd)
        if cmd[0] == "modprobe" and "--dry-run" in cmd:
            return -1, "", "modprobe: timed out"
        return debian_host.sh(cmd, timeout, env)

    patch_phase(monkeypatch, "sh", flaky)
    assert main() == 0
    out = capsys.readouterr()
    assert "WARNING modprobe tun failed — check the kernel" in out.err
    assert "absent from this kernel's module tree" not in out.err


def test_sh_runs_a_real_command() -> None:
    """The one seam the fakes replace: a real subprocess answers."""
    rc, out, err = hostsetup.sh(["echo", "hello"])
    assert (rc, out, err) == (0, "hello\n", "")


def test_os_release_missing_file_reads_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_phase(monkeypatch, "OS_RELEASE", "/nonexistent")
    assert hostsetup.os_release_id() == ""
    assert hostsetup.os_release_version_id() == ""


def test_version_tuple_compares_and_refuses_nonnumeric() -> None:
    assert hostsetup.version_tuple("24.04") == (24, 4)
    assert hostsetup.version_tuple("22") == (22,)
    assert hostsetup.version_tuple("") is None
    assert hostsetup.version_tuple("bookworm") is None


def test_os_release_without_id_reads_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    release = tmp_path / "os-release"
    release.write_text("PRETTY_NAME=Not Debian\n")
    patch_phase(monkeypatch, "OS_RELEASE", str(release))
    assert hostsetup.os_release_id() == ""


def test_os_release_id_strips_quotes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    release = tmp_path / "os-release"
    release.write_text('ID="debian"\n')
    patch_phase(monkeypatch, "OS_RELEASE", str(release))
    assert hostsetup.os_release_id() == "debian"


def test_apt_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    real_which = hostsetup.which

    def lacking(tool):
        return None if tool == "nft" else real_which(tool)

    patch_phase(monkeypatch, "which", lacking)

    def failing(cmd, timeout=10.0, env=None):
        debian_host.commands.append(cmd)
        if cmd[0] == "apt-get" and "update" in cmd:
            return 100, "", "apt update is broken"
        return debian_host.sh(cmd, timeout)

    patch_phase(monkeypatch, "sh", failing)
    assert main() == 1
    assert "apt-get update failed: apt update is broken" in (
        capsys.readouterr().err
    )
    # The script's set -e contract: no install after a failed update.
    assert debian_host.ran("apt-get") == [["apt-get", "-qq", "update"]]


def test_missing_setpriv_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    real_which = hostsetup.which

    def lacking(tool):
        return None if tool == "setpriv" else real_which(tool)

    patch_phase(monkeypatch, "which", lacking)

    def apt_green(cmd, timeout=10.0, env=None):  # apt "succeeds"
        if cmd[0] == "apt-get":
            return 0, "", ""
        return Host.sh(debian_host, cmd, timeout)

    debian_host.sh = apt_green
    assert main() == 1
    assert "setpriv not found after package install" in (
        capsys.readouterr().err
    )


def test_install_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    def failing(cmd, timeout=10.0, env=None):
        debian_host.commands.append(cmd)
        debian_host.command_envs.append(env)
        if cmd[0] == "install":
            return 1, "", "no space left"
        return debian_host.sh(cmd, timeout)

    patch_phase(monkeypatch, "sh", failing)
    assert main() == 1
    assert "installing /usr/local/bin/msks-caps failed: no space left" in (
        capsys.readouterr().err
    )


def test_setcap_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    def failing(cmd, timeout=10.0, env=None):
        debian_host.commands.append(cmd)
        debian_host.command_envs.append(env)
        if cmd[0] == "setcap":
            return 1, "", "operation not supported"
        return debian_host.sh(cmd, timeout)

    patch_phase(monkeypatch, "sh", failing)
    assert main() == 1
    assert "filesystem must support capability xattrs" in (
        capsys.readouterr().err
    )


def test_wrapper_proof_command_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    def failing(cmd, timeout=10.0, env=None):
        debian_host.commands.append(cmd)
        debian_host.command_envs.append(env)
        if cmd[0] == WRAPPER:
            return 1, "", "setpriv: capset failed"
        return debian_host.sh(cmd, timeout)

    patch_phase(monkeypatch, "sh", failing)
    assert main() == 1
    assert "no ambient capabilities" in capsys.readouterr().err


def test_helper_install_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The copy under libexec is the phase's one privileged
    command: its failure is a named refusal, and nothing later
    (the kernel settings, the service) lands."""

    def failing(cmd, timeout=10.0, env=None):
        debian_host.commands.append(cmd)
        debian_host.command_envs.append(env)
        if cmd[0] == "install" and cmd[-1] == hostsetup.HELPER_PATH:
            return 1, "", "install: invalid group 'msksd'\n"
        return debian_host.sh(cmd, timeout)

    patch_phase(monkeypatch, "sh", failing)
    assert main() == 1
    assert f"installing {hostsetup.HELPER_PATH} failed" in (
        capsys.readouterr().err
    )
    assert SYSCTL_FILE not in debian_host.writes
    assert debian_host.ran(hostsetup.HELPER_PATH) == []


def test_helper_directory_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The directory the helper lands in is the phase's one
    real-filesystem touch: a creation failure (a read-only
    /usr/local) is a named refusal, and no install command
    runs."""

    class RefusedDir:
        def __init__(self, _path: str) -> None:
            pass

        def mkdir(self, *args, **kwargs) -> None:
            raise OSError(13, "Permission denied")

    monkeypatch.setattr("msks.server.hostsetup.helper.Path", RefusedDir)
    assert main() == 1
    err = capsys.readouterr().err
    assert f"cannot create {hostsetup.HELPER_DIR}" in err
    assert "Permission denied" in err
    install = debian_host.ran("install")
    assert install == [
        [
            "install",
            "-o",
            "root",
            "-g",
            "msks",
            "-m",
            "0750",
            "/usr/bin/setpriv",
            WRAPPER,
        ]
    ]
    assert SYSCTL_FILE not in debian_host.writes


def test_helper_stands_down_over_a_pure_wheel(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """A venv whose wheel shipped no bundled helper (the pure
    wheel, every dev build) is a release the operator chose: the
    phase stands down with the summary's line — the shortcut
    lane needs no helper — and no setuid copy lands."""
    debian_host.venv_bundles_helper = False
    assert main() == 0
    install = debian_host.ran("install")
    assert install == [
        [
            "install",
            "-o",
            "root",
            "-g",
            "msks",
            "-m",
            "0750",
            "/usr/bin/setpriv",
            WRAPPER,
        ]
    ]
    assert debian_host.ran(hostsetup.HELPER_PATH) == []
    assert hostsetup.HELPER_PATH not in debian_host.files
    out = capsys.readouterr().out
    assert "helper:     not installed" in out
    assert "the venv's msks release ships no bundled virtiofsd-as" in out


def test_helper_target_mismatch_refuses(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The landing proof is the daemon's own coherence check at
    install time (#1261): a helper compiled against a virtiofsd
    the daemon does not resolve refuses the run with both paths
    named, before any kernel setting or service lands."""
    debian_host.helper_target = "/usr/lib/qemu/virtiofsd"
    assert main() == 1
    err = capsys.readouterr().err
    assert "the helper's virtiofsd target is /usr/lib/qemu/virtiofsd" in err
    assert "but the daemon resolves /usr/bin/virtiofsd on this host" in err
    assert "MSKSD_VIRTIOFSD" in err
    assert SYSCTL_FILE not in debian_host.writes
    assert hostsetup.UNIT_PATH not in debian_host.writes


@pytest.mark.parametrize(
    "probe",
    [
        (1, "", "python: dead interpreter\n"),
        (0, "\n", ""),
    ],
)
def test_helper_probe_silence_stands_down(
    debian_host: Host,
    capsys: pytest.CaptureFixture,
    probe: tuple[int, str, str],
) -> None:
    """A venv python whose probe fails or answers nothing (the
    package gone between the phases) reads as no bundled binary
    (#1261): the phase stands down, and no install runs."""
    debian_host.helper_probe = probe
    assert main() == 0
    install = debian_host.ran("install")
    assert install == [
        [
            "install",
            "-o",
            "root",
            "-g",
            "msks",
            "-m",
            "0750",
            "/usr/bin/setpriv",
            WRAPPER,
        ]
    ]
    assert "helper:     not installed" in capsys.readouterr().out


@pytest.mark.parametrize(
    "answer",
    [
        (1, "", "virtiofsd-as: refused\n"),
        (0, "garbled\nanswer\n", ""),
    ],
)
def test_helper_target_probe_failure_names_the_detail(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    answer: tuple[int, str, str],
) -> None:
    """The landing proof's own refusal carries the probe's
    evidence — the stderr tail first, then the stdout it answered
    instead of one line — so a broken helper names its own
    failure at install time."""

    def failing(cmd, timeout=10.0, env=None):
        debian_host.commands.append(cmd)
        debian_host.command_envs.append(env)
        if cmd[0] == hostsetup.HELPER_PATH:
            return answer
        return debian_host.sh(cmd, timeout)

    patch_phase(monkeypatch, "sh", failing)
    assert main() == 1
    err = capsys.readouterr().err
    assert f"{hostsetup.HELPER_PATH} --print-target did not answer" in err
    detail = answer[2].strip() or answer[1].strip()
    assert detail in err
    assert "the landed copy is not the helper" in err


def test_helper_target_probe_silence_refuses(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """A landed copy that answers no target is not the helper
    (#1261): the refusal names the probe, and the run stops
    there — the daemon would otherwise refuse each cross-owner
    share at start."""
    debian_host.helper_target = ""
    assert main() == 1
    err = capsys.readouterr().err
    assert f"{hostsetup.HELPER_PATH} --print-target did not answer" in err
    assert "the landed copy is not the helper" in err
    assert SYSCTL_FILE not in debian_host.writes


def test_helper_probe_answer_outside_the_venv_refuses(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The probe's answer feeds a setuid-root install, so a
    foreign answer is a refusal (#1261 review): even though -I
    keeps the working directory and PYTHON* out of the probe,
    an answer naming a path outside the venv root never becomes
    a copy source."""
    debian_host.helper_probe = (0, "/elsewhere/msks/bin/virtiofsd-as\n", "")
    assert main() == 1
    err = capsys.readouterr().err
    assert (
        "the venv's probe answered /elsewhere/msks/bin/virtiofsd-as, "
        f"outside {hostsetup.VENV_ROOT}" in err
    )
    assert "refusing to install a setuid copy from it" in err
    installs = [
        c for c in debian_host.ran("install") if c[-1] == hostsetup.HELPER_PATH
    ]
    assert installs == []
    assert not Path(hostsetup.HELPER_PATH).exists()


def test_helper_shape_readback_refuses_and_removes_the_landed_file(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """install(1) can land a file whose privilege is missing
    (#1261 review): the shape readback refuses over a mode other
    than 4750 — or a wrong owner — and the refusal removes what
    it landed, so no dead-privilege binary keeps the setuid path."""
    Path(hostsetup.HELPER_DIR).mkdir(parents=True, exist_ok=True)
    Path(hostsetup.HELPER_PATH).write_bytes(b"X")
    debian_host.helper_mode = 0o750
    assert main() == 1
    err = capsys.readouterr().err
    assert f"{hostsetup.HELPER_PATH} landed mode 0750, not 4750" in err
    assert "the setuid bit is the lane" in err
    assert not Path(hostsetup.HELPER_PATH).exists()


def test_helper_shape_readback_refuses_a_wrong_owner(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The owner readback: a file that landed under another
    account (or another group) refuses, and the landed file
    leaves with the refusal."""
    Path(hostsetup.HELPER_DIR).mkdir(parents=True, exist_ok=True)
    Path(hostsetup.HELPER_PATH).write_bytes(b"X")
    debian_host.helper_uid = 1000
    assert main() == 1
    err = capsys.readouterr().err
    assert f"{hostsetup.HELPER_PATH} did not land root:msksd" in err
    assert not Path(hostsetup.HELPER_PATH).exists()


def test_helper_nosuid_mount_refuses(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """A nosuid mount makes the setuid bit dead text while the
    file still reads 4750 (#1261 review): the proof walks the
    mount table, names the mount, and removes the landed file."""
    Path(hostsetup.HELPER_DIR).mkdir(parents=True, exist_ok=True)
    Path(hostsetup.HELPER_PATH).write_bytes(b"X")
    debian_host.mounts_file.write_text(
        "/dev/sda1 / ext4 rw,nosuid,relatime 0 0\n"
    )
    assert main() == 1
    err = capsys.readouterr().err
    assert f"the filesystem holding {hostsetup.HELPER_PATH} is mounted" in err
    assert "nosuid" in err
    assert not Path(hostsetup.HELPER_PATH).exists()


def test_helper_group_absent_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A hand-provisioned msksd account can hold no matching
    group: the install needs it (the 4750 mode execs by it), and
    the refusal names the fix instead of the installer's raw
    stderr."""
    patch_phase(monkeypatch, "group_gid", lambda name: None)
    assert main() == 1
    err = capsys.readouterr().err
    assert "the msksd group is absent" in err
    assert "groupadd -r msksd" in err
    installs = [
        c for c in debian_host.ran("install") if c[-1] == hostsetup.HELPER_PATH
    ]
    assert installs == []


def test_helper_coherence_reads_the_daemons_config(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The target proof compares against what the daemon's own
    settings will hold (#1261 review): the value its config file
    carries over the default — not the bare class default. A
    host whose operator configured virtiofsd refuses with that
    value named and the config file's key as the remedy."""
    config = Path(hostsetup.CONFIG_FILE)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("virtiofsd: /opt/self-built/virtiofsd\n")
    debian_host.files.add(str(config))
    assert main() == 1
    err = capsys.readouterr().err
    assert "the helper's virtiofsd target is /usr/bin/virtiofsd" in err
    assert "but the daemon resolves /opt/self-built/virtiofsd" in err
    assert f"the virtiofsd key in {hostsetup.CONFIG_FILE}" in err


def test_helper_coherence_passes_against_the_daemons_config(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The green arm of the same shape: a helper whose target is
    the configured virtiofsd lands, and the summary's line names
    that target."""
    config = Path(hostsetup.CONFIG_FILE)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("virtiofsd: /opt/self-built/virtiofsd\n")
    debian_host.files.add(str(config))
    debian_host.helper_target = "/opt/self-built/virtiofsd"
    assert main() == 0
    out = capsys.readouterr().out
    assert (
        f"helper:     {hostsetup.HELPER_PATH} (setuid, root:msksd 4750, "
        "execs /opt/self-built/virtiofsd)" in out
    )


def test_helper_config_parse_failure_degrades_to_the_default(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """A config file that will not parse answers as no overrides
    (#1261 review): the daemon refuses it at its own startup, and
    this phase is not the file's validator — the proof falls back
    to the default resolution and the run finishes."""
    config = Path(hostsetup.CONFIG_FILE)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("not: [a: list\n")
    debian_host.files.add(str(config))
    assert main() == 0
    assert "helper:     " in capsys.readouterr().out


def test_a_rerun_installs_a_fresh_helper_copy(
    debian_host: Host,
) -> None:
    """The copy is fresh each run (#1261): a re-run over an
    already-landed helper installs again — an upgrade's plain
    site-packages copy never lingers at the setuid path."""
    assert main() == 0
    debian_host.commands.clear()
    assert main() == 0
    installs = [
        c for c in debian_host.ran("install") if c[-1] == hostsetup.HELPER_PATH
    ]
    assert installs == [
        [
            "install",
            "-o",
            "root",
            "-g",
            "msksd",
            "-m",
            "4750",
            debian_host.bundled_helper,
            hostsetup.HELPER_PATH,
        ]
    ]


def test_the_mount_walk_reads_the_table(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The nosuid probe's walk (#1261): the longest mountpoint
    holding the path wins its options; a malformed line and a
    foreign mountpoint answer nothing; a duplicated mountpoint
    (an overmount — the table lists the topmost last) takes the
    later line; and a table nothing matches — or one that cannot
    be read — answers setuid honored, because the shape readback
    already proved the install by then."""
    # A literal path: the walk is a pure prefix comparison, and
    # the fixture's tmp-relocated HELPER_PATH lives under /tmp.
    path = "/usr/local/libexec/msks/virtiofsd-as"
    lines = [
        "garbage",
        "/dev/sda1 /not/here ext4 rw,relatime 0 0",
        "/dev/sda2 /usr ext4 rw,relatime 0 0",
        "/dev/sda3 /usr/local ext4 rw,relatime 0 0",
    ]
    assert hostsetup.mount_line_for(path, lines[0]) is None
    assert hostsetup.mount_line_for(path, lines[1]) is None
    assert hostsetup.longest_mount_options(path, lines) == "rw,relatime"
    assert hostsetup.longest_mount_options(path, []) is None
    # The overmount tie: the same mountpoint twice, the topmost
    # (last) line wins — a nosuid overmount is the hardening shape
    # this check exists for.
    overmounted = [
        "/dev/sda3 /usr/local ext4 rw,relatime 0 0",
        "/dev/sda4 /usr/local ext4 rw,nosuid 0 0",
    ]
    assert hostsetup.longest_mount_options(path, overmounted) == "rw,nosuid"
    table = tmp_path / "mounts"
    table.write_text("\n".join(lines[-2:]) + "\n")
    patch_phase(monkeypatch, "MOUNTS_FILE", str(table))
    assert hostsetup.mount_honors_setuid(path) is True
    table.write_text("/dev/sda3 /usr/local ext4 rw,nosuid,relatime 0 0\n")
    assert hostsetup.mount_honors_setuid(path) is False
    table.write_text("/dev/sda1 /not/here ext4 rw 0 0\n")
    assert hostsetup.mount_honors_setuid(path) is True
    patch_phase(monkeypatch, "MOUNTS_FILE", str(tmp_path / "absent"))
    assert hostsetup.mount_honors_setuid(path) is True


def test_helper_shape_readback_of_a_vanished_file_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A file that vanished between the install and the readback
    (a lying install, a race) refuses by name — not a traceback
    out of main — and the cleanup arm still runs."""

    def vanished(path: str):
        raise FileNotFoundError(path)

    Path(hostsetup.HELPER_DIR).mkdir(parents=True, exist_ok=True)
    Path(hostsetup.HELPER_PATH).write_bytes(b"X")
    patch_phase(monkeypatch, "file_stat", vanished)
    assert main() == 1
    err = capsys.readouterr().err
    assert f"cannot read {hostsetup.HELPER_PATH} back" in err
    assert not Path(hostsetup.HELPER_PATH).exists()


def test_helper_probe_answer_through_a_symlink_out_of_the_venv_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """The containment check's realpath reason (#1261 review): a
    probe answer that names a symlink inside the venv but pointing
    out of it is a foreign answer — the refusal holds at the
    resolved path, not the spelled one."""
    outside = tmp_path / "outside" / "virtiofsd-as"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_bytes(b"X")
    link = Path(hostsetup.VENV_ROOT) / "site" / "helper"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)
    debian_host.helper_probe = (0, f"{link}\n", "")
    assert main() == 1
    err = capsys.readouterr().err
    assert f"the venv's probe answered {link}, outside" in err
    assert "refusing to install a setuid copy from it" in err


def test_kvm_absent_hint(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """Both absence shapes read the same: no such group (KeyError)
    and a failing NSS backend (OSError) — the script's getent
    degraded the same way."""

    def no_group(name):
        raise KeyError(name)

    def broken_backend(name):
        raise OSError("nss is down")

    for failure in (no_group, broken_backend):
        patch_phase(monkeypatch, "group_present", lambda name: False)
        assert main() == 0
        assert "kvm group is absent" in capsys.readouterr().out


def test_uplink_without_a_default_route(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ip answers success with no route, and a failing ip answers
    nothing: both read as no uplink."""
    patch_phase(monkeypatch, "sh", lambda cmd, timeout=10.0: (0, "", ""))
    assert hostsetup.uplink() == ""
    patch_phase(monkeypatch, "sh", lambda cmd, timeout=10.0: (1, "", "oops"))
    assert hostsetup.uplink() == ""


def test_the_file_seams_touch_the_filesystem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real seams the fakes replace: write_file lands root-owned
    bytes (chown behind the root seam here) and read_file reads
    them back; which answers PATH."""
    monkeypatch.setattr(hostsetup.os, "chown", lambda *a: None)
    target = tmp_path / "sysctl.d" / "msks.conf"
    hostsetup.write_file(str(target), "net.ipv4.ip_forward = 1\n")
    assert hostsetup.read_file(str(target)) == "net.ipv4.ip_forward = 1\n"
    assert target.stat().st_mode & 0o644 == 0o644
    assert hostsetup.which("no-such-tool-anywhere") is None
    assert hostsetup.which("sh") is not None


def test_write_file_creates_the_parent_traversable_under_any_umask(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#1227 review: `sudo` hands the tool the caller's umask. A
    directory the run creates (/etc/msks on a fresh host) lands
    0755 so the msksd account can reach the file inside it; a
    directory already there keeps its mode."""
    monkeypatch.setattr(hostsetup.os, "chown", lambda *a: None)
    saved = os.umask(0o077)
    try:
        fresh = tmp_path / "etc" / "msks"
        hostsetup.write_file(str(fresh / "msksd.yaml"), "# template\n")
        assert fresh.stat().st_mode & 0o777 == 0o755
        assert (fresh / "msksd.yaml").stat().st_mode & 0o777 == 0o644
        kept = tmp_path / "staged"
        kept.mkdir(mode=0o700)
        hostsetup.write_file(str(kept / "msksd.yaml"), "# template\n")
        assert kept.stat().st_mode & 0o777 == 0o700
    finally:
        os.umask(saved)


def test_granted_caps_reads_the_set_before_ep() -> None:
    """The parser behind the order-insensitive readback: one =ep
    token's names as a set, empty when the output carries none."""
    assert hostsetup.granted_caps(
        f"{WRAPPER} cap_net_bind_service,cap_net_admin=ep"
    ) == {"cap_net_admin", "cap_net_bind_service"}
    assert hostsetup.granted_caps("") == set()
    assert hostsetup.granted_caps(f"{WRAPPER} nothing") == set()


def test_sh_converts_exceptions_to_the_failure_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing binary and a timeout answer (-1, "", reason) —
    doctor's one-shape-of-failure rule — so no traceback escapes
    the entrypoint."""
    rc, out, err = hostsetup.sh(["no-such-binary-anywhere"])
    assert (rc, out) == (-1, "")
    assert "no-such-binary-anywhere" in err

    def expired(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(hostsetup.subprocess, "run", expired)
    rc, out, err = hostsetup.sh(["sleep", "100"], timeout=1)
    assert (rc, out) == (-1, "")
    assert "sleep" in err


def test_apt_install_runs_noninteractive(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The script's guarantee, kept: the install env carries
    DEBIAN_FRONTEND=noninteractive so debconf never reaches for
    the terminal."""
    seen: list[tuple[list[str], dict | None]] = []
    real_sh = debian_host.sh

    def recording(cmd, timeout=10.0, env=None):
        seen.append((cmd, env))
        return real_sh(cmd, timeout, env=env)

    patch_phase(monkeypatch, "sh", recording)
    release = Path(hostsetup.OS_RELEASE)
    release.write_text("ID=debian\n")
    patch_phase(monkeypatch, "OS_RELEASE", str(release))
    patch_phase(
        monkeypatch,
        "which",
        lambda tool: None if tool == "nft" else f"/usr/bin/{tool}",
    )
    assert main() == 0
    installs = [e for cmd, e in seen if cmd[:2] == ["apt-get", "install"]]
    assert installs and all(
        e is not None and e.get("DEBIAN_FRONTEND") == "noninteractive"
        for e in installs
    )


def test_path_restored_after_the_run(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Debian PATH prepend holds for the run and leaves."""
    monkeypatch.setenv("PATH", "/original")
    assert main() == 0
    assert os.environ["PATH"] == "/original"


def test_apt_install_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """update succeeds, install fails: the refusal names install
    (the split from update's refusal, above)."""
    real_which = hostsetup.which

    def lacking(tool):
        return None if tool == "nft" else real_which(tool)

    patch_phase(monkeypatch, "which", lacking)

    def failing(cmd, timeout=10.0, env=None):
        debian_host.commands.append(cmd)
        if cmd[0] == "apt-get" and "install" in cmd:
            return 100, "", "dpkg is locked"
        return debian_host.sh(cmd, timeout, env)

    patch_phase(monkeypatch, "sh", failing)
    assert main() == 1
    assert "apt install failed: dpkg is locked" in capsys.readouterr().err


def test_module_tree_present_reads_the_filesystem(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real seam behind the fake: a tree directory for the
    running release answers True, a missing one False."""
    release = "6.12.107-test-amd64"
    fake_uname(monkeypatch, release, machine="amd64")
    patch_phase(monkeypatch, "MODULES_ROOT", str(tmp_path))
    assert hostsetup.module_tree_present() is False
    (tmp_path / release).mkdir()
    assert hostsetup.module_tree_present() is True


def test_a_fresh_landing_adds_the_executing_user_to_kvm(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """Bare runs and new logins need the kvm group on the account
    itself (#560): the tool adds the executing user when the
    group is missing from their membership, and the summary names
    the fresh-login fact. The msks grant landed first — the
    account phase's own adduser."""
    assert main() == 0
    assert debian_host.ran("adduser") == [
        ["adduser", "chrism", "msks"],
        ["adduser", "chrism", "kvm"],
    ]
    out = capsys.readouterr().out
    assert (
        "/dev/kvm:   added chrism to kvm — a fresh login picks the group up"
        in (out)
    )


def test_an_existing_kvm_membership_is_left_alone(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    def holds_kvm(user, name):
        return name == "kvm"

    patch_phase(monkeypatch, "in_group", holds_kvm)
    assert main() == 0
    assert debian_host.ran("adduser") == [["adduser", "chrism", "msks"]]


def test_adduser_kvm_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The kvm adduser's failure refuses by name; the msks grant
    landed before it (the account phase runs first), so the dial
    must miss only the kvm call."""

    def failing_adduser(cmd, timeout=10.0, env=None):
        debian_host.commands.append(cmd)
        if cmd[:2] == ["adduser", "chrism"] and cmd[2] == "kvm":
            return 1, "", "adduser: refused\n"
        return debian_host.sh(cmd, timeout=timeout, env=env)

    patch_phase(monkeypatch, "sh", failing_adduser)
    assert main() == 1
    assert "adduser chrism kvm failed" in capsys.readouterr().err


def test_in_group_reads_membership_and_primary_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate reads the same group walk #555's peer policy
    reads: the account's gids from getgrouplist, matched against
    the named group's gid. A database that answers nothing says
    no."""

    class KvmGrp:
        class entry:
            gr_gid = 104

        def getgrnam(self, name):
            return self.entry

    patch_phase(monkeypatch, "grp", KvmGrp())
    patch_phase(
        monkeypatch,
        "pwd_getpwnam",
        lambda name: FakeEntry("chrism", 1000, "/home/chrism"),
    )
    seen = {}

    def grouplist(user: str, base: int) -> list[int]:
        seen["user"], seen["base"] = user, base
        return [1000, 104]  # primary + the kvm gid the walk answers

    monkeypatch.setattr(hostsetup.os, "getgrouplist", grouplist)
    assert hostsetup.in_group("chrism", "kvm") is True
    assert seen == {"user": "chrism", "base": 1000}

    monkeypatch.setattr(
        hostsetup.os, "getgrouplist", lambda user, base: [1000]
    )
    assert hostsetup.in_group("chrism", "kvm") is False

    # The primary-group pass rides the base gid getgrouplist
    # always includes — the arm that replaced the old explicit
    # pw_gid == gr_gid check.
    patch_phase(
        monkeypatch,
        "pwd_getpwnam",
        lambda name: FakeEntry("chrism", 1000, "/home/chrism", gid=104),
    )
    monkeypatch.setattr(
        hostsetup.os, "getgrouplist", lambda user, base: [base]
    )
    assert hostsetup.in_group("chrism", "kvm") is True

    class MissingGrp:
        def getgrnam(self, name):
            raise KeyError(name)

    patch_phase(monkeypatch, "grp", MissingGrp())
    assert hostsetup.in_group("chrism", "kvm") is False


def test_user_present_degrades_to_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An account database that answers nothing says no — the
    same degrade group_present takes — and a carried account
    says yes."""

    def missing(name):
        raise KeyError(name)

    patch_phase(monkeypatch, "pwd_getpwnam", missing)
    assert hostsetup.user_present("msksd") is False

    def broken(name):
        raise OSError("nss unavailable")

    patch_phase(monkeypatch, "pwd_getpwnam", broken)
    assert hostsetup.user_present("msksd") is False

    patch_phase(
        monkeypatch,
        "pwd_getpwnam",
        lambda name: FakeEntry(name, 999, "/var/lib/msksd"),
    )
    assert hostsetup.user_present("msksd") is True


def unit_writes(host: Host) -> dict[str, str]:
    """The unit file(s) a run wrote (any path ending in the
    system unit's name)."""
    return {
        path: text
        for path, text in host.writes.items()
        if path.endswith(hostsetup.UNIT_NAME)
    }


def test_chown_path_runs_the_real_chown(tmp_path: Path) -> None:
    """The seam behind the recorder: os.chown to the caller's own
    uid and gid (permitted unprivileged for the owner) exercises
    the body the suite otherwise patches away."""
    target = tmp_path / "owned"
    target.write_text("x")
    hostsetup.chown_path(target, os.getuid(), os.getgid())
    assert target.stat().st_uid == os.getuid()


def systemctl_ran(host: Host, sub: str) -> list[list[str]]:
    """The systemctl calls a run issued for one subcommand."""
    return [cmd for cmd in host.ran("systemctl") if cmd[1] == sub]


def test_service_lands_the_system_unit(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The service phase (#560, reshaped by #1080): a system
    unit at /etc/systemd/system under the dedicated msksd
    account — the shape the NixOS module ships — with kvm
    through the unit's own supplementary groups, the two caps
    ambient and a bounding set wider by the helper's three
    (#1259), and the shared socket's path and group (#1093)
    through its Environment lines. The binary
    is proven readable and executable by the msksd account
    before the unit lands; no runuser, no linger, no bus-race
    retry. First landing starts the service and does not
    restart it."""

    def strict_unit_read(path):
        # The real read_file raises on a missing file; the fake
        # answers "" — drive the real shape for the unit path.
        if path == hostsetup.UNIT_PATH:
            raise FileNotFoundError(path)
        return debian_host.read(path)

    patch_phase(monkeypatch, "read_file", strict_unit_read)
    assert main() == 0
    text = debian_host.writes[hostsetup.UNIT_PATH]
    # #1118: the venv phase landed first, so ExecStart resolves
    # the shared venv's msksd — not the tool's own bin sibling.
    msksd = f"{hostsetup.VENV_BIN}/msksd"
    assert text.startswith("# Generated by msks-setup-debian-host")
    assert "User=msksd" in text
    assert "Group=msksd" in text
    # #1278: the stop's signal phase targets the daemon alone, so
    # the exit stop's graceful guest shutdown is not pre-empted by
    # the cgroup sweep.
    assert "KillMode=mixed" in text
    assert "SupplementaryGroups=msks kvm" in text
    assert "AmbientCapabilities=cap_net_admin cap_net_bind_service" in text
    assert (
        "CapabilityBoundingSet=cap_net_admin cap_net_bind_service "
        "cap_setgid cap_setpcap cap_setuid" in text
    )
    assert f'ExecStart="{msksd}"' in text
    assert "Environment=MSKSD_EGRESS_ENABLED=true" in text
    assert "Environment=MSKSD_EGRESS_UPLINK=eno4" in text
    assert "Environment=MSKSD_SOCKET=/run/msks/msksd.sock" in text
    assert "Environment=MSKSD_SOCKET_GROUP=msks" in text
    # The state dir env line pins the daemon's tree to the
    # unit's StateDirectory — without it the daemon nests under
    # the account home's own default ($HOME/.local/state/msksd).
    assert "Environment=MSKSD_STATE_DIR=/var/lib/msksd" in text
    assert "StateDirectory=msksd" in text
    assert "RuntimeDirectory=msks" in text
    assert "WantedBy=multi-user.target" in text
    # The landing proof: setpriv drops to the msksd account for
    # the read/execute test over the resolved binary.
    verify = debian_host.ran("setpriv")
    assert verify[0][1:4] == [
        "--reuid=msksd",
        "--regid=msksd",
        "--clear-groups",
    ]
    assert verify[0][4] == "test" and msksd in verify[0]
    # The activation: reload, enable --now, no restart.
    assert systemctl_ran(debian_host, "daemon-reload") == [
        ["systemctl", "daemon-reload"]
    ]
    assert systemctl_ran(debian_host, "enable") == [
        ["systemctl", "enable", "--now", "msksd.service"]
    ]
    assert systemctl_ran(debian_host, "is-active") == []
    assert systemctl_ran(debian_host, "restart") == []
    out = capsys.readouterr().out
    assert (
        "service:    system unit msksd.service "
        "(enabled, started, running as msksd)" in out
    )
    assert (
        "members of the msks group connect token-free "
        "(#1093): /run/msks/msksd.sock" in out
    )


def test_unit_text_omits_the_uplink_when_none_was_found(
    debian_host: Host,
) -> None:
    """An uplink the tool could not detect writes no env line —
    the piece lands only when the host carries it."""
    text = hostsetup.unit_text("/opt/my msks/msksd", uplink_name="")
    assert "MSKSD_EGRESS_UPLINK" not in text
    assert "RuntimeDirectory=msks" in text
    assert 'ExecStart="/opt/my msks/msksd"' in text


def unit_lines(text: str, key: str) -> list[str]:
    """The unit's whole lines for one key, pinned as written."""
    return [line for line in text.splitlines() if line.startswith(f"{key}=")]


@pytest.mark.parametrize("profile", [hostsetup.DEBIAN_PROFILE, FEDORA_PROFILE])
def test_unit_bounding_set_carries_the_helper_caps_ambient_does_not(
    profile: hostsetup.HostProfile,
) -> None:
    """The bounding set is the ambient pair plus the helper's three
    (#1259): the setuid virtiofsd-as helper receives the exec'ing
    process's bounding set at its exec and needs CAP_SETGID,
    CAP_SETPCAP, and CAP_SETUID to become the share's owner — with
    the bounding set at the pair alone, its setgroups fails and
    every cross-owner share exits at start. The ambient line stays
    the pair, so the daemon itself holds none of the three: a
    non-setuid exec inherits the ambient set alone. Both lines are
    pinned whole on the Debian and the Fedora unit, so a stray
    capability on either line fails here; and NoNewPrivileges= stays
    off (absent or false), because a no-new-privileges exec ignores
    the setuid bit and the helper lane dies at start."""
    text = hostsetup.unit_text(
        "/opt/msks/msksd", uplink_name="", profile=profile
    )
    assert unit_lines(text, "AmbientCapabilities") == [
        "AmbientCapabilities=cap_net_admin cap_net_bind_service"
    ]
    assert unit_lines(text, "CapabilityBoundingSet") == [
        "CapabilityBoundingSet=cap_net_admin cap_net_bind_service "
        f"{hostsetup.HELPER_CAPS}"
    ]
    assert hostsetup.HELPER_CAPS == "cap_setgid cap_setpcap cap_setuid"
    # NoNewPrivileges= stays off, in any spelling: a no-new-privileges
    # exec ignores the setuid bit, and the helper lane dies at start.
    nnp = [
        line.strip().partition("=")[2].strip().lower()
        for line in text.splitlines()
        if line.strip().startswith("NoNewPrivileges")
    ]
    assert all(value in ("no", "false", "0") for value in nnp)


def test_the_binary_the_msksd_account_cannot_exec_refuses(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """A deployment whose daemon lives behind a permission the
    msksd account cannot cross (a venv under a 0700 home) is a
    named refusal at install time, not a crash loop at boot —
    nothing lands."""
    debian_host.verify_rc = 1
    assert main() == 1
    err = capsys.readouterr().err
    assert "the msksd account cannot read and execute" in err
    assert "0700 home" in err
    assert hostsetup.UNIT_PATH not in debian_host.writes
    assert systemctl_ran(debian_host, "daemon-reload") == []


def test_service_skips_when_no_msksd_beside_the_tool(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment whose msksd lives elsewhere — the resolution's
    both arms genuinely empty — keeps a working host: a
    client-only wheel ships no msksd into the venv, the tool's
    own bin dir ships none beside it, the skip names the cause,
    no unit is written, systemctl never runs."""
    Path(hostsetup.sys.argv[0]).parent.joinpath("msksd").unlink()
    # A client-only wheel is a pure wheel: no console msksd, no
    # bundled helper either.
    debian_host.venv_scripts = ("python", "msks", "msks-term-popup")
    debian_host.venv_bundles_helper = False
    assert main() == 0
    assert not (Path(hostsetup.VENV_BIN) / "msksd").exists()
    assert unit_writes(debian_host) == {}
    assert debian_host.ran("systemctl") == []


def test_service_skips_without_a_systemd_manager(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container or another init: the manager probe answers no
    and the phase stands down, naming it."""
    patch_phase(monkeypatch, "SYSTEMD_MANAGER", "/no/such/manager-dir")
    assert main() == 0
    assert unit_writes(debian_host) == {}
    assert debian_host.ran("systemctl") == []


def test_no_service_flag_keeps_today_s_behavior(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """--no-service lands every host piece but the unit (a
    deployment that runs msksd its own way)."""
    assert main(["--no-service"]) == 0
    assert unit_writes(debian_host) == {}
    assert debian_host.ran("systemctl") == []
    assert "service:    skipped (--no-service)" in capsys.readouterr().out


def test_service_skips_without_a_kvm_group(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The unit's SupplementaryGroups names kvm, and a start with
    an unresolvable group fails inside systemd with no cause this
    tool can name — the phase stands down with the KVM-stack fix
    instead (#1094 review)."""
    patch_phase(monkeypatch, "group_present", lambda name: False)
    assert main() == 0
    assert unit_writes(debian_host) == {}
    assert debian_host.ran("systemctl") == []
    out = capsys.readouterr().out
    assert "skipped (the kvm group is absent" in out
    assert "qemu-kvm" in out


def test_a_rerun_with_an_unchanged_unit_does_not_restart(
    debian_host: Host,
) -> None:
    """Idempotent re-run: the unit on disk equals the one the tool
    writes, so the service stays as enable --now left it."""
    assert main() == 0
    debian_host.commands.clear()
    assert main() == 0
    assert systemctl_ran(debian_host, "is-active") == []
    assert systemctl_ran(debian_host, "restart") == []


def test_a_changed_unit_restarts_a_running_daemon(
    debian_host: Host,
) -> None:
    """A re-run that rewrites the unit (a refreshed ExecStart, a
    new uplink) restarts the daemon when it is running, so the
    change takes effect."""
    debian_host.writes[hostsetup.UNIT_PATH] = "ExecStart=/old/msksd\n"
    assert main() == 0
    assert systemctl_ran(debian_host, "is-active") == [
        ["systemctl", "is-active", "--quiet", "msksd.service"]
    ]
    assert systemctl_ran(debian_host, "restart") == [
        ["systemctl", "restart", "msksd.service"]
    ]


def test_a_changed_unit_leaves_a_stopped_daemon_alone(
    debian_host: Host,
) -> None:
    """A stopped service (the daemon crashed out, the host just
    booted) needs no restart — enable --now starts it."""
    debian_host.writes[hostsetup.UNIT_PATH] = "ExecStart=/old/msksd\n"
    debian_host.is_active = 1
    assert main() == 0
    assert systemctl_ran(debian_host, "restart") == []


def test_daemon_reload_failure_refuses(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    debian_host.fail_systemctl = {"daemon-reload"}
    assert main() == 1
    assert "systemctl daemon-reload failed" in capsys.readouterr().err


def test_enable_failure_refuses_and_points_at_the_journal(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    debian_host.fail_systemctl = {"enable"}
    assert main() == 1
    err = capsys.readouterr().err
    assert "systemctl enable --now msksd.service failed" in err
    assert "journalctl -u msksd names the cause" in err


class FakeEntry:
    """A pwd database row with the fields executing_user and
    in_group read."""

    def __init__(
        self, name: str, uid: int, pw_dir: str, gid: int = 1000
    ) -> None:
        self.pw_name = name
        self.pw_uid = uid
        self.pw_gid = gid
        self.pw_dir = pw_dir


class FakeGroup:
    def __init__(self, name: str) -> None:
        self.gr_name = name
        self.gr_gid = 138


def test_executing_user_prefers_sudo_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sudo lifted the tool to root; the account that typed the
    command is the one the service runs as. This one drives the
    real getpwnam seam."""
    monkeypatch.setenv("SUDO_USER", "alice")

    class AlicePwd:
        def getpwnam(self, name):
            return FakeEntry(name, 1001, "/home/alice", gid=1001)

        def getpwuid(self, uid):
            return FakeEntry("root", 0, "/root")

    patch_phase(monkeypatch, "pwd", AlicePwd())
    patch_phase(
        monkeypatch, "pwd_getpwuid", lambda uid: FakeEntry("root", 0, "/root")
    )
    assert hostsetup.executing_user() == ("alice", 1001, 1001, "/home/alice")


def test_executing_user_falls_back_when_sudo_user_left_no_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale SUDO_USER (the account was removed after the sudo
    started) degrades to the effective account, which adduser-era
    refusals never see: the lookup failure is a fallback, not a
    stop."""
    monkeypatch.setenv("SUDO_USER", "ghost")

    def missing(name):
        raise KeyError(name)

    patch_phase(monkeypatch, "pwd_getpwnam", missing)
    patch_phase(
        monkeypatch,
        "pwd_getpwuid",
        lambda uid: FakeEntry("root", 0, "/root", gid=0),
    )
    assert hostsetup.executing_user() == ("root", 0, 0, "/root")


def test_executing_user_reads_the_effective_account_without_sudo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A root shell that ran the tool directly (no sudo): root is
    the executing user, its own choice. This one drives the real
    pwd/grp seams (the lookup helpers are the suite's pin on
    them)."""
    monkeypatch.delenv("SUDO_USER", raising=False)

    class RootPwd:
        def getpwuid(self, uid):
            return FakeEntry("root", 0, "/root", gid=0)

        def getpwnam(self, name):
            raise KeyError(name)

    patch_phase(monkeypatch, "pwd", RootPwd())
    assert hostsetup.executing_user() == ("root", 0, 0, "/root")


def test_group_present_degrades_to_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An NSS failure answers no — the same degrade kvm_hint's
    probe took — and a carried group answers yes."""

    class FlakyGrp:
        def getgrnam(self, name):
            raise OSError("nss unavailable")

    patch_phase(monkeypatch, "grp", FlakyGrp())
    assert hostsetup.group_present("kvm") is False

    class CarryingGrp:
        def getgrnam(self, name):
            return FakeGroup(name)

    patch_phase(monkeypatch, "grp", CarryingGrp())
    assert hostsetup.group_present("kvm") is True


def test_account_failures_refuse_by_name(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """Each account command's failure is a named refusal that
    stops the run: useradd, groupadd, and the executing user's
    grant."""
    for dial, command, needle in (
        ("useradd_rc", "useradd", "useradd -r --home-dir"),
        ("groupadd_rc", "groupadd", "groupadd --system msks failed"),
        ("adduser_rc", "adduser", "adduser chrism msks failed"),
    ):
        setattr(debian_host, dial, 1)
        assert main() == 1
        assert needle in capsys.readouterr().err
        setattr(debian_host, dial, 0)


def test_the_account_phase_is_idempotent(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A re-run over an already-landed account, group, and grant
    runs no account command and the summary names each piece
    already present (#1080)."""
    assert main() == 0
    assert debian_host.ran("useradd") and debian_host.ran("groupadd")
    debian_host.commands.clear()
    patch_phase(monkeypatch, "user_present", lambda name: True)
    patch_phase(monkeypatch, "group_present", lambda name: True)

    def holds_own(user, name):
        return name in {"msks", "kvm"}

    patch_phase(monkeypatch, "in_group", holds_own)
    assert main() == 0
    assert debian_host.ran("useradd") == []
    assert debian_host.ran("groupadd") == []
    assert debian_host.ran("adduser") == []
    out = capsys.readouterr().out
    assert "already present" in out
    assert "the msks group already present" in out
    assert "chrism holds msks" in out


def test_service_restart_failure_refuses(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The restart a changed unit triggers is waited out (the
    daemon stops workspaces first) and its failure is named — a
    crash-looping unit must not print as started."""
    debian_host.writes[hostsetup.UNIT_PATH] = "ExecStart=/old\n"
    debian_host.fail_systemctl = {"restart"}
    assert main() == 1
    err = capsys.readouterr().err
    assert "systemctl restart msksd.service failed" in err
    assert "journalctl -u msksd" in err


def test_a_unit_read_error_is_a_named_refusal(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """Only a missing unit file reads as a first landing; anything
    else (a directory at the path, permissions) is a named
    refusal, never a traceback out of main."""

    def broken_unit_read(path):
        if path == hostsetup.UNIT_PATH:
            raise IsADirectoryError(path)
        return debian_host.read(path)

    patch_phase(monkeypatch, "read_file", broken_unit_read)
    assert main() == 1
    assert "landing the system unit failed" in capsys.readouterr().err


def landed_host(debian_host: Host, monkeypatch: pytest.MonkeyPatch) -> Host:
    """A host the install run finished on: every landed piece in
    the fake filesystem, the deployment's account, group, and
    grant present, and the kvm membership off the account (the
    install tests' own fresh-login shape)."""
    home = hostsetup.executing_user()[3]
    debian_host.files.update(
        {
            hostsetup.UNIT_PATH,
            hostsetup.SYSTEM_WANTS_PATH,
            SYSCTL_FILE,
            hostsetup.MODULES_FILE,
            hostsetup.CONFIG_FILE,
            WRAPPER,
            hostsetup.HELPER_PATH,
            hostsetup.CLOUD_HYPERVISOR_BIN,
        }
    )
    # The venv phase's landing (#1118), in the fake's own shape:
    # the shared tree the uninstall's rmtree mirror reads — the
    # fake records commands, and the venv mirror reads the real
    # tmp tree, so the landing is seeded here the same way the
    # uv arm seeds it.
    venv_bin = debian_host.venv_dir / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    (debian_host.venv_dir / "pyvenv.cfg").write_text("home = /python\n")
    for name in ("python", "msks", "msksd", "msks-term-popup"):
        (venv_bin / name).write_text("#!/bin/sh\n")
    debian_host.writes[f"{home}/.profile"] = (
        "export EDITOR=vi\n" + hostsetup.PROFILE_PATH_BLOCK
    )
    patch_phase(monkeypatch, "user_present", lambda name: True)
    patch_phase(
        monkeypatch, "group_present", lambda name: name in {"kvm", "msks"}
    )

    def holds(user, name):
        return name == "msks"

    patch_phase(monkeypatch, "in_group", holds)
    return debian_host


def test_uninstall_removes_every_piece(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """#604: the mirror takes down the service (stop, disable,
    both files, reload), the accounts it ran under (the grant,
    the msksd account, the msks group — /var/lib/msksd named as
    kept), the kernel and networking files, the wrapper, the VMM,
    the kvm membership, and the profile block — and the summary
    names the apt line for the packages that stay."""
    host = landed_host(debian_host, monkeypatch)
    patch_phase(monkeypatch, "in_group", lambda user, name: True)
    # The kept-state line's evidence: a rigged walk answers a
    # known tree, so the row pins the human word (#1118).
    patch_phase(monkeypatch, "tree_size", lambda path: 13_000_000_000)
    assert main(["--uninstall"]) == 0
    home = hostsetup.executing_user()[3]
    # The service teardown, in order: disable --now (waited out),
    # then — after both files leave — daemon-reload.
    assert systemctl_ran(host, "disable") == [
        ["systemctl", "disable", "--now", "msksd.service"]
    ]
    assert systemctl_ran(host, "daemon-reload") == [
        ["systemctl", "daemon-reload"]
    ]
    # The account mirror: the grant first, then the account, then
    # the group — before the sysctl reload and the kvm mirror.
    assert host.ran("deluser") == [
        ["deluser", "chrism", "msks"],
        ["deluser", "chrism", "kvm"],
    ]
    assert host.ran("userdel") == [["userdel", "msksd"]]
    assert host.ran("groupdel") == [["groupdel", "msks"]]
    assert host.ran("sysctl") == [["sysctl", "--system"]]
    # Every landed file, in the run's teardown order — the unit
    # and its enablement symlink, then the host pieces (the
    # owner-exec helper with the wrapper, #1261). The
    # daemon's config file is not among them (#1227): it stays.
    assert host.removals == [
        hostsetup.UNIT_PATH,
        hostsetup.SYSTEM_WANTS_PATH,
        SYSCTL_FILE,
        hostsetup.MODULES_FILE,
        WRAPPER,
        hostsetup.HELPER_PATH,
        hostsetup.CLOUD_HYPERVISOR_BIN,
    ]
    assert hostsetup.CONFIG_FILE in host.files
    # The profile keeps the operator's own lines, block gone.
    fresh = host.writes[f"{home}/.profile.msks-new"]
    assert fresh == "export EDITOR=vi\n"
    assert hostsetup.PROFILE_MARKER not in fresh
    out = capsys.readouterr().out
    assert (
        "service:    system unit msksd.service stopped, disabled, "
        "and removed" in out
    )
    assert (
        "account:    removed chrism from msks (adduser chrism msks "
        "restores it); the msksd account removed; the msks group "
        "removed" in out
    )
    assert (
        "state:      /var/lib/msksd stays (12.1 GiB): the VM "
        "overlays, images, and secrets survive the uninstall by "
        "design; remove it by hand when you want it gone (a "
        "reinstall that draws a new system uid repairs the "
        "ownership: chown -R msksd:msksd /var/lib/msksd)" in out
    )
    assert f"venv:       {hostsetup.VENV_ROOT} removed" in out
    assert "(the venv, the provisioned Python, uv)" in out
    assert f"wrapper:    {WRAPPER} removed" in out
    assert f"helper:     {hostsetup.HELPER_PATH} removed" in out
    assert f"VMM:        {hostsetup.CLOUD_HYPERVISOR_BIN} removed" in out
    assert "removed chrism from kvm (adduser chrism kvm restores it)" in out
    assert f"{hostsetup.MODULES_FILE} removed (loaded modules stay" in out
    assert (
        f"config:     {hostsetup.CONFIG_FILE} stays (the daemon's settings; "
        "remove it by hand when you want it gone)" in out
    )
    assert (
        f"{SYSCTL_FILE} removed (sysctl --system re-applied the rest — "
        "net.ipv4.ip_forward keeps its live value until the host reboots "
        "where no remaining file names it; sysctl -w "
        "net.ipv4.ip_forward=0 turns it off now)" in out
    )
    assert "login PATH:" in out and "operator's own lines only" in out
    assert (
        "apt-get remove --purge util-linux libcap2-bin iproute2 "
        "nftables conntrack kmod procps e2fsprogs qemu-utils "
        "genisoimage openssh-client rsync tmux ca-certificates "
        "virtiofsd libnetfilter-queue1 libnfnetlink0" in out
    )


def test_uninstall_without_anything_landed_is_all_lines(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The idempotent re-run: a host with none of the pieces (or a
    second --uninstall) is all summary lines, no commands, and
    each line names its piece absent — the tool never removes
    state it cannot see."""
    assert main(["--uninstall"]) == 0
    host = debian_host
    assert host.ran("systemctl") == []
    assert host.ran("deluser") == []
    assert host.ran("userdel") == []
    assert host.ran("groupdel") == []
    assert host.ran("sysctl") == []
    assert host.removals == []
    out = capsys.readouterr().out
    home = hostsetup.executing_user()[3]
    assert "no msksd.service — nothing to remove" in out
    assert "chrism holds no msks membership" in out
    assert "the msksd account is absent" in out
    assert "the msks group is absent" in out
    assert "/var/lib/msksd stays" in out
    assert f"{SYSCTL_FILE} already absent" in out
    assert f"{hostsetup.MODULES_FILE} already absent" in out
    assert f"config:     {hostsetup.CONFIG_FILE} already absent" in out
    assert f"{WRAPPER} already absent" in out
    assert f"helper:     {hostsetup.HELPER_PATH} already absent" in out
    assert f"{hostsetup.CLOUD_HYPERVISOR_BIN} already absent" in out
    assert "chrism is not a member of kvm" in out
    assert f"no msks block in {home}/.profile" in out


def test_uninstall_no_service_flag_skips_the_service(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """--no-service holds its install meaning on the way out: the
    unit is left alone, every other piece (the account mirror
    included) still leaves."""
    host = landed_host(debian_host, monkeypatch)
    assert main(["--uninstall", "--no-service"]) == 0
    assert host.ran("systemctl") == []
    assert hostsetup.UNIT_PATH in host.files
    assert host.ran("userdel") == [["userdel", "msksd"]]
    assert SYSCTL_FILE in host.removals
    assert "service:    skipped (--no-service)" in capsys.readouterr().out


def test_uninstall_service_skips_without_a_systemd_manager(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A container or another init: the manager probe answers no
    and the phase stands down, naming it — the unit file on disk
    stays, dead text either way, while the account mirror still
    leaves."""
    host = landed_host(debian_host, monkeypatch)
    patch_phase(monkeypatch, "SYSTEMD_MANAGER", "/no/such/manager")
    assert main(["--uninstall"]) == 0
    assert host.ran("systemctl") == []
    assert hostsetup.UNIT_PATH in host.files
    assert host.ran("userdel") == [["userdel", "msksd"]]
    assert "service:    skipped (no systemd manager" in (
        capsys.readouterr().out
    )


def test_uninstall_disable_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A service that will not stop is a named refusal naming the
    journal — and the run stops there: the pieces behind the
    service stay."""
    host = landed_host(debian_host, monkeypatch)
    host.fail_systemctl = {"disable"}
    assert main(["--uninstall"]) == 1
    err = capsys.readouterr().err
    assert "disable --now msksd.service failed" in err
    assert "journalctl -u msksd" in err
    assert host.removals == []
    assert SYSCTL_FILE in host.files


def test_uninstall_daemon_reload_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The manager that cannot forget the unit is a named refusal
    — the unit file is already gone, and the refusal names the
    step that failed."""
    host = landed_host(debian_host, monkeypatch)
    host.fail_systemctl = {"daemon-reload"}
    assert main(["--uninstall"]) == 1
    assert "daemon-reload failed" in capsys.readouterr().err
    assert hostsetup.UNIT_PATH in host.removals


def test_uninstall_account_failures_refuse_by_name(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """Each account-mirror command's failure is a named refusal:
    the grant's removal, the account's, and the group's."""
    host = landed_host(debian_host, monkeypatch)
    host.deluser_rc = 1
    assert main(["--uninstall"]) == 1
    assert "deluser chrism msks failed" in capsys.readouterr().err
    host.deluser_rc = 0
    host.userdel_rc = 1
    assert main(["--uninstall"]) == 1
    err = capsys.readouterr().err
    assert "userdel msksd failed" in err
    assert "stop the daemon first" in err
    host.userdel_rc = 0
    host.groupdel_rc = 1
    assert main(["--uninstall"]) == 1
    assert "groupdel msks failed" in capsys.readouterr().err


def test_uninstall_sysctl_reload_failure_is_a_warning(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The boot-time file leaves; a --system run that trips on
    some other file's keys is a warning naming the boot that
    applies them, not a refusal — the rest of sysctl.d is not
    this tool's."""
    host = landed_host(debian_host, monkeypatch)
    host.sysctl_rc = 1
    assert main(["--uninstall"]) == 0
    captured = capsys.readouterr()
    assert "WARNING sysctl --system failed" in captured.err
    assert "apply at the next boot" in captured.err
    assert (
        f"{SYSCTL_FILE} removed (sysctl --system re-applied the rest — "
        in captured.out
    )
    assert hostsetup.MODULES_FILE in host.removals


def test_uninstall_with_the_unit_gone_takes_the_symlink(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A unit file removed by hand still leaves the tool's
    enablement symlink — the teardown takes it by path, and the
    manager hears the reload so it forgets the unit; no stop
    call is involved (a unit file that is gone runs no daemon)."""
    host = landed_host(debian_host, monkeypatch)
    host.files.discard(hostsetup.UNIT_PATH)
    assert main(["--uninstall"]) == 0
    assert systemctl_ran(host, "daemon-reload") == [
        ["systemctl", "daemon-reload"]
    ]
    assert systemctl_ran(host, "disable") == []
    assert hostsetup.SYSTEM_WANTS_PATH in host.removals
    out = capsys.readouterr().out
    assert "unit file was already gone; its enablement symlink is removed" in (
        out
    )


def test_uninstall_kvm_deluser_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A kvm membership the group database will not give up is a
    named refusal, adduser's own failure text included."""
    host = landed_host(debian_host, monkeypatch)

    def kvm_only(user, name):
        return name == "kvm"

    patch_phase(monkeypatch, "in_group", kvm_only)
    host.deluser_rc = 1
    assert main(["--uninstall"]) == 1
    assert "deluser chrism kvm failed" in capsys.readouterr().err


def test_uninstall_remove_failure_refuses(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A file the tool cannot remove is a named refusal; the run
    stops there (the first-refusal rule the install run carries)."""
    host = landed_host(debian_host, monkeypatch)
    host.fail_remove = {WRAPPER}
    assert main(["--uninstall"]) == 1
    assert f"cannot remove {WRAPPER}" in capsys.readouterr().err
    assert hostsetup.CLOUD_HYPERVISOR_BIN in host.files


def test_uninstall_keeps_the_operator_config_file(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """#1227 review: the tool cannot tell its own template from an
    operator's file, so --uninstall leaves /etc/msks/msksd.yaml as
    it found it, and the summary says so."""
    host = landed_host(debian_host, monkeypatch)
    host.writes[hostsetup.CONFIG_FILE] = "port: 9999\n"
    assert main(["--uninstall"]) == 0
    assert hostsetup.CONFIG_FILE in host.files
    assert host.writes[hostsetup.CONFIG_FILE] == "port: 9999\n"
    assert hostsetup.CONFIG_FILE not in host.removals
    assert f"config:     {hostsetup.CONFIG_FILE} stays" in (
        capsys.readouterr().out
    )


def test_config_file_present_is_kept(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """#1227: a config file already at the daemon's default path is
    the operator's edits. The run leaves its content alone and the
    summary says so."""
    debian_host.files.add(hostsetup.CONFIG_FILE)
    debian_host.writes[hostsetup.CONFIG_FILE] = "port: 9999\n"
    assert main() == 0
    assert debian_host.writes[hostsetup.CONFIG_FILE] == "port: 9999\n"
    assert f"config:     {hostsetup.CONFIG_FILE} present (kept)" in (
        capsys.readouterr().out
    )


def test_uninstall_kvm_group_absent_names_it(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A host with no kvm group has no membership to remove — the
    line says so and deluser never runs."""
    patch_phase(monkeypatch, "group_present", lambda name: False)
    assert main(["--uninstall"]) == 0
    assert debian_host.ran("deluser") == []
    assert "the kvm group is absent (nothing was removed)" in (
        capsys.readouterr().out
    )


def test_uninstall_edited_profile_block_stays(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A block the operator edited inside stays put with the
    by-hand fix named — the tool never rewrites a profile it
    cannot recognize."""
    host = landed_host(debian_host, monkeypatch)
    home = hostsetup.executing_user()[3]
    edited = hostsetup.PROFILE_MARKER + "\n# hand-edited\n"
    host.writes[f"{home}/.profile"] = edited
    assert main(["--uninstall"]) == 0
    assert host.writes[f"{home}/.profile"] == edited
    out = capsys.readouterr().out
    assert "edited by hand — remove it yourself" in out


def test_uninstall_names_only_the_present_packages(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The apt line names the packages whose probes answer present
    — a tool the host lost (or a soname the cache lost) keeps its
    package off the line."""
    host = landed_host(debian_host, monkeypatch)
    real_which = hostsetup.which

    def lacking(tool):
        return None if tool in ("tmux", "ssh") else real_which(tool)

    patch_phase(monkeypatch, "which", lacking)
    host.ldconfig_answer = ""
    assert main(["--uninstall"]) == 0
    line = [
        text
        for text in capsys.readouterr().out.splitlines()
        if "apt-get remove" in text
    ][0]
    assert " conntrack" in line
    assert " tmux" not in line
    assert "openssh-client" not in line
    assert "libnetfilter-queue1" not in line


def test_uninstall_with_no_packages_present_names_none(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A host whose probes all miss (the packages already gone by
    hand) gets the none-present line, not an empty apt command."""
    patch_phase(monkeypatch, "which", lambda tool: None)
    debian_host.ldconfig_answer = ""
    assert main(["--uninstall"]) == 0
    out = capsys.readouterr().out
    assert "none of the msks dependency packages are present" in out
    assert "apt-get remove" not in out


def test_the_remove_seams_touch_the_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """file_exists/remove_file run for real against the tree (the
    write_file/read_file seams' test): present removes and answers
    True, absent answers False, an unlink that fails is a named
    refusal. A dangling symlink counts as present and unlinks the
    link itself; a file that vanishes between the probe and the
    unlink is the idempotent False, not a refusal."""
    target = tmp_path / "landed"
    target.write_text("piece\n")
    assert hostsetup.file_exists(str(target)) is True
    assert hostsetup.remove_file(str(target)) is True
    assert not target.exists()
    assert hostsetup.remove_file(str(target)) is False
    blocker = tmp_path / "blocker"
    blocker.mkdir()
    with pytest.raises(hostsetup.HostSetupError) as raised:
        hostsetup.remove_file(str(blocker))
    assert "cannot remove" in str(raised.value)
    # A dangling symlink: present, and the unlink takes the link
    # alone.
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "gone")
    assert hostsetup.file_exists(str(link)) is True
    assert hostsetup.remove_file(str(link)) is True
    assert not link.is_symlink()
    # The probe/unlink race: the probe answers yes, the unlink
    # finds nothing, and the answer is the idempotent False.
    patch_phase(monkeypatch, "file_exists", lambda path: True)
    assert hostsetup.remove_file(str(tmp_path / "never-there")) is False


def test_uninstall_removes_a_profile_that_held_only_the_block(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A ~/.profile the tool itself created (nothing but the
    block in it) goes whole instead of leaving an empty file
    behind."""
    host = landed_host(debian_host, monkeypatch)
    home = hostsetup.executing_user()[3]
    profile = f"{home}/.profile"
    host.writes[profile] = hostsetup.PROFILE_PATH_BLOCK
    host.files.add(profile)
    assert main(["--uninstall"]) == 0
    assert profile in host.removals
    assert "held only the block (removed)" in capsys.readouterr().out


def test_install_uninstall_install_round_trip(
    debian_host: Host,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#604's round-trip criterion: a plain setup run brings the
    host back to a working setup after an uninstall. The fake's
    replace seam moves the partial for real, so the profile the
    first install creates rides the whole cycle. The wrapper
    (landed through the install command, not the write seam),
    the VMM (which answers present, so nothing downloads), and
    the kvm membership (pinned absent) stay outside the fake's
    file cycle — their landing and teardown are pinned by their
    own tests."""
    host = debian_host

    def moving_replace(source, target):
        host.writes[str(target)] = host.writes.pop(str(source), "")
        host.files.discard(str(source))
        host.files.add(str(target))

    patch_phase(monkeypatch, "replace_file", moving_replace)
    home = hostsetup.executing_user()[3]
    pieces = {
        SYSCTL_FILE,
        hostsetup.MODULES_FILE,
        hostsetup.UNIT_PATH,
        f"{home}/.profile",
    }

    assert main() == 0
    assert pieces <= host.files
    assert hostsetup.PROFILE_MARKER in host.writes[f"{home}/.profile"]

    assert main(["--uninstall"]) == 0
    assert not (pieces & host.files)
    assert f"{home}/.profile" in host.removals

    assert main() == 0
    assert pieces <= host.files
    assert hostsetup.PROFILE_MARKER in host.writes[f"{home}/.profile"]


def test_uninstall_sweeps_the_part_sibling(
    debian_host: Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The `.part` a killed download leaves goes with the binary —
    best-effort (_silent_unlink, the install refusal paths' own
    pattern), so residue never refuses the phase. The fixture
    parks CLOUD_HYPERVISOR_BIN under tmp_path, so the sweep runs
    against the suite's own tree, never the host's /usr/local/bin."""
    partial = Path(hostsetup.CLOUD_HYPERVISOR_BIN + ".part")
    partial.write_text("half a download\n")
    host = landed_host(debian_host, monkeypatch)
    assert main(["--uninstall"]) == 0
    assert not partial.exists()
    assert hostsetup.CLOUD_HYPERVISOR_BIN in host.removals


def test_the_client_link_lands_idempotently(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """#719, #755: the run links the client's console scripts into
    /usr/local/bin — ``msks`` and ``msks-term-popup`` beside it —
    fresh, then already-linked on the re-run, and the summary
    carries the line."""
    assert main() == 0
    link = Path(hostsetup.CLIENT_LINK)
    popup = Path(hostsetup.POPUP_LINK)
    # #1118: the links point into the shared venv's bin — the
    # same tree the venv phase landed, what a second user's
    # `msks` runs through.
    venv_bin = Path(hostsetup.VENV_BIN)
    assert link.is_symlink()
    assert link.resolve() == venv_bin / "msks"
    assert popup.is_symlink()
    assert popup.resolve() == venv_bin / "msks-term-popup"
    out = capsys.readouterr().out
    assert "client:    " in out and "-> " in out
    assert main() == 0
    assert capsys.readouterr().out.count("already linked") == 2
    # The uninstall mirror removes both, and a second sweep names
    # their absence.
    assert main(["--uninstall"]) == 0
    assert not link.exists() and not popup.exists()
    assert capsys.readouterr().out.count("removed (pointed at") == 2
    assert main(["--uninstall"]) == 0
    out = capsys.readouterr().out
    assert f"{hostsetup.CLIENT_LINK} already absent" in out
    assert f"{hostsetup.POPUP_LINK} already absent" in out


def test_the_client_link_repoints_a_dangling_link(
    debian_host: Host,
) -> None:
    """A link whose target vanished is stale by definition: the
    re-run re-points it instead of refusing (the venv moved; the
    name should follow)."""
    link = Path(hostsetup.CLIENT_LINK)
    link.symlink_to("/no/such/venv/bin/msks")
    popup = Path(hostsetup.POPUP_LINK)
    popup.symlink_to("/no/such/venv/bin/msks-term-popup")
    assert main() == 0
    assert link.resolve() == Path(hostsetup.VENV_BIN) / "msks"
    assert popup.resolve() == Path(hostsetup.VENV_BIN) / "msks-term-popup"


def test_a_foreign_thing_at_the_link_path_refuses(
    debian_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """A live link to another target and a regular file at the
    path both refuse by name — the run never clobbers what it
    did not land."""
    link = Path(hostsetup.CLIENT_LINK)
    other = link.parent / "my-own-msks"
    other.write_text("#!/bin/sh\n")
    link.symlink_to(other)
    assert main() == 1
    assert "is a link to" in capsys.readouterr().err
    link.unlink()
    link.write_text("an operator's script\n")
    assert main() == 1
    assert "already exists and is not this tool's link" in (
        capsys.readouterr().err
    )
    # The uninstall mirror leaves the operator's file alone.
    assert main(["--uninstall"]) == 0
    assert link.read_text() == "an operator's script\n"
    assert "left as-is" in capsys.readouterr().out


def test_no_client_sibling_stands_the_phase_down(
    monkeypatch: pytest.MonkeyPatch,
    debian_host: Host,
    capsys: pytest.CaptureFixture,
) -> None:
    """A deployment whose bin dir ships no client beside the tool
    skips each command's phase with the note — the service
    phase's invoked_as reasoning, the client's shape."""
    patch_phase(monkeypatch, "bin_sibling", lambda name: None)
    assert main() == 0
    out = capsys.readouterr().out
    assert "no msks beside the tool" in out
    assert "no msks-term-popup beside the tool" in out


def test_a_missing_popup_sibling_skips_alone(
    monkeypatch: pytest.MonkeyPatch,
    debian_host: Host,
    capsys: pytest.CaptureFixture,
) -> None:
    """#755: the two commands claim independently — a venv that
    ships ``msks`` without ``msks-term-popup`` (a deleted
    sibling) lands the one link and stands the other down with
    its note, and the re-run keeps the same state."""
    real = hostsetup.bin_sibling

    def only_msks(name: str):
        return real(name) if name == "msks" else None

    patch_phase(monkeypatch, "bin_sibling", only_msks)
    assert main() == 0
    assert Path(hostsetup.CLIENT_LINK).is_symlink()
    assert not Path(hostsetup.POPUP_LINK).exists()
    out = capsys.readouterr().out
    assert "-> " in out  # the one claim
    assert "no msks-term-popup beside the tool" in out
    assert main() == 0
    assert (
        capsys.readouterr().out.count("already linked") == 1
    )  # the re-run keeps the landed link


def test_an_unstatable_link_reads_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A link whose target cannot be stat'd is not provably
    stale — it reads live, so the re-point refuses instead of
    taking the name (#719 review)."""
    link = tmp_path / "msks"
    link.symlink_to(tmp_path / "elsewhere")

    def denied(self) -> None:
        raise PermissionError("no stat for you")

    monkeypatch.setattr(hostsetup.Path, "stat", denied)
    assert hostsetup.link_is_live(link) is True
