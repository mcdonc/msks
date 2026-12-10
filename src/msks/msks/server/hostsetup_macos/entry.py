"""The entry: argument parsing and the run.

The shape arguments a create takes, the run that composes the
phases in order over one PATH runner — the #1455 seam: each
phase a callable returning its result, the run's lines printed
as they happen (the CLI's callback is ``say``), a failed result
the run's own refusal, so the output and the exit codes stay
byte-for-byte — the uninstall closing line, and ``main`` the
console script calls.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .agent import login_agent, remove_agent
from .base import (
    PORT,
    SHAPE_FLOORS,
    TOOL,
    VM_NAME,
    MacSetupError,
    Runner,
    demand,
    say,
)
from .bootstrap import bootstrap
from .dictation import dictation_prereqs, remove_dictation_shims
from .hostcheck import check_host, host_check
from .hostvenv import host_venv, remove_host_venv
from .links import client_links, remove_client_link
from .skew import check_rows
from .verify import client_config, verify
from .vm import adopted_port, delete_vm, vm_create, vm_image

# --- the entry --------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """The surface: the wheel override for a build in hand, the
    check-only pass, the uninstall mirror, and the VM sizing
    flags (#721)."""
    parser = argparse.ArgumentParser(
        prog=TOOL,
        description=(
            "Prepare a macOS host for msksd (#676): install the "
            "Lima VM, bootstrap the daemon inside it, and print "
            "the client preset."
        ),
    )
    parser.add_argument(
        "--wheel",
        metavar="PATH",
        help="install this wheel into the VM and the host-side venv "
        "instead of the PyPI release matching this tool's version "
        "(a build in hand)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="the daemon's host port, both loopbacks; a run "
        "without it adopts the existing VM's forward (a fresh "
        f"creation takes {PORT})",
    )
    parser.add_argument(
        "--cpus",
        type=int,
        default=None,
        metavar="N",
        help="the VM's CPUs, at creation and on reruns (the floor "
        f"is {SHAPE_FLOORS['cpus']}; without the flag the "
        "template's own value stands)",
    )
    parser.add_argument(
        "--memory",
        type=int,
        default=None,
        metavar="GIB",
        help="the VM's memory in GiB, at creation and on reruns "
        f"(the floor is {SHAPE_FLOORS['memory']}; without the "
        "flag the template's own value stands)",
    )
    parser.add_argument(
        "--disk",
        type=int,
        default=None,
        metavar="GIB",
        help="the VM's disk in GiB — it only grows: a larger value "
        "resizes the VM's disk, a smaller one refuses; at creation "
        f"and on reruns (the floor is {SHAPE_FLOORS['disk']}; "
        "changed values restart the VM)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify only: the doctor rows, nothing mutated",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="stop and delete the msksd VM, its login agent, the "
        "brew-prefix client links, the dictation shims, and the "
        "shared /opt/msks host install (Lima and the client "
        "config stay, and the summary names them)",
    )
    return parser.parse_args(argv)


def shape_from_args(args: argparse.Namespace) -> dict | None:
    """The sizing flags the operator named (#721), in the
    template's own line order, or None when the run carries none
    — the template's values then stand."""
    shape = {
        key: getattr(args, key)
        for key in ("cpus", "memory", "disk")
        if getattr(args, key) is not None
    }
    return shape or None


def validate_shape(shape: dict | None) -> dict | None:
    """The sizing floors (#721): a value below its floor refuses
    before any phase runs — the host check, the install, the VM —
    so a mistyped flag never spends a boot on a VM that cannot
    hold the daemon and a workspace."""
    for key, value in (shape or {}).items():
        floor = SHAPE_FLOORS[key]
        if value < floor:
            unit = "CPUs" if key == "cpus" else "GiB"
            raise MacSetupError(
                f"--{key} {value} is below the floor of {floor} {unit} "
                "(the VM must hold the daemon and a workspace)"
            )
    return shape


def run_setup(args: argparse.Namespace) -> str:
    """The phases in order over one PATH runner, the CLI's own
    choices for the #1455 seam's parameters (brew is the install
    path, sudo taken for the shared root); the preset block
    returns for the caller to print. The host-side venv lands
    before the VM phases (#1118): the links point into it, and a
    refusal (no PyPI, a bad wheel, a dev build — #704's
    preflight is the phase's own first step) names itself before
    minutes of VM work. The verify pass runs before the client
    files and the login agent so a green run is what they
    provision — the preset's token and CA are real, and the agent
    earns its login slot. The port the phases share is the one
    ``vm_create`` resolves: the explicit ``--port``, or the
    forward the existing VM already carries (#699); the sizing
    flags (#721) apply inside it — a changed value restarts the
    VM, equal values change nothing. The dictation prerequisites
    land last (#1216): the GUI's pill calls the PipeWire names,
    and the phase brews the engines and lands the shims that
    answer them — client-side polish, so nothing later builds on
    it."""
    shape = validate_shape(shape_from_args(args))
    runner = Runner()
    demand(host_check(runner, tell=say))
    demand(host_venv(runner, wheel=args.wheel, tell=say))
    home = str(Path.home())
    demand(vm_image(runner, tell=say))
    port = demand(
        vm_create(runner, host_port=args.port, shape=shape, tell=say)
    )
    assert isinstance(port, int)  # the phase's payload contract
    demand(bootstrap(runner, wheel=args.wheel, home=home, tell=say))
    demand(verify(runner, port=port, tell=say))
    preset = demand(client_config(runner, port=port, tell=say))
    assert isinstance(preset, str)  # the phase's payload contract
    demand(login_agent(runner, tell=say))
    demand(client_links(runner, tell=say))
    demand(dictation_prereqs(runner, tell=say))
    return preset


def uninstall_closing_line(
    link_note: str, venv_note: str, shim_note: str
) -> str:
    """The uninstall arm's closing print: the removal sentence
    gates on the link's note (#719 review) — a sweep that found
    no link says so in the parenthetical instead of claiming
    one gone — and the shared host install's departure rides on
    its own note's word (#1118), the dictation shims' on theirs
    (#1216)."""
    if "gone" in link_note:
        head = (
            f"{TOOL}: the {VM_NAME} VM, its login agent, and the "
            "brew-prefix client links are gone"
        )
    else:
        head = (
            f"{TOOL}: the {VM_NAME} VM and its login agent are gone "
            f"({link_note})"
        )
    if "removed" in venv_note:
        head += ", the shared /opt/msks host install with them"
    if "gone" in shim_note:
        head += "; the dictation shims went with them"
    return (
        head + ". "
        "Lima itself, the client config, and the CA and token "
        "under ~/.config/msks/ stay; remove them by hand when "
        "you want them gone. The brew packages the run installed "
        "stay too (shared packages, the Linux tools' own rule)."
    )


def refuse_uninstall_wheel(args: argparse.Namespace) -> None:
    """#1118: the wheel the uninstall arm would never install
    refuses before any phase runs — the tree the wheel targets
    is what --uninstall removes."""
    if args.uninstall and args.wheel:
        raise MacSetupError(
            "--uninstall takes no --wheel; the venv leaves with "
            "the /opt/msks tree"
        )


def refuse_readonly_shape(args: argparse.Namespace) -> None:
    """The read-only passes take no mutating flags (#721, #1118):
    --check and --uninstall mutate nothing, so a flag that would
    change the VM refuses before any phase runs — and the wheel
    the uninstall arm would never install refuses beside them
    (refuse_uninstall_wheel)."""
    refuse_uninstall_wheel(args)
    if not (args.check or args.uninstall):
        return
    if shape_from_args(args) is not None:
        raise MacSetupError(
            "--check and --uninstall mutate nothing; the sizing "
            "flags belong to the setup pass"
        )


def refuse_root() -> None:
    """#1421: the tool runs as the installing user, never as
    root. limactl refuses a root run outright (its guard covers
    every subcommand this tool runs), and each phase
    writes the running account's own ground — the VM under
    ``~/.lima``, the agent and its plist under ``~/Library``, the
    preset under ``~/.config`` — so a sudo run dies mid-arm (an
    ``--uninstall`` lost its agent before the VM refusal) or
    lands state the installing user cannot reach. The refusal
    prints the remedy: the one root-owned directory, ``/opt/msks``,
    is taken through the tool's own sudo step, so a wholesale
    sudo was never needed."""
    if os.geteuid() == 0:
        raise MacSetupError(
            "the tool runs as the installing user, not root — "
            "re-run without sudo; limactl refuses to run as root, "
            "and the tool escalates itself for /opt/msks through "
            "its own sudo step"
        )


def main(argv: list[str] | None = None) -> int:
    """The console entry: 0 on success, 1 on a named refusal; the
    preset and the check rows print on stdout, progress and
    refusals on stderr."""
    args = parse_args(argv)
    runner = Runner()
    try:
        refuse_root()
        refuse_readonly_shape(args)
        if args.uninstall:
            say(f"removing the login agent and the {VM_NAME} VM")
            remove_agent()
            delete_vm(runner, VM_NAME)
            link_note = remove_client_link(runner)
            venv_note = remove_host_venv(runner)
            shim_note = remove_dictation_shims(runner)
            print(uninstall_closing_line(link_note, venv_note, shim_note))
            return 0
        if args.check:
            check_host(runner, install=False)
            for row in check_rows(
                runner, adopted_port(VM_NAME, args.port), install=False
            ):
                print(f"  ok  {row}")
            return 0
        preset = run_setup(args)
        print(preset)
        return 0
    except MacSetupError as exc:
        print(f"{TOOL}: {exc}", file=sys.stderr)
        return 1
