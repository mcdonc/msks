#!/usr/bin/env bash
# Build the msks .deb (#1513, the #1511 apt path's artifact):
# one package per architecture — amd64 and arm64, the two
# platform-wheel legs — assembled from the release's own
# artifacts, so the payload is the exact bytes the release
# publishes (the #1456 one-artifact contract):
#
#   /opt/msks/python     the standalone CPython 3.14 the host
#                        setup provisions (python-build-standalone,
#                        pinned by digest in bootstrap/pinned-sums,
#                        one row per arch)
#   /opt/msks/venv       the venv the arch's manylinux wheel is
#                        installed into (virtiofsd-as arrives
#                        inside it, msks/bin)
#   /usr/bin/cloud-hypervisor  the pinned VMM (#1511: in place of
#                        the runtime download — digest from
#                        bootstrap/pinned-sums, the v54.0 release
#                        the bootstrap wrapper pins)
#   /usr/lib/systemd/system/msksd.service  the unit, with the
#                        per-start egress uplink resolver at
#                        /usr/libexec/msks/msksd-uplink-resolver
#                        (#1295's shape)
#   /usr/libexec/msks/virtiofsd-as  the owner-exec helper, the
#                        binary the wheel bundles; the postinst
#                        grants its setuid shape (dpkg cannot
#                        ship privilege against a group it has
#                        not created)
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
# dpkg-deb (dpkg 1.19.3+, for --root-owner-group), du, sed, and
# the build needs the network once (PyPI, for the wheel's
# dependencies — the same resolution a pip install of the wheel
# performs).
#
# The venv is built at the payload's staging path and then
# rewritten to its install path: venvs are location-bound (the
# shebangs, the interpreter symlinks, pyvenv.cfg's home), so the
# build probes everything at the staging path first — the
# installed msks answers its version there — and the rewrite is
# a prefix strip the post-build sweep proves complete: no
# staging path survives under /opt/msks.
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd .. && pwd -P)"
cd "$ROOT"

die() {
  echo "build-deb: $1" >&2
  exit 1
}

say() {
  echo "build-deb: $1"
}

# --- the pins --------------------------------------------------------

PBS_TAG=20261208
PBS_PY=3.14.11
PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}"
VMM_URL="https://github.com/cloud-hypervisor/cloud-hypervisor/releases/download/v54.0"
PINNED="bootstrap/pinned-sums"

# --- the architecture ------------------------------------------------

arch="${1:-$(uname -m)}"
case "$arch" in
x86_64)
  debarch=amd64
  pbs_name="cpython-${PBS_PY}+${PBS_TAG}-x86_64-unknown-linux-gnu-install_only.tar.gz"
  vmm_name=cloud-hypervisor-static
  ;;
aarch64)
  debarch=arm64
  pbs_name="cpython-${PBS_PY}+${PBS_TAG}-aarch64-unknown-linux-gnu-install_only.tar.gz"
  vmm_name=cloud-hypervisor-static-aarch64
  ;;
*)
  die "no .deb artifacts for $arch hosts (x86_64, aarch64)"
  ;;
esac

# --- the wheel: the release's own bytes -------------------------------

wheel="$(ls dist/msks-*-py3-none-manylinux_2_17_"$arch".whl 2>/dev/null)" ||
  die "no manylinux wheel for $arch in dist/ — build the platform wheel first"
wheel="$(echo "$wheel" | head -1)"
name="${wheel##*/}"
version="${name#msks-}"
version="${version%%-*}"
case "$version" in
*.dev*)
  die "refusing to package the dev build $version"
  ;;
esac
say "packaging $name as msks ${version} for $debarch"

# --- the fetch-and-verify shape --------------------------------------

verify_sum() {
  local file="$1" want
  want="$(grep "  $2\$" "$PINNED" | cut -d' ' -f1)"
  [ -n "$want" ] || die "$2 carries no row in $PINNED — add the pin"
  local got
  got="$(sha256sum "$file" | cut -d' ' -f1)"
  [ "$got" = "$want" ] ||
    die "$2 digest mismatch (want $want, got $got) — refresh the row in $PINNED"
}

fetch() {
  local url="$1" dest="$2"
  curl -LsSf --retry 3 -o "$dest" "$url" ||
    die "the download failed: $url"
}

# --- the payload tree -------------------------------------------------

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
payload="$work/payload"
staged_opt="$payload/opt/msks"

fetch "$PBS_URL/$pbs_name" "$work/$pbs_name"
verify_sum "$work/$pbs_name" "$pbs_name"
mkdir -p "$staged_opt"
tar -xzf "$work/$pbs_name" -C "$staged_opt"
[ -x "$staged_opt/python/bin/python3.14" ] ||
  die "the standalone CPython unpacked without python/bin/python3.14"

# The venv over the payload's own interpreter, with the release
# wheel installed — the dependency resolution a pip install of
# the wheel performs, the same shape the setup tool's venv phase
# lands on a host.
pbs_python="$staged_opt/python/bin/python3.14"
"$pbs_python" -m venv "$staged_opt/venv"
"$staged_opt/venv/bin/python" -m pip install --quiet "$wheel"

# The strongest probe, before the rewrite makes the paths
# target-only: the installed msks answers its own version, and
# the console scripts the unit and maintainer scripts exec are
# on the venv's bin.
"$staged_opt/venv/bin/python" -c "import importlib.metadata as m; print(m.version('msks'))" |
  grep -qx "$version" ||
  die "the venv holds an msks that does not answer $version"
"$staged_opt/venv/bin/msks" --version | grep -qx "msks $version" ||
  die "the venv's msks console script does not answer 'msks $version'"
[ -x "$staged_opt/venv/bin/msksd" ] ||
  die "the venv carries no msksd console script"
[ -x "$staged_opt/venv/bin/msks-deb-postinst" ] ||
  die "the venv carries no msks-deb-postinst console script"

# The helper the wheel bundles — the manylinux wheel must carry
# it (the pure wheel cannot serve the .deb's host pieces).
helper="$staged_opt/venv/lib/python3.14/site-packages/msks/bin/virtiofsd-as"
[ -f "$helper" ] ||
  die "the wheel bundles no virtiofsd-as — the platform wheel is the .deb's source"

# --- the VMM: the pinned static release -------------------------------

fetch "$VMM_URL/$vmm_name" "$work/$vmm_name"
verify_sum "$work/$vmm_name" "$vmm_name"
chmod 0755 "$work/$vmm_name"
"$work/$vmm_name" --version >/dev/null ||
  die "the pinned cloud-hypervisor does not run on this host"

# --- the location rewrite ---------------------------------------------

# venvs are location-bound: the interpreter symlinks, the
# scripts' shebangs, and pyvenv.cfg's home all name the staging
# path. The rewrite strips the staging prefix down to /opt/msks
# — a move to the install path — and the sweep below proves it
# complete.
for link in python python3 python3.14; do
  target="$(readlink "$staged_opt/venv/bin/$link" 2>/dev/null || true)"
  case "$target" in
  "$payload"/*)
    ln -sfn "${target#"$payload"}" "$staged_opt/venv/bin/$link"
    ;;
  esac
done
find "$staged_opt/venv/bin" -maxdepth 1 -type f -exec \
  sed -i "s|$staged_opt|/opt/msks|g" {} +
sed -i "s|$staged_opt|/opt/msks|g" "$staged_opt/venv/pyvenv.cfg"
# The sweep proves the rewrite complete over the text contract —
# shebangs, pyvenv.cfg, any path a tool reads. Bytecode is
# skipped (-I): a .pyc embeds the compile-time source path in
# its code objects, a string tracebacks alone read, and a pyc
# whose path names the staging tree stays valid (python checks
# the source's mtime and size, never the path).
[ -z "$(grep -rI "$payload" "$staged_opt" || true)" ] ||
  die "the venv still names the staging path — the rewrite missed a file"

# --- the host pieces ---------------------------------------------------

install -D -m 0755 "$work/$vmm_name" "$payload/usr/bin/cloud-hypervisor"
install -D -m 0755 "$helper" "$payload/usr/libexec/msks/virtiofsd-as"
install -D -m 0644 scripts/deb/msksd.service \
  "$payload/usr/lib/systemd/system/msksd.service"
install -D -m 0755 scripts/deb/msksd-uplink-resolver.sh \
  "$payload/usr/libexec/msks/msksd-uplink-resolver"

install -D -m 0755 scripts/deb/postinst.sh "$payload/DEBIAN/postinst"
install -D -m 0755 scripts/deb/prerm.sh "$payload/DEBIAN/prerm"
install -D -m 0755 scripts/deb/postrm.sh "$payload/DEBIAN/postrm"

size_kb="$(du -sk "$payload" | cut -f1)"
sed -e "s|@VERSION@|$version|" -e "s|@ARCH@|$debarch|" \
  -e "s|@SIZE@|$size_kb|" scripts/deb/control >"$payload/DEBIAN/control"
chmod 0644 "$payload/DEBIAN/control"

# --- the package -------------------------------------------------------

out="dist/msks-$version-$debarch.deb"
dpkg-deb --root-owner-group -Zxz -b "$payload" "$out" ||
  die "dpkg-deb failed to build $out"

# The built package's own probes: the fields, and the files the
# acceptance criteria name — dpkg -L lists every one of them
# after install. grep reads the whole listing (no -q: an early
# exit SIGPIPEs dpkg-deb's tar over a payload this size).
[ "$(dpkg-deb -f "$out" Version)" = "$version" ] ||
  die "the package's Version field is not $version"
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
