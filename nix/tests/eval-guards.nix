# The module's eval-guard table (#1291): one row per guard
# behavior. The row carries its frames — a small record the
# `checks.module` derivation's script walks (kind below) — so a
# guard is added as one row, not as a flake.nix eval block, a
# check env attribute, and a bash line kept in sync. A failing
# frame is a value here (the negative evals read assertion lists
# and match messages), so the check's build reports every
# failing guard by name and message instead of failing at the
# first throw.
#
# Frame kinds the check's script understands:
#   { kind = "assert";    ok = <bool>; message }
#   { kind = "line";      file; text; present; regex; message }
#     — grep -qxF (regex = false) or grep -qxE (regex = true)
#       for text in file; present = false asserts absence.
#   { kind = "value";     file; key; expected; message }
#     — yaml_value: a yaml key's value from either line shape
#       (the file format wraps long values onto an indented
#       line).
#   { kind = "nonempty";  file; message }  — test -s file
# Files are store paths off the evaluated configs; their
# derivation contexts flow into the check derivation's inputs
# the same way the old per-guard env attributes did.
{
  lib,
  pkgs,
  system,
  packages,
}:
let
  # Exactly the shape nixosModules.msks applies (#1289): the
  # guards evaluate the module the way a consumer's host does,
  # against the flake's own package set.
  evalConfig =
    module-config:
    (import (pkgs.path + "/nixos") {
      inherit system;
      configuration =
        { ... }:
        {
          imports = [ (import ../module.nix { inherit packages; }) ];
          fileSystems."/".device = "nodev";
          fileSystems."/".fsType = "ext4";
          boot.loader.grub.device = "nodev";
        }
        // module-config;
    }).config;

  # The named shapes the rows evaluate. daemon is the bare
  # egress-on branch with an operator-named uplink; the rest are
  # its mutations — egress off, the firewall backends beside it,
  # the socket/TCP listener shapes (#1255), the bare enable whose
  # uplink is left to the unit, the access-group and settings
  # layers (#801), the Nix-native seeding (#1274), the client
  # half alone and opted out, the package and virtiofsd pins, and
  # the null layers.
  daemon = {
    enable = true;
    egress.uplink = "eno4";
  };
  on = evalConfig { services.msksd = daemon; };
  off = evalConfig {
    services.msksd = {
      enable = true;
      egress = {
        enable = false;
        uplink = null;
      };
    };
  };
  fwIpt = evalConfig {
    services.msksd.enable = true;
    networking.firewall.backend = "iptables";
  };
  fwNft = evalConfig {
    services.msksd.enable = true;
    networking.firewall.backend = "nftables";
  };
  offNft = evalConfig {
    services.msksd = {
      enable = true;
      egress.enable = false;
    };
    networking.firewall.backend = "nftables";
  };
  inert = evalConfig { services.msksd.enable = false; };
  # #799, #1255: the socket shared with a group of the
  # operator's own naming (socket.group = "msksops"), tcp off
  # — the socket alone — and the both-on shape beside it, the
  # default socket beside TCP.
  socketed = evalConfig {
    services.msksd = {
      enable = true;
      socket.group = "msksops";
      tcp.enable = false;
      egress = {
        enable = false;
        uplink = null;
      };
    };
  };
  both = evalConfig {
    services.msksd = {
      enable = true;
      socket.group = "msksops";
      tcp.enable = true;
      egress.uplink = "eno4";
    };
  };
  # #1255: TCP opted in beside the default socket — the host
  # that serves remote clients — and the socket turned off, TCP
  # alone, the pre-#1255 default.
  tcpOptIn = evalConfig {
    services.msksd = daemon // {
      tcp.enable = true;
    };
  };
  tcpAlone = evalConfig {
    services.msksd = {
      enable = true;
      socket.enable = false;
      tcp.enable = true;
      egress.uplink = "eno4";
    };
  };
  # #801: a private socket beside TCP — socket.group null shares
  # it with no group — and the uplink left to the unit (the bare
  # enable: egress on by default, no egress.uplink, the unit's
  # pre-start resolves the route's device into an environment
  # file).
  bothPrivate = evalConfig {
    services.msksd = {
      enable = true;
      socket.group = null;
      tcp.enable = true;
      egress.uplink = "eno4";
    };
  };
  auto = evalConfig { services.msksd.enable = true; };
  # #1295: the resolver's TCP-alone shape — the socket off, egress
  # on, no egress.uplink — the branch where the runtime directory
  # the environment file lives under is claimed by the resolver
  # alone, and the operator's secrets file composes beside the
  # resolver's: both files on the unit, the secrets file first, a
  # later file's setting wins.
  resolverAlone = evalConfig {
    services.msksd = {
      enable = true;
      socket.enable = false;
      tcp.enable = true;
    };
  };
  envfiled = evalConfig {
    services.msksd = {
      enable = true;
      environmentFile = "/etc/msks/env";
    };
  };
  # #801, #1255: the access group — the operators named under the
  # daemon join msks, the socket shared with it by default.
  shared = evalConfig {
    services.msksd = {
      enable = true;
      operators = [ "alice" ];
    };
  };
  # #801: the settings layers — a settings list and a list of
  # mappings, an int, a float, and a bool beside them, and the
  # client layer: the operator's keys over the listener the
  # daemon host feeds in.
  layered = evalConfig {
    services.msksd = daemon // {
      settings = {
        seed_images = [ "/var/lib/msksd/seeds/debian-trixie.tar" ];
        llm_models = [
          {
            model_name = "gpt-4o";
            litellm_params.model = "openai/gpt-4o";
          }
        ];
        storage_warn_pct = 85;
        egress_dns_timeout_s = 2.5;
        nested = true;
      };
    };
    programs.msks.settings = {
      token_file = "/etc/msks/token";
      daemons.lab.url = "https://hv-1.lab.example.com:8660";
    };
  };
  # #1274: the Nix-native seeding — the option's packages beside
  # the settings layer's own seed list, and the default image
  # from the option. The stand-in package (the eval never builds
  # it for its own sake; the frames compare strings) pins the
  # composition: the layer's path entries stay in the list, the
  # option's store path sits beside them, and default_image
  # carries the option's alone.
  seeded = evalConfig {
    services.msksd = daemon // {
      seedImages = [ pkgs.hello ];
      defaultImage = pkgs.hello;
      settings.seed_images = [ "/var/lib/msksd/seeds/fedora.tar" ];
    };
  };
  # The negative evals: a false assertion is a value here, not a
  # throw, so the rows read the assertion lists directly. The
  # message matches keep the evals exact (an unrelated failed
  # assertion in the same config would otherwise pass them);
  # Nix's regex `.` spans a multiline message, so a matched
  # phrase on any line of it matches.
  anyRefused =
    pattern: config:
    lib.any (a: !a.assertion && builtins.match pattern a.message != null) (
      (evalConfig config).assertions
    );
  # #1274: defaultImage and a settings-layer default_image both
  # name the image a bare create boots, and the module refuses
  # the pair at eval; a scalar seed_images beside the option
  # would die inside the module's `++` with an error naming
  # neither spelling, so the assertion names both first.
  seedDefaultRefused =
    anyRefused ".*defaultImage and services.msksd.settings.default_image.*"
      {
        services.msksd = daemon // {
          defaultImage = pkgs.hello;
          settings.default_image = "/var/lib/msksd/seeds/nixos.tar";
        };
      };
  seedListRefused =
    anyRefused
      ".*seed_images must be a list while services.msksd.seedImages is set.*"
      {
        services.msksd = daemon // {
          seedImages = [ pkgs.hello ];
          settings.seed_images = "/var/lib/msksd/seeds/oops.tar";
        };
      };
  # #801: a host that runs the client alone — programs.msks, no
  # daemon — and the client layer opted out under a daemon.
  clientOnly = evalConfig {
    programs.msks = {
      enable = true;
      settings = {
        url = "https://hv-1.lab.example.com:8660";
        cafile = "/etc/msks/hv-1-ca.pem";
        token_file = "/etc/msks/token";
      };
    };
  };
  optedOut = evalConfig {
    services.msksd = daemon;
    programs.msks.enable = false;
  };
  # #801: the package wiring — a daemon host's client layer
  # follows a pinned daemon package (a stand-in; the eval never
  # builds it, the frames read names). #1260: the virtiofsd pin —
  # a stand-in package must reach both mount keys through the
  # generated file: the helper derivation's passthru (the file's
  # virtiofsd) and the wrapper path (virtiofsd_as). The frames
  # read the file alone — the passthru is the same string the
  # helper compiles in as its exec target, so a stand-in that
  # reaches one key reached both, and the check builds and runs
  # nothing (#1294).
  pinned = evalConfig {
    services.msksd = daemon // {
      package = pkgs.hello;
    };
  };
  virtiofsdPinned = evalConfig {
    services.msksd = daemon // {
      virtiofsd = pkgs.hello;
    };
  };
  # A scalar through the settings layer (#801): the file carries
  # the key, the way every scalar the v0.10.x type took still
  # does. A null layer: the yaml type admits null, and the module
  # reads it as an unset layer — the generated keys stay, and the
  # client file still renders.
  scalar = evalConfig {
    services.msksd = daemon // {
      settings.storage_warn_pct = 90;
    };
  };
  nulled = evalConfig {
    services.msksd = daemon // {
      settings = null;
    };
  };
  clientNulled = evalConfig {
    programs.msks = {
      enable = true;
      settings = null;
    };
  };

  # A module-generated key under settings is refused (#801), a
  # path value in the client layer refuses, a
  # settings.virtiofsd_as is refused (#1254, naming the wrapper
  # the module installs), and a settings.virtiofsd is refused
  # (#1260, naming the option).
  refused = lib.any (a: !a.assertion && builtins.isString a.message) (
    (evalConfig {
      services.msksd = daemon // {
        settings.port = 1;
      };
    }).assertions
  );
  pathRefused = lib.any (a: !a.assertion && builtins.isString a.message) (
    (evalConfig {
      programs.msks = {
        enable = true;
        settings.token_file = ./eval-guards.nix;
      };
    }).assertions
  );
  helperRefused = lib.any (a: !a.assertion && builtins.isString a.message) (
    (evalConfig {
      services.msksd = daemon // {
        settings.virtiofsd_as = "/usr/local/libexec/msks/virtiofsd-as";
      };
    }).assertions
  );
  virtiofsdRefused = lib.any (a: !a.assertion && builtins.isString a.message) (
    (evalConfig {
      services.msksd = daemon // {
        settings.virtiofsd = "/usr/libexec/virtiofsd";
      };
    }).assertions
  );
  # #1255: a TLS pair in the settings layer with the socket
  # alone (tcp.enable off) is refused at eval, naming the option —
  # the daemon would refuse the pair at startup, a restart loop
  # instead. tlsAllowed is the positive case: the same pair
  # passes with TCP on.
  tlsRefused =
    anyRefused ".*tls_cert and tls_key need services.msksd.tcp.enable.*"
      {
        services.msksd = daemon // {
          settings.tls_cert = "/etc/msks/tls/cert.pem";
        };
      };
  tlsAllowed = lib.all (a: a.assertion) (
    (evalConfig {
      services.msksd = daemon // {
        tcp.enable = true;
        settings = {
          tls_cert = "/etc/msks/tls/cert.pem";
          tls_key = "/etc/msks/tls/key.pem";
        };
      };
    }).assertions
  );

  # #1307: the module-level refusals no row pinned — the state
  # directory's contract with the unit, the config that serves
  # nothing, the firewall opening without its listener, the socket
  # group named after the daemon's own group, and the socket
  # without wrappers for its helper. Each fires as a false
  # assertion matched by message.
  stateDirRefused =
    anyRefused
      ".*stateDir must be /var/lib/msksd — the unit owns it through StateDirectory.*"
      {
        services.msksd = daemon // {
          stateDir = "/srv/msksd";
        };
      };
  noListenerRefused =
    anyRefused ".*services.msksd serves nothing — enable the socket listener.*"
      {
        services.msksd = {
          enable = true;
          socket.enable = false;
        };
      };
  fwWithoutTcpRefused =
    anyRefused
      ".*openFirewall needs services.msksd.tcp.enable — the firewall rule belongs to the TCP listener.*"
      {
        services.msksd = daemon // {
          openFirewall = true;
        };
      };
  groupMsksdRefused =
    anyRefused ".*socket.group must differ from the daemon's own group.*"
      {
        services.msksd = daemon // {
          socket.group = "msksd";
        };
      };
  noWrappersRefused =
    anyRefused ".*socket.enable needs security.enableWrappers.*"
      {
        services.msksd = daemon;
        security.enableWrappers = false;
      };

  # #1307: the generated-key vocabulary in one eval — every key
  # the module refuses in services.msksd.settings, spelled at
  # once, each refusal carrying the full message the module's
  # mapAttrsToList writes: the shared prefix, the key, and the
  # remedy the key's entry gives (the tool-path keys share the
  # null remedy's sentence). One frame per key pins the message
  # verbatim, so a reworded, weakened, or dropped remedy fails
  # its frame by name.
  allGeneratedKeys = {
    services.msksd = daemon // {
      settings = {
        state_dir = "/srv/msksd";
        host = "0.0.0.0";
        port = 9;
        socket = "/tmp/other.sock";
        socket_group = "wheel";
        cloud_hypervisor = "/usr/bin/cloud-hypervisor";
        qemu_img = "/usr/bin/qemu-img";
        mkfs_ext4 = "/usr/sbin/mkfs.ext4";
        resize2fs = "/usr/sbin/resize2fs";
        e2fsck = "/usr/sbin/e2fsck";
        mkisofs = "/usr/bin/mkisofs";
        conntrack_tool = "/usr/bin/conntrack";
        egress_enabled = false;
        egress_uplink = "eth9";
        ip_tool = "/usr/sbin/ip";
        nft_tool = "/usr/sbin/nft";
        virtiofsd = "/usr/libexec/virtiofsd";
        virtiofsd_as = "/usr/local/libexec/msks/virtiofsd-as";
      };
    };
  };
  # One eval, one assertion list: every key frame reads it, and
  # the count frame holds the shape the eval pins — a key the
  # module dropped, or one that stopped being refused, fails here
  # before any message matching runs. The addition direction
  # stays open: a key the module adds refuses only once an
  # operator spells it, which this eval cannot know to do.
  allGeneratedRefusals = (evalConfig allGeneratedKeys).assertions;
  generatedRefusalCount = lib.length (
    lib.filter (a: !a.assertion) allGeneratedRefusals
  );
  keyRefused =
    key: remedy:
    lib.any (
      a:
      !a.assertion
      &&
        builtins.match ".*settings.${key} is generated by the module — ${remedy}.*" a.message
        != null
    ) allGeneratedRefusals;

  # The reads the frames share. Package names compare as strings:
  # the enabled eval's PATH must carry the exact package the unit
  # execs (`.name`, not toString: a name carries no context, so
  # the check's inputs stay small). The exec and yaml reads come
  # off the same strings the old check grepped: the generated
  # settings file is the path after the last `--config `, and the
  # client file the etc entry's source. pinnedOut is #1289's
  # provenance pin: the ExecStart names the flake's pinned build
  # by its store path, so a regression that swaps the default
  # back to a host-composed wheel fails the guard.
  execOf = c: toString c.systemd.services.msksd.serviceConfig.ExecStart;
  execPreOf =
    c: toString (c.systemd.services.msksd.serviceConfig.ExecStartPre or "");
  envFilesOf =
    c: toString (c.systemd.services.msksd.serviceConfig.EnvironmentFile or "");
  cfgOf = c: lib.last (lib.splitString " --config " (execOf c));
  clientCfgOf = c: toString (c.environment.etc."msks/msks.yaml".source or "");
  cfgDirOf = c: c.environment.sessionVariables.MSKSC_CONFIG_DIR or "";
  pathOf = c: map (p: p.name) c.environment.systemPackages;
  hasTun = c: builtins.any (m: m == "tun") c.boot.kernelModules;
  pkgOn = on.services.msksd.package.name;
  pinnedOut = toString packages.${system}.msksd;
  capsOf = c: toString c.systemd.services.msksd.serviceConfig.AmbientCapabilities;
  bsetOf =
    c: toString c.systemd.services.msksd.serviceConfig.CapabilityBoundingSet;
  suppGroupsOf =
    c: toString c.systemd.services.msksd.serviceConfig.SupplementaryGroups;
  runtimeDirOf =
    c: toString (c.systemd.services.msksd.serviceConfig.RuntimeDirectory or "");
  helperThree = "CAP_SETGID CAP_SETPCAP CAP_SETUID";
  wrapper = on.security.wrappers.msks-virtiofsd-as;
  virtiofsdBin = "${pkgs.virtiofsd}/bin/virtiofsd";
  helperPath = "${on.security.wrapperDir}/msks-virtiofsd-as";
  virtiofsdBinPinned = "${pkgs.hello}/bin/virtiofsd";
  # The unit-carrying evals whose generated files must spell the
  # share daemon's two keys (#1254, #1260): the host's virtiofsd
  # binary — the same package the wrapper's helper compiles in as
  # its exec target, so the daemon's coherence probe passes — and
  # the path security.wrappers installs the wrapper at. The
  # virtiofsdPinned eval stays out by design: its virtiofsd is
  # the stand-in's, and its own guard carries that binary
  # instead. The unit's PATH carries neither directory, so a bare
  # name in either key fails a share's start.
  unitCarrying = [
    [
      "on"
      on
    ]
    [
      "off"
      off
    ]
    [
      "socketed"
      socketed
    ]
    [
      "both"
      both
    ]
    [
      "auto"
      auto
    ]
    [
      "tcp-alone"
      tcpAlone
    ]
    [
      "tcp-opt-in"
      tcpOptIn
    ]
    [
      "shared"
      shared
    ]
    [
      "layered"
      layered
    ]
    [
      "scalar"
      scalar
    ]
    [
      "nulled"
      nulled
    ]
    [
      "both-private"
      bothPrivate
    ]
    [
      "opted-out"
      optedOut
    ]
    [
      "pinned"
      pinned
    ]
    [
      "fw-iptables"
      fwIpt
    ]
    [
      "fw-nftables"
      fwNft
    ]
    [
      "fw-off-nftables"
      offNft
    ]
  ];

  # The frame constructors. Each takes the guard row's name at
  # flattening; the fields are the kinds the check's script
  # dispatches on.
  ok = message: cond: {
    kind = "assert";
    inherit message;
    ok = cond;
  };
  line = message: file: text: {
    kind = "line";
    inherit file text message;
    present = true;
    regex = false;
  };
  noLine = message: file: text: {
    kind = "line";
    inherit file text message;
    present = false;
    regex = false;
  };
  noPattern = message: file: text: {
    kind = "line";
    inherit file text message;
    present = false;
    regex = true;
  };
  value = message: file: key: expected: {
    kind = "value";
    inherit
      file
      key
      expected
      message
      ;
  };
  nonempty = message: file: {
    kind = "nonempty";
    inherit file message;
  };

  # The table. One row per guard behavior; the row's checks are
  # the frames its guard asserts.
  guards = [
    {
      # #231: both egress branches of the module evaluate, the
      # unit exists, and the capability grant follows the branch.
      # #1289: the default package's provenance — the unit execs
      # the flake's pinned build, by store path.
      name = "egress-units";
      checks = [
        (ok "msksd unit missing in an egress branch" (
          execOf on != "" && execOf off != ""
        ))
        (ok "the default package is not the flake's pinned build (execStart: ${execOf on})" (
          lib.hasPrefix "${pinnedOut}/bin/msksd " (execOf on)
        ))
      ];
    }
    {
      # #1254, #1255: the bounding set is the ambient set plus
      # the three the setuid owner-exec helper needs to become
      # the share's owner (CAP_SETGID, CAP_SETPCAP, CAP_SETUID)
      # on every socket host (the default; on, off, socketed,
      # both), and the ambient set alone on a TCP-only host; the
      # ambient set never carries one of the three. The egress
      # branch loads tun and turns ip_forward on, and the
      # vsock-only branch leaves both alone.
      name = "capabilities";
      checks = [
        (ok "egress branch lost CAP_NET_ADMIN" (
          lib.hasInfix "CAP_NET_ADMIN" (capsOf on)
        ))
        (ok "egress branch lost CAP_NET_BIND_SERVICE (the stack binds DHCP 67 and DNS 53)" (
          lib.hasInfix "CAP_NET_BIND_SERVICE" (capsOf on)
        ))
        (ok "vsock-only branch kept an egress capability" (
          !(
            lib.hasInfix "CAP_NET_ADMIN" (capsOf off)
            || lib.hasInfix "CAP_NET_BIND_SERVICE" (capsOf off)
          )
        ))
        (ok
          "the default socket host's bounding set is not the ambient set plus the helper's three"
          (bsetOf on == capsOf on + " " + helperThree)
        )
        (ok "the egress-off socket host's bounding set is not the helper's three alone"
          (bsetOf off == helperThree)
        )
        (ok "a TCP-only host's bounding set is not its ambient set" (
          bsetOf tcpAlone == capsOf tcpAlone
        ))
        (ok
          "the socketed bounding set is not the ambient set plus CAP_SETGID CAP_SETPCAP CAP_SETUID — the owner-exec helper cannot become the share's owner"
          (
            bsetOf socketed == (
              if capsOf socketed == "" then
                helperThree
              else
                capsOf socketed + " " + helperThree
            )
          )
        )
        (ok
          "the both branch's bounding set is not the ambient set plus the helper's three"
          (bsetOf both == capsOf both + " " + helperThree)
        )
        (ok "the daemon holds a helper capability ambient" (
          lib.all
            (
              a:
              !(
                lib.hasInfix "CAP_SETGID" a
                || lib.hasInfix "CAP_SETPCAP" a
                || lib.hasInfix "CAP_SETUID" a
              )
            )
            [
              (capsOf on)
              (capsOf off)
              (capsOf socketed)
              (capsOf both)
              (capsOf tcpAlone)
            ]
        ))
        (ok "egress branch missing the tun module" (hasTun on))
        (ok "vsock-only branch loads the egress modules" (!hasTun off))
        (ok "egress branch lost ip_forward" (
          toString (on.boot.kernel.sysctl."net.ipv4.ip_forward" or "") == "1"
        ))
      ];
    }
    {
      # #1087: the owner-exec wrapper — setuid-root and
      # root:msksd, the exact privilege contract the daemon's
      # owner-tracked shares exec through. #1256: the wrapper
      # service composes one chmod string (u+s,g-s,<permissions>),
      # and a `u=` clause in the permissions clears the setuid
      # bit the u+s sets — the landed mode, not the option, is
      # what the daemon's helper exec needs.
      name = "wrapper";
      checks = [
        (ok "msks-virtiofsd-as wrapper is not setuid" wrapper.setuid)
        (ok "msks-virtiofsd-as wrapper is not group msksd" (wrapper.group == "msksd"))
        (ok
          "msks-virtiofsd-as wrapper permissions use a u= clause, which clears the setuid bit at install (land 4750 with u+rwx,g+rx)"
          (wrapper.permissions == "u+rwx,g+rx")
        )
        (ok "msks-virtiofsd-as wrapper has no source" (toString wrapper.source != ""))
      ];
    }
    {
      # #796: enabling puts the daemon package on the system PATH,
      # and the disabled module contributes nothing to it. The
      # inert PATH is not empty — a minimal NixOS config carries
      # its own defaults — so inertness means no msks derivation
      # by name.
      name = "system-path";
      checks = [
        (ok "enabled branch lost the msksd package on the system PATH" (
          builtins.elem pkgOn (pathOf on)
        ))
        (ok "inert branch put the msks package on the system PATH" (
          !(lib.any (p: lib.hasInfix "-msks-" p) (pathOf inert))
        ))
      ];
    }
    {
      # #1255: the default branch — the bare enable (auto) —
      # serves the socket alone, shared with the msks access
      # group (#1080's shape): the yaml carries the socket path
      # and socket_group and TCP's empty disable spelling, the
      # unit claims /run/msks and the msks group beside kvm, and
      # the client file carries the socket alone. The file is
      # pkgs.formats.yaml's block style (#801): one `key: value`
      # line per key, an empty string as two single quotes.
      name = "listener-default";
      checks = [
        (line "default branch serves TCP — host must be empty in msksd.yaml"
          (cfgOf auto)
          "host: ''"
        )
        (line "default branch lost the socket path in msksd.yaml" (cfgOf auto)
          "socket: /run/msks/msksd.sock"
        )
        (line "default branch lost socket_group: msks in msksd.yaml" (cfgOf auto)
          "socket_group: msks"
        )
        (ok "default branch lost RuntimeDirectory=msks for the socket" (
          runtimeDirOf auto == "msks"
        ))
        (ok
          "default branch lost the msks group in SupplementaryGroups (got: ${suppGroupsOf auto})"
          (suppGroupsOf auto == "kvm msks")
        )
        (line "the bare enable's client file lost the socket path" (clientCfgOf auto)
          "socket: /run/msks/msksd.sock"
        )
        (line "default branch lost egress_enabled in msksd.yaml" (cfgOf auto)
          "egress_enabled: true"
        )
        (noPattern "egress.uplink null wrote egress_uplink into msksd.yaml" (cfgOf auto)
          "egress_uplink: .*"
        )
      ];
    }
    {
      # #1255: the socket turned off, TCP alone — the pre-#1255
      # default. The address is back, the socket key is the empty
      # disable spelling, the default group leaves no trace (no
      # socket_group, kvm alone in SupplementaryGroups, no
      # /run/msks), and the client file points at TCP.
      name = "listener-tcp-alone";
      checks = [
        (line "tcp.enable never reached msksd.yaml as the listen address"
          (cfgOf tcpAlone)
          "host: 127.0.0.1"
        )
        (line "socket.enable = false left the socket bound in msksd.yaml"
          (cfgOf tcpAlone)
          "socket: ''"
        )
        (noPattern "the default socket.group wrote socket_group with the socket off"
          (cfgOf tcpAlone)
          "socket_group: .*"
        )
        (ok
          "the default socket.group joined SupplementaryGroups with the socket off (got: ${suppGroupsOf tcpAlone})"
          (suppGroupsOf tcpAlone == "kvm")
        )
        (ok "socket.enable = false still claimed RuntimeDirectory" (
          runtimeDirOf tcpAlone == ""
        ))
        (line "the TCP-alone branch's client file lost the url default"
          (clientCfgOf tcpAlone)
          "url: https://127.0.0.1:8660"
        )
        (line "the TCP-alone branch's client file lost the cafile default"
          (clientCfgOf tcpAlone)
          "cafile: /var/lib/msksd/msks-ca.pem"
        )
        (noPattern "the TCP-alone branch's client file points at the socket"
          (clientCfgOf tcpAlone)
          "socket: .*"
        )
      ];
    }
    {
      # #1255: TCP opted in beside the default socket — the one
      # shape a remote-serving host's same-host users depend on:
      # the default group keeps sharing it (socket_group in the
      # yaml, msks beside kvm in the unit).
      name = "listener-tcp-opt-in";
      checks = [
        (line "tcp.enable beside the socket lost the listen address in msksd.yaml"
          (cfgOf tcpOptIn)
          "host: 127.0.0.1"
        )
        (line "tcp.enable beside the socket dropped the socket path from msksd.yaml"
          (cfgOf tcpOptIn)
          "socket: /run/msks/msksd.sock"
        )
        (line "tcp.enable beside the socket dropped socket_group: msks from msksd.yaml"
          (cfgOf tcpOptIn)
          "socket_group: msks"
        )
        (ok
          "tcp.enable beside the socket dropped the msks group from SupplementaryGroups (got: ${suppGroupsOf tcpOptIn})"
          (suppGroupsOf tcpOptIn == "kvm msks")
        )
      ];
    }
    {
      # #799, #1255: the socketed branch — a group of the
      # operator's own naming: the empty host, the share, and
      # /run/msks all follow it.
      name = "listener-socketed";
      checks = [
        (line "socketed branch serves TCP — host must be empty in msksd.yaml"
          (cfgOf socketed)
          "host: ''"
        )
        (line "socketed branch lost the socket path in msksd.yaml" (cfgOf socketed)
          "socket: /run/msks/msksd.sock"
        )
        (ok "socketed branch lost RuntimeDirectory=msks for the socket" (
          runtimeDirOf socketed == "msks"
        ))
        (ok "socket.group never created its group" (socketed.users.groups ? msksops))
        (ok "the unit lost the socket group in SupplementaryGroups" (
          builtins.elem "msksops" (lib.splitString " " (suppGroupsOf socketed))
        ))
        (line "socketed branch lost socket_group in msksd.yaml" (cfgOf socketed)
          "socket_group: msksops"
        )
        (line "the socketed branch's client file lost the socket path"
          (clientCfgOf socketed)
          "socket: /run/msks/msksd.sock"
        )
        (noPattern "the socketed branch's client file connects over TCP"
          (clientCfgOf socketed)
          "url: .*"
        )
      ];
    }
    {
      # #1255: the both-on shape — the default socket beside TCP.
      # A shared socket beside TCP carries the socket alone in
      # the client file (the listener a same-host client needs no
      # token for; the client's own tie-break otherwise sends
      # every user to the url and its token). A private socket
      # beside TCP — the group alone shares it, and without one
      # it serves the daemon user alone — leaves the TCP keys as
      # the defaults.
      name = "listener-both";
      checks = [
        (line "both branch lost the listen address in msksd.yaml" (cfgOf both)
          "host: 127.0.0.1"
        )
        (line "both branch lost the socket path in msksd.yaml" (cfgOf both)
          "socket: /run/msks/msksd.sock"
        )
        (line "the both branch's client file lost the socket path" (clientCfgOf both)
          "socket: /run/msks/msksd.sock"
        )
        (noPattern "the shared-socket both branch's client file points at TCP"
          (clientCfgOf both)
          "url: .*|cafile: .*"
        )
        (line "the private-socket both branch's client file lost the url default"
          (clientCfgOf bothPrivate)
          "url: https://127.0.0.1:8660"
        )
        (line "the private-socket both branch's client file lost the cafile default"
          (clientCfgOf bothPrivate)
          "cafile: /var/lib/msksd/msks-ca.pem"
        )
        (noPattern "the private-socket both branch's client file points at the socket"
          (clientCfgOf bothPrivate)
          "socket: .*"
        )
      ];
    }
    {
      # #801: the yaml-typed layers. The server file carries the
      # list, the list of mappings, the int, the float, and the
      # bool, under the yaml's own spellings, beside the module's
      # generated keys. A scalar through settings reaches the
      # server file the same way, and a null layer leaves the
      # generated keys and the client file in place.
      name = "settings-layer";
      checks = [
        (line "settings.seed_images never reached msksd.yaml" (cfgOf layered)
          "seed_images:"
        )
        (line "seed_images lost its list entry in msksd.yaml" (cfgOf layered)
          "- /var/lib/msksd/seeds/debian-trixie.tar"
        )
        (line "settings.llm_models never reached msksd.yaml" (cfgOf layered)
          "llm_models:"
        )
        (line "llm_models lost its mapping entries in msksd.yaml" (cfgOf layered)
          "- litellm_params:"
        )
        (line "llm_models lost its nested mapping in msksd.yaml" (cfgOf layered)
          "    model: openai/gpt-4o"
        )
        (line "settings int never reached msksd.yaml" (cfgOf layered)
          "storage_warn_pct: 85"
        )
        (line "settings float never reached msksd.yaml" (cfgOf layered)
          "egress_dns_timeout_s: 2.5"
        )
        (line "settings bool never reached msksd.yaml" (cfgOf layered) "nested: true")
        (line
          "settings dropped the socket path, a module-generated key, from msksd.yaml"
          (cfgOf layered)
          "socket: /run/msks/msksd.sock"
        )
        (line "a scalar through services.msksd.settings never reached msksd.yaml"
          (cfgOf scalar)
          "storage_warn_pct: 90"
        )
        (line "a null settings layer dropped a generated key from msksd.yaml"
          (cfgOf nulled)
          "socket: /run/msks/msksd.sock"
        )
        (nonempty "a null settings layer dropped the client file" (clientCfgOf nulled))
      ];
    }
    {
      # #801, #1255: the client layer under the daemon — the
      # listener fed in as defaults (the socket alone under the
      # default branch; url and cafile where TCP serves and no
      # socket is shared), the operator's keys merging over them
      # (the layered branch keeps the default socket beside its
      # own token_file and alias), and no MSKSC_CONFIG_DIR: the
      # client layers /etc/msks/msks.yaml under the user's own
      # file (#1224). The client-only branch carries its own file
      # and the package on PATH with no unit; the opt-out under a
      # daemon drops the file and the PATH entry; the inert branch
      # contributes neither.
      name = "client-layer";
      checks = [
        (nonempty "the enabled branch renders no /etc/msks/msks.yaml" (clientCfgOf on))
        (line "the daemon's socket never reached /etc/msks/msks.yaml as the default"
          (clientCfgOf on)
          "socket: /run/msks/msksd.sock"
        )
        (noPattern "the default branch's client file points at TCP" (clientCfgOf on)
          "url: .*|cafile: .*"
        )
        (nonempty "programs.msks.settings rendered no /etc/msks/msks.yaml" (
          clientCfgOf layered
        ))
        (line
          "the operator's programs.msks.settings dropped the listener's socket default"
          (clientCfgOf layered)
          "socket: /run/msks/msksd.sock"
        )
        (line "programs.msks.settings.token_file never reached /etc/msks/msks.yaml"
          (clientCfgOf layered)
          "token_file: /etc/msks/token"
        )
        (line "programs.msks.settings.daemons never reached /etc/msks/msks.yaml"
          (clientCfgOf layered)
          "    url: https://hv-1.lab.example.com:8660"
        )
        (ok
          "the module sets MSKSC_CONFIG_DIR, which hides every user's own ~/.config/msks/msks.yaml over the system file (#1224)"
          (cfgDirOf on == "")
        )
        (ok "the daemon's client layer lost the daemon's package default" (
          on.programs.msks.package.name == pkgOn
        ))
        (ok "a pinned daemon package never reached the client layer's default" (
          pinned.programs.msks.package.name == pkgs.hello.name
        ))
        (nonempty "a null programs.msks.settings rendered no /etc/msks/msks.yaml" (
          clientCfgOf clientNulled
        ))
        (ok "the client-only branch grew an msksd unit" (
          toString (clientOnly.systemd.services.msksd.serviceConfig.ExecStart or "") == ""
        ))
        (ok "the client-only branch lost the msks package on the system PATH" (
          builtins.elem pkgOn (pathOf clientOnly)
        ))
        (line "the client-only branch's url never reached /etc/msks/msks.yaml"
          (clientCfgOf clientOnly)
          "url: https://hv-1.lab.example.com:8660"
        )
        (line "the client-only branch's token_file never reached /etc/msks/msks.yaml"
          (clientCfgOf clientOnly)
          "token_file: /etc/msks/token"
        )
        (ok
          "the client-only branch sets MSKSC_CONFIG_DIR, which hides every user's own ~/.config/msks/msks.yaml over the system file (#1224)"
          (cfgDirOf clientOnly == "")
        )
        (ok "the opted-out branch lost the msksd unit" (execOf optedOut != ""))
        (ok "the opted-out branch contributed /etc/msks/msks.yaml" (
          clientCfgOf optedOut == ""
        ))
        (ok "the opted-out branch contributed MSKSC_CONFIG_DIR" (
          cfgDirOf optedOut == ""
        ))
        (ok "the opted-out branch put the msks package on the system PATH" (
          !(lib.any (p: lib.hasInfix "-msks-" p) (pathOf optedOut))
        ))
        (ok "the inert branch contributed /etc/msks/msks.yaml" (
          clientCfgOf inert == ""
        ))
        (ok "the inert branch contributed MSKSC_CONFIG_DIR" (cfgDirOf inert == ""))
      ];
    }
    {
      # #801, #1295: the uplink left to the unit. The bare enable
      # resolves it at each start: ExecStart names the daemon
      # directly (the same line every branch carries), ExecStartPre
      # writes the environment file the unit reads — the leading
      # dash tolerates the file's absence at the pre-start's own
      # spawn, before it has written it — and the generated file
      # carries no egress_uplink key (the layer's own fallback is
      # the appliance's eth0). The operator's name and egress off
      # keep the bare unit (no ExecStartPre, no generated
      # EnvironmentFile), and the yaml carries the name in the
      # first case. The socket-off shape claims the runtime
      # directory by the resolver alone, and the operator's own
      # environmentFile composes before the resolver's — a later
      # file's setting wins, so the resolved device keeps the
      # precedence the resolver's export held.
      name = "uplink-resolver";
      checks = [
        (ok "egress.uplink null execs the daemon through a wrapper, not directly" (
          lib.hasPrefix "${pinnedOut}/bin/msksd " (execOf auto)
        ))
        (ok "the bare enable's ExecStartPre is not the uplink resolver" (
          lib.hasSuffix "-msksd-uplink-resolver /run/msks/egress-uplink" (execPreOf auto)
        ))
        (ok "the bare enable's ExecStartPre carries a command modifier (-, +, !, !!), not the plain script" (
          lib.hasPrefix "/nix/store/" (execPreOf auto)
        ))
        (line "the resolver does not write the MSKSD_EGRESS_UPLINK line" (lib.head (
          lib.splitString " " (execPreOf auto)
        )) "printf 'MSKSD_EGRESS_UPLINK=%s\\n' \"$dev\" > \"$1\"")
        (ok "the unit does not read the resolver's environment file" (
          envFilesOf auto == "-/run/msks/egress-uplink"
        ))
        (line "the operator's egress.uplink never reached msksd.yaml" (cfgOf on)
          "egress_uplink: eno4"
        )
        (ok "an explicit egress.uplink still runs the resolver" (
          execPreOf on == "" && envFilesOf on == ""
        ))
        (ok "egress off runs the resolver" (
          execPreOf off == "" && envFilesOf off == ""
        ))
        (ok "the socket-off bare enable runs no uplink ExecStartPre" (
          lib.hasSuffix "-msksd-uplink-resolver /run/msks/egress-uplink" (
            execPreOf resolverAlone
          )
        ))
        (ok "the socket-off bare enable's ExecStartPre carries a command modifier (-, +, !, !!), not the plain script" (
          lib.hasPrefix "/nix/store/" (execPreOf resolverAlone)
        ))
        (ok
          "the socket-off bare enable claims no runtime directory for the environment file"
          (runtimeDirOf resolverAlone == "msks")
        )
        (ok "the socket-off bare enable reads no environment file" (
          envFilesOf resolverAlone == "-/run/msks/egress-uplink"
        ))
        (ok "the resolver's environment file displaced the operator's secrets file" (
          envFilesOf envfiled == "/etc/msks/env -/run/msks/egress-uplink"
        ))
      ];
    }
    {
      # #801: the access group. Enable alone creates msks, the
      # inert branch contributes none, the operators named join
      # it, and a socket shared with it joins the unit's
      # SupplementaryGroups and the yaml's socket_group.
      name = "access-group";
      checks = [
        (ok "services.msksd.enable creates no msks group" (on.users.groups ? msks))
        (ok "the inert branch contributed an msks group" (!(inert.users.groups ? msks)))
        (ok "services.msksd.operators never reached the msks group's members" (
          builtins.elem "alice" shared.users.groups.msks.members
        ))
        (ok "socket.group = msks never reached the unit's SupplementaryGroups" (
          builtins.elem "msks" (lib.splitString " " (suppGroupsOf shared))
        ))
        (line "socket.group = msks never reached msksd.yaml" (cfgOf shared)
          "socket_group: msks"
        )
      ];
    }
    {
      # #801: the host firewall passes the taps (msks- plus ten
      # hex characters) under both backends, and nothing with
      # egress off: the iptables backend trusts the prefix, the
      # nftables backend takes the input and forward rules.
      name = "host-firewall";
      checks = [
        (ok "the iptables backend trusts no msks-+ tap prefix" (
          builtins.elem "msks-+" fwIpt.networking.firewall.trustedInterfaces
        ))
        (ok "the iptables backend carries nftables rules" (
          fwIpt.networking.firewall.extraInputRules
          + fwIpt.networking.firewall.extraForwardRules == ""
        ))
        (ok "the nftables backend trusts the wildcard as a name" (
          !(builtins.elem "msks-+" fwNft.networking.firewall.trustedInterfaces)
        ))
        (ok "the nftables backend passes no msks-* tap input" (
          fwNft.networking.firewall.extraInputRules == "iifname \"msks-*\" accept"
        ))
        (ok "the nftables backend passes no msks-* tap forward" (
          fwNft.networking.firewall.extraForwardRules == "iifname \"msks-*\" accept"
        ))
        (ok "egress off trusts the tap prefix under iptables" (
          !(builtins.elem "msks-+" off.networking.firewall.trustedInterfaces)
        ))
        (ok "egress off passes the taps under nftables" (
          offNft.networking.firewall.extraInputRules
          + offNft.networking.firewall.extraForwardRules == ""
        ))
      ];
    }
    {
      # The refusals (#801, #1254, #1255, #1260): a
      # module-generated key under settings, a path value in the
      # client layer, a TLS pair with the socket alone, the two
      # helper keys under settings. #1307: the five module-level
      # refusals no row pinned — the state directory, the config
      # that serves nothing, the firewall without its listener,
      # the socket group named after the daemon's own, and the
      # socket without wrappers.
      name = "refusals";
      checks = [
        (ok "a module-generated key under services.msksd.settings was not refused" refused)
        (ok "a TLS pair under services.msksd.settings with the socket alone was not refused" tlsRefused)
        (ok "a TLS pair under services.msksd.settings with TCP on was refused" tlsAllowed)
        (ok "a Nix path value in programs.msks.settings was not refused" pathRefused)
        (ok "services.msksd.settings.virtiofsd_as was not refused" helperRefused)
        (ok "services.msksd.settings.virtiofsd was not refused" virtiofsdRefused)
        (ok "a stateDir away from /var/lib/msksd was not refused" stateDirRefused)
        (ok "a config with neither listener on was not refused" noListenerRefused)
        (ok "openFirewall without tcp.enable was not refused" fwWithoutTcpRefused)
        (ok "socket.group = msksd, the daemon's own group, was not refused" groupMsksdRefused)
        (ok "the socket without security.enableWrappers was not refused" noWrappersRefused)
      ];
    }
    {
      # #1307: the generated-key vocabulary — every key the module
      # refuses in services.msksd.settings, one frame per key
      # matching the message's text: the shared prefix, the key,
      # and the remedy its generatedKeys entry spells. A reworded
      # or dropped remedy fails its frame by name; the count frame
      # fails a vocabulary that shrank or stopped refusing.
      name = "generated-key-vocabulary";
      checks = [
        (ok
          "the generated-key vocabulary changed shape — ${toString generatedRefusalCount} refusals fired where the module's 18 keys should"
          (generatedRefusalCount == 18)
        )
      ]
      ++
        map
          (
            { key, remedy }:
            ok "services.msksd.settings.${key}'s refusal message drifted or stopped firing" (
              keyRefused key remedy
            )
          )
          [
            {
              key = "state_dir";
              remedy = "the unit owns it through StateDirectory, fixed at /var/lib/msksd.";
            }
            {
              key = "host";
              remedy = "set services.msksd.listenAddress, with services.msksd.tcp.enable, instead.";
            }
            {
              key = "port";
              remedy = "set services.msksd.port instead.";
            }
            {
              key = "socket";
              remedy = "set services.msksd.socket.enable instead.";
            }
            {
              key = "socket_group";
              remedy = "set services.msksd.socket.group instead.";
            }
            {
              key = "cloud_hypervisor";
              remedy = "set services.msksd.cloudHypervisor instead.";
            }
            {
              key = "qemu_img";
              remedy = "the module pins this tool path to the host's packages, and no option overrides it.";
            }
            {
              key = "mkfs_ext4";
              remedy = "the module pins this tool path to the host's packages, and no option overrides it.";
            }
            {
              key = "resize2fs";
              remedy = "the module pins this tool path to the host's packages, and no option overrides it.";
            }
            {
              key = "e2fsck";
              remedy = "the module pins this tool path to the host's packages, and no option overrides it.";
            }
            {
              key = "mkisofs";
              remedy = "the module pins this tool path to the host's packages, and no option overrides it.";
            }
            {
              key = "conntrack_tool";
              remedy = "the module pins this tool path to the host's packages, and no option overrides it.";
            }
            {
              key = "egress_enabled";
              remedy = "set services.msksd.egress.enable instead.";
            }
            {
              key = "egress_uplink";
              remedy = "set services.msksd.egress.uplink instead.";
            }
            {
              key = "ip_tool";
              remedy = "the module pins this tool path to the host's packages, and no option overrides it.";
            }
            {
              key = "nft_tool";
              remedy = "the module pins this tool path to the host's packages, and no option overrides it.";
            }
            {
              key = "virtiofsd";
              remedy = "set services.msksd.virtiofsd instead.";
            }
            {
              key = "virtiofsd_as";
              remedy = "the module installs the helper through security.wrappers.msks-virtiofsd-as and points this key at the wrapper's path.";
            }
          ];
    }
    {
      # #1254, #1260: the share daemon's two keys as the
      # generated file must spell them, on every unit-carrying
      # eval — the host's virtiofsd binary and the wrapper's
      # install path. The format wraps a value past its line
      # width onto an indented line under the key, which an exact
      # line grep cannot read: the value frames print a key's
      # value from either shape. A module that drops either key
      # fails a share's start (the unit's PATH carries neither
      # directory).
      name = "share-daemon-keys";
      checks = lib.concatLists (
        map (
          pair:
          let
            cfg = cfgOf (builtins.elemAt pair 1);
          in
          [
            (value "${builtins.head pair} does not pin the host's virtiofsd in msksd.yaml"
              cfg
              "virtiofsd"
              virtiofsdBin
            )
            (value
              "${builtins.head pair} does not name the msks-virtiofsd-as wrapper in msksd.yaml"
              cfg
              "virtiofsd_as"
              helperPath
            )
          ]
        ) unitCarrying
      );
    }
    {
      # #1274: the seeding branch. The option's packages and the
      # settings layer's own list compose — the layer's path
      # string keeps its place, the option's store path joins it —
      # and default_image carries the option's package alone. The
      # refusal evals pin the one-owner rule for the designation
      # and the list shape beside the option.
      name = "seeding";
      checks = [
        (line
          "the settings layer's seed_images entry lost its place in the composed list"
          (cfgOf seeded)
          "- /var/lib/msksd/seeds/fedora.tar"
        )
        (line "services.msksd.seedImages never reached msksd.yaml's seed_images"
          (cfgOf seeded)
          "- ${toString pkgs.hello}"
        )
        (value "services.msksd.defaultImage never reached msksd.yaml's default_image"
          (cfgOf seeded)
          "default_image"
          (toString pkgs.hello)
        )
        (ok "services.msksd.defaultImage beside settings.default_image was not refused" seedDefaultRefused)
        (ok "a non-list settings.seed_images beside services.msksd.seedImages was not refused" seedListRefused)
      ];
    }
    {
      # #1260: the virtiofsd pin — a stand-in package set through
      # the option reaches both mount keys through the generated
      # file: virtiofsd names the stand-in's binary (the helper
      # derivation's passthru, the same string the binary compiles
      # in as its exec target — the one the daemon's cross-owner
      # start compares with its own resolved binary), and
      # virtiofsd_as stays the wrapper's path, the pair the pin
      # must not disturb. Plain evaluation (#1294): the frames
      # read the file, and nothing builds or runs the helper.
      name = "virtiofsd-pin";
      checks = [
        (value "services.msksd.virtiofsd never reached msksd.yaml's virtiofsd"
          (cfgOf virtiofsdPinned)
          "virtiofsd"
          virtiofsdBinPinned
        )
        (value "the pinned virtiofsd branch lost the wrapper path in msksd.yaml"
          (cfgOf virtiofsdPinned)
          "virtiofsd_as"
          helperPath
        )
      ];
    }
  ];

  # The flattened frames: each frame carries its guard's name,
  # and the check derivation's env carries this list as JSON.
  frames = lib.concatLists (
    map (g: map (f: f // { inherit (g) name; }) g.checks) guards
  );
in
{
  inherit frames;
}
