"""The baked agent toolchain (#266, #268, #1428, #1429, #1430):
every tool runs, in the booted image.

The global half differs per image: Debian and Fedora stage the
official Node tarball under /usr/local; NixOS rides nixpkgs'
Node through the system profile. pi, Claude Code, and herdr
are per-user everywhere: pi's managed install (the pi.dev
installer's layout, #1428), Claude Code's native install (the
layout its own updater owns, #1429), and herdr's static binary
(the file its own updater renames its newer self over, #1430)
ride /etc/skel and /root, with ~/.local/bin on every login
PATH, so `pi update`, `claude update`, and `herdr update`
rewrite the user's own copy without root. On NixOS the staged
Claude binary is loader-patched (a stock NixOS answers the
published interpreter with nixpkgs' stub-ld refusal — see
nix/agent-toolchain.nix); herdr is static, so it needs nothing
of the sort. The observable outcome: every tool answers on a
login PATH, pi's `env node` shebang resolves through the
launcher, claude's launcher resolves to the versioned binary
that runs, herdr's binary answers from the user's own
dir, and the model-discovery extension is planted where
accounts copy it.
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
async def test_local_agent_toolchain() -> None:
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
        # 4 GiB root / 2 GiB home: the per-user toolchain
        # (#1428, #1429, #1430) costs ~530 MiB per account (pi
        # ~120 MiB, Claude Code ~384 MiB, herdr ~29 MiB). The
        # root holds two copies (the
        # skeleton and root's own) beside the base image's own
        # tree — an out-of-space boot cannot log anyone in. The
        # home holds two copies too: the create seeds an identity,
        # so the placeholder msks user's home is made at first
        # boot, and the probe account the skel delivery check
        # creates takes the second. The sizing story lives in
        # docs/images.md's toolchain section.
        root_mib=4096,
        home_mib=2048,
        egress=False,
    )
    try:
        await microvm.launch(spec)
        info = await microvm.info(wid)
        assert info.status.value == "running"
        await await_guest_up(microvm, wid)
        # The whole toolchain answers, as root. The version checks
        # pin the shared pins (pi, herdr, claude carry the same
        # versions in both images) and Node's major (the Debian
        # image's official tarball and nixpkgs' Node ride the same
        # 22.x line). Guest-computed sentinels, per
        # run_in_console's echo-collision rule.
        await run_in_console(
            microvm,
            wid,
            "node --version | grep -q '^v22\\.' && echo NODE-$((6*7))",
            "NODE-42",
        )
        await run_in_console(
            microvm,
            wid,
            "npm --version >/dev/null && npx --version >/dev/null "
            "&& echo NPX-$((6*7))",
            "NPX-42",
        )
        # pi: the per-user managed install (#1428) — root's own
        # copy first, through the login PATH the profile hook
        # (Debian/Fedora: /etc/profile.d) or shellInit (NixOS:
        # /etc/set-environment) puts ~/.local/bin on. The version
        # check pins the toolchain; command -v pins the layout: the
        # launcher must resolve through the ~/.local/bin link, not
        # through any system-global staging.
        await run_in_console(
            microvm,
            wid,
            'test "$(pi --version)" = "1.8.0" '
            '&& test "$(command -v pi)" = "/root/.local/bin/pi" '
            "&& echo PI-$((6*7))",
            "PI-42",
        )
        for home in ("/etc/skel", "/root"):
            await run_in_console(
                microvm,
                wid,
                f'test -f "{home}/.pi/agent/settings.json" '
                "&& echo SETTINGS-$((6*7))",
                "SETTINGS-42",
            )
        # herdr: the per-user install (#1430) — root's own copy,
        # on the login PATH like pi and claude. The version check
        # pins the toolchain; command -v pins the layout: the
        # binary must answer from the user's own dir, not through
        # any system-global staging — and the old stagings are
        # pinned gone too, /usr/local on the cloud flavors and
        # the NixOS system profile (the /usr/local probe passes
        # trivially on NixOS and vice versa; together they pin
        # both legs).
        await run_in_console(
            microvm,
            wid,
            'test "$(herdr --version)" = "herdr 0.9.5" '
            '&& test "$(command -v herdr)" = "/root/.local/bin/herdr" '
            "&& test ! -e /usr/local/bin/herdr "
            "&& test ! -e /run/current-system/sw/bin/herdr "
            "&& echo HERDR-$((6*7))",
            "HERDR-42",
        )
        for home in ("/etc/skel", "/root"):
            await run_in_console(
                microvm,
                wid,
                f'test -x "{home}/.local/bin/herdr" '
                f'&& test -f "{home}/.local/share/doc/herdr/LICENSE" '
                "&& echo HERDRHOME-$((6*7))",
                "HERDRHOME-42",
            )
        # claude: the per-user native install (#1429) — root's own
        # copy first, through the login PATH the profile hook
        # (Debian/Fedora: /etc/profile.d) or shellInit (NixOS:
        # /etc/set-environment) puts ~/.local/bin on. The version
        # check pins the toolchain; command -v pins the layout: the
        # launcher must resolve through the ~/.local/bin link, not
        # through any system-global staging, and the staging is
        # gone — the probe pins /usr/local's emptiness too.
        await run_in_console(
            microvm,
            wid,
            'test "$(claude --version)" = "2.1.332 (Claude Code)" '
            '&& test "$(command -v claude)" '
            '= "/root/.local/bin/claude" '
            "&& test ! -e /usr/local/bin/claude "
            "&& echo CLAUDE-$((6*7))",
            "CLAUDE-42",
        )
        for home in ("/etc/skel", "/root"):
            await run_in_console(
                microvm,
                wid,
                f'test -x "{home}/.local/share/claude/versions/2.1.332" '
                f'&& test "$(readlink "{home}/.local/bin/claude")" '
                '= "../share/claude/versions/2.1.332" '
                "&& echo CLAUDEHOME-$((6*7))",
                "CLAUDEHOME-42",
            )
        # The root filesystem actually grew to the requested
        # budget (#1428): NixOS grows it at activation
        # (msksGrowRoot) because cloud-init runs too late, and
        # Debian and Fedora grow it through cloud-init's init
        # stage. This boot asked for 4096 MiB, so anything near
        # the base image's size means the grow never ran — the
        # exact failure the per-user staging then dies on.
        await run_in_console(
            microvm,
            wid,
            "size=$(df -B1M --output=size / | tail -1); "
            'test "$size" -gt 3500 && echo ROOTFS-$((6*7))',
            "ROOTFS-42",
        )
        # The extension: planted for the skeleton (every account
        # the identity seed provisions copies it) and for root —
        # and the delivery link itself: useradd -m copies the
        # skeleton into a fresh home, exactly the path a
        # seed-provisioned login user's extension takes. NixOS
        # populates /etc/skel at boot (tmpfiles) rather than
        # baking it, so this probe pins that machinery too.
        await run_in_console(
            microvm,
            wid,
            "test -f /etc/skel/.pi/agent/extensions/llm-models.ts "
            "&& test -f /root/.pi/agent/extensions/llm-models.ts "
            "&& echo EXT-$((6*7))",
            "EXT-42",
        )
        await run_in_console(
            microvm,
            wid,
            # Idempotent, per the harness's retry contract: a retried
            # session must not fail on "user probe already in use" —
            # a pre-existing probe home is itself useradd -m's
            # product from this same boot, so the probe still
            # proves the skel delivery. The managed install rides
            # the same delivery (#1428): the launcher, the release
            # tree, and the PATH link all come from the skeleton.
            "id -u probe >/dev/null 2>&1 || useradd -m probe; "
            "test -f /home/probe/.pi/agent/extensions/llm-models.ts "
            "&& test -x /home/probe/.local/bin/pi "
            "&& test -f /home/probe/.pi/agent/install/managed-install.json "
            "&& test -x /home/probe/.pi/agent/install/releases/1.8.0"
            "/node_modules/.bin/pi "
            # The claude tree rides the same delivery (#1429): the
            # versioned binary and the launcher both come from the
            # skeleton.
            "&& test -x "
            "/home/probe/.local/share/claude/versions/2.1.332 "
            "&& test -x /home/probe/.local/bin/claude "
            # The herdr binary rides the same delivery (#1430).
            "&& test -x /home/probe/.local/bin/herdr "
            "&& test -f "
            "/home/probe/.local/share/doc/herdr/LICENSE "
            "&& echo SKEL-$((6*7))",
            "SKEL-42",
        )
        # The login user's copies run (#1428, #1429, #1430): through
        # a real login shell, so the PATH hook is the road pi,
        # claude, and herdr take — the same road a seed-provisioned
        # user's `pi update`, `claude update`, and `herdr update`
        # take.
        await run_in_console(
            microvm,
            wid,
            "id -u probe >/dev/null 2>&1 || useradd -m probe; "
            "su -l probe -c "
            '\'test "$(pi --version)" = "1.8.0" '
            '&& test "$(command -v pi)" '
            '= "/home/probe/.local/bin/pi"\' '
            "&& su -l probe -c "
            '\'test "$(claude --version)" = "2.1.332 (Claude Code)" '
            '&& test "$(command -v claude)" '
            '= "/home/probe/.local/bin/claude"\' '
            "&& su -l probe -c "
            '\'test "$(herdr --version)" = "herdr 0.9.5" '
            '&& test "$(command -v herdr)" '
            '= "/home/probe/.local/bin/herdr" '
            # The write test the updater itself performs before
            # any download: the login user's own dir (#1430 — the
            # old root-owned staging failed exactly here).
            '&& test -w "$HOME/.local/bin"\' '
            "&& echo LOGINPI-$((6*7))",
            "LOGINPI-42",
        )
        # The workspace user's PATH carries the toolchain too —
        # the same bins a seed-provisioned login user gets, with
        # pi, claude, and herdr from the user's own ~/.local/bin
        # (#1428, #1429, #1430).
        await run_in_console(
            microvm,
            wid,
            "command -v node pi herdr claude >/dev/null "
            '&& test "$(command -v pi)" = "/root/.local/bin/pi" '
            '&& test "$(command -v claude)" '
            '= "/root/.local/bin/claude" '
            '&& test "$(command -v herdr)" '
            '= "/root/.local/bin/herdr" '
            "&& echo UPATH-$((6*7))",
            "UPATH-42",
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
