#!/usr/bin/env bash
# Build a throwaway msks.app (#1450, the phase-1 spike of
# #1447): the existing GUI client inside a drag-to-
# Applications bundle, hand-rolled over a relocatable
# python-build-standalone prefix. Everything this script
# records — sizes, times, the entitlements, the prune set —
# feeds the #1452 production builder.
#
# Usage (from this directory, or anywhere):
#   ./build-app.sh [--out DIR] [--client-only] [--no-prune]
#
#   --client-only   install a hand-picked client dependency
#                   set instead of the wheel's full base set
#                   (the delta feeds #1451's pinned set).
#   --no-prune      keep the whole PySide6 wheel tree (the
#                   prune drops the frameworks, tools, and
#                   apps the GUI never imports).
#
# Requires: bash (3.2-safe: the stock macOS /bin/bash and
# the GitHub macOS runner images ship 3.2), clang, codesign,
# curl, tar, iconutil, and the msks wheel (dist/msks-*.whl
# in the repo root, or MSKS_WHEEL=/path/to/wheel). The
# bundled interpreter is fetched once under vendor/ and
# pinned by sha256.
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd ../.. && pwd)"

# --- pins ---------------------------------------------------------

PBS_TAG=20261208
PBS_PY=3.14.11
PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}/cpython-${PBS_PY}+${PBS_TAG}-aarch64-apple-darwin-install_only_stripped.tar.gz"
PBS_SHA256=a69f847675d178c7569555ba9d5972eacbc35c537a9dae8cfe659aace7bff657

# --- arguments ----------------------------------------------------

OUT=build
CLIENT_ONLY=0
PRUNE=1
while [ $# -gt 0 ]; do
  case "$1" in
  --out)
    OUT="$2"
    shift 2
    ;;
  --out=*)
    OUT="${1#--out=}"
    shift
    ;;
  --client-only)
    CLIENT_ONLY=1
    shift
    ;;
  --no-prune)
    PRUNE=0
    shift
    ;;
  *)
    echo "unknown argument: $1" >&2
    exit 64
    ;;
  esac
done

# --out must name a directory inside this one: the build
# rm -rf's it up front, and a path outside (or /) would be
# destroyed sight unseen.
case "$OUT" in
/*)
  echo "--out refuses an absolute path (the build rm -rf's it)" >&2
  exit 64
  ;;
esac
case "/${OUT%/}/" in
"//" | *"../"* | *"/./"*)
  echo "--out must be a plain relative path with no . or .. components" >&2
  exit 64
  ;;
esac

WHEEL="${MSKS_WHEEL:-$(find "$ROOT"/dist -maxdepth 1 -name 'msks-*.whl' -print 2>/dev/null | sort -r | head -1)}"
if [ -z "$WHEEL" ]; then
  echo "no msks wheel found: run 'uv build --wheel' at the repo root," >&2
  echo "or set MSKS_WHEEL=/path/to/msks-*.whl" >&2
  exit 64
fi
# The wheel name's version segment (the wheel spec
# normalizes a version with underscores, never a hyphen).
# A name the pattern cannot read is a failure, not a silent
# pass-through: a dev build's tag would otherwise land whole
# in CFBundleVersion (CI runs on untagged commits).
VERSION="$(basename "$WHEEL" | sed -nE 's/^msks-([^-]+)-.+\.whl$/\1/p')"
if [ -z "$VERSION" ]; then
  echo "cannot read a version from $(basename "$WHEEL")" >&2
  exit 64
fi
APP="$OUT/msks.app"
CONT="$APP/Contents"
PREFIX="$CONT/Resources/Python"
PY="$PREFIX/bin/python3.14"
T_START=$(date +%s)

step() { printf '\n== %s\n' "$*"; }
note() { printf '   %s\n' "$*"; }

# --- 1. the bundled interpreter ----------------------------------

step "python-build-standalone ${PBS_PY} (${PBS_TAG})"
mkdir -p vendor
if [ ! -x vendor/python-standalone/bin/python3.14 ]; then
  # Download to a .part and move into place: a killed curl
  # leaves no half tar ball for the sha check to puzzle
  # over.
  if [ ! -f vendor/pbs.tar.gz ]; then
    curl -sL -o vendor/pbs.tar.gz.part "$PBS_URL"
    mv vendor/pbs.tar.gz.part vendor/pbs.tar.gz
  fi
  echo "$PBS_SHA256  vendor/pbs.tar.gz" | shasum -a 256 -c - >/dev/null ||
    {
      echo "sha256 mismatch on vendor/pbs.tar.gz" >&2
      exit 65
    }
  rm -rf vendor/python-standalone
  tar xzf vendor/pbs.tar.gz -C vendor
  mv vendor/python vendor/python-standalone
fi
note "vendor/python-standalone ($(du -sh vendor/python-standalone | cut -f1) unpacked)"

# --- 2. the bundle skeleton ---------------------------------------

step "staging $APP"
rm -rf "$OUT"
mkdir -p "$CONT/MacOS" "$CONT/Resources"
ditto vendor/python-standalone "$PREFIX"
note "Contents/Resources/Python: the relocatable prefix (bin, lib, include, share)"

# --- 3. the client tree -------------------------------------------

step "pip install (prefix $PREFIX)"
PIP=("$PY" -m pip install --no-warn-script-location --prefix "$PREFIX")
if [ "$CLIENT_ONLY" = 1 ]; then
  note "client-only set (the spike's guess at #1451's pin)"
  "${PIP[@]}" --no-deps "$WHEEL"
  "${PIP[@]}" \
    PySide6-Essentials pyghostty httpx pyyaml textual rich typer websockets \
    cryptography certifi
else
  note "the wheel's full base set"
  "${PIP[@]}" "$WHEEL"
fi
SITE="$PREFIX/lib/python3.14/site-packages"
note "site-packages: $(du -sh "$SITE" | cut -f1)"

# pip's --prefix install drops console-script wrappers into
# PREFIX/bin: text files whose shebangs name the staging path,
# and codesign --deep refuses an unsigned text file it meets
# as executable. The interpreter binary and its python/python3
# symlinks stay; every other entry (pip, idle, pydoc, the
# msks* wrappers, the *-config scripts) goes. #1452 owns the
# CLI entry points' real shape.
for f in "$PREFIX"/bin/*; do
  base="$(basename "$f")"
  case "$base" in python3.14 | python3 | python) continue ;; esac
  rm -rf "$f"
done

# --- 4. prune the wheel's unused Qt -------------------------------

if [ "$PRUNE" = 1 ]; then
  step "pruning PySide6 to the GUI's Qt closure"
  SITE="$PREFIX/lib/python3.14/site-packages"
  # The keep set is COMPUTED, not listed: a BFS over
  # @rpath/Qt*.framework references, seeded from the GUI's
  # binding modules, the pyside/shiboken libraries, and the
  # plugins the bundle keeps (cocoa + svgicon + the minimal
  # and offscreen platforms the smoke uses). A hardcoded list
  # drifted once already: no .so lists QtDBus, but the QtGui
  # framework itself links it, and the GUI died at import.
  #
  # The walk is bash-3.2-safe on purpose: newline-joined
  # strings for the queue, a space-delimited KEEP with
  # case-membership, no associative arrays — the stock macOS
  # bash and the GitHub runner images ship 3.2. Every queue
  # entry carries its ABSOLUTE path (the pyside and shiboken
  # libraries live under different roots); prefixing $SITE
  # again would double the path and silently skip them.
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
    # everything from the FIRST newline on — leaving the
    # head. A bare %%"$'\n'" would strip only the trailing
    # newline and hand the whole blob to [ -f ].
    path="${QUEUE%%$'\n'*}"
    QUEUE="${QUEUE#*$'\n'}"
    [ -f "$path" ] || continue
    # A library that links no Qt framework (shiboken) yields
    # an empty match list: the normal leaf case, not a
    # failure — under set -o pipefail the bare grep would
    # abort the build. The `|| true` sits on the whole
    # assignment (not between grep and sed: `a || b | c`
    # binds as `a || (b | c)`, and a succeeding grep would
    # bypass the sed entirely).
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
  # The plugin categories the GUI reaches: platforms (cocoa
  # at runtime, minimal/offscreen for the smoke) and
  # iconengines (the svgicon). Every other category ships
  # dylibs that link the frameworks the prune just deleted
  # (measured: tls and networkinformation need QtNetwork,
  # imageformats needs QtPdf, designer needs a dozen) —
  # dangling dlopens or dead weight in every build.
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
fi

# --- 5. the launcher ----------------------------------------------

step "compiling the launcher"
clang -O2 -arch arm64 -mmacosx-version-min=14.0 \
  -o "$CONT/MacOS/msks" launcher.c
note "Contents/MacOS/msks: the stub (see launcher.c)"

# --- 6. the icon ---------------------------------------------------

step "building the icns from the repo's hicolor PNGs"
ICON_SRC="$ROOT/src/msks/msks/client/gui/icons/hicolor"
ICONSET="$OUT/msks.iconset"
rm -rf "$ICONSET"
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

# --- 7. Info.plist -------------------------------------------------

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
	<key>CFBundleIdentifier</key><string>dev.msks.msks</string>
	<key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
	<key>CFBundleName</key><string>msks</string>
	<key>CFBundlePackageType</key><string>APPL</string>
	<key>CFBundleShortVersionString</key><string>$VERSION</string>
	<key>CFBundleVersion</key><string>$VERSION</string>
	<key>LSMinimumSystemVersion</key><string>14.0</string>
	<key>LSApplicationCategoryType</key>
	<string>public.app-category.developer-tools</string>
	<key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST

# --- 8. bytecode, then smoke, then sign ---------------------------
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
"$PY" -m compileall -q -x '\.tmpl\.py$' "$PREFIX/lib/python3.14"

step "smoke (the bundled interpreter, scrubbed env)"
SCRUB=(env -u PYTHONHOME -u PYTHONPATH -u QT_QPA_PLATFORM
  -u QT_QPA_PLATFORM_PLUGIN_PATH -u QT_PLUGIN_PATH
  PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1)
"${SCRUB[@]}" "$PY" -m msks.client.cli --help >/dev/null
note "the CLI imports and renders help"
"${SCRUB[@]}" "$PY" -c "
import ctypes
from importlib.util import find_spec
root = find_spec('pyghostty').submodule_search_locations[0]
lib = ctypes.CDLL(root + '/_lib/libghostty-vt.dylib')
print('   ghostty-vt loads through ctypes:', lib.ghostty_terminal_new is not None)
from msks.client.gui.app import run
print('   the GUI module imports:', run.__name__)
import os
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6 import QtWidgets, QtGui
app = QtWidgets.QApplication([])
print('   PySide6 instantiates offscreen:', app is not None)
# The window icon (app.py loads it at startup) rides the
# iconengines plugin the prune keeps — and the plugin
# categories it deletes (imageformats' icns handler among
# them) are nothing the GUI reads through Qt: PNG decodes
# inside QtGui, the Dock/Finder icns goes through
# LaunchServices, not Qt.
from pathlib import Path
msks_root = Path(find_spec('msks').submodule_search_locations[0])
icon = QtGui.QIcon(str(msks_root / 'client/gui/icons/msks.svg'))
assert not icon.isNull(), 'the window icon does not load (iconengines pruned?)'
print('   the window icon loads: True')
"

# The launcher itself: the stub's path derivation, env
# scrub, argv construction, and exec all run here — `--help`
# reaches the CLI's gui command through the stub and renders
# help without opening a window (the Qt import lives inside
# run(), which --help never reaches). A launcher regression
# would otherwise leave a green build over a dead app.
"${SCRUB[@]}" "$CONT/MacOS/msks" --help >/dev/null
note "the launcher execs the bundled interpreter over the CLI"

# --- 9. ad-hoc signing with the hardened runtime -------------------

step "codesign (ad-hoc, hardened runtime)"
# Every Mach-O in the tree arrives ad-hoc linker-signed (the
# pbs build and the PySide6/pyghostty wheels alike), so the
# nested code needs no re-sign: only the main executable and
# the bundle take our signature. --timestamp is off (ad-hoc
# signs nothing but the local tree).
codesign --force --sign - --timestamp=none \
  --options runtime --entitlements entitlements.plist \
  "$CONT/MacOS/msks"
codesign --force --sign - --timestamp=none \
  --options runtime --entitlements entitlements.plist \
  --deep "$APP"
codesign --verify --deep --strict --verbose=2 "$APP" 2>&1 | sed 's/^/   /'
note "runtime entitlements:"
codesign -d --entitlements :- "$CONT/MacOS/msks" 2>/dev/null | sed 's/^/     /'

# --- 10. the report -------------------------------------------------

T_END=$(date +%s)
step "report"
note "bundle:      $(du -sh "$APP" | cut -f1)  ($APP)"
note "site-packages: $(du -sh "$PREFIX/lib/python3.14/site-packages" | cut -f1)"
note "python prefix:  $(du -sh "$PREFIX" | cut -f1)"
note "build time:  $((T_END - T_START))s (warm: the pbs tarball and the pip cache)"
ditto -c -k --keepParent "$APP" "$OUT/msks.app.zip"
note "zipped:      $(du -sh "$OUT/msks.app.zip" | cut -f1)  (ditto -c -k)"
spctl -a -t exec -vv "$APP" 2>&1 | sed 's/^/   gatekeeper: /' || true
note "launch:      open \"$APP\""
