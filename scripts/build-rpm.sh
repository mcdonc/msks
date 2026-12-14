#!/usr/bin/env bash
# Build the msks RPM (#1521, the #1521 RPM path's artifact): one
# package per architecture — x86_64 and aarch64, uname's own
# names are RPM's, the two platform-wheel legs — over the shared
# payload staging (scripts/build-pkg-payload.sh: the same tree
# the .deb ships, so the two artifacts cannot drift apart in
# payload) and the real rpm toolchain: rpmbuild runs inside a
# stock Fedora container, so the artifact is built by the
# implementation that consumes it. The payload staging runs on
# the host (curl, tar, the venv build's PyPI resolution)
# exactly as the deb's does; scripts/rpm/pack-in-container.sh
# packs and probes inside the container.
#
# Usage (from the repo root, on a host with docker or podman):
#   scripts/build-rpm.sh [x86_64|aarch64]
#
# The arch defaults to the host's own; the manylinux wheel for
# it must already sit in dist/. RUNTIME overrides the container
# runtime's command (local testing over podman), docker the
# default; BUILD_IMAGE overrides the stock Fedora image the
# toolchain runs in (fedora:45, the newest release the install
# legs verify).
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd .. && pwd -P)"
cd "$ROOT"

# The sourced library reads PKG_TOOL for its die/say prefixes;
# this file cannot see the use.
# shellcheck disable=SC2034
PKG_TOOL=build-rpm
# shellcheck source=scripts/build-pkg-payload.sh
# SC1091: the sibling source is present by construction, and
# the hook runs without -x.
# shellcheck disable=SC1091
source scripts/build-pkg-payload.sh

arch="${1:-$(uname -m)}"
runtime="${RUNTIME:-docker}"
build_image="${BUILD_IMAGE:-fedora:45}"

stage_payload "$arch" msks-rpm-postinst
say "staged msks $PKG_VERSION for $PKG_ARCH"

# --- the spec and the staged tree it packs ----------------------------

topdir="$PKG_WORK/rpmbuild"
mkdir -p "$topdir"/BUILD "$topdir"/RPMS "$topdir"/SOURCES \
  "$topdir"/SPECS "$topdir"/SRPMS
cp -a "$PKG_PAYLOAD" "$topdir/SOURCES/payload"
sed -e "s|@VERSION@|$PKG_VERSION|" scripts/rpm/msks.spec.in \
  >"$topdir/SPECS/msks.spec"

out="dist/msks-$PKG_VERSION-1.$PKG_ARCH.rpm"

# --- the pack: rpmbuild in the stock Fedora container -----------------

# rpmbuild writes as the container's root; the pack script
# chowns the artifact back to the invoking user at the end.
"$runtime" run --rm \
  -v "$ROOT:/repo" -v "$topdir:/topdir" \
  -e PKG_ARCH="$PKG_ARCH" -e PKG_VERSION="$PKG_VERSION" \
  -e OUT="$out" -e UID_ARG="$(id -u)" -e GID_ARG="$(id -g)" \
  "$build_image" bash /repo/scripts/rpm/pack-in-container.sh
