"""The .deb's maintainer-script half (#1513): postinst.py over
the shared hostsetup machinery. The rig is the Debian suite's
own (test_hostsetup.Host); the fixture trims it to the dynamic
phases the package owns — no venv, no wrapper, no client links
— and adds the two seams the helper's privilege grant reads
(the chmod recorder beside the chown's, and the relocated
dpkg-owned helper path)."""

from pathlib import Path

import msks.server.hostsetup as hostsetup
import pytest
from msks.server.hostsetup.run import deb_main as main
from test_hostsetup import Host, patch_helper_proofs, patch_phase


@pytest.fixture()
def deb_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    host = Host()
    release = tmp_path / "os-release"
    release.write_text('ID="debian"\nVERSION_ID="13"\n')
    monkeypatch.setattr(
        hostsetup.sys, "argv", ["/opt/msks/venv/bin/msks-deb-postinst"]
    )
    manager = tmp_path / "systemd"
    manager.mkdir()
    patch_phase(monkeypatch, "SYSTEMD_MANAGER", str(manager))
    # A fresh host: the kvm group came with the KVM stack; the
    # deployment's own account and group have not landed.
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
    # chown and chmod are root-only; the seams record the grants
    # instead — the helper's privilege readback goes through the
    # stat seam below.
    chowns: list[tuple[str, int, int]] = []
    chmods: list[tuple[str, int]] = []
    patch_phase(
        monkeypatch,
        "chown_path",
        lambda path, uid, gid: chowns.append((str(path), uid, gid)),
    )
    patch_phase(
        monkeypatch,
        "chmod_path",
        lambda path, mode: chmods.append((str(path), mode)),
    )
    host.chowns = chowns
    host.chmods = chmods
    patch_phase(monkeypatch, "sh", host.sh)
    patch_phase(monkeypatch, "write_file", host.write)
    patch_phase(monkeypatch, "read_file", host.read)
    patch_phase(monkeypatch, "file_exists", lambda p: p in host.files)
    patch_phase(monkeypatch, "remove_file", host.remove_file)
    # The proofs' seams (#1261's shape, reused over the deb's own
    # helper path) and the paths they read.
    patch_helper_proofs(monkeypatch, tmp_path, host)
    helper = tmp_path / "libexec-deb" / "msks" / "virtiofsd-as"
    patch_phase(monkeypatch, "PKG_HELPER_PATH", str(helper))
    patch_phase(monkeypatch, "OS_RELEASE", str(release))
    monkeypatch.setattr(hostsetup.os, "geteuid", lambda: 0)
    patch_phase(monkeypatch, "which", lambda tool: f"/usr/bin/{tool}")
    yield host


def test_configure_lands_every_dynamic_piece(
    deb_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """postinst's configure verb, in the wrapper's own phase
    order: the accounts (the executing user's grant included —
    SUDO_USER under sudo apt, root in a root shell), the kernel
    settings, the helper's privilege, the config template, and
    the unit's enablement."""
    assert main(["configure"]) == 0
    # The account phase (#1080), in the wrapper's order.
    assert deb_host.ran("useradd") == [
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
    assert deb_host.ran("groupadd") == [["groupadd", "--system", "msks"]]
    assert deb_host.ran("adduser") == [["adduser", "chrism", "msks"]]
    # The kernel settings, as the wrapper lands them.
    assert deb_host.ran("sysctl") == [
        ["sysctl", "--load", hostsetup.SYSCTL_FILE]
    ]
    assert hostsetup.SYSCTL_FILE in deb_host.writes
    assert hostsetup.MODULES_FILE in deb_host.writes
    # The helper's privilege: chown root:msksd, chmod 4750, over
    # the dpkg-owned path.
    assert deb_host.chowns == [(hostsetup.PKG_HELPER_PATH, 0, 138)]
    assert deb_host.chmods == [(hostsetup.PKG_HELPER_PATH, 0o4750)]
    # The config template.
    assert hostsetup.CONFIG_FILE in deb_host.writes
    # The enablement: reload, then enable --now.
    systemctl = deb_host.ran("systemctl")
    assert systemctl == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "--now", "msksd.service"],
    ]
    assert "system unit msksd.service" in capsys.readouterr().out


def test_configure_is_idempotent_on_rerun(
    deb_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A reconfigure re-runs safely (#1512's contract): the
    account phase probes before it creates, the writes land the
    same bytes, and enable --now over a running service is a
    no-op the manager answers green."""
    assert main(["configure"]) == 0
    capsys.readouterr()
    # The second run's host: the first run's accounts and grant
    # landed, so the probes the phases gate on answer present.
    patch_phase(monkeypatch, "user_present", lambda name: True)
    patch_phase(monkeypatch, "group_present", lambda name: True)
    patch_phase(monkeypatch, "in_group", lambda user, name: True)
    assert main(["configure"]) == 0
    assert deb_host.ran("useradd") == [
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
    # One grant, not two.
    assert deb_host.ran("adduser") == [["adduser", "chrism", "msks"]]
    assert deb_host.chowns == [
        (hostsetup.PKG_HELPER_PATH, 0, 138),
        (hostsetup.PKG_HELPER_PATH, 0, 138),
    ]
    out = capsys.readouterr().out
    assert "already present" in out


def test_configure_without_a_manager_stands_down(
    deb_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A container install (no systemd manager) still lands every
    host piece; the enablement stands down naming the unit's
    path — the #1514 legs' shape."""
    patch_phase(monkeypatch, "SYSTEMD_MANAGER", "/run/systemd/not-there")
    assert main(["configure"]) == 0
    assert deb_host.ran("systemctl") == []
    assert hostsetup.SYSCTL_FILE in deb_host.writes
    assert (
        "skipped (no systemd manager on this host" in capsys.readouterr().out
    )


def test_configure_without_the_kvm_group_names_the_remedy(
    deb_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The kvm group the unit's SupplementaryGroups names is the
    one piece dpkg cannot guarantee; the enablement stands down
    naming dpkg-reconfigure, the wrapper's own stand-down
    shape."""
    patch_phase(monkeypatch, "group_present", lambda name: False)
    assert main(["configure"]) == 0
    assert deb_host.ran("systemctl") == []
    out = capsys.readouterr().out
    assert "the kvm group is absent" in out
    assert "reconfigure the msks package" in out


def test_configure_refuses_without_root(
    deb_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The wrapper's own first refusal: every side effect waits
    on root — dpkg holds it, a hand-run does not."""
    monkeypatch.setattr(hostsetup.os, "geteuid", lambda: 1000)
    assert main(["configure"]) == 1
    assert "run me as root" in capsys.readouterr().err
    assert deb_host.commands == []


def test_the_helper_grant_refuses_a_missing_group(
    deb_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The msksd group the 4750 install execs by: a host without
    one refuses by name with the groupadd remedy, before any
    privilege lands."""
    patch_phase(monkeypatch, "group_gid", lambda name: None)
    assert main(["configure"]) == 1
    err = capsys.readouterr().err
    assert "the msksd group is absent" in err
    assert "groupadd -r msksd" in err
    assert deb_host.chowns == []


def test_the_helper_grant_refuses_a_foreign_owner(
    deb_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The readback's owner half: a filesystem that drops the
    chown leaves a lane that cannot run, and the configure
    refuses naming root:msksd."""
    deb_host.helper_uid = 1000
    assert main(["configure"]) == 1
    assert "did not land root:msksd" in capsys.readouterr().err


def test_the_helper_grant_refuses_a_missing_mode(
    deb_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """The readback's mode half: the setuid bit is the lane, and
    a filesystem that drops it refuses by name."""
    deb_host.helper_mode = 0o100750
    assert main(["configure"]) == 1
    err = capsys.readouterr().err
    assert "not 4750" in err
    assert "the setuid bit is the lane" in err


def test_the_stop_verb_waits_out_the_stop(
    deb_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """prerm's upgrade verb: a plain stop, waited out over the
    unit's own stop allowance — the enablement stays, so the
    postinst that follows the unpack starts the new payload."""
    assert main(["stop"]) == 0
    assert deb_host.ran("systemctl") == [
        ["systemctl", "stop", "msksd.service"]
    ]
    assert deb_host.timeout_of("systemctl") == 240.0
    assert "stopped msksd.service" in capsys.readouterr().out


def test_the_stop_verb_failing_names_the_journal(
    deb_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """A stop that fails holds the removal (the wrapper's own
    rule: a wedged daemon never leaves silently), naming the
    journal that holds the cause."""
    deb_host.fail_systemctl = {"stop"}
    assert main(["stop"]) == 1
    assert "journalctl -u msksd" in capsys.readouterr().err


def test_the_disable_verb_stops_and_disables(
    deb_host: Host, capsys: pytest.CaptureFixture
) -> None:
    """prerm's remove verb: the wrapper's own teardown call —
    disable and stop, waited out — so the enablement symlink
    leaves with the unit file dpkg removes right after."""
    assert main(["disable"]) == 0
    assert deb_host.ran("systemctl") == [
        ["systemctl", "disable", "--now", "msksd.service"]
    ]
    assert "stopped and disabled msksd.service" in capsys.readouterr().out


def test_the_stop_and_disable_verbs_skip_without_a_manager(
    deb_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A host with no manager has nothing to stop: both prerm
    verbs stand down green, so a container removal never
    fails."""
    patch_phase(monkeypatch, "SYSTEMD_MANAGER", "/run/systemd/not-there")
    assert main(["stop"]) == 0
    assert main(["disable"]) == 0
    assert deb_host.ran("systemctl") == []


def test_the_helper_grant_names_a_missing_file(
    deb_host: Host,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The grant's own refusal when the file the package laid
    down cannot be read back: a broken install names the helper
    it is missing, not a raw traceback."""

    def broken(path):
        raise OSError("no such file")

    patch_phase(monkeypatch, "file_stat", broken)
    assert main(["configure"]) == 1
    assert "cannot grant the setuid shape" in capsys.readouterr().err


def test_chmod_path_runs_the_real_chmod(tmp_path: Path) -> None:
    """The seam behind the recorder (#1513): os.chmod exercises
    the body the suite otherwise patches away — chown_path's own
    test shape."""
    target = tmp_path / "shaped"
    target.write_text("x")
    hostsetup.chmod_path(str(target), 0o750)
    assert target.stat().st_mode & 0o7777 == 0o750


def test_a_bad_verb_refuses() -> None:
    """The shell wrappers pass dpkg's own vocabulary; anything
    else is a usage error argparse answers itself."""
    with pytest.raises(SystemExit) as caught:
        main(["explode"])
    assert caught.value.code == 2
