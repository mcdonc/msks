"""The per-boot identity replant (#1441): the guest side, live.

A restart that re-provisions the guest (a renewed seed — a changed
mount set, a rotated CA) could lose the login user's
``authorized_keys`` line on the way: the per-instance seed script
was the only writer, and a plain start never re-runs it, so every
later shell was refused until the next renewal planted the line
again. The fix parks a per-boot planter under cloud-init's per-boot
scripts directory — the same contract the mounts half's installer
rides — and every boot replants the line, idempotently.

This lane pins the outcome the issue reported: whatever drops the
line, the next start — a plain one, no config change, no renewal —
plants it again, and the GUI's shells never depend on which kind of
restart preceded them.
"""

import contextlib
import shutil
import uuid
from pathlib import Path

from msks.app import build_app
from msks.microvm import VmSpec
from msks.settings import (
    MountSettings,
    ServerSettings,
    Settings,
    VmmSettings,
)
from msks.spec.mounts import MountSpec

from test_smoke import (
    CMDLINE,
    DEFAULT_CMDLINE,
    INITRD,
    ROOTFS,
    SHUTDOWN_TIMEOUT_S,
    VMLINUX,
    await_guest_up,
    collect_failure_evidence,
    needs_local,
    run_in_console,
)

PUBKEY = (
    "ssh-ed25519 "
    "AAAAC3NzaC1lZDI1NTE5AAAAIMEl6zFsZScc60wKrEwohhTwrknFWSnbHCbzDgXB3ttJ "
    "i1441"
)


def spec_of(wid: str, mounts: tuple) -> VmSpec:
    """The smoke workspace's spec at a given mount set."""
    assert VMLINUX is not None and ROOTFS is not None
    return VmSpec(
        workspace_id=wid,
        kernel=Path(VMLINUX),
        rootfs=Path(ROOTFS),
        initrd=Path(INITRD) if INITRD else None,
        cmdline=CMDLINE or DEFAULT_CMDLINE,
        root_mib=4096,
        home_mib=4096,
        egress=False,
        mounts=mounts,
        ssh_pubkey=PUBKEY,
        login_user="chrism",
    )


@needs_local
async def test_a_plain_start_replants_the_login_users_key() -> None:
    """#1441's done-when, live: the seed parks the per-boot planter,
    the first boot plants the login user's line, and a loss — the
    issue's shape, a file present and empty — is repaired by the
    next start with no config change: no seed renewal, no
    re-provision, only cloud-init's per-boot stage replanting the
    line."""
    state_dir = Path(f"/tmp/msks-smoke-{uuid.uuid4().hex[:8]}")
    share = state_dir / "share"
    share.mkdir(parents=True)
    (share / "who.txt").write_text("share\n")
    settings = Settings(
        vmm=VmmSettings(state_dir=state_dir),
        server=ServerSettings(db_path=state_dir / "smoke.db"),
    )
    settings.mounts = MountSettings(host_roots=(str(state_dir),))
    app = build_app(settings)
    model = app.state.model
    microvm = app.state.microvm
    assert model is not None
    assert microvm is not None
    assert VMLINUX is not None and ROOTFS is not None
    model.migrate()
    wid = f"smoke-{uuid.uuid4().hex[:8]}"
    serial_log = state_dir / "vms" / wid / "serial.log"

    # One mount, stable across every boot in this test: the marker
    # never goes stale, so each restart after the first is a plain
    # start — the exact shape the issue's workaround used.
    mounted = (MountSpec(host=str(share), guest="/mnt/share"),)
    try:
        # First boot: the seed bakes, the per-instance script plants
        # the line, and the planter parks under the per-boot dir.
        await model.create_workspace(spec_of(wid, mounted))
        await model.set_mounts(wid, [m.as_dict() for m in mounted])
        await microvm.launch(spec_of(wid, mounted))
        await await_guest_up(microvm, wid, hostname=wid)
        await run_in_console(
            microvm, wid, "cloud-init status --wait", "done", hostname=wid
        )
        await run_in_console(
            microvm,
            wid,
            "test -x /var/lib/cloud/scripts/per-boot/40-msks-keys"
            " && grep -qxF 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMEl"
            "6zFsZScc60wKrEwohhTwrknFWSnbHCbzDgXB3ttJ i1441'"
            " /home/chrism/.ssh/authorized_keys"
            " && echo PLANTED-$((6*7))",
            "PLANTED-42",
            hostname=wid,
        )
        # The loss: the issue's observed shape — the file present
        # and empty, every GUI shell refused behind it.
        await run_in_console(
            microvm,
            wid,
            ": > /home/chrism/.ssh/authorized_keys"
            ' && [ -z "$(cat /home/chrism/.ssh/authorized_keys)" ]'
            " && echo EMPTIED-$((6*7))",
            "EMPTIED-42",
            hostname=wid,
        )
        await microvm.shutdown(wid, timeout_s=SHUTDOWN_TIMEOUT_S)

        # The plain restart: the same mount set, so no seed renewal
        # and no re-provision — only the per-boot stage runs.
        await microvm.launch(spec_of(wid, mounted))
        await await_guest_up(microvm, wid, hostname=wid)
        await run_in_console(
            microvm, wid, "cloud-init status --wait", "done", hostname=wid
        )
        await run_in_console(
            microvm,
            wid,
            "grep -qxF 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMEl"
            "6zFsZScc60wKrEwohhTwrknFWSnbHCbzDgXB3ttJ i1441'"
            " /home/chrism/.ssh/authorized_keys"
            " && grep -c . /home/chrism/.ssh/authorized_keys"
            " | grep -qx 1 && echo REPLANTED-$((6*7))",
            "REPLANTED-42",
            hostname=wid,
        )
        await microvm.shutdown(wid, timeout_s=SHUTDOWN_TIMEOUT_S)
    except BaseException:
        collect_failure_evidence(state_dir, wid, serial_log)
        with contextlib.suppress(Exception):
            await microvm.kill(wid)
        raise
    finally:
        with contextlib.suppress(Exception):
            await microvm.cleanup(wid)
        shutil.rmtree(state_dir, ignore_errors=True)
