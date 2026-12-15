"""Local backend unit tests against the faked CH API socket.

The fake encodes the verified v52 contract: routes under /api/v1,
``vm.boot`` (no ``vm.start``), the v52 create-body schema, and the
daemon-style shutdown sequence (PUT vm.shutdown -> guest state leaves
Running -> VMM SIGTERM).
"""

import asyncio
import itertools
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest
from fake_ch import FakeCH
from msks.app import build_app
from msks.client.tui.refusal import VMM_EXITED
from msks.microvm import (
    MicrovmError,
    MicrovmTimeoutError,
    VmSpec,
    close_console_stream,
)
from msks.microvm import local as local_mod
from msks.microvm.driver import MicrovmDriver
from msks.microvm.local import (
    disk_entries,
    fs_pidfile_path,
    fs_socket_path,
    map_ch_state,
    vm_config,
)
from msks.net import alloc
from msks.net import manager as manager_mod
from msks.net.manager import NetManager
from msks.settings import (
    MountSettings,
    NetSettings,
    Settings,
    VmmSettings,
)
from msks.spec.mounts import MountSpec, mount_tag
from msks.spec.vm import DEFAULT_CMDLINE, VmStatus
from netstubs import stub_ip, stub_nft
from test_fsdaemons import FakeProc, socket_sleeper
from test_net_manager import FakeService

from msks import persist

WID = "ws-test"


@pytest.fixture
def env(tmp_path: Path):
    """An app whose VMM points at a stub binary under a tmp state dir.

    The state dir lives under a shallow generated path in /tmp: deep
    per-test tmp trees (GitHub runners nest far deeper than dev
    boxes) can push the API socket path past the AF_UNIX 108-byte
    limit, which _check_socket_path rejects before the test's own
    subject gets exercised. The artifact tools (qemu-img, mkfs.ext4)
    are stubs too (#14): a recording no-op pair, so launch's heal
    step creates files without the real binaries.
    """
    stub = tmp_path / "ch-stub"
    # A single python process, not `sh -c 'exec sleep'`: #151's
    # identity-checked liveness reads /proc/<pid>/cmdline, and an
    # exec'd sleep erases the stub (and --api-socket) from it. The
    # shebang keeps the stub's own path in the cmdline, exactly like
    # the real binary spawn. With STUB_READY set the stub also
    # touches that path once userland runs -- spawn_stub_vmm waits
    # for it, because a shebang exec chain satisfies the /proc
    # identity check mid-chain (env phase) and then briefly reads
    # EMPTY at the next exec transition (#154 r2).
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, time\n"
        'ready = os.environ.get("STUB_READY")\n'
        "if ready:\n"
        "    pathlib.Path(ready).touch()\n"
        "time.sleep(600)\n"
    )
    stub.chmod(0o755)
    qemu_stub = tmp_path / "qemu-img"
    qemu_stub.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  info)\n"
        "    for img do :; done\n"
        '    printf \'{"format":"raw","virtual-size":8388608}\\n\'\n'
        "    ;;\n"
        "  create)\n"
        "    shift\n"
        '    while [ "$#" -gt 1 ]; do\n'
        '      case "$1" in -f|-F|-b) shift 2 ;; *) break ;; esac\n'
        "    done\n"
        '    : > "$1"\n'
        "    ;;\n"
        "esac\n"
    )
    qemu_stub.chmod(0o755)
    mkfs_stub = tmp_path / "mkfs.ext4"
    mkfs_stub.write_text("#!/bin/sh\n: \n")
    mkfs_stub.chmod(0o755)
    geniso_stub = tmp_path / "mkisofs"
    geniso_stub.write_text(
        "#!/bin/sh\n"
        "prev=\n"
        "out=\n"
        "for arg do\n"
        '  case "$prev" in -output) out=$arg ;; esac\n'
        "  prev=$arg\n"
        "done\n"
        'printf iso > "$out"\n'
    )
    geniso_stub.chmod(0o755)
    state_dir = Path(tempfile.mkdtemp(prefix="msks-test-", dir="/tmp"))
    settings = Settings(
        vmm=VmmSettings(
            cloud_hypervisor=str(stub),
            state_dir=state_dir,
            qemu_img=str(qemu_stub),
            mkfs_ext4=str(mkfs_stub),
            mkisofs=str(geniso_stub),
        )
    )
    app = build_app(settings)
    # The disk epoch rides every boot (#697): a launch that heals
    # an overlay bumps the row, so the driver's app needs a real
    # model on a migrated tmp db — not the dev daemon's path.
    app.state.settings.server.db_path = tmp_path / "driver.db"
    model = app.state.model
    assert model is not None  # build_app wires the model subsystem
    model.migrate()
    yield app, state_dir, None
    shutil.rmtree(state_dir, ignore_errors=True)


@pytest.fixture
async def fake(env):
    """A fake CH API server bound at the VM's expected socket path."""
    app, state_dir, _ = env
    socket_path = state_dir / "vms" / WID / "api.sock"
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    server = FakeCH(socket_path)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


def spec(tmp_path: Path, egress: bool = False) -> VmSpec:
    # The base rootfs must exist: launch reads its virtual size for
    # the overlay (#14).
    base = tmp_path / "rootfs.ext4"
    if not base.is_file():
        with base.open("wb") as handle:
            handle.truncate(8 * 1024 * 1024)
    return VmSpec(
        workspace_id=WID,
        kernel=tmp_path / "vmlinux",
        rootfs=base,
        egress=egress,
    )


def test_vm_config_matches_v52_schema(tmp_path: Path) -> None:
    config = vm_config(
        VmSpec(
            workspace_id=WID,
            kernel=tmp_path / "k",
            rootfs=tmp_path / "r",
            cpus=4,
            mem_mib=2048,
        ),
        disk_entries(tmp_path, WID),
    )
    assert config["cpus"] == {"boot_vcpus": 4, "max_vcpus": 4}
    assert config["memory"] == {"size": 2048 * 1024 * 1024}
    assert config["payload"]["kernel"] == str(tmp_path / "k")
    assert config["payload"]["cmdline"] == DEFAULT_CMDLINE
    assert config["disks"] == disk_entries(tmp_path, WID)
    assert config["serial"] == {"mode": "Off"}
    assert config["console"] == {"mode": "Off"}
    assert "initramfs" not in config["payload"]


def test_vm_config_sends_nested_only_when_asked(tmp_path: Path) -> None:
    """#1140: the daemon's ``nested`` setting adds ``cpus.nested``
    to the vm.create body; off, the key stays out, so the payload
    keeps the shape every pre-setting cloud-hypervisor release
    took."""
    plain = vm_config(
        VmSpec(workspace_id=WID, kernel=tmp_path / "k", rootfs=tmp_path / "r"),
        disk_entries(tmp_path, WID),
    )
    assert "nested" not in plain["cpus"]
    asked = vm_config(
        VmSpec(workspace_id=WID, kernel=tmp_path / "k", rootfs=tmp_path / "r"),
        disk_entries(tmp_path, WID),
        nested=True,
    )
    assert asked["cpus"] == {"boot_vcpus": 4, "max_vcpus": 4, "nested": True}
    # The flag is the one difference.
    assert {k: v for k, v in asked.items() if k != "cpus"} == {
        k: v for k, v in plain.items() if k != "cpus"
    }


def test_disk_entries_carry_overlay_and_home(tmp_path: Path) -> None:
    """The VM's disks (#14): writable overlay over the base first,
    home volume second — position makes the root device."""
    overlay, home = disk_entries(tmp_path, WID)
    assert overlay == {
        "path": str(tmp_path / "vms" / WID / "root.qcow2"),
        "readonly": False,
        "image_type": "Qcow2",
        "backing_files": True,
    }
    assert home == {
        "path": str(tmp_path / "volumes" / f"{WID}.ext4"),
        "readonly": False,
        "image_type": "Raw",
    }


def test_vm_config_with_initrd(tmp_path: Path) -> None:
    config = vm_config(
        VmSpec(
            workspace_id=WID,
            kernel=tmp_path / "k",
            rootfs=tmp_path / "r",
            initrd=tmp_path / "i",
        ),
        disk_entries(tmp_path, WID),
    )
    assert config["payload"]["initramfs"] == str(tmp_path / "i")


def test_map_ch_state_covers_v52_states() -> None:
    assert map_ch_state("Running") == VmStatus.RUNNING
    assert map_ch_state("Paused") == VmStatus.PAUSED
    assert map_ch_state("Created") == VmStatus.STARTING
    assert map_ch_state("Shutdown") == VmStatus.STOPPED
    assert map_ch_state("SomethingNew") == VmStatus.UNKNOWN
    assert map_ch_state(None) == VmStatus.UNKNOWN


async def test_launch_puts_create_then_boot(env, fake, tmp_path: Path) -> None:
    app, state_dir, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    methods = [(m, p) for m, p, _b in fake.requests]
    assert methods == [
        ("PUT", "/api/v1/vm.create"),
        ("PUT", "/api/v1/vm.boot"),
    ]
    body = dict(fake.requests[0][2])
    assert body["payload"]["kernel"] == str(tmp_path / "vmlinux")
    assert body["memory"]["size"] == 8192 * 1024 * 1024
    # The VM boots its persistent artifacts (#14), never the base.
    assert body["disks"] == disk_entries(state_dir, WID)
    await app.state.microvm.kill(WID)  # reap the stub VMM


async def test_launch_sends_the_nested_flag_when_the_setting_is_on(
    env, fake, tmp_path: Path
) -> None:
    """#1140: the daemon's ``nested`` setting reaches vm.create as
    ``cpus.nested``; off, the key stays out of every launch's
    payload — the driver reads the setting at each start."""
    app, _state_dir, _ = env

    def creates() -> list[dict]:
        return [
            body
            for _method, path, body in fake.requests
            if path == "/api/v1/vm.create"
        ]

    await app.state.microvm.launch(spec(tmp_path))
    await app.state.microvm.kill(WID)
    app.state.settings.vmm.nested = True
    await app.state.microvm.launch(spec(tmp_path))
    await app.state.microvm.kill(WID)
    plain, asked = [dict(body)["cpus"] for body in creates()]
    assert "nested" not in plain
    assert asked["nested"] is True


async def test_failed_boot_lands_stopped_even_with_a_recycled_pid(
    env, tmp_path: Path
) -> None:
    """The #158 wrinkle, pinned dead on the post-#154 daemon.

    The incident: ``vm.boot`` failed (vsock ``AddrInUse``), and
    the workspace reported ``unknown`` -- a status matching
    neither the disk nor the VM -- because the dead-socket probe's
    liveness check was a bare pid test a recycled pid satisfied.
    Now the failed launch reaps its spawn and the probe consults
    the identity check: a dead socket plus a pidfile naming an
    innocent process reports ``stopped``, the status the next
    ``msks start`` retries from.
    """
    app, state_dir, _ = env
    driver = app.state.microvm.local
    vm_dir = state_dir / "vms" / WID
    vm_dir.mkdir(parents=True, exist_ok=True)
    server = FakeCH(
        state_dir / "vms" / WID / "api.sock",
        responses={
            ("PUT", "/api/v1/vm.boot"): (
                500,
                '["Error from API","The VM could not boot",'
                '"Error from device manager",'
                '"Cannot create virtio-vsock backend",'
                '"Error binding to the host-side Unix socket",'
                '"Address already in use (os error 98)"]',
            )
        },
    )
    await server.start()
    try:
        with pytest.raises(MicrovmError, match="The VM could not boot"):
            await app.state.microvm.launch(spec(tmp_path))
        # The failed launch reaped its spawn: registered nowhere,
        # no zombie left under the pidfile.
        assert WID not in driver._procs
        pid = int((vm_dir / "ch.pid").read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        await server.stop()
    # The pre-#154 ``unknown`` trigger, verbatim: a dead socket
    # file at the name (Python 3.14's asyncio unlinks the server's
    # socket on close, so the residue is re-created the way a
    # hard-killed VMM leaves it) plus a pidfile naming a live,
    # innocent process.
    innocent = await asyncio.create_subprocess_exec(
        "sleep",
        "600",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    (vm_dir / "ch.pid").write_text(str(innocent.pid))
    try:
        bind_then_abandon(vm_dir / "api.sock")
        info = await app.state.microvm.info(WID)
        assert info.status is VmStatus.STOPPED
        assert info.pid == innocent.pid
    finally:
        innocent.kill()
        await innocent.wait()
    # Recovery is a plain start: fresh API server, fresh spawn,
    # and the boot lands running.
    (vm_dir / "api.sock").unlink()
    fresh = FakeCH(state_dir / "vms" / WID / "api.sock")
    await fresh.start()
    try:
        await app.state.microvm.launch(spec(tmp_path))
        assert (await app.state.microvm.info(WID)).status is VmStatus.RUNNING
    finally:
        await fresh.stop()


async def test_launch_error_maps_and_reaps_process(
    env, tmp_path: Path
) -> None:
    app, state_dir, _ = env
    socket_path = state_dir / "vms" / WID / "api.sock"
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    server = FakeCH(
        socket_path, responses={("PUT", "/api/v1/vm.create"): (500, "boom")}
    )
    await server.start()
    try:
        with pytest.raises(MicrovmError) as excinfo:
            await app.state.microvm.launch(spec(tmp_path))
        assert excinfo.value.status == 500
    finally:
        await server.stop()
    proc = app.state.microvm.local._procs.get(WID)
    assert proc is None or proc.returncode is not None


async def test_dir_rejects_unsafe_ids(env) -> None:
    app, _, _ = env
    driver = app.state.microvm.local
    for bad in ("..", ".", "", "a/b", "a\\b", " spaced"):
        with pytest.raises(MicrovmError, match="unsafe workspace id"):
            driver._dir(bad)


async def test_launch_rejects_overlong_socket_path(tmp_path: Path) -> None:
    deep = tmp_path / ("x" * 90) / ("y" * 30)
    settings = Settings(
        vmm=VmmSettings(cloud_hypervisor="false", state_dir=deep)
    )
    app = build_app(settings)
    microvm = app.state.microvm
    assert microvm is not None  # build_app wires the microvm subsystem
    with pytest.raises(MicrovmError, match="AF_UNIX"):
        await microvm.launch(spec(tmp_path))


async def test_launch_rejects_double_launch(env, fake, tmp_path: Path) -> None:
    app, _, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    with pytest.raises(MicrovmError, match="already exists"):
        await app.state.microvm.launch(spec(tmp_path))
    await app.state.microvm.kill(WID)


async def test_launch_refuses_a_live_untracked_vmm(
    env, tmp_path: Path
) -> None:
    """The #56 shape through the launch path: a restarted daemon
    finds a live VMM by its pidfile, and the start refuses — the
    launch reconciliation adopts residue, never a live VMM."""
    app, state_dir, _ = env
    stub = await spawn_stub_vmm(app)
    (state_dir / "vms" / WID / "ch.pid").write_text(str(stub.pid))
    try:
        with pytest.raises(MicrovmError, match="already exists"):
            await app.state.microvm.launch(spec(tmp_path))
    finally:
        stub.kill()
        await stub.wait()


async def test_launch_reconciles_a_self_exited_vmm(
    env, fake, tmp_path: Path
) -> None:
    """#825: a VMM that exited outside the stop flow — the guest's
    own poweroff at a console, or a guest landing its shutdown
    just past a stop deadline — wedged every later start on the
    stale tracked entry (503 "already exists") until an operator
    passed a stop. The start now reaps the entry and boots."""
    app, _, _ = env
    driver = app.state.microvm.local
    await app.state.microvm.launch(spec(tmp_path))
    dead = driver._procs[WID]
    dead.kill()  # the guest powered itself off; the VMM exited
    await dead.wait()  # reaped: returncode recorded, entry stale
    assert WID in driver._procs  # the wedge: no stop flow ran
    await app.state.microvm.launch(spec(tmp_path))  # was the 503
    assert (await app.state.microvm.info(WID)).status is VmStatus.RUNNING
    assert driver._procs[WID] is not dead  # the fresh spawn is tracked
    await app.state.microvm.kill(WID)


async def test_launch_reconciles_share_daemons_after_a_self_exit(
    env, fake, tmp_path: Path, monkeypatch
) -> None:
    """#825's mounts half: a VMM that exits on its own leaves its
    share daemons behind, and the relaunch must stop them — the
    tracked pair is never orphaned behind the fresh spawn, and a
    daemon still serving never refuses the restart."""
    app, _, _ = env
    driver = app.state.microvm.local
    share = tmp_path / "proj"
    share.mkdir()
    app.state.settings.mounts = MountSettings(host_roots=(str(tmp_path),))

    async def at_floor(binary: str) -> tuple[int, ...]:
        return (1, 13, 3)

    monkeypatch.setattr(driver, "_virtiofsd_version", at_floor)

    async def fake_spawn_fs(binary, args, log_path, fd, missing):
        proc = FakeProc()  # alive until terminate, like a daemon
        return proc

    monkeypatch.setattr(driver, "_spawn_fs", fake_spawn_fs)
    mounted = replace(
        spec(tmp_path), mounts=(MountSpec(host=str(share), guest="/mnt/proj"),)
    )
    await app.state.microvm.launch(mounted)
    first = driver._fs_procs[WID]
    dead = driver._procs[WID]
    dead.kill()  # the guest powered itself off; the VMM exited
    await dead.wait()
    assert first[0].returncode is None  # its daemons outlived it
    await app.state.microvm.launch(mounted)  # was the 503
    assert [proc.terminated for proc in first] == [True]
    assert driver._fs_procs[WID] is not first  # the fresh pair serves
    assert (await app.state.microvm.info(WID)).status is VmStatus.RUNNING
    await app.state.microvm.kill(WID)


async def test_launch_reconciles_untracked_share_daemons_after_a_self_exit(
    env, fake, tmp_path: Path, monkeypatch
) -> None:
    """The restarted-daemon half of #825's mounts story: the new
    daemon tracks neither the VMM (it exited before the restart)
    nor the share daemons still alive behind their pidfiles. The
    relaunch sweeps them by pidfile — the old code orphaned them
    behind the fresh spawn, leaving daemons no stop could find."""
    app, state_dir, _ = env
    driver = app.state.microvm.local
    share = tmp_path / "proj"
    share.mkdir()
    app.state.settings.mounts = MountSettings(host_roots=(str(tmp_path),))

    async def at_floor(binary: str) -> tuple[int, ...]:
        return (1, 13, 3)

    monkeypatch.setattr(driver, "_virtiofsd_version", at_floor)

    async def fake_spawn_fs(binary, args, log_path, fd, missing):
        return FakeProc()

    monkeypatch.setattr(driver, "_spawn_fs", fake_spawn_fs)
    mounted = replace(
        spec(tmp_path), mounts=(MountSpec(host=str(share), guest="/mnt/proj"),)
    )
    vm_dir = state_dir / "vms" / WID
    vm_dir.mkdir(parents=True, exist_ok=True)
    tag = mount_tag(mounted.mounts[0])
    # A predecessor daemon's leftovers: a share daemon whose argv
    # names its socket (so the pidfile kill accepts it) beside a
    # dead VMM's pidfile — nothing is tracked.
    daemon = await socket_sleeper(fs_socket_path(vm_dir, tag), vm_dir / "up")
    fs_pidfile_path(vm_dir, tag).write_text(str(daemon.pid))
    dead_vmm = await asyncio.create_subprocess_exec("sleep", "0.1")
    (vm_dir / "ch.pid").write_text(str(dead_vmm.pid))
    await dead_vmm.wait()
    await app.state.microvm.launch(mounted)
    assert await local_mod.pid_dead_by(daemon.pid, 5.0)  # swept, not orphaned
    pidfile = fs_pidfile_path(vm_dir, tag)
    assert pidfile.read_text().split()[0] == str(  # names the fresh daemon
        driver._fs_procs[WID][0].pid
    )
    assert (await app.state.microvm.info(WID)).status is VmStatus.RUNNING
    await app.state.microvm.kill(WID)


async def test_launch_missing_binary_maps_to_error(
    env, tmp_path: Path
) -> None:
    app, _, _ = env
    app.state.settings.vmm.cloud_hypervisor = "/nonexistent/ch"
    with pytest.raises(MicrovmError, match="not found"):
        await app.state.microvm.launch(spec(tmp_path))


async def test_launch_binary_not_executable_maps_to_error(
    env, tmp_path: Path
) -> None:
    app, _, _ = env
    locked = tmp_path / "ch-locked"
    locked.write_text("#!/bin/sh\nsleep 600\n")
    locked.chmod(0o644)
    app.state.settings.vmm.cloud_hypervisor = str(locked)
    # The exec refusal the OS answers for a binary without its
    # executable bit (#1526): the start names the binary and the
    # refusal instead of surfacing a raw PermissionError.
    with pytest.raises(MicrovmError, match="cannot run"):
        await app.state.microvm.launch(spec(tmp_path))


async def test_launch_binary_wrong_format_maps_to_error(
    env, tmp_path: Path
) -> None:
    app, _, _ = env
    foreign = tmp_path / "ch-foreign-arch"
    foreign.write_text("not an ELF and not a script\n")
    foreign.chmod(0o755)
    app.state.settings.vmm.cloud_hypervisor = str(foreign)
    # ENOEXEC — a binary built for another architecture (#1526):
    # the other half of the exec refusals the spawn now names.
    with pytest.raises(MicrovmError, match="cannot run"):
        await app.state.microvm.launch(spec(tmp_path))


async def test_launch_binary_exits_early_maps_to_error(
    env, tmp_path: Path
) -> None:
    app, _, _ = env
    app.state.settings.vmm.cloud_hypervisor = "false"
    # The client's TUI keys its msksd doctor hint on the first words
    # of this message (msks.client.tui.refusal.VMM_EXITED, #1139):
    # the regex is built from that constant, so a reword here fails
    # this test until the client's copy follows.
    phrase = VMM_EXITED + r" -?\d+ before serving"
    with pytest.raises(MicrovmError, match=phrase):
        await app.state.microvm.launch(spec(tmp_path))


async def test_launch_socket_timeout(env, tmp_path: Path) -> None:
    app, _, _ = env
    app.state.settings.vmm.socket_wait_timeout_s = 0.05
    # No fake server bound: the socket never appears.
    with pytest.raises(MicrovmTimeoutError, match="never appeared"):
        await app.state.microvm.launch(spec(tmp_path))
    proc = app.state.microvm.local._procs.get(WID)
    assert proc is None or proc.returncode is not None


async def test_info_absent_when_no_dir(env) -> None:
    app, _, _ = env
    info = await app.state.microvm.info("nope")
    assert info.status is VmStatus.ABSENT


async def test_info_stopped_when_socket_gone(
    env, fake, tmp_path: Path
) -> None:
    app, _, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    await fake.stop()
    info = await app.state.microvm.info(WID)
    assert info.status is VmStatus.STOPPED
    assert info.pid  # pid file written
    await app.state.microvm.kill(WID)


async def test_info_running_via_api(env, fake, tmp_path: Path) -> None:
    app, _, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    info = await app.state.microvm.info(WID)
    assert info.status is VmStatus.RUNNING
    await app.state.microvm.kill(WID)


async def test_info_created_maps_to_starting(
    env, fake, tmp_path: Path
) -> None:
    app, _, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    fake.state = {"state": "Created"}
    info = await app.state.microvm.info(WID)
    assert info.status is VmStatus.STARTING
    await app.state.microvm.kill(WID)


async def test_info_unknown_on_api_error_with_live_pid(
    env, fake, tmp_path: Path
) -> None:
    app, _, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    fake.responses = {("GET", "/api/v1/vm.info"): (500, "oops")}
    info = await app.state.microvm.info(WID)
    assert info.status is VmStatus.UNKNOWN
    await app.state.microvm.kill(WID)


async def test_info_stopped_on_stale_socket_with_dead_pid(env) -> None:
    # A SIGKILLed VMM leaves the socket file behind; the pid is dead.
    app, state_dir, _ = env
    vm_dir = state_dir / "vms" / WID
    vm_dir.mkdir(parents=True)
    (vm_dir / "api.sock").write_bytes(b"")
    (vm_dir / "ch.pid").write_text("4000000")
    info = await app.state.microvm.info(WID)
    assert info.status is VmStatus.STOPPED


async def test_info_non_dict_document_maps_to_unknown(
    env, fake, tmp_path: Path
) -> None:
    app, _, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    fake.responses = {("GET", "/api/v1/vm.info"): (200, "null")}
    info = await app.state.microvm.info(WID)
    assert info.status is VmStatus.UNKNOWN
    await app.state.microvm.kill(WID)


async def test_shutdown_graceful(env, fake, tmp_path: Path) -> None:
    app, _, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    proc = app.state.microvm.local._procs[WID]

    def guest_powers_off() -> None:
        fake.state = {"state": "Shutdown"}
        proc.terminate()

    fake.on_shutdown.append(guest_powers_off)
    await app.state.microvm.shutdown(WID, timeout_s=5)
    assert ("PUT", "/api/v1/vm.power-button") in [
        (m, p) for m, p, _b in fake.requests
    ]


async def test_shutdown_represses_button_when_guest_ignores_it(
    env, fake, tmp_path: Path, monkeypatch
) -> None:
    """A press during early boot lands before logind listens and is
    dropped; the driver presses again instead of burning the whole
    deadline on the one lost event (#14). The re-press delivers on
    x86_64: cloud-hypervisor's arm64 pulse is one-way (#826), where
    the first press is the only deliverable one and the deadline
    carries the rest."""
    app, _, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    proc = app.state.microvm.local._procs[WID]
    monkeypatch.setattr(local_mod.driver, "POWER_REPRESS_S", 0.05)
    presses = 0

    def stubborn_until_third_press() -> None:
        nonlocal presses
        presses += 1
        if presses >= 3:
            fake.state = {"state": "Shutdown"}
            proc.terminate()

    fake.on_shutdown.append(stubborn_until_third_press)
    await app.state.microvm.shutdown(WID, timeout_s=5)
    assert presses == 3


async def test_shutdown_timeout_when_guest_never_powers_off(
    env, fake, tmp_path: Path
) -> None:
    app, _, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    with pytest.raises(MicrovmTimeoutError, match="did not power off"):
        await app.state.microvm.shutdown(WID, timeout_s=0.2)
    await app.state.microvm.kill(WID)


async def test_shutdown_without_socket_is_noop(env, tmp_path: Path) -> None:
    app, state_dir, _ = env
    (state_dir / "vms" / WID).mkdir(parents=True)
    assert (
        await app.state.microvm.shutdown(WID) is None
    )  # already-stopped is success
    assert WID not in app.state.microvm.driver._procs


async def test_shutdown_without_process_ref_terminates_pidfile_pid(
    env, fake
) -> None:
    app, state_dir, _ = env
    fake.state = {"state": "Shutdown"}
    sleeper = await spawn_stub_vmm(app)
    (state_dir / "vms" / WID / "ch.pid").write_text(str(sleeper.pid))
    await app.state.microvm.shutdown(WID, timeout_s=5)
    await sleeper.wait()


async def test_shutdown_timeout_when_vmm_ignores_sigterm(
    env, tmp_path: Path
) -> None:
    # A stub that traps SIGTERM: the guest powers off, the VMM refuses to die.
    app, state_dir, _ = env
    stubborn = tmp_path / "ch-stubborn"
    ready = tmp_path / "stubborn-ready"
    stubborn.write_text(
        "#!/usr/bin/env python3\n"
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"open({str(ready)!r}, 'w').close()\n"
        "time.sleep(600)\n"
    )
    stubborn.chmod(0o755)
    app.state.settings.vmm.cloud_hypervisor = str(stubborn)
    socket_path = state_dir / "vms" / WID / "api.sock"
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    server = FakeCH(socket_path)
    server.state = {"state": "Shutdown"}
    await server.start()
    try:
        await app.state.microvm.launch(spec(tmp_path))
        proc = app.state.microvm.local._procs[WID]
        # Wait out interpreter startup: the handler must be installed
        # before shutdown's SIGTERM, or the stub dies to it (the race
        # flaked ~50% of -n auto runs; #154 review round 2).
        for _ in range(100):
            if ready.exists():
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("stubborn stub never became ready")
        with pytest.raises(
            MicrovmTimeoutError, match="did not exit after SIGTERM"
        ):
            await app.state.microvm.shutdown(WID, timeout_s=0.5)
    finally:
        await server.stop()
    await app.state.microvm.kill(WID)
    await proc.wait()  # reap: no orphaned-Process GC warning


async def test_shutdown_without_pidfile_returns_after_guest_down(
    env, fake
) -> None:
    app, state_dir, _ = env
    fake.state = {"state": "Shutdown"}
    await app.state.microvm.shutdown(WID, timeout_s=5)
    assert not (state_dir / "vms" / WID / "ch.pid").exists()


async def test_kill_via_pidfile(env, tmp_path: Path) -> None:
    app, state_dir, _ = env
    vm_dir = state_dir / "vms" / WID
    vm_dir.mkdir(parents=True)
    sleeper = await spawn_stub_vmm(app)
    (vm_dir / "ch.pid").write_text(str(sleeper.pid))
    await app.state.microvm.kill(WID)
    await sleeper.wait()
    with pytest.raises(ProcessLookupError):
        os.kill(sleeper.pid, 0)


async def test_kill_unknown_workspace_is_success(env) -> None:
    # Killing an absent VM is success (the absent-VM contract): a
    # never-started workspace must stay deletable.
    app, _, _ = env
    assert (
        await app.state.microvm.kill("ghost") is None
    )  # the absent-VM contract
    assert "ghost" not in app.state.microvm.driver._procs


async def test_shutdown_stale_socket_is_stopped(env, tmp_path: Path) -> None:
    # A dead VMM leaves its api socket file behind: connect() then
    # fails ECONNREFUSED (not ENOENT), which shutdown must treat as
    # already-stopped instead of wedging the caller (found by the
    # appliance e2e: delete-after-stop 500'd exactly this way).
    app, state_dir, _ = env
    vm_dir = state_dir / "vms" / WID
    vm_dir.mkdir(parents=True)
    (vm_dir / "api.sock").write_bytes(b"")  # stale: no VMM behind it
    dead = await asyncio.create_subprocess_exec("sleep", "0.1")
    (vm_dir / "ch.pid").write_text(str(dead.pid))
    await dead.wait()
    assert (
        await app.state.microvm.shutdown(WID, timeout_s=1) is None
    )  # no wedge
    assert WID not in app.state.microvm.driver._procs


async def test_cleanup_removes_dir_and_reaps_running_vmm(
    env, fake, tmp_path: Path
) -> None:
    app, state_dir, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    proc = app.state.microvm.local._procs[WID]
    await app.state.microvm.cleanup(WID)
    assert not (state_dir / "vms" / WID).exists()
    # The home volume dies with the workspace (#14), never with a stop.
    assert not persist.home_volume_path(state_dir, WID).exists()
    with pytest.raises(ProcessLookupError):
        os.kill(proc.pid, 0)  # killed and reaped, not orphaned
    await app.state.microvm.cleanup("ghost")  # absent VM: plain success


async def test_prepare_creates_artifacts(env, tmp_path: Path) -> None:
    app, state_dir, _ = env
    await app.state.microvm.prepare(spec(tmp_path))
    assert persist.overlay_path(state_dir, WID).is_file()
    assert persist.home_volume_path(state_dir, WID).is_file()


async def test_prepare_refuses_a_predecessors_artifacts(
    env, tmp_path: Path
) -> None:
    """Create never reuses another workspace-of-the-same-id's data.

    The leftover is what a failed create whose cleanup could not
    remove its files leaves behind; adopting it silently would hand
    the new workspace the predecessor's root and /home.
    """
    app, state_dir, _ = env
    home = persist.home_volume_path(state_dir, WID)
    home.parent.mkdir(parents=True, exist_ok=True)
    home.write_bytes(b"predecessor's data")
    with pytest.raises(MicrovmError, match="already exists.*remove it"):
        await app.state.microvm.prepare(spec(tmp_path))
    assert not persist.overlay_path(state_dir, WID).exists()


async def test_launch_heals_a_volume_only_leftover(
    env, fake, tmp_path: Path
) -> None:
    """Launch heals an artifact pair with only the volume present: the
    overlay is recreated (data recovery), the volume is kept as data."""
    app, state_dir, _ = env
    home = persist.home_volume_path(state_dir, WID)
    home.parent.mkdir(parents=True, exist_ok=True)
    home.write_bytes(b"predecessor's data")
    await app.state.microvm.launch(spec(tmp_path))
    assert persist.overlay_path(state_dir, WID).is_file()
    assert home.read_bytes() == b"predecessor's data"
    await app.state.microvm.kill(WID)


async def test_prepare_failure_rolls_back_the_pair(
    env, tmp_path: Path
) -> None:
    """The round-two wedge repro: a tool failure after the volume is
    made must leave NO artifact, or the strict next create refuses
    the id forever (the daemon's own leftover)."""
    app, state_dir, _ = env
    qemu = tmp_path / "qemu-img"
    qemu.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  info)\n"
        '    printf \'{"format":"raw","virtual-size":8388608}\\n\'\n'
        "    ;;\n"
        "  create)\n"
        "    exit 1\n"
        "    ;;\n"
        "esac\n"
    )
    qemu.chmod(0o755)
    with pytest.raises(MicrovmError, match="qemu-img create.*failed"):
        await app.state.microvm.prepare(spec(tmp_path))
    assert not persist.overlay_path(state_dir, WID).exists()
    assert not persist.home_volume_path(state_dir, WID).exists()
    # Tool fixed: the retry creates the pair and succeeds — the id is
    # not wedged.
    qemu.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  info)\n"
        '    printf \'{"format":"raw","virtual-size":8388608}\\n\'\n'
        "    ;;\n"
        "  create)\n"
        "    shift\n"
        '    while [ "$#" -gt 1 ]; do\n'
        '      case "$1" in -f|-F|-b) shift 2 ;; *) break ;; esac\n'
        "    done\n"
        '    : > "$1"\n'
        "    ;;\n"
        "esac\n"
    )
    await app.state.microvm.prepare(spec(tmp_path))
    assert persist.overlay_path(state_dir, WID).is_file()
    assert persist.home_volume_path(state_dir, WID).is_file()


async def test_launch_heals_missing_artifacts(
    env, fake, tmp_path: Path
) -> None:
    """A workspace row predating #14, or a crash mid-create, gets its
    artifacts back on the next start — data that exists is kept."""
    app, state_dir, _ = env
    overlay = persist.overlay_path(state_dir, WID)
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_bytes(b"precious root writes")
    await app.state.microvm.launch(spec(tmp_path))
    assert overlay.read_bytes() == b"precious root writes"
    assert persist.home_volume_path(state_dir, WID).is_file()
    await app.state.microvm.kill(WID)


async def test_launch_missing_base_maps_to_error(env, tmp_path: Path) -> None:
    app, _state_dir, _ = env
    broken = VmSpec(
        workspace_id=WID,
        kernel=tmp_path / "vmlinux",
        rootfs=tmp_path / "never-built.ext4",
        egress=False,
    )
    with pytest.raises(MicrovmError, match="base image.*not found"):
        await app.state.microvm.launch(broken)


async def test_reset_drops_overlay_keeps_home(
    env, fake, tmp_path: Path
) -> None:
    app, state_dir, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    await app.state.microvm.kill(WID)
    await app.state.microvm.reset(WID)
    assert not persist.overlay_path(state_dir, WID).exists()
    assert persist.home_volume_path(state_dir, WID).is_file()


async def test_launch_heal_bumps_the_disk_epoch(
    env, fake, tmp_path: Path
) -> None:
    """#697: a boot that heals a *missing overlay* recreates the
    guest's root — and with it the ssh host keys the first boot
    writes there (#110) — so the row's disk epoch advances and the
    client rotates its host-key cache. A boot with the overlay
    present (the stop/start cycle) bumps nothing."""
    app, state_dir, _ = env
    await app.state.model.create_workspace(spec(tmp_path))
    await app.state.microvm.launch(spec(tmp_path))
    first = await app.state.model.get_ssh_key(WID)
    assert first["disk_epoch"] == 1  # the launch healed a lost overlay
    await app.state.microvm.kill(WID)
    await app.state.microvm.launch(spec(tmp_path))
    again = await app.state.model.get_ssh_key(WID)
    assert again["disk_epoch"] == 1  # the healed pair persists; no bump
    assert persist.overlay_path(state_dir, WID).is_file()


async def test_launch_after_prepare_keeps_the_epoch_zero(
    env, fake, tmp_path: Path
) -> None:
    """The create path's shape: prepare lands the artifacts before
    the row, so a first start finds its overlay and never bumps
    (#697)."""
    app, _state_dir, _ = env
    await app.state.microvm.prepare(spec(tmp_path))
    await app.state.model.create_workspace(spec(tmp_path))
    await app.state.microvm.launch(spec(tmp_path))
    assert (await app.state.model.get_ssh_key(WID))["disk_epoch"] == 0
    await app.state.microvm.kill(WID)


async def test_reset_bumps_the_disk_epoch(env, fake, tmp_path: Path) -> None:
    """A factory reset drops the overlay deliberately (#697): the
    next boot's heal regenerates the guest's ssh host keys, and the
    epoch says so the moment the overlay goes."""
    app, _state_dir, _ = env
    await app.state.model.create_workspace(spec(tmp_path))
    await app.state.microvm.launch(spec(tmp_path))
    await app.state.microvm.kill(WID)
    await app.state.microvm.reset(WID)
    assert (await app.state.model.get_ssh_key(WID))["disk_epoch"] == 2


async def test_reset_without_an_overlay_bumps_nothing(
    env, tmp_path: Path
) -> None:
    """#697 review: a reset of a workspace with no overlay to drop
    (a never-started pre-#14 row, a second reset in a row)
    advances the epoch for nothing — the epoch stays an honest
    count of overlay recreations."""
    app, _state_dir, _ = env
    await app.state.model.create_workspace(spec(tmp_path))
    await app.state.microvm.reset(WID)
    assert (await app.state.model.get_ssh_key(WID))["disk_epoch"] == 0
    await app.state.microvm.reset(WID)
    assert (await app.state.model.get_ssh_key(WID))["disk_epoch"] == 0


async def test_launch_bakes_bump_the_seed_epoch(
    env, fake, tmp_path: Path
) -> None:
    """#803: every start that bakes or renews the seed advances the
    row's seed epoch *ahead* of the bake, and a start that leaves
    the seed alone advances nothing — the counter the identity
    endpoint serves and the client rotates its host-key cache on.
    The first bake here rides the seed-absent branch (this launch
    never prepared), the second the CA-marker drift (the
    mounts-stale trigger is the same path, pinned in
    test_persist)."""
    app, state_dir, _ = env
    seeded = replace(spec(tmp_path), ssh_pubkey="ssh-ed25519 AAAA test key")
    await app.state.model.create_workspace(seeded)
    await app.state.microvm.launch(seeded)
    # The first boot baked a seed: event one.
    assert (await app.state.model.get_ssh_key(WID))["seed_epoch"] == 1
    await app.state.microvm.kill(WID)
    # The CA marker beside the seed drifts: the next start renews —
    # event two, whatever content the bake hashes.
    persist.seed_ca_mark(state_dir / "vms" / WID).unlink()
    await app.state.microvm.launch(seeded)
    assert (await app.state.model.get_ssh_key(WID))["seed_epoch"] == 2
    await app.state.microvm.kill(WID)
    # An unchanged seed records nothing: the counter stands as the
    # last bake left it.
    await app.state.microvm.launch(seeded)
    assert (await app.state.model.get_ssh_key(WID))["seed_epoch"] == 2
    await app.state.microvm.kill(WID)


async def test_launch_after_prepare_keeps_the_seed_epoch_zero(
    env, fake, tmp_path: Path
) -> None:
    """The create path's shape, the disk epoch's twin (#697):
    prepare lands the plain seed before the row exists, so the
    first start finds a clean seed and bumps nothing — the
    workspace's first pin lands in the unrotated directory."""
    app, _state_dir, _ = env
    seeded = replace(spec(tmp_path), ssh_pubkey="ssh-ed25519 AAAA test key")
    await app.state.microvm.prepare(seeded)
    await app.state.model.create_workspace(seeded)
    await app.state.microvm.launch(seeded)
    assert (await app.state.model.get_ssh_key(WID))["seed_epoch"] == 0
    await app.state.microvm.kill(WID)


async def test_reset_refuses_a_running_vm(env, fake, tmp_path: Path) -> None:
    app, _state_dir, _ = env
    await app.state.microvm.launch(spec(tmp_path))
    with pytest.raises(MicrovmError, match="stop it before reset"):
        await app.state.microvm.reset(WID)
    await app.state.microvm.kill(WID)


async def test_driver_resolution_and_validation(env) -> None:
    app, _, _ = env
    assert app.state.microvm.driver is app.state.microvm.local
    app.state.settings.vmm.driver = "bogus"
    with pytest.raises(MicrovmError, match="unknown vmm driver"):
        app.state.microvm.driver


async def test_terminate_without_proc_or_pid(env, tmp_path: Path) -> None:
    # _terminate with no tracked process and no pid file: a plain
    # return, no error (pin the arc explicitly — xdist/sysmon arc
    # capture is order-sensitive and CI missed this one once).
    app, state_dir, _ = env
    vm_dir = state_dir / "vms" / WID
    vm_dir.mkdir(parents=True)  # dir exists, no ch.pid
    await app.state.microvm.driver._terminate(
        WID, asyncio.get_running_loop().time() + 1
    )
    assert WID not in app.state.microvm.driver._procs  # the plain return


async def test_terminate_sigterms_pidfile_pid(env, tmp_path: Path) -> None:
    # _terminate with no tracked process but a live pidfile pid: the
    # pid gets SIGTERM (the orphaned-VMM path).
    app, state_dir, _ = env
    vm_dir = state_dir / "vms" / WID
    vm_dir.mkdir(parents=True)
    sleeper = await spawn_stub_vmm(app)
    (vm_dir / "ch.pid").write_text(str(sleeper.pid))
    await app.state.microvm.driver._terminate(
        WID, asyncio.get_running_loop().time() + 5
    )
    await sleeper.wait()  # reap the zombie; kill(pid,0) succeeds until then
    with pytest.raises(ProcessLookupError):
        os.kill(sleeper.pid, 0)


async def test_shutdown_escalates_when_api_dies_midcall(
    env, monkeypatch
) -> None:
    # The VMM looked alive but its API died between the liveness check
    # and the call: shutdown must fall through to SIGTERM (the
    # _terminate path), not surface a 500.
    app, state_dir, _ = env
    vm_dir = state_dir / "vms" / WID
    vm_dir.mkdir(parents=True)
    (vm_dir / "api.sock").write_bytes(b"")
    sleeper = await spawn_stub_vmm(app)
    (vm_dir / "ch.pid").write_text(str(sleeper.pid))

    async def die(self):
        raise MicrovmError("connection refused mid-call")

    monkeypatch.setattr(local_mod.CloudHypervisorApi, "power_button", die)
    await app.state.microvm.driver.shutdown(WID, timeout_s=2)
    await sleeper.wait()  # reap the zombie; kill(pid,0) succeeds until then
    with pytest.raises(ProcessLookupError):
        os.kill(sleeper.pid, 0)


def test_vm_config_with_console_socket(tmp_path: Path) -> None:
    config = vm_config(
        VmSpec(workspace_id=WID, kernel=tmp_path / "k", rootfs=tmp_path / "r"),
        disk_entries(tmp_path, WID),
        console_socket=tmp_path / "vms" / WID / "console.sock",
    )
    assert config["serial"] == {
        "mode": "Socket",
        "socket": str(tmp_path / "vms" / WID / "console.sock"),
    }
    assert config["console"] == {"mode": "Off"}


async def _fake_console_server(path: Path):
    """A unix server echoing bytes, as the getty's pty would."""

    async def handle(reader, writer):
        while True:
            data = await reader.read(4096)
            if not data:
                break
            writer.write(data.upper())
            await writer.drain()
        writer.close()

    return await asyncio.start_unix_server(handle, str(path))


async def test_console_connects_and_streams(env, tmp_path: Path) -> None:
    app, state_dir, _ = env
    sock = state_dir / "vms" / WID / "console.sock"
    sock.parent.mkdir(parents=True, exist_ok=True)
    # A live-seeming VMM: a stub whose cmdline passes the identity
    # check (#151).
    stub_vm = await spawn_stub_vmm(app)
    sock.parent.joinpath("ch.pid").write_text(str(stub_vm.pid))
    server = await _fake_console_server(sock)
    try:
        reader, writer = await app.state.microvm.console(WID)
        writer.write(b"ping\n")
        await writer.drain()
        assert await reader.readline() == b"PING\n"
        writer.close()
        await writer.wait_closed()
    finally:
        stub_vm.kill()
        await stub_vm.wait()
        server.close()
        await server.wait_closed()


async def test_close_console_stream_half_closes_and_drains(
    env, tmp_path: Path
) -> None:
    """The teardown's contract (#481): the peer sees a clean EOF
    (SHUT_WR, not an abortive close with unread bytes), the tail
    still in flight is drained, and the stream ends closed."""
    app, state_dir, _ = env
    sock = state_dir / "vms" / WID / "console.sock"
    sock.parent.mkdir(parents=True, exist_ok=True)
    stub_vm = await spawn_stub_vmm(app)
    sock.parent.joinpath("ch.pid").write_text(str(stub_vm.pid))
    seen_eof = asyncio.Event()

    async def handle(reader, writer):
        # The tail in flight at detach time: bytes the client has
        # not read when it starts closing.
        writer.write(b"tail-bytes\n")
        await writer.drain()
        await reader.read()  # returns b"" once the client half-closes
        seen_eof.set()
        writer.close()

    server = await asyncio.start_unix_server(handle, str(sock))
    try:
        reader, writer = await app.state.microvm.console(WID)
        await close_console_stream(reader, writer)
        assert seen_eof.is_set(), "the peer never saw the half-close EOF"
        assert writer.is_closing()
    finally:
        stub_vm.kill()
        await stub_vm.wait()
        server.close()
        await server.wait_closed()


async def test_close_console_stream_tolerates_a_held_reader() -> None:
    """#482 review's race pin: an endpoint cancelled by a client
    abort runs its teardown while the pump's reader coroutine is
    still mid-cancellation and holds the reader's waiter — the
    drain skips (RuntimeError), the half-close already landed, and
    the writer still closes."""
    import asyncio as aio

    class HeldReader:
        """A reader whose waiter another coroutine still owns."""

        def __init__(self) -> None:
            self._waiter = aio.get_running_loop().create_future()

        async def read(self, n=-1):
            # The RuntimeError path the drain tolerates: the waiter
            # is pre-set, exactly as a mid-cancellation pump leaves
            # it, so the read must refuse before any data flows.
            raise RuntimeError(
                "read() called while another coroutine "
                "is already waiting for incoming data"
            )

    class Writer:
        closed = False

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            return None

    reader, writer = HeldReader(), Writer()
    await close_console_stream(reader, writer)
    assert writer.closed


async def test_close_console_stream_tolerates_socketless_writers() -> None:
    """A writer that models no real socket (fakes, stub drivers)
    skips the half-close, idles out the drain, and still closes
    the stream — the teardown never raises.
    """

    class SocketlessWriter:
        def get_extra_info(self, name):
            return None

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            return None

    class ChattyReader:
        """A stream that always has one more byte: the drain loop
        runs to its deadline cap instead of an EOF."""

        async def read(self, n):
            return b"x"

    writer = SocketlessWriter()
    await asyncio.wait_for(close_console_stream(ChattyReader(), writer), 5)
    assert writer.closed


async def test_close_console_stream_half_closes_through_pseudo_sockets(
    env, tmp_path: Path
) -> None:
    """uvloop's get_extra_info("socket") is a PseudoSocket that
    answers shutdown with TypeError but carries the fd (#481 CI:
    the daemon's teardown crashed on it). The half-close goes
    through the fd, and the peer still sees a clean EOF.
    """
    app, state_dir, _ = env
    sock = state_dir / "vms" / WID / "console.sock"
    sock.parent.mkdir(parents=True, exist_ok=True)
    stub_vm = await spawn_stub_vmm(app)
    sock.parent.joinpath("ch.pid").write_text(str(stub_vm.pid))
    seen_eof = asyncio.Event()

    async def handle(reader, writer):
        await reader.read()  # b"" once the client half-closes
        seen_eof.set()
        writer.close()

    server = await asyncio.start_unix_server(handle, str(sock))
    try:
        reader, writer = await app.state.microvm.console(WID)

        class PseudoSocket:
            """The uvloop shape: fileno yes, shutdown no."""

            def __init__(self, fd):
                self.fd = fd

            def fileno(self):
                return self.fd

            def shutdown(self, how):
                raise TypeError("transport sockets do not support shutdown()")

        real_fd = writer.get_extra_info("socket").fileno()
        writer.get_extra_info = lambda name: (
            PseudoSocket(real_fd) if name == "socket" else None
        )
        await close_console_stream(reader, writer)
        assert seen_eof.is_set(), "the fd-wrapped half-close never landed"
    finally:
        stub_vm.kill()
        await stub_vm.wait()
        server.close()
        await server.wait_closed()


async def test_console_without_vm_fails_fast(env, monkeypatch) -> None:
    app, _, _ = env
    app.state.settings.vmm.console_wait_timeout_s = 0.1
    with pytest.raises(MicrovmError, match="no live VMM"):
        await app.state.microvm.console(WID)


async def test_default_console_unsupported() -> None:
    class Minimal(MicrovmDriver):
        async def prepare(self, spec):
            return None

        async def launch(self, spec):
            return None

        async def info(self, workspace_id):
            raise NotImplementedError

        async def shutdown(self, workspace_id, timeout_s=None):
            return None

        async def kill(self, workspace_id):
            return None

        async def cleanup(self, workspace_id):
            return None

        async def reset(self, workspace_id):
            return None

    with pytest.raises(MicrovmError, match="no console support"):
        await Minimal().console(WID)


async def test_console_socket_never_appears(env, monkeypatch) -> None:
    """A live VMM whose console socket never appears fails at the
    deadline with the named cause."""
    app, state_dir, _ = env
    app.state.settings.vmm.console_wait_timeout_s = 0.1
    vm_dir = state_dir / "vms" / WID
    vm_dir.mkdir(parents=True, exist_ok=True)
    stub_vm = await spawn_stub_vmm(app)
    vm_dir.joinpath("ch.pid").write_text(str(stub_vm.pid))
    try:
        with pytest.raises(MicrovmError, match="console socket unreachable"):
            await app.state.microvm.console(WID)
    finally:
        stub_vm.kill()
        await stub_vm.wait()


async def spawn_stub_vmm(
    app, workspace_id: str = WID
) -> asyncio.subprocess.Process:
    """A process that #151's identity check accepts as OUR VMM.

    The liveness checks read /proc/<pid>/cmdline and require the
    configured VMM binary and this workspace's --api-socket
    argument there; spawning the fixture stub itself with the same
    argv the driver uses gives a killable process whose identity
    matches exactly. Bare `sleep` reads as a foreign process and
    takes the dead-VMM path (which never signals it).

    The stub announces userland via STUB_READY, and only that
    announcement releases this helper: a `#!/usr/bin/env python3`
    shebang runs an exec CHAIN whose env phase carries the same
    stub and --api-socket fields (identity confirms mid-chain), and
    the next exec transition briefly reads an EMPTY cmdline --
    sampled in that window, liveness read as "no live VMM" and
    flaked the console tests under load (#154 r2).
    """
    binary = app.state.settings.vmm.cloud_hypervisor
    vm_dir = app.state.microvm.local._dir(workspace_id)
    vm_dir.mkdir(parents=True, exist_ok=True)
    ready = vm_dir / f"stub-ready-{os.getpid()}-{next(_stub_seq)}"
    proc = await asyncio.create_subprocess_exec(
        str(binary),
        "--api-socket",
        str(vm_dir / "api.sock"),
        env={**os.environ, "STUB_READY": str(ready)},
        # The stub must not inherit this process's stdout or
        # stderr (#1504): under pytest-xdist those are the
        # controller's channel pipes to the worker, and a stub
        # that outlives its worker holds the write end open — the
        # controller then never sees the worker die and waits on
        # it forever at ~0 CPU. DEVNULL closes the inheritance,
        # so a dead worker's pipes reach EOF and xdist fails the
        # run with a worker-crash report instead of wedging.
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    for _ in range(200):
        if ready.exists():
            return proc
        assert proc.returncode is None, "stub exited before ready"
        await asyncio.sleep(0.05)
    proc.kill()
    await proc.wait()
    pytest.fail("stub VMM never became ready")


_stub_seq = itertools.count()


async def test_kill_never_signals_a_foreign_pid(env, tmp_path: Path) -> None:
    """The identity check's security property, pinned (#154 r2): a
    recycled pidfile pid owned by some innocent process is never
    signaled -- kill() reports success and leaves it alive."""
    app, state_dir, _ = env
    vm_dir = state_dir / "vms" / WID
    vm_dir.mkdir(parents=True)
    foreign = await asyncio.create_subprocess_exec(
        "sleep",
        "600",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    (vm_dir / "ch.pid").write_text(str(foreign.pid))
    try:
        await app.state.microvm.kill(WID)  # must NOT touch it
        assert foreign.returncode is None
        os.kill(foreign.pid, 0)  # alive and well
    finally:
        foreign.kill()
        await foreign.wait()


async def test_pid_alive_names_a_foreign_owner(env, monkeypatch) -> None:
    """kill(0) EPERM on a FOREIGN pid reads as dead -- mixed-uid
    hosts recycle pids too; silence, not an error (#154 r2)."""
    app, _, _ = env
    driver = app.state.microvm.local
    foreign = await asyncio.create_subprocess_exec(
        "sleep",
        "600",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )

    def eperm(pid: int, sig: int) -> None:
        raise PermissionError(1, "not yours")

    monkeypatch.setattr(local_mod.os, "kill", eperm)
    try:
        assert not driver._pid_alive(foreign.pid, WID)
    finally:
        monkeypatch.undo()  # before proc cleanup: it signals too
        foreign.kill()
        await foreign.wait()


async def test_pid_alive_names_our_eperm_vmm(env, monkeypatch) -> None:
    """kill(0) EPERM on OUR VMM is named, not silent: the operator
    learns the pid is owned by another user (#154 r2)."""
    app, _, _ = env
    driver = app.state.microvm.local
    stub_vm = await spawn_stub_vmm(app)

    def eperm(pid: int, sig: int) -> None:
        raise PermissionError(1, "not yours")

    monkeypatch.setattr(local_mod.os, "kill", eperm)
    try:
        with pytest.raises(MicrovmError, match="owned by another user"):
            driver._pid_alive(stub_vm.pid, WID)
    finally:
        monkeypatch.undo()
        stub_vm.kill()
        await stub_vm.wait()


def bind_then_abandon(path: Path) -> None:
    """A genuine stale socket: bound, then closed with the file left.

    The exact residue a hard-killed VMM leaves — a socket file at
    the name with nothing listening (#151).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.close()  # the file stays; no listener does


async def test_launch_sweeps_stale_sockets(env, fake, tmp_path: Path) -> None:
    """Socket residue from a hard kill must not doom the next start (#151).

    A VMM killed without cleanup leaves api.sock and console.sock
    behind; the next spawn died binding them (AddrInUse) and the
    operator saw a misleading unreachable-API 503. The stale console
    residue here is the incident's exact shape (bound, abandoned);
    the fake's LIVE api.sock pre-bound beside it proves the sweep
    takes only what nothing listens on — its removal is asserted
    because nothing (the fake does not emulate the console device)
    re-creates it.
    """
    app, _, _ = env
    vm_dir = app.state.microvm.local._dir(WID)
    assert (vm_dir / "api.sock").exists()  # the fake's live listener
    stale = vm_dir / "console.sock"
    bind_then_abandon(stale)
    inode_before = (vm_dir / "api.sock").stat().st_ino
    await app.state.microvm.launch(spec(tmp_path))
    assert not stale.exists()  # swept; nothing recreated it
    # The pidfile is rewritten by the live launch; the fake's live
    # socket keeps its very inode -- the sweep never touched it.
    assert (vm_dir / "ch.pid").read_text().strip().isdigit()
    assert (vm_dir / "api.sock").stat().st_ino == inode_before
    info = await app.state.microvm.info(WID)
    assert info.status is VmStatus.RUNNING


async def test_launch_names_a_sweep_obstacle_it_cannot_remove(
    env, tmp_path: Path
) -> None:
    """A directory squatting on the socket name is refused (stale)
    but cannot be unlinked; the operator error says so, pointing at
    the exact path (#154 review)."""
    app, state_dir, _ = env
    vm_dir = state_dir / "vms" / WID
    vm_dir.mkdir(parents=True, exist_ok=True)
    (vm_dir / "api.sock").mkdir()
    (vm_dir / "ch.pid").mkdir()
    # Both obstacles are directories — unlink-proof on every host.
    # The socket one is named first everywhere: on Linux connect()
    # against a non-socket path answers ECONNREFUSED, on darwin
    # ENOTSOCK (probe_refusal_is_stale), and both read as stale —
    # the sweep attempts the socket unlink first and names that
    # obstacle when it fails. The match stays socket-exact so a
    # regression that named the pidfile first fails this test.
    with pytest.raises(
        MicrovmError,
        match="cannot remove stale socket.*remove it by hand",
    ):
        await app.state.microvm.launch(spec(tmp_path))
    # The pidfile obstacle names itself the same way.
    (vm_dir / "api.sock").rmdir()
    with pytest.raises(MicrovmError, match="cannot remove stale pidfile"):
        await app.state.microvm.launch(spec(tmp_path))


def test_cmdline_is_vmm_matrix(tmp_path: Path) -> None:
    """The identity check's adversarial matrix (#154 r2/r3): exact-
    field binary match plus this workspace's --api-socket pair."""
    from msks.microvm.local import cmdline_is_vmm

    sock = tmp_path / "vms" / "ws" / "api.sock"
    ours = b"cloud-hypervisor\0--api-socket\0" + os.fsencode(str(sock)) + b"\0"
    assert cmdline_is_vmm(ours, "cloud-hypervisor", sock)
    # Shebang chain: interpreter argv[0], binary rides as argv[1].
    chain = (
        b"/usr/bin/env\0cloud-hypervisor\0--api-socket\0"
        + os.fsencode(str(sock))
        + b"\0"
    )
    assert cmdline_is_vmm(chain, "cloud-hypervisor", sock)
    # The F-a lookalikes: substring and bare-name-without-socket.
    assert not cmdline_is_vmm(
        b"grep\0cloud-hypervisor\0/var/log/syslog\0",
        "cloud-hypervisor",
        sock,
    )
    assert not cmdline_is_vmm(
        b"cloud-hypervisor-v2\0--api-socket\0"
        + os.fsencode(str(sock))
        + b"\0",
        "cloud-hypervisor",
        sock,
    )
    # Another workspace's socket is not ours.
    other = tmp_path / "vms" / "other" / "api.sock"
    assert not cmdline_is_vmm(
        b"cloud-hypervisor\0--api-socket\0" + os.fsencode(str(other)) + b"\0",
        "cloud-hypervisor",
        sock,
    )
    # Empty cmdline (an exec window) proves nothing.
    assert not cmdline_is_vmm(b"", "cloud-hypervisor", sock)
    # A --api-socket flag at argv end with no value cannot pair.
    assert not cmdline_is_vmm(
        b"cloud-hypervisor\0--api-socket", "cloud-hypervisor", sock
    )


# --- egress networking (#52) ----------------------------------------------


def test_vm_config_carries_the_net_device(tmp_path: Path) -> None:
    config = vm_config(
        VmSpec(workspace_id=WID, kernel=tmp_path / "k", rootfs=tmp_path / "r"),
        disk_entries(tmp_path, WID),
        net={"tap": "msks-abc123", "mac": "02:11:22:33:44:55"},
    )
    assert config["net"] == [
        {"tap": "msks-abc123", "mac": "02:11:22:33:44:55"}
    ]
    # Without egress the VM presents no net device at all.
    plain = vm_config(
        VmSpec(workspace_id=WID, kernel=tmp_path / "k", rootfs=tmp_path / "r"),
        disk_entries(tmp_path, WID),
    )
    assert "net" not in plain


def test_vm_net_maps_an_attachment() -> None:
    class Attachment:
        tap = alloc.tap_name(WID)
        mac = alloc.guest_mac(WID)

    assert local_mod.vm_net(Attachment()) == {
        "tap": alloc.tap_name(WID),
        "mac": alloc.guest_mac(WID),
    }
    assert local_mod.vm_net(None) is None


@pytest.fixture
async def egress_env(env, tmp_path: Path, monkeypatch):
    """The env app with egress armed: stub tools, fake services."""
    app, _state_dir, _ = env
    ip_log = tmp_path / "egress-ip.log"
    app.state.settings.net = NetSettings(
        enabled=True,
        ip_tool=str(stub_ip(tmp_path, ip_log)),
        nft_tool=str(stub_nft(tmp_path, tmp_path / "egress-nft.log")),
        dns_upstream="10.9.9.9",
    )
    # The patch lands on the defining helper and the core reader
    # both: the split package binds one copy per submodule (#874),
    # and the macOS host has no /proc to satisfy the real read.
    monkeypatch.setattr(
        manager_mod.helpers, "verify_forwarding", lambda path=None: None
    )
    monkeypatch.setattr(
        manager_mod.core, "verify_forwarding", lambda path=None: None
    )
    manager = NetManager(
        app, dhcp_factory=FakeService, dns_factory=FakeService
    )
    app.state.net = manager
    # claim_slice records slices on workspace rows (#70 review): the
    # egress boots need a real model behind them.
    app.state.settings.server.db_path = tmp_path / "egress.db"
    app.state.model.migrate()
    await app.state.model.create_workspace(
        VmSpec(
            workspace_id=WID, kernel=Path("/k"), rootfs=Path("/r"), egress=True
        )
    )
    await manager.start()
    return app, ip_log


async def test_launch_attaches_egress_and_configures_the_nic(
    egress_env, fake, tmp_path: Path
) -> None:
    app, ip_log = egress_env
    await app.state.microvm.launch(spec(tmp_path, egress=True))
    body = dict(fake.requests[0][2])
    assert body["net"][0]["tap"].startswith("msks-")
    assert body["net"][0]["mac"].startswith("02:")
    assert app.state.net._attachments[WID] is not None
    # The stub VMM powers off on the button press, like a real guest.
    fake.on_shutdown.append(lambda: fake.state.update(state="Shutdown"))
    await app.state.microvm.shutdown(WID)
    assert WID not in app.state.net._attachments
    assert any(
        line.startswith("link del dev")
        for line in ip_log.read_text().splitlines()
    )


async def test_launch_failure_unwinds_egress(
    egress_env, fake, tmp_path: Path
) -> None:
    app, ip_log = egress_env
    fake.responses[("PUT", "/api/v1/vm.create")] = (500, "boom")
    with pytest.raises(MicrovmError):
        await app.state.microvm.launch(spec(tmp_path, egress=True))
    assert WID not in app.state.net._attachments
    assert any(
        line.startswith("link del dev")
        for line in ip_log.read_text().splitlines()
    )


async def test_launch_reconciles_egress_after_a_self_exit(
    egress_env, fake, tmp_path: Path
) -> None:
    """#825's egress half: the relaunch tears the dead run's tap
    down and arms a fresh one — a live net device reaches the new
    VM on the workspace's own address, not a 503."""
    app, _ip_log = egress_env
    driver = app.state.microvm.local

    def create_taps() -> list[str]:
        return [
            body["net"][0]["tap"]
            for _method, path, body in fake.requests
            if path == "/api/v1/vm.create"
        ]

    await app.state.microvm.launch(spec(tmp_path, egress=True))
    armed = app.state.net._attachments[WID]
    taps = create_taps()
    dead = driver._procs[WID]
    dead.kill()  # the guest powered itself off; the VMM exited
    await dead.wait()
    await app.state.microvm.launch(spec(tmp_path, egress=True))  # was a 503
    assert create_taps() == taps + [taps[0]]  # the same tap serves
    fresh = app.state.net._attachments[WID]
    assert fresh is not armed  # the dead run's plumbing was re-armed
    assert fresh.tap == armed.tap
    assert (await app.state.microvm.info(WID)).status is VmStatus.RUNNING
    await app.state.microvm.kill(WID)


async def test_launch_refuses_egress_without_the_plumbing(
    env, fake, tmp_path: Path
) -> None:
    app, _state_dir, _ = env  # machinery off: the disabled refusal
    app.state.settings.net = NetSettings(enabled=False)
    await app.state.net.start()
    with pytest.raises(MicrovmError, match="MSKSD_EGRESS_ENABLED"):
        await app.state.microvm.launch(spec(tmp_path, egress=True))


def plant_seed(state_dir: Path) -> Path:
    """A built seed artifact at its path: the one fact the disk
    attach follows."""
    seed = persist.seed_path(state_dir, WID)
    seed.parent.mkdir(parents=True, exist_ok=True)
    seed.write_bytes(b"cidata")
    return seed


def test_disk_entries_attach_the_seed_read_only(tmp_path: Path) -> None:
    """A workspace whose artifacts include the seed attaches it as a
    third, read-only raw disk; a workspace without one keeps two
    disks (#41)."""
    plant_seed(tmp_path)
    overlay, home, seed = disk_entries(tmp_path, WID)
    assert overlay["path"] == str(tmp_path / "vms" / WID / "root.qcow2")
    assert home["path"] == str(tmp_path / "volumes" / f"{WID}.ext4")
    assert seed == {
        "path": str(tmp_path / "vms" / WID / "seed.img"),
        "readonly": True,
        "image_type": "Raw",
    }
    plain = Path(tmp_path.as_posix() + "-plain")
    assert len(disk_entries(plain, WID)) == 2


def test_disk_entries_attach_a_keyless_seed(tmp_path: Path) -> None:
    """A keyless create whose tap will serve an LLM listener or the
    interception CA builds a seed with no key and no payload
    (#259, #424, #486) — the attach follows the artifact, so the
    guest still receives its cidata disk (#486's fix: the attach
    once gated on user_data or ssh_pubkey, and a keyless create
    booted without the seed its CA and proxy environment rode).
    """
    plant_seed(tmp_path)
    entries = disk_entries(tmp_path, WID)
    assert len(entries) == 3
    assert entries[2]["readonly"] is True


async def test_launch_attaches_the_user_data_seed(
    env, fake, tmp_path: Path
) -> None:
    """A user_data workspace boots with three disks (#41): the seed
    is healed by launch like the other artifacts and reaches the VMM
    read-only."""
    app, state_dir, _ = env
    payload = "#!/bin/sh\necho seeded > /root/stamp\n"
    boot_spec = replace(spec(tmp_path), user_data=payload)
    await app.state.microvm.launch(boot_spec)
    seed = persist.seed_path(state_dir, WID)
    assert seed.is_file()
    body = dict(fake.requests[0][2])
    assert body["disks"] == disk_entries(state_dir, WID)
    assert body["disks"][2]["readonly"] is True
    await app.state.microvm.kill(WID)


def test_log_tail_shapes() -> None:
    from msks.microvm.local import LocalCloudHypervisor

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "ch.log"
        p.write_text("one line\n")
        assert LocalCloudHypervisor._log_tail(p) == "; last log line: one line"
        p.write_text("")
        assert LocalCloudHypervisor._log_tail(p) == " (log empty)"
        p.unlink()
        assert LocalCloudHypervisor._log_tail(p) == " (log unreadable)"


def test_socket_stale_sweeps_a_dangling_symlink() -> None:
    """lexists, not exists: a dangling symlink at the socket name is
    residue too -- it refuses the bind as surely as a file (#154
    r3).

    The link lives under a shallow mkdtemp in /tmp, the same
    AF_UNIX-length rule the contract test below states: the
    probe's own connect() carries the full path, and a deep
    basetemp crossing darwin's 104-byte cap answers its own
    OSError instead of the refusal the arm pins (#1038).
    """
    from msks.microvm.local import socket_stale

    root = Path(tempfile.mkdtemp(prefix="msks-test-", dir="/tmp"))
    try:
        target = root / "gone.sock"
        link = root / "api.sock"
        link.symlink_to(target)  # target never exists: the link dangles
        assert socket_stale(link)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_socket_stale_contract() -> None:
    """Absent no, abandoned yes, live no — the sweep's whole policy.

    The sockets live under a shallow mkdtemp in /tmp (the
    AF_UNIX-length rule; see the env fixture): a per-test tmp_path
    under a deep basetemp crosses the path limit on hosts with
    long /tmp prefixes, and the bind itself then fails before the
    contract is exercised.
    """
    from msks.microvm.local import socket_stale

    root = Path(tempfile.mkdtemp(prefix="msks-test-", dir="/tmp"))
    try:
        assert not socket_stale(root / "absent.sock")
        abandoned = root / "abandoned.sock"
        bind_then_abandon(abandoned)
        assert socket_stale(abandoned)
        # A non-socket path squatting on the name is residue on
        # every host: Linux's connect() answers ECONNREFUSED (the
        # refusal pair), darwin's answers ENOTSOCK — the
        # probe_refusal_is_stale arm (#690). One assertion pins
        # the taxonomy on both.
        squatter = root / "squatter.sock"
        squatter.touch()
        assert socket_stale(squatter)
        live = root / "live.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(live))
        srv.listen(1)
        fillers: list[socket.socket] = []
        try:
            assert not socket_stale(live)
            # Saturate the accept backlog (#154 review): a live
            # listener whose queue is full must still read as LIVE
            # -- connect then answers EAGAIN or times out, neither
            # of the refusal pair that may be swept. A Linux
            # kernel contract: darwin refuses the same connect
            # with ECONNREFUSED -- the errno an abandoned socket
            # gives -- so the saturation leg is unprobeable there;
            # absent/abandoned/squatter/idle-live still run.
            if sys.platform != "darwin":
                for _ in range(64):
                    filler = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    filler.settimeout(0.2)
                    try:
                        filler.connect(str(live))
                        fillers.append(filler)
                    except OSError:
                        break  # the queue is full; the probe is next
                else:
                    pytest.fail("could not saturate the backlog")
                assert not socket_stale(live)  # EAGAIN must read as LIVE
        finally:
            for filler in fillers:
                filler.close()
            srv.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_read_cmdline_reads_ps_argv_off_procfs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """read_cmdline's ps arm, pinned on every host (#690).

    Steering the platform alone is not enough on Linux — /proc
    answers for a live pid before the arm is reached — so this
    test also steers the /proc read to fail, driving the ps arm
    on the Linux CI host exactly as a Mac dev host drives it.
    The assertions pin the arm's own shape: argv re-joined with
    NULs after ps's space join, so a spaced argument arrives as
    split fragments (the docstring's approximation, pinned
    here), a dead pid answers None through the ps failure, and
    off the darwin arm a pid the /proc path cannot read answers
    None everywhere (natively on Linux, through the failed read
    on a Mac)."""
    import msks.microvm.local as local_mod

    real_read_bytes = Path.read_bytes

    def procless_read_bytes(self: Path) -> bytes:
        if str(self).startswith("/proc/"):
            raise OSError("steered: no procfs")
        return real_read_bytes(self)

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        monkeypatch.setattr(local_mod.Path, "read_bytes", procless_read_bytes)
        monkeypatch.setattr(local_mod.sys, "platform", "darwin")
        cmdline = local_mod.read_cmdline(child.pid)
        assert cmdline is not None
        fields = [f for f in cmdline.split(b"\0") if f]
        # ps reports the interpreter it sees: a plain build's
        # python, or the python.org framework build's app-bundle
        # executable (MacOS/Python — the shape the macOS CI
        # runner's setup-python delivers; capital P, no suffix).
        assert fields[0].endswith((b"python3", b"python", b"Python"))
        assert b"-c" in fields
        # ps joined the argv with spaces before the NUL re-join,
        # so the spaced argument arrives as fragments — the shape
        # the darwin arm delivers on every host.
        assert b"time.sleep(30)" in fields
        # A pid nothing answers: ps exits nonzero, the arm
        # answers None — never a guess at an identity.
        assert local_mod.read_cmdline(child.pid + 2_000_000) is None
    finally:
        child.kill()
        child.wait()
    monkeypatch.setattr(local_mod.sys, "platform", "linux")
    # Off the darwin arm, a pid whose /proc entry cannot be read
    # answers None on every host: natively on Linux (ENOENT),
    # through the failed /proc read on a Mac dev host.
    assert local_mod.read_cmdline(999_999_999) is None


def test_probe_refusal_taxonomy_by_steered_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """probe_refusal_is_stale's two answers on every host
    (#690): ENOTSOCK names residue where connect() can produce
    it (the darwin errno taxonomy — steered here so the Linux CI
    host runs the arm too), EAGAIN names live everywhere."""
    import errno as errno_mod

    import msks.microvm.local as local_mod

    monkeypatch.setattr(local_mod.sys, "platform", "darwin")
    assert (
        local_mod.probe_refusal_is_stale(
            OSError(errno_mod.ENOTSOCK, "not a socket")
        )
        is True
    )
    assert (
        local_mod.probe_refusal_is_stale(
            OSError(errno_mod.EAGAIN, "resource unavailable")
        )
        is False
    )
    monkeypatch.setattr(local_mod.sys, "platform", "linux")
    assert (
        local_mod.probe_refusal_is_stale(
            OSError(errno_mod.ENOTSOCK, "not a socket")
        )
        is False
    )
