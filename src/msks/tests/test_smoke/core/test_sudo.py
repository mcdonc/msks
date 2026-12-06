"""The workspace user's sudo (#169): setuid sudo, in the booted image.

The two images ship their sudo differently and the pin covers both:
Debian's distro binary at /usr/bin/sudo (mode 4755), whose bits the
unprivileged extraction drops and the fakeroot pack stage bakes
back (see nix/guest-debian.nix); NixOS's activation-built wrapper
at /run/wrappers/bin/sudo (mode 4511 — setuid, others
execute-only). Either way the binary is setuid root in a real
boot, and the msks user's sudoers grant (#169) makes a successful
elevation the observable outcome. With the bits lost, sudo refuses
to run at all — the marker never arrives — so the assertion
catches the exact regression class the Debian build once shipped.
"""

import contextlib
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
async def test_local_workspace_user_sudo() -> None:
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
    spec = VmSpec(
        workspace_id=wid,
        kernel=Path(VMLINUX),
        rootfs=Path(ROOTFS),
        initrd=Path(INITRD) if INITRD else None,
        cmdline=CMDLINE or DEFAULT_CMDLINE,
        # 4 GiB root / 1 GiB home: the per-user toolchain staging
        # (#1428, #1429) writes ~1.0 GiB onto the root — a copy of
        # the pi install (~120 MiB) plus a copy of the Claude Code
        # native install (~384 MiB), for each of the two homes it
        # seeds — and ~500 MiB onto the home for the seed-made msks
        # user's copy; an out-of-space boot cannot log anyone in.
        # The sizing story lives in docs/images.md's toolchain
        # section.
        root_mib=4096,
        home_mib=1024,
        egress=False,
    )
    try:
        await microvm.launch(spec)
        info = await microvm.info(wid)
        assert info.status.value == "running"
        await await_guest_up(microvm, wid)
        # The pairing sudo checks first: a setuid (mode 4xxx),
        # uid-0-owned binary — wherever the image's sudo lives
        # (Debian's distro binary at /usr/bin/sudo, mode 4755;
        # NixOS's activation-built wrapper at /run/wrappers/bin/sudo,
        # mode 4511 — setuid with others execute-only). Guest-computed
        # sentinel, per run_in_console's echo-collision rule.
        await run_in_console(
            microvm,
            wid,
            's="$(command -v sudo)" '
            '&& test -n "$s" '
            '&& test $(( 0$(stat -c %a "$s") & 04000 )) -ne 0 '
            '&& test "$(stat -c %u "$s")" = 0 '
            "&& echo MODE-$((6*7))",
            "MODE-42",
        )
        # The behavior the issue repro names: sudo elevates the
        # workspace user (the sudoers grant is part of the fix).
        await run_in_console(
            microvm,
            wid,
            "sudo -n true && echo SUDO-$((6*7))",
            "SUDO-42",
        )
        await microvm.shutdown(wid, timeout_s=SHUTDOWN_TIMEOUT_S)
        final = await microvm.info(wid)
        assert final.status.value in ("stopped", "absent")
    except BaseException:
        collect_failure_evidence(state_dir, wid, serial_log)
        with contextlib.suppress(Exception):
            await microvm.kill(wid)
        raise
    finally:
        with contextlib.suppress(Exception):
            await microvm.cleanup(wid)
        shutil.rmtree(state_dir, ignore_errors=True)
