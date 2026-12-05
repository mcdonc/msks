"""``msksd doctor`` (#464): report logic, probes, hints, dispatch."""

import argparse
import importlib
import os
import pathlib
import subprocess
from types import SimpleNamespace

import msks.server.doctor as doctor_mod
import msks.server.hostsetup as hostsetup_mod
import msks.server.main as main_mod
import pytest
from msks.server.doctor import (
    NESTED_OFF,
    NESTED_ON,
    NESTED_UNKNOWN,
    CheckResult,
    DoctorReport,
    UnitEnvironment,
    active_unit_environment,
    adopted_environment,
    apk_qemu_system_package,
    append_failure_block,
    append_result,
    apple_silicon_kvm_result,
    check_binary,
    check_library,
    check_ssh,
    check_tmux,
    cloud_hypervisor_hint,
    config_argument,
    daemon_env_result,
    detect_package_manager,
    doctor_config_path,
    doctor_main,
    environment_value,
    exec_start_argv,
    format_report,
    group_add_hint,
    host_nested_support,
    install_hint,
    kvm_access_result,
    library_probe_result,
    msks_group_result,
    msks_unit_result,
    nested_result,
    parse_tmux_version,
    probe_env,
    result_marker,
    run,
    run_doctor,
    settings_for_doctor,
    shared_socket_result,
    show_lines,
)
from msks.server.hostsetup import cloud_hypervisor_assets
from msks.settings import Settings, VmmSettings
from msks.spec.version import __version__


def patch_phase(
    monkeypatch: pytest.MonkeyPatch, name: str, value: object
) -> None:
    """Patch *name* on every doctor submodule that carries it.

    The split package binds each probe and check in the submodule
    that defines or imports it, so a patch on the package root
    reaches nothing a check calls; walking SUBMODULES with
    ``raising=False`` rebinds every copy the checks see."""
    for sub in doctor_mod.SUBMODULES:
        monkeypatch.setattr(sub, name, value, raising=False)
    monkeypatch.setattr(doctor_mod, name, value, raising=False)


# ---------------------------------------------------------------------------
# Report types
# ---------------------------------------------------------------------------


def ok(name: str) -> CheckResult:
    return CheckResult(name=name, ok=True, message=f"{name} ok")


def err(name: str) -> CheckResult:
    return CheckResult(name=name, ok=False, message=f"{name} bad")


def warn(name: str) -> CheckResult:
    return CheckResult(
        name=name, ok=False, is_warning=True, message=f"{name} degraded"
    )


def test_report_rollup() -> None:
    report = DoctorReport()
    report.add(ok("a"))
    report.add(warn("b"))
    report.add(err("c"))
    assert report.passed is False
    assert [r.name for r in report.errors] == ["c"]
    assert [r.name for r in report.warnings] == ["b"]


def test_report_passes_with_only_warnings() -> None:
    report = DoctorReport([ok("a"), warn("b")])
    assert report.passed is True
    assert report.errors == []


def test_result_marker() -> None:
    assert result_marker(ok("a")) == "✓"
    assert result_marker(warn("a")) == "⚠"
    assert result_marker(err("a")) == "✗"


# ---------------------------------------------------------------------------
# Package manager detection and hints
# ---------------------------------------------------------------------------


def which_map(present: set[str]):
    def fake_which(binary: str):
        return f"/usr/bin/{binary}" if binary in present else None

    return fake_which


def test_detect_manager_specificity(monkeypatch: pytest.MonkeyPatch) -> None:
    # dnf wins over yum (Fedora ships both); apt-get maps to "apt".
    monkeypatch.setattr(doctor_mod.shutil, "which", which_map({"yum", "dnf"}))
    assert detect_package_manager() == "dnf"
    monkeypatch.setattr(
        doctor_mod.shutil, "which", which_map({"apt-get", "pacman"})
    )
    assert detect_package_manager() == "apt"


def test_detect_manager_none(monkeypatch: pytest.MonkeyPatch) -> None:
    # The os-release stays pinned off nixos: the ID is the one
    # answer no distro manager's binary backs (#1339), and the
    # dev host's own release must not leak into the row.
    monkeypatch.setattr(
        hostsetup_mod.util, "OS_RELEASE", "/nonexistent-os-release"
    )
    monkeypatch.setattr(doctor_mod.shutil, "which", which_map(set()))
    assert detect_package_manager() is None


def test_detect_manager_answers_nixos_by_its_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """#1339: NixOS carries none of the distro managers' binaries,
    and its os-release ID is the manager the hints key on."""
    release = tmp_path / "os-release"
    release.write_text("ID=nixos\n")
    monkeypatch.setattr(hostsetup_mod.util, "OS_RELEASE", str(release))
    monkeypatch.setattr(doctor_mod.shutil, "which", which_map(set()))
    assert detect_package_manager() == "nixos"
    # A distro manager still wins over the platform answer: a
    # NixOS host with a foreign manager's binary takes that
    # manager's hints.
    monkeypatch.setattr(doctor_mod.shutil, "which", which_map({"apt-get"}))
    assert detect_package_manager() == "apt"


def test_install_hint_table_and_managers() -> None:
    hint = install_hint("conntrack", "dnf")
    assert hint == "sudo dnf install conntrack-tools"
    assert install_hint("conntrack", "apt") == "sudo apt install conntrack"
    assert install_hint("mkisofs", "pacman") == "sudo pacman -S cdrtools"
    assert install_hint("mkisofs", "brew") == "brew install cdrtools"
    assert install_hint("rsync", "zypper") == "sudo zypper install rsync"
    assert install_hint("nft", "apk") == "sudo apk add nftables"


def test_install_hint_names_nixpkgs_packages() -> None:
    """#1339: NixOS's column prescribes nixpkgs attribute names
    through a profile install — the session-side rows' command —
    and the VMM takes its nixpkgs package before the upstream
    static release the other managers curl."""
    assert install_hint("cloud-hypervisor", "nixos") == (
        "nix-env -iA nixpkgs.cloud-hypervisor"
    )
    assert install_hint("conntrack", "nixos") == (
        "nix-env -iA nixpkgs.conntrack-tools"
    )
    assert install_hint("mkisofs", "nixos") == "nix-env -iA nixpkgs.cdrtools"
    assert install_hint("nft", "nixos") == "nix-env -iA nixpkgs.nftables"
    assert install_hint("libnetfilter_queue", "nixos") == (
        "nix-env -iA nixpkgs.libnetfilter_queue"
    )
    assert install_hint("libnfnetlink", "nixos") == (
        "nix-env -iA nixpkgs.libnfnetlink"
    )
    # The group-add shape: a configuration statement, not a
    # command — the two lines paste into configuration.nix and
    # the rebuild applies them.
    assert group_add_hint("op", "msks", "nixos") == (
        'users.users.op.extraGroups = [ "msks" ] '
        "in configuration.nix\n"
        "then nixos-rebuild switch"
    )
    # A check the table carries no nixos entry for answers the
    # generic shape with the manager's own name.
    assert install_hint("no-such-tool", "nixos") == (
        "nix-env -iA nixpkgs.no-such-tool"
    )


def test_install_hint_names_the_kvm_stack_per_manager() -> None:
    """#559: the /dev/kvm rows' stack hint names each manager's
    real package — Arch's split qemu and Alpine's arch-named
    emulator, not a qemu-kvm that neither archive carries."""
    assert install_hint("qemu-kvm", "apt") == "sudo apt install qemu-kvm"
    assert install_hint("qemu-kvm", "pacman") == "sudo pacman -S qemu-desktop"
    expected = apk_qemu_system_package(os.uname().machine)
    assert install_hint("qemu-kvm", "apk") == f"sudo apk add {expected}"


def test_the_kvm_apk_package_follows_the_machine() -> None:
    """Alpine's emulator package embeds the target architecture
    (#832): an aarch64 host is told to add qemu-system-aarch64,
    an x86-64 host (and a machine the table lacks) the x86_64
    one — the hint stays paste-able on every arch."""
    assert apk_qemu_system_package("aarch64") == "qemu-system-aarch64"
    assert apk_qemu_system_package("x86_64") == "qemu-system-x86_64"
    assert apk_qemu_system_package("riscv64") == "qemu-system-x86_64"


def test_the_table_bakes_this_machines_packages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The arch-derived entries bake at import — PACKAGE_HINTS'
    apk row (#832) and UPSTREAM_HINTS' VMM pair (#831) — so a
    reload under an aarch64 uname must carry the aarch64 names
    into install_hint. Without this pin, a literal x86_64 string
    in either table passes the suite on every x86_64 host: the
    exact regression both fixes made."""
    import collections

    Uname = collections.namedtuple("Uname", "machine")
    monkeypatch.setattr(doctor_mod.os, "uname", lambda: Uname("aarch64"))
    try:
        importlib.reload(doctor_mod.hints)
        importlib.reload(doctor_mod)
        assert (
            doctor_mod.install_hint("qemu-kvm", "apk")
            == "sudo apk add qemu-system-aarch64"
        )
        assert (
            "cloud-hypervisor-static-aarch64"
            in doctor_mod.UPSTREAM_HINTS["cloud-hypervisor"]
        )
    finally:
        # restore the real machine's table for the rest of the
        # suite: the bake is module state, process-wide. The
        # reload also rebinds doctor's dataclasses, so the
        # first-generation CheckResult/DoctorReport this file
        # from-imports no longer match reloaded instances by
        # identity — compare strings or fields across that
        # boundary, never instances.
        monkeypatch.undo()
        importlib.reload(doctor_mod.hints)
        importlib.reload(doctor_mod)


def test_install_hint_fallbacks() -> None:
    assert install_hint("mkisofs", None) == "install mkisofs"
    hint = install_hint("never-packaged", "dnf")
    assert hint == "sudo dnf install never-packaged"


def test_install_hint_pinned_binaries() -> None:
    hint = install_hint("cloud-hypervisor", "apt")
    # The upstream hint is the paste-able sequence (#557): fetch
    # the release's static binaries for this host's machine
    # (#831) and install each under its unsuffixed name — every
    # line a host command, nothing to look up, no tarball that
    # upstream does not ship.
    vmm_asset, remote_asset = cloud_hypervisor_assets(os.uname().machine)
    assert (
        "curl -LO https://github.com/cloud-hypervisor/cloud-hypervisor"
        f"/releases/latest/download/{vmm_asset}" in hint
    )
    assert (
        "curl -LO https://github.com/cloud-hypervisor/cloud-hypervisor"
        f"/releases/latest/download/{remote_asset}" in hint
    )
    assert (
        f"sudo install -m755 {vmm_asset}"
        " /usr/local/bin/cloud-hypervisor" in hint
    )
    assert (
        f"sudo install -m755 {remote_asset} /usr/local/bin/ch-remote" in hint
    )
    assert install_hint("cloud-hypervisor", None) == hint


def test_cloud_hypervisor_hint_names_the_machines_assets() -> None:
    """One asset pair per architecture (#831): an aarch64 host is
    told to fetch the -aarch64 builds, an x86-64 host (and a
    machine the release carries no build for) the unsuffixed
    ones — a wrong-arch install dies with Exec format error at
    the next workspace start."""
    aarch64 = cloud_hypervisor_hint("aarch64")
    assert (
        "curl -LO https://github.com/cloud-hypervisor/cloud-hypervisor"
        "/releases/latest/download/cloud-hypervisor-static-aarch64" in aarch64
    )
    assert (
        "curl -LO https://github.com/cloud-hypervisor/cloud-hypervisor"
        "/releases/latest/download/ch-remote-static-aarch64" in aarch64
    )
    assert (
        "sudo install -m755 cloud-hypervisor-static-aarch64"
        " /usr/local/bin/cloud-hypervisor" in aarch64
    )
    assert (
        "sudo install -m755 ch-remote-static-aarch64"
        " /usr/local/bin/ch-remote" in aarch64
    )
    for machine in ("x86_64", "riscv64"):
        unsuffixed = cloud_hypervisor_hint(machine)
        assert (
            "curl -LO https://github.com/cloud-hypervisor/cloud-hypervisor"
            "/releases/latest/download/cloud-hypervisor-static\n" in unsuffixed
        )
        assert (
            "curl -LO https://github.com/cloud-hypervisor/cloud-hypervisor"
            "/releases/latest/download/ch-remote-static\n" in unsuffixed
        )


# ---------------------------------------------------------------------------
# The run helper
# ---------------------------------------------------------------------------


def test_run_reports_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_missing(*a, **kw):
        raise FileNotFoundError("nope")

    monkeypatch.setattr(doctor_mod.subprocess, "run", raise_missing)
    rc, out, err = run(["ghost", "--version"])
    assert (rc, out) == (-1, "")
    assert err == "ghost: nope"  # the binary and the OS error both land


def test_run_reports_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_timeout(*a, **kw):
        raise subprocess.TimeoutExpired(cmd="slow", timeout=10)

    monkeypatch.setattr(doctor_mod.subprocess, "run", raise_timeout)
    rc, _out, err = run(["slow", "--version"])
    assert rc == -1
    assert "timed out" in err


def test_run_reports_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_exec_format(*a, **kw):
        raise OSError("Exec format error")

    monkeypatch.setattr(doctor_mod.subprocess, "run", raise_exec_format)
    rc, _out, err = run(["/opt/broken/tool", "--version"])
    assert rc == -1
    assert "Exec format error" in err


def test_run_captures_output(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeProc:
        returncode = 3
        stdout = "out"
        stderr = "err"

    monkeypatch.setattr(
        doctor_mod.subprocess, "run", lambda *a, **kw: FakeProc()
    )
    assert run(["x"]) == (3, "out", "err")


# ---------------------------------------------------------------------------
# Binary checks
# ---------------------------------------------------------------------------


def test_check_binary_missing_names_use_and_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda name: None)
    # a host whose /usr/sbin really carries the tool must not
    # rescue the miss (the daemon-shaped extension stays out)
    patch_phase(monkeypatch, "admin_dir_candidate", lambda name: None)
    result = check_binary(
        "mkisofs", ["mkisofs", "--version"], "apt", use="seed disks (#41)"
    )
    assert result.ok is False
    assert result.is_warning is False
    assert "mkisofs not found on PATH (seed disks (#41))" == result.message
    assert result.hint == "sudo apt install genisoimage"


def test_check_binary_missing_warns_when_graded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda name: None)
    # a host whose /usr/sbin really carries the tool must not
    # rescue the miss (the daemon-shaped extension stays out)
    patch_phase(monkeypatch, "admin_dir_candidate", lambda name: None)
    result = check_binary(
        "ssh", ["ssh", "-V"], "apt", is_warning=True, use="debug"
    )
    assert result.is_warning is True


def test_check_binary_path_only_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor_mod.shutil, "which", lambda name: "/sbin/resize2fs"
    )
    result = check_binary("resize2fs", [], None)
    assert result.ok is True
    assert "/sbin/resize2fs" in result.message
    assert result.hint == ""


def test_check_binary_probe_failure_carries_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        doctor_mod.shutil, "which", lambda name: "/usr/bin/nft"
    )
    patch_phase(monkeypatch, "run", lambda cmd, timeout=10.0: (1, "", "boom"))
    result = check_binary("nft", ["nft", "--version"], None)
    assert result.ok is False
    assert "probe failed: boom" in result.message


def test_check_binary_probe_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda name: "/usr/bin/ip")
    patch_phase(
        monkeypatch, "run", lambda cmd, timeout=10.0: (0, "iproute2", "")
    )
    result = check_binary("ip", ["ip", "-V"], None)
    assert result.ok is True


# ---------------------------------------------------------------------------
# The ssh special case
# ---------------------------------------------------------------------------


def test_check_ssh_missing_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda name: None)
    # a host whose /usr/sbin really carries the tool must not
    # rescue the miss (the daemon-shaped extension stays out)
    patch_phase(monkeypatch, "admin_dir_candidate", lambda name: None)
    result = check_ssh(None)
    assert result.ok is False and result.is_warning is True
    assert "msks forward" in result.message


def test_check_ssh_accepts_rc1_version_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        doctor_mod.shutil, "which", lambda name: "/usr/bin/ssh"
    )
    patch_phase(
        monkeypatch,
        "run",
        lambda cmd, timeout=10.0: (1, "", "OpenSSH_9.6p1, OpenSSL 3"),
    )
    result = check_ssh(None)
    assert result.ok is True


def test_check_ssh_rejects_other_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        doctor_mod.shutil, "which", lambda name: "/usr/bin/ssh"
    )
    patch_phase(
        monkeypatch, "run", lambda cmd, timeout=10.0: (1, "", "dropbear")
    )
    result = check_ssh(None)
    assert result.ok is False


def test_check_ssh_stdout_banner_names_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A wrapper printing its banner to stdout with rc 0: the miss
    # names what the probe actually printed, not a bare "exit 0".
    monkeypatch.setattr(
        doctor_mod.shutil, "which", lambda name: "/usr/bin/ssh"
    )
    patch_phase(
        monkeypatch,
        "run",
        lambda cmd, timeout=10.0: (0, "OpenSSH_9.6 (wrapper)", ""),
    )
    result = check_ssh(None)
    assert result.ok is False
    assert "OpenSSH_9.6 (wrapper)" in result.message


def test_check_ssh_rejects_rc2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor_mod.shutil, "which", lambda name: "/usr/bin/ssh"
    )
    patch_phase(
        monkeypatch, "run", lambda cmd, timeout=10.0: (2, "", "OpenSSH_9")
    )
    result = check_ssh(None)
    assert result.ok is False


# ---------------------------------------------------------------------------
# The tmux floor
# ---------------------------------------------------------------------------


def test_parse_tmux_version() -> None:
    assert parse_tmux_version("tmux 3.6a") == (3, 6)
    assert parse_tmux_version("tmux 3.2") == (3, 2)
    assert parse_tmux_version("weird output") is None


def tmux_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor_mod.shutil, "which", lambda name: "/usr/bin/tmux"
    )


def test_check_tmux_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda name: None)
    # a host whose admin dirs really carry the tool must not
    # rescue the miss (merged-usr Fedora shows /usr/bin under
    # /usr/sbin); the daemon-shaped extension stays out
    patch_phase(monkeypatch, "admin_dir_candidate", lambda name: None)
    result = check_tmux("apt")
    assert result.ok is False and result.is_warning is False
    assert result.hint == "sudo apt install tmux"


def test_check_tmux_ok_at_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    tmux_on_path(monkeypatch)
    patch_phase(
        monkeypatch, "run", lambda cmd, timeout=10.0: (0, "tmux 3.2", "")
    )
    result = check_tmux(None)
    assert result.ok is True
    assert "3.2" in result.message


def test_check_tmux_old_is_error(monkeypatch: pytest.MonkeyPatch) -> None:
    tmux_on_path(monkeypatch)
    patch_phase(
        monkeypatch, "run", lambda cmd, timeout=10.0: (0, "tmux 3.1b", "")
    )
    result = check_tmux(None)
    assert result.ok is False and result.is_warning is False
    assert "display-popup" in result.message


def test_check_tmux_unparseable(monkeypatch: pytest.MonkeyPatch) -> None:
    tmux_on_path(monkeypatch)
    patch_phase(
        monkeypatch, "run", lambda cmd, timeout=10.0: (0, "mystery", "")
    )
    result = check_tmux(None)
    assert result.ok is False
    assert "unparseable (mystery)" in result.message


def test_check_tmux_probe_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    tmux_on_path(monkeypatch)
    patch_phase(
        monkeypatch, "run", lambda cmd, timeout=10.0: (1, "", "denied")
    )
    result = check_tmux(None)
    assert result.ok is False
    assert "tmux -V failed" in result.message


# ---------------------------------------------------------------------------
# Library checks
# ---------------------------------------------------------------------------


def test_library_found_by_pkg_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor_mod.shutil, "which", which_map({"pkg-config", "ldconfig"})
    )
    patch_phase(monkeypatch, "run", lambda cmd, timeout=10.0: (0, "", ""))
    result = check_library("libnetfilter_queue", None)
    assert result.ok is True
    assert "pkg-config" in result.message


def test_library_pkg_config_miss_falls_to_ldconfig(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = []

    def fake_run(cmd, timeout=10.0):
        seen.append(cmd[0])
        if cmd[0].endswith("pkg-config"):
            return (1, "", "")
        return (0, "libnetfilter_queue.so.1", "")

    monkeypatch.setattr(
        doctor_mod.shutil, "which", which_map({"pkg-config", "ldconfig"})
    )
    patch_phase(monkeypatch, "run", fake_run)
    result = check_library("libnetfilter_queue", None)
    assert result.ok is True
    assert "ldconfig" in result.message


def test_library_probers_miss_falls_to_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(cmd, timeout=10.0):
        if len(cmd) == 3 and "CDLL" in cmd[2]:
            return (0, "", "")
        return (1, "", "nope")

    monkeypatch.setattr(
        doctor_mod.shutil, "which", which_map({"pkg-config", "ldconfig"})
    )
    patch_phase(monkeypatch, "run", fake_run)
    assert library_probe_result("libnfnetlink") == "ctypes load"


def test_library_absent_probers_falls_to_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(doctor_mod.shutil, "which", which_map(set()))
    patch_phase(monkeypatch, "run", lambda cmd, timeout=10.0: (0, "", ""))
    assert library_probe_result("libnfnetlink") == "ctypes load"


def test_library_missing_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor_mod.shutil, "which", which_map({"pkg-config", "ldconfig"})
    )
    patch_phase(monkeypatch, "run", lambda cmd, timeout=10.0: (1, "", "no"))
    result = check_library("libnetfilter_queue", "apt")
    assert result.ok is False
    assert result.hint == "sudo apt install libnetfilter-queue1"


def test_nfq_load_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    # The platform gate stays pinned to Linux: the row's subject is
    # the load probe's answer, and off Linux the check answers the
    # platform contract before any probe runs.
    monkeypatch.setattr(doctor_mod.sys, "platform", "linux")
    patch_phase(monkeypatch, "run", lambda cmd, timeout=10.0: (0, "", ""))
    result = doctor_mod.check_nfq_load(None)
    assert result.ok is True
    assert "ctypes load" in result.message


def test_nfq_load_miss_names_the_runtime_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A load miss names the runtime soname package for the
    detected manager — nothing compiles anymore, so no header
    package rides the fix (#542). The platform gate stays pinned
    to Linux: the miss under test is the load's, not the
    platform's."""

    def refuse(cmd, timeout=10.0):
        if "CDLL" in cmd[2]:
            return (1, "", "OSError")
        return (0, "", "")

    monkeypatch.setattr(doctor_mod.sys, "platform", "linux")
    patch_phase(monkeypatch, "run", refuse)
    result = doctor_mod.check_nfq_load("apt")
    assert result.ok is False
    assert result.hint == "sudo apt install libnetfilter-queue1"


def test_nfq_load_miss_without_a_manager_names_the_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_phase(monkeypatch, "run", lambda cmd, timeout=10.0: (1, "", ""))
    result = doctor_mod.check_nfq_load(None)
    assert result.ok is False
    assert "libnetfilter_queue" in result.message


def test_nfq_load_off_linux_names_the_platform_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off Linux the library is a Linux package, so the miss names
    the platform contract — no package hint can fix a Mac
    (#542)."""
    monkeypatch.setattr(doctor_mod.sys, "platform", "darwin")
    result = doctor_mod.check_nfq_load("brew")
    assert result.ok is False
    assert "Linux library" in result.message
    assert result.hint == "run msksd on a Linux host"


def test_probe_which_finds_sbin_tools_the_session_lacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The daemon-shaped probe (#601): a tool the session's PATH
    cannot see but /usr/sbin carries answers, so a login shell
    without the admin directories still reports the daemon's
    truth; an explicit settings path is never extended."""
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda name: None)
    patch_phase(monkeypatch, "PATH_EXTRA_DIRS", ("/mock/sbin",))
    root = pathlib.Path("/mock/sbin")
    real_is_file = pathlib.Path.is_file
    real_access = os.access

    monkeypatch.setattr(
        pathlib.Path,
        "is_file",
        lambda self: str(self).startswith(str(root)) or real_is_file(self),
    )
    monkeypatch.setattr(
        doctor_mod.os,
        "access",
        lambda path, mode: (
            str(path).startswith(str(root)) or real_access(path, mode)
        ),
    )
    assert doctor_mod.probe_which("nft") == "/mock/sbin/nft"
    assert doctor_mod.probe_which("/opt/nft") is None  # explicit path
    assert doctor_mod.rescued_from_admin_dirs("nft") is True


def test_the_real_probe_execs_a_rescued_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The real run(), no rigging: a tool visible only through the
    admin directories execs by its resolved path and the row
    reads green (#601 review round 2). A silent revert to the
    bare name fails this test with the false error the round
    found."""
    sbin = tmp_path / "sbin"
    sbin.mkdir()
    tool = sbin / "faketool"
    tool.write_text("#!/bin/sh\necho 'faketool 9.9'\n")
    tool.chmod(0o755)
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda name: None)
    patch_phase(monkeypatch, "PATH_EXTRA_DIRS", (str(sbin),))
    monkeypatch.delenv("PATH", raising=False)
    result = doctor_mod.check_binary(
        "faketool", ["faketool", "--version"], None
    )
    assert result.ok, result.message
    assert result.message == f"faketool ok ({tool})"


def test_session_lacks_admin_dirs_reads_the_session_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    assert doctor_mod.session_lacks_admin_dirs() is True
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/sbin:/usr/bin")
    assert doctor_mod.session_lacks_admin_dirs() is False


def test_a_rescued_tool_adds_the_relogin_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session without the admin directories whose tools only
    the daemon-shaped probe found gains the PATH warning row
    (#601) — a warning, never an error, and never when the
    session already carries the directories."""
    all_found(monkeypatch)  # session which() finds everything
    kvm_seam(monkeypatch)
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    report = run_doctor(Settings())
    names = [r.name for r in report.results]
    assert "PATH" not in names  # nothing rescued: the session sees all

    # Now only the daemon-shaped probe finds the sbin trio.
    monkeypatch.setattr(
        doctor_mod.shutil,
        "which",
        lambda name: (
            None
            if name in {"nft", "conntrack", "mkfs.ext4"}
            else f"/usr/bin/{name}"
        ),
    )
    patch_phase(monkeypatch, "PATH_EXTRA_DIRS", ("/mock/sbin",))
    real_is_file = pathlib.Path.is_file
    monkeypatch.setattr(
        pathlib.Path,
        "is_file",
        lambda self: str(self).startswith("/mock/sbin") or real_is_file(self),
    )
    real_access = os.access
    monkeypatch.setattr(
        doctor_mod.os,
        "access",
        lambda path, mode: (
            str(path).startswith("/mock/sbin") or real_access(path, mode)
        ),
    )
    report = run_doctor(Settings())
    row = next(r for r in report.results if r.name == "PATH")
    assert row.is_warning and not row.ok
    assert "log out and back in" in row.hint
    assert report.passed is True  # the note never fails the run

    # A session that carries the directories gets no note at all.
    patch_phase(monkeypatch, "PATH_EXTRA_DIRS", ("/usr/sbin", "/sbin"))
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/sbin:/usr/bin")
    report = run_doctor(Settings())
    assert "PATH" not in [r.name for r in report.results]


def test_run_doctor_off_linux_skips_the_library_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off Linux the two library rows stay off the report — their
    install candidates there are Linux-only packages — and the
    binding row carries the contract (#542). The system
    deployment's rows stay off with them (#1080): systemd and
    /run/msks are Linux surfaces."""
    all_found(monkeypatch)
    monkeypatch.setattr(doctor_mod.sys, "platform", "darwin")
    report = run_doctor(Settings())
    names = {r.name for r in report.results}
    assert "libnetfilter_queue" not in names
    assert "libnfnetlink" not in names
    assert "nfq-binding" in names
    assert "msks-group" not in names
    assert "msksd-unit" not in names
    assert "shared-socket" not in names


# ---------------------------------------------------------------------------
# The system deployment's rows (#1080)
# ---------------------------------------------------------------------------


def systemd_seam(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Pin the system-deployment rows' seams: a systemd manager,
    an access group the caller holds, a live session carrying
    it, an active unit, and a shared socket that answers. The
    platform gate is pinned to Linux with them — the rows are
    Linux-only surfaces — and systemctl resolves even on a host
    whose PATH carries none (a CI container), wrapping whatever
    which a prior seam installed so its misses survive."""
    monkeypatch.setattr(doctor_mod.sys, "platform", "linux")
    manager = tmp_path / "systemd"
    manager.mkdir(exist_ok=True)
    patch_phase(monkeypatch, "SYSTEMD_MANAGER", manager)
    outer_which = doctor_mod.shutil.which

    def rescuing_which(name: str):
        if name == "systemctl":
            return "/usr/bin/systemctl"
        return outer_which(name)

    monkeypatch.setattr(doctor_mod.shutil, "which", rescuing_which)
    patch_phase(monkeypatch, "group_present", lambda name: True)
    patch_phase(monkeypatch, "in_group", lambda user, name: True)
    monkeypatch.setattr(doctor_mod.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        doctor_mod.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=110)
    )
    monkeypatch.setattr(doctor_mod.os, "getgroups", lambda: [110])
    monkeypatch.setattr(doctor_mod.os, "getgid", lambda: 1000)
    patch_phase(monkeypatch, "is_socket_file", lambda path: True)
    patch_phase(
        monkeypatch,
        "system_socket_path",
        lambda: pathlib.Path("/run/msks/msksd.sock"),
    )


def test_the_system_rows_read_green(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A serving deployment answers green on all three rows: the
    group with the caller's membership, the active unit, the
    answering socket."""
    systemd_seam(monkeypatch, tmp_path)
    patch_phase(
        monkeypatch,
        "executing_user",
        lambda: ("op", 1000, 1000, "/home/op"),
    )
    patch_phase(
        monkeypatch, "run", lambda cmd, timeout=10.0: (0, "active\n", "")
    )
    group = msks_group_result()
    assert group.ok and "op is a member" in group.message
    unit = msks_unit_result()
    assert unit.ok and "msksd.service is active" in unit.message
    socket = shared_socket_result()
    assert socket.ok and "/run/msks/msksd.sock answers" in socket.message


def test_the_group_row_names_the_missing_pieces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The access-group row walks its misses: an absent group, a
    non-member caller, and a session that predates the grant —
    warning grade every one, the kvm row's shapes on the client
    side."""
    systemd_seam(monkeypatch, tmp_path)
    patch_phase(
        monkeypatch,
        "executing_user",
        lambda: ("op", 1000, 1000, "/home/op"),
    )
    patch_phase(monkeypatch, "group_present", lambda name: False)
    row = msks_group_result()
    assert not row.ok and row.is_warning
    assert "the msks group is absent" in row.message
    patch_phase(monkeypatch, "group_present", lambda name: True)
    patch_phase(monkeypatch, "in_group", lambda user, name: False)
    row = msks_group_result()
    assert not row.ok and row.is_warning
    assert "op is not in the msks group" in row.message
    # The fix names the group command the detected manager runs —
    # the kvm row's distro awareness, not a Debian-only spelling.
    assert "adduser op msks" in row.hint
    patch_phase(monkeypatch, "in_group", lambda user, name: True)
    # A run whose effective uid is not the caller's own (a sudo
    # lift to a non-root service account) cannot read that
    # login's live groups — the row stands on the database
    # answer alone and passes.
    monkeypatch.setattr(doctor_mod.os, "geteuid", lambda: 1001)
    monkeypatch.setattr(doctor_mod.os, "getgroups", lambda: [])
    row = msks_group_result()
    assert row.ok
    patch_phase(monkeypatch, "in_group", lambda user, name: True)
    monkeypatch.setattr(doctor_mod.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(doctor_mod.os, "getgroups", lambda: [24, 27])
    monkeypatch.setattr(doctor_mod.os, "getgid", lambda: 1000)
    row = msks_group_result()
    assert not row.ok and row.is_warning
    assert "this session predates the membership" in row.message


def test_the_membership_hint_matches_the_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The not-a-member fix rides GROUP_ADD: dnf's usermod shape,
    not the Debian adduser the fallback carries (#1094 review),
    and NixOS's statement composes with the relogin line (#1339)."""
    systemd_seam(monkeypatch, tmp_path)
    patch_phase(
        monkeypatch,
        "executing_user",
        lambda: ("op", 1000, 1000, "/home/op"),
    )
    patch_phase(monkeypatch, "in_group", lambda user, name: False)
    row = msks_group_result("dnf")
    assert row.hint == ("sudo usermod -aG msks op, then log out and back in")
    row = msks_group_result("nixos")
    assert row.hint == (
        'users.users.op.extraGroups = [ "msks" ] in configuration.nix\n'
        "then nixos-rebuild switch, then log out and back in"
    )


def test_the_group_row_passes_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Root passes the membership read without holding the group
    — the bypass every owner check takes."""
    systemd_seam(monkeypatch, tmp_path)
    patch_phase(
        monkeypatch,
        "executing_user",
        lambda: ("root", 0, 0, "/root"),
    )
    monkeypatch.setattr(doctor_mod.os, "geteuid", lambda: 0)
    patch_phase(monkeypatch, "in_group", lambda user, name: False)
    row = msks_group_result()
    assert row.ok and "root passes" in row.message


def test_the_unit_row_names_the_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The unit row reads the manager's own answer: inactive
    warns with the journal named, and a host without systemd (or
    the tool to reach it) warns with that named instead."""
    systemd_seam(monkeypatch, tmp_path)
    inactive = {
        ("is-active", "msksd.service"): (3, "failed\n", ""),
    }

    def answering(cmd: list[str], timeout: float = 10.0):
        probe = inactive.get(tuple(cmd[1:]), (0, "active\n", ""))
        return probe

    patch_phase(monkeypatch, "run", answering)
    row = msks_unit_result()
    assert not row.ok and row.is_warning
    assert "not active (failed)" in row.message
    assert "journalctl -u msksd" in row.message
    patch_phase(monkeypatch, "SYSTEMD_MANAGER", tmp_path / "absent")
    row = msks_unit_result()
    assert not row.ok and row.is_warning
    assert "no systemd manager" in row.message


def test_the_socket_row_names_the_absent_socket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A path that is not a socket warns naming what is missing:
    no daemon serves the shared socket, local clients have
    nothing to dial."""
    systemd_seam(monkeypatch, tmp_path)
    patch_phase(monkeypatch, "is_socket_file", lambda path: False)
    row = shared_socket_result()
    assert not row.ok and row.is_warning
    assert "no daemon is serving the shared socket" in row.message


# ---------------------------------------------------------------------------
# The active unit's own environment (#1339)
# ---------------------------------------------------------------------------


# The systemctl show answers the module host serves, with the
# paths shortened: ExecStart's argv carries the --config the
# unit's daemon reads, Environment carries the LD_LIBRARY_PATH
# its loader resolves the store's sonames through.
MODULE_EXEC_START = (
    "ExecStart={ path=/store/bin/msksd ; argv[]=/store/bin/msksd "
    "--config /store/msksd.yaml ; ignore_errors=no ; "
    "start_time=[n/a] ; pid=1 ; code=(null) ; status=0/0 }"
)
MODULE_ENVIRONMENT = (
    "Environment=LD_LIBRARY_PATH=/store/lib-nfq:/store/lib-nfl PATH=/store/bin"
)


def unit_env_seam(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    exec_start: str,
    environment: str,
    *,
    active: bool = True,
    show_rc: int = 0,
) -> list[list[str]]:
    """The #1339 seam beside the system rows': systemd_seam's
    manager and systemctl, with a run that answers is-active by
    the *active* flag, the show pair from the two given lines,
    and every other probe green — the commands the run took are
    returned so a test can pin what was asked."""
    systemd_seam(monkeypatch, tmp_path)
    commands: list[list[str]] = []
    show_out = f"{exec_start}\n{environment}\n" if show_rc == 0 else ""

    def answering(cmd, timeout=10.0, env=None):
        commands.append(cmd)
        if cmd[1] == "is-active":
            return (
                0 if active else 3,
                "active\n" if active else "failed\n",
                "",
            )
        if cmd[1] == "show":
            return (show_rc, show_out, "" if show_rc == 0 else "show failed")
        return probes_ok(cmd, timeout)

    patch_phase(monkeypatch, "run", answering)
    return commands


def test_exec_start_argv_parses_the_show_line() -> None:
    """The argv field runs to the next `` ; `` separator, split
    on spaces with per-token quotes stripped; a show line
    without the field answers empty."""
    line = (
        "ExecStart={ path=/store/bin/msksd ; argv[]=/store/bin/msksd "
        "--config /store/msksd.yaml ; ignore_errors=no ; status=0/0 }"
    )
    assert exec_start_argv(line) == [
        "/store/bin/msksd",
        "--config",
        "/store/msksd.yaml",
    ]
    quoted = 'ExecStart={ argv[]="/store/bin/msksd" --config /a ; status=0/0 }'
    assert exec_start_argv(quoted) == ["/store/bin/msksd", "--config", "/a"]
    # A line with no field separator after the argv: the argv runs
    # to the end of the line.
    unseparated = "ExecStart={ argv[]=/store/bin/msksd --config /a }"
    assert exec_start_argv(unseparated) == [
        "/store/bin/msksd",
        "--config",
        "/a",
    ]
    assert exec_start_argv("ExecStart={}") == []


def test_config_argument_reads_both_spellings() -> None:
    """--config takes its value as the next token or after the
    equals sign; a missing flag — or a flag whose value never
    came — answers no file. The ``none``
    sentinel passes through for load_settings to answer."""
    assert config_argument(["msksd", "--config", "/a.yaml"]) == "/a.yaml"
    assert config_argument(["msksd", "serve", "--config=/b.yaml"]) == "/b.yaml"
    assert config_argument(["msksd", "--config", "none"]) == "none"
    assert config_argument(["msksd", "--config=none"]) == "none"
    assert config_argument(["msksd"]) is None
    # A --config whose value is the argv's last missing token:
    # the flag without its value answers no file.
    assert config_argument(["msksd", "--config"]) is None


def test_environment_value_finds_the_library_path() -> None:
    """The assignments are space-separated KEY=VALUE pairs across
    every Environment line (the prefix already stripped by
    show_lines); a key none of them carries answers None."""
    lines = [
        "LD_LIBRARY_PATH=/store/lib-nfq:/store/lib-nfl",
        "PATH=/store/bin",
    ]
    assert environment_value(lines, "LD_LIBRARY_PATH") == (
        "/store/lib-nfq:/store/lib-nfl"
    )
    assert environment_value(lines, "PATH") == "/store/bin"
    assert environment_value(["PATH=/bin"], "LD_LIBRARY_PATH") is None
    assert environment_value([], "LD_LIBRARY_PATH") is None


def test_show_lines_collects_each_printing_line() -> None:
    out = "ExecStart={ x }\nEnvironment=A=1\nEnvironment=B=2\n"
    assert show_lines(out, "Environment=") == ["A=1", "B=2"]
    assert show_lines(out, "ExecStart=") == ["{ x }"]
    assert show_lines(out, "NotFound=") == []


def test_the_unit_environment_read_resolves_the_module_host_shape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """#1339: an active unit's show answer carries the module
    host's two facts — the settings file its ExecStart names, the
    library path its Environment carries — and the read asks the
    manager for exactly the is-active verdict and the show
    pair."""
    commands = unit_env_seam(
        monkeypatch, tmp_path, MODULE_EXEC_START, MODULE_ENVIRONMENT
    )
    assert active_unit_environment() == UnitEnvironment(
        config="/store/msksd.yaml",
        ld_library_path="/store/lib-nfq:/store/lib-nfl",
    )
    asked = [cmd[1] for cmd in commands]
    assert asked == ["is-active", "show"]


def test_the_unit_environment_read_stops_at_an_inactive_unit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A unit that is not active answers nothing: a stopped
    unit's tools are not the ones serving the host, and the show
    pair is never asked for."""
    commands = unit_env_seam(
        monkeypatch,
        tmp_path,
        MODULE_EXEC_START,
        MODULE_ENVIRONMENT,
        active=False,
    )
    assert active_unit_environment() is None
    assert [cmd[1] for cmd in commands] == ["is-active"]


def test_the_unit_environment_read_off_linux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read is a Linux systemd surface: off the platform it
    answers nothing before any probe runs."""
    monkeypatch.setattr(doctor_mod.sys, "platform", "darwin")
    assert active_unit_environment() is None


def test_the_unit_environment_read_without_a_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A host without a systemd manager (or the tool to reach
    one) answers nothing — the same gate the unit row takes."""
    unit_env_seam(monkeypatch, tmp_path, MODULE_EXEC_START, MODULE_ENVIRONMENT)
    patch_phase(monkeypatch, "SYSTEMD_MANAGER", tmp_path / "absent")
    assert active_unit_environment() is None


def test_the_unit_environment_read_when_the_unit_names_neither_fact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The Debian unit's shape — no --config, no library path —
    adopts nothing; a show answer that fails adopts nothing
    either."""
    unit_env_seam(
        monkeypatch,
        tmp_path,
        "ExecStart={ argv[]=/opt/msks/venv/bin/msksd ; status=0/0 }",
        "Environment=MSKSD_EGRESS_ENABLED=true",
    )
    assert active_unit_environment() is None
    unit_env_seam(
        monkeypatch, tmp_path, MODULE_EXEC_START, MODULE_ENVIRONMENT, show_rc=1
    )
    assert active_unit_environment() is None


def test_daemon_env_result_names_the_adopted_facts() -> None:
    """The context row states what doctor read — the unit's own
    config path, its library path — and passes: the row is the
    report's own disclosure, not a health verdict."""
    both = daemon_env_result(
        UnitEnvironment(
            config="/store/msksd.yaml", ld_library_path="/store/libs"
        )
    )
    assert both.ok and both.name == "daemon-env"
    assert both.message == (
        "doctor reads the active msksd.service unit's "
        "--config /store/msksd.yaml and LD_LIBRARY_PATH"
    )
    ld_only = daemon_env_result(UnitEnvironment(ld_library_path="/store/libs"))
    assert ld_only.message == (
        "doctor reads the active msksd.service unit's LD_LIBRARY_PATH"
    )
    config_only = daemon_env_result(
        UnitEnvironment(config="/store/msksd.yaml")
    )
    assert config_only.message == (
        "doctor reads the active msksd.service unit's "
        "--config /store/msksd.yaml"
    )
    # An environment with neither fact — one the readers cannot
    # produce, but the row keeps its invariant local: the row
    # still names the unit's environment as what was read.
    neither = daemon_env_result(UnitEnvironment())
    assert neither.ok
    assert neither.message == (
        "doctor reads the active msksd.service unit's environment"
    )


def test_doctor_config_path_prefers_the_caller_then_the_unit() -> None:
    """#1339: an explicit --config (``none`` included) steers the
    settings; without one the active unit's own file stands in
    for the default-path lookup a hand-started daemon takes."""
    unit = UnitEnvironment(config="/store/msksd.yaml")
    assert doctor_config_path("/own.yaml", unit) == "/own.yaml"
    assert doctor_config_path("none", unit) == "none"
    assert doctor_config_path(None, unit) == "/store/msksd.yaml"
    assert doctor_config_path(None, None) is None
    assert (
        doctor_config_path(None, UnitEnvironment(ld_library_path="/l")) is None
    )


def test_settings_for_doctor_adopts_the_units_own_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """#1339: a bare run with no default-path file loads the
    unit's settings file, so the rows check the daemon's own
    tool names."""
    monkeypatch.setenv("MSKSD_CONFIG_DIR", str(tmp_path / "absent"))
    unit_yaml = tmp_path / "unit-msksd.yaml"
    unit_yaml.write_text("nft_tool: /store/sbin/nft\n")
    settings, notice = settings_for_doctor(
        None, UnitEnvironment(config=str(unit_yaml))
    )
    assert notice is None
    assert settings.net.nft_tool == "/store/sbin/nft"


def test_adopted_environment_steps_aside_for_an_explicit_flag() -> None:
    """An explicit --config steers the settings, so the unit's
    own file steps out of the context row while its library path
    stands — the loader's truth is the serving daemon's either
    way. A unit whose only fact was the file the step-aside
    dropped answers nothing: no fact survives to probe with, and
    the context row stays off the report."""
    unit = UnitEnvironment(
        config="/store/msksd.yaml", ld_library_path="/store/libs"
    )
    assert adopted_environment(None, unit) == unit
    assert adopted_environment("/own.yaml", unit) == UnitEnvironment(
        ld_library_path="/store/libs"
    )
    assert adopted_environment("/own.yaml", None) is None
    ld_only = UnitEnvironment(ld_library_path="/store/libs")
    assert adopted_environment("/own.yaml", ld_only) == ld_only
    config_only = UnitEnvironment(config="/store/msksd.yaml")
    assert adopted_environment("/own.yaml", config_only) is None


def test_probe_env_layers_the_unit_path_over_the_session() -> None:
    """The library probes' environment is the session's own with
    the unit's LD_LIBRARY_PATH over it; without an adopted path
    the session's environment stays untouched."""
    assert probe_env(None) is None
    env = probe_env("/store/libs")
    assert env is not None
    assert env["LD_LIBRARY_PATH"] == "/store/libs"
    assert env["PATH"] == os.environ["PATH"]


def test_the_library_rows_pass_the_units_library_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1339: the ctypes soname load runs under the unit's
    LD_LIBRARY_PATH — the environment the daemon's loader
    resolves the store's sonames through — while the pkg-config
    and ldconfig layers keep the session's own."""
    seen: list[dict[str, str] | None] = []

    def capturing(cmd, timeout=10.0, env=None):
        seen.append(env)
        if len(cmd) == 3 and "CDLL" in cmd[2]:
            return (0, "", "")
        return (1, "", "miss")

    monkeypatch.setattr(
        doctor_mod.shutil, "which", which_map({"pkg-config", "ldconfig"})
    )
    patch_phase(monkeypatch, "run", capturing)
    row = check_library("libnetfilter_queue", None, "/store/libs")
    assert row.ok and "ctypes load" in row.message
    assert seen == [
        None,
        None,
        {**os.environ, "LD_LIBRARY_PATH": "/store/libs"},
    ]
    seen.clear()
    assert check_library("libnetfilter_queue", None).ok
    assert seen == [None, None, None]


def test_nfq_load_passes_the_units_library_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The binding row's load probe takes the same environment
    the library rows take."""
    monkeypatch.setattr(doctor_mod.sys, "platform", "linux")
    seen: list[dict[str, str] | None] = []

    def capturing(cmd, timeout=10.0, env=None):
        seen.append(env)
        return (0, "", "")

    patch_phase(monkeypatch, "run", capturing)
    assert doctor_mod.check_nfq_load(None, "/store/libs").ok
    assert seen == [{**os.environ, "LD_LIBRARY_PATH": "/store/libs"}]


def test_run_doctor_carries_the_daemon_env_row_and_the_library_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1339: the context row comes first and passes, and the
    three load probes alone run under the unit's library path —
    every other probe keeps the session's environment."""
    seen: list[tuple[tuple[str, ...], dict[str, str] | None]] = []
    all_found(monkeypatch)
    kvm_seam(monkeypatch)

    def capturing(cmd, timeout=10.0, env=None):
        seen.append((tuple(cmd), env))
        return probes_ok(cmd, timeout)

    patch_phase(monkeypatch, "run", capturing)
    env = UnitEnvironment(
        config="/store/msksd.yaml", ld_library_path="/store/libs"
    )
    report = run_doctor(Settings(), env)
    first = report.results[0]
    assert first.name == "daemon-env" and first.ok
    assert report.passed is True
    loads = [
        call for call in seen if len(call[0]) >= 3 and "CDLL" in call[0][2]
    ]
    assert loads
    for call in loads:
        env = call[1]
        assert env is not None  # the CDLL loads carry their env
        assert env["LD_LIBRARY_PATH"] == "/store/libs"
    others = [
        call
        for call in seen
        if not (len(call[0]) >= 3 and "CDLL" in call[0][2])
    ]
    assert others
    assert all(call[1] is None for call in others)


def test_doctor_main_probes_the_active_units_own_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """#1339 end to end: a module host's bare run — no
    default-path file, an active unit naming its own settings
    file and library path — reports the daemon's tools. The
    context row comes first, the settings-named row is the
    unit's file's own name, and the tally counts the context
    row."""
    all_found(monkeypatch)
    kvm_seam(monkeypatch)
    patch_phase(monkeypatch, "MIDR_EL1", pathlib.Path("/nonexistent-midr"))
    monkeypatch.setenv("MSKSD_CONFIG_DIR", str(tmp_path / "absent"))
    unit_yaml = tmp_path / "unit-msksd.yaml"
    unit_yaml.write_text("nft_tool: /store/sbin/nft\n")
    exec_start = (
        "ExecStart={ path=/store/bin/msksd ; argv[]=/store/bin/msksd "
        f"--config {unit_yaml} ; ignore_errors=no ; status=0/0 }}"
    )
    unit_env_seam(monkeypatch, tmp_path, exec_start, MODULE_ENVIRONMENT)
    assert doctor_main(None) == 0
    out = capsys.readouterr().out
    assert "daemon-env" in out
    assert f"--config {unit_yaml}" in out
    assert "/store/sbin/nft" in out
    assert "All 21 checks passed." in out


# ---------------------------------------------------------------------------
# The /dev/kvm gate (#559)
# ---------------------------------------------------------------------------


def kvm_seam(
    monkeypatch: pytest.MonkeyPatch,
    *,
    member: bool = True,
    session_carries: bool = True,
    sudo_lifted: bool = False,
) -> None:
    """Pin the kvm row's seams: a daemon user `op` (uid 1000), a
    kvm group at gid 108, a node that exists, and the two
    database answers the row reads. *session_carries* says the
    live session holds the gid (supplementary list or primary);
    *sudo_lifted* makes the effective uid root's, the run that
    cannot read the daemon user's session. The platform gate is
    pinned to Linux with them (apple_seam's seam): the /dev/kvm
    and consent-library rows are Linux-only surfaces, so a test
    that pins their answers pins the platform that carries them
    — on a Mac dev host the rows would answer the platform miss
    the report ships there, not the host state under test."""
    monkeypatch.setattr(doctor_mod.sys, "platform", "linux")
    patch_phase(
        monkeypatch, "executing_user", lambda: ("op", 1000, 1000, "/home/op")
    )
    patch_phase(monkeypatch, "group_present", lambda name: True)
    patch_phase(monkeypatch, "in_group", lambda user, name: member)
    monkeypatch.setattr(
        doctor_mod.os.path, "exists", lambda path: path == "/dev/kvm"
    )
    monkeypatch.setattr(
        doctor_mod.grp,
        "getgrnam",
        lambda name: SimpleNamespace(gr_gid=108),
    )
    monkeypatch.setattr(
        doctor_mod.os, "geteuid", lambda: 0 if sudo_lifted else 1000
    )
    monkeypatch.setattr(
        doctor_mod.os,
        "getgroups",
        lambda: [108] if session_carries else [24, 27],
    )
    monkeypatch.setattr(doctor_mod.os, "getgid", lambda: 1000)


def apple_seam(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    midr: str | None,
    machine: str = "aarch64",
    *,
    cmdline: str | None = None,
    mode_param: str | None = None,
    kernel_log: str | None = None,
) -> None:
    """The Apple-kvm row's seam: the platform, the machine, and
    cpu0's MIDR as sysfs presents it (0x-prefixed hex, or no file
    at all on a host that publishes none), plus the three NV-mode
    markers (#664) — the kernel command line, sysfs's kvm mode
    parameter, and the kernel log — each left absent by default,
    so no test reads the host's real markers. The kernel-log seam
    wraps whatever `run` a prior seam installed, delegating every
    non-dmesg probe to it."""
    monkeypatch.setattr(doctor_mod.sys, "platform", "linux")
    monkeypatch.setattr(
        doctor_mod.os, "uname", lambda: SimpleNamespace(machine=machine)
    )
    midr_path = tmp_path / "midr_el1"
    if midr is not None:
        midr_path.write_text(midr)
    patch_phase(monkeypatch, "MIDR_EL1", midr_path)
    cmdline_path = tmp_path / "cmdline"
    if cmdline is not None:
        cmdline_path.write_text(cmdline)
    patch_phase(monkeypatch, "PROC_CMDLINE", cmdline_path)
    param_path = tmp_path / "kvm-mode"
    if mode_param is not None:
        param_path.write_text(mode_param)
    patch_phase(monkeypatch, "KVM_MODE_PARAM", param_path)
    outer_run = doctor_mod.run

    def probe(cmd: list[str], timeout: float = 10.0):
        if cmd[:1] == ["dmesg"]:
            if kernel_log is None:
                # the restricted-log shape: unreadable reads as
                # absent, never as a failure
                return (1, "", "dmesg: read kernel buffer failed")
            return (0, kernel_log, "")
        return outer_run(cmd, timeout)

    patch_phase(monkeypatch, "run", probe)


def test_the_apple_kvm_row_warns_on_apple_silicon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """An Apple implementer in cpu0's MIDR with the kernel's KVM
    in NV mode earns the #649 warning: the row names the stall
    (kernels boot, ssh never answers) and grades as a warning, so
    the report still passes — everything short of a guest boot
    works on such a host."""
    # cpu0's actual MIDR on the M3 the #649 evidence came from,
    # with the option line the Asahi bootloader sets.
    apple_seam(
        monkeypatch,
        tmp_path,
        "0x00000000612f0430",
        cmdline="BOOT_IMAGE=/vmlinuz root=UUID=x kvm-arm.mode=nested",
    )
    result = apple_silicon_kvm_result()
    assert result is not None and not result.ok
    assert result.is_warning
    assert result.name == "apple-kvm"
    assert "#649" in result.message
    assert "ssh" in result.message


def test_the_apple_kvm_row_needs_the_nv_mode_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Apple silicon alone earns no row (#664): macOS's
    Virtualization.framework passes the host MIDR through to its
    Linux guests, and a VZ-nested VM's own KVM delivers guest
    interrupts — workspaces boot and ssh answers there — so the
    row stays off until an NV-mode marker names the kernel's
    mode."""
    apple_seam(monkeypatch, tmp_path, "0x00000000612f0430")
    assert apple_silicon_kvm_result() is None


def test_the_apple_kvm_row_fires_on_the_kernel_log_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The running mode is its own marker: a kernel that selected
    NV mode without a command-line option still names it in
    KVM's init line — the `VHE+NV2 mode initialized` the #649
    retest recorded on the Asahi host."""
    apple_seam(
        monkeypatch,
        tmp_path,
        "0x00000000612f0430",
        kernel_log=(
            "[    0.000000] kvm [1]: VHE+NV2 mode initialized\n"
            "[    0.000000] GICv3: no GICV resource entry\n"
        ),
    )
    result = apple_silicon_kvm_result()
    assert result is not None and result.is_warning


def test_the_apple_kvm_row_fires_on_the_module_parameter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A kernel that publishes kvm's mode parameter through
    sysfs answers the same question there — the module-parameter
    spelling #664's fix direction names."""
    apple_seam(
        monkeypatch,
        tmp_path,
        "0x00000000612f0430",
        mode_param="nested\n",
    )
    result = apple_silicon_kvm_result()
    assert result is not None and result.is_warning


def test_the_apple_kvm_row_ignores_a_non_nv_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Every marker present and none naming nested — a
    kvm-arm.mode set to a non-NV value, sysfs's parameter at
    nvhe, a kernel log whose KVM init names plain VHE (the
    VZ-nested VM's shape) — leaves the row off: only the
    nested mode carries the #649 limitation."""
    apple_seam(
        monkeypatch,
        tmp_path,
        "0x00000000612f0430",
        cmdline="BOOT_IMAGE=/vmlinuz kvm-arm.mode=none",
        mode_param="nvhe\n",
        kernel_log="[    0.000000] kvm [1]: VHE mode initialized\n",
    )
    assert apple_silicon_kvm_result() is None


def test_the_apple_kvm_row_survives_a_garbage_midr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A MIDR file whose text is not hex parses to no marker:
    the row stays off rather than guessing, whatever the NV
    markers say."""
    apple_seam(
        monkeypatch,
        tmp_path,
        "garbage",
        cmdline="BOOT_IMAGE=/vmlinuz kvm-arm.mode=nested",
    )
    assert apple_silicon_kvm_result() is None


def test_the_apple_kvm_row_stays_off_other_arm64_hosts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """An ARM-implementer MIDR (a Neoverse server) earns no row:
    the warning is about Apple Silicon's kernel, not arm64."""
    apple_seam(monkeypatch, tmp_path, "0x00000000411fd480")
    assert apple_silicon_kvm_result() is None


def test_the_apple_kvm_row_stays_off_without_the_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A host that publishes no MIDR earns no row — the marker is
    the whole claim, and an exotic arm64 platform gets silence
    rather than a guess."""
    apple_seam(monkeypatch, tmp_path, None)
    assert apple_silicon_kvm_result() is None


def test_the_apple_kvm_row_stays_off_x86_hosts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """x86_64 machines earn no row before the MIDR is ever read."""
    apple_seam(monkeypatch, tmp_path, "0x00000000612f0430", machine="x86_64")
    assert apple_silicon_kvm_result() is None


def nested_seam(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    *,
    machine: str = "x86_64",
    platform: str = "linux",
    intel: str | None = None,
    amd: str | None = None,
) -> None:
    """The nested switch's seam (#1140): the platform, the machine,
    and the two vendor modules' ``nested`` parameters as sysfs
    publishes them (``Y`` or ``N``; None leaves the file absent,
    the shape of an unloaded module)."""
    monkeypatch.setattr(doctor_mod.sys, "platform", platform)
    monkeypatch.setattr(
        doctor_mod.os, "uname", lambda: SimpleNamespace(machine=machine)
    )
    params = []
    for name, text in (("kvm_intel", intel), ("kvm_amd", amd)):
        path = tmp_path / name
        if text is not None:
            path.write_text(text)
        else:
            # Absent, not stale: a test re-seams the same tmp_path.
            path.unlink(missing_ok=True)
        params.append(path)
    monkeypatch.setattr(doctor_mod.kvm, "KVM_NESTED_PARAMS", tuple(params))


def test_host_nested_support_reads_the_vendor_module_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """#1140: x86_64 publishes the switch as the vendor module's
    ``nested`` parameter. ``Y`` on either vendor is on, ``N`` is
    off, and no readable file, or a value that is not a boolean,
    is unknown (never a false "does not nest")."""
    nested_seam(monkeypatch, tmp_path, intel="Y\n")
    assert host_nested_support() == NESTED_ON
    nested_seam(monkeypatch, tmp_path, intel="N\n", amd=None)
    assert host_nested_support() == NESTED_OFF
    nested_seam(monkeypatch, tmp_path, amd="y\n")
    assert host_nested_support() == NESTED_ON
    nested_seam(monkeypatch, tmp_path)
    assert host_nested_support() == NESTED_UNKNOWN
    nested_seam(monkeypatch, tmp_path, intel="1\n")
    assert host_nested_support() == NESTED_UNKNOWN
    nested_seam(monkeypatch, tmp_path, intel="\n")
    assert host_nested_support() == NESTED_UNKNOWN


def test_host_nested_support_is_unknown_off_x86_64(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """aarch64 publishes no switch of its own, and neither does
    another platform: the answer stays unknown rather than a
    guess, whatever files the seam would otherwise read."""
    nested_seam(monkeypatch, tmp_path, machine="aarch64", intel="Y\n")
    assert host_nested_support() == NESTED_UNKNOWN
    nested_seam(monkeypatch, tmp_path, platform="darwin", intel="Y\n")
    assert host_nested_support() == NESTED_UNKNOWN


def test_the_nested_row_stays_off_while_the_setting_is_off() -> None:
    """Nothing to verify while ``MSKSD_NESTED`` is off: no row,
    and no read of the host."""
    assert nested_result(False) is None


def test_the_nested_row_is_green_when_the_host_nests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    nested_seam(monkeypatch, tmp_path, intel="Y\n")
    result = nested_result(True)
    assert result is not None and result.ok
    assert result.name == "MSKSD_NESTED"


def test_the_nested_row_warns_when_the_host_cannot_nest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The silent no-op (#1140): a host whose KVM does not nest
    still boots every workspace, without VMX/SVM, so the row
    warns and names the module option that turns nesting on."""
    nested_seam(monkeypatch, tmp_path, intel="N\n")
    result = nested_result(True)
    assert result is not None and not result.ok
    assert result.is_warning
    assert "nested=1" in result.hint


def test_the_nested_row_asks_for_a_readable_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """An x86_64 host whose switch no read answers for (the
    module is not loaded, /sys is masked) cannot say: the row
    says so and asks for the module and a visible /sys. Another
    machine publishes no switch to read, so it earns no row."""
    nested_seam(monkeypatch, tmp_path)
    result = nested_result(True)
    assert result is not None and not result.ok
    assert result.is_warning
    assert "kvm_intel" in result.message
    assert "/sys/module" in result.hint
    nested_seam(monkeypatch, tmp_path, machine="aarch64")
    assert nested_result(True) is None


def test_run_doctor_carries_the_nested_row_only_while_the_setting_is_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The composition: the default report carries no MSKSD_NESTED
    row; ``VmmSettings(nested=True)`` adds it, graded by the
    host's answer."""
    nested_seam(monkeypatch, tmp_path, intel="N\n")
    names = [result.name for result in run_doctor(Settings()).results]
    assert "MSKSD_NESTED" not in names
    settings = Settings(vmm=VmmSettings(nested=True))
    rows = [
        result
        for result in run_doctor(settings).results
        if result.name == "MSKSD_NESTED"
    ]
    assert len(rows) == 1 and rows[0].is_warning


def test_the_kvm_row_passes_for_a_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kvm_seam(monkeypatch)
    result = kvm_access_result("apt")
    assert result.name == "/dev/kvm"
    assert result.ok and "op in kvm" in result.message


def test_the_kvm_row_passes_when_the_primary_group_is_kvm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Primary-group membership counts (the #555 posture): the
    session carries the gid as its primary, the supplementary
    list stays empty."""
    kvm_seam(monkeypatch)
    monkeypatch.setattr(doctor_mod.os, "getgroups", lambda: [])
    monkeypatch.setattr(doctor_mod.os, "getgid", lambda: 108)
    result = kvm_access_result("apt")
    assert result.ok and "op in kvm" in result.message


def test_the_kvm_row_errors_when_the_user_is_not_a_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kvm_seam(monkeypatch, member=False)
    result = kvm_access_result("apt")
    assert result.ok is False and result.is_warning is False
    assert "op is not in the kvm group" in result.message
    assert result.hint == "sudo adduser op kvm"


def test_the_kvm_group_add_hint_matches_the_manager() -> None:
    assert group_add_hint("op", "kvm", "dnf") == "sudo usermod -aG kvm op"
    assert group_add_hint("op", "kvm", "zypper") == "sudo usermod -aG kvm op"
    assert group_add_hint("op", "kvm", "pacman") == ("sudo gpasswd -a op kvm")
    assert group_add_hint("op", "kvm", "apk") == "sudo addgroup op kvm"
    # No manager detected falls back to the Debian form — the
    # documented deployment host.
    assert group_add_hint("op", "kvm", None) == "sudo adduser op kvm"


def test_the_kvm_row_names_a_session_that_predates_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The database says member, the live session says no — the
    group landed after this login, and a daemon started from the
    session still meets EACCES (#559's second acceptance)."""
    kvm_seam(monkeypatch, session_carries=False)
    result = kvm_access_result("apt")
    assert result.ok is False and result.is_warning is False
    assert "predates the membership" in result.message
    assert "newgrp kvm" in result.hint


def test_a_sudo_lifted_run_stands_on_the_database_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A root session cannot speak for the daemon user's login:
    the live-group line stays off, and the database's yes passes
    even though root's own groups lack the gid."""
    kvm_seam(monkeypatch, session_carries=False, sudo_lifted=True)
    result = kvm_access_result("apt")
    assert result.ok and "op in kvm" in result.message


def test_the_kvm_row_names_the_missing_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host without /dev/kvm (a VM without nested virt) reports
    the node's absence — its own message, never a group
    failure."""
    kvm_seam(monkeypatch)
    monkeypatch.setattr(doctor_mod.os.path, "exists", lambda path: False)
    result = kvm_access_result("apt")
    assert result.ok is False
    assert "/dev/kvm is absent" in result.message
    assert "group" not in result.message
    assert result.hint == "sudo apt install qemu-kvm"


def test_the_kvm_row_names_the_missing_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kvm_seam(monkeypatch)
    patch_phase(monkeypatch, "group_present", lambda name: False)
    result = kvm_access_result("apt")
    assert result.ok is False
    assert "kvm group is absent" in result.message
    assert result.hint == "sudo apt install qemu-kvm"


def test_run_doctor_carries_the_kvm_row_on_linux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row rides beside the cloud-hypervisor check — the VMM
    opens the node the group gates (#559)."""
    all_found(monkeypatch)
    kvm_seam(monkeypatch)
    report = run_doctor(Settings())
    names = [r.name for r in report.results]
    assert "/dev/kvm" in names
    assert names.index("/dev/kvm") == names.index("cloud-hypervisor") + 1


def test_run_doctor_off_linux_skips_the_kvm_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row is Linux-only like the consent stack (#542):
    /dev/kvm is a Linux node, and the group-add commands the row
    hints at prescribe Linux ones elsewhere."""
    all_found(monkeypatch)
    kvm_seam(monkeypatch)
    monkeypatch.setattr(doctor_mod.sys, "platform", "darwin")
    report = run_doctor(Settings())
    assert "/dev/kvm" not in {r.name for r in report.results}


# ---------------------------------------------------------------------------
# The check set
# ---------------------------------------------------------------------------


def probes_ok(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
    """A green probe answer: every binary answers, tmux reports
    3.4, virtiofsd reports a floor-clearing version."""
    if cmd[0].endswith("tmux"):
        return (0, "tmux 3.4", "")
    if cmd[0].endswith("virtiofsd"):
        return (0, "virtiofsd 1.13.3", "")
    return (0, "lib x", "OpenSSH_x")


def all_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every binary on PATH, every probe green, libraries present."""
    monkeypatch.setattr(
        doctor_mod.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name else None,
    )
    patch_phase(monkeypatch, "run", probes_ok)


def test_run_doctor_grades_and_settings_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    all_found(monkeypatch)
    kvm_seam(monkeypatch)  # the kvm row's answer is host state
    settings = Settings(vmm=VmmSettings(mkisofs="xmkisofs"))
    report = run_doctor(settings)
    names = {r.name for r in report.results}
    assert "xmkisofs" in names  # the settings name, not the default
    assert report.passed is True
    # The error-grade rows: daemon core paths, both libraries and
    # the tmux floor included.
    assert {
        "cloud-hypervisor",
        "mkfs.ext4",
        "nft",
        "conntrack",
        "qemu-img",
        "libnetfilter_queue",
        "libnfnetlink",
        "nfq-binding",
        "tmux",
    } <= names


def test_a_missing_vmm_report_prints_the_install_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cloud-hypervisor miss names the fix the operator can
    paste: the three commands the static release needs, in the
    result list and in the closing error block (#557)."""

    def without_vmm(name):
        return None if name == "cloud-hypervisor" else f"/usr/bin/{name}"

    monkeypatch.setattr(doctor_mod.shutil, "which", without_vmm)
    # a host whose admin dirs really carry the VMM must not
    # rescue the miss (the landed /usr/local/bin copy shows under
    # a symlinked /usr/local/sbin); the extension stays out
    patch_phase(monkeypatch, "admin_dir_candidate", lambda name: None)
    patch_phase(monkeypatch, "run", probes_ok)
    patch_phase(monkeypatch, "detect_package_manager", lambda: "apt")
    report = run_doctor(Settings())
    assert any(
        r.name == "cloud-hypervisor" for r in report.errors
    )  # the miss is error-grade: the daemon execs the VMM
    text = format_report(report)
    vmm_asset, remote_asset = cloud_hypervisor_assets(os.uname().machine)
    assert "    Run:  curl -LO " in text
    assert (
        f"          sudo install -m755 {vmm_asset}"
        " /usr/local/bin/cloud-hypervisor" in text
    )
    assert (
        f"          sudo install -m755 {remote_asset}"
        " /usr/local/bin/ch-remote" in text
    )
    assert text.count("curl -LO ") == 4  # two assets, row and block


def test_path_note_hints_the_distros_own_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The relogin hint names the setup tool os-release identifies
    (#635): the Debian and Fedora entries by name, and a distro
    neither targets keeps the export alone."""
    release = tmp_path / "os-release"

    def distro(identifier: str) -> None:
        release.write_text(f"ID={identifier}\n")
        monkeypatch.setattr(hostsetup_mod.util, "OS_RELEASE", str(release))

    distro("fedora")
    assert "(msks-setup-fedora-host adds" in doctor_mod.path_note_result().hint
    distro("fedora-asahi-remix")
    assert "(msks-setup-fedora-host adds" in doctor_mod.path_note_result().hint
    distro("debian")
    assert "(msks-setup-debian-host adds" in doctor_mod.path_note_result().hint
    distro("ubuntu")
    assert "(msks-setup-debian-host adds" in doctor_mod.path_note_result().hint
    distro("linuxmint")
    assert "(msks-setup-debian-host adds" in doctor_mod.path_note_result().hint
    distro("arch")
    assert doctor_mod.path_note_result().hint == (
        "log out and back in, or export PATH=$PATH:/usr/sbin:/sbin"
    )


def test_run_doctor_carries_the_apple_kvm_row_where_it_applies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The wiring (#649, tightened by #664): when cpu0's MIDR
    names Apple and the kernel's KVM runs in NV mode, the full
    run carries the apple-kvm warning and the report still
    passes. The seam pins the platform, the machine, the MIDR,
    and the NV-mode markers, so the row fires identically on
    x86_64 CI and on an Apple dev machine — where the unseamed
    row would otherwise cover this line only by host accident."""
    all_found(monkeypatch)
    kvm_seam(monkeypatch)
    apple_seam(
        monkeypatch,
        tmp_path,
        "0x00000000612f0430",
        cmdline="BOOT_IMAGE=/vmlinuz kvm-arm.mode=nested",
    )
    report = run_doctor(Settings())
    names = {result.name for result in report.warnings}
    assert "apple-kvm" in names
    assert report.passed is True  # the warning does not fail the run


def test_run_doctor_warning_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(
        doctor_mod.shutil,
        "which",
        lambda name: None if name in {"ssh", "rsync"} else f"/usr/bin/{name}",
    )
    # a host whose /usr/sbin really carries the pair must not
    # rescue the miss (the daemon-shaped extension stays out)
    patch_phase(monkeypatch, "admin_dir_candidate", lambda name: None)
    patch_phase(monkeypatch, "run", probes_ok)
    kvm_seam(monkeypatch)  # the kvm row's answer is host state
    systemd_seam(monkeypatch, tmp_path)  # #1080's rows green
    # The apple-kvm row reads cpu0's MIDR — real host state on an
    # Apple dev machine; the full-run tests pin it off so the
    # report is the same on every host.
    patch_phase(monkeypatch, "MIDR_EL1", pathlib.Path("/nonexistent-midr"))
    report = run_doctor(Settings())
    warn_names = {r.name for r in report.warnings}
    assert warn_names == {"ssh", "rsync"}
    assert report.passed is True  # warnings do not fail the run


def test_run_doctor_error_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        doctor_mod.shutil,
        "which",
        lambda name: None if name == "nft" else f"/usr/bin/{name}",
    )
    # The daemon-shaped extension stays out: a host whose /usr/sbin
    # really carries nft (CI runners) must not rescue the miss.
    patch_phase(monkeypatch, "admin_dir_candidate", lambda name: None)
    kvm_seam(monkeypatch)  # the kvm row's answer is host state
    patch_phase(monkeypatch, "run", probes_ok)
    report = run_doctor(Settings())
    assert report.passed is False
    assert [r.name for r in report.errors] == ["nft"]


# ---------------------------------------------------------------------------
# Settings resolution and the entry
# ---------------------------------------------------------------------------


def test_settings_for_doctor_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings()
    patch_phase(
        monkeypatch, "load_settings", lambda config, unit_env=None: settings
    )
    assert settings_for_doctor("x.yaml") == (settings, None)


def test_settings_for_doctor_default_path_miss_is_silent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """#1227: a missing default-path file is the normal state of a
    host whose setup wrote none. Doctor reads env plus defaults
    through the real resolver and writes nothing."""
    monkeypatch.setenv("MSKSD_CONFIG_DIR", str(tmp_path))
    settings, notice = settings_for_doctor(None)
    assert notice is None
    assert settings == Settings.from_env()
    assert list(tmp_path.iterdir()) == []


def test_settings_for_doctor_broken_default_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A default config that exists but will not load is a finding:
    # doctor would otherwise go green over names the daemon refuses.
    def refuse(config, unit_env=None):
        raise ValueError("bad yaml at line 3")

    patch_phase(monkeypatch, "load_settings", refuse)
    settings, notice = settings_for_doctor(None)
    assert notice is not None and notice.is_warning
    assert "bad yaml" in notice.message


def test_settings_for_doctor_explicit_failure_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(config, unit_env=None):
        raise ValueError("bad yaml")

    patch_phase(monkeypatch, "load_settings", refuse)
    settings, notice = settings_for_doctor("/tmp/msksd.yaml")
    assert notice is not None and notice.is_warning
    assert "bad yaml" in notice.message


def test_doctor_main_exit_codes_and_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture,
) -> None:
    all_found(monkeypatch)
    kvm_seam(monkeypatch)  # the kvm row's answer is host state
    # Ditto the apple-kvm row's MIDR: pinned off so the check
    # count (20) holds on Apple dev machines, and the system
    # deployment's rows seam green (#1080).
    patch_phase(monkeypatch, "MIDR_EL1", pathlib.Path("/nonexistent-midr"))
    systemd_seam(monkeypatch, tmp_path)
    patch_phase(
        monkeypatch, "load_settings", lambda config, unit_env=None: Settings()
    )
    assert doctor_main(None) == 0
    out = capsys.readouterr().out
    assert "msksd doctor" in out
    assert "All 20 checks passed." in out


def test_doctor_main_appends_config_notice(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    all_found(monkeypatch)
    kvm_seam(monkeypatch)  # the kvm row's answer is host state
    patch_phase(
        monkeypatch,
        "load_settings",
        lambda config, unit_env=None: (_ for _ in ()).throw(
            ValueError("boom")
        ),
    )
    assert doctor_main("/tmp/msksd.yaml") == 0  # a warning still passes
    out = capsys.readouterr().out
    assert "config load failed (boom)" in out


def test_doctor_main_error_exits_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(doctor_mod.shutil, "which", lambda name: None)
    patch_phase(monkeypatch, "run", lambda cmd, timeout=10.0: (1, "", "no"))
    patch_phase(
        monkeypatch, "load_settings", lambda config, unit_env=None: Settings()
    )
    assert doctor_main(None) == 1


# ---------------------------------------------------------------------------
# Report formatting
# ---------------------------------------------------------------------------


def test_append_result_with_and_without_hint() -> None:
    lines: list[str] = []
    append_result(lines, ok("a"))
    append_result(
        lines,
        CheckResult(name="b", ok=False, message="gone", hint="install b"),
    )
    assert lines == ["  ✓ a: a ok", "  ✗ b: gone", "    Run:  install b"]


def test_append_failure_block_skips_empty() -> None:
    lines: list[str] = []
    append_failure_block(lines, [], "✗", "Errors:")
    assert lines == []


def test_a_multiline_hint_aligns_its_commands() -> None:
    """An upstream hint is a command sequence — the first line
    carries the Run: label, the rest align beneath it so the
    block pastes as written (#557), in the result list and in the
    closing failure block alike."""
    result = CheckResult(
        name="cloud-hypervisor",
        ok=False,
        message="missing",
        hint="curl -LO url\ntar -xf t\nsudo install -m755 x y /usr/local/bin/",
    )
    lines: list[str] = []
    append_result(lines, result)
    assert lines == [
        "  ✗ cloud-hypervisor: missing",
        "    Run:  curl -LO url",
        "          tar -xf t",
        "          sudo install -m755 x y /usr/local/bin/",
    ]
    block: list[str] = []
    append_failure_block(
        block,
        [
            CheckResult(
                name="cloud-hypervisor",
                ok=False,
                message="missing",
                hint="curl -LO url\ntar -xf t",
            )
        ],
        "✗",
        "Errors:",
    )
    assert "    Run:  curl -LO url" in block
    assert "          tar -xf t" in block


def test_format_report_all_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_phase(monkeypatch, "detect_package_manager", lambda: "apt")
    report = DoctorReport([ok("a"), ok("b")])
    assert "All 2 checks passed." in format_report(report)


def test_format_report_counts_and_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_phase(monkeypatch, "detect_package_manager", lambda: None)
    report = DoctorReport(
        [
            ok("a"),
            warn("b"),
            err("c"),
            CheckResult(name="d", ok=False, message="bad d", hint="fix d"),
        ]
    )
    text = format_report(report)
    assert "1 passed, 2 errors, 1 warning" in text
    assert "(none detected)" in text
    assert "Errors (the daemon needs these):" in text
    assert "Warnings (degraded paths, not core):" in text
    # The failure block repeats each miss with its fix.
    assert "✗ c: c bad" in text
    assert "Run:  fix d" in text


def test_format_report_errors_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_phase(monkeypatch, "detect_package_manager", lambda: "apt")
    report = DoctorReport([ok("a"), err("c")])
    text = format_report(report)
    assert "1 passed, 1 error" in text
    assert "Warnings" not in text


# ---------------------------------------------------------------------------
# Entry-point dispatch (msksd doctor / serve)
# ---------------------------------------------------------------------------


def test_parser_accepts_flags_before_and_after_subcommand() -> None:
    parser = main_mod.build_parser()
    # bpo-9351 pin: a value the main parser consumed survives the
    # serve subparser applying its own defaults.
    args = parser.parse_args(["--config=none", "serve"])
    assert args.command == "serve" and args.config == "none"
    args = parser.parse_args(["serve", "--config=none", "--no-tls"])
    assert args.config == "none" and args.no_tls is True
    # The bare invocation keeps every legacy flag.
    args = parser.parse_args(["--no-tls"])
    assert args.command is None and args.no_tls is True
    # A parse that saw no flags leaves SUPPRESS gaps; main() fills
    # them (the serve dispatch tests pin that path).
    args = parser.parse_args([])
    assert args.command is None
    assert not hasattr(args, "config")


def test_version_on_every_parser(
    capsys: pytest.CaptureFixture,
) -> None:
    parser = main_mod.build_parser()
    for argv in (
        ["--version"],
        ["serve", "--version"],
        ["doctor", "--version"],
    ):
        with pytest.raises(SystemExit) as excinfo:
            parser.parse_args(argv)
        assert excinfo.value.code == 0
        assert __version__ in capsys.readouterr().out


def test_doctor_rejects_serve_flags() -> None:
    parser = main_mod.build_parser()
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["doctor", "--no-tls"])
    assert excinfo.value.code == 2


def test_main_dispatches_doctor(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {}

    def fake_doctor(config, as_json=False):
        calls["config"] = config
        calls["json"] = as_json
        return 7

    patch_phase(monkeypatch, "doctor_main", fake_doctor)
    assert main_mod.main(["doctor", "--config=none"]) == 7
    assert calls == {"config": "none", "json": False}


def test_main_legacy_flags_still_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = {}
    monkeypatch.setattr(main_mod, "load_settings", lambda config: Settings())
    monkeypatch.setattr(
        main_mod,
        "serve",
        lambda app, no_tls: served.update(no_tls=no_tls, app=app),
    )
    assert main_mod.main(["--no-tls", "--config=none"]) == 0
    assert served["no_tls"] is True
    assert served["app"].state.settings.server.tls_cert is None


def test_main_serve_subcommand(monkeypatch: pytest.MonkeyPatch) -> None:
    served = {}
    monkeypatch.setattr(main_mod, "load_settings", lambda config: Settings())
    monkeypatch.setattr(
        main_mod, "serve", lambda app, no_tls: served.update(no_tls=no_tls)
    )
    assert main_mod.main(["serve", "--no-tls", "--config=none"]) == 0
    assert served == {"no_tls": True}


def test_main_bare_invocation_fills_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = {}
    monkeypatch.setattr(main_mod, "load_settings", lambda config: Settings())
    monkeypatch.setattr(main_mod, "arm_tls", lambda app, no_tls: None)
    monkeypatch.setattr(
        main_mod,
        "serve",
        lambda app, no_tls: served.update(no_tls=no_tls, config="seen"),
    )
    assert main_mod.main([]) == 0
    assert served == {"no_tls": False, "config": "seen"}


def test_shared_flags_missing_values_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The SUPPRESS defaults leave gaps the entry fills in — a direct
    # parse must not see attributes the subparser never set.
    parser = argparse.ArgumentParser(parents=[main_mod.SHARED_FLAGS])
    args = parser.parse_args([])
    assert not hasattr(args, "config")


def test_doctor_json_prints_rows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``msksd doctor --json`` (#841): one document, one object per
    check with the verdict booleans and the message; the exit code
    keeps the prose report's convention."""
    import json

    rows = [
        CheckResult("good", True, "fine"),
        CheckResult("warned", False, "meh", is_warning=True),
        CheckResult("bad", False, "broken", hint="fix it"),
    ]
    patch_phase(monkeypatch, "active_unit_environment", lambda: None)
    patch_phase(
        monkeypatch,
        "run_doctor",
        lambda settings, unit_env=None: DoctorReport(rows),
    )
    patch_phase(
        monkeypatch,
        "settings_for_doctor",
        lambda config, unit_env=None: (object(), None),
    )
    rc = doctor_main(None, as_json=True)
    doc = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert doc == [
        {
            "name": "good",
            "ok": True,
            "warning": False,
            "message": "fine",
            "hint": "",
        },
        {
            "name": "warned",
            "ok": False,
            "warning": True,
            "message": "meh",
            "hint": "",
        },
        {
            "name": "bad",
            "ok": False,
            "warning": False,
            "message": "broken",
            "hint": "fix it",
        },
    ]
