#!/usr/bin/env bash
# Smoke an extracted msks.app (#1453): the checks that make
# sense only after the bundle is signed and has survived a zip
# roundtrip — the release workflow unzips the artifact this
# script then proves, so a bundle that lost a framework, a
# signature, or a launcher at zip time fails the job, not the
# user's first launch. scripts/build-app.sh carries the
# pre-signature smoke (the imports and the execs); this script
# adds the seal's own gates on top of the same exec checks.
#
# Usage:
#   scripts/smoke-app.sh /path/to/msks.app
#
# The environment is stripped for every exec — env -i with only
# the system PATH and HOME — because the acceptance is that the
# bundle runs with no Homebrew, no pip, and no Python on PATH.
# bash 3.2-safe (the stock macOS /bin/bash and the GitHub
# runner images ship 3.2).
set -euo pipefail

APP="${1:?usage: smoke-app.sh /path/to/msks.app}"
if [ ! -d "$APP" ]; then
  echo "not a directory: $APP" >&2
  exit 64
fi
CONT="$APP/Contents"
PY="$CONT/Resources/Python/bin/python3.14"
if [ ! -x "$CONT/MacOS/msks" ] || [ ! -x "$PY" ]; then
  echo "the bundle's shape is wrong (missing the stub or the interpreter): $APP" >&2
  exit 64
fi

note() { printf '   %s\n' "$*"; }

BARE=(env -i PATH=/usr/bin:/bin HOME="$HOME"
  PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1)

# --- 1. the seal ---------------------------------------------------

# The strict deep verify is the zip-roundtrip gate: a resource
# the seal hashed (a framework, a plugin, a .pyc) that the zip
# dropped, mangled, or left behind fails here.
codesign --verify --deep --strict --verbose=2 "$APP" 2>&1 | sed 's/^/   /'
note "codesign --verify --deep --strict: ok"

# The Gatekeeper answer is part of the contract: an ad-hoc
# build is the designed unidentified-developer shape — rejected
# by spctl, passed by the user once per version through
# Privacy & Security's Open Anyway (the bundle's floor is
# macOS 15, which removed the right-click → Open route).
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

# --- 2. the launchers ----------------------------------------------

# The stubs' path derivation, env scrub, argv construction, and
# exec all run here — `--help` renders help without opening a
# window (the Qt import lives inside run(), which --help never
# reaches).
"${BARE[@]}" "$CONT/MacOS/msks" --help >/dev/null
note "the app stub execs the bundled interpreter (gui)"
"${BARE[@]}" "$CONT/MacOS/msks" --cli --help >/dev/null
note "the app stub --cli runs the plain CLI"
# The login arm (#1459), the zip-roundtrip edition of the
# builder's own check: --start-vm maps to the startvm module,
# which resolves the bundled limactl and runs `limactl start
# msksd`. LIMA_HOME points at a read-only dir so limactl
# refuses fast (a missing instance would otherwise build a
# default-template VM), and the arm's record in the login log
# under a throwaway HOME is the proof the chain survived the
# roundtrip: the stub's mapping, the module, the bundled
# binary, the log write.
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
  cat "$ARM_LOG" 2>/dev/null >&2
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
# ship), so the usage line is the deterministic proof the stub
# exec'd the interpreter over the right module.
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

# --- 3. the interpreter's set --------------------------------------

# The version agreement: the plist's CFBundleVersion (what
# LaunchServices shows) and the installed distribution's
# version (what the CLI reports) must name the same release —
# a build that staged the wrong wheel answers here.
PLIST_VERSION="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' \
  "$CONT/Info.plist" 2>/dev/null)" || true
if [ -z "$PLIST_VERSION" ]; then
  echo "the plist carries no CFBundleVersion" >&2
  exit 1
fi
PKG_VERSION="$("${BARE[@]}" "$PY" -c \
  'from importlib.metadata import version; print(version("msks"))')"
if [ "$PLIST_VERSION" != "$PKG_VERSION" ]; then
  echo "the plist says $PLIST_VERSION but the bundle installs $PKG_VERSION" >&2
  exit 1
fi
note "versions agree: $PKG_VERSION"

# The import closure the prune must have preserved: PySide6
# instantiating offscreen loads every kept framework (a
# framework the zip lost fails the import, not the launch),
# pyghostty loads through ctypes, and the window icon reads
# through the kept iconengines plugin.
"${BARE[@]}" "$PY" -c "
import ctypes
import os
from importlib.util import find_spec
root = find_spec('pyghostty').submodule_search_locations[0]
lib = ctypes.CDLL(root + '/_lib/libghostty-vt.dylib')
assert lib.ghostty_terminal_new is not None, 'ghostty-vt does not load'
print('   ghostty-vt loads through ctypes')
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6 import QtWidgets, QtGui
app = QtWidgets.QApplication([])
assert app is not None, 'PySide6 does not instantiate offscreen'
from msks.client.gui.app import run
assert run.__name__ == 'run', 'the GUI module does not import'
from pathlib import Path
msks_root = Path(find_spec('msks').submodule_search_locations[0])
icon = QtGui.QIcon(str(msks_root / 'client/gui/icons/msks.svg'))
assert not icon.isNull(), 'the window icon does not load (iconengines pruned?)'
print('   PySide6 instantiates offscreen; the window icon loads')
"

# --- 4. the phase-2 prerequisites (#1456) --------------------------

# The bundled limactl answers after the zip roundtrip, with
# the same stripped env as every other exec (it needs HOME:
# Lima's config defaults read it at init).
LIMA_WORD="$("${BARE[@]}" "$CONT/Resources/bin/limactl" --version 2>&1)" || {
  echo "the bundled limactl did not answer --version: $LIMA_WORD" >&2
  exit 1
}
case "$LIMA_WORD" in
*"limactl version 2"*) ;;
*)
  echo "the bundled limactl reports [$LIMA_WORD], not a 2.x release" >&2
  exit 1
  ;;
esac
note "the bundled limactl answers: $LIMA_WORD"

# The guest agent Lima requires beside the limactl it runs
# (usrlocal.GuestAgentBinary's lookup — <limactl-dir>/../
# share/lima/), the VM template, and the daemon wheel the
# onboarding installs: present, by shape.
for f in \
  "$CONT/Resources/share/lima/lima-guestagent.Linux-aarch64.gz" \
  "$CONT/Resources/share/lima/LICENSE" \
  "$CONT/Resources/guest/msksd-vm.yaml" \
  "$CONT/Resources/dictation-pins.json" \
  "$CONT/Resources/wheels/"msks-*.whl; do
  [ -f "$f" ] || {
    echo "missing the phase-2 prerequisite: $f" >&2
    exit 1
  }
done
note "the guest agent, its license, the template, and the daemon wheel ride the zip"

# The dictation pins after the roundtrip (#1465): the file
# the first-use download reads parses under the bundle's own
# interpreter, and the shims the install lands are present in
# the wheel the bundle carries — a bundle whose pins were
# mangled at zip time fails here, not at the user's first
# dictate.
"${BARE[@]}" "$PY" -c "
from msks.client.dictateengines import read_pins, shim_body
pins = read_pins()
assert pins is not None, 'the bundle carries no dictation pins'
assert pins.sha256 and pins.url and pins.ffmpeg_configuration
assert len(pins.engines) == 2
for name in ('pw-record', 'pw-cat', 'notify-send'):
    body = shim_body(name)
    assert 'exec' in body, f'the {name} shim is empty'
print('   the dictation pins parse, the shims ship in the wheel')
"

# The license rule after the roundtrip: no guest image bytes
# under Resources/ — the build-side guard's own coverage (every
# VM-disk format by extension, the compressed forms, the
# channel's flavor archives); this pins that the zip did not
# grow any.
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
  exit 1
fi
note "no image bytes under Resources/ (the license rule holds)"

# --- 5. the report --------------------------------------------------

note "smoke ok: $APP"
