#!/usr/bin/env bash
# Build the msks .deb (#1513, the #1511 apt path's artifact):
# one package per architecture — amd64 and arm64, the two
# platform-wheel legs — over the shared payload staging
# (scripts/build-pkg-payload.sh, #1521's factoring: the same
# tree the RPM ships, so the two artifacts cannot drift apart in
# payload) — the standalone CPython, the venv with the release's
# manylinux wheel, the pinned VMM, the unit with its uplink
# resolver, and the setuid helper, every file dpkg owns.
#
# The maintainer scripts drive the shared host-configuration
# path (#1512): scripts/deb/{postinst,prerm,postrm}.sh exec the
# venv's msks-deb-postinst console script; the postrm runs after
# dpkg removed the venv, so it is plain shell.
#
# Usage (from the repo root, any POSIX shell):
#   scripts/build-deb.sh [x86_64|aarch64]
#
# The arch defaults to the host's own; the manylinux wheel for
# it must already sit in dist/. Requires: curl, tar, sha256sum,
# dpkg-deb (dpkg 1.19.3+, for --root-owner-group), du, and sed,
# and the build needs the network once (PyPI, for the wheel's
# dependencies — the same resolution a pip install of the wheel
# performs).
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd .. && pwd -P)"
cd "$ROOT"

# The sourced library reads PKG_TOOL for its die/say prefixes;
# this file cannot see the use.
# shellcheck disable=SC2034
PKG_TOOL=build-deb
# shellcheck source=scripts/build-pkg-payload.sh
# SC1091: the sibling source is present by construction, and
# the hook runs without -x.
# shellcheck disable=SC1091
source scripts/build-pkg-payload.sh

arch="${1:-$(uname -m)}"
stage_payload "$arch" msks-deb-postinst

case "$PKG_ARCH" in
x86_64)
  debarch=amd64
  ;;
aarch64)
  debarch=arm64
  ;;
esac
say "staged msks $PKG_VERSION for $debarch ($PKG_ARCH)"

# --- the maintainer scripts -------------------------------------------

payload="$PKG_PAYLOAD"
install -D -m 0755 scripts/deb/postinst.sh "$payload/DEBIAN/postinst"
install -D -m 0755 scripts/deb/prerm.sh "$payload/DEBIAN/prerm"
install -D -m 0755 scripts/deb/postrm.sh "$payload/DEBIAN/postrm"

size_kb="$(du -sk "$payload" | cut -f1)"
sed -e "s|@VERSION@|$PKG_VERSION|" -e "s|@ARCH@|$debarch|" \
  -e "s|@SIZE@|$size_kb|" scripts/deb/control >"$payload/DEBIAN/control"
chmod 0644 "$payload/DEBIAN/control"

# --- the package -------------------------------------------------------

out="dist/msks-$PKG_VERSION-$debarch.deb"
dpkg-deb --root-owner-group -Zxz -b "$payload" "$out" ||
  die "dpkg-deb failed to build $out"

# The built package's own probes: the fields, and the files the
# acceptance criteria name — dpkg -L lists every one of them
# after install. grep reads the whole listing (no -q: an early
# exit SIGPIPEs dpkg-deb's tar over a payload this size).
[ "$(dpkg-deb -f "$out" Version)" = "$PKG_VERSION" ] ||
  die "the package's Version field is not $PKG_VERSION"
[ "$(dpkg-deb -f "$out" Architecture)" = "$debarch" ] ||
  die "the package's Architecture field is not $debarch"
listing="$(dpkg-deb -c "$out")"
printf '%s\n' "$listing" | grep "opt/msks/venv/bin/msksd" >/dev/null ||
  die "the package lists no /opt/msks/venv/bin/msksd"
printf '%s\n' "$listing" | grep "usr/lib/systemd/system/msksd.service" >/dev/null ||
  die "the package lists no unit"
printf '%s\n' "$listing" | grep "usr/libexec/msks/virtiofsd-as" >/dev/null ||
  die "the package lists no helper"
printf '%s\n' "$listing" | grep "usr/bin/cloud-hypervisor" >/dev/null ||
  die "the package lists no VMM"

say "built $out ($(du -h --apparent-size "$out" | cut -f1))"
