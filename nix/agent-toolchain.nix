# The agent toolchain shared by both guest images (#266, #268):
# the digest-pinned upstream artifacts and the offline builds,
# factored out of the Debian image when the NixOS image came to
# ship the same tools. One file owns every pin, so a bump moves
# all images together.
#
# The derivations are pin-agnostic about staging: pi builds
# into the per-user managed install the pi.dev installer's own
# layout defines (#1428), Claude Code into the per-user
# native install its own updater owns (#1429) — the versioned
# binary under `~/.local/share/claude/versions` with the
# `~/.local/bin/claude` launcher — and herdr into the per-user
# install its own updater owns (#1430) — the static binary at
# `~/.local/bin/herdr` with its license beside it — all staged
# into `/etc/skel` and `/root` by every image. Node is
# the one pin each image owns separately: the Debian and Fedora
# images stage the official standalone tarball (Debian's own
# Node is older than pi's engines floor), while the NixOS image
# uses nixpkgs' Node — the platform's own packaging where it
# exists is the rule, and on NixOS it exists.
#
# Everything here stays pure derivations: pi's dependency closure
# is prefetched against its shrinkwrap (npmDepsHash) and installed
# offline, and no build step runs Node or npm scripts.
{
  lib,
  pkgs,
  # The guest's architecture, uname machine names (#637): herdr
  # and Claude Code ship one native binary per architecture, and
  # the pins select the guest's own. The default follows the
  # evaluating host, matching guest-debian.nix's rule.
  arch ? builtins.head (lib.splitString "-" pkgs.stdenv.hostPlatform.system),
}:

let
  # The pi pin's version (#1428): one name for the registry
  # tarball, the offline build's version, and the managed
  # release the per-user install stages — they move together.
  piVersion = "1.8.0";

  # The registry tarball behind the pi pin itself. The published
  # tarball ships dist/ prebuilt and no lock: the lock the offline
  # build needs is the install lock below.
  piTarball = pkgs.fetchurl {
    url =
      "https://registry.npmjs.org/@earendil-works/pi-coding-agent/-/"
      + "pi-coding-agent-${piVersion}.tgz";
    hash = "sha256-MrC6bcFRpMo+9GOE56YoNd9aeF90+BugzxHXvipdtrw=";
  };

  # The pi pin's lock (#616): upstream stopped shipping a
  # shrinkwrap inside the tarball, but keeps the pi.dev
  # installer's lock root in the monorepo — a package-lock.json
  # that pins the agent's whole runtime closure, digest-pinned to
  # the pin's own tag; the patch step rebases the lock's root onto
  # the agent itself (the installer's root shape is not a build
  # root).
  piInstallLock = pkgs.fetchurl {
    url =
      "https://raw.githubusercontent.com/earendil-works/pi/"
      + "v${piVersion}/packages/coding-agent/install-lock/package-lock.json";
    hash = "sha256-miTr/Ry0ecjTovwlXi362Q9/iS1eXpKCADhoGOcFmo8=";
  };

  # The herdr pin (#266): the terminal workspace manager for AI
  # coding agents (herdr.dev), as the pinned release's static
  # build for the guest's architecture — a digest-pinned upstream
  # artifact, needing nothing from the image beyond the file
  # itself.
  herdrPins = {
    x86_64 = {
      asset = "herdr-linux-x86_64";
      hash = "sha256-FNnovItKngEY13wyJm921GHwm0A0LrI3UpYL2J9Zkp0=";
    };
    aarch64 = {
      asset = "herdr-linux-aarch64";
      hash = "sha256-F9dTby2lCFlSNoDvJ53/ysjkojX05G/o2mwuxEFBiXw=";
    };
  };
  herdrPin =
    herdrPins.${arch} or (throw "herdr carries no pin for guest arch '${arch}'");
  agentHerdrBinary = pkgs.fetchurl {
    url =
      "https://github.com/ogulcancelik/herdr/releases/download/"
      + "v0.9.5/${herdrPin.asset}";
    hash = herdrPin.hash;
  };

  # herdr's license, pinned to the same tag the binary came from:
  # Apache-2.0 wants the notice to travel with redistribution, and
  # the release binary alone carries none.
  agentHerdrLicense = pkgs.fetchurl {
    url =
      "https://raw.githubusercontent.com/ogulcancelik/herdr/" + "v0.9.5/LICENSE";
    hash = "sha256-xx0jnfkXJvxRnG63LTGOxlggYnIysveWIZ6H3PNdCrQ=";
  };

  # The Claude Code pin's version (#1429): one name for the
  # registry tarball and the file the per-user native install
  # stages under `~/.local/share/claude/versions` — they move
  # together, and the updater's own version comparison reads the
  # file's name.
  claudeVersion = "2.1.332";

  # The Claude Code pin (#266, #1429): the platform package for
  # the guest's architecture, digest-pinned. The package holds
  # the whole tool — the native binary the per-user install below
  # stages as the versioned file — and the build pins nothing
  # else: the npm wrapper package (the bin stub and the
  # postinstall that links the platform binary over it) is
  # npm-install machinery the native binary never runs, and the
  # pure derivation has no use for it.
  claudePins = {
    x86_64 = {
      package = "claude-code-linux-x64";
      hash = "sha256-HIny8eC+6TdCz/jekYH8B8cCzgZR8Ukrs7l0h9OoSvE=";
    };
    aarch64 = {
      package = "claude-code-linux-arm64";
      hash = "sha256-FxoV8RkvQRCU9gamYC0RYX4g1pmEcz3tKnnoXZ9cwjY=";
    };
  };
  claudePin =
    claudePins.${arch}
      or (throw "Claude Code carries no pin for guest arch '${arch}'");
  agentClaudeBinary = pkgs.fetchurl {
    url =
      "https://registry.npmjs.org/@anthropic-ai/${claudePin.package}/-/"
      + "${claudePin.package}-${claudeVersion}.tgz";
    hash = claudePin.hash;
  };

  # The pi pin's source (#266, #616): the registry tarball plus
  # the install lock's package-lock.json, with the lock's
  # integrity gaps closed and its root rebased onto the agent,
  # ready for the offline npm build. nix/pi-shrinkwrap-patch.py
  # (unit-tested in test_guestassets.py) does the closing and the
  # rebasing — it also strips the devDependencies the pruned lock
  # no longer carries.
  patchedPiSource =
    pkgs.runCommand "pi-coding-agent-src"
      {
        nativeBuildInputs = [
          pkgs.gnutar
          pkgs.python3
        ];
      }
      ''
        set -eu
        mkdir -p $out
        tar -xzf ${piTarball} -C $out --strip-components=1
        chmod -R u+w $out
        install -D -m 0644 ${piInstallLock} $out/package-lock.json
        python3 ${./pi-shrinkwrap-patch.py} \
          $out/package-lock.json $out/package.json \
          ${./pi-shrinkwrap-integrity.json}
      '';

  # The pi pin (#266): the npm package built offline from its own
  # shrinkwrap — npmDepsHash pins the whole dependency closure, so
  # the build is reproducible and no network touches the sandbox.
  # The output is the npm tree the per-user managed install below
  # stages; pi's shebangs carry `env node` — a workspace's PATH
  # must hold Node wherever pi is reachable.
  piPackage = pkgs.buildNpmPackage {
    pname = "pi-coding-agent";
    version = piVersion;
    src = patchedPiSource;
    npmDepsHash = "sha256-t82NONij1PHt+acGahdIegQw+UQp7fzeilZzyxugbP0=";
    # The published package ships dist/ prebuilt; there is nothing
    # to compile.
    buildPhase = ''
      runHook preBuild
      runHook postBuild
    '';
    installPhase = ''
      runHook preInstall
      mkdir -p $out/lib/node_modules/pi-coding-agent
      cp -r ./. $out/lib/node_modules/pi-coding-agent/
      runHook postInstall
    '';
    # stdenv's fixup patchShebangs rewrites `env node` (and `env
    # bash`) shebangs into BUILD-time store paths — paths no guest
    # carries, and a rewrite that otherwise drags the build Node in
    # as a phantom runtime dependency. Sweep every touched file
    # back to the portable `env` form (the interpreter's basename
    # is the whole difference: every image that can reach these
    # tools has Node and bash on its login PATH by construction),
    # then fail the build if any store interpreter survives — the
    # #36 bug class: an upstream layout change must fail here,
    # not a workspace's first `pi`.
    postFixup = ''
      # grep exits nonzero when a batch finds nothing, and the
      # builder runs pipefail: a find|xargs|grep line would die on
      # the first all-negative batch. Read the matches through a
      # process substitution instead, with the no-match exit
      # absorbed.
      while IFS= read -r -d "" f; do
        sed -i '1s|^#!/nix/store/\([^ ]*/\([^/]*\)\)$|#!/usr/bin/env \2|' "$f"
      done < <(grep -rlZ '^#!/nix/store/' "$out" || true)
      left=$(grep -rl '^#!/nix/store/' "$out" || true)
      straylinks=$(find "$out" -type l -lname '/nix/store*' || true)
      if [ -n "$left" ] || [ -n "$straylinks" ]; then
        echo "$left" "$straylinks" >&2
        echo "pi tree still carries build-time store interpreters or links" >&2
        exit 1
      fi
    '';
  };

  # The per-user managed pi install (#1428): the layout the
  # pi.dev installer leaves behind for one user, assembled from
  # the same pinned piPackage tree the build already produces.
  # Every image stages this tree into `/etc/skel` (every
  # identity-seeded login user copies the skeleton at useradd -m)
  # and into `/root` (root seeds no skeleton), with `~/.local/bin`
  # on every login PATH. That layout is the one `pi update`
  # rewrites in place without root — the system-wide staging it
  # replaces refused the update for the workspace user and
  # failed at npm's EEXIST under sudo, and a nix-store copy is
  # read-only even for root. The sh launcher is the installer's
  # own script, copied verbatim: it resolves its own symlink
  # (`~/.local/bin/pi`), reads the managed root's current-version
  # file, execs the release tree's `.bin/pi`, and exports
  # PI_MANAGED_INSTALL_ROOT — the variable pi's updater keys on.
  # The release tree nests the pinned package at
  # `node_modules/@earendil-works/pi-coding-agent` with its
  # dependency node_modules inside, a resolution layout npm's ci
  # would flatten; the launcher's `.bin` link points into it, and
  # an update installs its own release beside it and prunes this
  # one. The marker carries no entrypoint (pi treats it as
  # optional); the installer rewrites marker and launcher, with
  # the entrypoint of its own PATH link, on the first real
  # install staged over this one.
  piManagedUserInstall = pkgs.runCommand "agent-pi-user-install" { } ''
    set -eu
    mods=$out/.pi/agent/install/releases/${piVersion}/node_modules
    mkdir -p $mods/@earendil-works $mods/.bin
    cp -r ${piPackage}/lib/node_modules/pi-coding-agent \
      $mods/@earendil-works/pi-coding-agent
    ln -s \
      ../@earendil-works/pi-coding-agent/dist/bundle/cli.js \
      $mods/.bin/pi
    install -D -m 0755 ${./guest-pi-launcher.sh} \
      $out/.pi/agent/bin/pi
    install -D -m 0644 ${./guest-pi-managed-install.json} \
      $out/.pi/agent/install/managed-install.json
    printf '%s\n' '${piVersion}' \
      > $out/.pi/agent/install/current-version
    mkdir -p $out/.local/bin
    ln -s ../../.pi/agent/bin/pi $out/.local/bin/pi
    # The contract the launcher and pi's updater both walk:
    # the release bin resolves through its link, and the
    # current-version file names a release dir that exists.
    test -x $out/.pi/agent/bin/pi
    test -x $out/.local/bin/pi
    test -x $mods/.bin/pi
    test -d \
      $out/.pi/agent/install/releases/"$(cat $out/.pi/agent/install/current-version)"
  '';

  # The per-user Claude Code install (#1429): the layout the
  # tool's own native installer and updater leave behind for one
  # user, assembled from the pinned platform binary. Every image
  # stages this tree into `/etc/skel` (every identity-seeded
  # login user copies the skeleton at useradd -m) and into
  # `/root`, with `~/.local/bin` on every login PATH — the same
  # delivery the per-user pi install rides (#1428). The versions
  # directory is the one `claude update` writes a newer self into
  # and prunes old versions from, and the launcher is the link it
  # re-points at the new version, so the staged tree is exactly
  # the install the updater manages: an update lands beside the
  # pinned version, without root, the same `pi update` story. The
  # launcher link is RELATIVE (the installer's own is absolute):
  # a skeleton copy lands in any user's home, and the link must
  # resolve there, not in the home the installer ran under.
  claudeUserInstall =
    pkgs.runCommand "agent-claude-user-install"
      { nativeBuildInputs = [ pkgs.gnutar ]; }
      ''
        set -eu
        mkdir -p $out/.local/share/claude/versions $out/.local/bin
        tar -xzf ${agentClaudeBinary} -C . --strip-components=1
        install -m 0755 claude \
          $out/.local/share/claude/versions/${claudeVersion}
        ln -s ../share/claude/versions/${claudeVersion} \
          $out/.local/bin/claude
        # The contract the launcher and the updater both walk: the
        # launcher resolves through its link, and the versions
        # directory holds the file named for the pin.
        test -x $out/.local/share/claude/versions/${claudeVersion}
        test -x $out/.local/bin/claude
        test \
          "$(readlink $out/.local/bin/claude)" \
          = ../share/claude/versions/${claudeVersion}
      '';

  # The NixOS-side per-user Claude Code (#1429): the same staged
  # tree with the platform binary's ELF interpreter pointed at
  # nixpkgs' glibc. The binary as published wants
  # /lib64/ld-linux-x86-64.so.2, and a stock NixOS answers that
  # path with a refusal, not a loader: activation materializes
  # /lib64 as nixpkgs' stub-ld, which exits 127 with a "NixOS
  # cannot run dynamically linked executables" message (verified
  # on the booted guest: a self Claude's own updater downloads —
  # which carries the published interpreter — lands in the
  # versions directory, re-points the launcher, and then fails to
  # exec exactly so, while the staged pin beside it keeps
  # running). That is the tool's own behavior on NixOS, not the
  # staging's; the staged pin keeps the patch so what the image
  # ships runs. The binary needs nothing beyond glibc, so once
  # the loader resolves it runs.
  claudeUserInstallLoaderPatched =
    pkgs.runCommand "agent-claude-user-install-nixos"
      {
        loader = pkgs.stdenv.cc.bintools.dynamicLinker;
        nativeBuildInputs = [ pkgs.patchelf ];
      }
      ''
        set -eu
        cp -a ${claudeUserInstall}/. $out/
        chmod -R u+w $out
        patchelf --set-interpreter "$loader" \
          $out/.local/share/claude/versions/${claudeVersion}
      '';

  # The per-user herdr install (#1430): the pinned release's
  # static binary at `~/.local/bin/herdr`, with its license
  # beside it — the layout `herdr update` owns. herdr's updater
  # keeps no version directory and no launcher: it downloads the
  # new binary into the running executable's own directory and
  # renames it over the old file, so the staged binary IS the
  # install, the user's to replace, and a write bit on the file
  # is part of the contract (the image's staging restores it:
  # the store copy read-only mode never reaches a home). The
  # binary is static — each flavor's battery asserts no
  # interpreter — so one tree serves every guest, the NixOS leg
  # included, with no loader or interpreter question at all.
  herdrUserInstall = pkgs.runCommand "agent-herdr-user-install" { } ''
    set -eu
    install -D -m 0755 ${agentHerdrBinary} $out/.local/bin/herdr
    install -D -m 0644 ${agentHerdrLicense} \
      $out/.local/share/doc/herdr/LICENSE
    # The contract the updater walks: the binary on the PATH
    # dir, executable as-is, with its license beside it.
    test -x $out/.local/bin/herdr
    test -f $out/.local/share/doc/herdr/LICENSE
  '';

in
{
  inherit
    claudeUserInstall
    claudeUserInstallLoaderPatched
    claudeVersion
    herdrUserInstall
    piManagedUserInstall
    piVersion
    ;
}
