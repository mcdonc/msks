# The settings concern of the module (#1292, split from
# nix/module.nix): the two generated yaml files and their layers —
# the daemon's msksd.yaml (store tool paths, the seeding options,
# the operator's services.msksd.settings layer over the module's
# generated keys) and the host's /etc/msks/msks.yaml
# (programs.msks.settings), with the refusals that keep generated
# keys and secrets out of the layers.
#
# From the retired nix/appliance-config.nix, carried verbatim:
#
#   - the generated settings file: the same msksd.yaml keys the
#     appliance's msks-boot wrote (tool paths resolved against this
#     configuration's pkgs, and every tool the daemon execs by
#     settings default — the resize pair, the conntrack revocation
#     tool, the volume formatter), generated here at build time into
#     the store through pkgs.formats.yaml (#801) — the format
#     services.msksd.settings is typed with, and the one the
#     host's client config (/etc/msks/msks.yaml, from
#     programs.msks.settings) is generated through.
#
# This file is a function of the shared bindings the facade
# (nix/module.nix) passes: cfg and pcfg, the two namespace option
# views; lib and pkgs; virtiofsdBin and virtiofsdAsWrapper, the
# share pair shares.nix pins; and sharedSocket, the predicate
# listener.nix owns. It returns the module (options and config
# colocated) and the binding unit.nix reads: settingsFile, the
# generated file the unit's ExecStart hands the daemon.
{
  cfg,
  pcfg,
  lib,
  pkgs,
  virtiofsdBin,
  virtiofsdAsWrapper,
  sharedSocket,
}:

let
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
  # so the settings layer's own spellings stand alone. toString on
  # a package yields its store path with context, so the archive joins
  # the settings file's derivation and the system closure carries it.
  seedSettings =
    (lib.optionalAttrs (cfg.seedImages != [ ]) {
      seed_images =
        (serverSettings.seed_images or [ ]) ++ (map toString cfg.seedImages);
    })
    // (lib.optionalAttrs (cfg.defaultImage != null) {
      default_image = toString cfg.defaultImage;
    });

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
      virtiofsd = virtiofsdBin;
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
  # listener.nix's config). The format renders an empty
  # layer as an empty document, which the client reads as all
  # defaults.
  clientSettingsFile = yamlFormat.generate "msks.yaml" pcfg.settings;
in
{
  module = {
    options.programs.msks.settings = lib.mkOption {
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

    options.services.msksd = {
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
    };

    config = lib.mkMerge [
      # The client on the host (#801), daemon or none: the system
      # file a bare `msks` reads. The PATH binaries live in
      # unit.nix; the services.msksd half turns the client on by
      # default and (listener.nix) feeds the listener in.
      (lib.mkIf pcfg.enable {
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

      (lib.mkIf cfg.enable {
        assertions = [
          {
            assertion =
              (serverSettings ? tls_cert || serverSettings ? tls_key) -> cfg.tcp.enable;
            message = "services.msksd.settings.tls_cert and tls_key need services.msksd.tcp.enable: the socket alone serves no TLS, and the daemon refuses the pair at startup.";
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
      })
    ];
  };

  inherit settingsFile;
}
