# The deployment-host module (#231, the #229 architecture): msksd
# and cloud-hypervisor run directly on the NixOS host, and workspace
# microvms run first-level on the host's /dev/kvm — one VM boundary,
# the same trust model the appliance's egress machinery always had
# inside its own kernel, now the host's.
#
# Two namespaces, NixOS's own client/server split (programs.ssh and
# services.openssh, programs.git and the git servers): the daemon
# under services.msksd, the host's client under programs.msks (#801).
# They cross-reference instead of nesting — the daemon's enable turns
# the client on by default and fills the client's settings with the
# listener it serves — so a host that runs the client alone, against
# a daemon on another host, sets programs.msks and no service.
#
# Source map: the retired nix/appliance-config.nix — the appliance's NixOS
# configuration. What survives the hoist is carried verbatim in the
# half that owns it: the service identity (unit.nix), the generated
# settings files (settings.nix), the host-mount pair (shares.nix),
# and the egress prerequisites (egress.nix). What deliberately does
# not survive (this module's inventory, #232): the state-disk
# machinery, the store shapes and shares, the in-guest update
# channel, the sshd bridge listener, the nested-KVM module service,
# and the serial-console debug shell. The host's own systemd and
# /var carry what those units provided.
#
# The package the unit runs (#1289): the flake's own pinned build.
# This file is a function of the flake's `packages` output set —
# `nixosModules.msks` applies it (flake.nix passes `self.packages`),
# and the eval guards and the VM tests pass the same set — so the
# default `services.msksd.package` is the derivation the flake's
# nixpkgs pin built for the host's system, whatever nixpkgs the host
# itself runs. The module composes no python: no python314
# requirement, no certifi floor, no vendored pins. A host that wants
# the wheel built against its own nixpkgs sets the option to its own
# composition.
#
# The facade (#1292): the halves live in nix/module/, one concern
# each, with their options and config colocated. This file binds the
# shared cfg views and threads the cross-half values — shares pins
# the virtiofsd pair the settings file keys, egress carries the
# capability grant and the uplink resolver trio the unit's
# pre-start runs (#1295), listener owns the shared-socket
# predicate, settings
# generates the files the unit and the client read.
{ packages }:
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.services.msksd;
  pcfg = config.programs.msks;

  shares = import ./module/shares.nix {
    inherit
      cfg
      lib
      pkgs
      config
      ;
  };
  egress = import ./module/egress.nix {
    inherit
      cfg
      lib
      pkgs
      config
      ;
  };
  listener = import ./module/listener.nix {
    inherit cfg lib;
  };
  settings = import ./module/settings.nix {
    inherit
      cfg
      pcfg
      lib
      pkgs
      ;
    inherit (shares) virtiofsdBin virtiofsdAsWrapper;
    inherit (listener) sharedSocket;
  };
  unit = import ./module/unit.nix {
    inherit
      cfg
      pcfg
      lib
      pkgs
      packages
      ;
    inherit (settings) settingsFile;
    inherit (egress)
      uplinkResolver
      resolveUplink
      uplinkEnvFile
      capabilities
      ;
    inherit (shares) helperCaps;
    inherit (listener) sharedSocket;
  };
in
{
  imports = [
    settings.module
    shares.module
    egress.module
    listener.module
    unit.module
  ];
}
