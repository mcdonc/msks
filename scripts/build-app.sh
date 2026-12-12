#!/usr/bin/env bash
# Build msks.app (#1452, phase 1 of #1447): the existing GUI
# client inside a drag-to-Applications bundle — the launcher
# stubs, the Info.plist, the icns, the client dependency set
# frozen out of uv.lock (#1451), and the ad-hoc hardened-
# runtime signature. Hand-rolled over a relocatable
# python-build-standalone prefix; the #1450 spike's README
# (spikes/macos-app/) records why: Briefcase rejects the Qt
# wheels we pin by default, owns the project shape, and gives
# the prune no hook.
#
# The phase-2 prerequisites ride the bundle too (#1456): a
# digest-pinned limactl and the native guest agent under
# Contents/Resources/{bin,share/lima/}, the msksd VM template
# under Resources/guest/, and the daemon's own wheel under
# Resources/wheels/ — no guest image bytes (Debian stays the
# distributor; the build's smoke refuses them).
#
# Usage (from the repo root, inside the devenv shell):
#   scripts/build-app.sh [--out DIR] [--release-name]
#
# The default output is dist/msks.app (and dist/msks.app.zip);
# --release-name names the zip msks-<version>-macos-arm64.app.zip
# instead — the release asset's name (#1453), the version read
# from the wheel by the same fail-fast pattern below, so the
# name exists in this file alone and no workflow re-derives it.
# --out must be a plain relative path under the repo root: the
# build removes $OUT/msks.app, $OUT/msks.app.zip, and every
# $OUT/msks-*-macos-arm64.app.zip (a glob — a saved older
# release zip in a custom --out dir is the blast radius)
# before staging them fresh.
#
# Requires: bash 3.2-safe (the stock macOS /bin/bash and the
# GitHub macOS runner images ship 3.2), uv (the lock's reader:
# it exports the client set and builds the wheel), clang,
# codesign, curl, tar, unzip, iconutil, and otool (the engines'
# linkage guard). The bundled interpreter
# is fetched once under vendor/ and pinned by sha256.
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd .. && pwd -P)"
cd "$ROOT"
APPDIR=scripts/app

# --- pins ---------------------------------------------------------

PBS_TAG=20261208
PBS_PY=3.14.11
PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}/cpython-${PBS_PY}+${PBS_TAG}-aarch64-apple-darwin-install_only_stripped.tar.gz"
PBS_SHA256=a69f847675d178c7569555ba9d5972eacbc35c537a9dae8cfe659aace7bff657

# Lima (#1456), pinned by digest the way nix/ pins its fetches
# and the interpreter above: one tarball carries both binaries
# the VM phases need. bin/limactl is a statically linked Go
# binary with no framework deps; share/lima/
# lima-guestagent.Linux-aarch64.gz is the native guest agent,
# which Lima 2.3.1 REQUIRES beside the limactl that runs it —
# it resolves <limactl-dir>/../share/lima/ (usrlocal.
# GuestAgentBinary) and refuses to start a VM without it, so
# the bundle stages the same prefix shape the tarball ships.
# The lima-additional-guestagents tarball carries the
# non-native archs alone (x86_64, riscv64, ...) — the aarch64
# agent rides this one, and the bundle needs no second fetch.
# 2.3.1 stands above the template's minimumLimaVersion floor
# (2.2.1, the template's own statement); the current release
# is the security-current choice (Lima's 2026 guest-agent
# CVEs). A bump is a PR that changes both lines below.
LIMA_VERSION=2.3.1
LIMA_URL="https://github.com/lima-vm/lima/releases/download/v${LIMA_VERSION}/lima-${LIMA_VERSION}-Darwin-arm64.tar.gz"
LIMA_SHA256=79d2b6c357cfd1c4a93ead440d7f545c5b5e159d1c2090c4a2b418cfa4198bc1
LIMA_AGENT="share/lima/lima-guestagent.Linux-aarch64.gz"

# The dictation engines (#1465), pinned by digest like every
# fetch above: whisper.cpp's source release (MIT) and FFmpeg's
# (LGPL-2.1-or-later under the configure line below —
# --disable-gpl keeps every GPL component out). No upstream
# macOS binary exists for either (whisper.cpp ships none;
# Homebrew's bottles link their own prefix), so the builder
# compiles both — the engines step below records why. A bump is
# a PR that changes a version line and its digest together.
WHISPER_VERSION=v1.9.6
WHISPER_URL="https://github.com/ggml-org/whisper.cpp/archive/refs/tags/${WHISPER_VERSION}.tar.gz"
WHISPER_SHA256=7ab15dc88022d2425ad94dcffd8abbf1b6d7018089b4e48d6b40780738e0b445

# The whisper.cpp build's recipe: a static binary with Metal
# embedded and nothing else built. The engines' cache key folds
# this in beside the ffmpeg configure line (#1502), so a recipe
# change over the same versions rebuilds.
WHISPER_CMAKE="-DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_METAL=ON -DGGML_METAL_EMBED_LIBRARY=ON -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_EXAMPLES=ON -DWHISPER_BUILD_SERVER=OFF -DWHISPER_BUILD_TOOLS=OFF"

FFMPEG_VERSION=8.1.2
FFMPEG_URL="https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz"
FFMPEG_SHA256=464beb5e7bf0c311e68b45ae2f04e9cc2af88851abb4082231742a74d97b524c

# The minimal LGPL FFmpeg: the avfoundation input device (the
# pw-record shim's capture), the s16le raw output with its
# encoder, the file and pipe protocols, the aresample filter
# chain, and the decoders the device can hand over. Nothing
# else — no network, no muxers beyond the one, no GPL anywhere.
# The xlib/libxcb kills keep the build host's X libraries out of
# the link: configure autodetects a Homebrew libX11 and adds it
# to the binary's libraries wholesale (#1502), and the engines
# must run on a Mac with no Homebrew; libdrm is the same
# autodetection's Linux sibling, killed for belt and braces.
# The linkage guard below is the net over whatever else the
# host carries — these flags are the first line, not the
# contract's only defense.
FFMPEG_CONFIGURE="--disable-gpl --disable-nonfree --disable-version3 --disable-doc --disable-programs --enable-ffmpeg --disable-ffprobe --disable-ffplay --disable-everything --enable-avdevice --enable-indev=avfoundation --enable-muxer=pcm_s16le --enable-encoder=pcm_s16le --enable-protocol=file,pipe --enable-filter=aresample,aformat,anull,abuffer,buffer --enable-decoder=aac,pcm_s16le,pcm_f32le --enable-swresample --arch=arm64 --disable-xlib --disable-libxcb --disable-libdrm"

# --- arguments ----------------------------------------------------

OUT=dist
RELEASE_NAME=0
while [ $# -gt 0 ]; do
  case "$1" in
  --release-name)
    RELEASE_NAME=1
    shift
    ;;
  --out)
    if [ $# -lt 2 ]; then
      echo "--out needs a value" >&2
      exit 64
    fi
    OUT="$2"
    shift 2
    ;;
  --out=*)
    OUT="${1#--out=}"
    shift
    ;;
  *)
    echo "unknown argument: $1" >&2
    exit 64
    ;;
  esac
done

# --out must be a plain relative path (the build removes
# $OUT/msks.app and both zip names, and an absolute path would
# be destroyed sight unseen)...
case "$OUT" in
/*)
  echo "--out refuses an absolute path" >&2
  exit 64
  ;;
esac
case "/${OUT%/}/" in
"//" | *"../"* | *"/./"*)
  echo "--out must be a plain relative path with no . or .. components" >&2
  exit 64
  ;;
esac
# ...and its resolved target must sit under the repo root: a
# symlinked --out is followed by rm -rf, and the textual check
# above cannot see it. (The spike's guard checked the path as
# written; this is the resolved-path check its README asked
# for.)
mkdir -p "$OUT"
RESOLVED_OUT="$(cd "$OUT" && pwd -P)"
if [ "$RESOLVED_OUT" = "$ROOT" ] || [ "${RESOLVED_OUT#"$ROOT"/}" = "$RESOLVED_OUT" ]; then
  echo "--out must resolve under $ROOT (got $RESOLVED_OUT)" >&2
  exit 64
fi

command -v uv >/dev/null || {
  echo "uv is required (the lock's reader): install it, or run" >&2
  echo "this inside the devenv shell" >&2
  exit 69
}

APP="$OUT/msks.app"
CONT="$APP/Contents"
PREFIX="$CONT/Resources/Python"
PY="$PREFIX/bin/python3.14"
T_START=$(date +%s)
# A failing build leaves no scratch behind: the requirements
# temp file, the exec-argv pin's scratch tree, and the
# --start-vm arm's two probe trees are the only artifacts the
# build creates outside dist/ and vendor/, and the EXIT trap
# owns them all.
REQ="$(mktemp "${TMPDIR:-/tmp}/msks-client-requirements.XXXXXX")"
ARGV_TREE=""
ARM_HOME=""
ARM_LIMA=""
trap 'rm -f "$REQ"; rm -rf "${ARGV_TREE:-}" "${ARM_HOME:-}" "${ARM_LIMA:-}"' EXIT

step() { printf '\n== %s\n' "$*"; }
note() { printf '   %s\n' "$*"; }

# arm64 only, refused up front: the interpreter, the Qt
# wheels' arm64 slices, and the launcher are all arm64, and on
# an Intel Mac the failure would otherwise arrive late (the
# aarch64 interpreter dies at the first pip call, after the
# 23 MB download).
if [ "$(uname -m)" != "arm64" ]; then
  echo "msks.app is Apple-Silicon-only (arm64); this host is $(uname -m)" >&2
  exit 65
fi

# The bundled interpreter must not see the session's Python
# environment — on a dev host the devenv shell exports
# PYTHONPATH (nix's sitecustomize) and VIRTUAL_ENV, and the
# nix profile's site-packages land on the interpreter's
# sys.path: pip's "already satisfied" check scans sys.path, so
# any requirement the profile provides is silently skipped
# and never installed into the bundle (measured: pyyaml
# skipped under the devenv shell, installed from a bare
# shell). The launcher (scripts/app/launcher.c) scrubs the
# same variables at runtime for the same reason.
PBS_ENV=(env -u PYTHONHOME -u PYTHONPATH -u VIRTUAL_ENV
  PYTHONNOUSERSITE=1)

# --- 1. the wheel and the client set ------------------------------

step "the wheel and the client dependency set (uv.lock)"
# The client set comes from the lock, not the resolver: the
# client group (#1451) is exported frozen — its pins are what
# scripts/check_client_deps.py already proved resolve pure or
# macOS arm64 wheels, so pip never compiles. The export
# carries every pin's sha256, and pip verifies each artifact
# it downloads against it — a redirected index (PIP_INDEX_URL,
# pip.conf) serves different bits and fails the hash check,
# so the install is the lock's, not the network's.
# --no-emit-project: the msks wheel itself is installed
# separately (--no-deps, the group's sibling), so the export
# names exactly the frozen set.
uv export --frozen --only-group client --no-emit-project \
  --no-emit-workspace >"$REQ"
note "$(grep -c '==' "$REQ") pinned requirements from the client group"

# The wheel: the tree's own, built fresh unless one is handed
# over (MSKS_WHEEL=/path/to/msks-*.whl). Building here keeps a
# clean checkout a one-command build. And the pick is
# single-match, not newest-wins: `sort -r | head -1` orders
# wheel names lexically (0.15.9 beats 0.15.10), so a stale
# wheel in dist/ would silently win after a version bump and
# the bundle would ship old code with a green build — exactly
# the failure the find was supposed to prevent. Two wheels in
# dist/ is a refuse, not a choice.
if [ -z "${MSKS_WHEEL:-}" ]; then
  uv build --wheel
fi
if [ -z "${MSKS_WHEEL:-}" ]; then
  WHEEL_COUNT=$(find "$ROOT"/dist -maxdepth 1 -name 'msks-*.whl' -print 2>/dev/null | wc -l | tr -d ' ')
  if [ "$WHEEL_COUNT" -ne 1 ]; then
    echo "dist/ holds $WHEEL_COUNT msks wheels — exactly one (the fresh build) is unambiguous;" >&2
    echo "delete the stale ones or set MSKS_WHEEL=/path/to/msks-*.whl" >&2
    exit 64
  fi
  WHEEL="$(find "$ROOT"/dist -maxdepth 1 -name 'msks-*.whl' -print 2>/dev/null | head -1)"
else
  WHEEL="$MSKS_WHEEL"
fi
if [ -z "$WHEEL" ]; then
  echo "no msks wheel found in dist/ and uv build produced none" >&2
  exit 64
fi
# The wheel name's version segment (the wheel spec normalizes
# a version with underscores, never a hyphen). A name the
# pattern cannot read is a failure, not a silent pass-through:
# a dev build's tag would otherwise land whole in
# CFBundleVersion (CI runs on untagged commits).
VERSION="$(basename "$WHEEL" | sed -nE 's/^msks-([^-]+)-.+\.whl$/\1/p')"
if [ -z "$VERSION" ]; then
  echo "cannot read a version from $(basename "$WHEEL")" >&2
  exit 64
fi
note "wheel: $(basename "$WHEEL")"
ZIP="$OUT/msks.app.zip"
if [ "$RELEASE_NAME" = 1 ]; then
  ZIP="$OUT/msks-${VERSION}-macos-arm64.app.zip"
fi

# --- 2. the bundled interpreter -----------------------------------

step "python-build-standalone ${PBS_PY} (${PBS_TAG})"
mkdir -p "$ROOT/vendor"
# The cache check keys on the pin, not on the tree's mere
# presence: a bumped PBS_TAG with a warm vendor/ must refetch
# (and re-verify the sha of) the new tar ball — a presence-only
# check would fail open exactly when the pin changes, running
# green while shipping the old interpreter under the new
# tag's name. The stamp sits beside the unpacked tree, never
# inside it (the bundle would carry it otherwise).
if [ "$(cat "$ROOT/vendor/pbs.tag" 2>/dev/null || true)" != "$PBS_TAG" ] ||
  [ ! -x "$ROOT/vendor/python-standalone/bin/python3.14" ]; then
  # A bumped pin with a warm vendor/ refetches, the lima block's
  # own rule: the stale tarball leaves before the download guard.
  if [ "$(cat "$ROOT/vendor/pbs.tag" 2>/dev/null || true)" != "$PBS_TAG" ]; then
    rm -f "$ROOT/vendor/pbs.tar.gz"
  fi
  # Download to a .part and move into place: a killed curl
  # leaves no half tar ball for the sha check to puzzle over.
  if [ ! -f "$ROOT/vendor/pbs.tar.gz" ]; then
    curl -sL -o "$ROOT/vendor/pbs.tar.gz.part" "$PBS_URL"
    mv "$ROOT/vendor/pbs.tar.gz.part" "$ROOT/vendor/pbs.tar.gz"
  fi
  echo "$PBS_SHA256  $ROOT/vendor/pbs.tar.gz" | shasum -a 256 -c - >/dev/null ||
    {
      echo "sha256 mismatch on vendor/pbs.tar.gz" >&2
      exit 65
    }
  rm -rf "$ROOT/vendor/python-standalone"
  tar xzf "$ROOT/vendor/pbs.tar.gz" -C "$ROOT/vendor"
  mv "$ROOT/vendor/python" "$ROOT/vendor/python-standalone"
  echo "$PBS_TAG" >"$ROOT/vendor/pbs.tag"
fi
note "vendor/python-standalone ($(du -sh "$ROOT/vendor/python-standalone" | cut -f1) unpacked, pinned $PBS_TAG)"

# --- 3. the bundle skeleton ---------------------------------------

step "staging $APP"
rm -rf "$APP" "$OUT/msks.app.zip" "$OUT"/msks-*-macos-arm64.app.zip \
  "$OUT"/dictation-engines-*-macos-arm64.tar.gz "$OUT"/engines-staging
mkdir -p "$CONT/MacOS" "$CONT/Resources/bin"
ditto "$ROOT/vendor/python-standalone" "$PREFIX"
note "Contents/Resources/Python: the relocatable prefix (bin, lib, include, share)"

# --- 3b. the phase-2 prerequisites (#1456) ------------------------

step "the phase-2 prerequisites: limactl, the guest agent, the template, the wheel"
# The cache check keys on the pin, like the interpreter's: a
# bumped LIMA_VERSION with a warm vendor/ refetches and
# re-verifies, and the stamp sits beside the unpacked files.
if [ "$(cat "$ROOT/vendor/lima.tag" 2>/dev/null || true)" != "$LIMA_VERSION" ] ||
  [ ! -x "$ROOT/vendor/lima/bin/limactl" ] ||
  [ ! -f "$ROOT/vendor/lima/$LIMA_AGENT" ]; then
  # A bumped pin with a warm vendor/ refetches: the old tarball
  # leaves before the download guard can keep it, so the new pin
  # verifies against the new bytes instead of refusing on a
  # mismatch the operator has no named remedy for.
  if [ "$(cat "$ROOT/vendor/lima.tag" 2>/dev/null || true)" != "$LIMA_VERSION" ]; then
    rm -f "$ROOT/vendor/lima.tar.gz"
  fi
  if [ ! -f "$ROOT/vendor/lima.tar.gz" ]; then
    curl -sL -o "$ROOT/vendor/lima.tar.gz.part" "$LIMA_URL"
    mv "$ROOT/vendor/lima.tar.gz.part" "$ROOT/vendor/lima.tar.gz"
  fi
  echo "$LIMA_SHA256  $ROOT/vendor/lima.tar.gz" | shasum -a 256 -c - >/dev/null ||
    {
      echo "sha256 mismatch on vendor/lima.tar.gz" >&2
      exit 65
    }
  rm -rf "$ROOT/vendor/lima"
  mkdir -p "$ROOT/vendor/lima"
  # Only the files the bundle carries leave the tarball — the
  # templates, the man pages, and the non-native agents stay
  # behind. The LICENSE rides with them: Apache-2.0 §4 wants
  # recipients of the binaries to receive the license text, and
  # every other redistributed component in this bundle carries
  # its own (the wheels through dist-info, the interpreter its
  # LICENSE.txt).
  tar xzf "$ROOT/vendor/lima.tar.gz" -C "$ROOT/vendor/lima" \
    ./bin/limactl "./${LIMA_AGENT}" ./share/doc/lima/LICENSE
  echo "$LIMA_VERSION" >"$ROOT/vendor/lima.tag"
fi
mkdir -p "$CONT/Resources/share/lima" \
  "$CONT/Resources/guest" "$CONT/Resources/wheels"
# limactl arrives ad-hoc signed (Lima's release builds), the
# same shape every nested Mach-O in this bundle carries — the
# seal's deep strict verify accepts it, and only the app's own
# two stubs take the hardened-runtime signature in step 10.
ditto "$ROOT/vendor/lima/bin/limactl" "$CONT/Resources/bin/limactl"
# The agent stays gzipped (Lima decompresses a .gz itself, and
# prefers the compressed name): 7.9 MB against 20 unpacked.
ditto "$ROOT/vendor/lima/$LIMA_AGENT" "$CONT/Resources/$LIMA_AGENT"
ditto "$ROOT/vendor/lima/share/doc/lima/LICENSE" \
  "$CONT/Resources/share/lima/LICENSE"
# The msksd VM template, read out of the wheel the bundle
# carries: the daemon and the template it boots are one
# artifact by construction (a local MSKS_WHEEL of an older
# release cannot stage a newer template beside it), and the
# app's caller reads it without a Python import —
# Contents/Resources/guest/, beside the agent it renders
# against.
unzip -p "$WHEEL" msks/client/hostsetup_macos/assets/msksd-vm.yaml \
  >"$CONT/Resources/guest/msksd-vm.yaml"
# The in-VM daemon's wheel (#1456): the same bytes the build
# installed into the client tree, carried for the onboarding's
# --wheel path — the app and its daemon are one build by
# construction, and no bootstrap step reaches PyPI for msks.
cp "$WHEEL" "$CONT/Resources/wheels/$(basename "$WHEEL")"
note "Contents/Resources/bin/limactl: $(
  du -sh "$CONT/Resources/bin/limactl" | cut -f1
) (Lima $LIMA_VERSION, ad-hoc signed)"
note "Contents/Resources/$LIMA_AGENT: $(
  du -sh "$CONT/Resources/$LIMA_AGENT" | cut -f1
) (the native guest agent)"
note "Contents/Resources/guest/msksd-vm.yaml and wheels/$(basename "$WHEEL")"

# --- 3c. the dictation engines (#1465) ------------------------------

# The engines the bundled app's first dictate downloads — built
# here, from pinned source, and shipped as a RELEASE ASSET the
# app fetches by baked digest at the pill's first click: no
# upstream macOS binaries exist (whisper.cpp ships none;
# Homebrew's bottles link other bottles' dylibs and die outside
# a brew prefix), and building both ourselves is the one route
# that pins the licenses the issue asks for — whisper.cpp is
# MIT and the minimal FFmpeg below is LGPL-2.1-or-later
# (--disable-gpl --disable-nonfree --disable-version3), a
# license the bundle never touches otherwise.
#
# whisper.cpp builds as ONE static binary with the Metal
# kernels embedded (-DGGML_METAL_EMBED_LIBRARY=ON), so the
# engines tree carries no dylibs and no metallib beside them.
# FFmpeg builds with exactly what the pw-record shim drives:
# the avfoundation input device, the s16le raw muxer and its
# encoder, the file and pipe protocols, and the aresample
# filter — the configuration line is recorded in the pins and
# in SOURCE.txt beside the binaries.
#
# The whole tarball is ~10 MB; the pins file baked into the
# bundle names its URL (this release's own asset), its sha256,
# and each engine file's own sha256 — the per-use
# re-verification the app's controller runs at every recording
# start.
command -v cmake >/dev/null || {
  echo "cmake is required (the whisper.cpp build): run this" >&2
  echo "inside the devenv shell, which carries it" >&2
  exit 69
}
command -v otool >/dev/null || {
  echo "otool is required (the engines' linkage guard): run this" >&2
  echo "inside the devenv shell, which carries it" >&2
  exit 69
}

step "the dictation engines: whisper.cpp and FFmpeg, from pinned source"
ENGINES_CACHE="$ROOT/vendor/engines"
# The cache's key: the pinned versions AND both build recipes —
# the ffmpeg configure line and the whisper cmake flags — a
# recipe change over the same versions must rebuild, or a warm
# cache keeps shipping the old binary (#1502: the fix would
# never have landed with the versions alone as the key).
ENGINES_TAG="${WHISPER_VERSION}+${FFMPEG_VERSION}+$(printf '%s\n%s' "$FFMPEG_CONFIGURE" "$WHISPER_CMAKE" | shasum -a 256 | cut -d' ' -f1)"
mkdir -p "$ROOT/vendor" "$ENGINES_CACHE/bin"
if [ "$(cat "$ROOT/vendor/engines.tag" 2>/dev/null || true)" != "$ENGINES_TAG" ] ||
  [ ! -x "$ENGINES_CACHE/bin/whisper-cli" ] ||
  [ ! -x "$ENGINES_CACHE/bin/ffmpeg" ]; then
  rm -rf "$ENGINES_CACHE"
  mkdir -p "$ENGINES_CACHE/bin"

  # whisper.cpp: pinned source, static binary, Metal embedded.
  if [ ! -f "$ROOT/vendor/whisper-src.tar.gz" ]; then
    curl -sL -o "$ROOT/vendor/whisper-src.tar.gz.part" "$WHISPER_URL"
    mv "$ROOT/vendor/whisper-src.tar.gz.part" "$ROOT/vendor/whisper-src.tar.gz"
  fi
  echo "$WHISPER_SHA256  $ROOT/vendor/whisper-src.tar.gz" | shasum -a 256 -c - >/dev/null ||
    {
      echo "sha256 mismatch on vendor/whisper-src.tar.gz" >&2
      exit 65
    }
  rm -rf "$ROOT/vendor/whisper-src"
  mkdir -p "$ROOT/vendor/whisper-src"
  tar xzf "$ROOT/vendor/whisper-src.tar.gz" -C "$ROOT/vendor/whisper-src" --strip-components=1
  # The recipe's words are the flags, split on purpose
  # (shellcheck disable=SC2086).
  # shellcheck disable=SC2086
  cmake -S "$ROOT/vendor/whisper-src" -B "$ROOT/vendor/whisper-src/build" $WHISPER_CMAKE >/dev/null
  cmake --build "$ROOT/vendor/whisper-src/build" --target whisper-cli --parallel "$(sysctl -n hw.ncpu)" >/dev/null
  cp "$ROOT/vendor/whisper-src/build/bin/whisper-cli" "$ENGINES_CACHE/bin/"
  cp "$ROOT/vendor/whisper-src/LICENSE" "$ENGINES_CACHE/COPYING.whisper.cpp"

  # FFmpeg: pinned source, the minimal LGPL configuration the
  # pins and SOURCE.txt record. --disable-everything keeps the
  # closure to the named components; the xlib/libxcb/libdrm
  # kills keep the build host's X libraries out of the link
  # (#1502 — configure autodetects a Homebrew libX11 and adds it
  # to the binary's libraries wholesale), and the linkage guard
  # below refuses whatever else the host offered: the binary
  # must name system frameworks alone.
  if [ ! -f "$ROOT/vendor/ffmpeg-src.tar.xz" ]; then
    curl -sL -o "$ROOT/vendor/ffmpeg-src.tar.xz.part" "$FFMPEG_URL"
    mv "$ROOT/vendor/ffmpeg-src.tar.xz.part" "$ROOT/vendor/ffmpeg-src.tar.xz"
  fi
  echo "$FFMPEG_SHA256  $ROOT/vendor/ffmpeg-src.tar.xz" | shasum -a 256 -c - >/dev/null ||
    {
      echo "sha256 mismatch on vendor/ffmpeg-src.tar.xz" >&2
      exit 65
    }
  rm -rf "$ROOT/vendor/ffmpeg-src"
  mkdir -p "$ROOT/vendor/ffmpeg-src"
  tar xf "$ROOT/vendor/ffmpeg-src.tar.xz" -C "$ROOT/vendor/ffmpeg-src" --strip-components=1
  # The configure line's words are the flags, split on purpose
  # (shellcheck disable=SC2086).
  # shellcheck disable=SC2086
  (cd "$ROOT/vendor/ffmpeg-src" && ./configure $FFMPEG_CONFIGURE >/dev/null)
  make -C "$ROOT/vendor/ffmpeg-src" -j"$(sysctl -n hw.ncpu)" ffmpeg >/dev/null
  cp "$ROOT/vendor/ffmpeg-src/ffmpeg" "$ENGINES_CACHE/bin/"
  cp "$ROOT/vendor/ffmpeg-src/COPYING.LGPLv2.1" "$ENGINES_CACHE/COPYING.ffmpeg"

  # The engines' smoke: both binaries answer, and the one
  # component the whole build exists for — avfoundation — is
  # named by ffmpeg's own device list (a configure regression
  # that dropped it fails here, not at the user's first
  # recording).
  "$ENGINES_CACHE/bin/whisper-cli" --help >/dev/null
  "$ENGINES_CACHE/bin/ffmpeg" -version >/dev/null
  "$ENGINES_CACHE/bin/ffmpeg" -hide_banner -devices 2>/dev/null | grep -q avfoundation || {
    echo "the built ffmpeg carries no avfoundation device; the" >&2
    echo "configure line must name it" >&2
    exit 65
  }
  echo "$ENGINES_TAG" >"$ROOT/vendor/engines.tag"
fi

# The linkage guard (#1502): every library the engines name must
# be the system's own. A build host's autodetected X11 — a
# Homebrew libX11 landing in the binary's libraries wholesale —
# dyld-aborts the engine at the user's first recording on any
# Mac without that keg, Homebrew machines included. The guard
# runs over the cache whatever built it — a fresh build and a
# warm one alike — so the tarball never ships a binary the
# host's libraries leaked into. otool -L's first line is the
# binary's own name; every line after it is a dependency, and
# each must sit under /System or /usr/lib. The tag is written
# before the guard runs, so a refused retry takes the warm path
# and fails here again — the remedy is removing vendor/engines,
# not only the host's leaking keg (the cached binary keeps the
# link either way).
for engine in whisper-cli ffmpeg; do
  bin="$ENGINES_CACHE/bin/$engine"
  libraries="$(otool -L "$bin")"
  # otool answers a non-object file with a one-line "is not an
  # object file" notice on stdout and exit 0 — a mutated cache
  # file must not pass for an engine it never was, so the
  # answer's first line is the binary's own name exactly, and
  # a refusal names what otool said.
  if [ "$(printf '%s\n' "$libraries" | sed -n 1p)" != "$bin:" ]; then
    echo "otool cannot read the engines' $engine as a binary:" >&2
    printf '%s\n' "$libraries" >&2
    exit 65
  fi
  leak="$(
    printf '%s\n' "$libraries" |
      sed -n '2,$p' | grep -Ev '^[[:space:]]+(/System/|/usr/lib/)' || true
  )"
  if [ -n "$leak" ]; then
    echo "the engines' $engine links a library outside the system:" >&2
    printf '%s\n' "$leak" >&2
    echo "the engines must run on a Mac with no Homebrew (#1502):" >&2
    echo "no host library may reach the engines' link" >&2
    exit 65
  fi
done
note "vendor/engines/bin: whisper-cli $(
  du -sh "$ENGINES_CACHE/bin/whisper-cli" | cut -f1
), ffmpeg $(du -sh "$ENGINES_CACHE/bin/ffmpeg" | cut -f1)"

# The release asset: the tarball the app downloads at the
# pill's first click, with the license texts and the source
# record beside the binaries (the LGPL's copy-with-the-binary
# notice; SOURCE.txt names the pinned sources and the exact
# configure line). The app's pins file — written next — bakes
# this tarball's digest.
ENGINES_TARBALL="$OUT/dictation-engines-${VERSION}-macos-arm64.tar.gz"
rm -rf "$OUT/engines-staging" "$ENGINES_TARBALL"
mkdir -p "$OUT/engines-staging/bin"
cp "$ENGINES_CACHE/bin/whisper-cli" "$ENGINES_CACHE/bin/ffmpeg" \
  "$OUT/engines-staging/bin/"
cp "$ENGINES_CACHE/COPYING.whisper.cpp" "$ENGINES_CACHE/COPYING.ffmpeg" \
  "$OUT/engines-staging/"
cat >"$OUT/engines-staging/SOURCE.txt" <<SRC
Built by scripts/build-app.sh (msks $VERSION) from pinned sources:
  whisper.cpp $WHISPER_VERSION ($WHISPER_URL, sha256 $WHISPER_SHA256) — MIT
  FFmpeg $FFMPEG_VERSION ($FFMPEG_URL, sha256 $FFMPEG_SHA256) — LGPL-2.1-or-later
FFmpeg configuration:
  $FFMPEG_CONFIGURE
SRC
tar -czf "$ENGINES_TARBALL" -C "$OUT/engines-staging" bin COPYING.whisper.cpp COPYING.ffmpeg SOURCE.txt
rm -rf "$OUT/engines-staging"
ENGINES_SHA256="$(shasum -a 256 "$ENGINES_TARBALL" | cut -d' ' -f1)"
WHISPER_BIN_SHA256="$(shasum -a 256 "$ENGINES_CACHE/bin/whisper-cli" | cut -d' ' -f1)"
FFMPEG_BIN_SHA256="$(shasum -a 256 "$ENGINES_CACHE/bin/ffmpeg" | cut -d' ' -f1)"
note "the engines tarball: $(du -sh "$ENGINES_TARBALL" | cut -f1)  ($ENGINES_TARBALL)"

# The pins the app reads at the pill's first click: the
# tarball's URL (this release's own asset — the app and its
# engines ship from one build, the way the wheel does), its
# digest, and each engine file's digest for the per-use
# re-verification. A local build of an unreleased version bakes
# a URL that will not answer until that version is released —
# the download names its own failure, and the dev remedy is
# serving the tarball at the URL or testing the leaf directly.
cat >"$CONT/Resources/dictation-pins.json" <<PINS
{
  "url": "https://github.com/mcdonc/msks/releases/download/v${VERSION}/dictation-engines-${VERSION}-macos-arm64.tar.gz",
  "sha256": "$ENGINES_SHA256",
  "ffmpeg_configuration": "$FFMPEG_CONFIGURE",
  "engines": [
    {
      "file": "bin/whisper-cli",
      "sha256": "$WHISPER_BIN_SHA256",
      "license": "MIT",
      "source": "whisper.cpp ${WHISPER_VERSION}"
    },
    {
      "file": "bin/ffmpeg",
      "sha256": "$FFMPEG_BIN_SHA256",
      "license": "LGPL-2.1-or-later",
      "source": "FFmpeg ${FFMPEG_VERSION}"
    }
  ]
}
PINS
note "Contents/Resources/dictation-pins.json (the first-use download's pins)"

# --- 4. the client tree -------------------------------------------

step "pip install (prefix $PREFIX)"
# The prefix sits under Resources/, not Frameworks/:
# Contents/Frameworks is a conventional directory whose entries
# codesign's walk expects to be frameworks — a plain unix
# prefix there makes signing fail with `bundle format
# unrecognized, invalid, or unsuitable` (measured on the
# spike; Briefcase puts its Python there too, as a real
# Python.framework). The Qt frameworks stay where the wheel
# put them, PySide6/Qt/lib: their @loader_path rpaths are
# self-relative, so the whole site-packages tree moves with
# the bundle and nothing relinks — the relocation the issue
# asked for, measured on the spike.
"${PBS_ENV[@]}" "$PY" -m pip install --quiet --no-warn-script-location \
  --prefix "$PREFIX" -r "$REQ"
"${PBS_ENV[@]}" "$PY" -m pip install --quiet --no-warn-script-location \
  --prefix "$PREFIX" --no-deps "$WHEEL"
SITE="$PREFIX/lib/python3.14/site-packages"
note "site-packages: $(du -sh "$SITE" | cut -f1)"

# pip's --prefix install drops console-script wrappers into
# PREFIX/bin: text files whose shebangs name the staging path,
# and codesign refuses an unsigned text file it meets as
# executable. The interpreter binary and its python/python3
# symlinks stay; every other entry (pip, idle, pydoc, the
# msks* wrappers, the *-config scripts) goes. The entry
# points' real shape is the compiled stubs in step 5.
for f in "$PREFIX"/bin/*; do
  base="$(basename "$f")"
  case "$base" in python3.14 | python3 | python) continue ;; esac
  rm -rf "$f"
done

# --- 5. prune the wheel's unused Qt -------------------------------

step "pruning PySide6 to the GUI's Qt closure"
# The keep set is COMPUTED, not listed: a BFS over
# @rpath/Qt*.framework references, seeded from the GUI's
# binding modules, the pyside/shiboken libraries, and the
# plugins the bundle keeps (cocoa + svgicon + the minimal and
# offscreen platforms the smoke uses). A hardcoded list
# drifted once already: no .so lists QtDBus, but the QtGui
# framework itself links it, and the GUI died at import.
#
# The walk is bash-3.2-safe on purpose: newline-joined strings
# for the queue, a space-delimited KEEP with case-membership,
# no associative arrays. Every queue entry carries its
# ABSOLUTE path (the pyside and shiboken libraries live under
# different roots); prefixing $SITE again would double the
# path and silently skip them.
QUEUE=""
for seed in QtWidgets QtGui QtCore QtSvg; do
  QUEUE="$QUEUE$SITE/PySide6/$seed.abi3.so"$'\n'
done
QUEUE="$QUEUE$(find "$SITE/PySide6" -maxdepth 1 -name 'libpyside6.abi3.*.dylib' -print)"$'\n'
QUEUE="$QUEUE$(find "$SITE/shiboken6" -maxdepth 1 -name 'libshiboken6.abi3.*.dylib' -print)"$'\n'
for plug in libqcocoa libqminimal libqoffscreen; do
  QUEUE="$QUEUE$SITE/PySide6/Qt/plugins/platforms/$plug.dylib"$'\n'
done
QUEUE="$QUEUE$SITE/PySide6/Qt/plugins/iconengines/libqsvgicon.dylib"$'\n'
KEEP=" "
while [ -n "$QUEUE" ]; do
  # First line of the queue: %% with the pattern "$'\n'*"
  # strips the longest suffix that starts with a newline —
  # everything from the FIRST newline on — leaving the head.
  # A bare %%"$'\n'" would strip only the trailing newline
  # and hand the whole blob to [ -f ].
  path="${QUEUE%%$'\n'*}"
  QUEUE="${QUEUE#*$'\n'}"
  [ -f "$path" ] || continue
  # A library that links no Qt framework (shiboken) yields an
  # empty match list: the normal leaf case, not a failure —
  # under set -o pipefail the bare grep would abort the build.
  # The `|| true` sits on the whole assignment (not between
  # grep and sed: `a || b | c` binds as `a || (b | c)`, and a
  # succeeding grep would bypass the sed entirely).
  refs=$(otool -L "$path" 2>/dev/null |
    grep -oE '@rpath/Qt[A-Za-z0-9]+\.framework' |
    sed -E 's|@rpath/(Qt[A-Za-z0-9]+)\.framework|\1|' |
    sort -u) || true
  for name in $refs; do
    case "$KEEP" in *" $name "*) continue ;; esac
    KEEP="$KEEP$name "
    QUEUE="$QUEUE$SITE/PySide6/Qt/lib/$name.framework/Versions/A/$name"$'\n'
  done
done
note "Qt closure:${KEEP% }"
for fw in "$SITE"/PySide6/Qt/lib/Qt*.framework; do
  name="$(basename "$fw" .framework)"
  case "$KEEP" in *" $name "*) continue ;; esac
  rm -rf "$fw"
  rm -f "$SITE/PySide6/${name}.abi3.so"
done
# The plugin categories the GUI reaches: platforms (cocoa at
# runtime, minimal/offscreen for the smoke) and iconengines
# (the svgicon). Every other category ships dylibs that link
# the frameworks the prune just deleted (measured: tls and
# networkinformation need QtNetwork, imageformats needs
# QtPdf, designer needs a dozen) — dangling dlopens or dead
# weight in every build.
for plugdir in "$SITE"/PySide6/Qt/plugins/*/; do
  name="$(basename "$plugdir")"
  case "$name" in platforms | iconengines) continue ;; esac
  rm -rf "$plugdir"
done
rm -rf "$SITE/PySide6/Qt/qml" "$SITE/PySide6/Qt/translations" \
  "$SITE/PySide6/Qt/bin"
rm -rf "$SITE/PySide6/Assistant.app" "$SITE/PySide6/Designer.app" \
  "$SITE/PySide6/Linguist.app" "$SITE/PySide6/doc" \
  "$SITE/PySide6/include" "$SITE/PySide6/typesystems" \
  "$SITE/PySide6/glue" "$SITE/PySide6/scripts"
rm -f "$SITE"/PySide6/{lrelease,lupdate,qmlformat,qmllint,qmlls,svgtoqml} \
  "$SITE"/PySide6/libpyside6qml.abi3.*.dylib
note "PySide6 now: $(du -sh "$SITE/PySide6" | cut -f1)"

# --- 5b. thin the universal2 Mach-Os to arm64 ---------------------

# The bundle is arm64-only: the launcher, LSArchitecturePriority,
# and the pbs interpreter — the x86_64 slices the Qt and
# cryptography wheels ship (universal2) are ~46 MB of code that
# can never execute (measured; the spike's README left the
# lipo pass to this builder). Thinning rewrites each Mach-O,
# which invalidates its linker signature, so every thinned
# file re-signs ad-hoc before the bundle seal — a signature a
# later `codesign --verify --deep --strict` still accepts
# (plain libraries carry no entitlements and no runtime
# flag; the bundle sign seals them as nested code).
step "thinning universal2 Mach-Os to arm64"
# `file` answers for a whole batch in one pass (one fork per
# ~2000 files), so the universal-binary probe stays seconds;
# only the files it names reach the lipo/re-sign work.
THIN_LIST="$(find "$SITE" -type f -print0 |
  xargs -0 file 2>/dev/null |
  sed -nE 's/^(.*):[[:space:]]*Mach-O universal binary.*$/\1/p')"
thinned=0
while IFS= read -r f; do
  [ -n "$f" ] || continue
  if lipo -thin arm64 "$f" -o "$f.thin" &&
    mv "$f.thin" "$f" &&
    codesign --force --sign - --timestamp=none "$f" 2>/dev/null; then
    thinned=$((thinned + 1))
  else
    echo "cannot thin $f" >&2
    exit 65
  fi
done <<EOF
$THIN_LIST
EOF
note "thinned $thinned Mach-Os; site-packages: $(du -sh "$SITE" | cut -f1)"

# --- 6. the launchers ---------------------------------------------

step "compiling the launchers"
# One source, three builds (see scripts/app/launcher.c): the
# main executable defaults to the GUI, and the two
# Resources/bin stubs are the CLI entry points the wheel's
# console scripts name — compiled, because an executable
# script in the tree is text codesign refuses as code, and
# because a Mach-O carries the same env scrub the main
# executable does. Phase 2's optional terminal link points at
# Contents/Resources/bin/msks; the app binary itself also
# takes `--cli <args>` (launcher.c).
LAUNCH_FLAGS=(-O2 -arch arm64 -mmacosx-version-min=15.0)
clang "${LAUNCH_FLAGS[@]}" -DMSKS_MODE_GUI \
  -o "$CONT/MacOS/msks" "$ROOT/$APPDIR/launcher.c"
clang "${LAUNCH_FLAGS[@]}" -DMSKS_MODE_CLI \
  -o "$CONT/Resources/bin/msks" "$ROOT/$APPDIR/launcher.c"
clang "${LAUNCH_FLAGS[@]}" -DMSKS_MODE_TERMPOPUP \
  -o "$CONT/Resources/bin/msks-term-popup" "$ROOT/$APPDIR/launcher.c"
note "Contents/MacOS/msks (gui), Contents/Resources/bin/{msks,msks-term-popup}"

# The launchers' exec argv, pinned (#1496): the interpreter must
# receive its own path as argv[0], because Python resolves
# sys.executable from it — every client child the app spawns (a
# shell window, the ssh forward, the consent decider) re-invokes
# the client as `<sys.executable> -m msks.client.cli …`, and a
# launcher that passed its own stub path here made those
# children exec the stub again, whose default branch prepends
# its own module and leaves the CLI refusing `msks: No such
# option: -m`. The pin copies the three just-built stubs into a
# scratch tree whose interpreter path holds a tiny observer the
# stubs exec directly: the stubs derive the interpreter from
# their own directories, so the observer stands at exactly the
# path each stub computes, and it prints the exec argv verbatim
# — argv[0] included, which a shebang script would lose (the
# kernel rewrites argv when it execs a script). argv[0] is
# asserted by suffix, not equality, because the stub passes the
# `..`-carrying spelling it built — the exact args carry the
# precision; the failure paths leave the tree to the EXIT trap.
ARGV_TREE="$(mktemp -d "${TMPDIR:-/tmp}/msks-launcher-argv.XXXXXX")"
mkdir -p "$ARGV_TREE/MacOS" \
  "$ARGV_TREE/Resources/Python/bin" "$ARGV_TREE/Resources/bin"
printf '%s\n' \
  '#include <stdio.h>' \
  'int main(int argc, char **argv) {' \
  '    for (int i = 0; i < argc; i++)' \
  '        puts(argv[i]);' \
  '    return 0;' \
  '}' >"$ARGV_TREE/observer.c"
clang "${LAUNCH_FLAGS[@]}" \
  -o "$ARGV_TREE/Resources/Python/bin/python3.14" "$ARGV_TREE/observer.c"
cp "$CONT/MacOS/msks" "$ARGV_TREE/MacOS/msks"
cp "$CONT/Resources/bin/msks" "$ARGV_TREE/Resources/bin/msks"
cp "$CONT/Resources/bin/msks-term-popup" \
  "$ARGV_TREE/Resources/bin/msks-term-popup"
# The app stub: --cli is consumed, everything after it passes
# through; argv[0] is the interpreter's path (the suffix names
# it — both layouts end in /Python/bin/python3.14, and the stub
# paths end in neither).
GUI_ARGV="$("$ARGV_TREE/MacOS/msks" --cli alpha beta)"
GUI_ARGV0="$(printf '%s\n' "$GUI_ARGV" | head -n 1)"
GUI_REST="$(printf '%s\n' "$GUI_ARGV" | tail -n +2)"
case "$GUI_ARGV0" in
*"/Python/bin/python3.14") ;;
*)
  echo "the app stub's exec argv[0] is not the interpreter's" >&2
  echo "path (#1496): $GUI_ARGV0" >&2
  exit 1
  ;;
esac
if [ "$GUI_REST" != "$(printf '%s\n' -m msks.client.cli alpha beta)" ]; then
  echo "the app stub's exec argv is wrong (#1496): $GUI_ARGV" >&2
  exit 1
fi
# The bin stub: no first-argument door, every argument passes
# through; argv[0] carries the interpreter's path the same way.
BIN_ARGV="$("$ARGV_TREE/Resources/bin/msks" alpha beta)"
BIN_ARGV0="$(printf '%s\n' "$BIN_ARGV" | head -n 1)"
BIN_REST="$(printf '%s\n' "$BIN_ARGV" | tail -n +2)"
case "$BIN_ARGV0" in
*"/Python/bin/python3.14") ;;
*)
  echo "the bin stub's exec argv[0] is not the interpreter's" >&2
  echo "path (#1496): $BIN_ARGV0" >&2
  exit 1
  ;;
esac
if [ "$BIN_REST" != "$(printf '%s\n' -m msks.client.cli alpha beta)" ]; then
  echo "the bin stub's exec argv is wrong (#1496): $BIN_ARGV" >&2
  exit 1
fi
# The term-popup stub: the same shape with its own module and
# no arguments.
POPUP_ARGV="$("$ARGV_TREE/Resources/bin/msks-term-popup")"
POPUP_ARGV0="$(printf '%s\n' "$POPUP_ARGV" | head -n 1)"
POPUP_REST="$(printf '%s\n' "$POPUP_ARGV" | tail -n +2)"
case "$POPUP_ARGV0" in
*"/Python/bin/python3.14") ;;
*)
  echo "the term-popup stub's exec argv[0] is not the" >&2
  echo "interpreter's path (#1496): $POPUP_ARGV0" >&2
  exit 1
  ;;
esac
if [ "$POPUP_REST" != "$(printf '%s\n' -m msks.client.term_popup)" ]; then
  echo "the term-popup stub's exec argv is wrong (#1496): $POPUP_ARGV" >&2
  exit 1
fi
rm -rf "$ARGV_TREE"
note "the launchers exec the interpreter's own path as argv[0] (#1496)"

# --- 7. the icon ---------------------------------------------------

step "building the icns from the repo's hicolor PNGs"
ICON_SRC="$ROOT/src/msks/msks/client/gui/icons/hicolor"
ICONSET="$CONT/Resources/msks.iconset"
mkdir -p "$ICONSET"
cp "$ICON_SRC/16x16/apps/msks.png" "$ICONSET/icon_16x16.png"
cp "$ICON_SRC/32x32/apps/msks.png" "$ICONSET/icon_16x16@2x.png"
cp "$ICON_SRC/32x32/apps/msks.png" "$ICONSET/icon_32x32.png"
cp "$ICON_SRC/64x64/apps/msks.png" "$ICONSET/icon_32x32@2x.png"
cp "$ICON_SRC/128x128/apps/msks.png" "$ICONSET/icon_128x128.png"
cp "$ICON_SRC/256x256/apps/msks.png" "$ICONSET/icon_128x128@2x.png"
cp "$ICON_SRC/256x256/apps/msks.png" "$ICONSET/icon_256x256.png"
cp "$ICON_SRC/512x512/apps/msks.png" "$ICONSET/icon_256x256@2x.png"
cp "$ICON_SRC/512x512/apps/msks.png" "$ICONSET/icon_512x512.png"
iconutil -c icns "$ICONSET" -o "$CONT/Resources/msks.icns"
rm -rf "$ICONSET"

# --- 8. Info.plist -------------------------------------------------

step "writing Info.plist (version $VERSION)"
cat >"$CONT/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleDevelopmentRegion</key><string>en</string>
	<key>CFBundleDisplayName</key><string>msks</string>
	<key>CFBundleExecutable</key><string>msks</string>
	<key>CFBundleIconFile</key><string>msks</string>
	<key>CFBundleIdentifier</key><string>sh.msks.client</string>
	<key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
	<key>CFBundleName</key><string>msks</string>
	<key>CFBundlePackageType</key><string>APPL</string>
	<key>CFBundleShortVersionString</key><string>$VERSION</string>
	<key>CFBundleVersion</key><string>$VERSION</string>
	<key>LSMinimumSystemVersion</key><string>15.0</string>
	<key>LSArchitecturePriority</key>
	<array>
		<string>arm64</string>
	</array>
	<key>LSApplicationCategoryType</key>
	<string>public.app-category.developer-tools</string>
	<!-- The microphone: the dictate pill's capture child asks
	     under the app's own name, and macOS 15 kills an app
	     that reaches for the mic without this line (the prompt
	     never shows, the process dies). -->
	<key>NSMicrophoneUsageDescription</key>
	<string>msks uses the microphone while you dictate. The recording is transcribed on this Mac.</string>
	<!-- A regular app: Dock icon, menu bar, Cmd-Tab. -->
	<key>LSUIElement</key><false/>
	<key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST
# LSMinimumSystemVersion is the product's floor (macOS 15+,
# #1446), not the wheels' — the Qt 6.12 pair tag macosx_14_0,
# and the interpreter builds for 11.0. The plist line is what
# LaunchServices refuses a launch on; the M3-and-later floor
# (#1446) is the daemon's Lima VM, checked by phase 2's
# onboarding, not by this bundle.

# --- 9. bytecode, then smoke, then sign ---------------------------
# The order matters: codesign seals the tree's files, and
# Python's first run would otherwise write __pycache__ INTO
# the signed bundle — "a sealed resource is missing or
# invalid" on every later verify. So the build compiles the
# bytecode up front, the launcher pins
# PYTHONDONTWRITEBYTECODE=1 (see launcher.c), and the smoke
# runs before the signature exists.

step "compileall (ship the .pyc; nothing writes at runtime)"
# The -x pattern: the unpruned PySide6 tree carries Jinja
# templates (.tmpl.py) that are not valid Python; compileall
# would die on the first one.
"${PBS_ENV[@]}" "$PY" -m compileall -q -x '\.tmpl\.py$' "$PREFIX/lib/python3.14"

# The smoke runs with a stripped environment — an empty env
# with only the system PATH and HOME — because the acceptance
# is that the bundle runs with no Homebrew, no pip, and no
# Python on PATH: everything the app needs is inside it.
step "smoke (the bundled set, no Python on PATH)"
BARE=(env -i PATH=/usr/bin:/bin HOME="$HOME"
  PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1)

# The license rule as a gate (#1456): the bundle carries no
# guest image bytes — Debian stays the distributor of the
# archive, and msks redistributes none of its packages. The
# refuse covers the realistic staging vectors: the VM-disk
# formats by extension (the legacy spellings and the compressed
# forms included) and the image channel's flavor archives. A
# disk file with no disk-shaped name is outside it; a stray
# artifact under Resources/ is a build failure, never a shipped
# zip.
IMAGE_ARTIFACTS="$(find "$CONT/Resources" -type f \
  \( -name '*.qcow*' -o -name '*.raw*' -o -name '*.img' \
  -o -name '*.vhd' -o -name '*.vhdx' -o -name '*.vmdk' \
  -o -name '*.vdi' -o -name '*.iso' -o -name '*.ova' \
  -o -name '*.box' -o -name '*.tar' -o -name '*.tar.gz' \
  -o -name '*.tar.xz' -o -name '*.tar.zst' \) -print)"
if [ -n "$IMAGE_ARTIFACTS" ]; then
  echo "the bundle carries image bytes (the license rule refuses them):" >&2
  while IFS= read -r f; do
    if [ -n "$f" ]; then
      echo "   $f" >&2
    fi
  done <<EOF
$IMAGE_ARTIFACTS
EOF
  exit 65
fi
note "no image bytes under Resources/ (the license rule holds)"

# The bundled limactl answers, with the same stripped env as
# every other arm (it needs HOME: Lima's config defaults read
# it at init). A broken or missing binary is a phase-2
# onboarding that cannot create its VM.
LIMA_WORD="$("${BARE[@]}" "$CONT/Resources/bin/limactl" --version 2>&1)" || {
  echo "the bundled limactl did not answer --version: $LIMA_WORD" >&2
  exit 65
}
case "$LIMA_WORD" in
*"limactl version $LIMA_VERSION"*) ;;
*)
  echo "the bundled limactl reports [$LIMA_WORD], not version $LIMA_VERSION" >&2
  exit 65
  ;;
esac
note "limactl $LIMA_VERSION answers with no Homebrew, no Python on PATH"
# The guest agent Lima requires beside the limactl it runs
# (usrlocal.GuestAgentBinary's lookup), its license text, the
# template, and the wheel the onboarding installs: present, by
# shape.
for f in "$CONT/Resources/$LIMA_AGENT" \
  "$CONT/Resources/share/lima/LICENSE" \
  "$CONT/Resources/guest/msksd-vm.yaml" \
  "$CONT/Resources/wheels/$(basename "$WHEEL")" \
  "$CONT/Resources/dictation-pins.json"; do
  [ -f "$f" ] || {
    echo "missing the phase-2 prerequisite: $f" >&2
    exit 65
  }
done

# The pins the first-use download reads: valid JSON with the
# digest the leaf verifies against — a pins file the bundled
# interpreter cannot parse fails here, not at the user's
# first dictate.
"${BARE[@]}" "$PY" -c "
import json
from importlib.util import find_spec
root = find_spec('msks').submodule_search_locations[0]
from msks.client.dictateengines import read_pins
pins = read_pins()
assert pins is not None, 'the bundle carries no dictation pins'
assert len(pins.engines) == 2, 'the pins name no engine pair'
assert pins.sha256 and pins.url and pins.ffmpeg_configuration, \
    'the pins are incomplete'
print('   the dictation pins parse:', pins.url)
"

"${BARE[@]}" "$PY" -m msks.client.cli --help >/dev/null
note "the CLI imports and renders help"
"${BARE[@]}" "$PY" -c "
import ctypes
from importlib.util import find_spec
root = find_spec('pyghostty').submodule_search_locations[0]
lib = ctypes.CDLL(root + '/_lib/libghostty-vt.dylib')
assert lib.ghostty_terminal_new is not None, 'ghostty-vt does not load'
print('   ghostty-vt loads through ctypes')
import os
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6 import QtWidgets, QtGui
app = QtWidgets.QApplication([])
assert app is not None, 'PySide6 does not instantiate offscreen'
from msks.client.gui.app import run
assert run.__name__ == 'run', 'the GUI module does not import'
# The window icon (app.py loads it at startup) reads through
# the iconengines plugin the prune keeps — and the plugin
# categories it deletes (imageformats' icns handler among
# them) are nothing the GUI reads through Qt: PNG decodes
# inside QtGui, the Dock/Finder icns goes through
# LaunchServices, not Qt.
from pathlib import Path
msks_root = Path(find_spec('msks').submodule_search_locations[0])
icon = QtGui.QIcon(str(msks_root / 'client/gui/icons/msks.svg'))
assert not icon.isNull(), 'the window icon does not load (iconengines pruned?)'
print('   the window icon loads')
"

# The launchers themselves: the stubs' path derivation, env
# scrub, argv construction, and exec all run here — `--help`
# renders help without opening a window (the Qt import lives
# inside run(), which --help never reaches). A launcher
# regression would otherwise leave a green build over a dead
# app.
"${BARE[@]}" "$CONT/MacOS/msks" --help >/dev/null
note "the app stub execs the bundled interpreter (gui)"
"${BARE[@]}" "$CONT/MacOS/msks" --cli --help >/dev/null
note "the app stub --cli runs the plain CLI"
# The --version arm (#1464): the terminal gesture names the
# app's release without a window — the stub routes the word to
# the plain CLI, whose root callback prints the version word
# the build baked (the wheel's own name, the same word the
# plist and the smoke's zip-roundtrip check read).
VERSION_WORD="$("${BARE[@]}" "$CONT/MacOS/msks" --version 2>&1)" || {
  echo "the app stub did not answer --version: $VERSION_WORD" >&2
  exit 65
}
if [ "$VERSION_WORD" != "msks $VERSION" ]; then
  echo "the app stub's --version word is [$VERSION_WORD], not the" >&2
  echo "build's own msks $VERSION" >&2
  exit 65
fi
note "the app stub answers --version: $VERSION_WORD"
# The login arm (#1459): --start-vm maps to the startvm module
# (launcher.c), which resolves the bundled limactl and runs
# `limactl start msksd`. No VM stands on a build host, and a
# missing instance would make limactl build a default-template
# one (a multi-gigabyte download), so LIMA_HOME points at a
# read-only dir: limactl refuses fast, the arm appends its
# record to the login log under a throwaway HOME, and the exit
# carries the refusal. The check proves the chain whole: the
# stub's mapping, the module, the bundled binary, the log
# write.
ARM_HOME="$(mktemp -d "${TMPDIR:-/tmp}/msks-arm-home.XXXXXX")"
ARM_LIMA="$(mktemp -d "${TMPDIR:-/tmp}/msks-arm-lima.XXXXXX")"
chmod 555 "$ARM_LIMA"
set +e
env -i PATH=/usr/bin:/bin HOME="$ARM_HOME" LIMA_HOME="$ARM_LIMA" \
  "$CONT/MacOS/msks" --start-vm >/dev/null 2>&1
ARM_RC=$?
set -e
ARM_LOG="$ARM_HOME/Library/Logs/msksd-vm-agent.log"
if [ ! -s "$ARM_LOG" ] || ! grep -q "limactl start msksd" "$ARM_LOG"; then
  echo "the --start-vm arm did not reach the login log (the stub's" >&2
  echo "mapping, the module, or the bundled limactl broke):" >&2
  cat "$ARM_LOG" >&2 2>/dev/null || true
  chmod 755 "$ARM_LIMA"
  rm -rf "$ARM_HOME" "$ARM_LIMA"
  exit 1
fi
chmod 755 "$ARM_LIMA"
rm -rf "$ARM_HOME" "$ARM_LIMA"
if [ "$ARM_RC" -eq 0 ]; then
  echo "the --start-vm arm exited 0 against a read-only LIMA_HOME (limactl should have refused)" >&2
  exit 1
fi
note "the app stub --start-vm runs the login arm (exit $ARM_RC: limactl's own refusal)"
"${BARE[@]}" "$CONT/Resources/bin/msks" --help >/dev/null
note "the CLI bin stub runs"
# The term-popup stub runs with no arguments: the module's
# dispatch reaches its usage exit before the launch role's
# tmux check (tmux is an external the phase-1 bundle does not
# ship — the host's install provides it, like the daemon), so
# the usage line is the deterministic proof the stub exec'd
# the interpreter over the right module.
set +e
POPUP_OUT="$("${BARE[@]}" "$CONT/Resources/bin/msks-term-popup" 2>&1)"
POPUP_RC=$?
set -e
case "$POPUP_OUT" in
*"usage: msks-term-popup"*) ;;
*)
  echo "the term-popup stub did not reach the module's usage exit: $POPUP_OUT" >&2
  exit 1
  ;;
esac
if [ "$POPUP_RC" -ne 1 ]; then
  echo "the term-popup stub exited $POPUP_RC (the usage exit is 1)" >&2
  exit 1
fi
note "the term-popup bin stub runs (the module's usage exit)"

# --- 10. ad-hoc signing with the hardened runtime -------------------

step "codesign (ad-hoc, hardened runtime)"
# The shape Apple documents for --deep's retirement: nested
# code is signed individually (every Mach-O in the tree
# arrives ad-hoc linker-signed — the pbs build and the
# PySide6/pyghostty wheels alike — so only the two compiled
# bin stubs need our signature), and the BUNDLE sign comes
# last, carrying the entitlements and the runtime flag. The
# entitlements must ride that last sign: signing the app
# directory rewrites the main executable's signature (the
# bundle's code identity lives there), so a per-executable
# entitlement pass before it is erased. --timestamp is off:
# ad-hoc signs nothing but the local tree.
codesign --force --sign - --timestamp=none \
  --options runtime \
  "$CONT/Resources/bin/msks" "$CONT/Resources/bin/msks-term-popup"
codesign --force --sign - --timestamp=none \
  --options runtime --entitlements "$ROOT/$APPDIR/entitlements.plist" \
  "$APP"
codesign --verify --deep --strict --verbose=2 "$APP" 2>&1 | sed 's/^/   /'
note "runtime entitlements:"
ENTITLEMENTS="$(codesign -d --entitlements - "$CONT/MacOS/msks" 2>&1)" || true
printf '%s\n' "$ENTITLEMENTS" | sed 's/^/     /'
# The microphone key is part of the signing contract (#1505):
# under the hardened runtime tccd refuses to prompt for
# kTCCServiceMicrophone unless the responsible app's signature
# carries com.apple.security.device.audio-input, and denies the
# request outright. The dictate pill's capture child (the
# pw-record shim's ffmpeg) then records nothing while the start
# tone still plays. A bundle whose signature lost the key fails
# here rather than shipping a muted dictation.
case "$ENTITLEMENTS" in
*com.apple.security.device.audio-input*) ;;
*)
  echo "the bundle's entitlements carry no microphone key" \
    "(com.apple.security.device.audio-input):" >&2
  echo "   $ENTITLEMENTS" >&2
  exit 65
  ;;
esac

# The Gatekeeper answer is part of the contract: an ad-hoc
# build is the designed unidentified-developer shape —
# rejected by spctl, opened once by the user's right-click →
# Open (#1454 documents the flow). A build that stops being
# rejected (a real signature landing in the builder by
# accident) is a change worth failing loudly on.
GATEKEEPER="$(spctl -a -t exec -vv "$APP" 2>&1)" || true
printf '%s\n' "$GATEKEEPER" | sed 's/^/   gatekeeper: /'
case "$GATEKEEPER" in
*rejected*) ;;
*)
  echo "spctl did not report the ad-hoc rejection (the bundle's" >&2
  echo "signature shape changed): $GATEKEEPER" >&2
  exit 65
  ;;
esac

# --- 11. the report -------------------------------------------------

T_END=$(date +%s)
step "report"
note "bundle:        $(du -sh "$APP" | cut -f1)  ($APP)"
note "site-packages: $(du -sh "$SITE" | cut -f1)"
note "python prefix: $(du -sh "$PREFIX" | cut -f1)"
note "build time:    $((T_END - T_START))s (warm: the pbs tarball, the wheel, and the pip cache)"
ditto -c -k --keepParent "$APP" "$ZIP"
note "zipped:        $(du -sh "$ZIP" | cut -f1)  ($ZIP)"
note "launch:        open \"$ROOT/$APP\""
rm -f "$REQ"
