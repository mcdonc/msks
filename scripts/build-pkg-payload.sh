#!/usr/bin/env bash
# The shared payload staging for the msks OS packages (#1521):
# the tree both packers lay down — the .deb's (#1513) and the
# RPM's — staged once and packed twice, so the two artifacts
# cannot drift apart in payload:
#
#   /opt/msks/python     the standalone CPython 3.14 the host
#                        setup provisions (python-build-standalone,
#                        pinned by digest in bootstrap/pinned-sums,
#                        one row per arch)
#   /opt/msks/venv       the venv the arch's manylinux wheel is
#                        installed into (virtiofsd-as arrives
#                        inside it, msks/bin)
#   /usr/bin/cloud-hypervisor  the pinned VMM (in place of the
#                        runtime download — digest from
#                        bootstrap/pinned-sums, the v54.0 release
#                        the bootstrap wrapper pins)
#   /usr/lib/systemd/system/msksd.service  the unit, with the
#                        per-start egress uplink resolver at
#                        /usr/libexec/msks/msksd-uplink-resolver
#                        (#1295's shape)
#   /usr/libexec/msks/virtiofsd-as  the owner-exec helper, the
#                        binary the wheel bundles; the packers'
#                        configure scriptlets grant its setuid
#                        shape (a package cannot ship privilege
#                        against a group it has not created)
#
# Sourced, never exec'd: scripts/build-deb.sh and
# scripts/build-rpm.sh source it after setting PKG_TOOL (their
# own name, for the die/say prefixes) and call
#
#   stage_payload <arch> <console-script>
#
# which stages the tree above and sets, for the caller's use:
#
#   PKG_ARCH     the uname architecture (x86_64, aarch64 — RPM's
#                own names; the .deb maps them to amd64/arm64)
#   PKG_VERSION  the release version the wheel carries
#   PKG_PAYLOAD  the staged payload root (a throwaway tree the
#                trap removes at exit)
#   PKG_WORK     the staging work directory, for the packers'
#                own scratch
#
# The console-script argument names the maintainer entry the
# packer's scriptlets exec (msks-deb-postinst or
# msks-rpm-postinst); the staging probes it beside the daemon's
# own entries, before the location rewrite makes the paths
# target-only.
#
# The venv is built at the payload's staging path and then
# rewritten to its install path: venvs are location-bound (the
# shebangs, the interpreter symlinks, pyvenv.cfg's home), so the
# build probes everything at the staging path first — the
# installed msks answers its version there — and the rewrite is
# a prefix strip the post-build sweep proves complete: no
# staging path survives under /opt/msks.
#
# Requires: curl, tar, sha256sum, du, sed, and the build needs
# the network once (PyPI, for the wheel's dependencies — the
# same resolution a pip install of the wheel performs).

# --- the pins --------------------------------------------------------

PBS_TAG=20261208
PBS_PY=3.14.11
PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}"
VMM_URL="https://github.com/cloud-hypervisor/cloud-hypervisor/releases/download/v54.0"
PINNED="bootstrap/pinned-sums"

die() {
  echo "${PKG_TOOL:-pkg}: $1" >&2
  exit 1
}

say() {
  echo "${PKG_TOOL:-pkg}: $1"
}

# --- the payload tree -------------------------------------------------

stage_payload() {
  local arch="$1" console="$2"
  case "$arch" in
  x86_64)
    pbs_name="cpython-${PBS_PY}+${PBS_TAG}-x86_64-unknown-linux-gnu-install_only.tar.gz"
    vmm_name=cloud-hypervisor-static
    ;;
  aarch64)
    pbs_name="cpython-${PBS_PY}+${PBS_TAG}-aarch64-unknown-linux-gnu-install_only.tar.gz"
    vmm_name=cloud-hypervisor-static-aarch64
    ;;
  *)
    die "no package artifacts for $arch hosts (x86_64, aarch64)"
    ;;
  esac
  # The contract globals the sourcing packer reads after the
  # call; this module cannot see their use.
  # shellcheck disable=SC2034
  PKG_ARCH=$arch

  # --- the wheel: the release's own bytes --------------------------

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
  # The contract global the sourcing packer reads after the
  # call; this module cannot see its use.
  # shellcheck disable=SC2034
  PKG_VERSION=$version
  say "packaging $name"

  # --- the fetch-and-verify shape ----------------------------------

  local want got
  verify_sum() {
    want="$(grep "  $2\$" "$PINNED" | cut -d' ' -f1)"
    [ -n "$want" ] || die "$2 carries no row in $PINNED — add the pin"
    got="$(sha256sum "$1" | cut -d' ' -f1)"
    [ "$got" = "$want" ] ||
      die "$2 digest mismatch (want $want, got $got) — refresh the row in $PINNED"
  }

  fetch() {
    curl -LsSf --retry 3 -o "$2" "$1" ||
      die "the download failed: $1"
  }

  PKG_WORK="$(mktemp -d)"
  trap 'rm -rf "$PKG_WORK"' EXIT
  local payload="$PKG_WORK/payload"
  # The contract global the sourcing packer reads after the
  # call; this module cannot see its use.
  # shellcheck disable=SC2034
  PKG_PAYLOAD=$payload
  local staged_opt="$payload/opt/msks"

  fetch "$PBS_URL/$pbs_name" "$PKG_WORK/$pbs_name"
  verify_sum "$PKG_WORK/$pbs_name" "$pbs_name"
  mkdir -p "$staged_opt"
  tar -xzf "$PKG_WORK/$pbs_name" -C "$staged_opt"
  [ -x "$staged_opt/python/bin/python3.14" ] ||
    die "the standalone CPython unpacked without python/bin/python3.14"

  # The venv over the payload's own interpreter, with the release
  # wheel installed — the dependency resolution a pip install of
  # the wheel performs, the same shape the setup tool's venv phase
  # lands on a host.
  #
  # The ambient PYTHONPATH stays outside: a building host's own
  # python path (NixOS's sitecustomize trick appends the
  # profile's site-packages to every python it runs) would make
  # pip answer "already satisfied" from packages the venv must
  # resolve from PyPI itself — a venv missing every dependency
  # the host happens to carry. The venv resolves alone.
  unset PYTHONPATH PYTHONHOME
  local pbs_python="$staged_opt/python/bin/python3.14"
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
  [ -x "$staged_opt/venv/bin/$console" ] ||
    die "the venv carries no $console console script"

  # The helper the wheel bundles — the manylinux wheel must carry
  # it (the pure wheel cannot serve a package's host pieces).
  local helper="$staged_opt/venv/lib/python3.14/site-packages/msks/bin/virtiofsd-as"
  [ -f "$helper" ] ||
    die "the wheel bundles no virtiofsd-as — the platform wheel is the package's source"

  # --- the VMM: the pinned static release --------------------------

  fetch "$VMM_URL/$vmm_name" "$PKG_WORK/$vmm_name"
  verify_sum "$PKG_WORK/$vmm_name" "$vmm_name"
  chmod 0755 "$PKG_WORK/$vmm_name"
  "$PKG_WORK/$vmm_name" --version >/dev/null ||
    die "the pinned cloud-hypervisor does not run on this host"

  # --- the location rewrite -----------------------------------------

  # venvs are location-bound: the interpreter symlinks, the
  # scripts' shebangs, and pyvenv.cfg's home all name the staging
  # path. The rewrite strips the staging prefix down to /opt/msks
  # — a move to the install path — and the sweep below proves it
  # complete.
  local link target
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

  # --- the host pieces ------------------------------------------------

  install -D -m 0755 "$PKG_WORK/$vmm_name" "$payload/usr/bin/cloud-hypervisor"
  install -D -m 0755 "$helper" "$payload/usr/libexec/msks/virtiofsd-as"
  install -D -m 0644 scripts/pkg/msksd.service \
    "$payload/usr/lib/systemd/system/msksd.service"
  install -D -m 0755 scripts/pkg/msksd-uplink-resolver.sh \
    "$payload/usr/libexec/msks/msksd-uplink-resolver"
}
