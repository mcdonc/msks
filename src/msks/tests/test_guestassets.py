"""Tests for guestassets — discovery of the nix-built guest
assets (#5), relocated to the test tree by #403."""

from __future__ import annotations

import ast
import importlib.util
import json
import re
from pathlib import Path

import guestassets
import pytest
import yaml
from guestassets import GuestAssets


def guest_dir(root: Path) -> Path:
    """The default guest state dir below ``root`` (no env override)."""
    return root / ".devenv" / "state" / "guest"


def write_manifest(
    root: Path, *, guest: Path | None = None, **overrides: object
) -> None:
    """Write a valid manifest into ``root``'s guest state dir, then
    patch fields (``guest`` targets a different dir — the
    relocation tests)."""
    guest = guest if guest is not None else guest_dir(root)
    guest.mkdir(parents=True, exist_ok=True)
    for name in ("vmlinux", "initrd", "rootfs.ext4"):
        (guest / name).write_bytes(b"artifact")
    manifest = {
        "schema": 1,
        "kernel_version": "6.18.50",
        "kernel_format": "bzImage",
        "cmdline": "console=ttyS0 root=/dev/vda ro",
        "vmlinux": "vmlinux",
        "initrd": "initrd",
        "rootfs": "rootfs.ext4",
    }
    manifest.update(overrides)
    (guest / "guest-manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )


def test_load_returns_assets(tmp_path: Path) -> None:
    write_manifest(tmp_path)
    assets = guestassets.load_guest_assets(tmp_path)
    assert assets == GuestAssets(
        vmlinux=guest_dir(tmp_path) / "vmlinux",
        initrd=guest_dir(tmp_path) / "initrd",
        rootfs=guest_dir(tmp_path) / "rootfs.ext4",
        cmdline="console=ttyS0 root=/dev/vda ro",
        kernel_version="6.18.50",
    )


def test_load_without_initrd(tmp_path: Path) -> None:
    write_manifest(tmp_path, initrd=None)
    assets = guestassets.load_guest_assets(tmp_path)
    assert assets is not None
    assert assets.initrd is None


def test_load_missing_manifest(tmp_path: Path) -> None:
    assert guestassets.load_guest_assets(tmp_path) is None


def test_load_invalid_json(tmp_path: Path) -> None:
    guest = guest_dir(tmp_path)
    guest.mkdir(parents=True)
    (guest / "guest-manifest.json").write_text("not json", encoding="utf-8")
    assert guestassets.load_guest_assets(tmp_path) is None


def test_load_unreadable_manifest(tmp_path: Path) -> None:
    # A directory in place of the file: reading it raises OSError
    # (EISDIR) for every user — root included, unlike a chmod 000 file.
    guest = guest_dir(tmp_path)
    guest.mkdir(parents=True)
    (guest / "guest-manifest.json").mkdir()
    assert guestassets.load_guest_assets(tmp_path) is None


def test_load_manifest_is_not_a_mapping(tmp_path: Path) -> None:
    guest = guest_dir(tmp_path)
    guest.mkdir(parents=True)
    (guest / "guest-manifest.json").write_text("[1, 2]", encoding="utf-8")
    assert guestassets.load_guest_assets(tmp_path) is None


@pytest.mark.parametrize("schema", [2, None, "1"])
def test_load_unknown_schema(tmp_path: Path, schema: object) -> None:
    write_manifest(tmp_path, schema=schema)
    assert guestassets.load_guest_assets(tmp_path) is None


@pytest.mark.parametrize("name", ["../vmlinux", "sub/vmlinux", "/etc/passwd"])
def test_load_rejects_artifact_names_outside_guest_dir(
    tmp_path: Path, name: str
) -> None:
    write_manifest(tmp_path, vmlinux=name)
    assert guestassets.load_guest_assets(tmp_path) is None


def test_load_missing_artifact_file(tmp_path: Path) -> None:
    write_manifest(tmp_path)
    (guest_dir(tmp_path) / "rootfs.ext4").unlink()
    assert guestassets.load_guest_assets(tmp_path) is None


def test_load_non_string_fields(tmp_path: Path) -> None:
    write_manifest(tmp_path, cmdline=7, kernel_version=False)
    assert guestassets.load_guest_assets(tmp_path) is None


def test_load_defaults_to_devenv_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_manifest(tmp_path)
    monkeypatch.setenv("DEVENV_ROOT", str(tmp_path))
    assets = guestassets.load_guest_assets()
    assert assets is not None
    assert assets.rootfs == guest_dir(tmp_path) / "rootfs.ext4"


def test_load_defaults_to_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_manifest(tmp_path)
    monkeypatch.delenv("DEVENV_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert guestassets.load_guest_assets() is not None


# --- the GUEST_DIR relocation (#156) -----------------------------


def test_guest_dir_default(tmp_path: Path) -> None:
    assert guestassets.guest_dir(tmp_path) == guest_dir(tmp_path)


def test_guest_dir_env_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(guestassets.GUEST_DIR_ENV, "/elsewhere/guest")
    assert guestassets.guest_dir(tmp_path) == Path("/elsewhere/guest")


def test_guest_dir_env_relative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(guestassets.GUEST_DIR_ENV, "other-guest")
    assert guestassets.guest_dir(tmp_path) == tmp_path / "other-guest"


def test_load_honors_guest_dir_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GUEST_DIR relocates everything the loader reads."""
    moved = tmp_path / "relocated"
    monkeypatch.setenv(guestassets.GUEST_DIR_ENV, str(moved))
    write_manifest(tmp_path, guest=moved)
    assets = guestassets.load_guest_assets(tmp_path)
    assert assets is not None
    assert assets.rootfs == moved / "rootfs.ext4"


def test_kvm_available_true(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guestassets.os.path, "exists", lambda _: True)
    monkeypatch.setattr(guestassets.os, "access", lambda *_: True)
    assert guestassets.kvm_available()


def test_kvm_available_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guestassets.os.path, "exists", lambda _: False)
    assert not guestassets.kvm_available()


def test_kvm_available_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guestassets.os.path, "exists", lambda _: True)
    monkeypatch.setattr(guestassets.os, "access", lambda *_: False)
    assert not guestassets.kvm_available()


def _assets(**kwargs: object) -> GuestAssets:
    fields = {
        "vmlinux": Path("/a/vmlinux"),
        "initrd": Path("/a/initrd"),
        "rootfs": Path("/a/rootfs.ext4"),
        "cmdline": "console=ttyS0",
        "kernel_version": "6.18.50",
    }
    fields.update(kwargs)
    return GuestAssets(**fields)  # type: ignore[arg-type]


def _force_kvm(monkeypatch: pytest.MonkeyPatch, usable: bool) -> None:
    monkeypatch.setattr(guestassets.os.path, "exists", lambda _: usable)
    monkeypatch.setattr(guestassets.os, "access", lambda *_: usable)


def test_smoke_env_with_assets_and_kvm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_kvm(monkeypatch, True)
    env = guestassets.smoke_env_defaults(_assets())
    assert env == {
        "TEST_VMLINUX": "/a/vmlinux",
        "TEST_INITRD": "/a/initrd",
        "TEST_ROOTFS": "/a/rootfs.ext4",
        "TEST_CMDLINE": "console=ttyS0",
    }


def test_smoke_env_without_initrd(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_kvm(monkeypatch, True)
    env = guestassets.smoke_env_defaults(_assets(initrd=None))
    assert "TEST_INITRD" not in env


def test_smoke_env_without_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_kvm(monkeypatch, True)
    assert guestassets.smoke_env_defaults(None) == {}


def test_smoke_env_without_kvm(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_kvm(monkeypatch, False)
    assert guestassets.smoke_env_defaults(_assets()) == {}


# --- the image-baked agent toolchain (#266) ----------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent


def test_the_image_ships_the_pi_extension() -> None:
    """The model-discovery extension rides the guest image (#266):
    the file exists beside the image build, reads the MSKSWS_*
    pair the seed exports (never a vendor-shaped name), and
    carries the klangk behavior — provider registration, the
    embed/rerank filter, the quiet no-op when the environment
    names no proxy."""
    ext = (REPO_ROOT / "nix" / "guest-pi-extension.ts").read_text()
    assert "process.env.MSKSWS_BASE_URL" in ext
    assert "process.env.MSKSWS_API_KEY" in ext
    assert "OPENAI_API_KEY" not in ext
    assert 'apiKey: "msks-local-proxy"' in ext
    assert 'pi.registerProvider("msks"' in ext
    assert '"embed"' in ext and '"rerank"' in ext
    # Every model takes images (#1197): the proxy's model list
    # carries no modality data, and a text-only declaration would
    # make pi-ai drop an image for every model in the guest.
    assert 'input: ["text", "image"]' in ext
    assert 'input: ["text"]' not in ext


def test_the_image_ships_the_screenshot_extension() -> None:
    """The screenshot extension (#1197) reaches every guest the
    way the model-discovery extension does: a directory under
    extensions/ — index.ts for pi, the pi-free capture module and
    an ES-module package.json beside it — planted for the
    skeleton and for root in all three images, with the build
    asserting every file."""
    root = REPO_ROOT / "nix" / "guest-pi-screenshot"
    index = (root / "index.ts").read_text()
    capture = (root / "capture.ts").read_text()
    package = (root / "package.json").read_text()
    assert '"type": "module"' in package
    assert "pi.extensions" not in package  # the index.ts rule applies

    # The pi side: the tool, the command, the picker, the settings
    # key, and the port file the holder writes (#1197).
    assert 'name: "screenshot"' in index
    assert 'pi.registerCommand("screenshot"' in index
    assert '"msksScreenshotVisionModel"' in index
    assert "pi.getSettings()" in index
    # The pick is read from pi's settings on the first use (not at
    # load: the settings are not readable while an extension loads)
    # and kept in memory from then on: pi re-reads settings.json only
    # on /reload, so the picker's write must reach the tool in the
    # same session (review #1199).
    assert "seedVisionModel();" in index
    assert "picked = next;" in index
    assert "ctx.ui.select(" in index
    # The popup closes once the argument reads `model`. pi's editor
    # gives Enter to a visible completion, and applying `model` over
    # `model` changes nothing while it swallows the Enter that should
    # run the command: without the guard the picker opened on the
    # second Enter only.
    complete_closes = 'if (prefix === "model") {'
    offers_model = '"model".startsWith(prefix)'
    assert complete_closes in index
    assert index.index(complete_closes) < index.index(offers_model)
    assert "modelRegistry.complete(" in index
    # The describe step runs behind a spinner in the TUI (#1201):
    # ctx.ui.custom() hosts pi's BorderedLoader (a CancellableLoader
    # with the cancel hint), whose Escape ends the wait at once and
    # stops the agent's turn; the component's blocked option makes
    # OSC 7501 terminals report pi as blocked with the spinner's
    # message. Elsewhere the call runs bare, since a custom
    # component is terminal-only.
    assert (
        'import { BorderedLoader } from "@earendil-works/pi-coding-agent"'
        in index
    )
    assert "new BorderedLoader(tui, theme, DESCRIBING)" in index
    assert "ctx.ui.custom<Described>(" in index
    assert 'ctx.mode !== "tui"' in index
    assert 'const DESCRIBING = "Describing screenshot…";' in index
    assert '{ blocked: { kind: "question", message: DESCRIBING } }' in index
    assert "AbortSignal.any([signal, loader.signal])" in index
    # The call starts in a microtask, after pi has queued the show of
    # the component, so a settle never closes the custom() unseen.
    assert "queueMicrotask(() => {" in index
    # A cancel closes the component before the turn is aborted, and
    # only inside a turn: the run's signal is undefined elsewhere.
    cancel_done = "done({ cancelled: true });"
    guarded_abort = "if (signal !== undefined) {"
    assert cancel_done in index and guarded_abort in index
    assert "ctx.abort();" in index
    assert (
        index.index(cancel_done)
        < index.index(guarded_abort)
        < index.index("ctx.abort();")
    )
    # The cancelled text ends at the saved path: no pick hint.
    assert (
        "`the description was cancelled; the capture is saved at ${shot.path}`"
        in index
    )
    assert 'result.cancelled ? "warning" : "error"' in index
    assert 'from "./capture.ts"' in index
    # The capture side: no pi import (plain node runs it), the
    # port file and the default, the refusal's both remedies, and
    # the byte sniffing the octet-stream answer needs.
    sources = re.findall(r'from "([^"]+)"', capture)
    assert sources, "capture.ts imports nothing but node builtins"
    assert all(source.startswith("node:") for source in sources), sources
    assert '"/tmp/msks-screenshot-port"' in capture
    assert "8662" in capture
    assert "msks screenshot hold" in capture
    assert "screenshot_command" in capture
    assert '"RIFF"' in capture and '"GIF89a"' in capture
    assert "image/jpeg" in capture
    # Captures show the operator's screen: this account's directory
    # alone, files readable by this account alone.
    assert "0o700" in capture and "0o600" in capture
    assert "lstatSync" in capture

    debian = (REPO_ROOT / "nix" / "guest-debian.nix").read_text()
    fedora = (REPO_ROOT / "nix" / "guest-fedora.nix").read_text()
    # The shared overlay staging (#1313): one module stages the
    # extension for both cloud flavors; each flavor's root build
    # asserts the files landed in its tree.
    overlay = (REPO_ROOT / "nix" / "guest-overlay.nix").read_text()
    configuration = (
        REPO_ROOT / "nix" / "guest-nixos-configuration.nix"
    ).read_text()
    build = (REPO_ROOT / "nix" / "guest-nixos.nix").read_text()
    for name in ("index.ts", "capture.ts", "package.json"):
        # The homes loop stages each file once into both
        # destinations, and the sanity loop below walks the
        # same pair: /etc/skel and root.
        assert f"${{./guest-pi-screenshot/{name}}}" in overlay
        assert "for home in $out/etc/skel $out/root; do" in overlay
        assert (
            f'"$home"/.pi/agent/extensions/msks-screenshot/{name}' in overlay
        )
        for build_text, tree in ((debian, "$root"), (fedora, "$tree")):
            assert "for home in etc/skel root; do" in build_text
            assert (
                f'"{tree}"/"$home"/.pi/agent/extensions/'
                f"msks-screenshot/{name}" in build_text
            )
        assert f"${{piScreenshot}}/{name}" in configuration
        assert (
            f"C /etc/skel/.pi/agent/extensions/msks-screenshot/{name}"
            in configuration
        )
        assert (
            f"C /root/.pi/agent/extensions/msks-screenshot/{name}"
            in configuration
        )
        assert (
            f'test -f "$root"/etc/nixos/nix/guest-pi-screenshot/{name}'
            in build
        )
    # NixOS: the directory is staged into /etc/nixos whole, the
    # tmpfiles rules carry it, and the closure names it.
    assert "piScreenshotDir = ./guest-pi-screenshot;" in build
    assert 'cp -r "$piScreenshotDir"' in build
    assert (
        "grep -Rq 'msks-screenshot/index.ts' \"$toplevel\"/etc/tmpfiles.d/"
        in build
    )
    assert (
        "grep -q 'guest-pi-screenshot' \"$closureInfo\"/store-paths" in build
    )
    # The CI lanes that build or reuse a guest image key on the
    # directory too: a follow-up touching only the extension must
    # rebuild the cached image and re-run the smoke lanes (review
    # #1199) — and the arm64 legs cache the image since #1367, so
    # guest-assets grades by the quoted key form with the rest.
    for lane in (
        "smoke-debian",
        "smoke-fedora",
        "smoke-nixos",
        "smoke-egress",
        "guest-assets",
    ):
        workflow = (
            REPO_ROOT / ".github" / "workflows" / f"{lane}.yml"
        ).read_text()
        assert "- nix/guest-pi-screenshot/**" in workflow, lane
        assert "'nix/guest-pi-screenshot/**'" in workflow, lane


def test_the_image_bakes_the_agent_toolchain() -> None:
    """The toolchain pins and their staging (#266, #616, #1428,
    #1429, #1430): the shared build fetches the pinned pi package
    by digest, builds it offline against the install lock, and
    stages it — with the per-user pi, Claude Code, and herdr
    installs through the homes loop — beside each flavor's Node
    tarball pin, with the extension and the default settings
    planted for root and in the skeleton every seed-provisioned
    account copies."""
    build = (REPO_ROOT / "nix" / "guest-debian.nix").read_text()
    # The staging itself lives in the shared overlay module
    # (#1313); the pins and the sanity battery stay per flavor.
    overlay = (REPO_ROOT / "nix" / "guest-overlay.nix").read_text()
    pins = (REPO_ROOT / "nix" / "agent-toolchain.nix").read_text()
    # String fragments, not joined URLs: nixfmt reflows the
    # concatenation layout, and the fragments are the stable atoms.
    assert '"https://nodejs.org/dist/v22.23.3/"' in build
    # The per-arch tarball names (#637): the URL interpolates the
    # arch's tar suffix, and both arches carry a pinned hash.
    assert '"node-v22.23.3-linux-${facts.nodeTar}.tar.gz"' in build
    assert 'nodeTar = "x64"' in build
    assert 'nodeTar = "arm64"' in build
    assert "pi-coding-agent-${piVersion}.tgz" in pins
    # The install lock (#616): the tarball ships no shrinkwrap, so
    # the offline build's lock is the pi.dev installer's,
    # digest-pinned to the same tag as the tarball.
    assert "install-lock/package-lock.json" in pins
    # A real npmDepsHash, not the placeholder the two-step prefetch
    # starts from.
    assert "AAAAAAAAAAAAAAAAAAAAAAAA" not in pins
    assert 'asset = "herdr-linux-x86_64"' in pins
    assert 'asset = "herdr-linux-aarch64"' in pins
    assert '"v0.9.5/${herdrPin.asset}"' in pins
    # herdr's Apache-2.0 notice travels with the binary, pinned
    # to the same tag, per-user (#1430): the binary on the PATH
    # hook's dir, the license beside it.
    assert '"v0.9.5/LICENSE"' in pins
    herdr_binary_staging = (
        "install -D -m 0755 \\\n"
        '          "${toolchain.herdrUserInstall}/.local/bin/herdr" \\\n'
        '          "$home"/.local/bin/herdr'
    )
    assert herdr_binary_staging in overlay
    herdr_license_staging = (
        "install -D -m 0644 \\\n"
        '          "${toolchain.herdrUserInstall}'
        '/.local/share/doc/herdr/LICENSE"'
    )
    assert herdr_license_staging in overlay
    assert '"$home"/.local/bin/herdr' in overlay
    assert '"$home"/.local/share/doc/herdr/LICENSE' in overlay
    assert 'claudeVersion = "2.1.332"' in pins
    assert 'package = "claude-code-linux-x64"' in pins
    assert 'package = "claude-code-linux-arm64"' in pins
    assert '"${claudePin.package}-${claudeVersion}.tgz"' in pins
    # Claude Code is per-user (#1429): the homes loop stages the
    # native install (the versioned binary the tool's own updater
    # owns) and the launcher link, and /usr/local carries nothing
    # claude-shaped.
    assert '"${toolchain.claudeUserInstall}/.local/share/claude"' in overlay
    assert '"$home"/.local/share/claude' in overlay
    launcher_link = (
        "ln -s \\\n"
        "          ../share/claude/versions/${toolchain.claudeVersion} \\\n"
    )
    assert launcher_link in overlay
    assert "test ! -e $out/usr/local/bin/claude" in overlay
    # The seeds land in both homes through the overlay's homes
    # loop: the skeleton every seed-provisioned account copies,
    # and root's own home.
    assert "for home in $out/etc/skel $out/root; do" in overlay
    assert '"$home"/.pi/agent/extensions/llm-models.ts' in overlay
    # The default user settings (#616): pi starts with its
    # thinking blocks hidden, for the skeleton and root alike.
    assert '"$home"/.pi/agent/settings.json' in overlay
    # Parsed, not substring-matched: a key removal that leaves a
    # trailing comma still satisfies every `in settings` check
    # while pi, finding no valid file, falls back to its defaults.
    settings = json.loads(
        (REPO_ROOT / "nix" / "guest-pi-settings.json").read_text()
    )
    assert settings["hideThinkingBlock"] is True
    # Regular mode (#1204): pi's default fullscreen mode draws
    # the transcript in its own viewport and takes the mouse
    # from the terminal. Regular mode keeps the transcript in
    # the scrollback, where the operator's terminal selects it.
    assert settings["tuiMode"] == "regular"
    # pi links at its published bin (dist/bundle/cli.js) inside
    # the per-user managed install (#1428): the launcher the
    # overlay stages into both homes execs the release tree's
    # .bin link, and the package builds the tree bin-less.
    assert "pi-coding-agent/dist/bundle/cli.js" in pins
    # The managed install rides the same homes loop as the seeds,
    # with the write bits restored: a store copy is read-only by
    # mode, and `pi update` stages releases into the user's copy.
    assert '"${toolchain.piManagedUserInstall}/.pi/agent/bin"' in overlay
    assert '"${toolchain.piManagedUserInstall}/.pi/agent/install"' in overlay
    assert '"${toolchain.piManagedUserInstall}/.local/bin"' in overlay
    assert "chmod -R u+w" in overlay
    # Nothing pi-shaped stays system-wide (#1428): the global
    # staging refused the update for the workspace user. herdr
    # joins it (#1430): its updater renames its newer self over
    # the binary, which a root-owned copy forbids.
    assert "$out/usr/local/bin/pi" not in overlay
    assert "test ! -e $out/usr/local/bin/herdr" in overlay
    # The flavor stages the shared derivations, not its own
    # pins: one file owns every pin, so a bump moves all images.
    assert "pkgs.callPackage ./agent-toolchain.nix" in build
    assert "agentPiPackage" not in build
    # #272: pi's fd and rg come from Debian's own debs — pinned by
    # pool URL and checksum like the kernel and rsync debs, staged
    # with the same linkage guard, in the layout apt leaves (fd's
    # real ELF under usr/lib/cargo/bin, fdfind a symlink).
    assert '"fd-find_10.2.0-1+b5_${facts.debianArch}.deb"' in build
    assert '"ripgrep_14.1.1-1+b4_${facts.debianArch}.deb"' in build
    assert 'debianArch = "amd64"' in build
    assert 'debianArch = "arm64"' in build
    assert '"$root"/usr/lib/cargo/bin/fd' in build
    assert 'ln -s ../lib/cargo/bin/fd "$root"/usr/bin/fdfind' in build
    assert "install -D -m 0755 rg-deb/usr/bin/rg" in build
    # Every launcher executes at build time (#272): the sandbox
    # cannot resolve the env shebang, so it is asserted byte-exact
    # and the dynamic tools run through the tree's own loader.
    assert "'#!/usr/bin/env node'" in build
    assert (
        '"$root"/etc/skel/.pi/agent/install/releases/'
        "${toolchain.piVersion}/node_modules/.bin/pi --version" in build
    )
    assert 'run_tool "$root"/usr/bin/fdfind --version' in build
    assert 'run_tool "$root"/usr/bin/rg --version' in build
    # The per-user claude staging gets the same battery (#1429):
    # the versioned file and the launcher link in both homes, the
    # linkage guard, and a build-time run of the staged binary.
    # The per-user herdr staging (#1430) gets the same: the file
    # probes in both homes, the static assertion, the /usr/local
    # emptiness, and a build-time run of the staged binary. The
    # curl guard pins herdr's updater child (a slimmer base would
    # break `herdr update` silently without it).
    fedora_build = (REPO_ROOT / "nix" / "guest-fedora.nix").read_text()
    assert (
        '"$root"/"$home"/.local/share/claude/versions/'
        "${toolchain.claudeVersion}" in build
    )
    assert 'test ! -e "$root"/usr/local/bin/claude' in build
    assert 'test ! -e "$root"/usr/local/bin/herdr' in build
    assert '"$root"/"$home"/.local/bin/herdr' in build
    assert '"$root"/"$home"/.local/share/doc/herdr/LICENSE' in build
    assert 'readelf -l "$root"/etc/skel/.local/bin/herdr' in build
    assert '"$root"/etc/skel/.local/bin/herdr --version' in build
    assert 'test -x "$root"/usr/bin/curl' in build
    # The Fedora battery pins the same layout (the $tree prefix
    # is its own).
    assert 'test ! -e "$tree"/usr/local/bin/herdr' in fedora_build
    assert '"$tree"/"$home"/.local/bin/herdr' in fedora_build
    assert 'readelf -l "$tree"/etc/skel/.local/bin/herdr' in fedora_build
    assert '"$tree"/etc/skel/.local/bin/herdr --version' in fedora_build
    assert 'test -x "$tree"/usr/bin/curl' in fedora_build
    claude_guard = (
        "elf_guard \\\n"
        '          "$root"/etc/skel/.local/share/claude/versions/'
    )
    assert claude_guard + "${toolchain.claudeVersion}" in build
    claude_run = (
        'HOME="$PWD"/pi-home run_tool \\\n'
        '          "$root"/etc/skel/.local/bin/claude'
    )
    assert claude_run in build
    # The NEEDED strip must be a bracket expression: the
    # two-character escape leaves the brackets, the word becomes a
    # glob, and stdenv's nullglob deletes it — a guard that
    # silently checks nothing.
    assert "gsub(/\\[\\]/" not in build
    assert "gsub(/[\\[\\]]/" in build


def test_the_debian_image_ships_apt_list_state() -> None:
    """#783: the Debian image carries apt's own list state — an
    InRelease plus the lz4 Packages index for the stable main
    suite, under the exact filenames apt derives from the image's
    mirror+file sources — so a fresh workspace's first
    `apt-get install` resolves with no update run (the update
    itself needs egress). The fast-rotating suites stay out: the
    guard refuses them in aptSuites."""
    debian = (REPO_ROOT / "nix" / "guest-debian.nix").read_text()
    assert "aptPackagesHashes.trixie" in debian
    for suite in ["trixie-updates", "trixie-backports", "trixie-security"]:
        assert f'suite = "{suite}";' not in debian
    assert "_etc_apt_mirrors_" in debian
    assert "_etc_apt_mirrors_" in debian
    assert "Packages.lz4" in debian
    assert 'xz -dc "$pkg" | lz4 -q' in debian
    assert "mirrors/debian.list" in debian


def test_the_nixos_guest_enables_the_experimental_nix_features() -> None:
    """#783: the guest's nix.conf turns on nix-command and flakes
    ambiently — a checkout with a flake.nix works before its first
    `nix build nixpkgs#…`, with no per-user override or
    --extra-experimental-features flag."""
    nixos = (REPO_ROOT / "nix" / "guest-nixos-configuration.nix").read_text()
    assert "experimental-features = [" in nixos
    assert '"nix-command"' in nixos
    assert '"flakes"' in nixos


def test_the_guests_accept_the_forwarded_terminal_env() -> None:
    """#1302: the ssh session forwards the terminal-identity
    environment into the workspace — SendEnv on the client,
    AcceptEnv on the guest — so a program inside a GUI shell
    feature-detects the terminal it renders through. Every guest
    builder mirrors the client's :data:`msks.client.ssh`
    list; a name added on one side fails here instead of silently
    not crossing (TERM rides the pty request and needs no
    AcceptEnv)."""
    from msks.client.ssh import FORWARDED_ENV

    # Both cloud flavors stage the directive through the shared
    # overlay (#1313); the NixOS flavor declares it in its
    # configuration.
    overlay = (REPO_ROOT / "nix" / "guest-overlay.nix").read_text()
    nixos = (REPO_ROOT / "nix" / "guest-nixos-configuration.nix").read_text()
    directive = "AcceptEnv " + " ".join(FORWARDED_ENV)
    assert directive in overlay
    for name in FORWARDED_ENV:
        assert f'"{name}"' in nixos
    assert "AcceptEnv = [" in nixos


def test_the_nixos_image_ships_the_agent_toolchain() -> None:
    """The NixOS flavor's toolchain parity (#268, #1428, #1429,
    #1430): nixpkgs' own Node (the platform's packaging,
    floor-checked against pi's engines) rides the system profile
    — every login PATH, no /usr/local staging — with the
    extension planted by tmpfiles copy-once rules. pi, Claude
    Code, and herdr ride the per-user installs instead: a store
    copy is read-only even for root, which is the posture pi's
    and claude's updaters refuse, and herdr's updater refuses a
    nix-store install outright, so the launchers and version
    trees land in `/etc/skel` and `/root` through an activation
    script (copy-once, write bits restored), and `~/.local/bin`
    reaches every login PATH through shellInit. Claude's tree is
    the loader-patched variant — a stock NixOS answers the
    published interpreter with nixpkgs' stub-ld refusal — while
    herdr is static and needs no variant. The build's sanity
    battery pins the profile bins and the planting."""
    build = (REPO_ROOT / "nix" / "guest-nixos.nix").read_text()
    configuration = (
        REPO_ROOT / "nix" / "guest-nixos-configuration.nix"
    ).read_text()
    pins = (REPO_ROOT / "nix" / "agent-toolchain.nix").read_text()
    # The engines floor: a nixpkgs regression must fail the
    # evaluation — the image build's or a workspace rebuild's —
    # not boot a workspace whose pi refuses to start. The floor
    # rides the module (the file both evaluations import).
    assert (
        'lib.versionAtLeast pkgs.nodejs_22.version "22.19.0"' in configuration
    )
    assert "pkgs.nodejs_22" in configuration
    # The shared derivations: the per-user installs (#1428,
    # #1429, #1430) — pi's managed install, Claude Code's
    # loader-patched native install (a stock NixOS answers the
    # published interpreter with its stub-ld refusal), and
    # herdr's static binary — through the activation script.
    assert "pkgs.callPackage ./agent-toolchain.nix" in configuration
    assert "toolchain.piManagedUserInstall" in configuration
    assert "toolchain.claudeUserInstallLoaderPatched" in configuration
    assert "toolchain.herdrUserInstall" in configuration
    assert "toolchain.herdrPackage" not in configuration
    # pi, claude, and herdr stay off the profile (#1428, #1429,
    # #1430): the store is read-only even for root, which is the
    # posture pi's and claude's updaters refuse, and herdr's
    # updater refuses a nix-store install outright.
    assert "toolchain.piPackage" not in configuration
    assert "patchelf --set-interpreter" in pins
    # The extension: tmpfiles copy-once rules for the skeleton and
    # root's home — real-file copies, not store symlinks, so a
    # user's later edits stay theirs. Fragments, not the joined
    # rule: nixfmt reflows the line.
    assert "C /etc/skel/.pi/agent/extensions/llm-models.ts" in configuration
    assert "C /root/.pi/agent/extensions/llm-models.ts" in configuration
    assert "0644 root root - ${piExtension}" in configuration
    # The default user settings (#616) ride the same tmpfiles
    # copy-once rules.
    assert "C /etc/skel/.pi/agent/settings.json" in configuration
    assert "C /root/.pi/agent/settings.json" in configuration
    assert "0644 root root - ${piSettings}" in configuration
    # The per-user toolchain installs (#1428, #1429, #1430): the
    # activation script plants the trees copy-once in both homes
    # and restores the write bits the store copy propagated
    # away — tmpfiles C rules preserve the store's read-only
    # modes, and `pi update` and `claude update` write into the
    # user's copies while `herdr update` renames over the user's
    # binary.
    assert "msksToolchainUserInstall" in configuration
    assert "chmod -R u+w" in configuration
    # Each piece lands by rename, never as a half tree: a copy
    # that dies midway leaves only a .staging dir the next
    # activation removes and retries — the copy-once guards
    # would otherwise honor the partial tree forever.
    assert "bin.staging" in configuration
    assert 'mv "$home"/.pi/agent/bin.staging' in configuration
    # The claude launcher (#1429): a relative link the updater
    # re-points, created only when absent so the updater's own
    # launcher edits survive re-activation — and re-healed to the
    # staged pin when it dangles (the version it named is gone).
    assert (
        "ln -s ../share/claude/versions/${toolchain.claudeVersion}"
        in configuration
    )
    assert '[ ! -L "$home"/.local/bin/claude ]' in configuration
    assert (
        'rm -f "$home"/.local/bin/claude\n        fi\n'
        '        if [ ! -e "$home"/.local/bin/claude ]' in configuration
    )
    # herdr's piece (#1430): the binary lands only when absent
    # (the updater's replacement survives re-activation), by the
    # same file-level rename discipline, with the license beside
    # it.
    assert '"$home"/.local/bin/herdr' in configuration
    assert 'mv "$home"/.local/bin/herdr.staging' in configuration
    assert '"$home"/.local/share/doc/herdr' in configuration
    # The root grow (#1428, #1429): the staging needs ~1.0 GiB the
    # packed base filesystem cannot hold, and activation runs
    # inside the initrd (the real root at /sysroot), where no unit
    # or cloud-init resize can help — the snippet resolves the
    # root device from /proc/self/mounts with shell builtins (the
    # activation environment carries no awk) and grows the fs
    # with e2fsprogs from the store.
    assert "msksGrowRoot" in configuration
    assert '"/sysroot"' in configuration
    assert "read -r dev mount _rest" in configuration
    assert "resize2fs" in configuration
    # `~/.local/bin` on every login PATH (#1428), root included:
    # shellInit rides /etc/set-environment, which /etc/profile
    # and /etc/bashrc both source.
    assert "environment.shellInit" in configuration
    assert '"$HOME/.local/bin:$PATH"' in configuration
    # The sanity battery: the profile bins resolve (pi, claude,
    # and herdr are pinned off it), and the planting rules plus
    # the extension itself ride the closure. Every launcher also
    # executes (#272): node, the staged pi release under the
    # profile node, the staged claude version file, the staged
    # herdr binary, fd, and rg run at build time, so a staging
    # change that breaks one fails the build, not a workspace's
    # first start.
    assert "for bin in node npm npx curl fd rg; do" in build
    assert "claude must not ride the system profile" in build
    assert "herdr must not ride the system profile" in build
    assert "grep -Rq 'llm-models.ts' \"$toplevel\"/etc/tmpfiles.d/" in build
    assert "grep -q 'guest-pi-extension'" in build
    assert "grep -q 'agent-pi-user-install'" in build
    assert "grep -q 'agent-claude-user-install-nixos'" in build
    assert "grep -q 'agent-herdr-user-install'" in build
    assert "\"$nodeBin\" --version | grep -q '^v[0-9][0-9.]*$'" in build
    assert "agent-pi-user-install" in build
    assert '"$claudeInstall"/.local/bin/claude --version' in build
    assert '"$herdrInstall"/.local/bin/herdr --version' in build
    assert 'readelf -l "$herdrInstall"/.local/bin/herdr' in build
    assert '"$(readlink -f "$toplevel"/sw/bin/herdr)" --version' not in build
    assert '"$(readlink -f "$toplevel"/sw/bin/fd)" --version' in build
    assert '"$(readlink -f "$toplevel"/sw/bin/rg)" --version' in build
    # pi's fd/rg tool dependencies (#272): a first pi start would
    # otherwise download both from GitHub — behind the egress
    # interceptor. nixpkgs' own packages put them on the profile
    # PATH instead.
    assert "pkgs.fd" in configuration
    assert "pkgs.ripgrep" in configuration


def test_the_nixos_image_is_rebuild_ready() -> None:
    """The rebuild posture (#274): a NixOS workspace user can run
    `nixos-rebuild switch` against the store the image ships. The
    build registers every shipped path in a store database, bakes
    the pinned nixpkgs source in as root's channel, ships
    /etc/nixos/configuration.nix importing the very module the
    image evaluated, and boots through the activation-maintained
    system profile so a rebuilt system survives stop/start. The
    Debian image stays untouched by all of it."""
    build = (REPO_ROOT / "nix" / "guest-nixos.nix").read_text()
    configuration = (
        REPO_ROOT / "nix" / "guest-nixos-configuration.nix"
    ).read_text()
    debian = (REPO_ROOT / "nix" / "guest-debian.nix").read_text()
    # nix answers: the module enables it (the daemon, build users,
    # and the CLI + nixos-rebuild that nixpkgs wires to the
    # profile), and the old nixless posture is gone.
    assert "nix.enable = true;" in configuration
    assert "nix.enable = false;" not in configuration
    assert "nix.enable" not in debian
    # The store database: load-db over the closure info (the
    # make-disk-image pattern), with the registration times zeroed
    # and the file vacuumed — and a second load must hash
    # identically, or the build is not deterministic.
    assert 'nix-store --load-db < "$closureInfo"/registration' in build
    assert "update ValidPaths set registrationTime = 0; vacuum;" in build
    assert (
        'cp "$state1"/db/db.sqlite "$root"/nix/var/nix/db/db.sqlite' in build
    )
    # The pinned nixpkgs source rides the store as root's channel
    # (the channelSources shape, nixos/ plus the nixpkgs alias),
    # and the closure-info roots include it so it ships.
    assert 'cp -prd ${pkgs.path} "$out"/nixos' in build
    assert 'ln -s nixos "$out"/nixpkgs' in build
    assert (
        "rootPaths = [\n      toplevel\n      channelSources\n    ]" in build
    )
    # The profiles: the system chain nixos-rebuild re-points, the
    # channel profile NIX_PATH resolves <nixpkgs> through, the
    # gcroot that keeps a guest-run collect-garbage from dropping
    # the live system, and root's defexpr fallback.
    assert (
        'ln -s "$toplevel" "$root"/nix/var/nix/profiles/system-1-link' in build
    )
    assert 'ln -s system-1-link "$root"/nix/var/nix/profiles/system' in build
    assert (
        'ln -s /nix/var/nix/profiles "$root"/nix/var/nix/gcroots/profiles'
        in build
    )
    assert (
        "ln -s /nix/var/nix/profiles/per-user/root/channels \\\n"
        '          "$root"/root/.nix-defexpr/channels' in build
    )
    # The boot cmdline names the profile's init — the stable
    # indirection — so a rebuild persists across stop/start with
    # no daemon change; the frozen toplevel no longer pins the
    # boot. Fragments, not the joined cmdline: nixfmt reflows it.
    assert "init=/nix/var/nix/profiles/system/init" in build
    assert "init=${toplevel}/init" not in build
    # /etc/nixos reproduces the shipped config: configuration.nix
    # imports the module, and the module's whole import chain —
    # package files, the shrinkwrap pair, the console helper's
    # sources at the ../src path the helper package expects —
    # ships beside it. The store inputs carry hash basenames, so
    # the copies name their destinations.
    assert "imports = [ ./nix/guest-nixos-configuration.nix ];" in build
    assert (
        'cp "$guestConfiguration" \\\n'
        '          "$root"/etc/nixos/nix/guest-nixos-configuration.nix'
        in build
    )
    # The sanity battery: nix and nixos-rebuild on the profile, the
    # db registering exactly the shipped closure, the profiles
    # resolving, and the /etc/nixos chain present — a rebuild
    # posture that silently regressed fails the build, not a
    # workspace's rebuild.
    assert "for bin in nix nixos-rebuild; do" in build
    assert "select count(*) from ValidPaths" in build
    assert 'test -x "$root"/nix/var/nix/profiles/system/init' in build
    assert (
        'test -f "$root"/nix/var/nix/profiles/per-user/root/channels'
        "/nixos/default.nix" in build
    )
    # One source of truth: the image build evaluates the same file
    # the guest rebuild imports (eval-config directly — the
    # nixos/default.nix wrapper would nest a list configuration
    # one level deep), with the image-build marker beside it.
    assert "eval-config.nix" in build
    assert "./guest-nixos-configuration.nix" in build
    # The search path ships as a LIST (#433): nix.conf separates
    # search-path entries on whitespace, so a colon-joined string
    # renders as one dead entry and `<nixos-config>` resolves
    # nowhere for the stripped-env callers — the #427 fold unit
    # shipped exactly that. One list feeds both surfaces (nix.conf
    # and every login shell's NIX_PATH), and the build refuses a
    # colon on the nix-path line outright.
    assert "nixSearchPath = [" in configuration
    assert "nix.settings.nix-path = nixSearchPath;" in configuration
    assert "nix.nixPath = nixSearchPath;" in configuration
    assert "! grep '^nix-path = .*:'" in build
    # The entry supplies the module's imageBuild marker (#433): an
    # unprovided module argument errors at rebuild time even with
    # a head default, so the shipped configuration.nix carries the
    # runtime answer — false — itself.
    assert "_module.args.imageBuild = false;" in build
    # The build evaluates the shipped /etc/nixos exactly as a
    # guest rebuild does — the nixos-system entrypoint with
    # nixos-config pointed at the tree's copy — so a shipped
    # configuration a rebuild cannot evaluate fails the image
    # build, not the fold unit on a workspace's first boot.
    assert "nix-instantiate --eval-only" in build
    assert "-A config.system.build.toplevel.outPath" in build
    # The console getty (#481, #637): the image enables a serial
    # getty on the arch's console device — the build fails if the
    # unit stops being wanted — with the device chosen per arch
    # from the shared module's table (#1314): ttyS0 on x86_64,
    # ttyAMA0 on aarch64's PL011.
    assert "serial-getty@${sharedFacts.console}" in build
    assert "guestCommon.archFacts.${facts.arch}" in build


def test_the_nixos_guest_splits_the_module_set_by_arch() -> None:
    """#821: the NixOS module's runtime module set and nested-KVM
    unit pick the evaluating arch's names. The x86-only set it
    used to carry unconditionally never resolved on aarch64:
    crc32c-intel and the kvm-intel/kvm-amd pair are modules the
    arm64 tree lacks, so the crc32c and nested-KVM loads no-oped
    (no /dev/kvm), and the gpio-keys power button stayed unnamed
    (logind never saw the host's press, and stop killed the
    workspace at the deadline) — all silent: nixpkgs maps
    systemd-modules-load's failure exit to success, so nothing
    showed failed. aarch64 takes crc32c-generic, gpio_keys, and
    plain kvm; the Debian and Fedora builds carry the same
    split (their archModules/kvmModprobe, with the KVM names on
    the unit here — modules-load has no fallback-chain form)."""
    configuration = (
        REPO_ROOT / "nix" / "guest-nixos-configuration.nix"
    ).read_text()
    build = (REPO_ROOT / "nix" / "guest-nixos.nix").read_text()
    # The arch pick follows the evaluating platform — the same
    # idiom the console device uses — so a guest's own rebuilds
    # resolve the same set its image baked.
    assert "archModules =" in configuration
    assert "if pkgs.stdenv.hostPlatform.isAarch64 then" in configuration
    assert '"crc32c-generic"' in configuration
    assert '"gpio_keys"' in configuration
    assert '"crc32c-intel"' in configuration
    # The property the split exists for: the arch-specific
    # names live ONLY in the arch branches — the shared runtime
    # list (the region between `boot.kernelModules = [` and the
    # `++ archModules` append) carries none of them. #821 was
    # exactly an arch name riding the shared list.
    shared_list = configuration.split("boot.kernelModules = [", 1)[1].split(
        "]\n    ++ archModules;", 1
    )[0]
    for name in ("crc32c-generic", "crc32c-intel", "gpio_keys", "kvm"):
        assert f'"{name}"' not in shared_list, (
            f'"{name}" rides the shared kernelModules list — the '
            "arch split (#821) puts it in archModules or the KVM "
            "unit, never both surfaces"
        )
    assert "]\n    ++ archModules;" in configuration
    # The KVM unit's modprobe line picks the arch's module: the
    # x86 pair with its fallback, plain kvm on arm64 — the
    # fallback chain is why these ride the unit and not
    # boot.kernelModules.
    assert '"${pkgs.kmod}/bin/modprobe kvm || true"' in configuration
    assert (
        '"${pkgs.kmod}/bin/modprobe kvm-intel '
        '|| ${pkgs.kmod}/bin/modprobe kvm-amd || true"'
    ) in configuration
    assert (
        'ExecStart = "${pkgs.runtimeShell} -c \\"${kvmModprobe}\\"";'
        in configuration
    )
    # The build guard: the image build pins the split on the
    # modules-load file and the unit the built system carries
    # — the guest-assets arm64 leg builds the closure (#1367,
    # #1371), so the guard runs on every guest-input change.
    assert "grep -qx 'crc32c-generic' \"$modulesLoad\"" in build
    assert "grep -qx 'gpio_keys' \"$modulesLoad\"" in build
    assert "! grep -qx 'crc32c-intel' \"$modulesLoad\"" in build
    assert "grep -q 'modprobe kvm ' \"$kvmUnit\"" in build
    assert "aarch64-linux)" in build


def test_the_nixos_image_folds_the_interceptor_ca() -> None:
    """The #427 fold: the guest module reads the seed-staged
    workspace CA into the system trust bundle at rebuild time, a
    background oneshot runs that rebuild once per fresh
    certificate, and the image build refuses a host whose own
    /etc/msks would leak into every guest. The Debian image stays
    untouched by all of it — its update-ca-certificates link
    completes trust at first boot already (#424)."""
    configuration = (
        REPO_ROOT / "nix" / "guest-nixos-configuration.nix"
    ).read_text()
    build = (REPO_ROOT / "nix" / "guest-nixos.nix").read_text()
    debian = (REPO_ROOT / "nix" / "guest-debian.nix").read_text()
    # The declarative fold: evaluation inside the guest — after
    # the seed staged the file — reads it into security.pki, so
    # the system bundle the rebuild builds carries the CA for
    # every client. The pathExists guard keeps a boot ahead of the
    # seed (and the image build, on a clean host) evaluating the
    # shipped configuration exactly.
    assert "security.pki.certificates" in configuration
    assert "hasInterceptorCA" in configuration
    assert "builtins.readFile interceptorCA" in configuration
    # node ignores the system trust store; its extra-root
    # variable rides the session environment once the fold ran.
    assert "NODE_EXTRA_CA_CERTS" in configuration
    # The trigger: a oneshot ordered after cloud-final (the stage
    # that runs the identity seed), conditioned on the staged
    # certificate, running at a weight that keeps a first boot's
    # interactive work responsive. The marker holds the folded
    # certificate's hash and writes only after a successful
    # switch — a failed rebuild retries on the next boot, the
    # same certificate no-ops, and a factory reset's re-mint
    # rebuilds exactly once (the reset drops the marker with the
    # overlay).
    assert "msks-interceptor-ca" in configuration
    assert '"cloud-final.service"' in configuration
    assert "nixos-rebuild switch" in configuration
    assert "interceptor-ca.folded" in configuration
    assert "Nice = 19" in configuration
    assert (
        'ConditionPathExists = "/etc/msks/interceptor-ca.crt"' in configuration
    )
    # The build-host guard: the image build marks its own
    # evaluation, and the module's assertion refuses one whose
    # evaluation would fold a host-carried certificate into every
    # guest's trust store.
    assert "_module.args.imageBuild = true" in build
    assert "!imageBuild || !hasInterceptorCA" in configuration
    # The Debian image has no fold unit.
    assert "msks-interceptor-ca" not in debian


def test_the_images_retry_the_home_volume_mount() -> None:
    """The image-side #688 retry: every guest image ships a udev
    rule that asks systemd to start home.mount again when the
    labeled volume disk's udev event completes — the fstab unit
    itself never retries a dependency failure, and the seed's
    #686 retry rides first boot only (the seed is per-instance),
    so a RESTARTED workspace that loses the same race relied on
    this rule to mount at all. Both cloud flavors stage the same
    rule through the shared overlay (absolute /usr/bin/systemctl);
    NixOS declares it through extraRules (a store path, the form
    nixpkgs' own udev-rules check accepts); each build fails on
    a rule whose match or verb drifted."""
    debian = (REPO_ROOT / "nix" / "guest-debian.nix").read_text()
    fedora = (REPO_ROOT / "nix" / "guest-fedora.nix").read_text()
    overlay = (REPO_ROOT / "nix" / "guest-overlay.nix").read_text()
    nixos = (REPO_ROOT / "nix" / "guest-nixos-configuration.nix").read_text()
    nixos_build = (REPO_ROOT / "nix" / "guest-nixos.nix").read_text()
    # The rule's load-bearing line, staged once for both cloud
    # flavors: the label match (the value blkid's
    # 60-persistent-storage import sets, which the 99- sort puts
    # behind), the start verb, and the no-block ask that keeps
    # the RUN the short-lived foreground task udev rules are
    # limited to.
    assert "99-msks-home-mount.rules" in overlay
    assert (
        'ACTION=="add|change", SUBSYSTEM=="block", '
        'ENV{ID_FS_LABEL}=="msks-home"' in overlay
    )
    assert 'RUN+="/usr/bin/systemctl --no-block start home.mount"' in overlay
    # NixOS declares the same match and verb; a store path for
    # systemctl, never /usr/bin (nixpkgs' rules check refuses a
    # RUN target outside the store that does not exist at build
    # time).
    assert "services.udev.extraRules" in nixos
    assert 'ACTION=="add|change", SUBSYSTEM=="block"' in nixos
    assert 'ENV{ID_FS_LABEL}=="msks-home"' in nixos
    assert "systemctl --no-block start home.mount" in nixos
    assert "${config.systemd.package}/bin/systemctl" in nixos
    assert "/usr/bin/systemctl" not in nixos
    # Every build pins the rule's full match and verb, and the
    # deb/rpm trees carry the RUN's target — a drifted rule fails
    # the image build, not a workspace boot that never retries.
    for build in (debian, fedora, nixos_build):
        assert 'ACTION=="add|change", SUBSYSTEM=="block"' in build
        assert 'ENV{ID_FS_LABEL}=="msks-home"' in build
        assert "systemctl --no-block start home.mount" in build
    assert 'test -x "$root"/usr/bin/systemctl' in debian
    assert 'test -x "$tree"/usr/bin/systemctl' in fedora


def test_the_images_wire_the_sshd_address_wait_under_their_own_names() -> None:
    """The sshd address-wait ordering (#110, #819): the shared
    overlay staging (#1313) attaches msks-wait-address.service to
    the sshd unit each flavor names — Debian's openssh package
    names the unit ssh.service, Fedora's names it sshd.service
    (with sshd.socket beside it, and no ssh alias) — and each
    flavor's build fails when the wiring names a unit the
    extracted tree does not carry."""
    overlay = (REPO_ROOT / "nix" / "guest-overlay.nix").read_text()
    debian = (REPO_ROOT / "nix" / "guest-debian.nix").read_text()
    fedora = (REPO_ROOT / "nix" / "guest-fedora.nix").read_text()
    # The wait unit orders itself ahead of the flavor's own names
    # for the sshd service and socket, parameterized by the unit
    # stem each flavor passes.
    assert "Before=${sshUnit}.service ${sshUnit}.socket" in overlay
    # The dropin that pulls the wait unit in lands beside the unit
    # it modifies, under the flavor's own name for it.
    assert (
        "> $out/etc/systemd/system/${sshUnit}.service.d/10-after-address.conf"
        in overlay
    )
    # The flavor passes its own unit-name mapping: the sshd stem
    # and the network manager the wait unit orders after.
    assert 'sshUnit = "ssh";' in debian
    assert 'networkService = "systemd-networkd.service";' in debian
    assert 'sshUnit = "sshd";' in fedora
    assert 'networkService = "NetworkManager.service";' in fedora
    # The Fedora build asserts the named units exist in the
    # extracted tree (#819): the wiring cannot again attach to a
    # unit the image does not ship. The Debian tree carries its
    # units under the same paths (openssh-server ships both),
    # pinned by its build for the same reason.
    assert 'test -e "$tree"/usr/lib/systemd/system/sshd.service' in fedora
    assert 'test -e "$tree"/usr/lib/systemd/system/sshd.socket' in fedora
    assert 'test ! -e "$tree"/etc/systemd/system/ssh.service.d' in fedora
    assert 'test -e "$root"/usr/lib/systemd/system/ssh.service' in debian
    assert 'test -e "$root"/usr/lib/systemd/system/ssh.socket' in debian
    # Enablement, not just existence (#819 review): the wants
    # entry is what puts the wiring into the boot transaction —
    # a compose that stopped preset-enabling sshd.service would
    # leave every existence assert green with a dropin nothing
    # pulls in, the failure shape this build guard exists for.
    # test -L, not test -e: preset enablement is a symlink with
    # an absolute target, which test -e resolves against the
    # build host's root instead of the tree.
    assert (
        'test -L "$tree"/etc/systemd/system/multi-user.target.wants/'
        "sshd.service" in fedora
    )


def test_the_pack_tail_is_shared_across_the_flavors() -> None:
    """#1312: the three flavor files own their extraction stages and
    hand one fixed record to nix/guest-common.nix, which builds the
    rootfs, the boot tree, the archive, and the final output once.
    The tail used to exist three times and drifted — the u+w/u+rw
    chmod pass, the sh/bash pack shell, and the
    relative/absolute PACK_TREE the issue lists as evidence. Every
    drift point the unification judged is either folded into the
    module or parameterized there, with the flavor's verdict stated
    at its call site."""
    common = (REPO_ROOT / "nix" / "guest-common.nix").read_text()
    builds = {
        flavor: (REPO_ROOT / "nix" / flavor).read_text()
        for flavor in (
            "guest-debian.nix",
            "guest-fedora.nix",
            "guest-nixos.nix",
        )
    }
    # The module owns the tail once: the fakeroot pack (the POSIX
    # /bin/sh verdict), the rootfs and boot tree derivations, the
    # archive packer, and the final output surface.
    for fragment in (
        "mkGuestTail",
        'fakeroot -- /bin/sh -e "$packScript"',
        'runCommand "${name}-rootfs"',
        'runCommand "${name}-boot-tree"',
        "mkImageArchive",
        "runCommand name",
        "tune2fs -U clear",
    ):
        assert fragment in common, fragment
    # Every flavor hands the module its record instead of its own
    # tail: no ext4 pack survives outside the module (the
    # partitionOffset parser both cloud-image flavors slice with
    # rides the module too).
    for flavor, build in builds.items():
        assert "guestCommon.mkGuestTail {" in build, flavor
        assert "tune2fs" not in build, flavor
        assert "mke2fs -q -t ext4" not in build, flavor
        assert "mkImageArchive" not in build, flavor
    assert "guestCommon.partitionOffset" in builds["guest-debian.nix"]
    assert "guestCommon.partitionOffset" in builds["guest-fedora.nix"]
    # The drift verdicts, one stated reason per call site: Debian's
    # manifest is walked before the overlay lands (the baseline
    # covers what the manifest never knew), Fedora's is the
    # fakeroot session's own final view (every path covered, the
    # baseline off), and NixOS ships no manifest at all (the
    # baseline is the whole metadata story) with no /etc/shadow to
    # fix up and no external label a version guard could drift
    # from.
    assert "chownBaseline = true;" in builds["guest-debian.nix"]
    assert "chownBaseline = false;" in builds["guest-fedora.nix"]
    assert "chownBaseline = true;" in builds["guest-nixos.nix"]
    assert "metaApplier = inodeMeta;" in builds["guest-debian.nix"]
    assert "metaApplier = treeMeta;" in builds["guest-fedora.nix"]
    assert "metaApplier = null;" in builds["guest-nixos.nix"]
    # The fixups stay on for the distro trees: nothing else forces
    # the sudoers dropin's 0440 — the dropin is overlay-added, so
    # no manifest carries its mode, and Fedora's session manifest
    # records it at 0644 (the u+rw pass ran before the find).
    assert "etcModeFixups = true;" in builds["guest-debian.nix"]
    assert "etcModeFixups = true;" in builds["guest-fedora.nix"]
    assert "etcModeFixups = false;" in builds["guest-nixos.nix"]
    assert "versionGuard = null;" in builds["guest-nixos.nix"]
    assert "versionGuard = ''" in builds["guest-debian.nix"]
    assert "versionGuard = ''" in builds["guest-fedora.nix"]
    # The module owns the tail, so every guest lane must key on it
    # — a pack-tail change that skips the lanes (path filters) or
    # reuses a stale cached image (hashFiles key) would test
    # nothing or test an input set no build ever produced
    # (#1312 review; guest-assets joined the cached lanes in
    # #1367).
    for lane in (
        "smoke-debian",
        "smoke-fedora",
        "smoke-nixos",
        "smoke-egress",
        "guest-assets",
    ):
        workflow = (
            REPO_ROOT / ".github" / "workflows" / f"{lane}.yml"
        ).read_text()
        assert "- nix/guest-common.nix" in workflow, lane
        assert "'nix/guest-common.nix'" in workflow, lane


def test_the_pack_margin_and_the_compressed_archive() -> None:
    """#1434: the shipped image's two size verdicts live in the
    shared tail, so all three flavors take them together. The
    ext4 pack sizes the filesystem by walking unique inodes of
    the tree it packs — per-file block rounding with hardlink
    dedup — plus itemized mke2fs metadata, a first-boot margin,
    and the 5% root reserve (the base never takes a durable
    write: the per-workspace overlay carries writes, and
    cloud-init's resizefs grows the filesystem on first boot).
    The archive packer compresses the outer tar single-threaded
    while the layer inside stays a plain tar — both halves of
    the determinism contract the channel's hash-keyed slots
    rest on."""
    common = (REPO_ROOT / "nix" / "guest-common.nix").read_text()
    packer = (REPO_ROOT / "nix" / "image-archive.nix").read_text()
    builds = {
        flavor: (REPO_ROOT / "nix" / flavor).read_text()
        for flavor in (
            "guest-debian.nix",
            "guest-fedora.nix",
            "guest-nixos.nix",
        )
    }
    # The size is measured on the tree the pack stage packs,
    # counting what mke2fs allocates: per-file block rounding
    # with hardlink dedup (du --apparent-size rounds the total,
    # not each file, and counts a hardlink group's bytes per path
    # — the NixOS pack ran out of blocks mid-file and the Debian
    # one over-allocated ~1 GiB before the unique-inode walk),
    # plus a first-boot margin and mke2fs metadata — never the
    # 1 GiB of unused slack the old pack carried.
    assert "find \"$tree\" -printf '%i %y %s\\n'" in common
    assert "!seen[$1]++" in common
    assert (
        "blocks=$(( content + (inodes + 16384) / 16 + 32768 + 4096 + 32768 ))"
        in common
    )
    assert "-N $(( inodes + 16384 ))" in common
    assert "262144" not in common
    # No flavor sizes the image itself: the record carries the
    # tarball, and tree-blocks is gone from every extraction.
    for flavor, build in builds.items():
        assert "tree-blocks" not in build, flavor
    # The final output names the compressed form, and the marker
    # beside it carries the same name.
    assert "workspace-''${imageName}-''${imageVersion}.tar.zst" in common
    # The layer stays uncompressed; the outer tar is compressed
    # single-threaded at a fixed level (a -T0 leg would key the
    # bytes on the building host's core count).
    assert '-C "${bootTree}" -cf work/layer.tar .' in packer
    assert "zstd -q -12 -T1" in packer
    assert "-T0" not in packer


def test_the_egress_lane_runs_every_egress_file() -> None:
    """#1358: the egress lane's three jobs enumerate their test
    files by path (the smoke-nixos pattern), so a new file in the
    directory would trigger the workflow through the ``egress/**``
    path filter and then run in no job. The enumeration must stay
    exact: every file in the directory except the dev-workspace
    bootstrap runs once, and nothing runs twice. The scan reads
    the jobs' folded ``run:`` commands through a YAML parse, so a
    comment citing a path cannot satisfy the guard."""
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "smoke-egress.yml").read_text()
    )
    listed: list[str] = []
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            listed += re.findall(
                r"test_smoke/egress/(test_\w+\.py)", step.get("run", "")
            )
    on_disk = {
        path.name
        for path in (
            REPO_ROOT / "src" / "msks" / "tests" / "test_smoke" / "egress"
        ).glob("test_*.py")
    }
    # The dev-workspace bootstrap stays out of the lane: its
    # ceiling is an hour, and the lane's own header says it runs
    # by hand with the same env.
    expected = on_disk - {"test_dev_workspace.py"}
    assert set(listed) == expected, sorted(expected ^ set(listed))
    assert len(listed) == len(set(listed))


def test_the_arm64_lane_builds_one_flavor_per_leg() -> None:
    """#1367: the arm64 lane is the matrix over flavor the x86_64
    job holds (#1366) — one leg per flavor, each on its own
    runner with its own budget, so the wall is the longest leg
    instead of the serial sum the issue measured at 539s, and the
    NixOS flavor joins the coverage the x86_64 legs hold. The
    legs restore-or-build against the smoke lanes' byte-identical
    key form (the arch segment keeps the ARM64 entries apart), so
    a tests-tree-only trigger restores the archive and runs only
    the import test, and a guest-input change misses the key and
    builds from cold. Every leg's budget is 60 minutes: the
    NixOS leg's kernel comes from cache.nixos.org (#1371), so its
    cold build is closure downloads like the other flavors', not
    the 1h49m compile the 16K-pages patch owned."""
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "guest-assets.yml").read_text()
    )
    job = workflow["jobs"]["build-guest-arm64"]
    assert job["runs-on"] == "ubuntu-24.04-arm"
    # The check names carry the flavor alone; the include's other
    # values would otherwise appear in the default matrix names.
    assert job["name"] == "build-guest-arm64 (${{ matrix.flavor }})"
    # A cancelled cold leg writes no cache entry (the save is a
    # success-only post step), and the nixos leg's compile is a
    # two-hour one: main pushes queue instead of cancelling, while
    # PR pushes still cancel a stale verdict.
    assert (
        workflow["concurrency"]["cancel-in-progress"]
        == "${{ github.event_name == 'pull_request' }}"
    )
    # A pin-hash typo in one leg names its flavor; the other legs
    # keep their signal.
    assert job["strategy"]["fail-fast"] is False
    legs = {leg["flavor"]: leg for leg in job["strategy"]["matrix"]["include"]}
    assert set(legs) == {"debian", "fedora", "nixos"}
    # The x86_64 matrix's field names and values, so the legs hash
    # the lanes' keys identically (the byte-identity test in
    # test_smoke_lane_triggers grades that protocol across the
    # five files): one guest dir, two flavor nix files, and the
    # closing-grep test name per flavor — the dir the import test
    # resolves, the files the smoke lanes' keys hold, and the
    # guard the x86_64 legs carry.
    for flavor, guest_dir, flavor_nix, flavor_nix_2, test in (
        (
            "debian",
            ".devenv/state/guest",
            "nix/guest-debian.nix",
            "nix/guest-overlay.nix",
            "test_import_of_the_real_built_image",
        ),
        (
            "fedora",
            ".devenv/state/guest-fedora",
            "nix/guest-fedora.nix",
            "nix/guest-overlay.nix",
            "test_import_of_the_real_built_fedora_image",
        ),
        (
            "nixos",
            ".devenv/state/guest-nixos",
            "nix/guest-nixos.nix",
            "nix/guest-nixos-configuration.nix",
            "test_import_of_the_real_built_nixos_image",
        ),
    ):
        assert legs[flavor]["guest_dir"] == guest_dir, flavor
        assert legs[flavor]["flavor_nix"] == flavor_nix, flavor
        assert legs[flavor]["flavor_nix_2"] == flavor_nix_2, flavor
        assert legs[flavor]["test"] == test, flavor
    # The NixOS leg's budget: the stock 4K kernel comes from
    # cache.nixos.org (#1371), so the cold leg is closure
    # downloads and the budget holds 60 like the other legs —
    # the job reads the number from the matrix.
    assert job["timeout-minutes"] == "${{ matrix.timeout-minutes }}"
    assert legs["debian"]["timeout-minutes"] == 60
    assert legs["fedora"]["timeout-minutes"] == 60
    # The measured cold leg is about 4 minutes of closure
    # downloads; the pin holds the leg at the 60 the other legs
    # carry, and a larger budget would signal the compile
    # returned.
    assert legs["nixos"]["timeout-minutes"] == 60
    steps = job["steps"]
    restore = next(s for s in steps if s.get("uses") == "actions/cache@v4")
    assert restore["with"]["path"] == "${{ matrix.guest_dir }}"
    key = restore["with"]["key"]
    # The lanes' key form: the flavor names the entry, the arch
    # keeps the ARM64 entries apart from the x86_64 ones, and the
    # flavor's two nix files reach hashFiles through the matrix
    # at the lanes' argument positions (the two flavor files
    # hashed per flavor keep a Debian-only change from
    # recompiling the NixOS leg's kernel).
    assert key.startswith("smoke-${{ matrix.flavor }}-guest-")
    assert "${{ runner.arch }}" in key
    # The pair, contiguously: a bare substring assert would let
    # matrix.flavor_nix_2 stand in for the pair's first member.
    assert "matrix.flavor_nix, matrix.flavor_nix_2" in key
    # No restore-keys fallback: a partial hit pairing a new kernel
    # with an old rootfs would test an image no input set ever
    # produced.
    assert "restore-keys" not in restore["with"]
    build = next(s for s in steps if "msks-build-guest" in s.get("run", ""))
    assert build["if"] == "steps.guest.outputs.cache-hit != 'true'"
    assert "msks-build-guest ${{ matrix.flavor }}" in build["run"]
    imports = next(
        s for s in steps if "test_imagestore.py" in s.get("run", "")
    )
    # The closing guard the x86_64 legs hold: the leg's own
    # flavor's import test is the one that must run — a skip
    # would report green while proving nothing.
    assert "real_built" in imports["run"]
    assert "'${{ matrix.test }} SKIPPED'" in imports["run"]
    assert "if" not in imports


def test_the_non_varying_arch_facts_live_in_the_shared_module() -> None:
    """#1314: the per-arch facts that do not vary by flavor — the
    console device, the dynamic loader's path, and the nested-KVM
    modprobe line — live once in guest-common.nix's archFacts table,
    and every flavor file reads the table instead of re-declaring
    its own copy. The end state of the guest-pipeline dedup for
    the three flavor files: a flavor holds its pins, its genuine
    arch facts, and its extraction stage, and a new flavor is one
    extraction stage plus its pins (the console, the loader, and
    the KVM modprobe come with the shared module). The NixOS
    module's own arch splits (guest-nixos-configuration.nix)
    are the rebuild-side mechanism inside the guest, not flavor
    files — they are out of this table's scope."""
    common = (REPO_ROOT / "nix" / "guest-common.nix").read_text()
    flavors = {
        flavor: (REPO_ROOT / "nix" / flavor).read_text()
        for flavor in (
            "guest-debian.nix",
            "guest-fedora.nix",
            "guest-nixos.nix",
        )
    }
    # The table: one copy of every fact, keyed by uname arch.
    for literal in (
        'console = "ttyS0";',
        'console = "ttyAMA0";',
        'elfLoader = "/lib64/ld-linux-x86-64.so.2";',
        'elfLoader = "/lib/ld-linux-aarch64.so.1";',
        'kvmModprobe = "modprobe kvm-intel || modprobe kvm-amd || true";',
        'kvmModprobe = "modprobe kvm || true";',
    ):
        assert literal in common, literal
    # No flavor re-declares what the table owns: the literal
    # values and the per-arch tables that carried them are gone
    # from every flavor file.
    for flavor, build in flavors.items():
        for stale in (
            'console = "tty',
            "elfLoader =",
            "kvmModprobe =",
            "ttyS0",
            "ttyAMA0",
        ):
            assert stale not in build, (flavor, stale)
    # And every flavor actually reads the shared table — a flavor
    # that dropped the binding would hand mkGuestTail and
    # mkGuestOverlay an unset reference and fail at eval, but the
    # pin keeps the read visible here. The NixOS flavor maps its
    # system triple to the table's uname arch key — a flipped
    # mapping silently looks up the WRONG arch's facts (ttyAMA0
    # baked into an x86_64 image boots with no getty), so the
    # mapping is pinned too.
    for flavor, build in flavors.items():
        assert "guestCommon.archFacts" in build, flavor
    nixos = flavors["guest-nixos.nix"]
    assert 'x86_64-linux = {\n      arch = "x86_64";' in nixos
    assert 'aarch64-linux = {\n      arch = "aarch64";' in nixos


def test_the_cloud_flavors_share_the_overlay_staging() -> None:
    """#1313: the Debian and Fedora overlays build through one
    shared staging module — the toolchain, the pi configuration,
    and the posture files the two overlay bodies carried
    byte-identical — while the genuine deltas stay flavor-owned:
    the unit-name mapping, and the network leg (Debian stages
    systemd-networkd's units and the boot-diet masks; Fedora's
    NetworkManager image needs no leg at all). The NixOS flavor
    reaches the same posture through its configuration, not
    through this module."""
    overlay = (REPO_ROOT / "nix" / "guest-overlay.nix").read_text()
    debian = (REPO_ROOT / "nix" / "guest-debian.nix").read_text()
    fedora = (REPO_ROOT / "nix" / "guest-fedora.nix").read_text()
    nixos_build = (REPO_ROOT / "nix" / "guest-nixos.nix").read_text()
    # Both cloud flavors build their overlay through the shared
    # staging, each passing its own facts and unit-name mapping.
    call = "(pkgs.callPackage ./guest-overlay.nix { }).mkGuestOverlay {"
    assert call in debian
    assert call in fedora
    debian_comment = (
        "# msks: networkd (see 80-msks-egress.network) owns the NIC."
    )
    fedora_comment = "# msks: NetworkManager owns the NIC; no renderer runs."
    # The dropin's comment line is the flavor's own bytes: the
    # string literal survives nixfmt's wrapping intact, so the
    # full line is pinned, not a fragment.
    assert debian_comment in debian
    assert fedora_comment in fedora
    # The shared set: one staging of the toolchain, the pi
    # configuration, and the shared posture files, with the
    # flavor's leg interpolated last.
    for marker in (
        "printf 'msks-guest\\n' > $out/etc/hostname",
        "tar -xzf ${agentNodeTarball}",
        "for home in $out/etc/skel $out/root; do",
        "msks-wait-address.service",
        "99-msks-home-mount.rules",
        "msks-kvm.service",
        "serial-getty@${console}.service.d/autologin.conf",
        "After=${networkService}",
        "'${networkComment}'",
        "${flavorLeg}",
    ):
        assert marker in overlay, marker
    # The network leg stays flavor-owned: Debian stages
    # systemd-networkd's .network unit, its enablement symlinks,
    # and the boot-diet masks; Fedora stages no leg (the module's
    # default empty flavorLeg).
    assert "flavorLeg = ''" in debian
    assert "80-msks-egress.network" in debian
    assert "systemd-networkd.socket" in debian
    assert "apparmor.service" in debian
    assert "flavorLeg" not in fedora
    # The NixOS flavor is not a caller: its posture comes from its
    # own configuration, never through an overlay stage.
    assert "guest-overlay.nix" not in nixos_build


def test_the_extension_bounds_its_single_fetch() -> None:
    """The startup fetch posture (#266 review): one attempt, bounded
    by an abort signal — no retry loop, no sleeps. The environment
    pair is seeded even when the daemon serves no proxy, so the
    fetch, not the shell, discovers the difference; a dropped tap
    must stall pi by at most the bound."""
    ext = (REPO_ROOT / "nix" / "guest-pi-extension.ts").read_text()
    assert "AbortSignal.timeout(1500)" in ext
    assert "setTimeout" not in ext
    assert "for (let attempt" not in ext


def test_the_extension_prints_a_failure_reason() -> None:
    """A non-2xx answer's reason rides the failure line (#375):
    the FastAPI `detail` key first, the OpenAI error shape second,
    plain text as the fallback — collapsed and capped above the
    proxy's own longest detail so the recovery text a rotated
    credential gets is printed whole, not amputated."""
    ext = (REPO_ROOT / "nix" / "guest-pi-extension.ts").read_text()
    assert "parsed.detail ?? parsed.error?.message" in ext
    assert ".slice(0, 320)" in ext
    # The cap composes with the proxy's 401 detail: the recovery
    # text must fit under it whole.
    src = (
        REPO_ROOT / "src" / "msks" / "msks" / "llm" / "proxy.py"
    ).read_text()
    block = re.search(r"detail=\((.*?)\),\n", src, re.S)
    assert block is not None  # the proxy's 401 detail names itself
    block = block.group(1)
    detail = ast.literal_eval("(" + block + ")")
    assert isinstance(detail, str), (
        "the proxy's 401 detail must be one string — a tuple "
        "serializes to a JSON array the extension's string check "
        "silently drops"
    )
    assert len(detail) < 320, (
        f"the proxy's 401 detail is {len(detail)} chars — the "
        "extension caps its print at 320; shorten the detail or "
        "raise the cap together"
    )


def load_integrity_table():
    """The integrity table the patcher consumes, as the tests use
    it: the JSON file in nix/."""
    spec = importlib.util.spec_from_file_location(
        "pi_shrinkwrap_patch", REPO_ROOT / "nix" / "pi-shrinkwrap-patch.py"
    )
    assert spec is not None and spec.loader is not None  # the script exists
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    table = mod.load_missing(
        REPO_ROOT / "nix" / "pi-shrinkwrap-integrity.json"
    )
    return mod, table


def test_the_shrinkwrap_patch_pins_every_gap_by_name() -> None:
    """The injector (#266 review): every MISSING name takes its
    sha512, scoped and nested package keys resolve to their
    package names, entries that already carry integrity are left
    alone, and the guard the caller checks counts names — a
    duplicate of one sibling cannot mask another."""
    mod, table = load_integrity_table()

    lock = {
        "packages": {
            "": {"name": "pi-coding-agent"},
            "node_modules/@earendil-works/pi-telemetry": {
                "resolved": "https://registry.example/pi-telemetry.tgz",
            },
            "node_modules/chalk/node_modules/@earendil-works/pi-tui": {
                "resolved": "https://registry.example/pi-tui.tgz",
            },
            "node_modules/@earendil-works/pi-ai": {
                "resolved": "https://registry.example/pi-ai.tgz",
                "integrity": "sha512-alreadythere",
            },
            "node_modules/chalk": {"resolved": "https://x/y"},
        }
    }
    patched = mod.patch_lock(lock, table)
    # The nested key resolved to its package name; the
    # already-pinned entry stayed untouched.
    assert patched == {
        "@earendil-works/pi-telemetry",
        "@earendil-works/pi-tui",
    }
    assert (
        lock["packages"]["node_modules/@earendil-works/pi-telemetry"][
            "integrity"
        ]
        == "sha512-" + table["@earendil-works/pi-telemetry"]
    )
    nested = lock["packages"][
        "node_modules/chalk/node_modules/@earendil-works/pi-tui"
    ]
    assert nested["integrity"] == "sha512-" + table["@earendil-works/pi-tui"]
    already = lock["packages"]["node_modules/@earendil-works/pi-ai"]
    assert already["integrity"] == "sha512-alreadythere"
    # Names the table still expects fail loudly.
    assert patched != set(table)


def test_the_shrinkwrap_patch_rebases_the_install_lock_root() -> None:
    """The install lock's root is the pi.dev installer wrapper
    whose sole dependency is the agent (#616); the offline build
    wants the agent itself as the root. The rebase rebuilds the
    root entry from the agent's manifest and drops the agent's
    registry self-entry — the package at the root is the one
    being built, not a dependency of itself."""
    mod, _table = load_integrity_table()

    lock = {
        "name": "@earendil-works/pi-coding-agent-install",
        "version": "9.9.9-fixture",
        "packages": {
            "": {
                "name": "@earendil-works/pi-coding-agent-install",
                "dependencies": {
                    "@earendil-works/pi-coding-agent": "9.9.9-fixture"
                },
            },
            "node_modules/@earendil-works/pi-coding-agent": {
                "version": "9.9.9-fixture",
                "resolved": "https://registry.example/pi-coding-agent.tgz",
            },
            "node_modules/chalk": {"resolved": "https://x/y"},
        },
    }
    pkg = {
        "name": "@earendil-works/pi-coding-agent",
        "version": "9.9.9-fixture",
        "license": "MIT",
        "engines": {"node": ">=22.19.0"},
        "dependencies": {"chalk": "5"},
        "overrides": {"protobufjs": "7.6.6"},
    }
    assert mod.rebase_lock_root(lock, pkg) is True
    root = lock["packages"][""]
    assert root["name"] == "@earendil-works/pi-coding-agent"
    assert root["dependencies"] == {"chalk": "5"}
    assert root["engines"] == {"node": ">=22.19.0"}
    assert lock["name"] == "@earendil-works/pi-coding-agent"
    # The manifest's overrides ride into the rebuilt root — the
    # lock's resolutions already reflect them, and npm's own root
    # entries carry them (#617 review).
    assert root["overrides"] == {"protobufjs": "7.6.6"}
    # The self-entry is gone; the sibling entries stay.
    assert (
        "node_modules/@earendil-works/pi-coding-agent" not in lock["packages"]
    )
    assert "node_modules/chalk" in lock["packages"]


def test_the_shrinkwrap_patch_guards_the_pin_pairing() -> None:
    """A self-entry whose version disagrees with the manifest's
    names the drifted bump at patch time (#617 review): the
    tarball pin and the install-lock pin must move together, and
    the mismatch must not survive into npm's own downstream
    error."""
    mod, _table = load_integrity_table()

    lock = {
        "packages": {
            "": {"name": mod.INSTALL_ROOT_NAME},
            mod.SELF_ENTRY: {"version": "9.8.9-fixture"},
        }
    }
    pkg = {
        "name": "@earendil-works/pi-coding-agent",
        "version": "9.9.9-fixture",
        "dependencies": {},
    }
    try:
        mod.rebase_lock_root(lock, pkg)
    except SystemExit as exc:
        assert "9.8.9-fixture" in str(exc) and "9.9.9-fixture" in str(exc)
    else:
        raise AssertionError("the version drift passed silently")


def test_the_shrinkwrap_patch_leaves_an_agent_rooted_lock_alone() -> None:
    """A lock whose root already names the agent — a future
    upstream that ships its own lock again — passes through the
    rebase untouched."""
    mod, _table = load_integrity_table()

    lock = {"packages": {"": {"name": "@earendil-works/pi-coding-agent"}}}
    pkg = {"name": "@earendil-works/pi-coding-agent"}
    assert mod.rebase_lock_root(lock, pkg) is False
    assert lock == {
        "packages": {"": {"name": "@earendil-works/pi-coding-agent"}}
    }


def test_the_shrinkwrap_patch_strips_dev_dependencies() -> None:
    """The package.json half (#266 review): devDependencies go, the
    rest of the manifest stays byte-identical in content."""
    mod, _table = load_integrity_table()

    pkg = {
        "name": "pi-coding-agent",
        "devDependencies": {"vitest": "^4"},
        "dependencies": {"chalk": "5"},
    }
    assert mod.strip_dev_dependencies(pkg) is True
    assert pkg == {"name": "pi-coding-agent", "dependencies": {"chalk": "5"}}
    assert mod.strip_dev_dependencies(pkg) is False


def test_the_shrinkwrap_patch_values_are_valid_sha512() -> None:
    """Every injected integrity value is well-formed base64 that
    decodes to 64 bytes (#267 review follow-up): a truncated value
    passes the opaque string tests above and fails only inside
    nix's npm cache insert, on CI, far from the cause."""
    import base64
    import json as _json

    table = _json.loads(
        (REPO_ROOT / "nix" / "pi-shrinkwrap-integrity.json").read_text()
    )
    assert table
    for name, value in table.items():
        raw = base64.b64decode(value, validate=True)
        assert len(raw) == 64, name
