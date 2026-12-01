# The host-mount concern of the module (#1292, split from
# nix/module.nix): the virtiofsd pair every attached host share
# runs and the setuid wrapper the daemon execs it through —
# services.msksd.virtiofsd, security.wrappers.msks-virtiofsd-as,
# and the bounding-set capabilities the helper needs.
#
# From the retired nix/appliance-config.nix, carried verbatim:
#
#   - the host-mount pair (#1254): virtiofsd from
#     services.msksd.virtiofsd, the host's package by default
#     (#1260), and virtiofsd_as pointing at the setuid wrapper the
#     module installs through security.wrappers
#     — the two keys a share's start resolves, and the unit's PATH
#     carries neither.
#
# This file is a function of the shared bindings the facade
# (nix/module.nix) passes: cfg, the services.msksd option view, and
# lib, pkgs, config. It returns the module (options and config
# colocated) and the bindings other halves read: virtiofsdBin and
# virtiofsdAsWrapper feed the generated settings file's two keys
# (settings.nix), helperCaps widens the unit's bounding set
# (unit.nix).
{
  cfg,
  lib,
  pkgs,
  config,
}:

let
  # The owner-exec helper (#1087, #1080 phase 2a), built from the
  # in-repo source against a musl static stdenv (a setuid binary
  # ships best with no interpreter and no libraries at exec), the
  # services.msksd.virtiofsd package pinned as the exec target
  # (#1260). Its passthru names the same binary, so this one
  # derivation is the single source both mount keys read: the
  # generated file's virtiofsd takes the passthru, and
  # security.wrappers.msks-virtiofsd-as below installs this
  # derivation's own binary as the virtiofsd_as key's target.
  virtiofsdAs = pkgs.pkgsStatic.callPackage ../virtiofsd-as.nix {
    virtiofsd = cfg.virtiofsd;
  };

  # The share daemon's two keys (#1254). virtiofsd is the binary
  # the helper derivation names (#1260, services.msksd.virtiofsd,
  # the host's package by default): the daemon compares the
  # helper's target with its own resolved binary at every
  # cross-owner start and refuses a pair that differs, and one
  # derivation behind both keys keeps the pair coherent on any
  # pin. virtiofsd_as is the path security.wrappers installs the
  # wrapper at (security.wrapperDir, /run/wrappers/bin by
  # default). Both carry a slash, so the daemon uses each exactly
  # as named: the unit's PATH has neither the store's bin
  # directory nor the wrapper directory, and a bare name in
  # either key fails a share's start.
  virtiofsdBin = virtiofsdAs.passthru.virtiofsdBin;
  virtiofsdAsWrapper = "${config.security.wrapperDir}/msks-virtiofsd-as";

  # The bounding set's extra three (#1254). The owner-exec helper
  # runs setuid-root, and a setuid-root exec hands the child the
  # exec'ing process's bounding set and nothing above it. The
  # helper needs CAP_SETGID to clear the supplementary groups,
  # CAP_SETPCAP to drop its own bounding set, and CAP_SETUID to
  # become the workspace's owner before it execs virtiofsd — with
  # the bounding set pinned to the ambient pair, the helper's
  # first call fails and every cross-owner share exits at start.
  # Bounding, never ambient: the daemon's own capabilities stay the
  # ambient list, and a non-setuid exec (every other tool the
  # daemon runs) inherits the ambient set alone, so the wider
  # bounding set reaches a child only through a setuid-root binary
  # — and the helper is the only one the daemon execs. That is why
  # NoNewPrivileges= must stay unset on the unit: a no-new-privileges
  # exec ignores the setuid bit, and the helper lane dies at start.
  # The helper drops the three, and its whole bounding set, before
  # virtiofsd runs. Only a socket host carries them: the TCP surface
  # maps every workspace to the daemon's own uid, so a share owned
  # by another account exists only over the socket.
  helperCaps = lib.optionals cfg.socket.enable [
    "CAP_SETGID"
    "CAP_SETPCAP"
    "CAP_SETUID"
  ];
in
{
  module = {
    options.services.msksd.virtiofsd = lib.mkOption {
      type = lib.types.package;
      default = pkgs.virtiofsd;
      description = ''
        The virtiofsd each attached host share runs, the package
        behind both mount keys (#1260): the generated msksd.yaml's
        virtiofsd names its bin/virtiofsd, and the setuid helper
        the module installs through
        security.wrappers.msks-virtiofsd-as compiles the same path
        in as the exec target, so the daemon's cross-owner start —
        which compares the helper's target with its own resolved
        binary — always finds a coherent pair. Pin a package other
        than the host's when the host's virtiofsd sits below the
        mounts' 1.13.0 floor: both keys move in the same switch,
        while the MSKSD_VIRTIOFSD environment variable reaches only
        the shares the daemon runs as itself and leaves the
        helper's compiled target behind.
      '';
    };

    config = lib.mkIf cfg.enable {
      assertions = [
        {
          assertion = cfg.socket.enable -> config.security.enableWrappers;
          message = "services.msksd.socket.enable needs security.enableWrappers — the msks-virtiofsd-as wrapper the generated virtiofsd_as points at is never installed, and a share owned by another account cannot start.";
        }
      ];

      # The owner-exec helper's wrapper (#1087, #1080 phase 2a):
      # setuid-root, executable by the daemon's group alone — the
      # privilege boundary the daemon execs a share's virtiofsd
      # through as the workspace's owner uid (the daemon-side wiring
      # is #1088). Built from the in-repo source, so no generation
      # ships a helper that drifted from the source. The generated
      # file's virtiofsd_as names the wrapper's install path
      # (#1254): a path with a slash, so the unit needs no PATH
      # entry for it.
      security.wrappers.msks-virtiofsd-as = {
        source = "${virtiofsdAs}/bin/virtiofsd-as";
        owner = "root";
        group = "msksd";
        setuid = true;
        # Additive, never `u=`: the wrapper service composes one
        # chmod string — `u+s,g-s,<permissions>` — and a `u=` clause
        # clears the setuid bit the `u+s` before it just set, so the
        # wrapper lands 0750 and every cross-owner share fails at
        # the helper's euid check. `u+rwx,g+rx` lands exactly 4750,
        # the shape the helper's refusal message documents.
        permissions = "u+rwx,g+rx";
      };
    };
  };

  inherit virtiofsdBin virtiofsdAsWrapper helperCaps;
}
