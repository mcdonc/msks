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
# configuration. What survives the hoist, carried verbatim unless
# named below:
#
#   - the service identity (#101): a dedicated system user, /dev/kvm
#     through the kvm supplementary group, and the ambient
#     capabilities the enabled paths need (egress work keeps
#     CAP_NET_ADMIN, ambient so the tools and the VMM the daemon
#     execs keep them; a privileged port adds CAP_NET_BIND_SERVICE);
#   - the generated settings file: the same msksd.yaml keys the
#     appliance's msks-boot wrote (tool paths resolved against this
#     configuration's pkgs, and every tool the daemon execs by
#     settings default — the resize pair, the conntrack revocation
#     tool, the volume formatter), generated here at build time into
#     the store through pkgs.formats.yaml (#801) — the format
#     services.msksd.settings is typed with, and the one the
#     host's client config (/etc/msks/msks.yaml, from
#     programs.msks.settings) is generated through;
#   - the host-mount pair (#1254): virtiofsd from
#     services.msksd.virtiofsd, the host's package by default
#     (#1260), and virtiofsd_as pointing at the setuid wrapper the
#     module installs through security.wrappers
#     — the two keys a share's start resolves, and the unit's PATH
#     carries neither;
#   - the egress prerequisites: the kernel modules the daemon's
#     rulesets and taps need, and host IP forwarding; the uplink
#     the NAT masquerades behind, read off the default route at
#     each service start when the operator names none (#801).
#
# What deliberately does not survive (this module's
# inventory, #232): the state-disk machinery, the store shapes and
# shares, the in-guest update channel, the sshd bridge listener, the
# nested-KVM module service, and the serial-console debug shell. The
# host's own systemd and /var carry what those units provided.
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

  # The yaml format both generated files are written through
  # (#801): the type of services.msksd.settings and
  # programs.msks.settings, so a list, a mapping, a float, and every
  # scalar pass from Nix into the file under the yaml's own key
  # spelling.
  yamlFormat = pkgs.formats.yaml { };

  # The keys this module generates, each with the remedy its
  # refusal gives: the sentence that follows the dash. A key with a
  # first-class option takes the user there (the option owns it, and
  # a settings-layer override would desync the unit contract — port
  # from the firewall rule); state_dir is the unit's through
  # StateDirectory; a tool path is the module's own, pinned to the
  # host's packages, and null says so. Rejected in
  # services.msksd.settings.
  generatedKeys = {
    state_dir = "the unit owns it through StateDirectory, fixed at /var/lib/msksd.";
    host = "set services.msksd.listenAddress, with services.msksd.tcp.enable, instead.";
    port = "set services.msksd.port instead.";
    socket = "set services.msksd.socket.enable instead.";
    socket_group = "set services.msksd.socket.group instead.";
    cloud_hypervisor = "set services.msksd.cloudHypervisor instead.";
    qemu_img = null;
    mkfs_ext4 = null;
    resize2fs = null;
    e2fsck = null;
    mkisofs = null;
    conntrack_tool = null;
    egress_enabled = "set services.msksd.egress.enable instead.";
    egress_uplink = "set services.msksd.egress.uplink instead.";
    ip_tool = null;
    nft_tool = null;
    virtiofsd = "set services.msksd.virtiofsd instead.";
    virtiofsd_as = "the module installs the helper through security.wrappers.msks-virtiofsd-as and points this key at the wrapper's path.";
  };

  # A Nix path anywhere in the client layer (#801): the yaml type
  # admits paths, and a path copies its file into the store —
  # world-readable, and the client file's paths (token_file,
  # identity_file) point at secrets. The layer has no legitimate
  # store-path content, so two spellings refuse: a path value
  # (./token), and a string built from one ("${./token}") — a
  # string's context carries the copied source path under `path`,
  # while a derivation-output string ("${pkgs.cacert}/...") carries
  # drvPath entries alone and passes. toString on a path drops the
  # context, so it is no copy either (it names a path that will not
  # exist on the deployed host — the client's own refusal).
  hasPathValue =
    v:
    if builtins.isPath v then
      true
    else if builtins.isString v then
      builtins.any (c: c ? path) (builtins.attrValues (builtins.getContext v))
    else if builtins.isAttrs v then
      builtins.any hasPathValue (builtins.attrValues v)
    else if builtins.isList v then
      builtins.any hasPathValue v
    else
      false;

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

  # The owner-exec helper (#1087, #1080 phase 2a), built from the
  # in-repo source against a musl static stdenv (a setuid binary
  # ships best with no interpreter and no libraries at exec), the
  # services.msksd.virtiofsd package pinned as the exec target
  # (#1260). Its passthru names the same binary, so this one
  # derivation is the single source both mount keys read: the
  # generated file's virtiofsd takes the passthru, and
  # security.wrappers.msks-virtiofsd-as below installs this
  # derivation's own binary as the virtiofsd_as key's target.
  virtiofsdAs = pkgs.pkgsStatic.callPackage ./virtiofsd-as.nix {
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
  virtiofsdAsWrapper = "${config.security.wrapperDir}/msks-virtiofsd-as";

  # The generated msksd.yaml (docs/config.md is the key reference):
  # the appliance's msks-boot file, minus the appliance paths, plus
  # the tools that file's PATH carried (the #184 resize pair, the
  # consent-revocation conntrack tool) — pinned to store paths so no
  # host package set is assumed. The operator's settings
  # layer merges over it: the format admits null (an unset layer),
  # and `//` takes a set alone. The seed options (#1274) merge
  # last: seedImages appends its packages' store paths to whatever
  # seed_images list the settings layer itself holds (the two
  # spellings compose — the layer takes hand-managed paths on the
  # host, the option takes the flake's archives), and defaultImage
  # writes the file's default_image key, a designation the settings
  # layer may not also spell (the assertion refuses the pair: one
  # key, one owner).
  serverSettings = if cfg.settings == null then { } else cfg.settings;

  # The seeding keys from the options (#1274): omitted while unset,
  # so the settings layer's own spellings stand alone. toString on a
  # package yields its store path with context, so the archive joins
  # the settings file's derivation and the system closure carries it.
  seedSettings =
    (lib.optionalAttrs (cfg.seedImages != [ ]) {
      seed_images =
        (serverSettings.seed_images or [ ]) ++ (map toString cfg.seedImages);
    })
    // (lib.optionalAttrs (cfg.defaultImage != null) {
      default_image = toString cfg.defaultImage;
    });

  # The shared socket (#1255): the socket listener on and a group
  # named for it. The group's three effects hang off this — the
  # yaml's socket_group, the group's existence, and its place in the
  # unit's SupplementaryGroups — so a socket turned off drops them
  # all, and socket.group = "msks" (the default) with the socket off
  # is a quiet no-op rather than a refused evaluation.
  sharedSocket = cfg.socket.enable && cfg.socket.group != null;
  settingsFile = yamlFormat.generate "msksd.yaml" (
    {
      state_dir = cfg.stateDir;
      # #1255: the socket is the module's default listener (the one
      # #1080 gave the Debian and Fedora hosts), and TCP joins when
      # tcp.enable is set — an empty host keeps TCP off, the
      # daemon's mirror of the socket setting's empty string
      # (#799).
      host = lib.optionalString cfg.tcp.enable cfg.listenAddress;
      port = cfg.port;
      socket = lib.optionalString cfg.socket.enable "/run/msks/msksd.sock";
      cloud_hypervisor = "${cfg.cloudHypervisor}/bin/cloud-hypervisor";
      qemu_img = "${pkgs.qemu-utils}/bin/qemu-img";
      mkfs_ext4 = "${pkgs.e2fsprogs}/sbin/mkfs.ext4";
      resize2fs = "${pkgs.e2fsprogs}/sbin/resize2fs";
      e2fsck = "${pkgs.e2fsprogs}/sbin/e2fsck";
      mkisofs = "${pkgs.cdrtools}/bin/mkisofs";
      conntrack_tool = "${pkgs.conntrack-tools}/bin/conntrack";
      egress_enabled = cfg.egress.enable;
      ip_tool = "${pkgs.iproute2}/sbin/ip";
      nft_tool = "${pkgs.nftables}/sbin/nft";
      virtiofsd = virtiofsdAs.passthru.virtiofsdBin;
      virtiofsd_as = virtiofsdAsWrapper;
    }
    // (lib.optionalAttrs (cfg.egress.uplink != null) {
      egress_uplink = cfg.egress.uplink;
    })
    // (lib.optionalAttrs sharedSocket {
      socket_group = cfg.socket.group;
    })
    // serverSettings
    // seedSettings
  );

  # The host's client config (#801): /etc/msks/msks.yaml, the
  # system file a bare `msks` reads as the floor under the user's
  # own ~/.config/msks/msks.yaml (#1224). The module sets no
  # variable for it: the client's default path is this one, and
  # MSKSC_CONFIG_DIR would only move the user's own file out of the
  # way. Keys are the client file's own (docs/cli.md, the client
  # config file): paths and addresses, token_file among them — never
  # a token. A daemon host merges its listener in as defaults (see
  # the services.msksd config below). The format renders an empty
  # layer as an empty document, which the client reads as all
  # defaults.
  clientSettingsFile = yamlFormat.generate "msks.yaml" pcfg.settings;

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

  # The uplink resolved at each start (#801, #1295): with egress
  # on and no egress.uplink, the unit's ExecStartPre runs this
  # script. It reads the default route's device off ip(8) — the
  # lookup the Debian and Fedora setup tools run at install time
  # (hostsetup/users.py) — and writes it as the MSKSD_EGRESS_UPLINK
  # line of the environment file whose path the unit's command line
  # hands it (EnvironmentFile below reads the same path after the
  # pre-start, and the settings layer reads the variable over its
  # own default). Eval cannot see a host's routes, and the daemon's
  # own fallback is the appliance's eth0, so the lookup belongs at
  # start, not in the store. A start that finds no default route
  # fails saying so, and the unit's restart loop picks the route up
  # when it arrives.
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
  # socket's home — claimed by the resolver alone when the socket is
  # off), and the unit reads it with a leading dash: systemd reads
  # the environment files fresh for each command it spawns, so the
  # dash tolerates the file's absence at the ExecStartPre's own
  # spawn (the runtime directory is emptied at each stop, so the
  # first spawn of every start finds no file), the ExecStart reads
  # what the ExecStartPre wrote, and the pre-start's exit 1 — no
  # default route — is what fails the start.
  resolveUplink = cfg.egress.enable && cfg.egress.uplink == null;
  uplinkEnvFile = "/run/msks/egress-uplink";
in
{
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

    settings = lib.mkOption {
      type = yamlFormat.type;
      default = { };
      description = ''
        The host's client config, generated as /etc/msks/msks.yaml —
        the system file a bare msks reads as the floor, under the
        user's own ~/.config/msks/msks.yaml (docs/cli.md, the client
        config file) — under the file's own spelling: every key the
        file takes, url, token_file, cafile, socket, identity_file,
        pubkey_file, daemons and active_daemon, ssh_options among
        them. A user's own file overrides this one key by key, with
        no variable to export. The floor applies to every user of
        the host: a cache_dir or state_dir in it gives every user
        one state root unless their own file sets another. Under
        services.msksd.enable the module fills the listener in as
        defaults — socket, the default listener, or url and cafile
        on a host that turns TCP on and shares no socket — and the
        keys set here win over them. The
        file holds paths and addresses, never a secret: token_file
        and identity_file name the files that hold them. Write file
        paths as plain strings: a Nix path value, or a string
        interpolation of one, copies its file into the
        world-readable store, and the module refuses both in this
        layer. The client refuses an unknown key at load, naming the
        key and the valid ones.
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

    virtiofsd = lib.mkOption {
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

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/msksd";
      description = ''
        The daemon's state home: the SQLite catalog, TLS keys, the
        workspace volumes and seed disks. Must stay /var/lib/msksd —
        the service unit owns the directory through StateDirectory.
      '';
    };

    seedImages = lib.mkOption {
      type = lib.types.listOf lib.types.package;
      default = [ ];
      description = ''
        Guest-image archives the daemon imports into its catalog at
        every start, warm when unchanged — the Nix-native path to a
        seeded host (#1274): each package's store path is appended to
        the seed_images list the generated msksd.yaml carries, after
        whatever entries services.msksd.settings.seed_images itself
        holds (the layer takes path strings for archives the store
        does not carry, and the two spellings compose). The flake
        exposes the archives as packages:

          services.msksd.seedImages = [ msks.packages.x86_64-linux.guest-image-debian ];

        The archive is part of the system closure, and a flake-input
        bump swaps in the new build at the next start. A seeded image
        never takes the default designation by itself: a catalog
        with exactly one image serves a bare `msks create` with it,
        and a catalog with several needs defaultImage set (or a
        designation through the client). An upgrade that drops a
        seeded archive from the closure leaves the imported row in
        the catalog; `msks image rm` removes it.
      '';
    };

    defaultImage = lib.mkOption {
      type = lib.types.nullOr lib.types.package;
      default = null;
      description = ''
        The archive the daemon imports once and designates as the
        catalog's default — the image a bare `msks create` boots
        (#1274). The package's store path is written into the
        generated msksd.yaml's default_image key; the settings
        layer may not spell the same key beside it (one designation,
        one owner — the module refuses the pair at evaluation). A
        rebuild whose content changed re-imports and reclaims the
        designation at the next start; an unchanged archive leaves
        an operator's later client-side designation alone.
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

    openFirewall = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Open the TCP listener's port in the host firewall (requires tcp.enable; only relevant once listenAddress is not loopback).";
    };

    settings = lib.mkOption {
      type = yamlFormat.type;
      default = { };
      description = ''
        The daemon's msksd.yaml keys the module does not generate
        (docs/config.md), written into the generated file verbatim
        under the file's own snake_case spelling: seed_images (a
        list of image tars, its entries joining the store paths
        services.msksd.seedImages appends), llm_models (a string, a
        list of strings, or a list of LiteLLM mappings),
        egress_dns_upstream,
        and every other documented key — lists and mappings pass as
        the yaml types them. A key the module generates, set here,
        fails evaluation naming the first-class option to use
        instead. The generated file lands in the store
        world-readable: pass secrets through environmentFile, never
        through settings, and spell file paths as strings — a
        path value copies its file into the store.
      '';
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

    egress = {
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
  };

  config = lib.mkMerge [
    # The client on the host (#801), daemon or none: the binaries
    # on PATH and the system file a bare `msks` reads. The
    # services.msksd half below turns this on by default and feeds
    # the listener in.
    (lib.mkIf pcfg.enable {
      # Enabled means installed (#796): the package's console
      # scripts (msks, msksd, msks-term-popup, the msks-setup-*
      # tools) go on the system PATH for every user — under the
      # daemon, the same derivation the unit execs, so the system
      # closure gains nothing beyond the daemon it already carries.
      # The gate keeps import-alone inert; checks.module pins both
      # branches.
      environment.systemPackages = [ pcfg.package ];

      # /etc/msks/msks.yaml, the system file a bare `msks` reads
      # as the floor under the user's own ~/.config/msks/msks.yaml
      # (#1224). No MSKSC_CONFIG_DIR: the client's default system
      # path is this file, and the variable would hide the user's
      # own file instead. Generated even with an empty settings
      # layer, so the host's file is there for every user and for
      # the next generation to replace. World-readable by design:
      # the client file holds paths and addresses (token_file is a
      # path), and the client's closed key list refuses anything
      # else.
      environment.etc."msks/msks.yaml".source = clientSettingsFile;

      assertions = [
        {
          assertion = !hasPathValue pcfg.settings;
          message = "programs.msks.settings carries a Nix path, as a path value or in a string interpolation — write the path as a plain string instead (/etc/msks/token, not ./token or \"\${./token}\"): a path copies its file into the world-readable store, and token_file and identity_file point at secrets.";
        }
      ];
    })

    # The daemon.
    (lib.mkIf cfg.enable {
      # The host of a daemon is a client of it: the client layer
      # turns on by default (an operator's programs.msks.enable =
      # false opts out), its package is the daemon's, and the
      # listener this module serves fills the client's settings as
      # defaults — key by key, under whatever the operator sets.
      # mkDefault goes on each key, not on the set: a definition's
      # priority settles before the key-wise merge, so a default on
      # the whole attrset would drop every listener key the moment
      # the operator set one of their own.
      programs.msks.enable = lib.mkDefault true;
      programs.msks.package = lib.mkDefault cfg.package;
      programs.msks.settings = lib.mapAttrs (
        key: value: lib.mkDefault value
      ) clientListenerDefaults;

      assertions = [
        {
          assertion = cfg.stateDir == "/var/lib/msksd";
          message = "services.msksd.stateDir must be /var/lib/msksd — the unit owns it through StateDirectory.";
        }
        {
          assertion = cfg.socket.enable || cfg.tcp.enable;
          message = "services.msksd serves nothing — enable the socket listener (services.msksd.socket.enable, the module's default) or the TCP listener (services.msksd.tcp.enable).";
        }
        {
          assertion = cfg.openFirewall -> cfg.tcp.enable;
          message = "services.msksd.openFirewall needs services.msksd.tcp.enable — the firewall rule belongs to the TCP listener.";
        }
        {
          assertion =
            (serverSettings ? tls_cert || serverSettings ? tls_key) -> cfg.tcp.enable;
          message = "services.msksd.settings.tls_cert and tls_key need services.msksd.tcp.enable: the socket alone serves no TLS, and the daemon refuses the pair at startup.";
        }
        {
          assertion = cfg.socket.group != "msksd";
          message = "services.msksd.socket.group must differ from the daemon's own group — share a group of operators instead (the daemon user always connects).";
        }
        {
          assertion = (cfg.defaultImage != null) -> !(serverSettings ? default_image);
          message = ''
            services.msksd.defaultImage and services.msksd.settings.default_image
            both designate the catalog's default image — keep one: the option
            takes the archive package (the flake's guest-image-debian), the
            settings key a path on the host.
          '';
        }
        {
          assertion =
            (cfg.seedImages != [ ]) -> builtins.isList (serverSettings.seed_images or [ ]);
          message = ''
            settings.seed_images must be a list while services.msksd.seedImages is set.
            The option's store paths join the layer's own entries — spell each
            archive path as one list entry
            (seed_images = [ "/var/lib/msksd/seeds/debian.tar" ]), not a bare
            string.
          '';
        }
        {
          assertion = cfg.socket.enable -> config.security.enableWrappers;
          message = "services.msksd.socket.enable needs security.enableWrappers — the msks-virtiofsd-as wrapper the generated virtiofsd_as points at is never installed, and a share owned by another account cannot start.";
        }
      ]
      ++ lib.mapAttrsToList (key: remedy: {
        assertion = !builtins.hasAttr key serverSettings;
        message =
          "services.msksd.settings.${key} is generated by the module — "
          + (
            if remedy != null then
              remedy
            else
              "the module pins this tool path to the host's packages, and no option overrides it."
          );
      }) generatedKeys;

      # The service identity (#101, verbatim from the appliance): a
      # dedicated system user; /dev/kvm arrives through the kvm
      # supplementary group (NixOS's udev rule assigns the node to the
      # group). The socket's shared group (msks by default, #1255;
      # another when socket.group names one) exists while the socket
      # serves and joins the unit's SupplementaryGroups too — the
      # daemon may only chgrp its socket to a group it belongs to.
      users.groups = lib.mkMerge [
        {
          msksd = { };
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
      users.users.msksd = {
        isSystemUser = true;
        group = "msksd";
        home = cfg.stateDir;
        shell = "/run/current-system/sw/bin/nologin";
      };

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

      networking.firewall.allowedTCPPorts = lib.optionals cfg.openFirewall [
        cfg.port
      ];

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

      # The daemon (#101's privilege contract, verbatim from the
      # appliance): unprivileged user, kvm access through the group,
      # the capabilities of the enabled paths (see `capabilities`), a
      # crash-looping daemon restarting forever is the contract the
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
}
