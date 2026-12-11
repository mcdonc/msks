"""The login arm (#1459): the app's ``--start-vm`` door.

The chain the login agent's plist starts: the plist launches
``/usr/bin/open -n -g -b <id> --args --start-vm``; ``open``
hands the app binary ``--start-vm`` as its first argument; the
launcher's GUI stub (``scripts/app/launcher.c``) maps that
argument to this module — ``python -m
msks.client.hostsetup_macos.startvm`` — and the arm runs the
bundle's own ``limactl start`` headless: no window, no Qt
import, and the process exits when the command does. The app
is the resolver: the arm walks up from this module to find the
bundle it runs from, so the bundled ``limactl`` follows the app
wherever the operator dragged it — the plist records no path,
and neither does the arm's log.

The arm is the app's alone. The CLI's login item runs
``limactl`` directly, and a checkout holds no bundled limactl
to run, so a run without a bundle refuses by name on stderr and
exits nonzero — the shape a developer's hand-run of the door
reads, never a login boot (the plist is only written from the
app's own flow). The package root imports this module for no
one — :mod:`msks.client.term_popup`'s own shape — because the
launcher's ``python -m`` is the only door, and a package
import would double-execute the module under ``-m`` (runpy's
own warning, on every login boot).

The run's record lands in the login log
(:data:`~msks.client.hostsetup_macos.agent.AGENT_LOG`) — the
same file the plist's own stream paths write ``open``'s output
to. The record's header carries the command and its exit, no
path of the arm's own; the command's captured streams ride
verbatim (limactl prints the VM's ``~/.lima`` paths, never the
bundle's location). A first launch that Gatekeeper translocates
runs from a randomized read-only mount that dies with the
process, and the translocated path appears in nothing the app
itself persists (#1459).
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime

from .agent import AGENT_LOG
from .appflow import bundled_limactl
from .base import VM_NAME


def start_vm(limactl: str | None = None) -> int:
    """Run ``limactl start`` over the VM (the bundle's own
    binary unless the caller named one), append the run's
    record to the login log, and answer the command's exit.
    The log write is best-effort: the arm's answer is the
    command's exit, and a home that refuses the log still gets
    its VM started."""
    binary = bundled_limactl() if limactl is None else limactl
    if binary is None:
        print(
            "msks: no bundle behind this run; the login arm needs the "
            "app's bundled limactl",
            file=sys.stderr,
        )
        return 1
    done = subprocess.run(
        [binary, "start", VM_NAME],
        capture_output=True,
        text=True,
    )
    append_log(login_record(done.returncode, done.stdout, done.stderr))
    return done.returncode


def login_record(returncode: int, out: str, err: str) -> str:
    """The block the arm appends to the login log: a timestamped
    header, the command's captured streams verbatim, and its
    exit — the record a silent login failure reads. The arm's
    own header carries no path; the streams ride as limactl
    wrote them (the VM's ``~/.lima`` paths, never the bundle's
    location — the translocation rule, #1459)."""
    parts = [
        f"{datetime.now().isoformat(timespec='seconds')} "
        f"the login arm ran: limactl start {VM_NAME}\n"
    ]
    for stream in (out, err):
        if stream.strip():
            parts.append(stream.rstrip("\n") + "\n")
    parts.append(f"exit {returncode}\n")
    return "".join(parts)


def append_log(text: str) -> None:
    """One block appended to the login log, best-effort: a write
    the home refuses is named on stderr — the one place a hand
    run reads it — and never stops the VM start, which is the
    arm's own answer. The login boot's stdout goes nowhere
    (``open`` detaches the app), so the log is the only record
    the arm leaves."""
    try:
        AGENT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with AGENT_LOG.open("a", encoding="utf-8", errors="replace") as handle:
            handle.write(text)
    except OSError as exc:
        print(
            f"msks: the login log could not be written ({exc})",
            file=sys.stderr,
        )


def main() -> int:
    """The launcher's entry: the arm's whole body, the exit the
    command answers. The ``--start-vm`` argument itself never
    arrives here — the launcher consumed it before the exec —
    so the module runs unconditionally over whatever bundle
    stands behind it."""
    return start_vm()


if __name__ == "__main__":
    raise SystemExit(main())
