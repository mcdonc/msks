{
  pkgs,
  config,
  lib,
  ...
}:
let
  # jscpd token-clone scanner (#71, ported from klangk #2904): 5.x ships
  # a prebuilt Rust binary via platform-specific npm packages
  # (esbuild-style), so it is not in nixpkgs; pin the binary per platform
  # with fixed hashes (the fmtk pattern). One pinned version keeps clone
  # reports reproducible across contributors and CI. The `msks-jscpd`
  # script and the pre-commit gate hook run it over the backend. The
  # linux branches go beyond klangk verbatim: the arm64-gnu tarball is
  # pinned too (same package family), and any other platform fails at
  # eval time instead of silently installing a foreign-arch binary.
  jscpdBinaryVersion = "5.0.16";
  jscpd = pkgs.stdenv.mkDerivation {
    pname = "jscpd";
    version = jscpdBinaryVersion;
    src = pkgs.fetchurl {
      url =
        if pkgs.stdenv.hostPlatform.isDarwin then
          "https://registry.npmjs.org/jscpd-darwin-"
          + (if pkgs.stdenv.hostPlatform.darwinArch == "arm64" then "arm64" else "x64")
          + "/-/jscpd-darwin-"
          + (if pkgs.stdenv.hostPlatform.darwinArch == "arm64" then "arm64" else "x64")
          + "-${jscpdBinaryVersion}.tgz"
        else if pkgs.stdenv.hostPlatform.isx86_64 then
          "https://registry.npmjs.org/jscpd-linux-x64-gnu/-/jscpd-linux-x64-gnu-${jscpdBinaryVersion}.tgz"
        else if pkgs.stdenv.hostPlatform.isAarch64 then
          "https://registry.npmjs.org/jscpd-linux-arm64-gnu/-/jscpd-linux-arm64-gnu-${jscpdBinaryVersion}.tgz"
        else
          throw "jscpd: no prebuilt binary for ${pkgs.stdenv.hostPlatform.system}";
      hash =
        if pkgs.stdenv.hostPlatform.isDarwin then
          (
            if pkgs.stdenv.hostPlatform.darwinArch == "arm64" then
              "sha256-vntXwMkns8HqtHwVzxthzun0tpRAe755YKB5k4c3Wqg="
            else
              "sha256-X2hK+EAgrXGRLUymdo5qgTuWoFQ3U0cz9J064UFQppM="
          )
        else if pkgs.stdenv.hostPlatform.isx86_64 then
          "sha256-+6PhbDzUn0e4sQgsUs/kF0C5HlMOixZvlNolO9a4VdI="
        else
          "sha256-hTlIJMcf3vi8qbJLKR0Txc1a5BOYYjkPc6YWTwCiEEc=";
    };
    sourceRoot = ".";
    dontConfigure = true;
    dontBuild = true;
    dontStrip = true;
    installPhase = ''
      install -Dm555 -t $out/bin package/bin/jscpd
    '';
  };

  # The release artifacts (#537), each its own derivation
  # so `devenv build outputs.<name>` builds one without evaluating
  # or building the others. `outputs.server` is the one msks wheel
  # build (nix/msks-pkg.nix) against the full daemon closure (#793):
  # the wheel installs every console script, so the closure carries
  # msksd and the client commands (`msks`, `msks-term-popup`) — the
  # old client output, a second wheel build with a trimmed
  # dependency list, is gone (two buildPythonPackage derivations
  # over the same wheel cannot coexist in one environment, and the
  # lean install had no users). The guest images cover both
  # flavors the guests come in (#250): the Debian archive is the
  # one msks-build-guest-archive lands in the daemon state as the
  # default image; the NixOS archive builds standalone the same
  # way. flake.nix re-exposes the server output and the Debian and
  # NixOS image archives for `nix build`, the devenv-less release
  # path (#537). The Fedora archive is devenv-only.
  # releasePkgs carries the certifi floor tripwire (#785 → #1290) —
  # the same guard flake.nix applies to its pkgs, so both halves
  # build identical store paths — while the dev shell's plain pkgs
  # stays untouched. The overlay machinery that used to patch a
  # below-floor pin is retired (#1290): the pinned set
  # clears the floor.
  releasePkgs = (import ./nix/certifi-floor.nix).asserted pkgs;
  msksServer = releasePkgs.python314.withPackages (ps: [
    (ps.callPackage ./nix/msks-pkg.nix {
      litellm = ps.callPackage ./nix/litellm-pkg.nix { };
    })
  ]);
  guestImages = import ./nix/guest.nix { pkgs = releasePkgs; };

  # The daemon-side VMM toolchain (#665): cloud-hypervisor and the
  # netfilter family refuse to evaluate on aarch64-darwin (nixpkgs
  # marks them Linux-only), so they gate the whole set behind
  # lib.optionals below; the rest (e2fsprogs, cdrtools) evaluate
  # on darwin too but ride along, because their work — growing and
  # checking workspace volumes, building the cidata seed disks —
  # runs on the daemon host. A macOS shell carries every tool
  # whose work the host can do (the client over MSKSC_URL, the
  # Python/uv toolchain, the gates), and the daemon, its
  # processes, and the smoke paths stay Linux-only by nature (they
  # drive /dev/kvm).
  # The PySide6 wheels' sonames (#927): the manylinux wheels link
  # the FHS shared objects a Nix store path never provides, so
  # every soname the GUI's import closure names — QtCore,
  # QtGui, QtWidgets, and the offscreen/xcb/wayland platform
  # plugins. The wayland egl subplugin joins them; Qt's shm
  # emulation covers the rest of its graphics integration. gets its store path here. The wheels name a few
  # dozen more (QtNetwork's krb5, the gtk/cups drivers) that
  # the GUI never loads; QtNetwork stays out by decision
  # (#928): the REST calls go through msks.client.rest (httpx)
  # on the asyncio bridge, never Qt's own network stack. The
  # offscreen test in test_client_gui.py pins the set: it fails
  # when a soname the closure needs is missing (a plain NixOS
  # host has no nix-ld to paper over it; the CI runner's FHS
  # dirs would hide the gap the other way). libstdc++ and
  # libgcc_s no test pins: LD_LIBRARY_PATH below always carries
  # both, ahead of any rpath.
  gui-libs = with pkgs; [
    # libstdc++.so.6, every Qt .so links it. The choice of
    # stdenv's runtime (gcc 15 at the time of #937) is
    # deliberate, and an LD_LIBRARY_PATH entry cannot upgrade
    # it: the nix python interpreter itself links libstdc++ and
    # carries stdenv's copy in its own RUNPATH, so that library
    # is in the process link map before any Qt or plugin load —
    # the map decides, not the search path (probed live: a
    # cssparser needing GLIBCXX_3.4.35 still resolved gcc 15's
    # libstdc++ with gcc 16's first on LD_LIBRARY_PATH, and a
    # preloaded gcc 16 libstdc++ drags its newer glibc along
    # and dies). The #937 answer is the GUI-side style pin: the
    # session style engine that needed the newer symbols never
    # loads. A future library that truly needs a newer
    # libstdc++ moves this whole pin to that toolchain, not
    # this entry.
    stdenv.cc.cc.lib
    libgcc # libgcc_s.so.1, beside libstdc++
    zlib # libz.so.1, QtCore's compressor
    zstd # libzstd.so.1, beside it
    libGL # QtGui's OpenGL link; offscreen still loads it
    libdrm # libGL's own dependency, its own store path
    libxkbcommon # the keymap translation every platform plugin shares
    wayland # libwayland-client/egl/cursor, the wayland plugin's link
    glib # QtCore's event-loop integration
    dbus.lib # libdbus-1.so.3, QtDBus's link (the daemon lib output)
    fontconfig # font resolution for the offscreen renderer (#928)
    freetype # fontconfig's rasterizer backend
    expat # fontconfig's parser, its own store path
    libxcb # the X protocol transport, the core connection only
    libxcb-cursor # libxcb-cursor.so.0 — Qt 6.5+ requires it for xcb
    libxcb-wm # libxcb-icccm.so.4, the xcb plugin's window manager talk
    libxcb-util # libxcb-util.so.1, the atoms/geometry helpers
    libxcb-image # libxcb-image.so.0, the xcb plugin's pixmaps
    libxcb-keysyms # libxcb-keysyms.so.1, key mapping over xcb
    libxcb-render-util # libxcb-render-util.so.0, xcb rendering helpers
    libx11 # the X family QtGui and the xcb plugin link
    libxext
    libxfixes
    libxrandr
  ];

  linuxOnly = with pkgs; [
    cloud-hypervisor # VMM driven by the local backend (#1); ships ch-remote
    virtiofsd # the vhost-user-fs daemon behind host mounts (#620)
    e2fsprogs # resize2fs/e2fsck: grow and check workspace volumes
    cdrtools # genisoimage: the #41 cidata seed disks (iso9660)
    iproute2 # taps and addresses for the dev daemon's workspaces
    iptables # diagnose foreign FORWARD drops (docker's policy on CI runners)
    # that block the egress forward path the nft rules accept (#75/#52)
    nftables # egress chains/NAT for the #52 smoke path
    conntrack-tools # the consent-revocation tool the daemon execs (net/conntrack.py, #52)
    # Egress consent's NFQUEUE binding (#69): the C libraries the
    # vendored ctypes binding (msks/net/nfqbind.py, #542) loads by
    # soname at runtime — present in every Linux dev/CI shell so
    # the consent path runs, with LD_LIBRARY_PATH below pointing
    # the load at these store paths.
    libnetfilter_queue
    libnfnetlink
    # The GUI's dictation (#1214): whisper-cli transcribes each
    # clip once from the checkout's `msks gui`. The capture and
    # the tones run through the host session's own PipeWire
    # (pw-record, pw-cat), the notification through its libnotify,
    # and the models land in the user's cache.
    whisper-cpp
  ];
in
{
  # msks dev environment: Python 3.14 + the daemon-side VMM
  # toolchain on Linux (#2). Mirrors the klangk conventions (AGENTS.md): CI-identical test task,
  # testmon for scoped iteration, xenon rank-A gate via a single script
  # shared with the pre-commit hook.
  languages.python = {
    enable = true;
    # Pinned to the channel's python314 rather than the `python3` alias —
    # the toolchain version is a project decision, not an accident of the
    # pinned nixpkgs channel's default minor (klangk #2844 precedent).
    package = pkgs.python314;
    venv.enable = true;
    uv = {
      enable = true;
      # sync.enable left off: devenv's sync gate fingerprints only the root
      # pyproject.toml and not uv.lock, so lock-only bumps (uv lock
      # --upgrade) skip sync and the venv goes stale. msks:uv-sync below
      # owns dependency sync (klangk workaround, see their devenv.nix).
    };
    directory = ".";
  };

  packages =
    with pkgs;
    [
      bash # explicit bash for shell scripts (CI /bin/sh may be dash)
      # The macOS app bundle's dictation engines build (#1465):
      # whisper.cpp compiles through cmake inside
      # scripts/build-app.sh (the GH macOS runner ships its own
      # cmake; the dev host gets it here).
      cmake
      curl # unix-socket REST poking during CH debugging
      jscpd # token-clone scanner (#71), pinned rust binary (see above)
      openssh # host-side ssh client: the forward-path smoke (#110) and
      # the documented ssh workflow (#112) run over `msks forward`
      qemu # qemu-img for rootfs conversion during guest-image experiments
      rsync # host-side rsync over the forward (#110's sync path)
      ruff
      # Type checker for the #1373 gate: ty over the whole tree in
      # scripts/check_ty_baseline.py (hook + preflight + msks-ty).
      # Pinned through this channel like ruff and jscpd, so the
      # diagnostic set the baseline carries is reproducible across
      # contributors and CI; a channel bump that changes what ty
      # reports lands as a reviewed baseline diff, not a silent
      # gate flip.
      ty
      socat # AF_UNIX <-> pty/stdio plumbing for CH socket debugging
      tcpdump # packet-level debugging of the egress path (tap vs uplink)
      tmux # the #379 terminal_open_cmd launcher runs the workspace
      # shell in a local tmux session and raises consent popups
      # (display-popup) over it when a verdict is required
      # cyclomatic-complexity gate tool: built against python3.14 because
      # nixpkgs' top-level xenon runs on an older python whose parser can
      # reject syntax ruff format writes for a 3.14 codebase, silently
      # skipping files (klangk #3411/#3415 precedent). scripts/xenon-gate.sh
      # turns any such skip into a hard failure.
      (pkgs.callPackage (pkgs.path + "/pkgs/by-name/xe/xenon/package.nix") {
        python3 = pkgs.python314;
      })
      (python314Packages.radon) # complexity introspection (radon cc)
    ]
    ++ lib.optionals pkgs.stdenv.hostPlatform.isLinux linuxOnly;

  env.UV_PYTHON = config.languages.python.package;
  # Runtime .so loads (LD_LIBRARY_PATH) resolve against the nix
  # store — each library carries its .so in one output. Nothing
  # compiles against them anymore (#542), so no CFLAGS/LDFLAGS.
  # Linux only (#665): the libraries live in the Linux-only
  # package set, so a macOS shell exports an empty path rather
  # than forcing their (unevaluatable) store paths. The gui-libs
  # set (#927) carries the same story for the PySide6 wheels:
  # every soname their .so files name gets a store path, so a
  # plain NixOS host (no nix-ld, no FHS compat) imports QtCore
  # and loads the xcb platform plugin unaided. A macOS shell
  # needs none of them (its wheels bundle their Qt dylibs and
  # link the system frameworks), so the export stays Linux-only.
  env.LD_LIBRARY_PATH = lib.optionalString pkgs.stdenv.hostPlatform.isLinux (
    lib.concatStringsSep ":" (
      [
        "${pkgs.libnetfilter_queue}/lib"
        "${pkgs.libnfnetlink}/lib"
      ]
      # getLib picks each package's library output — bare string
      # coercion takes the first output, which for glib and
      # fontconfig is bin (no .so files at all).
      ++ map (p: "${lib.getLib p}/lib") gui-libs
    )
  );

  # The nixpkgs source the devenv lock pins — the revision every
  # guest build compiles against. Exported to every devenv context
  # (shells, processes, tasks, scripts), so the build scripts'
  # GUEST_NIXPKGS requirement holds however they are reached:
  # the msksd process exec or a hand-run script from a shell.
  env.GUEST_NIXPKGS = pkgs.path;

  # The GUI docs chapter's screenshots (#1172): scripts/gui_screens.py
  # renders the window offscreen under a fontconfig the script writes
  # with this one directory in it, so the chrome's pixels do not vary
  # with the host's fonts. The directory is the store path the devenv
  # lock pins, and its DejaVu Sans is the face the script resolves the
  # chrome to: the one face with every marker the GUI paints (✗, ↻,
  # ·) in a single file. The terminal's face is the wheel's own bundled
  # JetBrains Mono and needs no fontconfig. A host needs nothing else,
  # and the script refuses without the variable; the setup is written
  # in docs/development.md.
  env.GUI_SCREENS_FONT_DIR = "${pkgs.dejavu_fonts}/share/fonts/truetype";

  # The msks client (#21) targets the DEV DAEMON (#231) by default,
  # so `msks ls` / `msks ssh` work from any devenv shell with no
  # exports. The URL, token, and CA all resolve per shell in
  # enterShell, from the daemon's state dir — the API port included,
  # which the msksd process seeds into that dir (each worktree its
  # own stable port). Until the daemon's first boot those files do
  # not exist, so the presets stay unset (a value exported before
  # entering the shell survives) and the client warns it does not
  # verify on first connect.

  # The shippable artifacts on their own store paths (#537): see
  # the let block above. `devenv build` (no attributes) builds them
  # all; `devenv build outputs.server` builds one.
  outputs = {
    server = msksServer;
    guest-image-debian = guestImages.image-archive-debian;
    guest-image-fedora = guestImages.image-archive-fedora;
    guest-image-nixos = guestImages.image-archive-nixos;
  };

  tasks = {
    # WORKAROUND (klangk pattern): devenv's uv sync gate only hashes the
    # root pyproject.toml, never uv.lock — lock-only changes skip sync and
    # the venv silently goes stale. This task runs `uv sync` unconditionally:
    # on a current venv it is a ~0.1s no-op, cheaper than getting the gate
    # right. `after` pins ordering: the venv must exist before sync, or
    # devenv:python:virtualenv would `rm -rf` the freshly-synced deps. The
    # GUI dependencies are base dependencies since #1023, so the plain
    # sync imports PySide6 for the GUI suite's offscreen tests (#924).
    "msks:uv-sync" = {
      exec = ''
        cd "$DEVENV_ROOT"
        uv sync -p "$UV_PYTHON" --group dev
      '';
      after = [ "devenv:python:virtualenv" ];
      before = [ "devenv:enterShell" ];
    };
    # WORKAROUND (#32, klangk #3444 pattern): devenv 2.3.x's RunMode::All
    # scheduler adds the prerequisites of every visited task — including
    # the skipped devenv:enterTest (it sits `after` enterShell), whose
    # prerequisite devenv:git-hooks:run is the full pre-commit suite —
    # so a failing hook aborts `devenv shell` before it opens. Clearing
    # the `before` edge keeps that task out of the shell's task graph
    # (mkForce replaces the upstream list; a plain `before = [ ]`
    # concatenates with it and changes nothing). The commit-time hook
    # keeps enforcing the suite on `git commit`. Remove this override
    # once an upstream release stops scheduling prerequisites of
    # skipped tasks.
    "devenv:git-hooks:run" = lib.mkIf config.git-hooks.enable {
      before = lib.mkForce [ ];
    };
  };

  # The deployment-host daemon, dev shape (#231): msksd runs
  # FIRST-LEVEL on this host — cloud-hypervisor on the real /dev/kvm,
  # with per-VM taps and the egress consent stack in this kernel.
  # Lifecycle: `devenv processes up` (the managed
  # FOREGROUND process below — attached, Ctrl-C stops) or `msks-dev`
  # (the same script by hand); scripts/dev-daemon.sh is the one
  # source of truth both exec. The detached daemon mode also works;
  # the nohup+pidfile variant was tried and dropped. The two ambient
  # caps arrive through the host's capability wrapper
  # (security.wrappers.msks-caps): net_admin for per-VM taps and
  # nftables chains, net_bind_service for the egress stack's DHCP 67
  # and DNS 53 — the wrapper is the whole grant (devenv's
  # linux.capabilities broker was tried and dropped: a root helper on
  # a rotating store path plus wildcard sudoers for the same grant).
  # More than one worktree runs its own instance: each seeds a
  # stable API port into its own state dir (guarded by a state-dir
  # lock — one daemon per catalog), and the egress subnet derives
  # from the port (a distinct private 10.x/16 each) so concurrent
  # instances allocate disjoint /30 pools.
  #
  # The registration is Linux-only (#707), the same gate the
  # linuxOnly set above uses: a macOS host cannot run the daemon,
  # so `devenv processes up` there registers no processes at all
  # instead of supervising the refusal into a restart loop. The
  # msks-dev script below stays registered everywhere — its own
  # uname gate names the development chapter on a Mac.
  processes = lib.mkIf pkgs.stdenv.hostPlatform.isLinux {
    # The dev-mode daemon as a managed foreground process (#231):
    # `devenv processes up` (no -d) runs it attached; the manager
    # supervises restarts and owns the graceful stop (grace below).
    # The exec IS the msks-dev script — same seeding, same wrapper
    # chain, one source of truth.
    msksd = {
      exec = ''exec bash "$DEVENV_ROOT/scripts/dev-daemon.sh"'';
      # A workspace's stop cycle needs its window — the
      # page-cache-only-commit data-loss lesson (#146). The grace
      # covers the stop default (MSKSD_SHUTDOWN_TIMEOUT_S, 90s
      # since #787) plus the stop's own overhead past the deadline
      # — the request timeout per poll, the fs-daemon grace, the
      # net detach — the product unit's TimeoutStopSec=180s window.
      shutdown.grace = 180;
    };
  };

  # --- msks command scripts (#166) ---
  # Plain scripts on the shell's PATH: invoked directly from a devenv
  # shell (`msks-xenon`) or from outside (`devenv shell -- msks-xenon`).
  # No task DAG and no per-invocation devenv CLI startup — devenv bakes
  # each entry into an executable. They live here (rather than as
  # standalone files under scripts/) because several need the
  # Nix-interpolated pinned nixpkgs path (${pkgs.path}, which moves
  # with devenv.lock). The one true msks task left is `msks:uv-sync`
  # above — it needs `after`/`before` ordering against the
  # devenv-managed venv and shell tasks. The build scripts run their
  # nix-build unconditionally: with unchanged inputs the nix cache
  # makes that a quick no-op, which replaces devenv's execIfModified
  # task cache without its stale-hit failure modes (#160).

  scripts.msks-xenon = {
    description = "Complexity gate: rank A everywhere";
    exec = ''exec bash "$DEVENV_ROOT/scripts/xenon-gate.sh" "$@"'';
  };

  scripts.msks-jscpd = {
    description = "Token-clone gate over the backend";
    exec = ''exec bash "$DEVENV_ROOT/scripts/jscpd-gate.sh" "$@"'';
  };

  scripts.msks-lines = {
    description = "Module-length gate: 2000-line ceiling, shrinking exemptions";
    exec = ''exec bash "$DEVENV_ROOT/scripts/lines-gate.sh" "$@"'';
  };

  scripts.msks-ty = {
    description = "Type-check gate: ty diagnostics vs the baseline (--update-baseline re-records)";
    exec = ''exec python "$DEVENV_ROOT/scripts/check_ty_baseline.py" "$@"'';
  };

  scripts.msks-preflight = {
    description = "All pre-commit offenders in one pass, before the commit attempt (--fast skips the suite)";
    exec = ''exec bash "$DEVENV_ROOT/scripts/preflight.sh" "$@"'';
  };

  # Guest VM assets out of the pinned nixpkgs, no manual downloads
  # (#5). ${pkgs.path} is the nixpkgs source the devenv lock itself
  # evaluated — the guest toolchain cannot drift from the dev shell,
  # and the build needs nothing from the host but nix.
  scripts.msks-build-guest = {
    description = "Build the microvm guest assets (kernel, initrd, ext4 rootfs) into the guest state dir (.devenv/state/guest; GUEST_DIR relocates it; `msks-build-guest fedora` builds the Fedora 44 guest into .devenv/state/guest-fedora (#651); `msks-build-guest nixos` builds the NixOS guest into .devenv/state/guest-nixos; the arch-suffixed flavors #637 pin the guest's arch — the bare names follow the building host)";
    exec = ''exec bash "$DEVENV_ROOT/scripts/build-guest.sh" "$@"'';
  };

  # The dev-mode daemon by hand (#231): `msks-dev` runs the same
  # script the msksd process above execs, in a kept-open terminal;
  # Ctrl-C stops it. See the block comment at `processes = {` above.
  scripts.msks-dev = {
    description = "Run the deployment-host dev daemon in the foreground (msksd through the msks-caps wrapper; Ctrl-C stops)";
    exec = ''exec bash "$DEVENV_ROOT/scripts/dev-daemon.sh"'';
  };

  # The docs site, served locally (#591): builds what the Deploy
  # Docs workflow would publish (strict, renderings included) and
  # serves it on the loopback; DOCS_SERVE_PORT relocates the port.
  scripts.msks-docs = {
    description = "Build and serve the docs site locally (strict build, then http://127.0.0.1:8923; Ctrl-C stops)";
    exec = ''exec bash "$DEVENV_ROOT/scripts/serve-docs.sh" "$@"'';
  };

  scripts.msks-demo-vm = {
    description = "Boot one microvm from the built guest assets (serial console on this terminal)";
    exec = ''exec bash "$DEVENV_ROOT/scripts/demo-vm.sh" "$@"'';
  };

  # The interactive-egress consent fuzz harness (#286), ported
  # from klangk's smoketest (#2392): boots a workspace with an
  # allow-list + interactive egress, registers a decider on the
  # events websocket, and drives N fuzzed verdict rounds with a
  # deterministic expectation model. Human-run and long: it needs
  # root, KVM, the built guest assets, and several minutes (the
  # 5m-duration lifecycle phase alone is ~12 min; --no-lifecycle
  # skips it). Python, not bash: exec resolves the venv's own
  # interpreter, so the msks imports and web deps come with it.
  scripts.msks-fuzz-egress = {
    description = "Run the interactive-egress consent fuzz harness against a real daemon (#286; root + built guest assets; --url/--token/--cafile attaches to a running one)";
    exec = ''exec python "$DEVENV_ROOT/scripts/fuzz-egress.py" "$@"'';
  };

  # The workspace image archive, alone (#141): the bare-host dev
  # daemon's default image. Same derivation tree as msks-build-guest
  # (pinned nixpkgs, guest-debian/nixos expressions, the Rust
  # console-helper baked into the workspace image), but built as
  # ONE artifact and landed as a symlink the daemon imports on its
  # first boot — no kernel/rootfs copies, no guest asset dir.
  scripts.msks-build-guest-archive = {
    description = "Build the workspace image archive into the bare-host daemon state (.devenv/state/msksd/default-image; MSKSD_STATE_DIR relocates it)";
    exec = ''
      # devenv's script wrapper adds no errexit — a failed build below
      # must not print success and exit 0.
      set -euo pipefail
      root="$DEVENV_ROOT"
      state="''${MSKSD_STATE_DIR:-$root/.devenv/state/msksd}"
      # Anchor a relative value below the repo root; the DAEMON
      # resolves a relative MSKSD_STATE_DIR against its own CWD
      # (settings.py) — an absolute path moves both identically
      # (README says the same).
      case "$state" in
      /*) ;;
      *) state="$root/$state" ;;
      esac
      mkdir -p "$state"
      echo "msks: building the workspace image archive into $state (idempotent — unchanged inputs are a cached no-op)"
      # outputs.guest-image-debian is the definition (#537): the
      # same derivation devenv.nix's outputs block builds, against
      # the devenv.lock-pinned nixpkgs. devenv build prints the
      # store paths as JSON on stdout (progress stays on stderr);
      # the venv python picks the one path out.
      out=$(
        cd "$root" && devenv build outputs.guest-image-debian \
          | python -c 'import json,sys; print(json.load(sys.stdin)["outputs.guest-image-debian"])'
      )
      ln -sfn "$out" "$state/default-image"
      echo "msks: image archive at $out (linked as $state/default-image)"
    '';
  };

  # The bare-host daemon's state convergence (#141): the idempotent
  # half a keyed task cannot own — a deleted symlink or token file
  # with unchanged sources would make a cached archive build skip
  # (the #140 manifest lesson), so this ALWAYS runs and heals the
  # residue: the archive build above re-lands the image pointer every
  # time, and the token block below mints only when missing.
  scripts.msks-dev-ready = {
    description = "Converge the bare-host dev daemon state (the daemon state dir's token + image pointer; .devenv/state/msksd by default, MSKSD_STATE_DIR relocates it)";
    exec = ''
      # devenv's script wrapper adds no errexit — a failed archive
      # build must not mint a token and print success.
      set -euo pipefail
      root="$DEVENV_ROOT"
      state="''${MSKSD_STATE_DIR:-$root/.devenv/state/msksd}"
      # See msks-build-guest-archive's case block.
      case "$state" in
      /*) ;;
      *) state="$root/$state" ;;
      esac
      mkdir -p "$state"
      MSKSD_STATE_DIR="$state" msks-build-guest-archive
      if [ ! -s "$state/bootstrap-token" ]; then
        # 256 bits of urandom, hex — the same shape the dev
        # daemon's own seeding uses. Stable across restarts — the daemon inserts
        # it into its catalog once and keeps it valid. temp+rename:
        # a concurrent daemon start must never `cat` a half-written
        # token (the daemon would insert the truncated value as a
        # valid row, and every later login 401s). The flock closes
        # the two-writer window: a manual `msks-dev-ready` racing
        # the daemon's own start cannot mint two tokens where the
        # file keeps one and the daemon booted with the other (a
        # 401 until restart, otherwise).
        (
          flock 9
          [ -s "$state/bootstrap-token" ] && exit 0
          tok=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')
          printf '%s' "$tok" >"$state/.bootstrap-token.tmp"
          chmod 600 "$state/.bootstrap-token.tmp"
          mv "$state/.bootstrap-token.tmp" "$state/bootstrap-token"
          echo "msks: minted $state/bootstrap-token"
        ) 9>"$state/.lock"
      fi
      echo "msks: dev state ready at $state (bootstrap-token + default-image -> $(readlink "$state/default-image"))"
    '';
  };

  # CI-identical full suite: -n auto is how CI runs it — never optional
  # (sysmon branch coverage under-counts in a single-process run; klangk
  # AGENTS.md has the full story). addopts in pyproject.toml carry the
  # coverage flags; the conftest pins COVERAGE_CORE=sysmon. The
  # real_guest tests are deselected (#1250): CI's unit job carries no
  # built guest assets and never runs them, so the deselection is what
  # makes a dev host with the assets built match CI (there they are
  # the slowest tests in the run, under xdist against the smoke lanes'
  # serial design). The smoke workflows and guest-assets.yml run them
  # by path. A later -m wins, so `unit-tests -m real_guest` collects
  # the lane; that run keeps addopts' coverage gate (fail_under 100
  # fails a 40-test run) and runs the boots under xdist. The lane's
  # own command is the smoke lane's path with --no-cov, after
  # msks-build-guest: `pytest src/msks/tests/test_smoke/core --no-cov`.
  # A path under test_smoke given to unit-tests collects nothing.
  scripts.unit-tests.exec = ''
    cd $DEVENV_ROOT
    exec python -m pytest src/msks/tests -v -n auto -m "not real_guest" "$@"
  '';

  # Scoped run: re-run only tests whose coverage touches changed source
  # lines (pytest-testmon). Inert on CI — CI runs the full suite via
  # `test`; this is the local tight-loop accelerator. First run on a
  # clean tree baselines the line->test map into .testmondata at the
  # repo root (pytest rootdir = repo root; gitignored); delete it after
  # a large refactor to re-baseline.
  #
  # COVERAGE_CORE=ctrace: testmon maps lines->tests via dynamic
  # contexts (switch_context per test), which the sysmon core does not
  # support — coverage>=7.15 warns and the mapping is degraded. The C
  # tracer supports contexts, so scoped runs pin it explicitly (the
  # conftest's setdefault does not override a preset env var). The
  # gated `test` run stays on sysmon per conftest.py. The real_guest
  # deselection is unit-tests' (#1250): a real boot is no tight-loop
  # test.
  scripts.testmon.exec = ''
    cd $DEVENV_ROOT
    exec env COVERAGE_CORE=ctrace python -m pytest src/msks/tests -v -n auto --no-cov --testmon -m "not real_guest" "$@"
  '';

  # --- Pre-commit hooks ---
  git-hooks.hooks = {
    # Python: ruff lint + format
    ruff-lint = {
      enable = true;
      name = "ruff check";
      entry = "${pkgs.ruff}/bin/ruff check --fix";
      files = "\\.py$";
      language = "system";
      pass_filenames = true;
    };
    ruff-format = {
      enable = true;
      name = "ruff format";
      entry = "${pkgs.ruff}/bin/ruff format";
      files = "\\.py$";
      language = "system";
      pass_filenames = true;
    };
    # Complexity gate: rank A everywhere. pass_filenames = false — the
    # hook grades the full tree via scripts/xenon-gate.sh (a staged
    # subset's average can exceed 5 while the whole tree passes);
    # `files` stays as the run trigger.
    xenon = {
      enable = true;
      name = "xenon";
      entry = "scripts/xenon-gate.sh";
      files = "^src/msks/msks/.*\\.py$|^scripts/.*\\.py$";
      language = "system";
      pass_filenames = false;
    };
    # Lines gate (#863): no module under the shipped package past
    # the ceiling scripts/lines-gate.sh carries (2000 today; it only
    # goes down). Over-ceiling files live on the shrinking
    # scripts/lines-exemptions.txt list, which also triggers the
    # hook — a list edit is exactly when the gate should re-run.
    # Whole-tree like xenon above (a staged subset's pass is not
    # the tree's pass); `files` stays as the run trigger.
    lines-gate = {
      enable = true;
      name = "lines-gate";
      entry = "bash scripts/lines-gate.sh";
      files = "^src/msks/msks/.*\\.py$|^scripts/lines-exemptions\\.txt$";
      language = "system";
      pass_filenames = false;
    };
    # Token-clone gate: no exact clone of >= 70 tokens in the backend.
    # pass_filenames = false — cross-file clones only show when the whole
    # tree is scanned (a staged subset can hide them); `files` stays as the
    # run trigger.
    jscpd = {
      enable = true;
      name = "jscpd";
      entry = "scripts/jscpd-gate.sh";
      files = "^src/msks/msks/.*\\.py$";
      language = "system";
      pass_filenames = false;
    };
    # Deferred-imports gate (#72, klangk's AST checker): imports live
    # at module scope. Plain top-level, ``if TYPE_CHECKING:`` blocks,
    # and module-scope ``try/except ImportError`` guards are exempt;
    # ``# allow-deferred-import`` suppresses an individual import (on
    # the line or the comment line above). Staged files are mapped to
    # their package roots, so the hook scans whole packages. The
    # interpreter is the pinned python from `languages.python` by
    # store path, NOT a bare `python3`: pre-commit prepends its own
    # interpreter's bin to hook PATHs (the system 3.13 here), which
    # cannot parse the project's PEP 758 ``except X, Y:`` syntax —
    # under a bare `python3` the checker silently skipped the whole
    # backend and passed vacuously (found via the review of #84).
    # require_serial: one invocation with all files — pass_filenames
    # maps them to package roots, and chunked invocations would
    # rescan (and re-print) the same packages once per chunk.
    deferred-imports = {
      enable = true;
      name = "deferred-imports";
      entry = "${config.languages.python.package}/bin/python scripts/check_deferred_imports.py";
      files = "\\.py$";
      language = "system";
      pass_filenames = true;
      require_serial = true;
    };
    # Import-cycle gate (#387): the module-level walk lives in
    # scripts/check_import_cycles.py, shared with the suite's
    # layering test (which adds the package-edge whitelist).
    # Whole-tree check, so pass_filenames = false; `files` is the
    # run trigger, matching the xenon idiom above.
    import-cycles = {
      enable = true;
      name = "import-cycles";
      entry = "${config.languages.python.package}/bin/python scripts/check_import_cycles.py";
      files = "^src/msks/msks/.*\\.py$|^scripts/.*\\.py$";
      language = "system";
      pass_filenames = false;
    };
    # Import-graph gates (AGENTS.md, "Import-graph gates"): six
    # invariants over the same walk, each driven by the checked-in
    # import-graph.toml — the package DAG with a shrinking exemption
    # list, the layer rank map, exact per-pair import counts, the
    # fan-in ceiling, entry-point reachability, and the re-export
    # facade list. Whole-tree check like import-cycles: it triggers
    # on the tree, the walker scripts, or the config file.
    import-graph = {
      enable = true;
      name = "import-graph";
      entry = "${config.languages.python.package}/bin/python scripts/check_import_graph.py";
      files = "^src/msks/msks/.*\\.py$|^scripts/.*\\.py$|^import-graph\\.toml$";
      language = "system";
      pass_filenames = false;
    };
    # Test-assertion gate (#1219): every test under src/msks/tests
    # carries an assertion signal — its own assert, a helper that
    # asserts, a poll that raises on timeout, or a helper that
    # raises on a failed condition — graded by
    # scripts/check_test_assertions.py. Whole-tree check like
    # import-cycles: the resolver needs every module's imports, so
    # a staged subset cannot be graded alone; it triggers on the
    # suite, the shipped package the resolver reads, and the script.
    # `# no-assert: <reason>` on the def line exempts a test by
    # design; a stale marker fails.
    test-assertions = {
      enable = true;
      name = "test-assertions";
      entry = "${config.languages.python.package}/bin/python scripts/check_test_assertions.py";
      files = "^src/msks/.*\\.py$|^scripts/check_test_assertions\\.py$";
      language = "system";
      pass_filenames = false;
    };
    # Type-check gate (#1373): Astral's ty over the whole tree against
    # scripts/ty-baseline.json. New diagnostics fail the commit, and a
    # baseline entry whose diagnostic was fixed fails it too — the
    # baseline only shrinks, and growth is a deliberate same-commit
    # baseline diff, the same contract as the import-graph coupling
    # snapshots. Whole-tree like import-cycles: ty's inference crosses
    # modules, so a staged subset's pass is not the tree's pass. The
    # pinned interpreter runs the checker (pre-commit prepends its own
    # interpreter's bin to the hook PATH, which cannot parse the
    # project's PEP 758 syntax), and the ty binary arrives as a store
    # path the way ruff's does, so the hook holds from any shell; the
    # checker still normalizes the environment itself (PYTHONPATH
    # must be set-but-empty — see its docstring).
    ty = {
      enable = true;
      name = "ty";
      entry = "${config.languages.python.package}/bin/python scripts/check_ty_baseline.py --ty ${pkgs.ty}/bin/ty";
      files = "^src/msks/.*\\.py$|^scripts/.*\\.py$|^pyproject\\.toml$|^scripts/ty-baseline\\.json$|^scripts/check_ty_baseline\\.py$";
      language = "system";
      pass_filenames = false;
    };
    # Shell (#72, klangk settings): format + static analysis + the
    # shebang guard on executable text files.
    shfmt.enable = true;
    shfmt.settings.indent = 2;
    check-executables-have-shebangs.enable = true;
    shellcheck.enable = true;
    # Markdown lint (#72, klangk rules). Division of labor with the
    # prettier hook: prettier owns formatting, markdownlint stays a
    # lint-only gate (no --fix) over rules prettier either enforces
    # itself (blank lines around headings/lists, single blank runs,
    # final newline) or never touches (code-fence languages, heading
    # text, duplicate siblings). The three disabled rules are the
    # prettier-owned ones — MD013 line length (prettier preserves
    # prose wrapping and pads table rows past 80), MD034 bare URLs
    # (prettier wraps them in <>), MD060 table-pipe alignment
    # (prettier realigns pipes) — so a prettier-formatted file always
    # passes markdownlint and the two hooks cannot ping-pong. Keep
    # new rules inside that invariant. Passed inline as JSON config;
    # this git-hooks pin takes a structured settings attrset, so no
    # generated .markdownlint.yaml is needed.
    markdownlint.enable = true;
    markdownlint.settings.configuration = {
      MD013 = false;
      MD024.siblings_only = true;
      MD034 = false;
      MD060 = false;
    };
    # GitHub Actions workflows (#72). One narrow ignore rides the
    # args (#1400): GitHub's concurrency groups gained a `queue`
    # property (2026-05-07, pending runs wait in line past the
    # default single replacement), and actionlint 1.7.12, the
    # newest release, rejects the key as unknown
    # (rhysd/actionlint#657). The pattern suppresses only that
    # schema complaint; drop the args when a release carries the
    # key.
    actionlint = {
      enable = true;
      args = [
        "-ignore"
        ''unexpected key "queue" for "concurrency" section''
      ];
    };
    # Secrets (#72): trufflehog over the staged file contents. The
    # pin's stock hook runs `git --since-commit HEAD`, which scans
    # commits strictly newer than HEAD — the empty set at commit time
    # and on any clean checkout, so it can never fail (verified with a
    # canary commit this branch carried briefly). This entry scans the
    # files pre-commit passes — staged files at commit time, all
    # tracked files under --all-files (what CI runs). Only credentials
    # that verify live fail the commit (--results=verified --fail),
    # so key-shaped test fixtures stay green and offline runs degrade
    # to a pass (verification errors land in `unknown`).
    trufflehog = {
      enable = true;
      name = "trufflehog";
      entry = "${pkgs.trufflehog}/bin/trufflehog filesystem --fail --results=verified";
      language = "system";
      pass_filenames = true;
    };
    # Nix (#72, klangk width).
    nixfmt.enable = true;
    nixfmt.settings.width = 80;
    # TOML (#72): every staged TOML file must parse.
    check-toml.enable = true;
    # YAML (#72, klangk rules): relaxed preset, lines up to 200
    # columns. Warnings stay non-fatal (strict = false) — klangk's
    # generated-config hook ran plain yamllint, failing on errors
    # only; this pin's structured settings replace that file.
    yamllint.enable = true;
    yamllint.settings = {
      configuration = ''
        extends: relaxed
        rules:
          line-length:
            max: 200
      '';
      strict = false;
    };
    # JS/TS/JSON/YAML/Markdown formatting (#72, klangk settings):
    # rewrite in place. Unknown file types (.py, .nix, .sh, .lock)
    # are skipped (--ignore-unknown is this pin's default); the
    # excludes keep lock files out of the file set regardless. Hook
    # ids sort lexicographically in the generated manifest, so this
    # runs after markdownlint/nixfmt but before the ruff hooks — the
    # one-run rewrite dance is harmless either way, because prettier
    # (--ignore-unknown) and ruff touch disjoint file sets. A run
    # that rewrites fails once with "files were modified"; the
    # re-staged run validates the final bytes (see the markdownlint
    # comment for why those bytes always pass).
    prettier = {
      enable = true;
      settings.write = true;
      excludes = [ "\\.lock$" ];
    };
  };

  # Generated (not committed) formatter configs (#72, klangk
  # pattern): enterShell writes .prettierignore so hand-run prettier
  # invocations skip the same trees the hook excludes. The lint
  # configs that klangk generated here (.markdownlint.yaml,
  # .yamllint.yml) are expressed natively in git-hooks settings with
  # this (newer) pin — no files needed.
  enterShell = ''
    cat > "$DEVENV_ROOT/.prettierignore" <<'PRETTIER'
    # Lock files are machine-managed (devenv/uv regenerate them);
    # prettier's --ignore-unknown also skips them, this keeps direct
    # prettier runs quiet too.
    *.lock
    .devenv/
    PRETTIER
    # The client presets (#231): resolved here, per shell entry,
    # from the DEV DAEMON's state dir — ".devenv/state/msksd" by
    # default; MSKSD_STATE_DIR relocates it (the same documented var
    # the daemon script, msks-dev-ready, and the image builder
    # honor). Per-shell resolution, not env.*: the
    # token rotates, the CA materializes after the daemon's first
    # boot. A file that does not exist yet leaves its variable
    # untouched, so a value exported before entering the shell
    # survives; otherwise the preset wins (unset it inside the
    # shell to override).
    state="''${MSKSD_STATE_DIR:-$DEVENV_ROOT/.devenv/state/msksd}"
    # A relative override resolves below the repo root — the
    # exported MSKSC_CAFILE must be absolute, or the client would
    # resolve it against its own CWD.
    case "$state" in
    /*) ;;
    *) state="$DEVENV_ROOT/$state" ;;
    esac
    if [ -s "$state/bootstrap-token" ]; then
      export MSKSC_TOKEN="$(cat "$state/bootstrap-token")"
    fi
    if [ -s "$state/port" ]; then
      export MSKSC_URL="https://127.0.0.1:$(cat "$state/port")"
    fi
    if [ -s "$state/msks-ca.pem" ]; then
      export MSKSC_CAFILE="$state/msks-ca.pem"
    fi
    # Per-checkout client state (#251): the client's host-key cache
    # and the host-key caches default to the user's XDG roots, which
    # every checkout shares — a stale entry one tree wrote, another
    # tree reads (the #251 failure shape: an unstamped known_hosts
    # from an older tree refuses a newer tree's ssh). The variable
    # names the msks root itself; the client creates what it needs
    # below it. Unlike the daemon-material presets above (the
    # preset wins), this is a directory with nothing to wait for,
    # so a non-empty value exported before entering the shell
    # survives (an empty one counts as unset, the same rule the
    # client applies) and the per-worktree default fills the rest.
    : "''${MSKSC_CACHE_DIR:=$DEVENV_ROOT/.devenv/state/msksc/cache}"
    export MSKSC_CACHE_DIR
    # The dev shell's operator identity (#486): the client requires
    # identity_file / MSKSC_IDENTITY_FILE and generates nothing, so
    # a checkout that runs the client (the smokes, msks-dev) needs
    # a key named once. The shell plays the operator the way a
    # person would — one ssh-keygen run, kept in the worktree's
    # state beside the cache and data roots — so every later shell
    # reuses the same key and the workspaces it created stay
    # reachable. A checkout upgrading from the pre-#486 client
    # adopts the key it minted under its data root instead of
    # growing a second one. Like the state roots, a non-empty value
    # exported before entering the shell survives.
    dev_identity="$DEVENV_ROOT/.devenv/state/msksc/identity"
    legacy_identity="$DEVENV_ROOT/.devenv/state/msksc/data/identity"
    if [ ! -s "$dev_identity" ] && [ -s "$legacy_identity" ]; then
      dev_identity="$legacy_identity"
    fi
    if [ ! -s "$dev_identity" ] && command -v ssh-keygen >/dev/null 2>&1; then
      # Publish atomically: keygen writes to a private temp
      # sibling, the rename lands whole — two shells racing the
      # first entry both export a complete key (the loser's rename
      # is a no-op over the winner's), and no half-written key ever
      # passes the -s gate. The temp is per-process, so a crashed
      # keygen's debris never blocks a later one.
      dev_dir="$(dirname "$dev_identity")"
      mkdir -p "$dev_dir"
      dev_temp="$dev_dir/.identity.$$"
      # A recycled PID would meet a crashed entry's debris here and
      # keygen would prompt to overwrite it (invisible, tty-reading):
      # clear the names first.
      rm -f "$dev_temp" "$dev_temp.pub"
      if ssh-keygen -q -t ed25519 -N "" -f "$dev_temp" >/dev/null 2>&1; then
        mv -n "$dev_temp" "$dev_identity"
        rm -f "$dev_temp" "$dev_temp.pub"
      fi
    fi
    if [ -s "$dev_identity" ]; then
      : "''${MSKSC_IDENTITY_FILE:=$dev_identity}"
      export MSKSC_IDENTITY_FILE
    fi
    # The daemon's config directory (#262): the dev daemon script
    # exports this itself and seeds <repo>/msksd.yaml as the commented
    # template (#1227: the daemon never writes one), but a hand-run
    # bare `msksd` from a devenv shell resolves the same
    # <repo>/msksd.yaml. A non-empty value exported before entering
    # the shell survives; the file is gitignored, so local edits stay
    # personal.
    : "''${MSKSD_CONFIG_DIR:=$DEVENV_ROOT}"
    export MSKSD_CONFIG_DIR
    # Tidy the state tree (#156): every `devenv shell --` /
    # `devenv tasks run` invocation writes a one-shot wrapper
    # (shell-<hash>.sh, ~150KB) at the top of .devenv/ and leaves it
    # there. The wrapper execs away within milliseconds, so only the
    # just-written current one is ever young — anything past an hour
    # is stale by any measure and goes.
    find "$DEVENV_ROOT/.devenv" -maxdepth 1 -name 'shell-*.sh' -mmin +60 \
      -delete 2>/dev/null || true
  '';
}
