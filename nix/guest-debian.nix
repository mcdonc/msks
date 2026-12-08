# Guest VM assets for direct kernel boot on cloud-hypervisor (#5).
#
# Everything a microvm needs comes out of this file as plain store
# paths, built from the pinned nixpkgs by pure derivations: the build
# runs on any Linux host with nix and touches nothing outside the
# repo.
#
# The root filesystem is Debian 13 (trixie), straight from Debian's
# official genericcloud cloud image (#30, #41): real Debian with
# PID 1, apt, and Debian's own modules. The kernel is Debian's
# *generic* flavor of the same upstream version (#96) — it builds
# virtio-pci in and carries the KVM modules, so one pin serves the
# workspace guest and its nested-KVM workspaces. The minimal
# initramfs msks builds carries the six modules the generic flavor
# needs to mount the ext4 root (the cloud flavor #37 chose built
# ext4 in; the ~2.5s it dodged was Debian's stock 34MB MODULES=most
# archive, not the flavor — the six-module initrd costs tens of
# milliseconds). The image is pinned by its dated cloud.debian.org
# URL and sha512; the kernel by its deb.debian.org pool URL and
# sha256 ("latest" is a moving pointer; dated builds stay
# published).
#
#   $out/vmlinux            - Debian's generic kernel (bzImage, PVH
#                             entry point; CONFIG_PVH=y). Named
#                             "vmlinux" to match the
#                             TEST_VMLINUX contract;
#                             guest-manifest.json records the actual
#                             format.
#   $out/initrd             - msks-built minimal initramfs: busybox,
#                             the six root-mount modules, mount
#                             root, switch_root.
#   $out/rootfs.ext4        - the extracted Debian tree as a fresh
#                             ext4 image: the pristine base each
#                             workspace's overlay copies on write
#                             from (#14); guests mount it rw.
#   $out/guest-manifest.json - artifact names + the boot cmdline.
#
# Extraction is unprivileged — debugfs rdump, no mount — and rdump
# flattens inode metadata: files land build-user owned with the
# setuid/setgid bits dropped. The build records the source image's
# own mode/uid/gid for every inode at dump time and the fakeroot
# pack stage restores the whole set (#169 restored only the special
# bits; #179 widened it to ownership after mandb lost its man:man
# cache): the msks user (#63) needs working sudo, and
# package-maintained directories keep the owners their postinsts
# assume. rdump also drops xattrs and hardlinks; the pinned base
# ships no xattrs that matter (spot-checked), and the hardlink
# flattening is deliberate (see the root.tar comment below).
#
# The pack tail — the fakeroot ext4 pack, the boot tree, the
# containerDisk archive, and the final output — is shared with the
# Fedora and NixOS builds: nix/guest-common.nix (#1312) owns it,
# and this file hands it the extraction's record.
#
# Evaluate through the msks-build-guest script (it pins nixpkgs
# to the devenv.lock revision); `nix-build nix/guest.nix -A guest`
# with plain NIX_PATH also works when the pinned channel is
# acceptable.
{
  lib,
  pkgs,
  # The guest's architecture, uname machine names; the default
  # follows the evaluating host so a bare build always produces
  # an image bootable there (the minimal initramfs's busybox is a
  # native build — a cross-eval would ship a foreign-arch shell
  # into the initrd). The explicit attrs in guest.nix pin either
  # arch for the channel legs.
  arch ? builtins.head (lib.splitString "-" pkgs.stdenv.hostPlatform.system),
}:

let
  # The per-arch surface (#637): Debian's own artifact names,
  # the dated pins and their hashes, and the kernel format that
  # differs (arm64's deb carries an Image, not a bzImage) — the
  # facts that vary by flavor and stay here. The console device,
  # the loader path, and the KVM modprobe line do not vary, so
  # they come from the shared module's table
  # (#1314, sharedFacts below). The aarch64
  # kernel is Debian's own 16K
  # flavour: the image boots flat on any arm64 host (a flat
  # guest's page size is stage-1, guest-internal) and its nested
  # KVM initializes on 16K hosts (the Asahi class — a 4K guest
  # kernel's own KVM init refuses at Stage-2 under a 16K host,
  # #635's scoping). The amd64 pins are the ones this build has
  # always carried, byte for byte.
  archFacts = {
    x86_64 = {
      debianArch = "amd64";
      imageHash = "sha512:8ea9faae810043a0b35b0149f05014f26705c2339ffb11ead308f33e844a87cc3ef46ec81d5262b38817b6a88af404874d48a5857ebe072ef6a31dfb6e371f50";
      kernelDeb = "linux-image-6.12.107+deb13-amd64-unsigned_6.12.107-1_amd64.deb";
      kernelHash = "sha256-fRPNgqHTd+QIJsMT9du9su3xtIxxOjdeTP5eIHdJy04=";
      rsyncHash = "sha256-rkE2KA1z8wfwkI2aqODwXZS5rYw1EkupuDy5lMLzN+g=";
      fdHash = "sha256-FVTGiS23vhDUxr2/GfetQXKCahttAeXMU3uB1rAttNE=";
      rgHash = "sha256-fgwyUQwmTDEzX+O5rjerdtzSL30WJ6CghRilvyixesI=";
      kernelFormat = "bzImage";
      nodeTar = "x64";
      nodeHash = "sha256-EISqNhlrukw6Xmmh7jiKbk/3KdrQlEX7zUNLKP48JK8=";
      # The staged apt-list pins (#783): the trixie main Packages
      # index, per arch.
      aptPackagesHashes.trixie = "sha256-vj19lqBA7aBQXBgIzMxn8YO7wF3/CELFD4jmw5ZVdBI=";
    };
    aarch64 = {
      debianArch = "arm64";
      imageHash = "sha512-Mhrc8httKUHgnpbzM68MjzWwhlkEg0pOuBSc/SKGuQLUhoSU3fyGMFKjJniGUzeWqj4h2ySiQ8D8VqScdTRxvg==";
      kernelDeb = "linux-image-6.12.107+deb13-arm64-16k-unsigned_6.12.107-1_arm64.deb";
      kernelHash = "sha256-qYM8BDJIU9FFuAKQUEL2OzzuNB7V/qmWGJ7AW3vNhn0=";
      rsyncHash = "sha256-bJ5aSTv6GqTuUI0Po3zJTzb9BR7rzOgJItxwp0kRzVU=";
      fdHash = "sha256-8pYF6zpjMDr5Qf0tjp9ArQwNLD9GCJUiw5EyaA5tGbg=";
      rgHash = "sha256-m080e6IyCyLLohfMSweFNllsxqFAnfAB/FYK0/o5Zgk=";
      kernelFormat = "Image";
      nodeTar = "arm64";
      nodeHash = "sha256-XO0tSNHXGYc5t/hoBN4Bca77aCO2hLEjQdMyGvw8sLI=";
      aptPackagesHashes.trixie = "sha256-W5oBDmcw5AGekPy4HJKtWfBhlViQ1pG30RFjfT+NPas=";
    };
  };
  facts =
    archFacts.${arch} or (throw "guest arch '${arch}' carries no Debian pin set");

  # The shared pack tail (#1312): the fakeroot ext4 pack, the
  # boot tree, the containerDisk archive, and the final guest
  # output — one module instead of the three drifting copies the
  # flavor files carried. Debian hands it the record below.
  guestCommon = pkgs.callPackage ./guest-common.nix { };

  # The per-arch facts the shared module owns (#1314): the
  # console device, the loader path, and the KVM modprobe line —
  # identical in every cloud-image flavor, so one table serves
  # them all (guest-common.nix's archFacts).
  sharedFacts = guestCommon.archFacts.${arch};

  # The per-arch entries of the runtime-module closure (#637): the
  # crc32c ext4's metadata_csum asks the crypto API for (x86's
  # hardware module, autoloaded via its x86cpu modalias; arm64's
  # generic implementation — the CRC32 instructions are the
  # platform's own), the nested-KVM modules (the x86 pair; the
  # arm64 kvm module, which the 16K flavour carries — #635's
  # scoping is why the kernel is 16K at all), and arm64's
  # power-button driver: cloud-hypervisor's aarch64 power button
  # is a device-tree gpio-keys device (the pl061 GPIO controller
  # it hangs on is built into the 16K flavour), so the graceful
  # shutdown's host-side press reaches logind's power-key
  # handling only with gpio_keys in the tree — the x86 ACPI
  # button module rides the shared list below.
  archModules =
    {
      x86_64 = "crc32c-intel kvm-intel kvm-amd";
      aarch64 = "crc32c-generic kvm gpio_keys";
    }
    .${arch};

  # Debian's multiarch triplet (#637): where the tree's shared
  # libraries live — the staged-deb soname guards resolve against
  # it. The loader's own path does not vary by flavor and comes
  # from the shared table (#1314, sharedFacts above).
  multiarch =
    {
      x86_64 = "x86_64-linux-gnu";
      aarch64 = "aarch64-linux-gnu";
    }
    .${arch};

  # The official Debian 13 genericcloud image (#41): systemd plus
  # cloud-init and its python3 runtime — the workspace's cidata seed
  # is NoCloud's own format, so first-boot provisioning needs no
  # msks-side consumer. Roughly 130M heavier than the nocloud variant
  # the build used before; the boot diet below keeps the console fast.
  debianImage = pkgs.fetchurl {
    urls = [
      "https://cloud.debian.org/images/cloud/trixie/20260831-2587/debian-13-genericcloud-${facts.debianArch}-20260831-2587.qcow2"
    ];
    hash = facts.imageHash;
  };

  # First-boot provisioning (#41): the image's declared seed-disk
  # consumer — cloud-init, shipped by the genericcloud source. Both
  # payload forms work: cloud-config YAML and #! scripts.
  imageProvisioner = "cloud-init";

  # The workspace image identity (#40): the catalog reference is
  # <name>:<version>.
  imageName = "debian";
  imageVersion = "13.6";

  # Root boots read-write (#14): the per-workspace qcow2 overlay
  # absorbs writes over this pristine base — copy-on-write protects
  # it, an ro mount would block apt and provisioning state.
  kernelCmdline = "console=${sharedFacts.console} root=/dev/vda rootfstype=ext4 rw";

  # Debian's GENERIC kernel flavor (#96) — one deb fetch and one
  # version pin serve the workspace guest and its nested-KVM
  # workspaces; that sharing is the whole motivation (the flavor
  # difference itself costs the guest little: virtio-pci and
  # virtiofs are BUILT IN here — CONFIG_VIRTIO_FS=y in the pinned
  # configs, both flavours, verified from each deb's own config
  # (#674: a share mounts through the built-in driver, no module
  # in the closure) — ext4 and virtio_blk are modules, so the
  # initramfs below loads six modules in dependency order, and
  # the guest's runtime module tree is the modprobe closure of
  # the modules it actually loads, see debianRoot). Pinned by
  # pool URL and sha256; the deb carries vmlinuz, its config,
  # and the matching /usr/lib/modules tree.
  genericKernelDeb = pkgs.fetchurl {
    url = "https://deb.debian.org/debian/pool/main/l/linux/" + facts.kernelDeb;
    hash = facts.kernelHash;
  };

  genericKernel =
    pkgs.runCommand "msks-generic-kernel"
      {
        nativeBuildInputs = [ pkgs.dpkg ];
      }
      ''
        set -eu
        dpkg-deb -x ${genericKernelDeb} "$out"
      '';

  # The kernel record the shared pack tail consumes (#1312): the
  # deb's own file name carries its version, resolved once here
  # — the boot tree and the final output used to re-glob it
  # separately — into the fixed shape every flavor hands the
  # module (vmlinuz plus a kernel-version file).
  kernelBits =
    pkgs.runCommand "msks-debian-kernel-bits"
      {
        inherit genericKernel;
      }
      ''
        set -eu
        vmlinuz=$(ls "$genericKernel"/boot/vmlinuz-*)
        version=$(basename "$vmlinuz" | sed 's/^vmlinuz-//')
        mkdir -p "$out"
        cp "$vmlinuz" "$out"/vmlinuz
        printf '%s' "$version" > "$out"/kernel-version
      '';

  # Debian's own rsync (#110), pinned by pool URL and sha256 like the
  # kernel deb above: the binary is dynamically linked against
  # exactly the libraries the Debian tree ships (glibc 2.41 covers
  # the deb's libc6 >= 2.38), so the guest's rsync is the distro's —
  # same build, same flags, same protocol behavior an operator
  # expects from `rsync -e ssh` on any Debian box. The build asserts
  # every NEEDED soname resolves inside the tree (the #36 bug class).
  rsyncDeb = pkgs.fetchurl {
    url =
      "https://deb.debian.org/debian/pool/main/r/rsync/"
      + "rsync_3.5.0+ds1-0+deb13u2_${facts.debianArch}.deb";
    hash = facts.rsyncHash;
  };

  # Debian's own fd-find and ripgrep (#272): pi resolves its fd
  # and rg tools from PATH (fd, fdfind — the binary name Debian
  # ships — or rg) and downloads them from GitHub releases when it
  # finds none. That download would sit on the critical path of a
  # fresh workspace's first agent start, behind the egress
  # interceptor, against the GitHub API quota every workspace
  # behind one address shares. Debian's packages, pinned by pool
  # URL and sha256 like the debs above (fd-find's real ELF lives
  # under usr/lib/cargo/bin with usr/bin/fdfind a symlink — the
  # deb's own layout is staged as-is), put both on PATH where pi
  # finds them, and the first start needs no downloads.
  fdFindDeb = pkgs.fetchurl {
    url =
      "https://deb.debian.org/debian/pool/main/r/rust-fd-find/"
      + "fd-find_10.2.0-1+b5_${facts.debianArch}.deb";
    hash = facts.fdHash;
  };

  ripgrepDeb = pkgs.fetchurl {
    url =
      "https://deb.debian.org/debian/pool/main/r/rust-ripgrep/"
      + "ripgrep_14.1.1-1+b4_${facts.debianArch}.deb";
    hash = facts.rgHash;
  };

  # The staged apt lists (#783): what `apt-get update` would
  # fetch for the image's own mirror+file sources, pinned at
  # build time so a fresh workspace's first `apt-get install`
  # resolves with no update — the update itself needs egress a
  # fresh workspace may not have. Only the stable `trixie` suite
  # stages, at the live mirror: the main index changes at a point
  # release — the same cadence as the dated cloud image pin this
  # file already carries, re-pinned deliberately when it moves.
  # The updates/backports/security indexes rotate on every SRU
  # and security push (weekly or faster) and would rot between
  # one build and the next; a workspace that wants current
  # security fixes runs its own `apt-get update` — and needs
  # egress to install anything anyway, which is exactly when that
  # update becomes possible.
  aptInReleaseHashes.trixie = "sha256-v6ytTKYYmc4g1KDUOfKTOfZlQVYbZ1BjZO+4jife6HA=";

  aptSuites = [
    {
      suite = "trixie";
      base = "https://deb.debian.org/debian";
      mirror = "debian.list";
    }
  ];

  aptLists = map (s: {
    inherit (s) suite mirror;
    release = pkgs.fetchurl {
      url = "${s.base}/dists/${s.suite}/InRelease";
      hash = aptInReleaseHashes.${s.suite};
    };
    packages = pkgs.fetchurl {
      url = "${s.base}/dists/${s.suite}/main/binary-${facts.debianArch}/Packages.xz";
      hash = facts.aptPackagesHashes.${s.suite};
    };
  }) aptSuites;

  # The minimal initramfs (#37's shape, #96's module set): busybox,
  # the six modules the generic kernel needs to mount the ext4
  # root, and an init that mounts /dev/vda rw and switch_roots into
  # systemd. The stock generic Debian initrd this replaces is a 34MB
  # MODULES=most archive and sat ~2.5s deep in the boot critical
  # path; the six hand-ordered insmods cost tens of milliseconds.
  minimalInitrd =
    pkgs.runCommand "msks-minimal-initrd"
      {
        inherit genericKernel;
        # Static: the initramfs has no dynamic loader. nixpkgs'
        # default busybox links against a store glibc.
        busybox = pkgs.pkgsStatic.busybox;
        nativeBuildInputs = [
          pkgs.cpio
          pkgs.file
          pkgs.gzip
          pkgs.xz
        ];
      }
      ''
        set -eu
        mkdir -p "$out"/tree/bin "$out"/tree/modules \
          "$out"/tree/proc "$out"/tree/dev "$out"/tree/newroot
        # A cross-eval would ship a foreign-arch busybox into the
        # initrd (pkgsStatic builds for the evaluating host): the
        # guard turns the silent mismatch into a named refusal at
        # build time (#637).
        case "${arch}" in
          x86_64) file_machine="x86-64" ;;
          *) file_machine="${arch}" ;;
        esac
        file -b "$busybox"/bin/busybox | grep -qw "$file_machine" || {
          echo "busybox is not ${arch}: cross-evaluating the ${arch} guest needs an evaluator of that arch" >&2
          exit 1
        }
        cp "$busybox"/bin/busybox "$out"/tree/bin/busybox
        moddir="$genericKernel/usr/lib/modules"
        moddir=$(echo "$moddir"/*)
        # .ko.xz: busybox insmod reads plain modules only. The list
        # is dependency order: ext4's direct deps (crc16, mbcache,
        # jbd2), then ext4 itself, then virtio_blk (independent).
        # crc32c is not a modules.dep edge but a mount-time crypto
        # request — the generic kernel ships it as a module (the
        # cloud kernel built it in) and a metadata_csum rootfs
        # cannot mount without it.
        for ko in \
          kernel/lib/crc16.ko.xz \
          kernel/crypto/crc32c_generic.ko.xz \
          kernel/fs/mbcache.ko.xz \
          kernel/fs/jbd2/jbd2.ko.xz \
          kernel/fs/ext4/ext4.ko.xz \
          kernel/drivers/block/virtio_blk.ko.xz; do
          name=$(basename "$ko" .ko.xz)
          xz -dc "$moddir"/"$ko" > "$out"/tree/modules/"$name".ko
        done
        cat > "$out"/tree/init <<'INIT'
        #!/bin/busybox sh
        # Mount root and hand off to systemd (#37): keep this as small
        # as it looks — every millisecond here delays the console. On
        # any failure, a shell beats a silent hang in the ~1.4MB
        # initramfs (the serial console is reachable). rw matches the
        # image cmdline (#14): the overlay carries the writes.
        /bin/busybox mount -t proc proc /proc \
          && /bin/busybox mount -t devtmpfs devtmpfs /dev \
          && /bin/busybox insmod /modules/crc16.ko \
          && /bin/busybox insmod /modules/crc32c_generic.ko \
          && /bin/busybox insmod /modules/mbcache.ko \
          && /bin/busybox insmod /modules/jbd2.ko \
          && /bin/busybox insmod /modules/ext4.ko \
          && /bin/busybox insmod /modules/virtio_blk.ko \
          && /bin/busybox mount -t ext4 -o rw /dev/vda /newroot \
          || exec /bin/busybox sh
        /bin/busybox mount --move /dev /newroot/dev
        exec /bin/busybox switch_root /newroot /sbin/init
        INIT
        chmod +x "$out"/tree/init
        (cd "$out"/tree && find . | cpio -o -H newc --quiet | gzip -9) \
          > "$out"/initrd
        rm -rf "$out"/tree
      '';

  # The agent toolchain's Node pin (#266): the official standalone
  # release, digest-pinned, that the overlay stages under
  # /usr/local. Distro Node is older than pi's engines floor on
  # every Debian the image builds from, so the official tarball is
  # the source — the platform's own packaging where it exists is
  # the rule, and here it does not. (The NixOS image's Node comes
  # from nixpkgs — there the platform's packaging exists.)
  agentNodeTarball = pkgs.fetchurl {
    url =
      "https://nodejs.org/dist/v22.23.3/"
      + "node-v22.23.3-linux-${facts.nodeTar}.tar.gz";
    hash = facts.nodeHash;
  };

  # The rest of the agent toolchain (#266, #268): the shared pins
  # and offline builds — pi, herdr (binary plus license), Claude
  # Code — in nix/agent-toolchain.nix, staged below the Debian
  # way. One file owns every pin; the NixOS image stages the same
  # derivations through its own configuration.
  toolchain = pkgs.callPackage ./agent-toolchain.nix { inherit arch; };

  # The msks additions, staged as an overlay tree: the shared
  # staging (nix/guest-overlay.nix, #1313) carries the
  # serial-console autologin on the console device (#481), the net
  # module load, the nested-KVM module and inner-egress stack a
  # workspace running msksd itself needs (#82), a stable hostname,
  # the sshd posture the TCP service plane rides (#110), the
  # sudoers grant behind the workspace user's sudo (#169), and the
  # agent toolchain (#266, #1428, #1429, #1430): pinned Node
  # under /usr/local, with the per-user pi, Claude Code, and
  # herdr installs and the pi extensions planted for root and in
  # /etc/skel for every account the identity seed provisions from
  # it. The Debian-owned leg below adds the
  # network half — systemd-networkd, the DHCP client an egress
  # workspace (#52) brings up, plus the boot-diet masks for the
  # image's own units. rsync (#110), the sync half of the TCP
  # service plane, is Debian's own binary from the pinned deb (see
  # rsyncDeb), staged into the root tree below with its NEEDED
  # libraries asserted.
  flavorLeg = ''
    mkdir -p \
      $out/etc/systemd/network \
      $out/etc/systemd/system/sockets.target.wants \
      $out/etc/systemd/system/sysinit.target.wants

    # The DHCP client for an egress NIC (#52): networkd takes an
    # address and the daemon's resolver over DHCP on whatever NIC
    # appears. With no NIC (a workspace without egress) nothing
    # matches the unit and networkd stays idle — the same image
    # serves both postures.
    printf '%s\n' \
      '[Match]' \
      'Name=en* eth*' \
      "" \
      '[Network]' \
      'DHCP=yes' \
      > $out/etc/systemd/network/80-msks-egress.network

    # networkd must not race udev's coldplug rename (eth0 to ens3):
    # this boot reaches multi-user immediately after sysinit, and a
    # networkd that enumerates while udevd is still renaming the NIC
    # never manages the renamed link — DHCP never runs, and
    # networkd sits in activating forever. Ordering after the
    # coldplug makes the interface name final before the first
    # enumeration; the .network above matches either name anyway.
    mkdir -p $out/etc/systemd/system/systemd-networkd.service.d
    printf '%s\n' \
      '[Unit]' \
      'After=systemd-udev-trigger.service systemd-udevd.service' \
      > $out/etc/systemd/system/systemd-networkd.service.d/10-after-udev-coldplug.conf

    # networkd + resolved stay enabled for egress workspaces (#52):
    # DHCP configures the NIC and resolved serves the offered
    # resolver at 127.0.0.53. The boot-diet lines that dropped these
    # wants symlinks are gone (they predate NICs); wait-online stays
    # dropped — nothing orders on network-online.target.
    ln -s /lib/systemd/system/systemd-networkd.service \
      $out/etc/systemd/system/multi-user.target.wants/systemd-networkd.service
    ln -s /lib/systemd/system/systemd-networkd.socket \
      $out/etc/systemd/system/sockets.target.wants/systemd-networkd.socket
    ln -s /lib/systemd/system/systemd-resolved.service \
      $out/etc/systemd/system/sysinit.target.wants/systemd-resolved.service
    # resolved's stub: the symlink may exist in the source image, but
    # an image edited to a static resolv.conf would silently ignore
    # the DHCP-offered resolver.
    rm -f $out/etc/resolv.conf
    ln -s /run/systemd/resolve/stub-resolv.conf $out/etc/resolv.conf

    # grub-common records successful boots into /boot — harmless
    # under the #14 overlay, but a direct-boot VM has no grub to
    # inform anyway.
    ln -s /dev/null $out/etc/systemd/system/grub-common.service

    # The first-boot wizard (locale/timezone prompts) has nothing to
    # ask: the image is already provisioned, and with the root
    # writable (#14) an empty machine-id flips ConditionFirstBoot on
    # and the wizard stalls sysinit.target — no getty ever starts.
    # Masked, systemd generates each workspace's machine-id on its
    # own overlay instead.
    ln -s /dev/null $out/etc/systemd/system/systemd-firstboot.service

    # AppArmor profile loading costs ~0.7s of every boot (#37) and
    # confines nothing in a pristine workspace VM.
    ln -s /dev/null $out/etc/systemd/system/apparmor.service
  '';

  # The overlay itself (#1313): the shared staging plus the
  # Debian leg above. The unit-name mapping is Debian's own
  # (#819): openssh names the daemon ssh.service with ssh.socket
  # beside it.
  guestOverlay = (pkgs.callPackage ./guest-overlay.nix { }).mkGuestOverlay {
    inherit
      toolchain
      agentNodeTarball
      flavorLeg
      ;
    inherit (sharedFacts) console kvmModprobe;
    sshUnit = "ssh";
    networkService = "systemd-networkd.service";
    networkComment = "# msks: networkd (see 80-msks-egress.network) owns the NIC.";
  };

  # The inode-metadata restoration data (#169, #179): unprivileged
  # rdump lands every inode build-user owned with only the nine rwx
  # mode bits, and the build sandbox is a user namespace where the
  # kernel refuses to set uid/gid or the special bits back for real.
  # `walk` records every source-image inode BELOW THE ROOT (the
  # root itself appears only as each listing's `.`) — mode, uid, and
  # gid in one manifest (#169 restored only the special bits; #179
  # widened it to full ownership after mandb lost its man:man cache);
  # the fakeroot pack stage runs `apply` on it — fakeroot records
  # the chmods/chowns without touching the kernel, and mke2fs -d
  # bakes them into the image. A separate file (not inline) for
  # the same de-indentation reason as guest-common.nix's
  # partitionOffset.
  inodeMeta = pkgs.writeText "msks-inode-meta.py" ''
    import os
    import subprocess
    import sys

    MARKER = "debugfs: ls -p "

    # Load-bearing invariants of the metadata round trip, asserted
    # after apply: #169 exists because sudo lost its setuid bit, #179
    # because /var/cache/man lost its man:man owner (mandb's trigger
    # runs as the man user and got EACCES/EPERM on the whole cache).
    # A pin must be present in the manifest and land on the tree
    # with the manifest's own mode and ownership — a parse
    # regression or a base-image change fails the build here, not a
    # workspace's apt run.
    PINS = ("/usr/bin/sudo", "/var/cache/man")

    def walk(image, workdir):
        """Return [(path, mode, uid, gid)] for every inode of the
        source filesystem, breadth-first through debugfs batch
        listings."""
        pending = ["/"]
        inodes = []
        while pending:
            cmds = os.path.join(workdir, "ls-cmds")
            with open(cmds, "w") as batch:
                for path in pending:
                    batch.write(f'ls -p "{path}"\n')
            proc = subprocess.run(
                ["debugfs", "-f", cmds, image],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                raise SystemExit(
                    f"debugfs exited {proc.returncode}: {proc.stderr}"
                )
            entries = {}
            raw_lines = {}
            current = None
            for line in proc.stdout.splitlines():
                if line.startswith(MARKER):
                    current = line[len(MARKER) :].strip('"')
                    entries[current] = []
                    raw_lines[current] = 0
                elif line.startswith("/") and current is not None:
                    # Counted before the ./.. filter: an empty
                    # directory still lists itself and its parent.
                    raw_lines[current] += 1
                    parts = line.rstrip("/").split("/")
                    if (
                        len(parts) < 6
                        or parts[0] != ""
                        or not all(p.isdigit() for p in parts[1:5])
                    ):
                        raise SystemExit(
                            f"unparsable ls -p line: {line!r}"
                        )
                    if parts[1] == "0" or parts[5] in ("", ".", ".."):
                        # Inode 0 with an empty name is a directory
                        # block's padding slot (inode 0 with a kept
                        # name is a deleted dirent) — never a real
                        # inode. Recorded, the degenerate path
                        # (parent + trailing slash) with no type bits
                        # would chmod the parent directory to 0000
                        # on apply.
                        continue
                    mode = int(parts[2], 8)
                    uid = int(parts[3])
                    gid = int(parts[4])
                    name = parts[5]
                    entries[current].append((name, mode, uid, gid))
            # debugfs errors never reach stdout and never set the
            # exit code — a failed listing (an unbalanced quote from
            # an exotic name, a lookup drift) echoes only the command
            # line, while every real listing emits at least . and ..
            # A marker with zero raw entry lines therefore aborted
            # nowhere and would have dropped the whole subtree from
            # the manifest; abort here with stderr attached instead.
            for path, count in raw_lines.items():
                if count == 0:
                    raise SystemExit(
                        f"ls -p produced no entries for {path!r}: "
                        f"{proc.stderr.strip()}"
                    )
            next_pending = []
            for path, dir_entries in entries.items():
                prefix = "" if path == "/" else path
                for name, mode, uid, gid in dir_entries:
                    child = prefix + "/" + name
                    if (mode & 0o170000) == 0o040000:
                        next_pending.append(child)
                    inodes.append((child, mode, uid, gid))
            pending = sorted(set(next_pending))
        return inodes


    def do_walk(image, manifest):
        inodes = walk(image, os.path.dirname(os.path.abspath(image)))
        by_path = {path: (mode, uid, gid) for path, mode, uid, gid in inodes}
        # The pins double as parse guards: a walk that misparsed or
        # stopped early drops these, and a base image that changed
        # them moves the goalposts — either fails the build here.
        if not by_path.get("/usr/bin/sudo", (0, 0, 0))[0] & 0o4000:
            raise SystemExit(
                "/usr/bin/sudo is not setuid in the source image; "
                "the debugfs walk parse must have broken, or the "
                "source image changed"
            )
        if by_path.get("/var/cache/man", (0, 0, 0))[1:] == (0, 0):
            raise SystemExit(
                "/var/cache/man is root-owned in the source image "
                "(Debian ships it man:man); the walk parse or the "
                "base image changed"
            )
        with open(manifest, "w") as out:
            for path, mode, uid, gid in inodes:
                out.write(f"{mode:06o} {uid} {gid} {path}\n")
        special = sum(1 for _, mode, _, _ in inodes if mode & 0o7000)
        foreign = sum(1 for _, _, uid, gid in inodes if uid or gid)
        print(
            f"recorded {len(inodes)} inodes "
            f"({special} special-mode, {foreign} non-root)"
        )


    def do_apply(manifest, tree, expected_absent):
        """Restore the manifest's mode/uid/gid onto the packed tree,
        then assert the pins survived. expected_absent names
        special-mode paths the caller DELIBERATELY deleted; any
        other special-mode absence is drift and fails the build
        (no in-tree caller passes any today)."""
        restored = 0
        skipped = 0
        pins = {}
        with open(manifest) as entries:
            for line in entries:
                mode_s, uid_s, gid_s, path = line.split(" ", 3)
                path = path.rstrip("\n")
                mode = int(mode_s, 8)
                uid = int(uid_s)
                gid = int(gid_s)
                if path in PINS:
                    pins[path] = (mode, uid, gid)
                if not os.path.lexists(tree + path):
                    # Paths the build deleted or replaced between
                    # the walk and the pack (the kernel swap,
                    # netplan, resolv.conf) are expected absences —
                    # unless the inode carried a special bit:
                    # #169's guarantee, that no setuid/setgid/sticky
                    # path silently disappears, covers every
                    # special-mode inode beyond the pins and the
                    # declared expected_absent list.
                    if mode & 0o7000 and path not in expected_absent:
                        raise SystemExit(
                            f"special-mode path absent from the "
                            f"tree: {path}"
                        )
                    skipped += 1
                    continue
                if (
                    (mode & 0o170000) == 0o120000
                    or os.path.islink(tree + path)
                ):
                    # A symlink's stored mode is always 0777 and
                    # chmod follows links — it would wreck the
                    # target (or crash on a dangling one) — so a
                    # symlink on EITHER side of the walk/pack gap
                    # (the manifest recorded one, or the tree holds
                    # one where the manifest recorded a regular
                    # file) only chowns the link itself.
                    os.chown(
                        tree + path, uid, gid, follow_symlinks=False
                    )
                else:
                    # Neither side is a symlink: the manifest and
                    # the tree must agree on the inode TYPE. A
                    # directory standing where the manifest records
                    # a regular file (or the reverse) would take
                    # the other kind's mode silently — an
                    # untraversable 0640 directory ships that way —
                    # so the drift fails the build here.
                    if (mode & 0o170000) != (
                        os.lstat(tree + path).st_mode & 0o170000
                    ):
                        raise SystemExit(
                            f"inode type drift between the manifest "
                            f"and the tree: {path}"
                        )
                    os.chmod(tree + path, mode & 0o7777)
                    os.chown(
                        tree + path, uid, gid, follow_symlinks=False
                    )
                restored += 1
        if not restored:
            raise SystemExit("inode metadata manifest restored nothing")
        # A declared absence that is actually present rots unnoticed
        # otherwise: the declaration only matters on the absence
        # branch, so a stale entry (the build stopped deleting the
        # path) would silently pass forever.
        for path in expected_absent:
            if os.path.lexists(tree + path):
                raise SystemExit(
                    f"path declared expected-absent but present in "
                    f"the tree: {path}"
                )
        for pin in PINS:
            if pin in expected_absent:
                raise SystemExit(
                    f"metadata pin {pin} is declared expected-absent; "
                    f"a pin cannot be a deliberate deletion"
                )
            if pin not in pins or not os.path.lexists(tree + pin):
                raise SystemExit(
                    f"metadata pin lost from the tree or manifest: {pin}"
                )
            mode, uid, gid = pins[pin]
            st = os.lstat(tree + pin)
            if (
                st.st_uid != uid
                or st.st_gid != gid
                or st.st_mode & 0o7777 != mode & 0o7777
            ):
                raise SystemExit(
                    f"metadata pin mismatch on {pin}: want "
                    f"{mode & 0o7777:04o} {uid}:{gid}, tree has "
                    f"{st.st_mode & 0o7777:04o} {st.st_uid}:"
                    f"{st.st_gid}"
                )
        print(
            f"restored {restored} inodes "
            f"({skipped} absent since the walk)"
        )


    def main():
        usage = (
            f"usage: {sys.argv[0]} walk <image> <manifest> | "
            f"apply <manifest> <tree> [expected-absent-path ...]"
        )
        argv = sys.argv[1:]
        if len(argv) == 3 and argv[0] == "walk":
            do_walk(argv[1], argv[2])
        elif len(argv) >= 3 and argv[0] == "apply":
            do_apply(argv[1], argv[2], argv[3:])
        else:
            raise SystemExit(usage)


    if __name__ == "__main__":
        main()
  '';

  # The Debian root tree: convert the qcow2 to raw, slice the root
  # partition out (offset from the partition table, not hardcoded),
  # dump the ext4 contents with debugfs (unprivileged — no mount),
  # and lay the overlay on top. A fresh ext4 is built from the tree
  # later, so this stays a plain directory.
  debianRoot =
    pkgs.runCommand "msks-debian-root"
      {
        nativeBuildInputs = [
          pkgs.binutils # readelf: the rsync NEEDED-soname guard below
          pkgs.dpkg # dpkg-deb: unpack the pinned rsync deb
          pkgs.gnutar
          pkgs.qemu
          pkgs.e2fsprogs
          pkgs.kmod
          pkgs.lz4 # the staged apt lists (#783)
          pkgs.util-linux
          pkgs.xz # the staged apt lists (#783)
          (pkgs.python3.withPackages (ps: [ ]))
        ];
        # Suite metadata + fetchurl paths for the apt-lists
        # staging below (#783).
        aptListPairs = lib.concatMapStringsSep " " (
          s: "${s.suite},${s.mirror},${s.release},${s.packages}"
        ) aptLists;
      }
      ''
        set -eu
        # The tree builds in the derivation's scratch cwd (discarded
        # with it); the retained output is a single opaque root.tar.
        root=root-tree
        mkdir -p "$root"

        # qcow2 -> raw
        qemu-img convert -O raw ${debianImage} debian.raw

        # Slice the root partition: the GPT partition labeled/type
        # "Linux filesystem" (the cloud image keeps EFI + BIOS grub
        # partitions around it, which direct kernel boot does not
        # need).
        offset=$(sfdisk --json debian.raw | python3 ${guestCommon.partitionOffset})
        dd if=debian.raw of=root.part bs=512 skip=$((offset / 512)) status=none

        # ext4 -> tree (ownership errors are expected unprivileged: the
        # files land owned by the build user, and the setuid/setgid
        # bits drop — the metadata walk right below records what the
        # pack stage restores).
        debugfs -R "rdump / $root" root.part 2>/dev/null || true
        rm -rf "$root"/lost+found
        # rdump's stderr mixes benign ownership noise with real errors,
        # so the exit code is useless; assert the dump itself landed.
        for top in bin usr etc var lib boot; do
          test -d "$root/$top"
        done

        # Record every inode's mode/uid/gid below the root before
        # the tree diverges from the source image (#169's special
        # bits, #179's full ownership): the source image's own inode
        # metadata is the
        # authority — sudo, su, mount and the man cache come back
        # exactly as the distro ships them, and an image pin update
        # cannot silently drift the set (the walk's pins fail the
        # build first). The metadata cannot be set back on this tree
        # (the build sandbox is a user namespace; the kernel
        # refuses), so it rides a manifest to the fakeroot pack
        # stage, which applies it alongside the faked baseline
        # ownership.
        mkdir -p "$out"
        python3 ${inodeMeta} walk root.part "$out"/inode-metadata

        # The msks overlay.
        cp -a --no-preserve=ownership ${guestOverlay}/. "$root"/

        # The msks workspace user (#63): uid/gid 1000, locked
        # password (no sign-in — ssh keys are the road in), home on the persistent /home volume (#14) — the
        # identity seed creates it from /etc/skel on first boot
        # (#171), and the console helper creates a bare one if a
        # session ever precedes the seed — and bash as the shell.
        # cloud-init's own account creation stays off (the
        # 99-msks-users.cfg dropin), so this entry and the image's
        # system users are the whole account list the guest boots
        # with — the workspace's login user (#248), when it names
        # another account, is useradd-ed by the identity seed on
        # first boot. That makes this the only regular account:
        # load-bearing for host shares (#631) — the daemon's
        # fsdaemons.LOGIN_USER_UID expects the first seed-provisioned
        # login user to take uid 1001, so keep this the sole
        # regular account the image ships.
        grep -q '^msks:' "$root"/etc/passwd || printf '%s\n' \
          'msks:x:1000:1000:msks workspace user:/home/msks:/bin/bash' \
          >> "$root"/etc/passwd
        grep -q '^msks:' "$root"/etc/shadow || printf '%s\n' \
          'msks:!:19700:0:99999:7:::' \
          >> "$root"/etc/shadow
        grep -q '^msks:' "$root"/etc/group || printf '%s\n' \
          'msks:x:1000:' \
          >> "$root"/etc/group
        grep -q '^msks:' "$root"/etc/gshadow || printf '%s\n' \
          'msks:!::' \
          >> "$root"/etc/gshadow

        # The admin group both images grant passwordless sudo to
        # (#169, #248): wheel, the conventional name (NixOS ships
        # it; Debian does not, so the image creates it). gid 11 is
        # unassigned in Debian's base-passwd sequence (uucp 10,
        # man 12), asserted here so a base image change that claims
        # it fails the build, not the grant. The shipped workspace
        # user is a member; the identity seed joins the workspace's
        # login user at first boot.
        ! grep -q '^wheel:' "$root"/etc/group
        ! grep -q ':11:' "$root"/etc/group
        printf '%s\n' \
          'wheel:x:11:msks' \
          >> "$root"/etc/group
        grep -q '^wheel:' "$root"/etc/gshadow || printf '%s\n' \
          'wheel:!::' \
          >> "$root"/etc/gshadow

        # The generic kernel's module tree (#96): the guest's runtime
        # needs are the modprobe closure of the modules it loads —
        # virtio_net (egress NICs, #52), virtio_blk (udev alias
        # probing; the initrd loads it before root anyway), the
        # ACPI power-button pair (button + evdev: logind answers the
        # host-side graceful shutdown with a clean poweroff, #25),
        # isofs (the #41 NoCloud seed disk is iso9660),
        # crc32c-intel (the hardware crc32c ext4's metadata_csum
        # asks the crypto API for; udev autoloads it via its
        # x86cpu modalias), and the L3 recursion set (#82): the
        # nested-KVM trio (kvm-intel/kvm-amd; a workspace running
        # msksd boots inner workspace VMs through /dev/kvm — kvm,
        # irqbypass, and ccp ride in as their dependencies) and the
        # egress stack (tun for per-inner-workspace taps plus
        # the nftables/NAT and consent modules the daemon's
        # rulesets need, and what lets the image host workspaces
        # itself): hostsetup's MODULES plus the expression modules
        # the rulesets autoload — `reject with tcp reset` in a
        # table inet requests nft-expr-1-reject (nft_reject_inet;
        # nf_reject_ipv6 rides as its dep), `queue num` requests
        # nft-expr-queue (nft_queue) and binding the queue
        # requests nfnetlink-subsys-3 (nfnetlink_queue), and the
        # armed interceptor's `redirect to` (#199) requests
        # nft-expr-redir (nft_redir). A deployment host's full
        # tree answers those autoloads itself; the pruned tree
        # must ship them or the ruleset cannot install (#552).
        # button,
        # evdev, and isofs are modules in BOTH Debian flavors — the
        # old cloud image found them only because it shipped
        # Debian's whole tree, and the smoke tests caught button and
        # isofs missing when this closure first shipped without
        # them. The rest of the x86cpu set (aesni_intel and
        # friends) stays out by design: userspace crypto uses its
        # own CPU-feature code, and only kernel-side consumers miss
        # the modules. The closure is resolved mechanically with
        # modprobe --show-depends over depmod metadata generated
        # from the pinned deb and pinned at build time by comparing
        # the full tree's closure against the shipped tree's (the
        # assert below) — the set cannot drift from the kernel's
        # own dependency facts (the #36 bug class). A full install
        # ships the whole tree; the workspace's ~25MB of cloud
        # modules becomes thirty-three files (isofs's own cdrom
        # dependency included).
        runtimeModules="
          virtio_net
          virtio_blk
          button
          evdev
          isofs
          ${archModules}
          tun
          nf_tables
          nft_chain_nat
          nft_masq
          nft_ct
          nft_reject
          nft_reject_inet
          nf_reject_ipv4
          nf_nat
          nf_conntrack
          nfnetlink_queue
          nft_queue
          nft_redir
        "
        rm -rf "$root"/lib/modules/*
        rm -rf "$root"/usr/lib/modules/* 2>/dev/null || true
        rm -f "$root"/boot/vmlinuz-* "$root"/boot/initrd.img-* \
          "$root"/boot/System.map-* "$root"/boot/config-*
        modsrc=modprobe-base
        mkdir -p "$modsrc"/usr/lib/modules
        cp -a --no-preserve=ownership \
          "${genericKernel}"/usr/lib/modules/. "$modsrc"/usr/lib/modules/
        # kmod looks under <root>/lib/modules; the deb's own usrmerge
        # layout carries lib -> usr/lib as a symlink.
        ln -s usr/lib "$modsrc"/lib
        kver=$(ls "$modsrc"/usr/lib/modules | head -1)
        # The deb ships no depmod metadata (its postinst generates it
        # on the target); --show-depends needs it.
        find "$modsrc"/usr/lib/modules -type d -exec chmod u+w {} +
        depmod -b "$modsrc" "$kver"
        mkdir -p "$root"/usr/lib/modules/"$kver"
        for mod in $runtimeModules; do
          modprobe -d "$modsrc" -S "$kver" --show-depends "$mod" \
            | awk '/^insmod /{print $2}'
        done | sort -u | while read -r ko; do
          rel=''${ko#*modules/"$kver"/}
          mkdir -p "$root"/usr/lib/modules/"$kver"/"$(dirname "$rel")"
          cp "$modsrc"/usr/lib/modules/"$kver"/"$rel" \
            "$root"/usr/lib/modules/"$kver"/"$rel"
        done
        # modprobe reads modules.builtin to skip built-ins (virtio-pci
        # and virtiofs are built into the generic kernel): without
        # the file, every builtin alias resolves to a missing module.
        cp "$modsrc"/usr/lib/modules/"$kver"/modules.builtin \
          "$modsrc"/usr/lib/modules/"$kver"/modules.builtin.modinfo \
          "$modsrc"/usr/lib/modules/"$kver"/modules.order \
          "$root"/usr/lib/modules/"$kver"/
        cp "${genericKernel}"/boot/config-* "$root"/boot/

        # Runtime depmod over the shipped subset: modprobe — the
        # console port's module load, udev alias lookups — must
        # resolve within the tree the image actually carries.
        find "$root"/usr/lib/modules -type d -exec chmod u+w {} +
        depmod -b "$root" "$kver"
        test -s "$root"/usr/lib/modules/"$kver"/modules.dep
        # modprobe --show-depends exits 0 even when a dependency is
        # missing (it prints only what it found), so per-module
        # probes prove little: the guard compares the module-name
        # set the FULL tree resolves against the set the SHIPPED
        # tree resolves — a closure member lost from the image
        # fails the build, not the boot.
        full_closure=$(for mod in $runtimeModules; do
          modprobe -d "$modsrc" -S "$kver" --show-depends "$mod" \
            | awk '/^insmod /{print $2}'
        done | xargs -n1 basename | sort -u)
        tree_closure=$(for mod in $runtimeModules; do
          modprobe -d "$root" -S "$kver" --show-depends "$mod" \
            | awk '/^insmod /{print $2}'
        done | xargs -n1 basename | sort -u)
        if [ "$full_closure" != "$tree_closure" ]; then
          echo "guest module tree closure mismatch:" >&2
          echo "full tree resolves: $full_closure" >&2
          echo "shipped tree resolves: $tree_closure" >&2
          exit 1
        fi
        # The closure guard cannot see autoload names: the rulesets
        # ask for modules by nft expression/chain alias, and no
        # runtimeModules root depends on the expression modules —
        # the first cut of #552 shipped the backing libraries
        # (nft_reject, nf_reject_ipv4, nfnetlink_queue) and still
        # could not install its ruleset, and the second cut missed
        # the interceptor's redirect (nft_redir). Every autoload
        # name the daemon's rulesets carry (nft.py's queue_gate and
        # armed_rules: the consent reject/queue pieces, the armed
        # redirect, the NAT masquerade and ct matches, the nat
        # chain type) must resolve against the SHIPPED tree's own
        # depmod metadata or the build fails.
        rulesetAliases="
          nft-expr-1-reject
          nft-expr-queue
          nfnetlink-subsys-3
          nft-expr-redir
          nft-expr-masq
          nft-expr-ct
          nft-chain-1-nat
        "
        for alias in $rulesetAliases; do
          if ! modprobe -d "$root" -S "$kver" --show-depends "$alias" \
            | grep -q '^insmod '; then
            echo "guest module tree lacks a module for autoload alias: $alias" >&2
            exit 1
          fi
        done

        # Boot diet (#37): drop the wants symlinks of units a
        # workspace never uses. networkd and resolved stay (egress
        # workspaces get a NIC, #52; the overlay enables both);
        # timesyncd has no served clock until a resolver exists,
        # unattended-upgrades no repo to reach, e2scrub_reap no LVM
        # to reap. wait-online stays dropped: a link-less networkd
        # (the no-egress posture) never reaches "online", so sshd's
        # address ordering (#110) rides its own scoped oneshot
        # (msks-wait-address.service) instead of this target.
        wants="$root"/etc/systemd/system
        # The image ships some wants directories read-only; the build
        # owns them now.
        chmod u+w "$wants"/*.target.wants "$wants"/*.target.requires 2>/dev/null || true
        rm -f "$wants"/multi-user.target.wants/unattended-upgrades.service
        rm -f "$wants"/multi-user.target.wants/e2scrub_reap.service
        rm -f "$wants"/sysinit.target.wants/systemd-timesyncd.service
        rm -f "$wants"/network-online.target.wants/systemd-networkd-wait-online.service
        # The netplan renderer config is replaced by the overlay's own
        # .network unit (#52); the generator would only shadow it.
        chmod u+w "$root"/etc
        chmod -R u+w "$root"/etc/netplan
        rm -rf "$root"/etc/netplan

        # rsync (#110): Debian's own binary from the pinned deb —
        # only usr/bin/rsync is staged: nothing in the runtime needs
        # the deb's rrsync/rsync-ssl or its /usr/share scripts — an
        # operator wanting rrsync's scoped syncs installs it in the
        # workspace itself. (u+w: the overlay cp carries the store's
        # read-only dir modes.)
        #
        # The ELF guard (rsync #110; fd and rg #272; node and
        # claude #267): a binary staged from a pin — deb or
        # toolchain — runs against the tree's libraries, and the
        # guard fails the build the day that stops being true:
        # every NEEDED soname present, the ELF interpreter
        # resolvable, and every version symbol the binary requires
        # (GLIBC_*, OPENSSL_*) defined by the tree's copy of that
        # library — a pin rebuilt against newer symbols than the
        # image ships is the #36 bug class. Sonames and
        # version-need libraries resolve in /usr/lib and /lib
        # under multiarch (usrmerge makes the two the same
        # content). Only the "Version needs" section is parsed: a
        # binary that also defines versioned symbols (the
        # toolchain's bun-profile, BUN_1.2) would otherwise feed
        # its own definitions back in as needs. The strip regex
        # must be a bracket expression ([\[\]], the set of both
        # brackets): the two-character escape `\[\]` matches only
        # adjacent `[]`, the unstripped `[libx.so]` word is a glob,
        # and stdenv's nullglob then deletes it from the `for`
        # word list — the loop silently checks nothing (the #272
        # class). A pin that goes static fails here too: the
        # interpreter check below would otherwise pass vacuously.
        elf_guard() {
          bin=$1
          name=$(basename "$bin")
          for so in $(readelf -d "$bin" \
            | awk '/NEEDED/{gsub(/[\[\]]/,"",$NF); print $NF}'); do
            test -e "$root"/usr/lib/${multiarch}/"$so" \
              || test -e "$root"/lib/${multiarch}/"$so" \
              || { echo "$name needs $so, absent from the tree" >&2; \
                   exit 1; }
          done
          interp=$(readelf -l "$bin" \
            | awk '/interpreter/{gsub(/[\[\]]/,"",$NF); print $NF}')
          # A static pin would leave interp empty and pass the
          # check below vacuously — the pin's shape changed, fail
          # the build and restage deliberately.
          [ -n "$interp" ] \
            || { echo "$name has no interpreter; the pin went static" \
                 >&2; exit 1; }
          test -e "$root""$interp" \
            || { echo "$name loader $interp absent from the tree" >&2; \
                 exit 1; }
          reqs=$(readelf --version-info "$bin" \
            | awk '/Version needs section/{need=1; next} \
                /Version definition section/{need=0} \
                need && /File: /{f=$5} \
                need && /  Name: /{print f, $3}')
          while read -r so ver; do
            [ -n "$so" ] || continue
            lib="$root"/usr/lib/${multiarch}/"$so"
            [ -e "$lib" ] || lib="$root"/lib/${multiarch}/"$so"
            # Capture then grep — no pipe: `grep -q` exits at its
            # first match, and under pipefail a readelf still
            # writing its large output takes the SIGPIPE and the
            # pipeline reports failure DESPITE the match (the
            # #637 arm64 build hit the race; the match position in
            # the output moved with the arch).
            readelf --version-info "$lib" > verinfo.tmp || {
              echo "readelf failed on $lib" >&2; exit 1; }
            grep -q "Name: $ver" < verinfo.tmp || {
              echo "$name needs $ver from $so; the tree's " \
                   "copy is older" >&2; exit 1; }
          done <<<"$reqs"
        }
        chmod u+w "$root"/usr/bin
        mkdir -p rsync-deb
        dpkg-deb -x ${rsyncDeb} rsync-deb
        cp --no-preserve=ownership rsync-deb/usr/bin/rsync \
          "$root"/usr/bin/rsync
        elf_guard "$root"/usr/bin/rsync

        # fd-find and ripgrep (#272): Debian's own fd and rg for pi's
        # tool resolution (see the fdFindDeb pin) — staged from the
        # pinned debs the same way rsync is, binaries only, with the
        # same linkage guard. fd-find's usr/bin/fdfind is a symlink
        # into usr/lib/cargo/bin; both halves of the deb's layout
        # land in the tree exactly as apt would leave them.
        mkdir -p fd-deb rg-deb
        dpkg-deb -x ${fdFindDeb} fd-deb
        dpkg-deb -x ${ripgrepDeb} rg-deb
        install -D -m 0755 fd-deb/usr/lib/cargo/bin/fd \
          "$root"/usr/lib/cargo/bin/fd
        ln -s ../lib/cargo/bin/fd "$root"/usr/bin/fdfind
        install -D -m 0755 rg-deb/usr/bin/rg "$root"/usr/bin/rg
        elf_guard "$root"/usr/lib/cargo/bin/fd
        elf_guard "$root"/usr/bin/rg

        # The staged apt lists (#783): under the exact names apt
        # derives from the image's own mirror+file sources, an
        # InRelease plus the lz4-compressed Packages index — the
        # byte shape `apt-get update` itself writes (verified
        # against a live update's output). Staged, a fresh
        # workspace's `apt-get install` resolves with no update
        # run. The deb-src halves of the sources fetch nothing:
        # these lists serve installing; `apt-get source` still
        # needs a live update.
        mkdir -p "$root"/var/lib/apt/lists/partial
        for quad in $aptListPairs; do
          IFS=, read -r suite mirror rel pkg <<<"$quad"
          cp "$rel" \
            "$root"/var/lib/apt/lists/_etc_apt_mirrors_"''${mirror}"_dists_"''${suite}"_InRelease
          xz -dc "$pkg" | lz4 -q > \
            "$root"/var/lib/apt/lists/_etc_apt_mirrors_"''${mirror}"_dists_"''${suite}"_main_binary-${facts.debianArch}_Packages.lz4
        done

        # No baked host keys — ever (#110): each workspace generates
        # its own on first boot; an upstream image that started
        # shipping some would give every workspace the same keys.
        ! ls "$root"/etc/ssh/ssh_host_* >/dev/null 2>&1

        # Sanity: this must be a bootable Debian.
        test -x "$root"/sbin/init
        test -x "$root"/usr/bin/rsync
        test -x "$root"/usr/bin/fdfind
        test -x "$root"/usr/bin/rg
        # The sshd address-wait wiring's own units (#819's class):
        # the overlay's Before= and dropin name ssh.service and
        # ssh.socket, Debian's own names for them — the same
        # existence guard the Fedora build pins, so an upstream
        # rename or split fails the build here, not the ordering.
        test -e "$root"/usr/lib/systemd/system/ssh.service
        test -e "$root"/usr/lib/systemd/system/ssh.socket
        # The staged apt lists (#783): both halves of the pair
        # are present (an index without its InRelease leaves apt
        # reading lists it cannot attribute). The mirrors files
        # are canaries for the sources shape: the staged
        # filenames derive from the mirror+file scheme's own
        # naming (the `_etc_apt_mirrors_` prefix below is that
        # scheme baked in), and the security list is checked too
        # because a base image that reshaped either mirrors file
        # would silently orphan every staged list.
        test -f \
          "$root"/var/lib/apt/lists/_etc_apt_mirrors_debian.list_dists_trixie_main_binary-${facts.debianArch}_Packages.lz4
        test -f \
          "$root"/var/lib/apt/lists/_etc_apt_mirrors_debian.list_dists_trixie_InRelease
        test -f "$root"/etc/apt/mirrors/debian.list
        test -f "$root"/etc/apt/mirrors/debian-security.list
        test -x "$root"/usr/sbin/sshd
        # Sanity: the home-volume mount retry (#688) — the RUN's
        # target exists in the tree, and the rule's load-bearing
        # lines, not just the file's existence: a rule whose match
        # or verb drifted must fail the build here, not a
        # workspace boot that never retries the mount.
        test -x "$root"/usr/bin/systemctl
        grep -q 'ACTION=="add|change", SUBSYSTEM=="block"' \
          "$root"/etc/udev/rules.d/99-msks-home-mount.rules
        grep -q 'ENV{ID_FS_LABEL}=="msks-home"' \
          "$root"/etc/udev/rules.d/99-msks-home-mount.rules
        grep -q 'systemctl --no-block start home.mount' \
          "$root"/etc/udev/rules.d/99-msks-home-mount.rules
        # Sanity: the baked agent toolchain (#266) — an upstream
        # tarball or layout change must fail the build here, not
        # boot a workspace with a broken agent (the #36 bug class).
        # claude and pi are symlink chains from ~/.local/bin; the
        # homes loop below resolves each with test -x, proving the
        # whole chain. herdr is a plain file on the same dir.
        test -x "$root"/usr/local/bin/node
        test -x "$root"/usr/local/bin/npm
        test -x "$root"/usr/local/bin/npx
        # curl (#1430): herdr's updater shells out to it for the
        # manifest and the binary download — the base image
        # ships it, and a slimmer base would break `herdr
        # update` silently without this pin.
        test -x "$root"/usr/bin/curl
        # herdr (#1430) moved out of /usr/local into the per-user
        # install: nothing herdr-shaped stays under it.
        test ! -e "$root"/usr/local/bin/herdr
        test ! -e "$root"/usr/local/share/doc/herdr
        # claude (#1429) moved out of /usr/local into the per-user
        # native install: nothing claude-shaped stays under it.
        test ! -e "$root"/usr/local/bin/claude
        test ! -e "$root"/usr/local/lib/node_modules/@anthropic-ai
        # pi (#1428) moved out of /usr/local into the per-user
        # managed install: nothing pi-shaped stays under it.
        test ! -e "$root"/usr/local/bin/pi
        test ! -e "$root"/usr/local/lib/node_modules/pi-coding-agent
        # Sanity: the pi seeds landed in both homes (the overlay
        # loops the same pair).
        for home in etc/skel root; do
          test -f "$root"/"$home"/.pi/agent/extensions/llm-models.ts
          test -f \
            "$root"/"$home"/.pi/agent/extensions/msks-screenshot/index.ts
          test -f \
            "$root"/"$home"/.pi/agent/extensions/msks-screenshot/capture.ts
          test -f \
            "$root"/"$home"/.pi/agent/extensions/msks-screenshot/package.json
          test -f "$root"/"$home"/.pi/agent/settings.json
          # The managed install (#1428): the launcher on the PATH
          # hook's dir, the release tree it execs, the version
          # file naming it, and the marker pi's updater keys on.
          # test -x resolves the ~/.local/bin/pi symlink chain.
          test -x "$root"/"$home"/.local/bin/pi
          test -x "$root"/"$home"/.pi/agent/bin/pi
          test -f "$root"/"$home"/.pi/agent/install/managed-install.json
          test -f "$root"/"$home"/.pi/agent/install/current-version
          test -x \
            "$root"/"$home"/.pi/agent/install/releases/${toolchain.piVersion}/node_modules/.bin/pi
          # The Claude Code native install (#1429): the versioned
          # binary at ~/.local/share/claude/versions, the launcher
          # link at ~/.local/bin, and the contract the updater
          # walks — the file named for the pin, the launcher
          # resolving to it.
          test -x \
            "$root"/"$home"/.local/share/claude/versions/${toolchain.claudeVersion}
          test -x "$root"/"$home"/.local/bin/claude
          test \
            "$(readlink "$root"/"$home"/.local/bin/claude)" \
            = ../share/claude/versions/${toolchain.claudeVersion}
          # The per-user herdr install (#1430): the static binary
          # on the PATH hook's dir, with its license beside it.
          test -x "$root"/"$home"/.local/bin/herdr
          test -f "$root"/"$home"/.local/share/doc/herdr/LICENSE
        done
        # The PATH hook (#1428): /etc/profile's profile.d loop
        # sources it for every login shell, root included.
        test -f "$root"/etc/profile.d/msks-pi-local-bin.sh
        # The toolchain linkage guard (#267 review): the same
        # elf_guard the deb-staged tools get, for the two
        # dynamically linked tools. A future pin bump onto a newer
        # libc or a musl build fails here, not at the workspace's
        # first launch. herdr is asserted static below: it needs
        # nothing from the tree.
        elf_guard "$root"/usr/local/bin/node
        elf_guard \
          "$root"/etc/skel/.local/share/claude/versions/${toolchain.claudeVersion}
        ! readelf -l "$root"/etc/skel/.local/bin/herdr \
          | grep -q interpreter \
          || { echo "herdr is not static; the pin changed shape" >&2; \
               exit 1; }
        test -f "$root"/etc/skel/.local/share/doc/herdr/LICENSE
        # The launchers must execute (#272): test -x proves a
        # symlink chain, not a working interpreter — the bug this
        # closes shipped a cli.js whose shebang named a store node
        # no guest carries, and every launcher passed test -x. The
        # build sandbox runs no /usr/bin/env and no /lib64 loader,
        # so the env shebang is asserted byte-exact and each
        # dynamic tool runs through the tree's own loader with the
        # tree's libraries — the same world the guest execs it in.
        # (herdr is static and runs as-is, from the per-user
        # install's own path; pi runs under the staged
        # node, the interpreter its shebang resolves to on a real
        # guest; claude's launcher at ~/.local/bin/claude resolves
        # to the versioned binary the same world execs.) A scratch
        # HOME keeps the JS tools from writing into the build
        # user's home. The version greps pin output
        # shape, not version: the pins live in this file and
        # nix/agent-toolchain.nix.
        cli="$root"/etc/skel/.pi/agent/install/releases/${toolchain.piVersion}/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js
        [ "$(head -n 1 "$cli")" = '#!/usr/bin/env node' ] \
          || { echo "pi cli.js lost its env-node shebang" >&2; exit 1; }
        launcher="$root"/etc/skel/.pi/agent/bin/pi
        [ "$(head -n 1 "$launcher")" = '#!/bin/sh' ] \
          || { echo "pi launcher lost its sh shebang" >&2; exit 1; }
        # npm's launcher is the same class — a JS file behind an
        # env-node shebang — and comes straight from the Node
        # tarball, so the same byte-exact contract pins it cheaply.
        npmcli="$root"/usr/local/lib/node_modules/npm/bin/npm-cli.js
        [ "$(head -n 1 "$npmcli")" = '#!/usr/bin/env node' ] \
          || { echo "npm-cli.js lost its env-node shebang" >&2; exit 1; }
        ldso="$root"${sharedFacts.elfLoader}
        libpath="$root"/usr/lib/${multiarch}
        run_tool() { "$ldso" --library-path "$libpath" "$@"; }
        run_tool "$root"/usr/local/bin/node --version \
          | grep -q '^v[0-9][0-9.]*$'
        mkdir pi-home
        HOME="$PWD"/pi-home run_tool "$root"/usr/local/bin/node \
          "$root"/etc/skel/.pi/agent/install/releases/${toolchain.piVersion}/node_modules/.bin/pi --version \
          | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+$'
        "$root"/etc/skel/.local/bin/herdr --version \
          | grep -q '^herdr [0-9]'
        HOME="$PWD"/pi-home run_tool \
          "$root"/etc/skel/.local/bin/claude \
          --version | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+'
        run_tool "$root"/usr/bin/fdfind --version | head -1 \
          | grep -q '^fdfind [0-9]'
        run_tool "$root"/usr/bin/rg --version | head -1 \
          | grep -q '^ripgrep [0-9]'
        # The dropin's load-bearing line, not just the file's
        # existence: a typo'd printf must fail the build here, not
        # in the opt-in smoke.
        grep -q '^users: \[\]' \
          "$root"/etc/cloud/cloud.cfg.d/99-msks-users.cfg
        grep -q '^manage_etc_hosts: localhost$' \
          "$root"/etc/cloud/cloud.cfg.d/99-msks-etc-hosts.cfg
        # The image's own trees carry no home for the workspace user
        # (the seed makes it on the persistent volume) and none for
        # a cloud-image default account either (#171).
        ! test -e "$root"/home/msks
        ! test -e "$root"/home/debian

        # Every unit an ordering directive names must exist in the
        # tree (#818): systemd silently drops an After= that names
        # a missing unit — the console getty's hostname ordering
        # died that way when Debian's cloud-init dropped the
        # cloud-init.service name, and the boot raced on
        # undetected. A rename now fails the build, not the boot.
        # The walk covers every dropin below /etc/systemd/system
        # (the overlay's and the base image's own) plus the
        # regular unit files there (all ours; the base image
        # ships only symlinks and wants directories). Three name
        # shapes never sit in a search path as a file and resolve
        # their own way: an instance name (serial-getty@...
        # service) through its @.template file, an fstab-generated
        # .mount through the fstab line itself, and a udev .device
        # — minted at runtime, invisible to a tree. A % specifier
        # resolves per instance and is skipped for the same
        # reason. The fstab naming is systemd-escape's: / becomes
        # -, [A-Za-z0-9_.] pass, a leading . and every other
        # character escape — a mount point this cheap form cannot
        # spell fails the build rather than silently skipping its
        # check (#272's class). Two generator-minted shapes fail
        # loud by the same rule and want a case arm the day
        # someone orders against them: -.mount (the root mount
        # comes from the root= cmdline, not the fstab) and a
        # .automount (x-systemd.automount options).
        unit_search_paths="etc/systemd/system lib/systemd/system \
          usr/lib/systemd/system"
        unit_in_tree() {
          for dir in $unit_search_paths; do
            [ -e "$root/$dir/$1" ] && return 0
          done
          case $1 in
            *@*)
              template=''${1%%@*}@.''${1##*.}
              for dir in $unit_search_paths; do
                [ -e "$root/$dir/$template" ] && return 0
              done ;;
          esac
          return 1
        }
        fstab_mount_unit() {
          case $1 in
            /) printf '%s\n' '-.mount'; return 0 ;;
            /*/) fstab_mount_unit "''${1%/}"; return $? ;;
          esac
          case $1 in
            /*[!A-Za-z0-9_./]*)
              echo "fstab mount point $1 needs escaped unit-name characters" >&2
              return 1 ;;
            /*) ;;
            *) echo "relative fstab mount point: $1" >&2; return 1 ;;
          esac
          name=''${1#/}
          case $name in
            .*)
              echo "fstab mount point $1 needs escaped unit-name characters" >&2
              return 1 ;;
          esac
          printf '%s\n' "''${name//\//-}.mount"
        }
        fstab_mount_units=""
        while read -r spec mountpoint fstype options; do
          [ -n "$spec" ] || continue
          case $spec in '#'*) continue ;; esac
          # A swap line names no mount point ("none"); its unit is
          # a .swap the generator names from the device.
          [ "$fstype" = swap ] && continue
          munit=$(fstab_mount_unit "$mountpoint") || exit 1
          fstab_mount_units="$fstab_mount_units $munit"
        done < "$root"/etc/fstab
        ordering_name_resolves() {
          case $1 in
            *.device|*%*) return 0 ;;
            *.mount)
              unit_in_tree "$1" && return 0
              for munit in $fstab_mount_units; do
                [ "$munit" = "$1" ] && return 0
              done
              return 1 ;;
          esac
          unit_in_tree "$1"
        }
        check_ordering_names() {
          for unitname in $(awk '
              # The join mirrors the unit parser: a trailing
              # backslash becomes a space, so a name that ended
              # flush against it stays two names. Leading
              # whitespace and case fold the way the parser
              # accepts them; the char classes spell the two
              # names case-insensitively for the sub. Rebuilding
              # $0 (not a spare variable) is what makes the
              # joined record re-test — a backslash-continued
              # directive checks every name it carries, the
              # silent-skip form this gate exists to end. END
              # flushes a chunk left pending by a file that ends
              # mid-continuation.
              function emit(rec) {
                if (toupper(rec) ~ /^[ \t]*(AFTER|BEFORE)=/) {
                  sub(/^[ \t]*([Aa][Ff][Tt][Ee][Rr]|[Bb][Ee][Ff][Oo][Rr][Ee])=/, "", rec)
                  count = split(rec, words, /[ \t]+/)
                  for (i = 1; i <= count; i++)
                    if (words[i] != "") print words[i]
                }
              }
              /\\$/ { sub(/\\$/, ""); acc = acc $0 " "; next }
              { $0 = acc $0; acc = ""; emit($0) }
              END { emit(acc) }
            ' "$1"); do
            ordering_name_resolves "$unitname" \
              || { echo "$1 orders against $unitname: no such unit in the tree" \
                   >&2; exit 1; }
          done
        }
        while IFS= read -r file; do
          check_ordering_names "$file"
        done < <(find "$root"/etc/systemd/system -regextype posix-extended \
            -type f -regex '.*/etc/systemd/system/[^/]+\.d/[^/]+\.conf'
            find "$root"/etc/systemd/system -maxdepth 1 -type f)
        # A dropin directory whose own unit resolves to nothing is
        # the same silence (#818's Fedora case: ssh.service.d on an
        # image whose ssh unit is sshd.service) — systemd ignores
        # dropins below a name it cannot load, and every directive
        # they carry never exists.
        while IFS= read -r dropdir; do
          dropunit=''${dropdir##*/}
          ordering_name_resolves "''${dropunit%.d}" \
            || { echo "$dropdir: no such unit in the tree" >&2; exit 1; }
        done < <(find "$root"/etc/systemd/system -maxdepth 1 -type d \
            -name '*.d')

        # The intermediate rides the store as ONE opaque blob, never
        # as a tree: the store's auto-optimise hardlinks identical
        # files inside tree-shaped paths (the empty files form one
        # group of tens of thousands), a store path's contract covers
        # readable bytes, not inode identity — and mke2fs -d packs
        # hardlink groups as one inode, which once made the guest's
        # utmp writes surface in cloud-init's empty __init__.py. A
        # tarball cannot be deduped from inside, so no file OUTSIDE
        # this tree can join a group; rdump flattened the distro
        # tree's own hardlinks, but the overlay's cp -a preserves
        # the groups the store's auto-optimise made inside it (the
        # /root and /etc/skel toolchain copies share inodes), and
        # the pack stage's sizing walk counts each group once for
        # that reason. Sorted member order
        # keeps the tarball itself deterministic; the mtimes inside it
        # are NOT (depmod's outputs are build-time), and need not be —
        # byte-stability of the final image comes from
        # E2FSPROGS_FAKE_TIME plus the archive tar's --mtime=@1, not
        # from this hop.
        tar --sort=name --owner=0 --group=0 --numeric-owner \
          -C "$root" -cf "$out/root.tar" .
      '';

  # The drift guard the shared boot tree runs: the catalog label
  # must match the Debian tree this image actually wraps.
  versionGuard = ''
    shipped=$(tar -xOf "$root"/root.tar ./etc/debian_version)
    if [ "$shipped" != "${imageVersion}" ]; then
      echo "imageVersion ${imageVersion} != /etc/debian_version $shipped" >&2
      exit 1
    fi
  '';

in
# The shared pack tail (#1312): the fakeroot ext4 pack, the boot
# tree, the containerDisk archive, and the final output —
# nix/guest-common.nix, handed this extraction's record.
guestCommon.mkGuestTail {
  name = "msks-guest";
  inherit
    arch
    imageName
    imageVersion
    kernelCmdline
    imageProvisioner
    ;
  architecture = facts.debianArch;
  kernelFormat = facts.kernelFormat;
  root = debianRoot;
  # The kernel record: the deb's glob resolved once (kernelBits),
  # the minimal initramfs, and the version file.
  vmlinuz = "${kernelBits}/vmlinuz";
  initrd = "${minimalInitrd}/initrd";
  kernelVersionFile = "${kernelBits}/kernel-version";
  metaApplier = inodeMeta;
  metaManifest = "${debianRoot}/inode-metadata";
  # The baseline verdict (#1312): the manifest is walked BEFORE
  # the overlay lands, so overlay-added paths (the sudoers
  # dropin, the toolchain under /usr/local, the skeleton) never
  # appear in it — the chown -R 0:0 baseline covers exactly
  # those.
  chownBaseline = true;
  # Real distro /etc files whose modes need the last word after
  # the manifest apply.
  etcModeFixups = true;
  inherit versionGuard;
  passthru = {
    inherit
      debianImage
      genericKernel
      ;
  };
  description = "Debian ${imageVersion} cloud image, kernel $kernel_version, cloud-init, the egress module set and consent stack";
}
