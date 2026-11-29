"""msks-setup-fedora-host (#635): the Fedora profile over the
shared hostsetup machinery. The rig is the Debian suite's own
(test_hostsetup.Host); the fixture swaps the os-release, the
entry, and the two group commands the Fedora profile execs."""

from pathlib import Path

import msks.server.hostsetup as hostsetup
import pytest
from msks.server.hostsetup import CAPS, WRAPPER
from msks.server.hostsetup_fedora import FEDORA_PROFILE, main
from test_hostsetup import (
    Host,
    patch_helper_paths,
    patch_helper_proofs,
    patch_phase,
    patch_venv_paths,
)


class FedoraHost(Host):
    """The fake Fedora host: usermod and gpasswd answer where the
    Debian rig taught adduser and deluser."""

    def __init__(self) -> None:
        super().__init__()
        self.usermod_rc = 0
        self.gpasswd_rc = 0

    def sh(self, cmd, timeout=10.0, env=None):
        head = cmd[0]
        if head == "usermod":
            if self.usermod_rc != 0:
                return self.usermod_rc, "", "usermod: refused\n"
        if head == "gpasswd":
            if self.gpasswd_rc != 0:
                return self.gpasswd_rc, "", "gpasswd: refused\n"
        return super().sh(cmd, timeout=timeout, env=env)


@pytest.fixture()
def fedora_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    host = FedoraHost()
    release = tmp_path / "os-release"
    release.write_text('ID="fedora"\n')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "msksd").write_text("#!/bin/sh\n")
    monkeypatch.setattr(
        hostsetup.sys, "argv", [str(bin_dir / "msks-setup-fedora-host")]
    )
    manager = tmp_path / "systemd"
    manager.mkdir()
    patch_phase(monkeypatch, "SYSTEMD_MANAGER", str(manager))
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
    patch_phase(
        monkeypatch,
        "chown_path",
        lambda path, uid, gid: None,
    )
    patch_phase(monkeypatch, "sh", host.sh)
    patch_phase(monkeypatch, "write_file", host.write)
    patch_phase(monkeypatch, "read_file", host.read)
    patch_phase(monkeypatch, "file_exists", lambda p: p in host.files)
    patch_phase(monkeypatch, "remove_file", host.remove_file)
    patch_phase(monkeypatch, "replace_file", lambda source, target: None)
    patch_phase(
        monkeypatch, "CLOUD_HYPERVISOR_BIN", str(tmp_path / "cloud-hypervisor")
    )
    # The client links' paths (#719, #755): under tmp_path, as
    # the Debian rig patches them — this fixture's bin dir ships
    # no client sibling, but a future fixture that adds one must
    # never write the host's real /usr/local/bin.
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
    patch_venv_paths(monkeypatch, tmp_path, host)
    # The helper phase's paths and proofs (#1261), as the Debian
    # rig patches them: under tmp_path, so the phase's directory
    # creation and real reads never write the host's /usr/local
    # or /etc.
    patch_helper_paths(monkeypatch, tmp_path)
    patch_helper_proofs(monkeypatch, tmp_path, host)
    patch_phase(monkeypatch, "OS_RELEASE", str(release))
    monkeypatch.setattr(hostsetup.os, "geteuid", lambda: 0)
    patch_phase(monkeypatch, "which", lambda tool: f"/usr/bin/{tool}")
    yield host


def test_non_root_refuses_before_anything(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(hostsetup.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        hostsetup.sys,
        "argv",
        ["/opt/msks/bin/msks-setup-fedora-host"],
    )
    assert main() == 1
    assert "run me as root (sudo /opt/msks/bin/msks-setup-fedora-host)" in (
        capsys.readouterr().err
    )


def test_non_fedora_host_refuses_by_name(
    fedora_host: FedoraHost, capsys: pytest.CaptureFixture
) -> None:
    Path(hostsetup.OS_RELEASE).write_text("ID=debian\n")
    assert main() == 1
    assert "targets Fedora hosts (os-release says 'debian')" in (
        capsys.readouterr().err
    )
    assert fedora_host.commands == []


def test_the_asahi_remix_id_passes_the_gate(
    fedora_host: FedoraHost, capsys: pytest.CaptureFixture
) -> None:
    """The Asahi spin carries its own os-release ID
    (fedora-asahi-remix, ID_LIKE=fedora): the gate accepts it
    and the run lands every piece (#635)."""
    Path(hostsetup.OS_RELEASE).write_text(
        'ID="fedora-asahi-remix"\nID_LIKE=fedora\n'
    )
    assert main() == 0
    assert fedora_host.ran("dnf") == []
    assert "msks-setup-fedora-host: done —" in capsys.readouterr().out


def test_happy_path_lands_every_piece(
    fedora_host: FedoraHost, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    assert main() == 0
    # Every tool answered present: dnf never ran.
    assert fedora_host.ran("dnf") == []
    # The wrapper: the same setpriv copy, caps, proof as Debian.
    assert fedora_host.ran("setcap") == [["setcap", f"{CAPS}+ep", WRAPPER]]
    # The account phase's grant and the kvm membership run
    # through usermod, Fedora's group verb.
    assert fedora_host.ran("usermod") == [
        ["usermod", "-a", "-G", "msks", "chrism"],
        ["usermod", "-a", "-G", "kvm", "chrism"],
    ]
    # The landed files name the Fedora tool.
    assert fedora_host.writes[hostsetup.MODULES_FILE].startswith(
        "# msksd egress prerequisites (msks-setup-fedora-host):"
    )
    # The daemon's config file (#1227) is the same commented
    # template on every profile.
    assert "# msksd configuration" in fedora_host.writes[hostsetup.CONFIG_FILE]
    unit = fedora_host.writes[hostsetup.UNIT_PATH]
    assert unit.startswith(
        "# Generated by msks-setup-fedora-host (#635): re-run"
    )
    # The rig's replace_file is a no-op, so the profile write
    # lands at the atomic-partial path the real rename would move.
    profile = home_path(tmp_path) / ".profile.msks-new"
    profile_block = fedora_host.writes[str(profile)]
    assert FEDORA_PROFILE.profile_marker in profile_block
    out = capsys.readouterr().out
    assert "msks-setup-fedora-host: done —" in out
    assert f"config:     {hostsetup.CONFIG_FILE} written" in out
    assert "consent:    interactive egress consent available" in out
    assert "dev-daemon use: DEV_CAPS=/usr/local/bin/msks-caps msks-dev" in out
    # The helper phase (#1261) is the same shared machinery over
    # the Fedora profile: the summary's line names the install.
    assert (
        f"helper:     {hostsetup.HELPER_PATH} (setuid, root:msksd 4750, "
        f"execs {fedora_host.helper_target})" in out
    )


def home_path(tmp_path: Path) -> Path:
    return tmp_path / "home" / "chrism"


def test_missing_tools_install_via_dnf(
    fedora_host: FedoraHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_which = hostsetup.which

    def lacking(tool):
        return None if tool == "conntrack" else real_which(tool)

    patch_phase(monkeypatch, "which", lacking)
    assert main() == 0
    # dnf refreshes metadata as part of install: one command.
    assert fedora_host.ran("dnf") == [
        ["dnf", "install", "-y", "conntrack-tools"]
    ]


def test_the_ca_probe_names_fedora_command(
    fedora_host: FedoraHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Debian probes update-ca-certificates; the Fedora map
    probes update-ca-trust — the absence lands the same
    ca-certificates package."""
    real_which = hostsetup.which

    def lacking(tool):
        return None if tool == "update-ca-trust" else real_which(tool)

    patch_phase(monkeypatch, "which", lacking)
    assert "update-ca-certificates" not in FEDORA_PROFILE.tool_packages
    assert main() == 0
    assert fedora_host.ran("dnf") == [
        ["dnf", "install", "-y", "ca-certificates"]
    ]


def test_absent_sonames_install_their_packages(
    fedora_host: FedoraHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = fedora_host
    host.ldconfig_answer = ""
    patch_phase(monkeypatch, "sh", host.sh)
    assert main() == 0
    assert host.ran("dnf") == [
        [
            "dnf",
            "install",
            "-y",
            "libnetfilter_queue",
            "libnfnetlink",
        ]
    ]


def test_kernel_hint_names_the_asahi_flavour() -> None:
    from msks.server.hostsetup_fedora import fedora_kernel_package

    assert fedora_kernel_package("x86_64", "6.18.0-63.fc44.x86_64") == "kernel"
    assert (
        fedora_kernel_package("aarch64", "7.1.6-400.asahi.fc44.aarch64+16k")
        == "kernel-16k"
    )
    assert (
        fedora_kernel_package("aarch64", "6.18.0-63.fc44.aarch64") == "kernel"
    )


def test_argparse_names_the_fedora_tool(
    capsys: pytest.CaptureFixture,
) -> None:
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert "usage: msks-setup-fedora-host" in out
    assert "Prepare a Fedora deployment host for msksd" in out


def test_uninstall_round_trips_every_piece(
    fedora_host: FedoraHost,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    assert main() == 0
    # The install's `install` command landed the wrapper — the
    # rig records commands, not their effects, so the file the
    # uninstall's probe reads is seeded here, with the landed
    # deployment's account state.
    fedora_host.files.add(WRAPPER)
    patch_phase(monkeypatch, "user_present", lambda name: True)
    patch_phase(
        monkeypatch, "group_present", lambda name: name in {"kvm", "msks"}
    )

    def holds(user, name):
        return name in {"msks", "kvm"}

    patch_phase(monkeypatch, "in_group", holds)
    assert main(["--uninstall"]) == 0
    host = fedora_host
    # The account mirror's grant removal runs through gpasswd,
    # Fedora's removal verb.
    assert host.ran("gpasswd") == [
        ["gpasswd", "-d", "chrism", "msks"],
        ["gpasswd", "-d", "chrism", "kvm"],
    ]
    out = capsys.readouterr().out
    assert "msks-setup-fedora-host: done —" in out
    assert "dnf remove " in out
    assert "conntrack-tools" in out
    # Every landed file left: the wrapper, both kernel files, the
    # unit, its wants symlink, and the profile block's file. The
    # daemon's config file stays (#1227).
    for path in (
        WRAPPER,
        hostsetup.SYSCTL_FILE,
        hostsetup.MODULES_FILE,
        hostsetup.UNIT_PATH,
    ):
        assert path in host.removals
    assert hostsetup.CONFIG_FILE in host.files
    assert hostsetup.CONFIG_FILE not in host.removals
