# The egress concern of the module (#1292, split from
# nix/module.nix): the workspace-egress prerequisites the daemon's
# rulesets need on the host — the ambient capabilities, the kernel
# modules, IP forwarding, the uplink resolver, and the firewall
# rules that pass the taps.
#
# From the retired nix/appliance-config.nix, carried verbatim:
#
#   - the egress prerequisites: the kernel modules the daemon's
#     rulesets and taps need, and host IP forwarding; the uplink
#     the NAT masquerades behind, read off the default route at
#     each service start when the operator names none (#801).
#
# This file is a function of the shared bindings the facade
# (nix/module.nix) passes: cfg, the services.msksd option view, and
# lib, pkgs, config. It returns the module (options and config
# colocated) and the bindings unit.nix reads: capabilities widens
# the unit's ambient and bounding sets, and the uplink resolver
# trio — the ExecStartPre script, its condition, and the file it
# writes — is the unit's pre-start (#1295).
{
  cfg,
  lib,
  pkgs,
  config,
}:

let
  # The capability set per enabled path: egress work keeps
  # CAP_NET_ADMIN (taps, per-VM nftables chains, NAT) and
  # CAP_NET_BIND_SERVICE (the egress stack binds DHCP 67 and DNS 53
  # — verified live: dropping it fails workspace start with EPERM);
  # a TCP port below 1024 adds CAP_NET_BIND_SERVICE without egress
  # (#799: only when the TCP listener serves — the socket never
  # binds one).
  capabilities =
    lib.optionals cfg.egress.enable [
      "CAP_NET_ADMIN"
      "CAP_NET_BIND_SERVICE"
    ]
    ++ lib.optional (cfg.tcp.enable && cfg.port < 1024) "CAP_NET_BIND_SERVICE";

  # The uplink resolved at each start (#801, #1295): with egress
  # on and no egress.uplink, the unit's ExecStartPre runs this
  # script. It reads the default route's device off ip(8) — the
  # lookup the Debian and Fedora setup tools run at install time
  # (hostsetup/users.py) — and writes it as the MSKSD_EGRESS_UPLINK
  # line of the environment file whose path the unit's command line
  # hands it (EnvironmentFile in unit.nix reads the same path after
  # the pre-start, and the settings layer reads the variable over
  # its own default). Eval cannot see a host's routes, and the
  # daemon's own fallback is the appliance's eth0, so the lookup
  # belongs at start, not in the store. A start that finds no default
  # route fails saying so, and the unit's restart loop picks the
  # route up when it arrives.
  uplinkResolver = pkgs.writeShellScript "msksd-uplink-resolver" ''
    set -euo pipefail
    dev=$(${pkgs.iproute2}/sbin/ip -4 route show default \
      | ${pkgs.gawk}/bin/awk '{
          for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit }
        }')
    if [ -z "$dev" ]; then
      echo "msksd: no default route to NAT egress behind; set services.msksd.egress.uplink" >&2
      exit 1
    fi
    printf 'MSKSD_EGRESS_UPLINK=%s\n' "$dev" > "$1"
  '';

  # #1295: the resolver's condition and the file it writes. The
  # file lives under the unit's runtime directory (/run/msks, the
  # socket's home — claimed by the resolver alone when the socket
  # is off), and the unit reads it with a leading dash: systemd
  # reads the environment files fresh for each command it spawns,
  # so the dash tolerates the file's absence at the ExecStartPre's
  # own spawn (the runtime directory is emptied at each stop, so
  # the first spawn of every start finds no file), the ExecStart
  # reads what the ExecStartPre wrote, and the pre-start's exit 1 —
  # no default route — is what fails the start.
  resolveUplink = cfg.egress.enable && cfg.egress.uplink == null;
  uplinkEnvFile = "/run/msks/egress-uplink";
in
{
  module = {
    options.services.msksd.egress = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          The egress-consent stack: per-VM taps,
          nftables/NFQUEUE enforcement, DHCP, DNS, and NAT, all
          daemon-managed with the service's ambient CAP_NET_ADMIN.
          Disabling it keeps workspaces without a NIC (the strongest
          default egress posture) and drops the capability grant and
          host IP forwarding with it.
        '';
      };

      uplink = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = ''
          The host interface workspace egress masquerades out of —
          the nftables NAT rule's oifname. null, the default, resolves
          it at each service start: the unit reads the default route's
          device off ip(8) (the lookup msks-setup-debian and
          msks-setup-fedora run at install time) and hands it to the
          daemon as MSKSD_EGRESS_UPLINK, so a default route that moved
          between boots needs no change here. Set a name to pin the
          interface when the default route is not the one to NAT
          behind, or when none exists at start. A start that resolves
          no device fails, says so in the journal, and retries.
        '';
      };
    };

    config = lib.mkIf cfg.enable {
      # The egress prerequisites (the appliance loaded these at boot;
      # deterministic, not on demand): the tap devices and the
      # nftables/NAT machinery the daemon's rulesets need. IP
      # forwarding stays a default the host's own config can steer.
      boot.kernelModules = lib.optionals cfg.egress.enable [
        "tun"
        "nf_tables"
        "nft_chain_nat"
        "nft_masq"
        "nft_ct"
        "nf_nat"
        "nf_conntrack"
      ];
      boot.kernel.sysctl."net.ipv4.ip_forward" = lib.mkIf cfg.egress.enable (
        lib.mkDefault 1
      );

      # The host firewall (#801): NixOS's firewall is on by default and
      # drops input traffic on every interface it does not trust, and a
      # guest's DHCP, DNS, proxy, and interceptor requests arrive on its
      # tap. A drop in the firewall's chain is final beside the daemon's
      # own per-workspace chains (the same hook and priority: an accept
      # in one chain does not override a drop in another). Pass the taps,
      # named msks- plus ten hex characters, on both backends: iptables
      # takes a trusted interface with its prefix wildcard, nftables takes
      # the rules themselves, and the forward rule matters only where the
      # host filters forwarding (nftables' filterForward; the iptables
      # backend leaves FORWARD accepting). The daemon's chains still
      # decide what a workspace reaches.
      networking.firewall.trustedInterfaces = lib.mkIf (
        cfg.egress.enable && config.networking.firewall.backend == "iptables"
      ) [ "msks-+" ];
      networking.firewall.extraInputRules = lib.mkIf (
        cfg.egress.enable && config.networking.firewall.backend == "nftables"
      ) ''iifname "msks-*" accept'';
      networking.firewall.extraForwardRules = lib.mkIf (
        cfg.egress.enable && config.networking.firewall.backend == "nftables"
      ) ''iifname "msks-*" accept'';
    };
  };

  inherit
    capabilities
    uplinkResolver
    resolveUplink
    uplinkEnvFile
    ;
}
