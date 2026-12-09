# macos-app (the bundle spike, #1450)

Phase 1 of #1447 (umbrella #1446): the spike that decides how
`msks.app` gets built. It produced a working, drag-anywhere,
ad-hoc-signed `.app` that opens the **existing GUI** against an
existing `msks-setup-macos-host` install, and it records every
mechanic #1452 needs to turn the throwaway into the production
`scripts/build-app.sh`.

## The verdict: hand-rolled, over python-build-standalone

Briefcase was the working choice going in (#1446's decision
list). The spike replaces it:

- **It rejects the Qt wheels we pin, by default.**
  Briefcase's `pip install` pins the target platform to its
  Python support package's floor (macOS 11.0), and the
  PySide6-Essentials 6.12 wheels are tagged `macosx_14_0`, so
  the resolver finds nothing. The `min_os_version = "14.0"`
  knob fixes the arm64 pass; `universal_build = false` is then
  needed because the x86_64 pass trips on the cryptography
  wheel tags. Two config edits stand between the default and
  one resolved requirement, and the dependency set itself is
  one the project already pins and locks.
- **It owns the project shape.** Briefcase wants its own app
  project (its `pyproject.toml` sections, its `sources` layout,
  a wrapper package around the real entry) sitting beside the
  repo's. The hand-rolled build takes the wheel the release
  workflow already produces.
- **No control over the tree.** The bundle it built here is
  655 MB against the hand-rolled 266 MB, because the prune
  (the computed Qt closure below) has no hook in its template.
  Its first launch took 3.7 s (no bytecode precompile; 1.19 s
  on the second) against 0.48–0.69 s precompiled.
- What Briefcase does provide — a stub launcher, a bundled
  Python, ad-hoc signing — is exactly what the hand-rolled
  build reproduces in ~200 lines of shell plus a 90-line C
  stub, all inside the repo's `scripts/` culture and the
  release workflow's arm64 runner.

Briefcase was actually run, not surveyed: a scaffold project
was created (`briefcase new`), wired to the msks wheel and the
client dependency set, and taken through `create`, `build`,
and `run` on this host. Its app launched correctly (window,
menu bar, bundle association all proper). The comparison
numbers above are from that run.

## Layout

- `build-app.sh` — the builder. `./build-app.sh
[--client-only] [--no-prune] [--out DIR]`. Fetches and
  sha-pins the interpreter, stages the bundle, pip-installs,
  prunes, compiles, signs, smokes, and reports.
- `launcher.c` — the bundle's main executable: a Mach-O stub
  that scrubs the session's Python/Qt variables and execs the
  bundled interpreter over `msks.client.cli gui`.
- `entitlements.plist` — the hardened-runtime entitlements,
  each with the measured reason it is carried.
- `vendor/` — the pinned python-build-standalone tree (not
  committed; `build-app.sh` refetches by sha256).
- `build/` — the output (not committed).

## Running

From this directory, with the wheel built at the repo root
(`uv build --wheel` in the devenv shell):

```sh
./build-app.sh --client-only   # 266 MB, the phase-1 shape
open build/msks.app
```

The GUI reads the user's existing client config
(`~/.config/msks/msks.yaml`), so on a host with an
`msks-setup-macos-host` install it shows that daemon's
workspaces with no setup of its own — the phase-1 contract.
This spike was verified against a live install: the daemon at
`https://127.0.0.1:8660` answered during the run, the window
opened at the default 1280×720, the menu bar read
`Apple | msks`, and LaunchServices registered the process as
`msks` (`dev.msks.msks`), in front, foreground.

## The bundle's shape

```text
msks.app/Contents/
  MacOS/msks            the C stub (the main executable)
  Resources/Python/     the python-build-standalone prefix
    bin/python3.14      the interpreter the stub execs
    lib/python3.14/     the stdlib + the pip-installed client set
  Resources/msks.icns   from the repo's hicolor PNGs (iconutil)
  Info.plist            version from the wheel name
  _CodeSignature/       the ad-hoc, hardened-runtime seal
```

The prefix sits under `Resources/`, not `Frameworks/`:
`Contents/Frameworks` is a conventional directory whose entries
codesign's `--deep` walk expects to be frameworks — a plain
unix prefix there makes signing fail with `bundle format
unrecognized, invalid, or unsuitable` (measured; Briefcase puts
its Python there too, as a real `Python.framework`). #1452's
plan to relocate the Qt frameworks into `Contents/Frameworks/`
is compatible: frameworks belong there, prefixes do not.

## The findings

### The bundled Python

[python-build-standalone](https://github.com/astral-sh/python-build-standalone)
(the same builds uv installs), `install_only_stripped`:

- **Relocatable by construction.** The interpreter's rpath is
  `@executable_path/../lib`, and the prefix discovery walks
  from the binary's own path: copy the tree anywhere and
  `sys.prefix` and `site-packages` follow it (measured by
  running a copied tree from `/tmp`). No `PYTHONHOME`, no
  `install_name_tool`, no framework build needed.
- **pip ships inside it** (26.3 at this pin), so the builder
  needs no bootstrapping; `pip install --prefix` lands packages
  in the prefix's own default `site-packages`, so the app needs
  no `PYTHONPATH`.
- **Every Mach-O arrives ad-hoc linker-signed** (the
  interpreter, `libpython`, the stdlib extensions), which is
  what lets the bundle re-sign with `codesign --deep` in two
  calls — no per-file signing pass.
- **macOS 11.0 minimum** (`LC_BUILD_VERSION`); the Qt wheels
  floor higher, and the bundle's plist follows them (below).
- The pin: `cpython-3.14.11+20261208-aarch64-apple-darwin`,
  sha256-checked by `build-app.sh`. 23 MB compressed,
  ~60 MB unpacked. The check runs whenever the tar ball is
  about to be used; an already-unpacked
  `vendor/python-standalone` tree is trusted without
  re-verification (delete `vendor/` to force a refetch).

### PySide6 relocation: there are no steps

The wheel tree is already self-relative. `QtCore.abi3.so`
loads `@rpath/libpyside6...` and `@rpath/QtCore.framework/...`
with rpaths `@loader_path/` and `@loader_path/Qt/lib`; the Qt
frameworks reference each other the same way. The whole
`site-packages` directory moves with the bundle and nothing
relinks. The relocation work the spike found is three other
things:

1. **Keep the tree whole.** Splitting the Qt frameworks out of
   `PySide6/Qt/lib` breaks the `@loader_path` rpaths; there is
   nothing to gain by moving them for phase 1.
2. **Prune by computed closure, never by list.** The GUI's
   import closure is QtCore, QtGui, QtWidgets, QtSvg — but no
   `.so` lists QtDBus; the QtGui **framework binary** links it.
   A hardcoded keep-list dropped QtDBus and the GUI died at
   import inside the signed bundle. `build-app.sh` BFS-walks
   `otool -L` from the binding modules, the pyside/shiboken
   libraries, and the kept plugins; the closure is {QtCore,
   QtDBus, QtGui, QtSvg, QtWidgets}, 5 frameworks, 45 MB of
   the wheel's 163 MB `Qt/lib`. With the Qml tree, the
   translations, the three standalone designer apps, and the
   tool binaries gone, PySide6 is 104 MB of the wheel's 348
   MB. The walk is bash-3.2-safe (newline-joined queue,
   space-delimited keep set, no associative arrays): the
   stock macOS `/bin/bash` and the GitHub runner images ship
   3.2, and #1453's builder runs there. The plugin tree
   prunes by category the same way: platforms (cocoa,
   minimal, offscreen) and iconengines (svgicon) stay; every
   other category ships dylibs that link the frameworks the
   closure just deleted (measured: `tls` and
   `networkinformation` need QtNetwork, `imageformats` needs
   QtPdf, `designer` needs a dozen) — 15 MB of dangling
   dlopens or dead weight removed with them.
3. **The x86_64 slices ride along.** The Qt pair ship
   universal2 wheels; the arm64-only `lipo -thin` pass is
   #1452's call (it halves the frameworks again, and every
   thinned Mach-O must be re-signed).

### The hardened runtime and its entitlements

`codesign --options runtime` sets the flag (`flags=0x10002
(adhoc,runtime)` measured). The A/B on this host (macOS 27.2,
arm64):

| entitlements                          | result |
| ------------------------------------- | ------ |
| empty dict                            | runs   |
| disable-library-validation only       | runs   |
| allow-unsigned-executable-memory only | runs   |
| both                                  | runs   |

Every Mach-O in the tree is ad-hoc signed with no team, and
dyld's Library Validation does not reject no-team code loaded
by a no-team main. The two entitlements stay in
`entitlements.plist` as insurance, each with its reason on the
file: `disable-library-validation` is the one a
Developer-ID/notarized signature would require (a team-signed
main refuses the wheels' ad-hoc code without it, and older
macOS enforced the no-team case), and
`allow-unsigned-executable-memory` costs nothing while Qt
minor versions have historically needed it for some QtGui
paths. Re-running the A/B belongs in #1452's smoke.

### The pyghostty ctypes load

Nothing to do. `library_path()` resolves the wheel's
`pyghostty/_lib/libghostty-vt.dylib` through `find_spec`, and
`ctypes.CDLL` dlopens it by absolute path — the dylib's
install ID (`@rpath/libghostty-vt.dylib`) is irrelevant to a
direct dlopen, its dependencies are libSystem alone, and it
arrives ad-hoc linker-signed like the rest. The smoke loads it
inside the bundle and resolves `ghostty_terminal_new`. The
`GHOSTTY_VT_LIB` override stays available for debugging a
bundled app; the launcher does not need to set it.

### The launcher: a Mach-O stub, one process

`Contents/MacOS/msks` must be a Mach-O binary: codesign needs
one to carry the runtime flag and the entitlements (a shell
script is not signable), and LaunchServices hands the main
executable no arguments, so nothing but a stub can tell the
interpreter to run `-m msks.client.cli gui`.

The stub (`launcher.c`) scrubs `PYTHONHOME`/`PYTHONPATH` and
the Qt platform overrides, pins `PYTHONNOUSERSITE=1` and
`PYTHONDONTWRITEBYTECODE=1`, and **execs** the bundled
interpreter — one process, the PID LaunchServices registered.
Measured consequence: the LaunchServices app association
survives the exec. `lsappinfo` shows the process as
`"msks"`, `bundleID="dev.msks.msks"`, bundle path set, in
front, foreground; the menu bar reads `msks`; a second `open`
activates the running instance instead of launching another.
(The #1048 shim's two-process shape lost exactly this.) One
cosmetic residue: System Events calls the process
`python3.14` — the executable's basename — which only affects
AppleScript addressing, not the Dock, Cmd-Tab, or the menu
bar. Naming the exec'd binary `msks` (a copy of
`python3.14` in `bin/`) would clean it if anyone cares.

The smoke runs the stub itself, not just the interpreter it
execs: `Contents/MacOS/msks --help` reaches the CLI's `gui`
command through the stub's path derivation, env scrub, argv
construction, and exec, and renders help without opening a
window (the Qt import lives inside `run()`, which `--help`
never reaches). A launcher regression would otherwise leave
a green build over a dead app.

### The seal: a signed bundle is immutable at runtime

The first end-to-end build signed the bundle, then the smoke
ran the interpreter — and Python wrote `__pycache__` into the
sealed tree. Every later `codesign --verify` failed with
`a sealed resource is missing or invalid`, and a
Gatekeeper-quarantined launch would have died the same way.
The fix is the build order plus the launcher's pinned
`PYTHONDONTWRITEBYTECODE=1`:

1. `pip install` and the prune mutate the tree,
2. `compileall` ships the `.pyc` (the `-x '\.tmpl\.py$'`
   pattern skips the Jinja templates the unpruned PySide6
   tree carries),
3. the smoke runs (with bytecode writes off),
4. `codesign` seals the finished tree, and nothing writes
   after it.

`compileall` is also why the bundle's first launch is
0.48–0.69 s to checkin against Briefcase's 3.7 s (1.19 s
second launch, once its pyc had cached).

### Info.plist and the platform floor

The keys that matter: `CFBundleName`/`CFBundleDisplayName` =
`msks` (the menu bar and Dock name), `CFBundleIdentifier` =
`dev.msks.msks` (a spike value; #1452 owns the real one),
`CFBundleIconFile` = the icns, `NSHighResolutionCapable`, and
`LSMinimumSystemVersion` = **14.0** — the Qt 6.12 wheels'
`macosx_14_0` tag, not the interpreter's 11.0. The M3-and-later
floor from #1446 is the **install's**, not the bundle's: the
GUI client runs on any arm64 Mac, while the nested
virtualization the daemon's Lima VM needs (cloud-hypervisor
under Apple Virtualization) requires M3+. The floor belongs to
phase 2's onboarding host check, not to this launcher.

### Size and build time (measured on this host)

| build                    | bundle | zipped | warm build | first launch   |
| ------------------------ | ------ | ------ | ---------- | -------------- |
| client set, pruned       | 266 MB | 97 MB  | 10 s       | 0.48–0.69 s    |
| client set, pruned, cold | 266 MB | 97 MB  | 26 s       | —              |
| full base set, pruned    | 734 MB | 273 MB | 31 s       | —              |
| full base set, unpruned  | 979 MB | 353 MB | 29 s       | —              |
| Briefcase, client set    | 655 MB | —      | —          | 3.7 s / 1.19 s |

(The pruned rows are after the plugin-category prune; the
earlier runs without it recorded 281 MB / 746 MB.)

The full base set carries the daemon's heavyweights
(mitmproxy, litellm, boto3, tokenizers…) that the client never
imports: 895 MB of site-packages before its prune (652 MB
after) against the client set's 192 MB. That delta is #1451's
whole brief.

## What the phase inherits

- **#1451** — the client set the spike measured: the wheel
  `--no-deps` plus PySide6-Essentials, pyghostty, httpx,
  pyyaml, textual, rich, typer, websockets, cryptography,
  certifi. `websockets` is the one the import closure forces
  (`msks.client.egress` imports it at module scope). Everything
  resolves arm64 wheels on this host; the Qt pair ship
  universal2 (arm64 inside).
- **#1452** — the builder is `build-app.sh` nearly verbatim:
  the computed closure, the plugin-category prune, the seal
  order, the smoke (interpreter and stub both), and the
  bash-3.2 constraint the walk already respects. Open
  decisions left to it: the real bundle identifier, the CLI
  entry-point wrappers (pip's are deleted — their shebangs
  point at the staging path), the `lipo -thin` pass, and the
  arm64-only runner check. On signing: the spike's
  `codesign --deep` re-signs nested code with the entitlements
  applied — inert for plain libraries, but the production
  builder should sign nested code without entitlements and
  apply them to the main executable only, the shape Apple
  documents for `--deep`'s retirement. The `--out` guard
  checks the textual path only; a symlinked target is
  followed by `rm -rf`, so the production builder wants a
  resolved-path check.
- **#1453** — the runner needs clang (it compiles the stub) and
  the pbs tarball by sha; everything else is pip. The
  `LSMinimumSystemVersion` and the entitlements A/B belong in
  the release smoke.
- **#1454** — the Gatekeeper line: `spctl -a -t exec` answers
  `rejected` for every ad-hoc build, which is the designed
  unidentified-developer wall the right-click → Open flow
  documents.

## Known gaps (spike scope)

- The `python3.14` process name in System Events (above).
- No x86_64 or universal2 anything — the phase is
  Apple-Silicon-only.
- The dock icon renders from the bundle's icns by convention;
  it was not pixel-verified (the spike host's screen was not
  inspected for the tile).
- The terminal path (pyghostty under a live workspace) was
  exercised through the ctypes load and the suite's coverage,
  not by opening a workspace from the bundled app.
