"""The doctor run: the composition and the CLI.

``run_doctor`` walks every check into a report; ``doctor_main``
loads the settings and prints it, human or JSON.
"""

from __future__ import annotations

import json
import sys

from ...config import load_settings
from ...settings import Settings
from .checks import (
    check_binary,
    check_library,
    check_nfq_load,
    check_ssh,
    check_tmux,
    check_virtiofsd,
)
from .hints import detect_package_manager
from .kvm import (
    apple_silicon_kvm_result,
    kvm_access_result,
    nested_result,
)
from .probes import (
    path_note_result,
    rescued_from_admin_dirs,
    session_lacks_admin_dirs,
)
from .report import CheckResult, DoctorReport, format_report
from .systemd import (
    UnitEnvironment,
    active_unit_environment,
    daemon_env_result,
    msks_group_result,
    msks_unit_result,
    shared_socket_result,
)


def add_path_note(report: DoctorReport) -> None:
    """The relogin note (#601): a session without the admin
    directories whose tools only the daemon-shaped probe found —
    every row the daemon will exec reads green, and the operator
    learns why their own shell cannot type the same names."""
    if session_lacks_admin_dirs() and any(
        rescued_from_admin_dirs(result.name)
        for result in report.results
        if result.ok
    ):
        report.add(path_note_result())


def adopted_ld_library_path(
    unit_env: UnitEnvironment | None,
) -> str | None:
    """The unit's library path when doctor holds one (#1339), or
    None when it holds none."""
    if unit_env is None:
        return None
    return unit_env.ld_library_path


def add_linux_system_rows(
    report: DoctorReport, manager: str | None, nested: bool
) -> None:
    """The Linux-only system rows. The /dev/kvm group gate rides
    beside the VMM that opens it — Linux-only like the
    consent-stack rows (#542): /dev/kvm is a Linux node, and every
    group-add command the row can hint at prescribes one on
    another platform. The nested switch (#1140) rides the same
    gate: the row exists only while MSKSD_NESTED is on, and reads
    the host's KVM the way the kvm row reads its node. The system
    deployment's rows (#1080): the access group with the caller's
    grant, the msksd unit's state, the shared socket — systemd
    and /run/msks are Linux surfaces, and warning grade: a daemon
    serving TCP alone stays green without them."""
    report.add(kvm_access_result(manager))
    apple_kvm = apple_silicon_kvm_result()
    if apple_kvm is not None:
        report.add(apple_kvm)
    row = nested_result(nested)
    if row is not None:
        report.add(row)
    report.add(msks_group_result(manager))
    report.add(msks_unit_result())
    report.add(shared_socket_result())


def add_library_rows(
    report: DoctorReport, manager: str | None, ld_library_path: str | None
) -> None:
    """The two consent-stack library rows, Linux-only: their
    install candidates on other platforms are Linux-only packages
    (Homebrew's formulae above all), so the rows would prescribe
    installs that cannot work — the binding row carries the
    platform contract (#542). The load probes run under the
    adopted unit library path (#1339)."""
    report.add(check_library("libnetfilter_queue", manager, ld_library_path))
    report.add(check_library("libnfnetlink", manager, ld_library_path))


def run_doctor(
    settings: Settings,
    unit_env: UnitEnvironment | None = None,
) -> DoctorReport:
    """Run every check against one settings set, return the
    report. *unit_env* names the active unit's own facts the
    rows read (#1339): its context row comes first, and its
    LD_LIBRARY_PATH carries the library probes."""
    report = DoctorReport()
    manager = detect_package_manager()
    vmm = settings.vmm
    net = settings.net
    ld_library_path = adopted_ld_library_path(unit_env)
    if unit_env is not None:
        report.add(daemon_env_result(unit_env))

    # Error grade: the daemon execs each of these on its core paths.
    report.add(
        check_binary(
            vmm.cloud_hypervisor,
            [vmm.cloud_hypervisor, "--version"],
            manager,
            use="the VMM behind the local backend (#1)",
        )
    )
    if sys.platform == "linux":
        add_linux_system_rows(report, manager, vmm.nested)
    report.add(
        check_binary(
            vmm.mkfs_ext4,
            [vmm.mkfs_ext4, "-V"],
            manager,
            use="builds each workspace volume",
        )
    )
    report.add(
        # resize2fs answers every flag with a mutation or a usage
        # error; PATH presence is the honest probe.
        check_binary(vmm.resize2fs, [], manager, use="grows volumes (#184)")
    )
    report.add(
        check_binary(
            vmm.e2fsck,
            [vmm.e2fsck, "-V"],
            manager,
            use="checks volumes before a resize (#184)",
        )
    )
    report.add(
        check_binary(
            vmm.mkisofs,
            [vmm.mkisofs, "--version"],
            manager,
            use="packs the cidata seed disk (#41)",
        )
    )
    report.add(
        check_binary(
            net.ip_tool,
            [net.ip_tool, "-V"],
            manager,
            use="taps and addresses for each workspace",
        )
    )
    report.add(
        check_binary(
            net.nft_tool,
            [net.nft_tool, "--version"],
            manager,
            use="egress chains and NAT (#52)",
        )
    )
    report.add(
        check_binary(
            net.conntrack_tool,
            [net.conntrack_tool, "--version"],
            manager,
            use="kills a revoked destination's established flows (#52)",
        )
    )
    report.add(
        check_binary(
            vmm.qemu_img,
            [vmm.qemu_img, "--version"],
            manager,
            use="builds the root overlay and probes volume formats",
        )
    )
    if sys.platform == "linux":
        add_library_rows(report, manager, ld_library_path)
    # Off Linux the two library rows stay off the report: their
    # install candidates there are Linux-only packages (Homebrew's
    # formulae above all), so the rows would prescribe installs
    # that cannot work. The binding row below carries the
    # platform contract (#542).
    report.add(check_nfq_load(manager, ld_library_path))
    report.add(check_tmux(manager))

    # Warning grade: the client-side tools the documented
    # workflows run over `msks forward` — the ssh client and the
    # host rsync it drives. The daemon itself runs without them,
    # so a miss warns instead of failing the run.
    report.add(check_ssh(manager))
    report.add(
        check_binary(
            "rsync",
            ["rsync", "--version"],
            manager,
            is_warning=True,
            use="host-side sync over the forward (#110)",
        )
    )
    # Warning grade: the host-mount machinery (#620, part #622).
    # A daemon without allowed host roots never execs virtiofsd,
    # so a miss warns (it only breaks the mounts feature). The
    # check reads the VERSION, not only presence: the mounts'
    # flag set needs >= 1.13.0 (#655).
    report.add(check_virtiofsd(vmm.virtiofsd, manager))
    add_path_note(report)
    return report


# ---------------------------------------------------------------------------
# Settings resolution and the console entry
# ---------------------------------------------------------------------------


def doctor_config_path(
    config: str | None, unit_env: UnitEnvironment | None
) -> str | None:
    """The --config value doctor loads (#1339): the caller's own
    first (``none`` included — an explicit steer), then the
    active unit's own file — the daemon actually serving this
    host — then the default-path lookup a hand-started daemon
    takes. None reaches ``load_settings`` as that lookup."""
    if config is not None:
        return config
    if unit_env is not None and unit_env.config is not None:
        return unit_env.config
    return None


def settings_for_doctor(
    config: str | None,
    unit_env: UnitEnvironment | None = None,
) -> tuple[Settings, CheckResult | None]:
    """Settings that name the tools doctor checks, plus a notice.

    ``load_settings`` reads the same sources the daemon will (env
    over file over defaults, the file the resolved config names —
    the unit's own on a module host, #1339) and takes no side
    effects (#1227: the daemon generates no file, so neither
    does doctor). A missing default-path file is the normal state
    of a host whose setup wrote none and stays silent; any config
    that exists but fails to load produces a warning result
    naming the error, and the checks fall back to
    env-plus-defaults so the run still reports the host's tools.
    """
    try:
        return load_settings(doctor_config_path(config, unit_env)), None
    except Exception as exc:  # any operator config mistake, foreseen or not
        fallback = Settings.from_env()
        notice = CheckResult(
            name="config",
            ok=False,
            is_warning=True,
            message=(
                f"config load failed ({exc}); checking env/default tool names"
            ),
        )
        return fallback, notice


def adopted_environment(
    config: str | None, unit_env: UnitEnvironment | None
) -> UnitEnvironment | None:
    """The unit's facts doctor probes with (#1339): an explicit
    --config steers the settings, so the unit's own file steps
    aside while its library path stands — the loader's truth is
    the serving daemon's either way. A unit whose only fact was
    the file the step-aside dropped answers None: no fact
    survives to probe with, and the context row stays off the
    report rather than naming an environment the run did not
    read."""
    if unit_env is None or config is None or unit_env.config is None:
        return unit_env
    if unit_env.ld_library_path is None:
        return None
    return UnitEnvironment(ld_library_path=unit_env.ld_library_path)


def doctor_main(config: str | None, as_json: bool = False) -> int:
    """Run all checks, print the report, return the exit code.
    ``--json`` prints the rows as one document (#841) — the same
    verdicts, the same exit code, machine-readable."""
    unit_env = active_unit_environment()
    settings, notice = settings_for_doctor(config, unit_env)
    report = run_doctor(settings, adopted_environment(config, unit_env))
    if notice is not None:
        report.add(notice)
    if as_json:
        print(json.dumps(report_document(report), indent=2))
        return 0 if report.passed else 1
    print(format_report(report))
    return 0 if report.passed else 1


def report_document(report) -> list[dict]:
    """The report's rows as documents (#841): one per check, the
    verdict booleans and the message the prose report carries."""
    return [
        {
            "name": result.name,
            "ok": result.ok,
            "warning": bool(result.is_warning),
            "message": result.message,
            "hint": result.hint,
        }
        for result in report.results
    ]
