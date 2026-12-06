"""Console smoke: the root getty and the seeded workspace user (#481)."""

import contextlib
import os
import shutil
import uuid
from pathlib import Path

from msks.app import build_app
from msks.microvm import VmSpec
from msks.settings import (
    ServerSettings,
    Settings,
    VmmSettings,
)
from msks.spec.vm import guest_console_device
from testkeys import mint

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


@needs_local
async def test_local_console_identity_drop() -> None:
    """The console is the root getty (#481); the workspace user's
    shell is reached through su from it. The minted identity's seed
    makes the home on the persistent volume (#171), and su drops to
    uid 1000 with the persistent home as cwd — identity proven by
    command output (id -u is guest-computed, so the marker cannot
    come from the echo)."""
    state_dir = Path(f"/tmp/msks-smoke-{uuid.uuid4().hex[:8]}")
    settings = Settings(
        vmm=VmmSettings(state_dir=state_dir),
        server=ServerSettings(db_path=state_dir / "smoke.db"),
    )
    # A healed launch bumps the disk epoch (#697), so the app's
    # throwaway db (not the default daemon path) is migrated here —
    # the driver-direct app never enters the lifespan that migrates.
    app = build_app(settings)
    model = app.state.model
    microvm = app.state.microvm
    # build_app constructs every state member, and the guest assets
    # resolved (needs_local) — narrow both once for the type checker.
    assert model is not None
    assert microvm is not None
    assert VMLINUX is not None and ROOTFS is not None
    model.migrate()
    wid = f"smoke-{uuid.uuid4().hex[:8]}"
    serial_log = state_dir / "vms" / wid / "serial.log"
    # The public half a create sends (#486), supplied by hand so
    # the launch stays direct: it rides the cidata seed and its
    # script makes the home (#171).
    _private_pem, public = mint("ed25519")
    try:
        await microvm.launch(
            VmSpec(
                workspace_id=wid,
                kernel=Path(VMLINUX),
                rootfs=Path(ROOTFS),
                initrd=Path(INITRD) if INITRD else None,
                cmdline=CMDLINE or DEFAULT_CMDLINE,
                # 4 GiB root / 1 GiB home: the per-user toolchain staging
                # (#1428, #1429) writes ~1.0 GiB onto the root — a
                # copy of the pi install (~120 MiB) plus a copy of
                # the Claude Code native install (~384 MiB), for
                # each of the two homes it seeds — and ~500 MiB
                # onto the home for the seed-made msks user's copy;
                # an out-of-space boot cannot log anyone in. The
                # sizing story lives in docs/images.md's toolchain
                # section.
                root_mib=4096,
                home_mib=1024,
                egress=False,
                ssh_pubkey=public,
            )
        )
        await await_guest_up(microvm, wid, hostname=wid)
        # The ordering the first prompt depends on, proven live in
        # the booted guest (#818): the getty's resolved After set
        # must carry the unit that puts the seed's hostname behind
        # the prompt. Debian and Fedora order after cloud-init's
        # network stage; NixOS runs its own seed-hostname oneshot
        # ahead of the getty (its cloud-init runs at multi-user
        # time, too late). A dropin whose After= names a unit
        # missing from the image never lands in that set (systemd
        # drops the directive silently), and the prompt races the
        # hostname again — the guest-up needle above would still
        # pass, its retries re-rendering PS1's \h until the name
        # lands. The getty rides the arch's console device
        # (#833): serial-getty@ttyS0 on x86_64, @ttyAMA0 on
        # aarch64 — the unit the image's ordering dropin names.
        console = guest_console_device(os.uname().machine)
        await run_in_console(
            microvm,
            wid,
            f"systemctl show -p After serial-getty@{console}.service "
            "| grep -qE 'cloud-init-network\\.service"
            "|msks-seed-hostname\\.service' "
            "&& echo O-$((6*7))",
            "O-42",
            hostname=wid,
        )
        # The identity seed made the home before any console connect
        # (#171): owned by the user — and cloud-init created no
        # `debian` account alongside the shipped msks one. The
        # home's contents are image-specific (Debian's skel ships
        # .profile; NixOS ships an empty skel and the seed's skel
        # copy is a best-effort `|| true` — a bare home still
        # starts the shell), so the pin is the home itself, not
        # any dotfile. run_in_console's retries absorb
        # cloud-final still finishing the seed after the serial
        # prompt appears.
        await run_in_console(
            microvm,
            wid,
            "test -d /home/msks "
            '&& test "$(stat -c %U:%G /home/msks)" = msks:msks '
            "&& test ! -e /home/debian "
            "&& ! grep -q '^debian:' /etc/passwd "
            "&& test ! -e /home/fedora "
            "&& ! grep -q '^fedora:' /etc/passwd "
            "&& echo S-$((6*7))",
            "S-42",
            hostname=wid,
        )
        # The user's shell through the root console: su - drops to
        # uid 1000 with the persistent home as cwd, and the console
        # itself answers as root.
        await run_in_console(
            microvm,
            wid,
            "su - msks -c 'echo I-$(id -u)'",
            "I-1000",
            hostname=wid,
        )
        await run_in_console(
            microvm,
            wid,
            "su - msks -c 'echo H-$(pwd)'",
            "H-/home/msks",
            hostname=wid,
        )
        await run_in_console(
            microvm,
            wid,
            "echo R-$(id -u)",
            "R-0",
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
