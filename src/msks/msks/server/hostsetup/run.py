"""The orchestration: the setup and uninstall runs, the CLIs.

The phase order the docstring's numbered pieces describe, the
summaries both runs end with, and the argument parser and
``main`` the entry points call — plus the .deb's maintainer
half (#1513): the configure/stop/disable verbs the package's
postinst and prerm shells exec over the venv's
``msks-deb-postinst`` console script, over the same phase
functions the wrapper's runs call (#1512's shared path).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .profile import HostProfile

from .configfile import kept_config_note, land_config_file
from .helper import drop_helper, file_stat, install_helper
from .kernel import (
    CONSENT_MODULES,
    LOADED,
    MODULES,
    MODULES_FILE,
    SYSCTL_FILE,
    drop_modules_file,
    drop_sysctl,
    land_modules,
    land_sysctl,
)
from .links import drop_client_link, link_client
from .packages import (
    drop_cloud_hypervisor,
    install_cloud_hypervisor,
    install_packages,
    missing_packages,
    missing_soname_packages,
    present_packages,
)
from .profile import (
    DEBIAN_PROFILE,
    HostProfile,
    drop_user_path,
    land_user_path,
)
from .unit import (
    UNIT_NAME,
    install_service,
    load_unit,
    service_note,
    start_unit,
    stop_unit,
    systemctl,
    systemd_manages,
    uninstall_service,
)
from .users import (
    ACCESS_GROUP,
    DAEMON_USER,
    ensure_accounts,
    ensure_kvm_membership,
    executing_user,
    group_gid,
    group_present,
    kept_state_note,
    remove_accounts,
    remove_kvm_membership,
    uplink,
)
from .util import (
    HostSetupError,
    am_root,
    chmod_path,
    chown_path,
    invoked_as,
    os_release_id,
    os_release_version_id,
    say,
    version_tuple,
    which,
)
from .venv import drop_venv, install_venv
from .wrapper import (
    CAPS,
    WRAPPER,
    drop_wrapper,
    install_wrapper,
    wrapper_ambient_proof,
)


def version_meets_floor(
    host: tuple[int, ...] | None, floor: tuple[int, ...] | None
) -> bool:
    """Whether the host's version is known and at or above the
    floor. An unknown version on either side meets nothing: a
    floor that does not parse is a floor no host can prove, and a
    host that reports no VERSION_ID cannot prove anything."""
    return host is not None and floor is not None and host >= floor


def refuse_below_floor(profile: HostProfile, release: str) -> None:
    """The archive floor (#639): a floored ID under its minimum
    VERSION_ID is refused with the floor named — the release's
    archive lacks packages the setup installs."""
    floor = profile.version_floors.get(release)
    if floor is None:
        return
    if not version_meets_floor(
        version_tuple(os_release_version_id()), version_tuple(floor)
    ):
        raise HostSetupError(
            f"this tool targets {release} {floor} or newer hosts — "
            f"older releases lack packages the setup installs "
            f"(os-release says "
            f"'{os_release_version_id() or 'unknown'}')"
        )


def check_root_and_platform(
    profile: HostProfile = DEBIAN_PROFILE,
) -> None:
    """The refusals that precede every side effect."""
    if not am_root():
        raise HostSetupError(f"run me as root (sudo {invoked_as()})")
    release = os_release_id()
    if release not in profile.os_ids:
        raise HostSetupError(
            f"this tool targets {profile.label} hosts "
            f"(os-release says '{release or 'unknown'}')"
        )
    refuse_below_floor(profile, release)


def consent_line(states: dict[str, str]) -> str:
    """The summary's consent verdict: interactive egress consent
    needs every consent module loaded (#550)."""
    missing = [
        module for module in CONSENT_MODULES if states.get(module) != LOADED
    ]
    if not missing:
        return "interactive egress consent available"
    return (
        "interactive egress consent UNAVAILABLE on this kernel — "
        f"missing: {', '.join(missing)}"
    )


def summary(
    ambient: str,
    accounts: str,
    states: dict[str, str],
    kvm: str,
    service: str,
    uplink_name: str,
    login_path: str = "",
    client_link: str = "",
    venv: str = "",
    helper: str = "",
    *,
    config: str,
    profile: HostProfile = DEBIAN_PROFILE,
) -> None:
    say(profile.tool, "done —")
    grant = f"0750 root:{ACCESS_GROUP}"
    print(f"  wrapper:    {WRAPPER} (setpriv, {CAPS}+ep, {grant})")
    print(f"               dev-daemon use: DEV_CAPS={WRAPPER} msks-dev")
    print(f"  helper:     {helper}")
    print(f"  account:    {accounts}")
    print(f"  venv:       {venv}")
    print(f"  forwarding: net.ipv4.ip_forward=1 ({SYSCTL_FILE}, active now)")
    print(f"  modules:    {MODULES_FILE} ({','.join(MODULES)})")
    print(
        f"  tools:      ip={which('ip')} nft={which('nft')} "
        f"conntrack={which('conntrack')}"
    )
    print(f"  /dev/kvm:   {kvm}")
    print(f"  login PATH: {login_path}")
    print(f"  client:     {client_link}")
    print(f"  consent:    {consent_line(states)}")
    print(
        "  uplink:     point the daemon at this host's default-route "
        "interface (MSKSD_EGRESS_UPLINK, or DEV_UPLINK for "
        f"msks-dev): {uplink_name or 'none found'}"
    )
    print(f"  service:    {service}")
    if "started" in service:
        print(
            "               members of the msks group connect token-free "
            "(#1093): /run/msks/msksd.sock"
        )
    print(f"  config:     {config}")


def run_setup(
    service: bool = True,
    profile: HostProfile = DEBIAN_PROFILE,
    wheel: str | None = None,
) -> None:
    """Every phase in order; the first refusal stops the run. The
    venv phase (#1118) lands first — every later phase resolves
    against /opt/msks/venv — then the profile's admin PATH (sudo
    can strip /usr/sbin, where setcap and friends live) holds for
    the run and is restored after it."""
    saved = os.environ.get("PATH", "")
    os.environ["PATH"] = profile.admin_path + ":" + saved
    try:
        check_root_and_platform(profile)
        venv_note = install_venv(wheel, profile)
        missing = list(
            dict.fromkeys(
                missing_packages(profile) + missing_soname_packages(profile)
            )
        )
        if missing:
            install_packages(missing, profile)
        user, uid, gid, home = executing_user()
        accounts_note = ensure_accounts(user, profile)
        install_wrapper()
        ambient = wrapper_ambient_proof()
        say(
            profile.tool,
            f"wrapper {WRAPPER} carries {CAPS}+ep (CapAmb {ambient})",
        )
        # The helper phase lands after the accounts (its msksd
        # group) and the packages (the virtiofsd its proof
        # compares against), and before the service starts: a
        # daemon the unit brings up finds the install in place
        # (#1261).
        helper_note = install_helper(profile)
        land_sysctl()
        states = land_modules(profile)
        the_uplink = uplink()
        kvm_note, _kvm_added = ensure_kvm_membership(user, profile)
        path_note = land_user_path(home, uid, gid, profile)
        # The config file lands before the service starts: the unit's
        # bare msksd reads it on its first start (#1227).
        config_note = land_config_file()
        service_note = (
            install_service(the_uplink, profile)
            if service
            else "skipped (--no-service)"
        )
        client_link = link_client()
        summary(
            ambient,
            accounts_note,
            states,
            kvm_note,
            service_note,
            the_uplink,
            login_path=path_note,
            client_link=client_link,
            venv=venv_note,
            helper=helper_note,
            config=config_note,
            profile=profile,
        )
        # The VMM lands last and after the summary: it is the one
        # phase that needs the open internet (a host behind an
        # egress policy that passes the Debian mirror but not
        # github.com still gets every other piece), and its
        # refusal names the manual install the Installation
        # chapter documents.
        vmm = install_cloud_hypervisor()
        if vmm is not None:
            say(
                profile.tool,
                f"cloud-hypervisor: landed {vmm} (upstream static release)",
            )
    finally:
        os.environ["PATH"] = saved


def uninstall_summary(
    service: str,
    accounts: str,
    forwarding: str,
    modules: str,
    wrapper: str,
    kvm: str,
    login_path: str,
    vmm: str,
    packages: list[str],
    client_link: str = "",
    state: str = "",
    venv: str = "",
    helper: str = "",
    *,
    config: str,
    profile: HostProfile = DEBIAN_PROFILE,
) -> None:
    """The uninstall summary: every piece the run removed, in the
    install summary's shape, plus the kept lines — /var/lib/msksd
    with its size (#1118), the daemon's config file, and the
    dependency packages, which
    stay for the operator to remove himself when nothing else
    uses them."""
    say(profile.tool, "done —")
    print(f"  service:    {service}")
    print(f"  config:     {config}")
    print(f"  account:    {accounts}")
    print(f"  state:      {state}")
    print(f"  forwarding: {forwarding}")
    print(f"  modules:    {modules}")
    print(f"  wrapper:    {wrapper}")
    print(f"  helper:     {helper}")
    print(f"  /dev/kvm:   {kvm}")
    print(f"  login PATH: {login_path}")
    print(f"  client:     {client_link}")
    print(f"  venv:       {venv}")
    print(f"  VMM:        {vmm}")
    if not packages:
        print("  packages:   none of the msks dependency packages are present")
        return
    print(
        "  packages:   the msks dependency packages stay installed; "
        "remove the ones present yourself when nothing else uses them:"
    )
    print(f"               {' '.join([*profile.remove_command, *packages])}")


def run_uninstall(
    service: bool = True, profile: HostProfile = DEBIAN_PROFILE
) -> None:
    """The setup's mirror (#604), in teardown order: the service
    stops first — the accounts and caps it ran under leave next
    — then every host piece leaves (the /opt/msks venv with
    them, #1118), and the summary names the dependency packages
    for the operator's own package-manager call and the kept
    state directory with its size. The first refusal stops the
    run, the install run's rule."""
    saved = os.environ.get("PATH", "")
    os.environ["PATH"] = profile.admin_path + ":" + saved
    try:
        check_root_and_platform(profile)
        user, uid, gid, home = executing_user()
        service_note = (
            uninstall_service(profile) if service else "skipped (--no-service)"
        )
        accounts_note = remove_accounts(user, profile)
        forwarding = drop_sysctl(profile)
        modules = drop_modules_file()
        config_note = kept_config_note()
        wrapper = drop_wrapper()
        helper_note = drop_helper()
        kvm = remove_kvm_membership(user, profile)
        login_path = drop_user_path(home, uid, gid, profile)
        client_link = drop_client_link()
        venv_note = drop_venv()
        vmm = drop_cloud_hypervisor()
        uninstall_summary(
            service_note,
            accounts_note,
            forwarding,
            modules,
            wrapper,
            kvm,
            login_path,
            vmm,
            present_packages(profile),
            client_link=client_link,
            state=kept_state_note(),
            venv=venv_note,
            helper=helper_note,
            config=config_note,
            profile=profile,
        )
    finally:
        os.environ["PATH"] = saved


def parse_args(
    argv: list[str] | None, profile: HostProfile = DEBIAN_PROFILE
) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog=profile.tool,
        description=profile.description,
    )
    parser.add_argument(
        "--wheel",
        metavar="PATH",
        help="install this wheel into /opt/msks/venv instead of "
        "the PyPI release matching this tool's version (an "
        "offline or prebuilt build)",
    )
    parser.add_argument(
        "--no-service",
        action="store_true",
        help="land every host piece but the systemd unit (a "
        "container, a non-systemd init, a deployment that runs "
        "msksd its own way)",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="undo the setup (#604): stop and remove the msksd "
        "system service, remove the msksd account and the msks "
        "group, the wrapper, the owner-exec helper, the client "
        "links, the /opt/msks venv (#1118), the routing kernel "
        "files, the cloud-hypervisor binary, the kvm membership, "
        "and the profile block — /var/lib/msksd stays, "
        "/etc/msks/msksd.yaml stays, and the apt packages stay, "
        "and the summary names them",
    )
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None, profile: HostProfile = DEBIAN_PROFILE
) -> int:
    """The console entry: 0 on success, 1 on a named refusal."""
    args = parse_args(argv, profile)
    try:
        if args.uninstall and args.wheel:
            raise HostSetupError(
                "--uninstall takes no --wheel; the venv leaves with "
                "the /opt/msks tree"
            )
        if args.uninstall:
            run_uninstall(service=not args.no_service, profile=profile)
        else:
            run_setup(
                service=not args.no_service,
                profile=profile,
                wheel=args.wheel,
            )
    except HostSetupError as exc:
        print(f"{profile.tool}: {exc}", file=sys.stderr)
        return 1
    return 0


# --- the OS packages' maintainer half (#1513's .deb, #1521's
# RPM) -----------------------------------------------------------
#
# Both packages own the same static host pieces as files — the
# unit at ``/usr/lib/systemd/system/msksd.service``, the
# owner-exec helper at ``/usr/libexec/msks/virtiofsd-as``, the
# ``/opt/msks`` payload (the standalone CPython under
# ``/opt/msks/python``, the venv with the release's platform
# wheel under ``/opt/msks/venv``), and the pinned VMM at
# ``/usr/bin/cloud-hypervisor`` — and dpkg or rpm lays them
# down and takes them away. The verbs below are the dynamic
# half a package cannot ship: the same host-configuration
# phases the wrapper's runs call, non-interactive and
# idempotent, so a ``dpkg-reconfigure``, an ``apt upgrade``, or
# a ``dnf upgrade`` re-runs them safely.
#
# The state dir needs no seeding here: the unit's
# ``StateDirectory=`` creates ``/var/lib/msksd`` at first start,
# and the daemon's own first-start bootstrap mints its catalog
# and token. The egress pool needs no derivation either — one
# daemon per host takes the default pool — and the uplink
# resolves off the default route at every start: the shipped
# unit's ``ExecStartPre`` runs the resolver the package lands at
# ``/usr/libexec/msks/msksd-uplink-resolver`` (the NixOS module's
# own #1295 shape), so a default route that moves between boots
# needs no configuration change.
#
# The deb's postrm runs after dpkg removed the venv, so it is
# plain shell and owns the purge itself (the state directory and
# the generated kernel files, kernel.py's own paths); the RPM's
# %postun carries the same shape, and a removal of either
# package leaves the state directory and the config file in
# place, the remove contract both hold.

#: Where the packages lay the unit: the package's own directory,
#: read by the manager without the /etc override the wrapper's
#: write uses. The package manager removes it with the package;
#: the enablement symlink under /etc stays this module's to
#: clear (the deb prerm's ``disable``, the RPM's %preun).
PKG_UNIT_PATH = "/usr/lib/systemd/system/msksd.service"

#: Where the packages lay the owner-exec helper (#1087's binary,
#: the platform wheel's own): the policy-clean sibling of the
#: setup tools' ``/usr/local/libexec`` install, on the daemon's
#: own resolution order (fsdaemons' locations tuple). The
#: package lands it root:root 0755; the privilege —
#: root:msksd 4750 — is host state a package cannot ship, so
#: configure grants it and reads it back.
PKG_HELPER_PATH = "/usr/libexec/msks/virtiofsd-as"

#: The one the prerm's upgrade verb stops, waited out: a stop
#: stops workspaces first (the unit allows 180s), so the call
#: carries the unit's own stop allowance.
STOP_TIMEOUT = 240.0

#: The mode the helper's setuid lane needs (the wrapper's own
#: install shape): the readback compares the granted set.
HELPER_MODE = 0o4750


def helper_refusal(stat, gid: int) -> str | None:
    """Why the package-owned helper cannot serve the setuid lane
    after the grant, or None when it can: the owner triple
    first, then the mode — each refusal names its own half."""
    if stat.st_uid != 0 or stat.st_gid != gid:
        return (
            f"{PKG_HELPER_PATH} did not land root:{DAEMON_USER} — "
            "the setuid lane cannot run; reconfigure the package "
            "to regrant it"
        )
    mode = stat.st_mode & 0o7777
    if mode != HELPER_MODE:
        return (
            f"{PKG_HELPER_PATH} landed mode {mode:04o}, not "
            f"{HELPER_MODE:04o} — the setuid bit is the lane; check "
            f"the filesystem under {PKG_HELPER_PATH}"
        )
    return None


def grant_helper_privilege() -> str:
    """The helper's setuid shape over the dpkg-owned file: chown
    root:msksd, chmod 4750, then the readback — a filesystem that
    drops either leaves a lane that refuses at every cross-owner
    share, and a configure that cannot grant it fails the install
    by name. The nosuid mount check stays the wrapper's own
    (#1261): a package install cannot refuse over a mount the
    operator may remount, and the daemon names the dead lane at
    runtime. Returns the summary's line."""
    gid = group_gid(DAEMON_USER)
    if gid is None:
        raise HostSetupError(
            f"the {DAEMON_USER} group is absent — the helper's 4750 "
            "install execs by it; reconfigure the package after "
            f"creating it (groupadd -r {DAEMON_USER})"
        )
    try:
        chown_path(Path(PKG_HELPER_PATH), 0, gid)
        chmod_path(PKG_HELPER_PATH, HELPER_MODE)
        stat = file_stat(PKG_HELPER_PATH)
    except OSError as exc:
        raise HostSetupError(
            f"cannot grant the setuid shape on {PKG_HELPER_PATH} "
            f"({exc}) — the helper the package laid down is missing"
        ) from exc
    refusal = helper_refusal(stat, gid)
    if refusal is not None:
        raise HostSetupError(refusal)
    return f"{PKG_HELPER_PATH} (setuid, root:{DAEMON_USER} 4750)"


def enable_service(profile: HostProfile = DEBIAN_PROFILE) -> str:
    """The unit's enablement, in the wrapper's own shape: reload,
    enable, start. A host with no systemd manager (a container)
    or no kvm group (the unit's SupplementaryGroups names it)
    stands down with the cause named — the package is installed,
    and the operator's own manager picks the unit up. The start
    answers both landings: a fresh install starts the daemon,
    and an upgrade's pre-unpack scriptlet (the deb's prerm, the
    RPM's %pre) already stopped it, so this start lands the new
    payload."""
    if not systemd_manages():
        return (
            "skipped (no systemd manager on this host — the unit at "
            f"{PKG_UNIT_PATH} starts when one does)"
        )
    if not group_present("kvm"):
        return (
            "skipped (the kvm group is absent — the unit's "
            "SupplementaryGroups names it; install the KVM stack, "
            "then reconfigure the msks package)"
        )
    say(profile.tool, f"enabling the system unit {UNIT_NAME}")
    load_unit()
    start_unit()
    return service_note()


def stop_service() -> str:
    """The deb's prerm upgrade verb: stop the unit, waited out —
    the enablement stays, so the postinst that follows the
    unpack starts the new payload. A host with no manager has
    nothing to stop. The RPM's spec needs no twin: rpm runs the
    new package's %post before the old package's %preun, so its
    upgrade stop lives in the new package's %pre as plain
    shell."""
    if not systemd_manages():
        return "skipped (no systemd manager on this host)"
    rc, err = systemctl(["stop", UNIT_NAME], timeout=STOP_TIMEOUT)
    if rc != 0:
        raise HostSetupError(
            f"systemctl stop {UNIT_NAME} failed: {err} "
            "(journalctl -u msksd names the cause)"
        )
    return f"stopped {UNIT_NAME}"


def disable_service() -> str:
    """The removal's pre-removal verb (the deb's prerm, the
    RPM's %preun): the wrapper's own teardown call — disable and
    stop, waited out — so the enablement symlink leaves with the
    unit file the package manager removes right after."""
    if not systemd_manages():
        return "skipped (no systemd manager on this host)"
    stop_unit()
    return f"stopped and disabled {UNIT_NAME}"


def configure_package(
    profile: HostProfile = DEBIAN_PROFILE,
) -> None:
    """The post-install configure verb (the deb's postinst, the
    RPM's %post): every dynamic phase in the wrapper's own
    order, over the package's payload. The first refusal stops
    the configure (the package manager names it and holds the
    install), and every phase is idempotent, so an upgrade, a
    reconfigure, or an aborted upgrade rolled back re-runs
    safely."""
    saved = os.environ.get("PATH", "")
    os.environ["PATH"] = profile.admin_path + ":" + saved
    try:
        check_root_and_platform(profile)
        user, _uid, _gid, _home = executing_user()
        accounts_note = ensure_accounts(user, profile)
        say(profile.tool, accounts_note)
        land_sysctl()
        land_modules(profile)
        helper_note = grant_helper_privilege()
        say(profile.tool, helper_note)
        config_note = land_config_file()
        say(profile.tool, config_note)
        service_note = enable_service(profile)
        say(profile.tool, service_note)
    finally:
        os.environ["PATH"] = saved


def deb_main(argv: list[str] | None = None) -> int:
    """The console entry the maintainer scripts exec (the
    ``msks-deb-postinst`` script pyproject declares): one verb
    argument, 0 on success, 1 on a named refusal — dpkg holds
    the install on it."""
    parser = argparse.ArgumentParser(
        prog="msks-deb-postinst",
        description="the .deb's dynamic host configuration (#1513)",
    )
    parser.add_argument(
        "verb",
        choices=["configure", "stop", "disable"],
        help="configure: postinst's landing; stop: prerm's upgrade; "
        "disable: prerm's removal",
    )
    args = parser.parse_args(argv)
    try:
        if args.verb == "configure":
            configure_package()
            return 0
        if args.verb == "stop":
            print(stop_service())
        else:
            print(disable_service())
    except HostSetupError as exc:
        print(f"msks-deb-postinst: {exc}", file=sys.stderr)
        return 1
    return 0
