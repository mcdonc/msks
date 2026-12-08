# The canonical image artifact packer (#40, shared by every guest
# build since #250): a container-image tar (`podman load`
# compatible) in the containerDisk convention — one layer carrying
# boot/ (kernel, initrd) and disk/ (rootfs.ext4, image.json schema
# 2). Importable with podman/skopeo/plain tar.
#
# The layout is the one `podman save` writes (manifest.json +
# <id>/{layer.tar,json,VERSION} + repositories; the format
# originates with `docker save`, which is the last time docker is
# mentioned here). The OUTER archive is zstd-compressed (#1434):
# the ext4's free space and its compressible contents both
# collapse under zstd, and the compressed form cuts the state-dir
# copy, the CI guest-dir cache, and every download by roughly 6x
# (the Debian archive: 2.31 GiB to 381 MiB). The layer tar inside
# stays uncompressed (members readable in place with `tar tf`,
# the containerDisk convention every reader keys on). Byte-stability holds on both
# halves: the tars sort names and zero timestamps and ownership,
# and the zstd leg runs single-threaded (`-T1`) at a fixed level,
# so identical rebuilds hash identically and the per-hash cache
# dedupes across hosts and CI. The pinned nixpkgs holds the zstd
# version fixed; a bump there changes the compressed bytes once,
# deliberately. Every reader of the outer archive already handles
# the compressed form: the daemon's import streams it through
# `tarfile.open(mode="r|*")` (auto-detects zst on Python 3.14,
# #564 verified live), `scripts/image_meta.py` uses the same
# transparent read, and `podman load` accepts a compressed
# docker-save archive. A plain uncompressed tar still imports
# unchanged — the operator-built recipe in docs/images.md keeps
# working.
#
# The level is 12, not 19: single-threaded -19 costs ~9 minutes
# on the 2.3 GiB Debian archive for ~10% smaller output (#1434
# measured 8m47s/360 MiB at -19 against 57s/399 MiB at -12). The
# nix build caches the result per input set, and the recurring
# costs (cache, download, state dir) all sit near the same size
# either way.
{
  lib,
  pkgs,
}:

{
  # bootTree: a directory holding boot/{vmlinuz,initrd.img} and
  # disk/{rootfs.ext4,image.json}. imageName/imageVersion: the
  # catalog identity (<name>:<version>) — they only pick the
  # RepoTag and the archive's file name; the manifest inside the
  # boot tree carries the authoritative image.json.
  # architecture: the container config's own vocabulary (amd64/
  # arm64 — Go/Debian names, not uname's), so podman and skopeo
  # see a correctly labeled image (#637).
  mkImageArchive =
    {
      bootTree,
      imageName,
      imageVersion,
      architecture ? "amd64",
    }:
    pkgs.runCommand "msks-image-archive"
      {
        inherit
          bootTree
          imageName
          imageVersion
          architecture
          ;
        nativeBuildInputs = [
          pkgs.gnutar
          pkgs.zstd
        ];
        imageId =
          "msks" + builtins.hashString "sha256" (imageName + ":" + imageVersion);
      }
      ''
        set -eu
        mkdir work
        # The layer: the containerDisk tree, uncompressed, sorted,
        # zeroed timestamps and ownership.
        tar --sort=name --mtime='@1' --owner=0 --group=0 --numeric-owner \
          -C "${bootTree}" -cf work/layer.tar .
        # Container-image bookkeeping.
        mkdir "work/$imageId"
        mv work/layer.tar "work/$imageId/layer.tar"
        printf '1.0' > "work/$imageId/VERSION"
        # A minimally valid image config: podman requires the rootfs
        # diff_ids (the uncompressed layer's digest), and the
        # architecture label names the guest inside (amd64/arm64).
        layer_digest=$(sha256sum "work/$imageId/layer.tar" | cut -d' ' -f1)
        printf '{"architecture":"%s","os":"linux","config":{},' \
          "$architecture" > "work/$imageId/json"
        printf '%s' \
          '"rootfs":{"type":"layers","diff_ids":["sha256:'"$layer_digest"'"]}}' \
          >> "work/$imageId/json"
        # Unquoted heredocs: the env-provided name/version/imageId
        # expand in the shell.
        cat > work/manifest.json <<EOF
        [{"Config":"$imageId/json","RepoTags":["workspace-''${imageName}:''${imageVersion}"],"Layers":["$imageId/layer.tar"]}]
        EOF
        cat > work/repositories <<EOF
        {"workspace-''${imageName}":{"''${imageVersion}":"$imageId"}}
        EOF
        # The outer archive ships zstd-compressed; the layer tar
        # above stays plain. Single-threaded at a fixed level, so
        # identical rebuilds hash identically (the header comment
        # holds the level verdict).
        tar --sort=name --mtime='@1' --owner=0 --group=0 --numeric-owner \
          -C work -cf - manifest.json repositories "$imageId" \
          | zstd -q -12 -T1 -c > "$out"
      '';
}
