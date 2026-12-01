# The owner-exec helper's build (#1087, part of #1080 phase 2a):
# one C file (virtiofsd-as.c beside this file) compiled to a
# static binary — no interpreter, no libraries at exec, the shape
# a setuid binary should ship in.
#
# Three consumers share this one definition:
#
#   - the NixOS module (nix/module.nix) builds it against the
#     host's package set, pinning virtiofsd's store path as the
#     exec target, into security.wrappers.msks-virtiofsd-as;
#
#   - the release workflow builds the static musl binaries — one
#     per architecture — through the flake's virtiofsd-as-static
#     and virtiofsd-as-aarch64-static attributes, attached to the
#     release with their checksums in SHASUMS;
#
#   - CI compiles the source (lint.yml, plain cc -Werror) so the
#     C cannot rot between releases; the build below carries the
#     same analyzer and warning set, so a flag added in either
#     joins the other (#1176).
{
  lib,
  stdenv,
  virtiofsd ? null,
}:
let
  # The fixed virtiofsd path the helper execs — compile-time, so
  # no caller can point the exec at a binary of its choosing. The
  # consuming platform's virtiofsd when given (the NixOS module);
  # the distro install location otherwise (where Debian's and
  # Fedora's virtiofsd packages put it, and where the setup tools
  # find it). One string feeds the compiled constant and the
  # passthru below, so a consumer reading the passthru names the
  # exact binary the helper embeds.
  virtiofsdBin =
    if virtiofsd == null then
      "/usr/libexec/virtiofsd"
    else
      "${virtiofsd}/bin/virtiofsd";
in
stdenv.mkDerivation {
  pname = "virtiofsd-as";
  version = "1.0.0";

  src = ./virtiofsd-as.c;

  virtiofsdPath = virtiofsdBin;

  # The binary this derivation execs, named for the NixOS
  # module's generated settings (#1260): msksd.yaml's virtiofsd
  # key reads it, so one derivation is the single source both
  # mount keys trace to — the file's virtiofsd through this
  # attribute, virtiofsd_as through the wrapper that installs
  # this derivation's binary.
  passthru.virtiofsdBin = virtiofsdBin;

  dontUnpack = true;

  buildPhase = ''
    runHook preBuild
    # -fanalyzer runs gcc's static analyzer over every path at
    # compile time (#1176); the warning set past -Wall/-Wextra
    # (implicit conversions, shadowing, prototype drift) matches
    # lint.yml's compile check.
    "$CC" -O2 -D_FORTIFY_SOURCE=2 -fstack-protector-strong \
      -Wall -Wextra -Werror -fanalyzer \
      -Wformat=2 -Wconversion -Wsign-conversion -Wshadow \
      -Wstrict-prototypes -Wmissing-prototypes -Wold-style-definition \
      -Wtrampolines -Wjump-misses-init -Wstack-protector -static \
      -DVIRTIOFSD_PATH=\""$virtiofsdPath"\" \
      -o virtiofsd-as "$src"
    runHook postBuild
  '';

  installPhase = ''
    runHook preInstall
    install -Dm755 virtiofsd-as "$out/bin/virtiofsd-as"
    runHook postInstall
  '';

  meta = {
    description = "msks owner-exec helper: exec virtiofsd as a named uid";
    mainProgram = "virtiofsd-as";
    platforms = lib.platforms.linux;
  };
}
