"""The system-deployment checks.

The #1080 rows: the msks access group and the caller's grant,
the msksd system unit's state, and the shared /run/msks socket a
serving daemon leaves behind (#1093). Warning grade every one —
a daemon serving TCP alone (the dev daemon, a remote
deployment) keeps a green report without them.

Beside the rows sits the #1339 environment read: the active
unit's own settings file and library path, the facts a
module-provisioned daemon resolves its tools through (the
NixOS module pins every tool to a store path in the generated
settings file and carries the netfilter libraries on the unit's
LD_LIBRARY_PATH) while an operator's session names neither.
Doctor adopts them so the rows report the daemon's tools, not
the shell's.
"""

from __future__ import annotations

import grp
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from ...spec.sockets import is_socket_file, system_socket_path
from ..hostsetup import (
    SYSTEMD_MANAGER,
    UNIT_NAME,
    executing_user,
    group_present,
    in_group,
)
from .hints import group_add_hint
from .probes import probe_which, run
from .report import CheckResult

ACCESS_GROUP = "msks"


def group_absent_result() -> CheckResult:
    """The access group is not installed — the shared socket's
    connect gate cannot exist."""
    return CheckResult(
        name="msks-group",
        ok=False,
        is_warning=True,
        message=(
            "the msks group is absent — the shared socket's "
            "connect gate is not installed"
        ),
        hint=(
            "run the host setup tool (msks-setup-debian-host or "
            "msks-setup-fedora-host)"
        ),
    )


def not_a_member_result(user: str, manager: str | None) -> CheckResult:
    """The database knows the group and the caller sits outside
    it — the client cannot connect through the shared socket. The
    fix names the group command the detected manager runs, the
    kvm row's own distro awareness."""
    return CheckResult(
        name="msks-group",
        ok=False,
        is_warning=True,
        message=(
            f"{user} is not in the msks group, which gates the "
            "shared socket's connect permission"
        ),
        hint=f"{group_add_hint(user, ACCESS_GROUP, manager)}, "
        "then log out and back in",
    )


def session_predates_result(user: str) -> CheckResult:
    """The database says member, this session's live groups say
    no — a client started from it still meets EACCES on the
    socket, the kvm row's own trap on the client side."""
    return CheckResult(
        name="msks-group",
        ok=False,
        is_warning=True,
        message=(
            f"{user} is in the msks group, but this session "
            "predates the membership — a client started from it "
            "still cannot connect through the shared socket"
        ),
        hint="log out and back in once the group has landed",
    )


def session_lacks_group(uid: int) -> bool:
    """Whether this session lacks the group the database grants:
    the run is that user's own (a sudo lift cannot speak for the
    user's login), and neither the live supplementary groups nor
    the primary gid carries it."""
    if os.geteuid() != uid:
        return False
    group_gid = grp.getgrnam(ACCESS_GROUP).gr_gid
    return group_gid not in os.getgroups() and os.getgid() != group_gid


def msks_group_result(manager: str | None = None) -> CheckResult:
    """The access-group row (#1080): the group exists, and the
    caller holds it — root passes without holding anything, the
    same bypass every owner check takes."""
    user, uid, _gid, _home = executing_user()
    if not group_present(ACCESS_GROUP):
        return group_absent_result()
    if os.geteuid() == 0:
        return CheckResult(
            name="msks-group",
            ok=True,
            message="the msks group exists (root passes)",
        )
    if not in_group(user, ACCESS_GROUP):
        return not_a_member_result(user, manager)
    if session_lacks_group(uid):
        return session_predates_result(user)
    return CheckResult(
        name="msks-group",
        ok=True,
        message=f"the msks group exists ({user} is a member)",
    )


def no_manager_result() -> CheckResult:
    """No systemd manager, or no systemctl to reach one — the
    system unit cannot run here at all."""
    return CheckResult(
        name="msksd-unit",
        ok=False,
        is_warning=True,
        message=(
            "no systemd manager on this host — the msksd system "
            "unit cannot run here"
        ),
    )


def unit_state_result(state: str) -> CheckResult:
    """The verdict for one is-active answer: active passes, and
    anything else warns with the state and the journal that
    names the cause."""
    return CheckResult(
        name="msksd-unit",
        ok=False,
        is_warning=True,
        message=(
            f"the msksd system unit is not active ({state}) — "
            "journalctl -u msksd names the cause"
        ),
        hint=(
            "systemctl status msksd names the cause; the host "
            "setup tool lands the unit"
        ),
    )


def system_manager_reachable() -> str | None:
    """The systemctl that reaches this host's manager, or None
    when there is nothing to reach (no systemctl, no manager)."""
    systemctl = probe_which("systemctl")
    if systemctl is None or not Path(SYSTEMD_MANAGER).is_dir():
        return None
    return systemctl


def unit_activity(systemctl: str) -> tuple[bool, str]:
    """The manager's is-active answer for the unit: the verdict
    and the state string the miss's message names. One helper,
    two callers — the unit row reads the verdict for its own
    grade, the environment read gates on it before its show
    probe (#1339) — so an answer the two need consistent comes
    from the same parsing either way."""
    rc, out, _err = run([systemctl, "is-active", UNIT_NAME])
    return rc == 0, out.strip() or "not answering"


def msks_unit_result() -> CheckResult:
    """The system-unit row (#1080): the msksd.service unit is
    loaded and running — the shape a deployment host serves
    /run/msks from."""
    if sys.platform != "linux":  # pragma: no cover — caller guards
        return no_manager_result()
    systemctl = system_manager_reachable()
    if systemctl is None:
        return no_manager_result()
    active, state = unit_activity(systemctl)
    if active:
        return CheckResult(
            name="msksd-unit",
            ok=True,
            message=f"{UNIT_NAME} is active",
        )
    return unit_state_result(state)


def shared_socket_result() -> CheckResult:
    """The shared-socket row (#1093): /run/msks/msksd.sock names
    a socket a serving daemon left behind — the path an
    unconfigured member's client dials."""
    path = system_socket_path()
    if is_socket_file(path):
        return CheckResult(
            name="shared-socket",
            ok=True,
            message=f"{path} answers",
        )
    return CheckResult(
        name="shared-socket",
        ok=False,
        is_warning=True,
        message=(
            f"no daemon is serving the shared socket at {path} "
            "— local clients have nothing to dial"
        ),
        hint="systemctl status msksd names the cause",
    )


# ---------------------------------------------------------------------------
# The active unit's own environment (#1339)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UnitEnvironment:
    """The active unit's daemon-shaped facts doctor adopts: the
    settings file its ExecStart names, and the LD_LIBRARY_PATH
    its Environment lines carry. Either may be None; the record
    exists only while the unit is active and names at least one
    fact."""

    config: str | None = None
    ld_library_path: str | None = None


def show_lines(out: str, prefix: str) -> list[str]:
    """The values of the ``systemctl show`` lines that print
    *prefix* — a property answers once (systemd prints a
    composite ``Environment=`` as one line); several lines are
    accepted all the same, so a manager that splits them still
    parses."""
    return [
        line[len(prefix) :]
        for line in out.splitlines()
        if line.startswith(prefix)
    ]


def exec_start_argv(line: str) -> list[str]:
    """The argv inside one ``ExecStart={...}`` show line: the
    argv[] field up to the next `` ; `` field separator (or to
    the closing brace, when the argv is the last field), split
    on spaces with each token's quotes stripped (systemd quotes
    argv entries that carry spaces; the paths doctor reads
    never do)."""
    marker = "argv[]="
    start = line.find(marker)
    if start < 0:
        return []
    rest = line[start + len(marker) :]
    end = rest.find(" ; ")
    if end >= 0:
        rest = rest[:end]
    rest = rest.rstrip()
    if rest.endswith("}"):
        rest = rest[:-1]
    return [token.strip('"') for token in rest.split()]


def config_argument(argv: list[str]) -> str | None:
    """The --config value in an ExecStart argv, either spelling;
    a missing flag reads as no file to adopt. The ``none``
    sentinel passes through: ``load_settings`` answers it the
    way the daemon does, environment and defaults."""
    for index, token in enumerate(argv):
        if token == "--config" and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith("--config="):
            return token[len("--config=") :]
    return None


def environment_value(lines: list[str], key: str) -> str | None:
    """One variable's value in the ``Environment=`` show lines:
    the assignments are space-separated KEY=VALUE pairs, and the
    values doctor reads (a colon-separated library path) carry
    no spaces."""
    for line in lines:
        for token in line.split():
            if token.startswith(f"{key}="):
                value = token[len(key) + 1 :].strip('"')
                return value or None
    return None


def unit_show_facts(out: str) -> UnitEnvironment | None:
    """The facts one show answer carries: the --config value in
    the first ExecStart, and LD_LIBRARY_PATH in the Environment
    lines. None when the answer carries neither fact — the
    Debian unit's shape, whose settings come from the default
    path and whose libraries come from the host."""
    exec_starts = show_lines(out, "ExecStart=")
    argv = exec_start_argv(exec_starts[0]) if exec_starts else []
    config = config_argument(argv)
    ld_library_path = environment_value(
        show_lines(out, "Environment="), "LD_LIBRARY_PATH"
    )
    if config is None and ld_library_path is None:
        return None
    return UnitEnvironment(config=config, ld_library_path=ld_library_path)


def active_unit_environment() -> UnitEnvironment | None:
    """The active unit's own settings file and library path
    (#1339): the facts doctor adopts when the caller's session
    names neither. None when the platform carries no systemd,
    the manager is unreachable, the unit is not active (a
    stopped unit's tools are not the ones serving the host), or
    the show answer fails — and None when the answer carries
    neither fact (unit_show_facts reads that miss)."""
    if sys.platform != "linux":
        return None
    systemctl = system_manager_reachable()
    if systemctl is None:
        return None
    active, _state = unit_activity(systemctl)
    if not active:
        return None
    rc, out, _err = run(
        [systemctl, "show", UNIT_NAME, "-p", "ExecStart", "-p", "Environment"]
    )
    if rc != 0:
        return None
    return unit_show_facts(out)


def daemon_env_result(env: UnitEnvironment) -> CheckResult:
    """The context row (#1339): the active unit's own facts the
    rows read, so a module host's report says whose tools the
    checks name — the unit's settings file, its library path.
    Passing grade: the row states what doctor did, not a
    health verdict."""
    facts = []
    if env.config is not None:
        facts.append(f"--config {env.config}")
    if env.ld_library_path is not None:
        facts.append("LD_LIBRARY_PATH")
    if not facts:
        # An environment the readers cannot produce (unit_show_facts
        # and adopted_environment both keep one fact in): the row
        # still states whose environment the run read.
        return CheckResult(
            name="daemon-env",
            ok=True,
            message=f"doctor reads the active {UNIT_NAME} unit's environment",
        )
    return CheckResult(
        name="daemon-env",
        ok=True,
        message=(
            f"doctor reads the active {UNIT_NAME} unit's "
            + " and ".join(facts)
        ),
    )
