# The service concern of the module (#1292, split from
# nix/module.nix): the daemon's identity and unit — the system
# user and groups, the ExecStart and its privilege contract, and
# the PATH semantics of the two namespaces (the client binaries
# from programs.msks, the daemon the unit runs from
# services.msksd.package, both the flake's pinned build by
# default #1289).
#
# From the retired nix/appliance-config.nix, carried verbatim:
#
#   - the service identity (#101): a dedicated system user, /dev/kvm
#     through the kvm supplementary group, and the ambient
#     capabilities the enabled paths need (egress work keeps
#     CAP_NET_ADMIN, ambient so the tools and the VMM the daemon
#     execs keep them; a privileged port adds CAP_NET_BIND_SERVICE).
#
# This file is a function of the shared bindings the facade
# (nix/module.nix) passes: cfg and pcfg, the two namespace option
# views; lib, pkgs, and the flake's packages output set (the
# pinned build the package options default to); and the cross-half
# values — settingsFile (settings.nix), the uplink resolver trio —
# uplinkResolver, resolveUplink, uplinkEnvFile — and capabilities
# (egress.nix), helperCaps (shares.nix), sharedSocket
# (listener.nix).
{
  cfg,
  pcfg,
  lib,
  pkgs,
  packages,
  settingsFile,
  uplinkResolver,
  resolveUplink,
  uplinkEnvFile,
  capabilities,
  helperCaps,
  sharedSocket,
}:

let
  # The daemon the unit runs (#1289): the flake's pinned build for
  # this host's system — the same derivation the flake's
  # `packages.<system>.msksd` output builds, so the unit, the PATH
  # binaries, and the daemon closure are one closure the host's own
  # nixpkgs never composes. The NFQUEUE binding is vendored ctypes
  # (#542): the wheel needs no compiled dependency, and the module
  # loads the platform's libnetfilter_queue at runtime (the
  # service's environment carries it).
  msksd =
    packages.${pkgs.stdenv.hostPlatform.system}.msksd
      or (throw "msks: no pinned build for system ${pkgs.stdenv.hostPlatform.system} — set services.msksd.package to your own composition");
in
{
  module = {
    options.programs.msks = {
      enable = lib.mkEnableOption "msks, the client, on the host (the client config and the binaries, no daemon)";

      package = lib.mkOption {
        type = lib.types.package;
        default = msksd;
        defaultText = lib.literalExpression "msks.packages.\${system}.msksd";
        description = ''
          The msks package the client comes from. One wheel carries
          every console script (msks, msksd, msks-term-popup, the
          msks-setup-* tools; #793), so this is the daemon's package
          too: the default is the flake's own pinned build (#1289).
          Under services.msksd.enable this defaults to the daemon's
          package, so the PATH binaries and the unit stay one
          derivation. A client-only host pins this option; a daemon
          host that composes its own wheel sets the daemon's package
          option, and this one follows it.
        '';
      };
    };

    options.services.msksd = {
      enable = lib.mkEnableOption "msksd, the msks daemon (workspaces as cloud-hypervisor microvms)";

      package = lib.mkOption {
        type = lib.types.package;
        default = msksd;
        defaultText = lib.literalExpression "msks.packages.\${system}.msksd";
        description = ''
          The msksd package to run. The default is the flake's own
          pinned build — the `packages.<system>.msksd` output, built
          against the nixpkgs revision the msks flake pins — so the
          unit, the PATH binaries, and the daemon closure are one
          derivation, and the host's own nixpkgs carries none of the
          daemon's dependencies. An override is the operator's own
          composition: the module verifies nothing about it, and the
          wheel's dependency floors in `pyproject.toml` are the
          contract it must satisfy. programs.msks.package,
          the client on the host's PATH, defaults to this package.
        '';
      };

      cloudHypervisor = lib.mkOption {
        type = lib.types.package;
        default = pkgs.cloud-hypervisor;
        description = "The cloud-hypervisor the daemon drives for workspace microvms.";
      };

      stateDir = lib.mkOption {
        type = lib.types.str;
        default = "/var/lib/msksd";
        description = ''
          The daemon's state home: the SQLite catalog, TLS keys, the
          workspace volumes and seed disks. Must stay /var/lib/msksd —
          the service unit owns the directory through StateDirectory.
        '';
      };

      environmentFile = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = ''
          A path string (pass /etc/msks/env, not a store path — a
          path value would copy the secret into the store) to an
          EnvironmentFile holding MSKSD_* variables — secrets above
          all: the MSKSD_BOOTSTRAP_TOKEN seeding the first API
          credential — that the file-based config cannot hold.
          Environment overrides the generated settings file, and the
          unit does not start until the file exists — fail-closed for
          a secrets file.
        '';
      };
    };

    config = lib.mkMerge [
      # The client on the host (#801), daemon or none: the binaries
      # on PATH. The client's settings file lives in settings.nix;
      # the services.msksd half below turns this on by default and
      # (listener.nix) feeds the listener in.
      (lib.mkIf pcfg.enable {
        # Enabled means installed (#796): the package's console
        # scripts (msks, msksd, msks-term-popup, the msks-setup-*
        # tools) go on the system PATH for every user — under the
        # daemon, the same derivation the unit execs, so the system
        # closure gains nothing beyond the daemon it already carries.
        # The gate keeps import-alone inert; checks.module pins both
        # branches.
        environment.systemPackages = [ pcfg.package ];
      })

      # The daemon.
      (lib.mkIf cfg.enable {
        # The host of a daemon is a client of it: the client layer
        # turns on by default (an operator's programs.msks.enable =
        # false opts out) and its package is the daemon's, so the
        # PATH binaries and the unit stay one derivation.
        programs.msks.enable = lib.mkDefault true;
        programs.msks.package = lib.mkDefault cfg.package;

        assertions = [
          {
            assertion = cfg.stateDir == "/var/lib/msksd";
            message = "services.msksd.stateDir must be /var/lib/msksd — the unit owns it through StateDirectory.";
          }
        ];

        # The service identity (#101, verbatim from the appliance): a
        # dedicated system user; /dev/kvm arrives through the kvm
        # supplementary group (NixOS's udev rule assigns the node to the
        # group). The socket's shared group (msks by default, #1255;
        # another when socket.group names one) exists while the socket
        # serves (listener.nix creates it) and joins the unit's
        # SupplementaryGroups too — the daemon may only chgrp its
        # socket to a group it belongs to.
        users.groups.msksd = { };
        users.users.msksd = {
          isSystemUser = true;
          group = "msksd";
          home = cfg.stateDir;
          shell = "/run/current-system/sw/bin/nologin";
        };

        # The daemon (#101's privilege contract, verbatim from the
        # appliance): unprivileged user, kvm access through the group,
        # the capabilities of the enabled paths (see `capabilities`),
        # a crash-looping daemon restarting forever is the contract the
        # appliance shipped. The bounding set is wider than the ambient
        # set by the helper's three on a socket host (see `helperCaps`).
        systemd.services.msksd = {
          description = "msksd daemon (workspaces as cloud-hypervisor microvms)";
          documentation = [ "https://github.com/mcdonc/msks" ];
          after = [ "network-online.target" ];
          wants = [ "network-online.target" ];
          wantedBy = [ "multi-user.target" ];
          # The vendored NFQUEUE binding (#542) dlopens the platform's
          # queue library by soname; the store paths carry it into the
          # service (isolated store dirs, nothing shadowed).
          environment.LD_LIBRARY_PATH = lib.mkDefault "${pkgs.libnetfilter_queue}/lib:${pkgs.libnfnetlink}/lib";
          unitConfig.StartLimitIntervalSec = 0;
          serviceConfig = {
            # #801, #1295: the ExecStart names the daemon directly on
            # every branch. Egress on with no egress.uplink resolves
            # the uplink at each start: the ExecStartPre below writes
            # the environment file the unit reads. An operator's name,
            # or egress off, keeps the bare unit — the yaml carries the
            # name in the first case, and there is nothing to NAT
            # behind in the second.
            ExecStart = "${cfg.package}/bin/msksd --config ${settingsFile}";
            ExecStartPre = lib.mkIf resolveUplink "${uplinkResolver} ${uplinkEnvFile}";
            User = "msksd";
            Group = "msksd";
            SupplementaryGroups = lib.concatStringsSep " " (
              [ "kvm" ] ++ lib.optional sharedSocket cfg.socket.group
            );
            AmbientCapabilities = lib.concatStringsSep " " capabilities;
            CapabilityBoundingSet = lib.concatStringsSep " " (capabilities ++ helperCaps);
            StateDirectory = "msksd";
            # The socket's home (#799): the unit's runtime directory,
            # /run/msks, owned by the daemon user — the socket binds
            # inside it, and the resolver's environment file lives
            # there while no egress.uplink names the interface
            # (#1295): the pre-start writes it before the daemon reads
            # it, and the directory leaves with the unit at stop, so
            # each start resolves the route fresh.
            RuntimeDirectory = lib.mkIf (cfg.socket.enable || resolveUplink) "msks";
            # #1278: the stop's signal phase targets the daemon alone.
            # The default control-group sweep SIGTERMs every process in
            # the unit's cgroup at once — the daemon and every
            # workspace VMM and virtiofsd it spawned (start_new_session
            # escapes the process group, not the cgroup) — so each
            # guest dies hard at the very moment the daemon's exit
            # stop begins its graceful power-button shutdown, and the
            # guest's not-yet-written page cache (the first boot's ssh
            # host keys among it) never reaches the overlay. With
            # mixed, the SIGTERM goes to the daemon only; it stops its
            # workspaces itself, and whatever the exit leaves behind
            # (a wedged guest past the shutdown timeout) takes the
            # SIGKILL after the daemon exits, inside the stop timeout.
            KillMode = "mixed";
            Restart = "always";
            RestartSec = 1;
            StandardInput = "null";
            StandardOutput = "journal";
            StandardError = "journal";
          }
          // (lib.optionalAttrs (cfg.environmentFile != null || resolveUplink) {
            # The resolver's file last: a later file's setting wins, so
            # the resolved device overrides a MSKSD_EGRESS_UPLINK an
            # operator's own file spells — the precedence the
            # resolver's export always held. The operator's secrets
            # file keeps no dash: its absence still fails the start,
            # fail-closed for secrets, while the resolver's file is
            # written by the pre-start of the same start that reads it.
            EnvironmentFile =
              lib.optional (cfg.environmentFile != null) cfg.environmentFile
              ++ lib.optional resolveUplink "-${uplinkEnvFile}";
          });
        };
      })
    ];
  };
}
