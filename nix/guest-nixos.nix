# The NixOS workspace guest image (#250).
#
# Second catalog image beside the Debian one: the kernel, initrd,
# and rootfs come from a NixOS system evaluated against the same
# pinned nixpkgs the devenv shell uses (the spike-205 pattern), so
# the guest's packages — console helper, cloud-init, sshd, rsync —
# are built by nixpkgs instead of fetched as Debian artifacts.
# Packaged into the same containerDisk archive contract
# (boot/vmlinuz, boot/initrd.img, disk/rootfs.ext4, disk/image.json
# schema 2) and registered under the `nixos` catalog name. The
# daemon takes no new machinery: every NixOS-vs-Debian difference
# the daemon acts on is declared in image.json (the capabilities),
# never keyed off the image's name.
#
# The rootfs carries the system closure under /nix/store with no
# virtiofs store share and no host store dependency: the image
# boots on any host that imports it. Since #274 it also carries a
# live nix: the closure is registered in a store database
# (`nix-store --load-db` over the closure info, the make-disk-image
# pattern), root's channel profile points at the pinned nixpkgs
# source the build itself used, and /etc/nixos/configuration.nix
# imports the very module this file evaluates — so `nixos-rebuild
# switch` inside a workspace re-evaluates the shipped configuration
# and activates the new system. Rebuilds persist across
# stop/start: the boot cmdline names the system profile
# (/nix/var/nix/profiles/system/init), an activation-maintained
# indirection the image's own profile seeds — no daemon change,
# no bootloader. The VMM still boots the image's frozen kernel and
# initrd, so a rebuilt system's new kernel takes effect only
# through a new image; userspace changes apply fully on reboot.
#
# A NixOS image needs no inode-metadata story (the Debian build
# records and restores every distro inode's mode/uid/gid):
# activation materializes /etc, /var, and the setuid wrappers on
# each workspace's own overlay at boot, so the image ships
# root:root everywhere and carries no setuid bits at all.
#
#   $out/vmlinux            - the NixOS kernel (bzImage; named
#                             "vmlinux" to match the
#                             TEST_VMLINUX contract;
#                             guest-manifest.json records the
#                             actual format).
#   $out/initrd             - NixOS stage-1, gzip, virtio-trimmed.
#   $out/rootfs.ext4        - the system closure as a fresh ext4
#                             image: the pristine base each
#                             workspace's overlay copies on write
#                             from (#14); guests mount it rw.
#   $out/guest-manifest.json - artifact names + the boot cmdline.
#   $out/workspace-nixos-<version>.tar - the catalog archive.
#
# Evaluate through the msks-build-guest script (`msks-build-guest
# nixos`); it pins nixpkgs to the devenv.lock revision.
#
# The pack tail — the fakeroot ext4 pack, the boot tree, the
# containerDisk archive, and the final output — is shared with the
# Debian and Fedora builds: nix/guest-common.nix (#1312) owns it,
# and this file hands it the extraction's record.
{
  lib,
  pkgs,
  # The guest's system triple; the default follows the evaluating
  # host so a bare build produces an image bootable there, and the
  # pinned attrs in guest.nix serve the channel legs (#637, #638).
  system ? pkgs.stdenv.hostPlatform.system,
}:

let
  # The per-arch facts (#637): the uname machine name the
  # manifest records and the container config's own arch
  # vocabulary. The console device does not vary by flavor, so
  # it comes from the shared module's table (#1314, sharedFacts
  # below). The kernel file's name comes from nixpkgs' own
  # per-platform pick below (bzImage on x86_64, Image on
  # aarch64).
  archFacts = {
    x86_64-linux = {
      arch = "x86_64";
      containerArch = "amd64";
    };
    aarch64-linux = {
      arch = "aarch64";
      containerArch = "arm64";
    };
  };
  facts =
    archFacts.${system}
      or (throw "guest system '${system}' carries no NixOS fact set");

  # The shared pack tail (#1312): the fakeroot ext4 pack, the
  # boot tree, the containerDisk archive, and the final guest
  # output — one module instead of the three drifting copies the
  # flavor files carried. NixOS hands it the record below.
  guestCommon = pkgs.callPackage ./guest-common.nix { };

  # The per-arch facts the shared module owns (#1314): the
  # console device — identical in every flavor, so one table in
  # guest-common.nix serves them all (this flavor reads its uname
  # arch through facts above).
  sharedFacts = guestCommon.archFacts.${facts.arch};

  # First-boot provisioning (#41): the seed-disk consumer is
  # NixOS's own cloud-init (nixpkgs builds it) — the declared
  # provisioner stays cloud-init, and the create-time contract
  # matches the Debian image exactly.
  imageProvisioner = "cloud-init";

  imageName = "nixos";

  # The /etc/nixos entry point (#274): imports the module the
  # image itself evaluated. The module and its package files ship
  # beside it in the rootfs tree below — a workspace rebuild
  # evaluates exactly what the image
  # build did. The _module.args line (#433): the module declares
  # the imageBuild marker (the flag its CA assertion switches on)
  # as a module argument, and the rebuild-side evaluation supplies
  # it here — false, the runtime answer. Without it, the module
  # system resolves the unprovided argument through _module.args,
  # finds nothing, and the rebuild dies at `attribute 'imageBuild'
  # missing` — the #427 fold unit on main shipped exactly that.
  configurationEntry = pkgs.writeText "configuration.nix" ''
    # The msks workspace's system configuration, as shipped by the
    # image build (#274). This file imports the same module the
    # image was built from; edit the module (or add settings here)
    # and run `sudo nixos-rebuild switch` to activate them.
    { ... }:
    {
      _module.args.imageBuild = false;
      imports = [ ./nix/guest-nixos-configuration.nix ];
    }
  '';

  nixos =
    (import (pkgs.path + "/nixos/lib/eval-config.nix") {
      inherit system;
      # The module (the same file the guest's rebuild imports)
      # plus the image-build marker (#427), which ships nowhere.
      # eval-config directly, not nixos/default.nix — the wrapper
      # nests a list configuration one level deep. The marker lets
      # the module's assertion refuse an image built on a host
      # that carries /etc/msks/interceptor-ca.crt — evaluation
      # reads that path at rebuild time in the guest (after the
      # seed staged it), and an image-build host carrying it would
      # fold a foreign CA into every guest's trust store.
      #
      # The aarch64 guest runs nixpkgs' stock 4K-page kernel
      # (#1371): the binary cache serves that kernel, so the image
      # build downloads it instead of compiling it. Nested KVM
      # inside the guest initializes where the guest's page size is
      # the host's or larger (#635's Stage-2 scoping). The hosts
      # that boot workspaces run 4K stock kernels, except the
      # Asahi class (which #649 keeps from booting workspaces at
      # all) and any host whose operator chose a 16K kernel.
      modules = [
        ./guest-nixos-configuration.nix
        { _module.args.imageBuild = true; }
      ];
    }).config;

  toplevel = nixos.system.build.toplevel;
  kernel = nixos.boot.kernelPackages.kernel;
  kernelFile = nixos.system.boot.loader.kernelFile;
  initrd = "${nixos.system.build.initialRamdisk}/initrd";
  kernelVersion = kernel.modDirVersion;

  # The pinned nixpkgs source as the guest-side input (#274): the
  # same revision the image was built from, staged the channel way
  # (make-disk-image's channelSources pattern) so <nixpkgs>
  # resolves for workspace rebuilds without a network. The
  # .version-suffix matches what the image build itself evaluated,
  # so `nixos-version` reports the same string after a rebuild.
  channelSources =
    pkgs.runCommand "nixos-${nixos.system.nixos.version}"
      {
        preferLocalBuild = true;
      }
      ''
        mkdir -p "$out"
        cp -prd ${pkgs.path} "$out"/nixos
        chmod -R u+w "$out"/nixos
        echo -n ${nixos.system.nixos.versionSuffix} > "$out"/nixos/.version-suffix
        ln -s nixos "$out"/nixpkgs
      '';

  # Catalog identity: the NixOS release plus the toplevel's short
  # hash — the release label alone (26.05pre…) stays constant across
  # months of pin bumps while the closure changes, and two different
  # builds must never share a name:version in the catalog.
  imageVersion =
    let
      toplevelHash = builtins.substring 0 8 (
        lib.head (lib.splitString "-" (baseNameOf (toString toplevel)))
      );
    in
    "${nixos.system.nixos.version}-${toplevelHash}";

  # Same boot shape as the Debian image plus the stage-2 init:
  # NixOS's own init must be named on the cmdline (there is no
  # bootloader to encode it), and it goes through the system
  # profile (#274) — the activation-maintained indirection a
  # `nixos-rebuild switch` re-points — so a rebuilt system, not
  # the image's frozen toplevel, boots after a workspace
  # stop/start. The store path itself resolves INSIDE the guest's
  # rootfs: the archive is self-contained on any host that
  # imports it.
  kernelCmdline = "console=${sharedFacts.console} root=/dev/vda rootfstype=ext4 rw init=/nix/var/nix/profiles/system/init";

  # The system closure plus the channel source, resolved by nix:
  # store-paths lists every path stage-2 activation, the units,
  # and the guest-side rebuild need.
  closureInfo = pkgs.closureInfo {
    rootPaths = [
      toplevel
      channelSources
    ];
  };

  # The NixOS root tree: the closure under /nix/store, the
  # registered store database, the nix profiles, and /etc/nixos;
  # activation materializes everything else (/etc, /var, the
  # wrappers) on the workspace's own overlay at boot.
  nixosRoot =
    pkgs.runCommand "msks-nixos-root"
      {
        inherit
          closureInfo
          toplevel
          channelSources
          configurationEntry
          ;
        guestConfiguration = ./guest-nixos-configuration.nix;
        agentToolchainFile = ./agent-toolchain.nix;
        piExtensionFile = ./guest-pi-extension.ts;
        # The screenshot extension (#1197) is a directory: the pi
        # entry (index.ts), the pi-free capture module beside it,
        # and the package.json that marks them ES modules.
        piScreenshotDir = ./guest-pi-screenshot;
        piSettingsFile = ./guest-pi-settings.json;
        # The per-user managed install's pieces (#1428): the
        # launcher script and the managed-install marker, both
        # inputs agent-toolchain.nix interpolates.
        piLauncherFile = ./guest-pi-launcher.sh;
        piManagedMarkerFile = ./guest-pi-managed-install.json;
        shrinkwrapPatchFile = ./pi-shrinkwrap-patch.py;
        shrinkwrapTableFile = ./pi-shrinkwrap-integrity.json;
        # binutils: readelf for the claude linkage guard below;
        # nix + sqlite: the store-db registration.
        nativeBuildInputs = [
          pkgs.gnutar
          pkgs.binutils
          pkgs.nix
          pkgs.sqlite
        ];
      }
      ''
        set -eu
        root=root-tree
        mkdir -p "$root"/nix/store \
          "$root"/{boot,dev,etc,home,proc,root,run,srv,sys,tmp,var}
        while read -r p; do
          cp -a "$p" "$root"/nix/store/
        done < "$closureInfo"/store-paths

        # The store database (#274): every shipped path registered
        # valid, so the guest's nix answers `nix-store -q
        # --references` and a rebuild reuses the shipped closure
        # instead of refetching it. The load runs against a
        # scratch state dir and the finished db lands in the tree;
        # registrationTime is zeroed and the file vacuumed, and a
        # second load of the same input must hash identically —
        # the build stays deterministic (a nix change that stamped
        # other build-time state into the db fails here, not as a
        # reproducibility mystery later).
        state1=$(pwd)/nix-state-1
        state2=$(pwd)/nix-state-2
        NIX_STATE_DIR="$state1" nix-store --load-db < "$closureInfo"/registration
        sqlite3 "$state1"/db/db.sqlite \
          'update ValidPaths set registrationTime = 0; vacuum;'
        NIX_STATE_DIR="$state2" nix-store --load-db < "$closureInfo"/registration
        sqlite3 "$state2"/db/db.sqlite \
          'update ValidPaths set registrationTime = 0; vacuum;'
        test "$(sha256sum < "$state1"/db/db.sqlite | cut -d' ' -f1)" \
          = "$(sha256sum < "$state2"/db/db.sqlite | cut -d' ' -f1)"
        mkdir -p "$root"/nix/var/nix/db
        cp "$state1"/db/db.sqlite "$root"/nix/var/nix/db/db.sqlite

        # The nix profiles (#274), in the exact shape nix-env
        # leaves: a generation symlink to the store, the profile
        # symlink to the generation. `system` is the init the
        # kernel cmdline names (nixos-rebuild switch re-points
        # it); root's `channels` is the baked pin the default
        # NIX_PATH resolves <nixpkgs> through. gcroots/profiles
        # keeps a guest-run nix-collect-garbage from collecting
        # the live system, and root's .nix-defexpr/channels gives
        # <nixpkgs> a fallback for shells sudo reset the session
        # NIX_PATH out of.
        mkdir -p "$root"/nix/var/nix/profiles/per-user/root \
          "$root"/nix/var/nix/gcroots "$root"/root/.nix-defexpr
        ln -s "$toplevel" "$root"/nix/var/nix/profiles/system-1-link
        ln -s system-1-link "$root"/nix/var/nix/profiles/system
        ln -s "$channelSources" \
          "$root"/nix/var/nix/profiles/per-user/root/channels-1-link
        ln -s channels-1-link \
          "$root"/nix/var/nix/profiles/per-user/root/channels
        ln -s /nix/var/nix/profiles "$root"/nix/var/nix/gcroots/profiles
        ln -s /nix/var/nix/profiles/per-user/root/channels \
          "$root"/root/.nix-defexpr/channels

        # /etc/nixos (#274): configuration.nix plus the import
        # chain it pulls — the module, its package files, and the
        # shrinkwrap pair the toolchain build reads — every file
        # from nix/, none from src/. The repo layout
        # under /etc/nixos is what keeps the module's relative
        # imports resolving identically at image build and inside
        # a rebuilt workspace. Store inputs carry their hash
        # basenames, so each copy names its destination; the
        # u+w pass leaves the files editable for a workspace
        # user's own rebuild edits.
        mkdir -p "$root"/etc/nixos/nix
        cp "$configurationEntry" "$root"/etc/nixos/configuration.nix
        cp "$guestConfiguration" \
          "$root"/etc/nixos/nix/guest-nixos-configuration.nix
        cp "$agentToolchainFile" \
          "$root"/etc/nixos/nix/agent-toolchain.nix
        cp "$piExtensionFile" \
          "$root"/etc/nixos/nix/guest-pi-extension.ts
        cp -r "$piScreenshotDir" \
          "$root"/etc/nixos/nix/guest-pi-screenshot
        cp "$piSettingsFile" \
          "$root"/etc/nixos/nix/guest-pi-settings.json
        cp "$piLauncherFile" \
          "$root"/etc/nixos/nix/guest-pi-launcher.sh
        cp "$piManagedMarkerFile" \
          "$root"/etc/nixos/nix/guest-pi-managed-install.json
        cp "$shrinkwrapPatchFile" \
          "$root"/etc/nixos/nix/pi-shrinkwrap-patch.py
        cp "$shrinkwrapTableFile" \
          "$root"/etc/nixos/nix/pi-shrinkwrap-integrity.json
        chmod -R u+w "$root"/etc/nixos

        # A bootable tree: stage-2 init present, and the units the
        # contract names are wanted at boot — the console service,
        # cloud-init, sshd. A config that silently dropped one (the
        # enable flipped off, the wantedBy lost) fails the build
        # here, not a workspace's first boot. The console getty is
        # instantiated by getty-generator at runtime (no wants
        # symlink to assert); the build pins its drop-in (#481) and
        # the hostname unit that orders ahead of it.
        test -x "$toplevel"/init
        test -e "$toplevel"/etc/systemd/system/serial-getty@${sharedFacts.console}.service.d/10-msks-console.conf
        test -e "$toplevel"/etc/systemd/system/multi-user.target.wants/msks-seed-hostname.service
        test -e "$toplevel"/etc/systemd/system/multi-user.target.wants/cloud-init.service
        test -e "$toplevel"/etc/systemd/system/multi-user.target.wants/sshd.service
        # Sanity: the baked agent toolchain (#266, #268, #1430) —
        # an upstream package or profile change must fail the
        # build here, not boot a workspace with a broken agent
        # (the #36 bug class). Each sw/bin link resolves its
        # whole symlink chain, and the tmpfiles conf plus the
        # extension's own store path prove the planting rules
        # ride the closure. curl sits in the set for herdr's
        # updater (#1430): it shells out to curl for its manifest
        # and binary downloads. pi (#1428), Claude Code (#1429),
        # and herdr (#1430) ride the per-user installs, not the profile: the store is
        # read-only even for root, which is the posture pi's and
        # claude's updaters refuse — and herdr's updater refuses
        # a nix-store install outright — so the staged trees are
        # pinned below instead.
        for bin in node npm npx curl fd rg; do
          test -x "$toplevel"/sw/bin/$bin \
            || { echo "sw/bin/$bin missing from the system profile" >&2; exit 1; }
        done
        ! test -e "$toplevel"/sw/bin/pi \
          || { echo "pi must not ride the system profile (#1428)" >&2; exit 1; }
        ! test -e "$toplevel"/sw/bin/claude \
          || { echo "claude must not ride the system profile (#1429)" >&2; exit 1; }
        ! test -e "$toplevel"/sw/bin/herdr \
          || { echo "herdr must not ride the system profile (#1430)" >&2; exit 1; }
        # The rebuild posture (#274): nix answers, the rebuild
        # driver rides the profile, the store db registers the
        # shipped closure exactly, the profiles resolve, and
        # /etc/nixos carries the module chain a rebuild
        # re-evaluates.
        for bin in nix nixos-rebuild; do
          test -x "$toplevel"/sw/bin/$bin \
            || { echo "sw/bin/$bin missing from the system profile" >&2; exit 1; }
        done
        # The search path the rebuild tool rides (#274): its nix
        # calls run with a stripped environment, so the nix.conf
        # entry is the one every lookup falls back to — including
        # the nixos-system entrypoint it prefers.
        grep -q 'nixos-system=/nix/var/nix/profiles/per-user/root/channels/nixos/nixos' \
          "$toplevel"/etc/nix/nix.conf
        grep -q 'nixos-config=/etc/nixos/configuration.nix' \
          "$toplevel"/etc/nix/nix.conf
        # The nix-path entries must be LIST-rendered — one per
        # whitespace token (#433): nix.conf splits search-path
        # entries on whitespace, and a colon-joined string would
        # ship as one dead entry — `<nixos-config>` then resolves
        # nowhere for stripped-env callers, and the first
        # nixos-rebuild inside a unit (the #427 fold) dies. No
        # entry carries a colon, so one on the nix-path line is
        # the string form come back.
        ! grep '^nix-path = .*:' "$toplevel"/etc/nix/nix.conf
        db_rows=$(sqlite3 "$root"/nix/var/nix/db/db.sqlite \
          'select count(*) from ValidPaths')
        shipped=$(wc -l < "$closureInfo"/store-paths)
        test "$db_rows" -eq "$shipped" \
          || { echo "store db registers $db_rows paths, the tree ships $shipped" >&2; exit 1; }
        test -x "$root"/nix/var/nix/profiles/system/init
        test -f "$root"/nix/var/nix/profiles/per-user/root/channels/nixos/default.nix
        # The defexpr link's target is absolute (a guest-root path);
        # test the link itself, not -e through it — following it here
        # would answer for the BUILD HOST's /nix/var, not the tree's.
        test "$(readlink "$root"/root/.nix-defexpr/channels)" \
          = /nix/var/nix/profiles/per-user/root/channels
        grep -q 'guest-nixos-configuration.nix' "$root"/etc/nixos/configuration.nix
        # The entry supplies the module's imageBuild marker (#433):
        # the runtime answer is false, and the module system needs
        # it explicitly — an unprovided argument errors even with a
        # head default.
        grep -q '_module.args.imageBuild = false' \
          "$root"/etc/nixos/configuration.nix
        test -f "$root"/etc/nixos/nix/guest-nixos-configuration.nix
        test -f "$root"/etc/nixos/nix/agent-toolchain.nix
        test -f "$root"/etc/nixos/nix/guest-pi-extension.ts
        test -f "$root"/etc/nixos/nix/guest-pi-screenshot/index.ts
        test -f "$root"/etc/nixos/nix/guest-pi-screenshot/capture.ts
        test -f "$root"/etc/nixos/nix/guest-pi-screenshot/package.json
        test -f "$root"/etc/nixos/nix/guest-pi-settings.json
        test -f "$root"/etc/nixos/nix/pi-shrinkwrap-patch.py
        test -f "$root"/etc/nixos/nix/pi-shrinkwrap-integrity.json
        # The shipped chain must evaluate as a guest rebuild
        # evaluates it (#433): the nixos-system entrypoint with
        # nixos-config pointed at the tree's copy — the lookup pair
        # nix.conf ships. A shipped configuration a rebuild cannot
        # evaluate (a missing module argument, a broken import)
        # fails the image build here, not the #427 fold unit on a
        # workspace's first boot. outPath forces the whole system
        # — assertions included — without writing anything to the
        # store; the scratch state dir keeps nix-instantiate's own
        # bookkeeping off the sandbox's read-only /nix/var.
        NIX_STATE_DIR="$PWD"/nix-eval-state nix-instantiate --eval-only \
          -I nixos-system="$channelSources"/nixos/nixos \
          -I nixos-config="$root"/etc/nixos/configuration.nix \
          '<nixos-system>' \
          -A config.system.build.toplevel.outPath \
          > /dev/null
        # The claude ELF's linkage (#268 review, #1429): the
        # staged per-user tree's binary is the loader-patched one,
        # and it must resolve everything inside the closure — its
        # interpreter, every NEEDED soname, and every version symbol
        # it asks a library for. A pin bump onto a libc newer than
        # nixpkgs' glibc fails here, not at a workspace's first
        # launch (the same guard the Debian build gives rsync and
        # the toolchain). Every NEEDED soname this binary carries is
        # glibc-internal, so the loader's own glibc directory is the
        # tree's copy to ask.
        claudeInstall=$(grep -m1 'agent-claude-user-install-nixos' \
          "$closureInfo"/store-paths)
        # The versions directory holds exactly one file — the
        # pinned version — but the glob must expand before the
        # readelf guards below quote it.
        claudeElf=$(echo "$claudeInstall"/.local/share/claude/versions/*)
        test -f "$claudeElf" \
          || { echo "the staged claude tree names no version file" >&2; \
               exit 1; }
        test -x "$claudeInstall"/.local/bin/claude
        interp=$(readelf -l "$claudeElf" \
          | awk '/interpreter/{gsub(/[\[\]]/,"",$NF); print $NF}')
        test -e "$root""$interp" \
          || { echo "claude loader $interp absent from the tree" >&2; exit 1; }
        glibcLib=$(dirname "$root""$interp")
        while read -r so ver; do
          [ -n "$so" ] || continue
          lib="$glibcLib"/"$so"
          if [ ! -e "$lib" ]; then
            lib=$(find "$root"/nix/store -maxdepth 5 -name "$so" | head -1)
          fi
          [ -n "$lib" ] && [ -e "$lib" ] \
            || { echo "claude needs $so, absent from the tree" >&2; exit 1; }
          # Capture then grep — no pipe (the SIGPIPE-under-pipefail
          # race #637's arm64 build hit in the Debian guard; same
          # class, same fix).
          readelf --version-info "$lib" > verinfo.tmp || {
            echo "readelf failed on $lib" >&2; exit 1; }
          grep -q "Name: $ver" < verinfo.tmp \
            || { echo "claude needs $ver from $so; the tree's copy is older" \
                 >&2; exit 1; }
        done <<<"$(readelf --version-info "$claudeElf" \
          | awk '/^Version needs section/ {needs=1; next} \
                 /^Version [a-z]+ section/ {needs=0} \
                 needs && /File: / {f=$5} \
                 needs && /Name: / {print f, $3}')"
        grep -Rq 'llm-models.ts' "$toplevel"/etc/tmpfiles.d/
        grep -Rq 'msks-screenshot/index.ts' "$toplevel"/etc/tmpfiles.d/
        grep -Rq 'settings.json' "$toplevel"/etc/tmpfiles.d/
        # Sanity: the home-volume mount retry's rule (#688) — the
        # match and the verb wherever nixpkgs' extraRules collected
        # them (99-local.rules), not just any rules file: a
        # configuration whose rule drifted must fail the build here,
        # not a workspace boot that never retries the mount.
        grep -rq 'ACTION=="add|change", SUBSYSTEM=="block", ENV{ID_FS_LABEL}=="msks-home"' \
          "$toplevel"/etc/udev/rules.d/ \
          || { echo "the #688 home-mount retry rule lost its " \
               "ACTION/SUBSYSTEM match" >&2; exit 1; }
        grep -rq 'systemctl --no-block start home.mount' \
          "$toplevel"/etc/udev/rules.d/ \
          || { echo "the #688 home-mount retry rule lost its start " \
               "verb" >&2; exit 1; }
        # The arch module split (#821): the modules-load file and
        # the KVM unit the built system carries must name only
        # modules the evaluating arch's kernel tree answers — the
        # x86-only crc32c-intel and kvm-intel/kvm-amd pair never
        # resolve on aarch64 (so the crc32c and nested-KVM loads
        # no-op, silently — nixpkgs maps modules-load's failure
        # exit to success, so nothing shows failed either way)
        # and gpio_keys was named nowhere, leaving the arm64
        # power button dead. The arm64 closure builds in the
        # guest-assets arm64 leg (#1367's matrix, #1371's cached
        # kernel), so the build itself runs these guards on every
        # guest-input change.
        modulesLoad="$toplevel"/etc/modules-load.d/nixos.conf
        kvmUnit="$toplevel"/etc/systemd/system/msks-kvm.service
        case "${system}" in
          aarch64-linux)
            grep -qx 'crc32c-generic' "$modulesLoad" \
              || { echo "aarch64 kernelModules lost crc32c-generic (#821)" >&2; exit 1; }
            grep -qx 'gpio_keys' "$modulesLoad" \
              || { echo "aarch64 kernelModules lost gpio_keys (#821)" >&2; exit 1; }
            ! grep -qx 'crc32c-intel' "$modulesLoad" \
              || { echo "crc32c-intel is x86-only; its load no-ops silently on aarch64 (#821)" >&2; exit 1; }
            grep -q 'modprobe kvm ' "$kvmUnit" \
              || { echo "the KVM unit must modprobe plain kvm on aarch64 (#821)" >&2; exit 1; }
            ! grep -q 'kvm-intel' "$kvmUnit" \
              || { echo "kvm-intel is x86-only; the aarch64 unit never finds it (#821)" >&2; exit 1; }
            ;;
          x86_64-linux)
            grep -qx 'crc32c-intel' "$modulesLoad" \
              || { echo "x86_64 kernelModules lost crc32c-intel (#821)" >&2; exit 1; }
            ! grep -qx 'crc32c-generic' "$modulesLoad" \
              || { echo "crc32c-generic belongs to the aarch64 set only (#821)" >&2; exit 1; }
            ! grep -qx 'gpio_keys' "$modulesLoad" \
              || { echo "gpio_keys belongs to the aarch64 set only (#821)" >&2; exit 1; }
            grep -q 'kvm-intel' "$kvmUnit" \
              || { echo "the KVM unit must carry the x86 pair (#821)" >&2; exit 1; }
            ;;
        esac
        grep -q 'guest-pi-extension' "$closureInfo"/store-paths
        grep -q 'guest-pi-screenshot' "$closureInfo"/store-paths
        grep -q 'agent-pi-user-install' "$closureInfo"/store-paths
        grep -q 'agent-claude-user-install-nixos' "$closureInfo"/store-paths
        grep -q 'agent-herdr-user-install' "$closureInfo"/store-paths
        # The activation grow's tool must exist and execute in the
        # shipped closure (#1428, the #36 bug class): the snippet
        # soft-fails at boot, so a nixpkgs layout drift (a moved
        # resize2fs) would silently disable the mechanism the
        # per-user staging depends on. The grow itself is pinned
        # at runtime by the toolchain smoke's root-size probe.
        growTool=$(grep -o '/nix/store/[^ ]*resize2fs' \
          "$toplevel"/activate | head -n 1)
        test -n "$growTool" \
          || { echo "the activation grow names no resize2fs" >&2; exit 1; }
        test -x "$growTool" \
          || { echo "the activation grow's resize2fs is not executable" >&2; exit 1; }
        # The launchers must execute (#272): a profile link proves
        # presence, not a working interpreter — the bug this closes
        # shipped a cli.js whose shebang named a store node no guest
        # carries, and every launcher passed test -x. The store
        # binaries resolve against their own closure, so each runs
        # directly; pi (#1428), Claude Code (#1429), and herdr
        # (#1430) moved off the profile into the per-user installs,
        # so the build runs the staged release tree's bin under the
        # profile's node, the staged claude version file with a
        # scratch HOME, and the staged herdr binary as-is (it is
        # static) — the sh launcher execs exactly that bin on a real
        # guest, after reading current-version and exporting
        # PI_MANAGED_INSTALL_ROOT, the claude launcher resolves
        # through its link to the version file, and the herdr
        # binary is the file the PATH hook puts there. The profile
        # carries none of the three: the store is read-only even
        # for root, which is the posture `pi update` and `claude
        # update` both refuse, and herdr's updater refuses a
        # nix-store install outright. The version greps pin output
        # shape, not version: the pins live in nix/agent-toolchain.nix.
        ! test -e "$toplevel"/sw/bin/pi
        nodeBin=$(readlink -f "$toplevel"/sw/bin/node)
        "$nodeBin" --version | grep -q '^v[0-9][0-9.]*$'
        mkdir pi-home
        piInstall=$(grep -m1 'agent-pi-user-install' "$closureInfo"/store-paths)
        HOME="$PWD"/pi-home "$nodeBin" \
          "$piInstall"/.pi/agent/install/releases/*/node_modules/.bin/pi --version \
          | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+$'
        HOME="$PWD"/pi-home \
          "$claudeInstall"/.local/bin/claude --version \
          | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+'
        herdrInstall=$(grep -m1 'agent-herdr-user-install' \
          "$closureInfo"/store-paths)
        # herdr is static (#1430): a dynamic binary would hit the
        # stub-ld refusal this guest answers /lib64 with (the
        # claude loader story above), and the --version run
        # catches it only on a build host whose own loader
        # resolves — the readelf guard fails the build everywhere.
        ! readelf -l "$herdrInstall"/.local/bin/herdr \
          | grep -q interpreter \
          || { echo "herdr is not static; the pin changed shape" >&2; \
               exit 1; }
        "$herdrInstall"/.local/bin/herdr --version \
          | grep -q '^herdr [0-9]'
        "$(readlink -f "$toplevel"/sw/bin/fd)" --version | head -1 \
          | grep -q '^fd [0-9]'
        "$(readlink -f "$toplevel"/sw/bin/rg)" --version | head -1 \
          | grep -q '^ripgrep [0-9]'
        mkdir -p "$out"
        du -s --apparent-size --block-size=4096 "$root" | cut -f1 > "$out"/tree-blocks
        # The opaque-tar hop (the same discipline as the Debian
        # build): the tree rides the store as one blob, never as a
        # tree — the store's auto-optimise hardlinks identical
        # files inside tree-shaped paths, and mke2fs -d packs
        # hardlink groups as one inode the guest's runtime writes
        # would collide in. --hard-dereference flattens any
        # hardlink a builder left inside a store path for the same
        # reason; sorted member order keeps the hop deterministic.
        tar --sort=name --hard-dereference --owner=0 --group=0 \
          --numeric-owner -C "$root" -cf "$out"/root.tar .
      '';

in
# The shared pack tail (#1312): the fakeroot ext4 pack, the boot
# tree, the containerDisk archive, and the final output —
# nix/guest-common.nix, handed this extraction's record.
guestCommon.mkGuestTail {
  name = "msks-guest-nixos";
  inherit
    imageName
    imageVersion
    kernelCmdline
    imageProvisioner
    ;
  arch = facts.arch;
  architecture = facts.containerArch;
  kernelFormat = kernelFile;
  root = nixosRoot;
  # The NixOS kernel record: the closure's own kernel and stage-1
  # initrd, with the version known at eval time (the kernel's
  # modDirVersion) written out in the file shape the module reads.
  vmlinuz = "${kernel}/${kernelFile}";
  inherit initrd;
  kernelVersionFile = pkgs.writeText "msks-nixos-kernel-version" kernelVersion;
  # The metadata verdict (#1312): no manifest at all. Activation
  # materializes /etc, /var, and the setuid wrappers on each
  # workspace's own overlay at boot, so the image ships root:root
  # everywhere and carries no setuid bits — the baseline chown IS
  # the metadata story.
  metaApplier = null;
  metaManifest = null;
  chownBaseline = true;
  # The password-file fixups are off: the tree carries no
  # /etc/shadow at all (activation materializes /etc at boot), and
  # the chmods would fail on the missing file.
  etcModeFixups = false;
  # No drift guard: imageVersion derives from the toplevel being
  # packed itself — there is no external catalog label to drift
  # from.
  versionGuard = null;
  passthru = {
    inherit toplevel;
  };
  description = "NixOS ${imageVersion}, kernel $kernel_version, cloud-init, the egress module set and consent stack";
}
