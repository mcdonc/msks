"""The image conformance check (#258).

``msks image check <archive>`` boots an image exactly the way a
workspace boots — same driver, same overlay/home/seed artifacts,
same console path — and verifies the guest contract point by point
(``docs/images.md``, "What a guest must provide"). An image author
runs it on any host with ``/dev/kvm`` before publishing; the daemon
keeps verifying layout only at import, so the check is a
pre-import gate the operator runs, not one the daemon enforces.

This module composes the real app (``msks.app``) rather than a
client-side reimplementation: the point of the check is to exercise
the same machinery a workspace boot exercises. It therefore pulls
server-side composition into any process that imports it — the
client reaches for it only inside ``msks image check`` (a
deliberate deferred import, marked for the gate), so every remote
subcommand's process stays free of the server stack.

The check is read-only toward the host except for three things it
owns outright: a throwaway state dir under ``/tmp`` (removed unless
``--keep``), the workspace VMs it boots inside it, and — in the
``--egress`` pass — the host's ``ip_forward`` sysctl, which it sets
to 1 for the pass and restores to whatever it found.
"""

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from .app import App, build_app
from .conformance_args import CheckOptions, check_arguments
from .imagestore import ImageError, ImageRecord, import_archive
from .microvm import VmSpec, close_console_stream
from .settings import (
    NetSettings,
    ServerSettings,
    Settings,
    VmmSettings,
)

#: The contract points, in report order. Each names one row.
ARCHIVE = "archive"
BOOT = "boot"
CONSOLE = "console"
VIRTIOFS = "virtiofs"
ROOT_RW = "root-rw"
HOME_LABEL = "home-label"
USER_DATA = "user-data"
# The check id predates the arch split of the power button (the ACPI
# event on x86_64, the PL061 gpio key on arm64, #826) and stays
# stable: `msks image check` output names it, and scripts parse it.
ACPI_SHUTDOWN = "acpi-shutdown"
EGRESS_DHCP = "egress-dhcp"

#: Row statuses.
PASS = "pass"
FAIL = "fail"
SKIP = "skip"

#: Every point the core pass reports, in the order a green pass
#: emits them; the archive- and launch-failure paths skip them all.
CORE_POINTS = (
    BOOT,
    CONSOLE,
    VIRTIOFS,
    USER_DATA,
    ACPI_SHUTDOWN,
    ROOT_RW,
    HOME_LABEL,
)

#: The ip_forward sysctl the --egress pass owns for its run (the
#: daemon verifies, never writes, it — #101; a root checker has no
#: deployment to ship it, so the pass flips it like the root smoke
#: harness does and restores what it found).
FORWARDING = Path("/proc/sys/net/ipv4/ip_forward")

#: How long one probe round-trip waits for its marker, and how long
#: a fresh-session retry sleeps between attempts. The guest-computed
#: marker ($((6*7)) -> 42) is the smoke suite's trick: the pty
#: echoes the sent bytes, so a marker that appeared in the command
#: text would match the echo and pass without the command's output.
PROBE_TIMEOUT_S = 30.0
RETRY_SLEEP_S = 2.0
#: The probe's own #75 retries: a console that accepts the
#: connection and echoes while the shell behind it never reaches
#: its first prompt wedges exactly one session, and a wedged
#: session answers nothing for the whole budget — the address
#: probe of the egress pass met one on every run (the guest held
#: its DHCP address; the single session never delivered it). The
#: same fresh-session loop await_console retries with, at probe
#: granularity.
PROBE_ATTEMPTS = 3


@dataclass(frozen=True)
class CheckResult:
    """One contract point's outcome, operator-readable."""

    name: str
    status: str
    detail: str


def passed(name: str, detail: str) -> CheckResult:
    return CheckResult(name, PASS, sanitize(detail))


def failed(name: str, exc: BaseException | str) -> CheckResult:
    text = str(exc) if isinstance(exc, str) else str(exc) or type(exc).__name__
    return CheckResult(name, FAIL, sanitize(text))


def skipped(name: str, reason: str) -> CheckResult:
    return CheckResult(name, SKIP, sanitize(reason))


def first_failure(results: list[CheckResult]) -> CheckResult | None:
    """The first FAIL row, for the exit summary: a red run names
    the contract point that broke first."""
    return next((row for row in results if row.status == FAIL), None)


def render(results: list[CheckResult]) -> str:
    """One line per contract point, statuses aligned."""
    width = max(len(row.name) for row in results)
    return "\n".join(
        f"{row.status.upper():<4} {row.name:<{width}}  {row.detail}"
        for row in results
    )


class ConsoleReader(Protocol):
    """The console-stream seam :func:`read_until` walks: the chunk
    reads the marker hunt iterates — an ``asyncio.StreamReader`` in
    the boot path, the suite's junk and closed doubles in the
    deadline tests."""

    async def read(self, n: int) -> bytes: ...


async def read_until(
    reader: ConsoleReader, marker: bytes, timeout_s: float
) -> None:
    """Read until the marker's bytes arrive; timeout or close raises.

    The marker is guest-computed, so the pty's echo of the sent
    command cannot satisfy it — only the command's output can.
    """
    deadline = time.monotonic() + timeout_s
    seen = b""
    while marker not in seen:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"marker {marker.decode()!r} never arrived")
        try:
            chunk = await asyncio.wait_for(reader.read(4096), remaining)
        except TimeoutError:
            raise TimeoutError(
                f"marker {marker.decode()!r} never arrived"
            ) from None
        if not chunk:
            raise ConnectionError("console stream closed before the marker")
        seen += chunk


async def probe(
    microvm,
    workspace_id: str,
    command: str,
    marker: str,
) -> None:
    """One shell command over the console getty, marker round-trip
    — retried on a fresh session while the shell behind the pty
    stalls (#75: the line discipline echoes while the shell never
    reaches its first prompt, and a wedged session answers nothing
    for its whole budget). The per-round-trip budget is read off
    the module at call time so a test (or an embedder) can tighten
    it.
    """
    last: BaseException = TimeoutError("no attempt was made")
    for _ in range(PROBE_ATTEMPTS):
        try:
            reader, writer = await microvm.console(workspace_id)
            try:
                writer.write(command.encode() + b"\n")
                await writer.drain()
                await read_until(reader, marker.encode(), PROBE_TIMEOUT_S)
                return
            finally:
                # The half-close teardown keeps the VMM's serial
                # manager alive across this checker's own session
                # churn (close_console_stream names the upstream
                # defect a plain close triggers).
                await close_console_stream(reader, writer)
        except (OSError, TimeoutError) as exc:
            last = exc
            await asyncio.sleep(RETRY_SLEEP_S)
    raise last


async def await_console(
    microvm,
    workspace_id: str,
    deadline_s: float,
) -> float:
    """Wait for a console marker round-trip inside the deadline.

    Returns the elapsed seconds — the boot row's detail. Retries in
    fresh sessions; a VMM that reports dead fails immediately.
    """
    started = time.monotonic()
    last: BaseException = TimeoutError("no attempt was made")
    while time.monotonic() - started < deadline_s:
        info = await microvm.info(workspace_id)
        if info.status.value != "running":
            raise ConnectionError(f"VMM is {info.status.value}, not running")
        try:
            await probe(
                microvm,
                workspace_id,
                f"echo CONF-$(({6 * 7}))",
                "CONF-42",
            )
            return time.monotonic() - started
        except (OSError, TimeoutError, ConnectionError) as exc:
            last = exc
        await asyncio.sleep(RETRY_SLEEP_S)
    raise TimeoutError(
        f"console never answered within {deadline_s:.0f}s: {last}"
    )


async def await_marker(
    microvm,
    workspace_id: str,
    command: str,
    marker: str,
    deadline_s: float,
) -> None:
    """Poll one probe until its marker arrives or the deadline ends.

    cloud-init runs seed payloads in its final stage — after the
    console is already up — so the payload's marker is polled, not
    expected at once.
    """
    started = time.monotonic()
    last: BaseException = TimeoutError("no attempt was made")
    while time.monotonic() - started < deadline_s:
        try:
            await probe(microvm, workspace_id, command, marker)
            return
        except (OSError, TimeoutError, ConnectionError) as exc:
            last = exc
        await asyncio.sleep(RETRY_SLEEP_S)
    raise TimeoutError(
        f"{marker!r} never arrived within {deadline_s:.0f}s: {last}"
    )


def sanitize(text: str) -> str:
    """One printable line from anything that reaches a row detail.

    Every row constructor runs this: the image author controls the
    manifest strings (name, version, kernel_version), and the guest
    controls refusal text that rides
    exceptions back — the report is the tool's whole product, so a
    forged row (embedded newlines, ANSI escapes) must not survive
    into it from ANY channel.
    """
    line = text.splitlines()[0] if text else ""
    return "".join(
        ch
        for ch in line
        if ch.isprintable() and unicodedata.category(ch) != "Cf"
    )


def console_detail(record: ImageRecord) -> str:
    return "root autologin getty on the console port"


def arch_detail(record: ImageRecord) -> str:
    """The declared arch beside the hash (#638): the author sees
    what import will enforce before publishing. The import above
    already refused a mismatch, so a declared value here names
    this host's own machine; an image that declares nothing adds
    no fragment and the row reads as it always has."""
    return f", arch {record.arch}" if record.arch else ""


def default_uplink() -> str:
    """The default route's device — the uplink the --egress pass
    NATs behind when the operator named none."""
    try:
        route = subprocess.run(
            ["ip", "route", "show", "default"],
            capture_output=True,
            text=True,
        ).stdout
    except FileNotFoundError as exc:
        raise RuntimeError(
            "cannot name a default-route uplink: no ip(8) on this host; "
            "pass --uplink"
        ) from exc
    parts = route.split()
    for index, part in enumerate(parts):
        if part == "dev":
            return parts[index + 1]
    raise RuntimeError(f"no default route to NAT behind: {route!r}")


class ForwardingGuard:
    """Owns ip_forward for the --egress pass: set to 1, restore after."""

    def __init__(self) -> None:
        self.was: str | None = None

    def __enter__(self) -> ForwardingGuard:
        self.was = FORWARDING.read_text()
        FORWARDING.write_text("1")
        return self

    def __exit__(self, *exc) -> None:
        # Exit runs only after Enter's read assigned ``was``; the
        # None in the declaration exists only for the pre-Enter
        # window the protocol never exposes.
        assert self.was is not None
        with contextlib.suppress(OSError):
            FORWARDING.write_text(self.was)


def seed_payload(marker: str) -> str:
    """The user_data script the boot carries: writes its marker to
    /root for the user-data point to read back."""
    return f"#!/bin/sh\necho {marker} > /root/msks-conformance-ud\n"


def pass_subsystems(app: App):
    """The live (microvm, model, net) a conformance pass drives.

    A built app's subsystems are live by construction: App's
    __init__ fills every slot before the object escapes, and the
    None window in the declarations lives only between the two
    __init__ halves. The passes run on such an app — the harness's
    app_factory builds one — so the guards below name a broken
    contract instead of answering an AttributeError a frame
    later. (Left unannotated: the inferred tuple is the narrowed
    triple, and importing the three classes here would widen the
    import graph for one comment.)
    """
    microvm = app.state.microvm
    model = app.state.model
    net = app.state.net
    assert microvm is not None
    assert model is not None
    assert net is not None
    return microvm, model, net


def vm_spec(
    record: ImageRecord,
    workspace_id: str,
    *,
    user_data: str | None,
    egress: bool = False,
) -> VmSpec:
    """The spec a workspace of this image would boot."""
    return VmSpec(
        workspace_id=workspace_id,
        kernel=record.kernel,
        initrd=record.initrd,
        rootfs=record.rootfs,
        cmdline=record.cmdline,
        cpus=2,
        mem_mib=1024,
        # 4 GiB: room for the per-user pi staging (#1428) — the
        # NixOS base root ships only ~400 MiB free, and the
        # out-of-space probe boots there could not log anyone in.
        # The sizing story lives in docs/images.md's toolchain
        # section.
        root_mib=4096,
        home_mib=256,
        egress=egress,
        user_data=user_data,
    )


async def discard(microvm, workspace_id: str) -> None:
    """Best-effort teardown of one checker VM."""
    with contextlib.suppress(Exception):
        await microvm.kill(workspace_id)
    with contextlib.suppress(Exception):
        await microvm.cleanup(workspace_id)


async def shutdown_row(
    microvm, workspace_id: str, timeout_s: float
) -> CheckResult:
    """The power-button press and its outcome, as one row."""
    try:
        await microvm.shutdown(workspace_id, timeout_s=timeout_s)
        info = await microvm.info(workspace_id)
        if info.status.value in ("stopped", "absent"):
            return passed(
                ACPI_SHUTDOWN, f"clean shutdown within {timeout_s:.0f}s"
            )
        return failed(
            ACPI_SHUTDOWN, f"status {info.status.value} after the press"
        )
    except Exception as exc:
        return failed(ACPI_SHUTDOWN, exc)


async def boot_rows(
    microvm,
    record: ImageRecord,
    workspace_id: str,
    results: list[CheckResult],
    *,
    boot_timeout_s: float,
) -> bool:
    """Wait for the guest to answer the console; report boot and
    console. Returns whether the boot succeeded."""
    try:
        elapsed = await await_console(microvm, workspace_id, boot_timeout_s)
    except Exception as exc:
        append_failure(results, exc, BOOT, *CORE_POINTS[1:])
        return False
    results.append(
        passed(
            BOOT,
            f"guest answered the console in {elapsed:.1f}s "
            f"(kernel {record.kernel_version or 'unknown'})",
        )
    )
    results.append(passed(CONSOLE, console_detail(record)))
    return True


async def virtiofs_row(
    microvm, workspace_id: str, results: list[CheckResult]
) -> None:
    """The virtiofs capability row (#674, part #667): the guest
    must carry the virtiofs filesystem driver — built into the
    kernel or loadable as a module — for a workspace's shares to
    mount. A missing driver fails legibly here, #661's pattern:
    the check names the image's gap before a share attaches as a
    mount unit that never comes up."""
    try:
        await probe(
            microvm,
            workspace_id,
            "modprobe virtiofs 2>/dev/null; "
            "grep -qw virtiofs /proc/filesystems "
            "&& echo VIRTIOFS-$((6*7))",
            "VIRTIOFS-42",
        )
    except (OSError, TimeoutError, ConnectionError) as exc:
        results.append(
            failed(
                VIRTIOFS,
                "this image does not ship virtio_fs — no virtiofs "
                f"filesystem driver built in or loadable: {exc}",
            )
        )
        return
    results.append(
        passed(
            VIRTIOFS,
            "the virtiofs filesystem driver is registered "
            "(mount -t virtiofs can find it)",
        )
    )


async def write_markers(
    microvm,
    workspace_id: str,
    root_marker: str,
    *,
    boot_timeout_s: float,
) -> tuple[BaseException | None, BaseException | None]:
    """The first-boot write probes, captured instead of raised: a
    broken write reports its own row, the rest of the pass runs on.
    The home probe retries under the boot deadline — /home can still
    be mounting when the console first answers."""
    root_exc: BaseException | None = None
    home_exc: BaseException | None = None
    try:
        await probe(
            microvm,
            workspace_id,
            f"echo {root_marker} > /root/.msks-conformance "
            f"&& echo WROTE-$(({6 * 7}))",
            "WROTE-42",
        )
    except Exception as exc:
        root_exc = exc
    try:
        await await_marker(
            microvm,
            workspace_id,
            f'test "$(blkid -s LABEL -o value '
            f'$(findmnt -n -o SOURCE /home))" = msks-home '
            f"&& touch /home/probe "
            f"&& echo HOME-MOUNTED-$(({6 * 7}))",
            "HOME-MOUNTED-42",
            boot_timeout_s,
        )
    except Exception as exc:
        home_exc = exc
    return root_exc, home_exc


async def user_data_row(
    microvm,
    workspace_id: str,
    ud_marker: str | None,
    results: list[CheckResult],
    *,
    boot_timeout_s: float,
) -> None:
    """The seed point: run only for a provisioner-declaring image."""
    if ud_marker is None:
        results.append(skipped(USER_DATA, "manifest declares no provisioner"))
        return
    try:
        await await_marker(
            microvm,
            workspace_id,
            "cat /root/msks-conformance-ud",
            ud_marker,
            boot_timeout_s,
        )
        results.append(passed(USER_DATA, "seed payload ran on first boot"))
    except Exception as exc:
        results.append(failed(USER_DATA, exc))


def verdict_row(
    name: str,
    detail: str,
    write_exc: BaseException | None,
    readback_exc: BaseException | None,
) -> CheckResult:
    """One persistence point's row: the write and the read-back
    both must succeed; the first failure names the stage."""
    if write_exc is not None:
        return failed(name, f"first-boot write failed: {write_exc}")
    if readback_exc is not None:
        return failed(name, f"restart read-back failed: {readback_exc}")
    return passed(name, detail)


async def persistence_rows(
    microvm,
    spec: VmSpec,
    root_marker: str,
    root_exc: BaseException | None,
    home_exc: BaseException | None,
    results: list[CheckResult],
    *,
    boot_timeout_s: float,
) -> None:
    """The stop/start leg on the SAME workspace: the root write
    (overlay) and the /home volume must survive the cycle."""
    try:
        await microvm.launch(spec)
        await await_console(microvm, spec.workspace_id, boot_timeout_s)
    except Exception as exc:
        results.append(failed(ROOT_RW, f"second boot failed: {exc}"))
        results.append(failed(HOME_LABEL, f"second boot failed: {exc}"))
        return
    root_read: BaseException | None = None
    home_read: BaseException | None = None
    try:
        await await_marker(
            microvm,
            spec.workspace_id,
            "cat /root/.msks-conformance",
            root_marker,
            boot_timeout_s,
        )
    except Exception as exc:
        root_read = exc
    try:
        await await_marker(
            microvm,
            spec.workspace_id,
            "test -f /home/probe && echo HOME-$((6*7))",
            "HOME-42",
            boot_timeout_s,
        )
    except Exception as exc:
        home_read = exc
    results.append(
        verdict_row(
            ROOT_RW,
            "root is writable and the write survived a stop/start (overlay)",
            root_exc,
            root_read,
        )
    )
    results.append(
        verdict_row(
            HOME_LABEL,
            "/home mounted by label msks-home and its write survived "
            "a stop/start (volume)",
            home_exc,
            home_read,
        )
    )


async def run_core_pass(
    app: App,
    record: ImageRecord,
    state_dir: Path,
    results: list[CheckResult],
    *,
    boot_timeout_s: float,
    shutdown_timeout_s: float,
) -> None:
    """Boot the image with no NIC and walk the boot-time contract.

    One seeded workspace carries the whole pass: the first boot
    proves boot/console/writability and (when the image declares a
    provisioner) the seed, then the same workspace stops and starts
    again to prove the overlay and home volume persist. It lives in
    the throwaway state dir and is discarded with it.
    """
    microvm, model, _ = pass_subsystems(app)
    ud_marker = (
        f"UD-{uuid.uuid4().hex[:8]}"
        if record.provisioner == "cloud-init"
        else None
    )
    spec = vm_spec(
        record,
        f"conf-{uuid.uuid4().hex[:8]}",
        user_data=seed_payload(ud_marker) if ud_marker else None,
    )
    root_marker = f"ROOT-{uuid.uuid4().hex[:8]}"
    try:
        # The pass's app owns its throwaway db, migrated here the
        # way the daemon's lifespan migrates the real one: the
        # first boot heals a missing overlay and the heal bumps the
        # disk epoch (#697), so the workspaces table must exist
        # before the launch touches it — this pass never enters the
        # lifespan that would have done it.
        model.migrate()
        try:
            await microvm.launch(spec)
        except Exception as exc:
            append_failure(results, exc, BOOT, *CORE_POINTS[1:])
            return
        if not await boot_rows(
            microvm,
            record,
            spec.workspace_id,
            results,
            boot_timeout_s=boot_timeout_s,
        ):
            return
        await virtiofs_row(microvm, spec.workspace_id, results)
        root_exc, home_exc = await write_markers(
            microvm,
            spec.workspace_id,
            root_marker,
            boot_timeout_s=boot_timeout_s,
        )
        await user_data_row(
            microvm,
            spec.workspace_id,
            ud_marker,
            results,
            boot_timeout_s=boot_timeout_s,
        )
        results.append(
            await shutdown_row(microvm, spec.workspace_id, shutdown_timeout_s)
        )
        await persistence_rows(
            microvm,
            spec,
            root_marker,
            root_exc,
            home_exc,
            results,
            boot_timeout_s=boot_timeout_s,
        )
    finally:
        await discard(microvm, spec.workspace_id)


def append_failure(
    results: list[CheckResult], exc: BaseException, *names: str
) -> None:
    """One failure row (first name) plus skips for the rest."""
    results.append(failed(names[0], exc))
    for name in names[1:]:
        results.append(skipped(name, f"unrunnable: {names[0]} failed"))


async def run_egress_pass(
    app: App,
    record: ImageRecord,
    state_dir: Path,
    results: list[CheckResult],
    *,
    boot_timeout_s: float,
) -> None:
    """Boot with a NIC through the daemon's net stack; the guest
    must take a global address over DHCP."""
    microvm, model, net = pass_subsystems(app)
    spec = vm_spec(
        record,
        f"conf-eg-{uuid.uuid4().hex[:8]}",
        user_data=None,
        egress=True,
    )
    try:
        model.migrate()
        await model.create_workspace(spec)
        with ForwardingGuard():
            await net.start()
            try:
                await microvm.launch(spec)
                await await_console(microvm, spec.workspace_id, boot_timeout_s)
                await probe(
                    microvm,
                    spec.workspace_id,
                    f"ip -4 -o addr show scope global | grep -q . "
                    f"&& echo ADDR-$(({6 * 7}))",
                    "ADDR-42",
                )
                results.append(
                    passed(
                        EGRESS_DHCP,
                        "guest took a global address over DHCP",
                    )
                )
            finally:
                await discard(microvm, spec.workspace_id)
    except Exception as exc:
        append_failure(results, exc, EGRESS_DHCP)
    finally:
        with contextlib.suppress(Exception):
            await net.stop()


def settings_for(
    state_dir: Path, record: ImageRecord, egress: bool, uplink: str | None
) -> Settings:
    """The settings the throwaway app runs under. The uplink probe
    runs only for the egress pass — a core-only check must run on
    hosts with no route (and no iproute2) at all."""
    net = (
        NetSettings(enabled=True, uplink=uplink or default_uplink())
        if egress
        else NetSettings()
    )
    return Settings(
        vmm=VmmSettings(
            state_dir=state_dir,
        ),
        server=ServerSettings(db_path=state_dir / "conf.db"),
        net=net,
    )


def archive_failure_rows(
    archive: Path, state_dir: Path, exc: BaseException, egress: bool
) -> list[CheckResult]:
    """The archive-failure report: one FAIL row, everything else
    skipped.

    The import stages a private copy first; the report names the
    operator's archive, with the staging name — not its full
    throwaway path — as the detail.
    """
    text = str(exc) or type(exc).__name__
    first = text.splitlines()[0]
    first = first.replace(f"{state_dir}/images/", "")
    # A tarfile complaint opens a parenthetical it finishes on later
    # lines; the row keeps the named cause, not the dangling half.
    first = first.partition(" (")[0]
    rows = [failed(ARCHIVE, f"{archive}: {first}")]
    rows.extend(
        skipped(name, "unrunnable: archive failed")
        for name in CORE_POINTS + ((EGRESS_DHCP,) if egress else ())
    )
    return rows


async def egress_tail(
    app: App,
    record: ImageRecord,
    state_dir: Path,
    results: list[CheckResult],
    *,
    boot_timeout_s: float,
) -> None:
    """The --egress leg's routing: it runs only behind a green core
    boot, and reports a skip row otherwise."""
    if any(row.name == BOOT and row.status != PASS for row in results):
        results.append(skipped(EGRESS_DHCP, "skipped: core boot failed"))
        return
    await run_egress_pass(
        app,
        record,
        state_dir,
        results,
        boot_timeout_s=boot_timeout_s,
    )


async def check_image(
    archive: Path,
    *,
    egress: bool = False,
    uplink: str | None = None,
    boot_timeout_s: float = 120.0,
    shutdown_timeout_s: float = 120.0,
    keep_state: bool = False,
    state_dir: Path | None = None,
    app_factory: Callable[[Settings], App] = build_app,
) -> list[CheckResult]:
    """The full conformance pass over one archive.

    Returns every contract point's row, in report order. The state
    dir defaults to a throwaway under ``/tmp`` — shallow, for the
    AF_UNIX socket limit; the checker OWNS it and removes it unless
    ``keep_state`` (a caller-supplied ``state_dir`` is removed the
    same way — pass one you do not want kept).
    """
    if state_dir is None:
        # mkdtemp: 0700 and atomically created — the serial log and
        # the unpacked image inside are not world-readable on a
        # shared host.
        state_dir = Path(tempfile.mkdtemp(prefix="msks-conf-"))
    try:
        try:
            record = import_archive(archive, state_dir)
        except (ImageError, OSError) as exc:
            return archive_failure_rows(archive, state_dir, exc, egress)
        results = [
            passed(
                ARCHIVE,
                f"imported {record.ref} "
                f"({record.hash[:12]}{arch_detail(record)}), "
                f"{console_detail(record)}",
            )
        ]
        app = app_factory(settings_for(state_dir, record, egress, uplink))
        await run_core_pass(
            app,
            record,
            state_dir,
            results,
            boot_timeout_s=boot_timeout_s,
            shutdown_timeout_s=shutdown_timeout_s,
        )
        if egress:
            await egress_tail(
                app,
                record,
                state_dir,
                results,
                boot_timeout_s=boot_timeout_s,
            )
        return results
    finally:
        if not keep_state:
            shutil.rmtree(state_dir, ignore_errors=True)


def usage_guards(args: CheckOptions) -> int | None:
    """The named usage refusals that answer before any boot."""
    if args.egress and os.geteuid() != 0:
        print("msks: --egress needs root (tap/nftables/DHCP)", file=sys.stderr)
        return 2
    if args.uplink and not args.egress:
        print("msks: --uplink needs --egress", file=sys.stderr)
        return 2
    return None


def run_pass(
    archive: Path, args: CheckOptions
) -> tuple[list[CheckResult], Path]:
    """One pass in its own throwaway state dir, with that dir's
    path beside the rows (``--keep`` keeps it and names it)."""
    state_dir = Path(tempfile.mkdtemp(prefix="msks-conf-"))
    try:
        results = asyncio.run(
            check_image(
                archive,
                egress=args.egress,
                uplink=args.uplink,
                boot_timeout_s=args.boot_timeout_s,
                shutdown_timeout_s=args.shutdown_timeout_s,
                keep_state=args.keep,
                state_dir=state_dir,
            )
        )
        return results, state_dir
    finally:
        if not args.keep:
            shutil.rmtree(state_dir, ignore_errors=True)


def run_check(args: CheckOptions) -> int:
    """The check subcommand's body: run the pass, print, exit."""
    refusal = usage_guards(args)
    if refusal is not None:
        return refusal
    archive = Path(args.archive)
    if not archive.is_file():
        print(f"msks: no such archive: {archive}", file=sys.stderr)
        return 2
    results, state_dir = run_pass(archive, args)
    if args.keep:
        # stderr: under --json the rows document owns stdout whole
        # (#841), and the state note is for the operator anyway.
        print(
            f"state kept at {state_dir} (serial logs, image cache)",
            file=sys.stderr,
        )
    return check_report(results, getattr(args, "as_json", False))


def check_report(results: list[CheckResult], as_json: bool) -> int:
    """The pass's report and exit (#841): the rows as one JSON
    document or the aligned prose, and the first failure deciding
    the code either way."""
    if as_json:
        print(json.dumps([asdict(row) for row in results], indent=2))
    else:
        print(render(results))
        failure = first_failure(results)
        if failure is not None:
            print(f"\nfirst failure: {failure.name} — {failure.detail}")
    return 1 if first_failure(results) is not None else 0


def main(argv: list[str] | None = None) -> int:
    """The standalone entry (``python -m msks.conformance``)."""
    parser = argparse.ArgumentParser(
        prog="msks-conformance",
        description=(
            "Boot an image and verify the guest contract "
            "(docs/images.md). Needs /dev/kvm; --egress additionally "
            "needs root and an egress-capable default route."
        ),
    )
    check_arguments(parser)
    return run_check(CheckOptions(**vars(parser.parse_args(argv))))


if __name__ == "__main__":  # pragma: no cover — the manual entry
    raise SystemExit(main())
