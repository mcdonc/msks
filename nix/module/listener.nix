# The listener concern of the module (#1292, split from
# nix/module.nix): what the daemon serves and who connects — the
# socket/TCP branches (#1255), the access group (#1080's shape),
# the TCP port's firewall opening, and the listener defaults a
# daemon host feeds its own client layer.
#
# This file is a function of the shared bindings the facade
# (nix/module.nix) passes: cfg, the services.msksd option view,
# and lib. It returns the module (options and config
# colocated) and the binding other halves read: sharedSocket, the
# predicate behind the socket group's three effects (the yaml's
# socket_group in settings.nix, the group's existence here, the
# unit's SupplementaryGroups in unit.nix).
{
  cfg,
  lib,
}:

let
  # The shared socket (#1255): the socket listener on and a group
  # named for it. The group's three effects hang off this — the
  # yaml's socket_group, the group's existence, and its place in the
  # unit's SupplementaryGroups — so a socket turned off drops them
  # all, and socket.group = "msks" (the default) with the socket off
  # is a quiet no-op rather than a refused evaluation.
  sharedSocket = cfg.socket.enable && cfg.socket.group != null;

  # The listener a daemon host hands its own client, the sshd shape
  # (services.openssh feeding programs.ssh): the socket when it is
  # the listener a same-host user can actually connect to — shared
  # through a socket.group (the default), or the only listener —
  # else the TCP address with the daemon's CA, the shape a
  # token_file completes (a private socket beside TCP serves the
  # daemon user alone, and every other user would face Permission
  # denied at connect). The
  # url is the listener's own address, the one name the daemon's
  # certificate covers (an IPv6 literal takes its brackets; a
  # wildcard address connects on the host itself, and a remote
  # client needs listenAddress set to the name it connects to). The
  # CA is the daemon's, written 0644 into its state directory.
  # Merged as defaults: the operator's programs.msks.settings wins
  # key by key.
  clientListenerDefaults =
    if cfg.socket.enable && (sharedSocket || !cfg.tcp.enable) then
      { socket = "/run/msks/msksd.sock"; }
    else
      {
        url = "https://${
          if lib.hasInfix ":" cfg.listenAddress then
            "[${cfg.listenAddress}]"
          else
            cfg.listenAddress
        }:${toString cfg.port}";
        cafile = "${cfg.stateDir}/msks-ca.pem";
      };
in
{
  module = {
    options.services.msksd = {
      listenAddress = lib.mkOption {
        type = lib.types.str;
        default = "127.0.0.1";
        description = ''
          The address the TCP listener binds when tcp.enable is set
          (the socket is the module's default listener; a host that
          serves remote clients turns TCP on). The TLS certificate's
          name covers exactly this address, and the daemon serves it
          on every interface when set to a wildcard — pair a wildcard
          with openFirewall and a bootstrap token.
        '';
      };

      port = lib.mkOption {
        type = lib.types.port;
        default = 8660;
        description = "The port the TCP listener binds while tcp.enable is set (a port below 1024 keeps CAP_NET_BIND_SERVICE even with egress off).";
      };

      socket = {
        enable = lib.mkOption {
          type = lib.types.bool;
          default = true;
          description = ''
            The local listener, the module's default (#1255, the
            listener #1080 gave the Debian and Fedora hosts): the
            daemon serves /run/msks/msksd.sock with peer-credential
            authentication, and the members of its group run the
            client with no configuration. While it is the only
            listener the daemon resolves no TLS material. tcp.enable
            adds the TCP listener beside it for remote clients, and
            socket.enable = false leaves TCP alone.
          '';
        };

        group = lib.mkOption {
          type = lib.types.nullOr lib.types.str;
          default = "msks";
          description = ''
            The group the socket moves into at bind. Its members
            connect with no token. The module creates the group and
            adds it to the unit's SupplementaryGroups, because the
            daemon may only chgrp to a group it belongs to. The
            default is msks, the access group enabling the daemon
            creates, and services.msksd.operators fills it. The group
            applies while socket.enable is set. Null keeps the
            daemon's own group: the msksd user alone connects. The
            host's client config points at the TCP listener when one
            is on.
          '';
        };
      };

      tcp = {
        enable = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = ''
            The TCP listener: HTTPS + WSS with TLS and bearer
            tokens, the shape a remote client needs. Off by default,
            since the socket is the module's listener. Setting it
            serves TCP beside the socket, and listenAddress, port,
            and openFirewall apply while it serves. Its clients
            connect with a token (#799, #1255).
          '';
        };
      };

      openFirewall = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Open the TCP listener's port in the host firewall (requires tcp.enable; only relevant once listenAddress is not loopback).";
      };

      operators = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        description = ''
          The accounts that run msks against this daemon. Each joins
          msks, the access group enabling the daemon creates — the
          group msks-setup-debian and msks-setup-fedora create and add
          the invoking user to. The socket is shared with the group by
          default (services.msksd.socket.group). Its members connect
          with no token, and the daemon attributes each member's
          workspaces to that member. The membership is a line in /etc/group
          alone, so an account the host seeded outside its NixOS config
          (users.mutableUsers) joins with its shell and password
          untouched; users.users.<name>.extraGroups is the same grant
          for an account the config declares. A session picks the
          membership up at its next login: a shell that was already open
          keeps the groups it started with.
        '';
      };
    };

    config = lib.mkIf cfg.enable {
      assertions = [
        {
          assertion = cfg.socket.enable || cfg.tcp.enable;
          message = "services.msksd serves nothing — enable the socket listener (services.msksd.socket.enable, the module's default) or the TCP listener (services.msksd.tcp.enable).";
        }
        {
          assertion = cfg.openFirewall -> cfg.tcp.enable;
          message = "services.msksd.openFirewall needs services.msksd.tcp.enable — the firewall rule belongs to the TCP listener.";
        }
        {
          assertion = cfg.socket.group != "msksd";
          message = "services.msksd.socket.group must differ from the daemon's own group — share a group of operators instead (the daemon user always connects).";
        }
      ];

      # The host of a daemon is a client of it: the listener this
      # module serves fills the client's settings as defaults — key
      # by key, under whatever the operator sets. mkDefault goes on
      # each key, not on the set: a definition's priority settles
      # before the key-wise merge, so a default on the whole attrset
      # would drop every listener key the moment the operator set
      # one of their own.
      programs.msks.settings = lib.mapAttrs (
        key: value: lib.mkDefault value
      ) clientListenerDefaults;

      users.groups = lib.mkMerge [
        {
          # The access group (#1080's shape on the Debian and Fedora
          # hosts): the named operators join it, and the socket's
          # gate reads the membership (socket.group names it by
          # default). It exists from enable alone. mkMerge, not //:
          # the socket group named msks is a second definition of
          # this group, and // would replace the entry carrying the
          # members.
          msks.members = cfg.operators;
        }
        (lib.optionalAttrs sharedSocket {
          ${cfg.socket.group} = { };
        })
      ];

      networking.firewall.allowedTCPPorts = lib.optionals cfg.openFirewall [
        cfg.port
      ];
    };
  };

  inherit sharedSocket;
}
