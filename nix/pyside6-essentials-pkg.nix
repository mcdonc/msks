# The GUI's Qt binding (#1325): the exact PySide6-Essentials
# wheels uv.lock pins (hash and all), fetched directly, one per
# supported arch — the pattern nix/litellm-pkg.nix set. The
# wheel installs the `PySide6` import package (Essentials, not
# the umbrella: QtCore/QtGui/QtWidgets, the modules the GUI
# imports, without the addons/webengine/pdf the umbrella adds),
# bundles its own Qt libraries, and requires one dependency:
# shiboken6, the same-pair wheel nix/shiboken6-pkg.nix builds.
#
# The wheels bundle Qt but link the platform's system sonames —
# libGL, the xcb family, wayland, glib, fontconfig, the rest.
# The buildInputs list below is devenv.nix's gui-libs set
# (#927), the sonames that set's LD_LIBRARY_PATH carries for
# the venv wheels: every soname the .so files name gets a store
# path here too, baked into each file's rpath by
# autoPatchelfHook instead of an environment variable — a
# plain NixOS host (no nix-ld, no FHS compat) imports QtCore
# unaided, and every xcb soname the platform plugin links
# resolves at build time. The offscreen platform is the one
# the build's import check exercises; the dev shell's posture
# is the same.
#
# The strip this replaces (#1023) held the GUI out of the
# daemon's closure on the premise that the pinned nixpkgs
# carried no binding; the pin now carries pyside6 6.12.0, but
# the wheel pair stays the composition: the exact pins uv.lock
# vets, no Qt source build, no name mapping against the wheel's
# `pyside6-essentials` requirement.
#
# Bump workflow: swap the two src wheels' url/hash for the pair
# a uv.lock bump pins (nix prints the real hash on mismatch),
# keep shiboken6's version equal (PySide6 requires the same
# minor), and re-run the devenv gui-libs verification the
# pyproject ceiling's comment describes — a Qt minor can add or
# move sonames and plugin paths.
{
  lib,
  autoPatchelfHook,
  buildPythonPackage,
  fetchurl,
  shiboken6,
  stdenv,

  # The system sonames the wheels link: devenv.nix's gui-libs
  # set, spelled package by package (getLib picks each
  # package's library output — bare string coercion takes the
  # first output, which for glib and fontconfig is bin). libkrb5
  # serves libQt6Network's GSSAPI link (zstd comes from the
  # flake wiring, not the scope: the python package set carries
  # its own `zstd` bindings that shadow the C library), and
  # libSM/libICE serve the aarch64 wheel's XcbQpa, which links
  # the X session libraries beside libx11 (the x86_64 wheel
  # links neither — the CI arm build is what named them).
  dbus,
  expat,
  fontconfig,
  freetype,
  libdrm,
  libgcc,
  libICE,
  libkrb5,
  libGL,
  libSM,
  libxcb,
  libxcb-cursor,
  libxcb-image,
  libxcb-keysyms,
  libxcb-render-util,
  libxcb-util,
  libxcb-wm,
  libx11,
  libxext,
  libxfixes,
  libxkbcommon,
  libxrandr,
  wayland,
  glib,
  zlib,
  zstd,
}:

buildPythonPackage {
  pname = "PySide6-Essentials";
  version = "6.12.0";
  format = "wheel";

  # The exact wheels uv.lock pins per architecture (hash and
  # all) — x86_64 and aarch64, the two systems the flake keys
  # over (#1273); every other arch lands in the throw below.
  src =
    if stdenv.hostPlatform.isx86_64 then
      fetchurl {
        url = "https://files.pythonhosted.org/packages/7b/3c/7597d8dcb36aa8315427635ec6ec9d850ffbad4ce78b9118ac854889f2d3/pyside6_essentials-6.12.0-cp310-abi3-manylinux_2_34_x86_64.whl";
        hash = "sha256-FvS15B2vSSNa4EhFgkPanv5fPYBA+cxapFTOaYk9O9k=";
      }
    else if stdenv.hostPlatform.isAarch64 then
      fetchurl {
        url = "https://files.pythonhosted.org/packages/5e/4e/f4fd4c016719be832ec49d3c87940459e87fd666179a0a199a3998d07916/pyside6_essentials-6.12.0-cp310-abi3-manylinux_2_39_aarch64.whl";
        hash = "sha256-CMWEEGP8Hfabf6HuQF9TnmZXaoP8SABL4+LF41zL+mk=";
      }
    else
      throw "PySide6-Essentials: uv.lock pins no wheel for ${stdenv.hostPlatform.system} — the pin carries x86_64 and aarch64 alone";

  nativeBuildInputs = [ autoPatchelfHook ];

  # The wheel bundles Qt under PySide6/Qt/lib, and the qml/
  # plugin trees reference those bundled sonames from their own
  # directories; the extension modules reference shiboken6's
  # library from its own package. Give the patcher both dirs as
  # search paths, so every file that needs one of those
  # sonames gets an rpath entry for the store path that
  # carries it.
  postInstall = ''
    addAutoPatchelfSearchPath "$out"/lib/python*/site-packages/PySide6/Qt/lib
    addAutoPatchelfSearchPath "${shiboken6}"/lib/python*/site-packages
  '';

  # Sonames the closure deliberately does not resolve: each
  # belongs to a Qt plugin the GUI never loads, so its file
  # stays in the wheel unpatched and Qt skips the plugin at
  # runtime. The GUI holds no QtSql connection (its SQL is
  # python's own), prints nothing (cups), and runs the xcb,
  # wayland, or offscreen platform (never eglfs). The gtk3
  # theme plugin fails to load and Qt falls back to its own
  # theme, which the GUI's own style engine dresses anyway
  # (#937). The QML module plugins are reachable only through
  # QML imports, and a QtWidgets application makes none.
  autoPatchelfIgnoreMissingDeps = [
    "libmysqlclient.so.*"
    "libpq.so.*"
    "libodbc.so.*"
    "libclntsh.so.*"
    "libfbclient.so.*"
    "libmimerapi.so"
    "libgtk-3.so.*"
    "libgdk-3.so.*"
    "libgdk_pixbuf-2.0.so.*"
    "libpango-1.0.so.*"
    "libpangocairo-1.0.so.*"
    "libcairo.so.*"
    "libcairo-gobject.so.*"
    "libatk-1.0.so.*"
    "libharfbuzz.so.*"
    "libcups.so.*"
    "libgbm.so.*"
    "libQt6EglFsKmsGbmSupport.so.*"
    "libQt6VirtualKeyboard*.so.*"
    "libQt63D*.so.*"
    "libQt6Quick3D*.so.*"
    "libQt6Pdf*.so.*"
    "libQt6WebEngine*.so.*"
    "libQt6WebChannel.so.*"
    "libQt6Positioning.so.*"
    "libQt6Multimedia.so.*"
    "libQt6StateMachine*.so.*"
    "libQt6WaylandCompositor*.so.*"
  ];

  # stdenv.cc.cc.lib: libstdc++.so.6, every Qt .so links it —
  # the interpreter's own RUNPATH already decides the version in
  # the process link map (the #937 story, same as the dev
  # shell's). The rest is the gui-libs soname set plus libkrb5;
  # see the header comment.
  buildInputs = map lib.getLib [
    stdenv.cc.cc.lib
    libgcc
    zlib
    zstd
    libGL
    libdrm
    libxkbcommon
    wayland
    glib
    dbus
    libkrb5
    libSM
    libICE
    fontconfig
    freetype
    expat
    libxcb
    libxcb-cursor
    libxcb-wm
    libxcb-util
    libxcb-image
    libxcb-keysyms
    libxcb-render-util
    libx11
    libxext
    libxfixes
    libxrandr
  ];

  propagatedBuildInputs = [ shiboken6 ];

  # QtCore, QtGui, QtWidgets — the modules the GUI imports; the
  # import loads the bundled Qt but touches no display (plugin
  # loading belongs to the application, not the import).
  pythonImportsCheck = [
    "PySide6.QtCore"
    "PySide6.QtGui"
    "PySide6.QtWidgets"
  ];

  meta = {
    description = "The msks GUI's Qt binding, the Essentials wheel set";
    homepage = "https://wiki.qt.io/Qt_for_Python";
    license = lib.licenses.lgpl3Only;
  };
}
