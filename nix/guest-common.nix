# The shared pack tail of the guest image builds (#1312).
#
# Each flavor file — guest-debian.nix, guest-fedora.nix,
# guest-nixos.nix — owns its extraction stage, the part that turns
# a distro artifact into the fixed record this module consumes:
#
#   root.tar     - the tree as one opaque tarball
#   the manifest - the metadata the fakeroot pack re-applies
#                  (optional), plus its applier
#   the kernel   - vmlinuz, initrd, and the kernel-version file
#
# This module owns everything downstream of that record — the pack
# into a fresh ext4, the boot tree, the image archive, and the
# final guest output — built once instead of as three copies that
# drifted. The drift points the copies carried, and the verdicts
# this unification made:
#
#   * partitionOffset was byte-identical in the Debian and Fedora
#     builds (both slice a cloud image's root partition by its
#     GPT type). It lives here; the NixOS flavor builds a tree and
#     never slices.
#   * The Debian pack's `chown -R 0:0` baseline (chownBaseline):
#     Debian's manifest is walked before the overlay lands, so
#     overlay-added paths never appear in it — the baseline covers
#     those. Fedora's manifest is the fakeroot session's own final
#     view, recorded after everything landed, so every path in the
#     tree is covered and the baseline is off. The NixOS flavor
#     ships no manifest at all — the baseline is its whole
#     metadata story.
#   * `chmod -R u+w` (Debian, NixOS) against `chmod -R u+rw`
#     (Fedora): unified to u+rw. mke2fs -d's open() reads the
#     tree's REAL mode (fakeroot fakes only the stat view), and
#     distro trees carry owner-unreadable modes — Fedora's 0000
#     /etc/shadow, execute-only setuid binaries. The image's own
#     modes come from the faked stat, never from these real modes,
#     so the wider pass is invisible to the output.
#   * `/bin/sh -e` (Debian, NixOS) against bash -e (Fedora) under
#     fakeroot: unified to /bin/sh. The pack script is POSIX, so
#     the host's own /bin/sh runs it unmodified.
#   * `PACK_TREE=work` against `PACK_TREE="$PWD"/work`: unified to
#     the absolute form, so the applier and mke2fs resolve the
#     tree identically whatever the working directory.
#   * The password-file and sudoers chmods (etcModeFixups): the
#     Debian and Fedora trees carry real distro /etc files whose
#     modes need the last word after the manifest apply. The NixOS
#     tree carries no /etc/shadow at all (activation materializes
#     /etc at boot), so the fixups are off there.
#   * The version-drift guard is genuinely per-flavor (each
#     extraction stage knows its own version label), so it stays
#     a parameter — versionGuard, a shell snippet the boot tree
#     runs against "$root"/root.tar.
#   * The applier seam: both manifest flavors run
#     `python3 "$applier" apply "$meta" "$tree"`, so the module
#     owns the call and each flavor supplies the pair
#     (metaApplier, metaManifest).
#
# The module also owns the per-arch facts that do not vary by
# flavor (#1314): the console device, the dynamic loader's path
# inside the tree, and the nested-KVM modprobe line. Both
# cloud-image flavors carry the same values per arch, so one
# table serves every flavor and a new one reads the table
# instead of re-declaring its own copy. What does vary by flavor
# — the pins and the kernel format — stays in the flavor file.
{
  lib,
  pkgs,
}:

{
  # The per-arch facts that do not vary by flavor (#1314),
  # keyed by uname arch. The console device: cloud-hypervisor's
  # aarch64 machine presents a PL011 UART, which Linux names
  # ttyAMA0; x86_64's 8250 is ttyS0 — every flavor's cmdline and
  # getty dropin carry it. The loader path: where the tree's
  # dynamic loader lives (x86_64 keeps it under /lib64, arm64
  # under /lib; identical in Debian and Fedora, so the flavor's
  # soname guards run tools through it). The KVM modprobe line:
  # the x86 pair with its fallbacks, plain kvm on arm64. The
  # soname search directories themselves vary by flavor (Debian
  # resolves under its multiarch triplets, Fedora under lib64)
  # and stay in the flavor files.
  archFacts = {
    x86_64 = {
      console = "ttyS0";
      elfLoader = "/lib64/ld-linux-x86-64.so.2";
      kvmModprobe = "modprobe kvm-intel || modprobe kvm-amd || true";
    };
    aarch64 = {
      console = "ttyAMA0";
      elfLoader = "/lib/ld-linux-aarch64.so.1";
      kvmModprobe = "modprobe kvm || true";
    };
  };

  # Parse sfdisk --json: print the byte offset of the Linux root
  # partition. The cloud images type the root partition by CPU: the
  # x86-64 and ARM64 root GUIDs (GPT's own per-arch "Linux root"
  # types) — either names this image's root. A separate file (not
  # inline) because nix ''-string de-indentation would mangle a
  # python block.
  partitionOffset = pkgs.writeText "msks-root-partition-offset.py" ''
    import json
    import sys

    table = json.load(sys.stdin)["partitiontable"]
    root_types = {
        "4F68BCE3-E8CD-4DB1-96E7-FBCAF984B709",  # Linux root (x86-64)
        "B921B045-1DF0-41C3-AF44-4C6F280D3FAE",  # Linux root (ARM64)
    }
    root = None
    for part in table["partitions"]:
        if part["type"].upper() in root_types:
            root = part
            break
    assert root is not None, "no Linux root partition found"
    print(root["start"] * table.get("sectorsize", 512))
  '';

  # Build the pack tail from the extraction record (see the header
  # for the drift verdicts). The parameters:
  #
  #   name             - the guest derivation's name (msks-guest,
  #                      msks-guest-fedora, msks-guest-nixos); the
  #                      inner derivations take it as a prefix.
  #   imageName/imageVersion - the catalog identity <name>:<version>.
  #   arch             - the manifest's uname arch (x86_64/aarch64).
  #   kernelFormat     - the manifest's kernel format (bzImage/Image).
  #   kernelCmdline    - the boot cmdline baked into image.json and
  #                      guest-manifest.json.
  #   architecture     - the OCI vocabulary (amd64/arm64) the image
  #                      archive labels the image with.
  #   description      - image.json's description; the
  #                      "$kernel_version" inside it expands at
  #                      build time from the version file.
  #   imageProvisioner - the declared seed-disk consumer.
  #   root             - the extraction output: root.tar and
  #                      whatever kernel bits it ships.
  #   vmlinuz, initrd, kernelVersionFile - the kernel record; the
  #                      version file is each flavor's own carrier
  #                      (Debian resolves its deb's glob once,
  #                      Fedora ships the tree's kver, NixOS writes
  #                      its eval-time version).
  #   metaApplier/metaManifest - the metadata manifest and its
  #                      applier; null means no restoration (the
  #                      NixOS flavor — activation owns its /etc).
  #   chownBaseline, etcModeFixups, versionGuard - the drift
  #                      verdicts, each stated at the flavor's call
  #                      site with the reason.
  #   passthru         - extra passthru attrs (the flavor's image
  #                      pins); imageArchive and kernelCmdline ride
  #                      the module's own.
  mkGuestTail =
    {
      name,
      imageName,
      imageVersion,
      arch,
      kernelFormat,
      kernelCmdline,
      architecture,
      description,
      imageProvisioner,
      root,
      vmlinuz,
      initrd,
      kernelVersionFile,
      metaApplier ? null,
      metaManifest ? null,
      chownBaseline ? false,
      etcModeFixups ? true,
      versionGuard ? null,
      passthru ? { },
    }:
    let
      hasMeta = metaApplier != null;

      # mke2fs -d packs a directory into an ext4 image without
      # mounting anything — the whole build stays unprivileged and
      # host-independent. One fakeroot session owns the tree and
      # builds the image: the untarred tree is owned by the build
      # user (mke2fs -d bakes the builder's ownership view
      # straight into the image — every inode would be
      # nobody:nogroup). Under fakeroot the chown/chmod are
      # recorded, not performed, and mke2fs -d's stat() reads the
      # faked ownership. The session also gives the password files
      # and the sudoers dropin their final modes (etcModeFixups)
      # and applies the extraction stage's metadata manifest, so
      # sudo and its setuid kin come back exactly as the distro
      # ships them.
      packScript = pkgs.writeText "msks-rootfs-pack.sh" ''
        set -eu
        tree="''${PACK_TREE:?}"
        img="''${PACK_IMG:?}"
        fake_epoch="''${PACK_FAKE_EPOCH:?}"
        ${lib.optionalString hasMeta ''
          meta="''${PACK_META:?}"
          applier="''${PACK_APPLIER:?}"
        ''}
        ${lib.optionalString chownBaseline ''
          # The root:root baseline for paths the manifest never
          # knew; the manifest, when present, then restores the
          # source image's own metadata wherever the path still
          # exists.
          chown -R 0:0 "$tree"
        ''}
        ${lib.optionalString hasMeta ''
          python3 "$applier" apply "$meta" "$tree"
        ''}
        ${lib.optionalString etcModeFixups ''
          # Last word, after the manifest apply: the manifest
          # carries the distro's own 0640 for the password pair
          # (re-asserted identically here), and the sudoers dropin
          # is overlay-added — never in the manifest — so its 0440
          # must be forced, not restored.
          chmod 0640 "$tree"/etc/shadow "$tree"/etc/gshadow
          chmod 0440 "$tree"/etc/sudoers.d/msks
        ''}
        # Size the image from THIS tree (#1434), counting what
        # mke2fs allocates. Three effects sit between a naive du
        # and the filesystem: du --apparent-size rounds the total,
        # not each file (the NixOS store tree's 105K small files
        # hide ~260 MiB of tail waste — the first cut of this
        # change sized from du and failed the pack mid-file);
        # mke2fs rounds every file up to whole blocks; and mke2fs
        # packs hardlink groups as ONE inode with one allocation
        # (the opaque-tar hop preserves the groups, and the
        # tree's /root and /etc/skel share most of the toolchain
        # through them). The count below walks unique inodes —
        # blocks per file, one per directory or symlink — so it
        # tracks the allocator on both flavors (a directory can
        # take more than one block, an inline symlink target
        # none; the margin absorbs the difference). Everything it
        # reads comes from the tarball's own bytes (sizes) and
        # hardlink members (the grouping), so the size follows
        # the tarball exactly. The tarball itself can vary with
        # the building host's store auto-optimise — a pre-existing
        # property of the extraction stage (a store without it
        # emits plain copies instead of hardlink members, and the
        # image grows with them).
        set -- $(find "$tree" -printf '%i %y %s\n' | awk '
          !seen[$1]++ {
            inodes++
            if ($2 == "f") { blocks += int(($3 + 4095) / 4096) }
            else { blocks++ }
          }
          END { print blocks, inodes }
        ')
        content=$1
        inodes=$2
        # Over content: the inode tables (256 B each; the +16384
        # matches -N below), the ext4 journal (mke2fs caps it at
        # 128 MiB), block bitmaps and group descriptors, and a
        # first-boot margin (the journal and cloud-init's state,
        # written before cloud-init's resizefs grows the
        # filesystem to the overlay's size — the base never takes
        # a durable write, the per-workspace overlay carries
        # them; 327 MiB of free blocks lands on the Debian tree,
        # 353 MiB on the NixOS one, the 5% reserve included in
        # the count).
        blocks=$(( content + (inodes + 16384) / 16 + 32768 + 4096 + 32768 ))
        # The default 5% root reserve rides the count too: the
        # guest's df reports it as reserved rather than free, so
        # the margin the comment claims is the space a non-root
        # writer can actually spend.
        blocks=$(( (blocks * 21 + 19) / 20 ))
        E2FSPROGS_FAKE_TIME="$fake_epoch" mke2fs -q -t ext4 -b 4096 -I 256 \
          -N $(( inodes + 16384 )) \
          -L msks-rootfs \
          -E hash_seed=00000000-0000-0000-0000-000000000000 \
          -d "$tree" "$img" "$blocks"
        E2FSPROGS_FAKE_TIME="$fake_epoch" tune2fs -U clear "$img" >/dev/null
      '';

      # The environment the pack script runs in, handed to the
      # fakeroot session as one assignment line: the tree, the
      # image, the fake epoch — and, when a manifest rides the
      # record, the manifest and its applier.
      packEnv = lib.concatStringsSep " " (
        [
          ''PACK_TREE="$PWD"/work''
          ''PACK_IMG="$out/rootfs.ext4"''
          ''PACK_FAKE_EPOCH="$fakeEpoch"''
        ]
        ++ lib.optionals hasMeta [
          ''PACK_META="$metaManifest"''
          ''PACK_APPLIER="$metaApplier"''
        ]
      );

      rootfs =
        pkgs.runCommand "${name}-rootfs"
          (
            {
              inherit root packScript;
              nativeBuildInputs = [
                pkgs.e2fsprogs
                pkgs.fakeroot
                pkgs.gnutar
              ]
              ++ lib.optionals hasMeta [ pkgs.python3 ];
              # 2010-01-01: E2FSPROGS_FAKE_TIME pins the ext4
              # timestamps, the half of byte-stability the archive
              # tar's --mtime=@1 is the other of.
              fakeEpoch = 1262304000;
            }
            // lib.optionalAttrs hasMeta {
              inherit
                metaApplier
                metaManifest
                ;
            }
          )
          ''
            set -eu
            mkdir -p "$out"
            # The tree arrives as one opaque tarball (see the
            # extraction stages). The blob stops the store's
            # auto-optimise from deduping it from OUTSIDE: files
            # identical across store paths cannot become shared
            # inodes in the image, the class the #14-era utmp bug
            # came from. Groups INSIDE the tree survive the hop —
            # cp -a and tar both preserve them, and the Debian
            # tree's /root and /etc/skel share most of the
            # toolchain that way — so mke2fs -d packs each group
            # as one inode (the sizing walk above counts them
            # once for exactly that reason). The shipped images
            # carry only read-only members in groups (the
            # toolchain copies, licenses, empty unit aliases): no
            # guest-writable path shares an inode, and a guest
            # write lands in the per-workspace overlay (#14),
            # never in the pristine base.
            mkdir work
            tar -C work -xf "$root"/root.tar
            # The untar runs as the build user (no --same-owner:
            # ownership rides the manifest, or the baseline chown),
            # and u+rw keeps every real file readable for mke2fs
            # -d's open() — open() reads the REAL mode (fakeroot
            # fakes only the stat view), and distro trees carry
            # owner-unreadable modes (Fedora's 0000 /etc/shadow,
            # execute-only setuid binaries). The fakeroot session
            # below re-applies the metadata; the image's own modes
            # come from the faked stat, never from these real
            # modes.
            chmod -R u+rw work
            # The pack script sizes the image from this tree and
            # carries the first-boot margin and the root reserve
            # itself (#1434; its own comment holds the sizing
            # verdicts — the base never takes a write, the
            # per-workspace overlay carries them, and cloud-init's
            # resizefs grows the filesystem on first boot).
            ${packEnv} fakeroot -- /bin/sh -e "$packScript"
          '';

      # The canonical image artifact's layer (#40): a
      # container-image convention tree — boot/ (kernel, initrd)
      # and disk/ (rootfs.ext4, image.json schema 2).
      # Self-describing: the archive alone builds a boot spec, no
      # sidecar metadata for foreign imports to miss.
      bootTree =
        pkgs.runCommand "${name}-boot-tree"
          {
            inherit
              root
              rootfs
              vmlinuz
              initrd
              kernelVersionFile
              ;
            inherit
              imageName
              imageVersion
              kernelCmdline
              ;
          }
          ''
            set -eu
            kernel_version=$(cat "$kernelVersionFile")
            mkdir -p "$out"/boot "$out"/disk
            cp "$vmlinuz" "$out"/boot/vmlinuz
            cp "$initrd" "$out"/boot/initrd.img
            cp "${rootfs}/rootfs.ext4" "$out"/disk/rootfs.ext4
            ${lib.optionalString (versionGuard != null) versionGuard}
            cat > "$out"/disk/image.json <<EOF
            {
              "schema": 2,
              "arch": "${arch}",
              "name": "${imageName}",
              "version": "${imageVersion}",
              "cmdline": "${kernelCmdline}",
              "kernel_version": "$kernel_version",
              "kernel_format": "${kernelFormat}",
              "description": "${description}",
              "capabilities": {"provisioner": "${imageProvisioner}"}
            }
            EOF
          '';

      # The image archive: the shared containerDisk packer (#40
      # review, shared since #250 — nix/image-archive.nix owns the
      # format: the podman-save layout, the uncompressed
      # byte-stable layer, the per-name:version image id).
      imageArchive = (pkgs.callPackage ./image-archive.nix { }).mkImageArchive {
        inherit
          bootTree
          imageName
          imageVersion
          architecture
          ;
      };

    in
    # The final output: the kernel, the initrd, the rootfs, the
    # archive, and the manifest that names them — the surface
    # every consumer (build-guest.sh, the smoke lanes, the
    # daemon's catalog import) boots from.
    pkgs.runCommand name
      {
        inherit
          root
          rootfs
          imageArchive
          vmlinuz
          initrd
          kernelVersionFile
          imageName
          imageVersion
          ;
        passthru = {
          inherit
            imageArchive
            kernelCmdline
            ;
        }
        // passthru;
      }
      ''
        set -eu
        mkdir -p "$out"
        kernel_version=$(cat "$kernelVersionFile")
        cp "$vmlinuz" "$out"/vmlinux
        cp "$initrd" "$out"/initrd
        cp "${rootfs}/rootfs.ext4" "$out"/rootfs.ext4
        # The canonical artifact: named by name-version, OCI
        # layout inside, zstd-compressed as a whole (the layer
        # tar inside stays plain — nix/image-archive.nix).
        cp "${imageArchive}" "$out/workspace-''${imageName}-''${imageVersion}.tar.zst"
        printf '%s' "workspace-''${imageName}-''${imageVersion}.tar.zst" > "$out"/image-archive-name
        printf '%s' "$kernel_version" > "$out"/kernel-version
        # An unquoted heredoc: $kernel_version expands in the
        # shell; the cmdline was interpolated by nix at eval time.
        cat > "$out"/guest-manifest.json <<EOF
        {
          "schema": 1,
          "arch": "${arch}",
          "kernel_version": "$kernel_version",
          "kernel_format": "${kernelFormat}",
          "cmdline": "${kernelCmdline}",
          "vmlinux": "vmlinux",
          "initrd": "initrd",
          "rootfs": "rootfs.ext4"
        }
        EOF
      '';
}
