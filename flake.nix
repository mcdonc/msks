{
  description = "msks: workspaces as microvms — the msksd package and its NixOS module";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/e21fec321d73511849707a7585e4ea155ee4bf40";

  outputs =
    {
      self,
      nixpkgs,
    }:
    let
      # The supported hosts (#1273): every packages and checks
      # output keys over these two systems, so an aarch64 NixOS
      # host pins msks.packages.aarch64-linux.msksd the way an
      # x86_64 host pins its own, and CI runs the module's
      # evaluation check on a matching arm64 runner. The
      # per-system body below (the package set, the wheel, the
      # module evals, the checks) evaluates once per system, and
      # a flake output forces only the system it is addressed
      # by. The guests, the wheel, and the release assets already
      # build per arch (#821, #635, #537), and the certifi gate
      # resolves against each system's package set the same way.
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forSystems = f: nixpkgs.lib.genAttrs systems f;
      perSystem =
        system:
        let
          floor = import ./nix/certifi-floor.nix;
          basePkgs = import nixpkgs {
            inherit system;
            config = { };
          };
          # certifi above the pinned nixpkgs while the pin sits below
          # the pyproject floor (#606): the overlay applies only while
          # the pinned set needs it (#785) — a set that already clears
          # the floor keeps its own certifi, and the python closure
          # comes from the binary cache — and nix/certifi-gate.nix
          # names a composed set that misses the floor at eval time.
          pkgs = import ./nix/certifi-gate.nix (
            if floor.metBy basePkgs then
              basePkgs
            else
              import nixpkgs {
                inherit system;
                config = { };
                overlays = [ (import ./nix/certifi-overlay.nix) ];
              }
          );
          msksd = pkgs.python314.pkgs.callPackage ./nix/msks-pkg.nix {
            textual = pkgs.python314.pkgs.callPackage ./nix/textual-pkg.nix { };
            litellm = pkgs.python314.pkgs.callPackage ./nix/litellm-pkg.nix { };
          };

          # The release artifacts (#537), the flake half of the devenv
          # outputs split: the same wheel builds, the same image
          # archives (Debian and NixOS flavors) — consumable with plain
          # nix (`nix build .#server`, `.#guest-image-debian`,
          # `.#guest-image-nixos`), no devenv in the environment. The
          # flake and devenv.lock pin the same nixpkgs revision, so each
          # attribute evaluates to the same derivation its
          # `devenv build outputs.<name>` twin builds.
          #
          # One closure for everything (#793): the wheel installs every
          # console script, so the server output carries the client CLI
          # in the daemon closure. There is no client-only build: two
          # buildPythonPackage derivations over the same wheel cannot
          # coexist in one environment (both would be pname "msks"),
          # and the lean install had no users — macOS installs the
          # wheel, a NixOS module host runs the daemon anyway.
          server = pkgs.python314.withPackages (_: [ msksd ]);
          guestImages = import ./nix/guest.nix { inherit pkgs; };
          guest-image-debian = guestImages.image-archive-debian;
          guest-image-nixos = guestImages.image-archive-nixos;

          # The owner-exec helper's module-shaped build (#1087, #1080
          # phase 2a): the same expression nix/module.nix builds into
          # security.wrappers.msks-virtiofsd-as — static musl, the
          # host's virtiofsd pinned as the exec target. Exposed for
          # the nix workflow's build gate. The release assets do not
          # build here: release.yml compiles them with each runner's
          # native gcc -static on the two runner architectures.
          virtiofsd-as = pkgs.pkgsStatic.callPackage ./nix/virtiofsd-as.nix {
            virtiofsd = pkgs.virtiofsd;
          };

          # Eval-only guards (#231): both egress branches of the module
          # evaluate, the unit exists, and the capability grant follows
          # the branch. #796 adds the PATH semantics: enabling puts the
          # daemon package on the system PATH, and the disabled module
          # contributes nothing to it. #801 adds the client half of the
          # module (programs.msks): a host that runs the client alone,
          # and the listener a daemon host feeds its own client. #1255
          # makes the shared socket the default listener, TCP opt-in.
          # The harness takes the whole module configuration, both
          # namespaces. Evaluated at flake-eval time, asserted in the
          # check's build.
          evalConfig =
            module-config:
            (import (pkgs.path + "/nixos") {
              inherit system;
              configuration =
                { ... }:
                {
                  # #1289: the module takes the flake's package set,
                  # exactly the shape nixosModules.msks applies below —
                  # the guards evaluate the module the way a
                  # consumer's host does.
                  imports = [
                    (import ./nix/module.nix { packages = self.packages; })
                  ];
                  fileSystems."/".device = "nodev";
                  fileSystems."/".fsType = "ext4";
                  boot.loader.grub.device = "nodev";
                }
                // module-config;
            }).config;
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
          # #801: the host firewall, per backend — the bare enable trusts the
          # taps under iptables and passes them under nftables; egress off
          # contributes nothing on either.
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
          # that serves remote clients. The yaml carries both listeners
          # and socket_group (the default group keeps sharing the socket
          # with TCP on), the unit keeps msks beside kvm, and the client
          # file keeps the socket (the shared socket is the listener a
          # same-host user needs no token for; its file is the default
          # branch's own store path, so the default branch's client greps
          # cover it).
          tcpOptIn = evalConfig {
            services.msksd = daemon // {
              tcp.enable = true;
            };
          };
          # #1255: the socket turned off, TCP alone — the pre-#1255
          # default. The default socket.group (msks) is a quiet no-op
          # with the socket off: no socket_group in the yaml, no msks
          # in SupplementaryGroups, no /run/msks, and the client file
          # points at TCP with url and cafile.
          tcpAlone = evalConfig {
            services.msksd = {
              enable = true;
              socket.enable = false;
              tcp.enable = true;
              egress.uplink = "eno4";
            };
          };
          # #801: a private socket beside TCP — socket.group null
          # shares it with no group, so the socket serves the daemon
          # user alone and the client's defaults point at TCP.
          bothPrivate = evalConfig {
            services.msksd = {
              enable = true;
              socket.group = null;
              tcp.enable = true;
              egress.uplink = "eno4";
            };
          };
          # #801: the uplink left to the unit — the bare enable, egress
          # on by default and no egress.uplink — the branch that runs
          # the daemon through the resolver script.
          auto = evalConfig {
            services.msksd.enable = true;
          };
          # #801, #1255: the access group — the operators named under
          # the daemon join msks, the socket shared with it by
          # default, the yaml carrying socket_group and the unit the
          # group.
          shared = evalConfig {
            services.msksd = {
              enable = true;
              operators = [ "alice" ];
            };
          };
          # #801: the settings layers — a settings list and a
          # list of mappings (the two shapes the scalar-only type
          # refused), an int, a float, and a bool beside them, and the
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
          # from the option. The stand-in package (the eval never
          # builds it for its own sake; the check's greps compare
          # strings) pins the composition: the layer's path entries
          # stay in the list, the option's store path sits beside them
          # (the order carries no daemon-side meaning; the check greps
          # presence), and default_image carries the option's alone.
          seeded = evalConfig {
            services.msksd = daemon // {
              seedImages = [ pkgs.hello ];
              defaultImage = pkgs.hello;
              settings.seed_images = [ "/var/lib/msksd/seeds/fedora.tar" ];
            };
          };
          # #1274: the one refusal the seeding adds — defaultImage and a
          # settings-layer default_image both name the image a bare
          # create boots, and the module refuses the pair at eval
          # instead of silently dropping one. The message match keeps
          # the eval exact (an unrelated failed assertion in the same
          # config would otherwise pass it); Nix's regex `.` spans the
          # message's newlines, so a multiline message matches the
          # same way a one-line one does.
          seedDefaultRefused =
            pkgs.lib.any
              (
                a:
                !a.assertion
                &&
                  builtins.match ".*defaultImage and services.msksd.settings.default_image.*" a.message
                  != null
              )
              (
                (evalConfig {
                  services.msksd = daemon // {
                    defaultImage = pkgs.hello;
                    settings.default_image = "/var/lib/msksd/seeds/nixos.tar";
                  };
                }).assertions
              );
          # #1274: the compose's own refusal — a scalar seed_images beside
          # the option would die inside the module's `++` with an error
          # naming neither spelling, so the assertion names both first.
          # The matched phrase sits on one line of the multiline message,
          # and Nix's regex `.` spans the message's other newlines.
          seedListRefused =
            pkgs.lib.any
              (
                a:
                !a.assertion
                &&
                  builtins.match ".*seed_images must be a list while services.msksd.seedImages is set.*" a.message
                  != null
              )
              (
                (evalConfig {
                  services.msksd = daemon // {
                    seedImages = [ pkgs.hello ];
                    settings.seed_images = "/var/lib/msksd/seeds/oops.tar";
                  };
                }).assertions
              );
          # #801: a host that runs the client alone — programs.msks, no
          # daemon: the client on PATH, its file in place, and no unit.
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
          # #801: the client layer opted out under a daemon — the unit
          # serves, and the client file and the PATH entry go.
          optedOut = evalConfig {
            services.msksd = daemon;
            programs.msks.enable = false;
          };
          # #801: the package wiring — a daemon host's client layer
          # follows a pinned daemon package. The pin is a stand-in
          # package (the eval never builds it; the check reads names).
          pinned = evalConfig {
            services.msksd = daemon // {
              package = pkgs.hello;
            };
          };
          # #1260: the virtiofsd pin — a stand-in package (the eval
          # itself never builds it) must reach both mount keys: the
          # generated file's virtiofsd and the helper the wrapper
          # installs, the one whose compile-time target the daemon's
          # cross-owner start compares against it. The check's build
          # builds the helper against the stand-in and runs it.
          virtiofsdPinned = evalConfig {
            services.msksd = daemon // {
              virtiofsd = pkgs.hello;
            };
          };
          # A scalar through the settings layer (#801): the file carries
          # the key, the way every scalar the v0.10.x type took still does.
          scalar = evalConfig {
            services.msksd = daemon // {
              settings.storage_warn_pct = 90;
            };
          };
          # The two refusals (#801) as negative evals: a false assertion
          # is a value here, not a throw, so the check reads the
          # assertion lists directly — a module-generated key under
          # settings, and a path value in the client layer — and forces
          # each refused message, so a message that throws fails here.
          refused = pkgs.lib.any (a: !a.assertion && builtins.isString a.message) (
            (evalConfig {
              services.msksd = daemon // {
                settings.port = 1;
              };
            }).assertions
          );
          # #1255: a TLS pair in the settings layer with the socket
          # alone (tcp.enable off) is refused at eval, naming the option —
          # the daemon would refuse the pair at startup, a restart loop
          # instead. The message match keeps the eval exact (an unrelated
          # failed assertion in the same config would otherwise pass it),
          # and tlsAllowed is the positive case: the same pair passes with
          # TCP on.
          tlsRefused =
            pkgs.lib.any
              (
                a:
                !a.assertion
                &&
                  builtins.match ".*tls_cert and tls_key need services.msksd.tcp.enable.*" a.message
                  != null
              )
              (
                (evalConfig {
                  services.msksd = daemon // {
                    settings.tls_cert = "/etc/msks/tls/cert.pem";
                  };
                }).assertions
              );
          tlsAllowed = pkgs.lib.all (a: a.assertion) (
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
          pathRefused = pkgs.lib.any (a: !a.assertion && builtins.isString a.message) (
            (evalConfig {
              programs.msks = {
                enable = true;
                settings.token_file = ./flake.nix;
              };
            }).assertions
          );
          # #1254: the helper's path is generated too — a
          # services.msksd.settings.virtiofsd_as is refused, its message
          # naming the wrapper the module installs (the per-key remedy
          # arm of the generated-keys message, beside the option-naming
          # arm `refused` covers).
          helperRefused = pkgs.lib.any (a: !a.assertion && builtins.isString a.message) (
            (evalConfig {
              services.msksd = daemon // {
                settings.virtiofsd_as = "/usr/local/libexec/msks/virtiofsd-as";
              };
            }).assertions
          );
          # #1260: the binary is an option now too — a
          # services.msksd.settings.virtiofsd is refused, its message
          # naming the option (the option-naming arm, `refused`'s own
          # shape; #1254's `helperRefused` beside it covers the
          # per-key-remedy arm).
          virtiofsdRefused =
            pkgs.lib.any (a: !a.assertion && builtins.isString a.message)
              (
                (evalConfig {
                  services.msksd = daemon // {
                    settings.virtiofsd = "/usr/libexec/virtiofsd";
                  };
                }).assertions
              );
          # A null layer (#801): the yaml type admits null, and the
          # module reads it as an unset layer — the generated keys stay,
          # and the client file still renders. (A null programs.msks
          # settings under a daemon is the type's own refusal: the
          # listener defaults are definitions of the same option.)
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
          hasTun = c: builtins.any (m: m == "tun") c.boot.kernelModules;
          # Package names compared as strings in the check's build:
          # the enabled eval's PATH must carry the exact package the
          # unit execs. The inert eval's PATH is not empty — a minimal
          # NixOS config carries its own defaults (systemd, sudo,
          # nixos-rebuild) — and inertness means the module adds no
          # msks derivation to it, so the assert matches the wheel's
          # package name instead of the whole list. `.name`, not
          # toString: a name carries no context, so the check's build
          # inputs stay the handful the ExecStart strings already
          # pulled in.
          pkgOn = on.services.msksd.package.name;
          # #1289: the provenance pin — the ExecStart names the flake's
          # pinned build by its store path, so a regression that swaps
          # the default back to a host-composed wheel fails here. The
          # toString carries the derivation into this check's inputs,
          # which execOn already did (the ExecStart string interpolates
          # the same derivation).
          pinnedOut = toString self.packages.${system}.msksd;
          pathOn = pkgs.lib.concatStringsSep " " (
            map (p: p.name) on.environment.systemPackages
          );
          pathInert = pkgs.lib.concatStringsSep " " (
            map (p: p.name) inert.environment.systemPackages
          );
        in
        {
          packages = {
            msksd = msksd;
            inherit
              server
              guest-image-debian
              guest-image-nixos
              virtiofsd-as
              ;
            default = msksd;
          };

          # The module's NixOS-host tests (#1256, #1269, #1270): the VM
          # lanes beside the eval check. host boots four NixOS VMs: the
          # module's default posture on one — the socket, egress on, a
          # workspace with a host share over the shared socket — the
          # egress-off branch on another, whose workspace boots NIC-less
          # with no egress machinery armed, and the egress uplink
          # resolver's two daemon-only shapes on the last pair (#1270):
          # one boots with a default route and its NAT masquerade names
          # the device the resolver picked, the other boots without one
          # and its unit refusal-loops until the route arrives;
          # host-tcp boots two: the module's
          # daemon serving the TCP listener alone on one, and a
          # client-only host (programs.msks, no daemon) connecting to it
          # on the other. nix/tests/host.nix and
          # nix/tests/host-tcp.nix own the shapes; the nixos-host
          # workflow runs both in CI, `nix build
          # .#checks.x86_64-linux.host` runs on any Linux host whose
          # /dev/kvm nests, and `nix build .#checks.x86_64-linux.host-tcp`
          # runs on any Linux build host: no workspace boots, no
          # nested KVM.
          checks = {
            host = import ./nix/tests/host.nix {
              inherit pkgs;
              packages = self.packages;
              guestArchive = guestImages.image-archive-debian;
            };

            host-tcp = import ./nix/tests/host-tcp.nix {
              inherit pkgs;
              packages = self.packages;
            };

            module =
              pkgs.runCommand "msks-module-eval-check"
                {
                  execOn = on.systemd.services.msksd.serviceConfig.ExecStart;
                  execOff = off.systemd.services.msksd.serviceConfig.ExecStart;
                  capsOn = on.systemd.services.msksd.serviceConfig.AmbientCapabilities;
                  capsOff = off.systemd.services.msksd.serviceConfig.AmbientCapabilities;
                  # #1254, #1255: the bounding set is the ambient set plus
                  # the three the setuid owner-exec helper needs to become
                  # the share's owner (CAP_SETGID, CAP_SETPCAP, CAP_SETUID)
                  # on every socket host (the default; on, off, socketed,
                  # both), and the ambient set alone on a TCP-only host
                  # (tcpAlone); the ambient set alone is the daemon's own
                  # capabilities on every branch.
                  capsSocketed =
                    socketed.systemd.services.msksd.serviceConfig.AmbientCapabilities;
                  capsBoth = both.systemd.services.msksd.serviceConfig.AmbientCapabilities;
                  capsTcpAlone =
                    tcpAlone.systemd.services.msksd.serviceConfig.AmbientCapabilities;
                  bsetOn = on.systemd.services.msksd.serviceConfig.CapabilityBoundingSet;
                  bsetOff = off.systemd.services.msksd.serviceConfig.CapabilityBoundingSet;
                  bsetSocketed =
                    socketed.systemd.services.msksd.serviceConfig.CapabilityBoundingSet;
                  bsetBoth = both.systemd.services.msksd.serviceConfig.CapabilityBoundingSet;
                  bsetTcpAlone =
                    tcpAlone.systemd.services.msksd.serviceConfig.CapabilityBoundingSet;
                  tunOn = pkgs.lib.boolToString (hasTun on);
                  tunOff = pkgs.lib.boolToString (hasTun off);
                  fwdOn = on.boot.kernel.sysctl."net.ipv4.ip_forward" or null;
                  # #799: the generated settings file, read from the
                  # store — the yaml the ExecStart names — pins the
                  # listener wiring per branch.
                  execSocketed = socketed.systemd.services.msksd.serviceConfig.ExecStart;
                  execBoth = both.systemd.services.msksd.serviceConfig.ExecStart;
                  execLayered = layered.systemd.services.msksd.serviceConfig.ExecStart;
                  # #1274: the seeding branch — the option's store paths
                  # composed with the settings layer's own list, the
                  # default image from the option, and the refusals when
                  # the settings layer spells a default beside the option
                  # or a non-list seed_images beside the option's entries.
                  # seededPkg is the stand-in package's outPath: the
                  # composed seed list carries that exact string, and the
                  # check compares it against the generated yaml.
                  execSeeded = seeded.systemd.services.msksd.serviceConfig.ExecStart;
                  seededPkg = toString pkgs.hello;
                  seedDefaultRefused = pkgs.lib.boolToString seedDefaultRefused;
                  seedListRefused = pkgs.lib.boolToString seedListRefused;
                  # #801: the bare enable — egress on by default, no
                  # egress.uplink — execs the resolver; execOn (the
                  # operator's name) and execOff (egress off) exec the
                  # daemon directly.
                  execAuto = auto.systemd.services.msksd.serviceConfig.ExecStart;
                  # #801: the access group — enable alone creates msks (on),
                  # the inert branch contributes none, the operators named
                  # join it, and the socket shared with it joins the unit's
                  # SupplementaryGroups and the yaml's socket_group.
                  accessGroupOn = pkgs.lib.boolToString (on.users.groups ? msks);
                  accessGroupInert = pkgs.lib.boolToString (inert.users.groups ? msks);
                  operatorsShared = pkgs.lib.concatStringsSep " " shared.users.groups.msks.members;
                  suppGroupsShared =
                    shared.systemd.services.msksd.serviceConfig.SupplementaryGroups;
                  execShared = shared.systemd.services.msksd.serviceConfig.ExecStart;
                  # #801: the host firewall — the trusted tap prefix under
                  # iptables, the input and forward rules under nftables, and
                  # nothing with egress off.
                  tapsTrustedIpt = pkgs.lib.boolToString (
                    builtins.elem "msks-+" fwIpt.networking.firewall.trustedInterfaces
                  );
                  tapsRulesIpt =
                    fwIpt.networking.firewall.extraInputRules
                    + fwIpt.networking.firewall.extraForwardRules;
                  tapsTrustedNft = pkgs.lib.boolToString (
                    builtins.elem "msks-+" fwNft.networking.firewall.trustedInterfaces
                  );
                  tapsInputNft = fwNft.networking.firewall.extraInputRules;
                  tapsForwardNft = fwNft.networking.firewall.extraForwardRules;
                  tapsTrustedOff = pkgs.lib.boolToString (
                    builtins.elem "msks-+" off.networking.firewall.trustedInterfaces
                  );
                  tapsRulesOffNft =
                    offNft.networking.firewall.extraInputRules
                    + offNft.networking.firewall.extraForwardRules;
                  # #801: the host's client config — the enabled branch's
                  # file (empty settings, the listener defaults alone), the
                  # layered branch's,
                  # both read from the store through environment.etc. The
                  # cfgDir reads guard the variable the module must leave
                  # alone (#1224): MSKSC_CONFIG_DIR would hide every user's
                  # own file over the system file.
                  clientCfgOn = toString on.environment.etc."msks/msks.yaml".source;
                  clientCfgBoth = toString both.environment.etc."msks/msks.yaml".source;
                  clientCfgBothPrivate =
                    toString
                      bothPrivate.environment.etc."msks/msks.yaml".source;
                  clientPkgPinned = pinned.programs.msks.package.name;
                  pinnedPkg = pkgs.hello.name;
                  clientCfgLayered = toString layered.environment.etc."msks/msks.yaml".source;
                  clientCfgNulled = toString nulled.environment.etc."msks/msks.yaml".source;
                  cfgDir = on.environment.sessionVariables.MSKSC_CONFIG_DIR or "";
                  # The inert branch contributes no file and no variable
                  # (both `or ""`: an absent entry must stay empty).
                  clientCfgInert = toString (inert.environment.etc."msks/msks.yaml".source or "");
                  cfgDirInert = inert.environment.sessionVariables.MSKSC_CONFIG_DIR or "";
                  execScalar = scalar.systemd.services.msksd.serviceConfig.ExecStart;
                  execNulled = nulled.systemd.services.msksd.serviceConfig.ExecStart;
                  generatedRefused = pkgs.lib.boolToString refused;
                  pathRefused = pkgs.lib.boolToString pathRefused;
                  # #801: the listener a daemon host feeds its client, per
                  # branch; the client-only branch (its own file, the
                  # package on PATH, no unit); and the opt-out under a
                  # daemon (no file, no PATH entry).
                  clientCfgSocketed = toString socketed.environment.etc."msks/msks.yaml".source;
                  clientCfgClientOnly =
                    toString
                      clientOnly.environment.etc."msks/msks.yaml".source;
                  clientCfgClientNulled =
                    toString
                      clientNulled.environment.etc."msks/msks.yaml".source;
                  cfgDirClientOnly =
                    clientOnly.environment.sessionVariables.MSKSC_CONFIG_DIR or "";
                  execClientOnly =
                    clientOnly.systemd.services.msksd.serviceConfig.ExecStart or "";
                  pathClientOnly = pkgs.lib.concatStringsSep " " (
                    map (p: p.name) clientOnly.environment.systemPackages
                  );
                  execOptedOut = optedOut.systemd.services.msksd.serviceConfig.ExecStart;
                  clientCfgOptedOut = toString (
                    optedOut.environment.etc."msks/msks.yaml".source or ""
                  );
                  cfgDirOptedOut = optedOut.environment.sessionVariables.MSKSC_CONFIG_DIR or "";
                  pathOptedOut = pkgs.lib.concatStringsSep " " (
                    map (p: p.name) optedOut.environment.systemPackages
                  );
                  # #1255: the default branch's socket wiring, read off
                  # the bare enable (auto): the msks group beside kvm in
                  # the unit, /run/msks claimed. tcpAlone is the socket
                  # turned off.
                  runtimeDir = auto.systemd.services.msksd.serviceConfig.RuntimeDirectory or "";
                  suppGroupsDefault =
                    auto.systemd.services.msksd.serviceConfig.SupplementaryGroups;
                  execTcpAlone = tcpAlone.systemd.services.msksd.serviceConfig.ExecStart;
                  clientCfgTcpAlone = toString tcpAlone.environment.etc."msks/msks.yaml".source;
                  suppGroupsTcpAlone =
                    tcpAlone.systemd.services.msksd.serviceConfig.SupplementaryGroups;
                  runtimeDirTcpAlone =
                    tcpAlone.systemd.services.msksd.serviceConfig.RuntimeDirectory or "";
                  execTcpOptIn = tcpOptIn.systemd.services.msksd.serviceConfig.ExecStart;
                  suppGroupsTcpOptIn =
                    tcpOptIn.systemd.services.msksd.serviceConfig.SupplementaryGroups;
                  tlsRefused = pkgs.lib.boolToString tlsRefused;
                  tlsAllowed = pkgs.lib.boolToString tlsAllowed;
                  clientCfgAuto = toString auto.environment.etc."msks/msks.yaml".source;
                  socketRuntimeDir =
                    socketed.systemd.services.msksd.serviceConfig.RuntimeDirectory or "";
                  groupExists = pkgs.lib.boolToString (socketed.users.groups ? msksops);
                  suppGroups = socketed.systemd.services.msksd.serviceConfig.SupplementaryGroups;
                  clientPkgOn = on.programs.msks.package.name;
                  inherit
                    pkgOn
                    pathOn
                    pathInert
                    pinnedOut
                    ;
                  # The owner-exec wrapper (#1087): setuid-root and
                  # root:msksd, the exact privilege contract the daemon's
                  # owner-tracked shares exec through.
                  wrapperSetuid = pkgs.lib.boolToString on.security.wrappers.msks-virtiofsd-as.setuid;
                  wrapperGroup = on.security.wrappers.msks-virtiofsd-as.group;
                  wrapperSource = toString on.security.wrappers.msks-virtiofsd-as.source;
                  # #1256: the wrapper service composes one chmod string
                  # (u+s,g-s,<permissions>), and a `u=` clause in the
                  # permissions clears the setuid bit the u+s sets — the
                  # landed mode, not the option, is what the daemon's
                  # helper exec needs, so the spelling is pinned here
                  # and the VM check (checks.host) pins the landed file.
                  wrapperPerms = on.security.wrappers.msks-virtiofsd-as.permissions;
                  # #1254: the share daemon's two keys as the generated
                  # file must spell them — the host's virtiofsd binary
                  # (the package the wrapper's helper compiles in as its
                  # exec target) and the wrapper's install path — and the
                  # refusal of a settings-layer virtiofsd_as.
                  virtiofsdBin = "${pkgs.virtiofsd}/bin/virtiofsd";
                  helperPath = "${on.security.wrapperDir}/msks-virtiofsd-as";
                  helperRefused = pkgs.lib.boolToString helperRefused;
                  virtiofsdRefused = pkgs.lib.boolToString virtiofsdRefused;
                  # #1260: the pinned virtiofsd — the stand-in's binary in
                  # the generated file, and the helper build (the wrapper's
                  # source derivation, forced so --print-target runs on
                  # it) answering with the same binary.
                  execVirtiofsd = virtiofsdPinned.systemd.services.msksd.serviceConfig.ExecStart;
                  virtiofsdBinPinned = "${pkgs.hello}/bin/virtiofsd";
                  wrapperSourcePinned = toString virtiofsdPinned.security.wrappers.msks-virtiofsd-as.source;
                  # The remaining unit-carrying evals, for the key loop
                  # (execOptedOut above is the seventh; virtiofsdPinned
                  # stays out of the loop by design — its virtiofsd is the
                  # stand-in's, and the loop below asserts the default
                  # branch's binary).
                  execBothPrivate = bothPrivate.systemd.services.msksd.serviceConfig.ExecStart;
                  execPinned = pinned.systemd.services.msksd.serviceConfig.ExecStart;
                  execFwIpt = fwIpt.systemd.services.msksd.serviceConfig.ExecStart;
                  execFwNft = fwNft.systemd.services.msksd.serviceConfig.ExecStart;
                  execOffNft = offNft.systemd.services.msksd.serviceConfig.ExecStart;
                }
                ''
                  test -n "$execOn" && test -n "$execOff" || {
                    echo "fail: msksd unit missing in an egress branch";
                    exit 1;
                  }
                  # #1289: the default package's provenance — the unit
                  # execs the flake's pinned build, by store path.
                  case "$execOn" in
                    "$pinnedOut"/bin/msksd\ *) ;;
                    *)
                      echo "fail: the default package is not the flake's pinned build (execStart: $execOn)"
                      exit 1
                      ;;
                  esac
                  case "$capsOn" in
                    *CAP_NET_ADMIN*) ;;
                    *) echo "fail: egress branch lost CAP_NET_ADMIN"; exit 1 ;;
                  esac
                  case "$capsOn" in
                    *CAP_NET_BIND_SERVICE*) ;;
                    *)
                      echo "fail: egress branch lost CAP_NET_BIND_SERVICE (the stack binds DHCP 67 and DNS 53)"
                      exit 1
                      ;;
                  esac
                  case "$capsOff" in
                    *CAP_NET_ADMIN*|*CAP_NET_BIND_SERVICE*)
                      echo "fail: vsock-only branch kept an egress capability"; exit 1 ;;
                    *) ;;
                  esac
                  # #1254, #1255: the setuid owner-exec helper receives the
                  # daemon's bounding set at its exec and needs CAP_SETGID,
                  # CAP_SETPCAP, and CAP_SETUID to drop to the share's owner.
                  # The bounding set is exactly the ambient set plus the
                  # three on every socket host (the module's default, with
                  # egress on or off), and exactly the ambient set on a
                  # TCP-only host (the helper lane exists only over the
                  # socket). The ambient set never carries one of the three.
                  helper_three="CAP_SETGID CAP_SETPCAP CAP_SETUID"
                  test "$bsetOn" = "$capsOn $helper_three" || {
                    echo "fail: the default socket host's bounding set is not the ambient set plus the helper's three"
                    exit 1
                  }
                  test "$bsetOff" = "$helper_three" || {
                    echo "fail: the egress-off socket host's bounding set is not the helper's three alone"
                    exit 1
                  }
                  test "$bsetTcpAlone" = "$capsTcpAlone" || {
                    echo "fail: a TCP-only host's bounding set is not its ambient set"
                    exit 1
                  }
                  test "$bsetSocketed" = "''${capsSocketed:+$capsSocketed }$helper_three" || {
                    echo "fail: the socketed bounding set is not the ambient set plus CAP_SETGID CAP_SETPCAP CAP_SETUID — the owner-exec helper cannot become the share's owner"
                    exit 1
                  }
                  test "$bsetBoth" = "$capsBoth $helper_three" || {
                    echo "fail: the both branch's bounding set is not the ambient set plus the helper's three"
                    exit 1
                  }
                  for ambient in "$capsOn" "$capsOff" "$capsSocketed" "$capsBoth" "$capsTcpAlone"; do
                    case " $ambient " in
                      *CAP_SETGID*|*CAP_SETPCAP*|*CAP_SETUID*)
                        echo "fail: the daemon holds a helper capability ambient"; exit 1 ;;
                      *) ;;
                    esac
                  done
                  test "$tunOn" = "true" || { echo "fail: egress branch missing the tun module"; exit 1; }
                  test "$tunOff" = "false" || { echo "fail: vsock-only branch loads the egress modules"; exit 1; }
                  test "$fwdOn" = "1" || { echo "fail: egress branch lost ip_forward"; exit 1; }
                  test "$wrapperSetuid" = "true" || {
                    echo "fail: msks-virtiofsd-as wrapper is not setuid"; exit 1; }
                  test "$wrapperGroup" = "msksd" || {
                    echo "fail: msks-virtiofsd-as wrapper is not group msksd"; exit 1; }
                  test "$wrapperPerms" = "u+rwx,g+rx" || {
                    echo "fail: msks-virtiofsd-as wrapper permissions use a u= clause, which clears the setuid bit at install (land 4750 with u+rwx,g+rx)"; exit 1; }
                  test -n "$wrapperSource" || {
                    echo "fail: msks-virtiofsd-as wrapper has no source"; exit 1; }
                  case " $pathOn " in
                    *" $pkgOn "*) ;;
                    *) echo "fail: enabled branch lost the msksd package on the system PATH"; exit 1 ;;
                  esac
                  case " $pathInert " in
                    *-msks-*)
                      echo "fail: inert branch put the msks package on the system PATH"
                      exit 1
                      ;;
                  esac
                  # #1255: the default branch — the bare enable (auto) —
                  # serves the socket alone, shared with the msks access
                  # group (#1080's shape on the Debian and Fedora hosts):
                  # the yaml carries the socket path and socket_group and
                  # TCP's empty disable spelling, the unit claims /run/msks
                  # and the msks group beside kvm, and the client file
                  # carries the socket alone. Forcing tcp.enable on the
                  # default is the flipped default's mutation test: the
                  # `host` check fails. The socketed branch renames the
                  # group (the empty host, the share, and /run/msks), the
                  # both branch carries the two listeners together, and
                  # tcpAlone is the socket turned off — the pre-#1255
                  # default, TCP alone with url and cafile in the client
                  # file. The file is pkgs.formats.yaml's block style
                  # (#801): one `key: value` line per key (a long value
                  # continues on an indented line), an empty string as two
                  # single quotes — spelled ''' here, the escape a Nix
                  # indented string needs for them.
                  cfg_default=''${execAuto##* --config }
                  grep -qxF "host: '''" "$cfg_default" || {
                    echo "fail: default branch serves TCP — host must be empty in msksd.yaml"
                    exit 1
                  }
                  grep -qxF 'socket: /run/msks/msksd.sock' "$cfg_default" || {
                    echo "fail: default branch lost the socket path in msksd.yaml"
                    exit 1
                  }
                  grep -qxF 'socket_group: msks' "$cfg_default" || {
                    echo "fail: default branch lost socket_group: msks in msksd.yaml"
                    exit 1
                  }
                  test "$runtimeDir" = "msks" || {
                    echo "fail: default branch lost RuntimeDirectory=msks for the socket"
                    exit 1
                  }
                  test "$suppGroupsDefault" = "kvm msks" || {
                    echo "fail: default branch lost the msks group in SupplementaryGroups (got: $suppGroupsDefault)"
                    exit 1
                  }
                  grep -qxF 'socket: /run/msks/msksd.sock' "$clientCfgAuto" || {
                    echo "fail: the bare enable's client file lost the socket path"
                    exit 1
                  }
                  # The socket turned off, TCP alone: the address is
                  # back, the socket key is the empty disable spelling,
                  # the default group leaves no trace (no socket_group,
                  # kvm alone in SupplementaryGroups, no /run/msks), and
                  # the client file points at TCP.
                  cfg_tcp_alone=''${execTcpAlone##* --config }
                  grep -qxF 'host: 127.0.0.1' "$cfg_tcp_alone" || {
                    echo "fail: tcp.enable never reached msksd.yaml as the listen address"
                    exit 1
                  }
                  # TCP opted in beside the default socket: the default
                  # group keeps sharing it (socket_group in the yaml, msks
                  # beside kvm in the unit) — the one shape a remote-serving
                  # host's same-host users depend on.
                  cfg_tcpoptin=''${execTcpOptIn##* --config }
                  grep -qxF 'host: 127.0.0.1' "$cfg_tcpoptin" || {
                    echo "fail: tcp.enable beside the socket lost the listen address in msksd.yaml"
                    exit 1
                  }
                  grep -qxF 'socket: /run/msks/msksd.sock' "$cfg_tcpoptin" || {
                    echo "fail: tcp.enable beside the socket dropped the socket path from msksd.yaml"
                    exit 1
                  }
                  grep -qxF 'socket_group: msks' "$cfg_tcpoptin" || {
                    echo "fail: tcp.enable beside the socket dropped socket_group: msks from msksd.yaml"
                    exit 1
                  }
                  test "$suppGroupsTcpOptIn" = "kvm msks" || {
                    echo "fail: tcp.enable beside the socket dropped the msks group from SupplementaryGroups (got: $suppGroupsTcpOptIn)"
                    exit 1
                  }
                  grep -qxF "socket: '''" "$cfg_tcp_alone" || {
                    echo "fail: socket.enable = false left the socket bound in msksd.yaml"
                    exit 1
                  }
                  if grep -qxE 'socket_group: .*' "$cfg_tcp_alone"; then
                    echo "fail: the default socket.group wrote socket_group with the socket off"
                    exit 1
                  fi
                  test "$suppGroupsTcpAlone" = "kvm" || {
                    echo "fail: the default socket.group joined SupplementaryGroups with the socket off (got: $suppGroupsTcpAlone)"
                    exit 1
                  }
                  test -z "$runtimeDirTcpAlone" || {
                    echo "fail: socket.enable = false still claimed RuntimeDirectory"
                    exit 1
                  }
                  grep -qxF 'url: https://127.0.0.1:8660' "$clientCfgTcpAlone" || {
                    echo "fail: the TCP-alone branch's client file lost the url default"
                    exit 1
                  }
                  grep -qxF 'cafile: /var/lib/msksd/msks-ca.pem' "$clientCfgTcpAlone" || {
                    echo "fail: the TCP-alone branch's client file lost the cafile default"
                    exit 1
                  }
                  if grep -qxE 'socket: .*' "$clientCfgTcpAlone"; then
                    echo "fail: the TCP-alone branch's client file points at the socket"
                    exit 1
                  fi
                  cfg_socketed=''${execSocketed##* --config }
                  grep -qxF "host: '''" "$cfg_socketed" || {
                    echo "fail: socketed branch serves TCP — host must be empty in msksd.yaml"
                    exit 1
                  }
                  grep -qxF 'socket: /run/msks/msksd.sock' "$cfg_socketed" || {
                    echo "fail: socketed branch lost the socket path in msksd.yaml"
                    exit 1
                  }
                  test "$socketRuntimeDir" = "msks" || {
                    echo "fail: socketed branch lost RuntimeDirectory=msks for the socket"
                    exit 1
                  }
                  test "$groupExists" = "true" || {
                    echo "fail: socket.group never created its group"
                    exit 1
                  }
                  case " $suppGroups " in
                    *" msksops "*) ;;
                    *) echo "fail: the unit lost the socket group in SupplementaryGroups"; exit 1 ;;
                  esac
                  grep -qxF 'socket_group: msksops' "$cfg_socketed" || {
                    echo "fail: socketed branch lost socket_group in msksd.yaml"
                    exit 1
                  }
                  cfg_both=''${execBoth##* --config }
                  grep -qxF 'host: 127.0.0.1' "$cfg_both" || {
                    echo "fail: both branch lost the listen address in msksd.yaml"
                    exit 1
                  }
                  grep -qxF 'socket: /run/msks/msksd.sock' "$cfg_both" || {
                    echo "fail: both branch lost the socket path in msksd.yaml"
                    exit 1
                  }
                  # #801: the yaml-typed layers. The server file carries
                  # the list, the list of mappings, the int, the float,
                  # and the bool, under the yaml's own spellings, beside
                  # the module's generated keys. The client file carries
                  # its keys through environment.etc in both the empty and
                  # the layered branch, and the session variable points at
                  # /etc/msks.
                  cfg_layered=''${execLayered##* --config }
                  grep -qxF 'seed_images:' "$cfg_layered" || {
                    echo "fail: settings.seed_images never reached msksd.yaml"
                    exit 1
                  }
                  grep -qxF -- '- /var/lib/msksd/seeds/debian-trixie.tar' "$cfg_layered" || {
                    echo "fail: seed_images lost its list entry in msksd.yaml"
                    exit 1
                  }
                  grep -qxF 'llm_models:' "$cfg_layered" || {
                    echo "fail: settings.llm_models never reached msksd.yaml"
                    exit 1
                  }
                  grep -qxF -- '- litellm_params:' "$cfg_layered" || {
                    echo "fail: llm_models lost its mapping entries in msksd.yaml"
                    exit 1
                  }
                  grep -qxF '    model: openai/gpt-4o' "$cfg_layered" || {
                    echo "fail: llm_models lost its nested mapping in msksd.yaml"
                    exit 1
                  }
                  grep -qxF 'storage_warn_pct: 85' "$cfg_layered" || {
                    echo "fail: settings int never reached msksd.yaml"
                    exit 1
                  }
                  grep -qxF 'egress_dns_timeout_s: 2.5' "$cfg_layered" || {
                    echo "fail: settings float never reached msksd.yaml"
                    exit 1
                  }
                  grep -qxF 'nested: true' "$cfg_layered" || {
                    echo "fail: settings bool never reached msksd.yaml"
                    exit 1
                  }
                  grep -qxF 'socket: /run/msks/msksd.sock' "$cfg_layered" || {
                    echo "fail: settings dropped the socket path, a module-generated key, from msksd.yaml"
                    exit 1
                  }
                  # #801, #1255: the client layer under the daemon — the
                  # listener fed in as defaults (the socket alone under
                  # the default branch; url and cafile where TCP serves
                  # and no socket is shared), the operator's keys merging
                  # over them (the layered branch keeps the default socket
                  # beside its own token_file and alias), and no
                  # MSKSC_CONFIG_DIR: the client layers /etc/msks/msks.yaml
                  # under the user's own file (#1224).
                  test -s "$clientCfgOn" || {
                    echo "fail: the enabled branch renders no /etc/msks/msks.yaml"
                    exit 1
                  }
                  grep -qxF 'socket: /run/msks/msksd.sock' "$clientCfgOn" || {
                    echo "fail: the daemon's socket never reached /etc/msks/msks.yaml as the default"
                    exit 1
                  }
                  if grep -qxE 'url: .*|cafile: .*' "$clientCfgOn"; then
                    echo "fail: the default branch's client file points at TCP"
                    exit 1
                  fi
                  grep -qxF 'socket: /run/msks/msksd.sock' "$clientCfgSocketed" || {
                    echo "fail: the socketed branch's client file lost the socket path"
                    exit 1
                  }
                  # A shared socket beside TCP carries the socket alone: it is
                  # the listener a same-host client needs no token for, and
                  # the client's own tie-break otherwise sends every user to
                  # the url and its token. A private socket beside TCP — the
                  # group alone shares it, and without one it serves the
                  # daemon user alone — leaves the TCP keys as the defaults.
                  grep -qxF 'socket: /run/msks/msksd.sock' "$clientCfgBoth" || {
                    echo "fail: the both branch's client file lost the socket path"
                    exit 1
                  }
                  if grep -qxE 'url: .*|cafile: .*' "$clientCfgBoth"; then
                    echo "fail: the shared-socket both branch's client file points at TCP"
                    exit 1
                  fi
                  grep -qxF 'url: https://127.0.0.1:8660' "$clientCfgBothPrivate" || {
                    echo "fail: the private-socket both branch's client file lost the url default"
                    exit 1
                  }
                  grep -qxF 'cafile: /var/lib/msksd/msks-ca.pem' "$clientCfgBothPrivate" || {
                    echo "fail: the private-socket both branch's client file lost the cafile default"
                    exit 1
                  }
                  if grep -qxE 'socket: .*' "$clientCfgBothPrivate"; then
                    echo "fail: the private-socket both branch's client file points at the socket"
                    exit 1
                  fi
                  if grep -qxE 'url: .*' "$clientCfgSocketed"; then
                    echo "fail: the socketed branch's client file connects over TCP"
                    exit 1
                  fi
                  test -s "$clientCfgLayered" || {
                    echo "fail: programs.msks.settings rendered no /etc/msks/msks.yaml"
                    exit 1
                  }
                  grep -qxF 'socket: /run/msks/msksd.sock' "$clientCfgLayered" || {
                    echo "fail: the operator's programs.msks.settings dropped the listener's socket default"
                    exit 1
                  }
                  grep -qxF 'token_file: /etc/msks/token' "$clientCfgLayered" || {
                    echo "fail: programs.msks.settings.token_file never reached /etc/msks/msks.yaml"
                    exit 1
                  }
                  grep -qxF '    url: https://hv-1.lab.example.com:8660' "$clientCfgLayered" || {
                    echo "fail: programs.msks.settings.daemons never reached /etc/msks/msks.yaml"
                    exit 1
                  }
                  test -z "$cfgDir" || {
                    echo "fail: the module sets MSKSC_CONFIG_DIR, which hides every user's own ~/.config/msks/msks.yaml over the system file (#1224)"
                    exit 1
                  }
                  test "$clientPkgOn" = "$pkgOn" || {
                    echo "fail: the daemon's client layer lost the daemon's package default"
                    exit 1
                  }
                  test "$clientPkgPinned" = "$pinnedPkg" || {
                    echo "fail: a pinned daemon package never reached the client layer's default"
                    exit 1
                  }
                  test -s "$clientCfgClientNulled" || {
                    echo "fail: a null programs.msks.settings rendered no /etc/msks/msks.yaml"
                    exit 1
                  }
                  # A host that runs the client alone: the package on
                  # PATH, its own keys in the file, and no daemon unit.
                  test -z "$execClientOnly" || {
                    echo "fail: the client-only branch grew an msksd unit"
                    exit 1
                  }
                  case " $pathClientOnly " in
                    *" $pkgOn "*) ;;
                    *)
                      echo "fail: the client-only branch lost the msks package on the system PATH"
                      exit 1
                      ;;
                  esac
                  grep -qxF 'url: https://hv-1.lab.example.com:8660' "$clientCfgClientOnly" || {
                    echo "fail: the client-only branch's url never reached /etc/msks/msks.yaml"
                    exit 1
                  }
                  grep -qxF 'token_file: /etc/msks/token' "$clientCfgClientOnly" || {
                    echo "fail: the client-only branch's token_file never reached /etc/msks/msks.yaml"
                    exit 1
                  }
                  test -z "$cfgDirClientOnly" || {
                    echo "fail: the client-only branch sets MSKSC_CONFIG_DIR, which hides every user's own ~/.config/msks/msks.yaml over the system file (#1224)"
                    exit 1
                  }
                  # programs.msks.enable = false under a daemon: the unit
                  # serves, and the client file and the PATH entry are gone.
                  test -n "$execOptedOut" || {
                    echo "fail: the opted-out branch lost the msksd unit"
                    exit 1
                  }
                  test -z "$clientCfgOptedOut" || {
                    echo "fail: the opted-out branch contributed /etc/msks/msks.yaml"
                    exit 1
                  }
                  test -z "$cfgDirOptedOut" || {
                    echo "fail: the opted-out branch contributed MSKSC_CONFIG_DIR"
                    exit 1
                  }
                  case " $pathOptedOut " in
                    *-msks-*)
                      echo "fail: the opted-out branch put the msks package on the system PATH"
                      exit 1
                      ;;
                  esac
                  # The inert branch (nothing enabled) contributes no
                  # file and no variable.
                  test -z "$clientCfgInert" || {
                    echo "fail: the inert branch contributed /etc/msks/msks.yaml"
                    exit 1
                  }
                  test -z "$cfgDirInert" || {
                    echo "fail: the inert branch contributed MSKSC_CONFIG_DIR"
                    exit 1
                  }
                  # #801: the uplink left to the unit. The bare enable runs
                  # the resolver: the ExecStart's first word is the script,
                  # and its command line is the daemon against the generated
                  # file — which carries no egress_uplink key (the layer's
                  # own fallback is the appliance's eth0). The script
                  # exports MSKSD_EGRESS_UPLINK and execs its command line.
                  # The operator's name keeps the direct ExecStart and the
                  # file carries it; egress off keeps the direct ExecStart.
                  script_auto=''${execAuto%% *}
                  case "$script_auto" in
                    *-msksd-uplink-exec) ;;
                    *) echo "fail: egress.uplink null execs the daemon directly, not the resolver"; exit 1 ;;
                  esac
                  grep -qxF 'export MSKSD_EGRESS_UPLINK="$dev"' "$script_auto" || {
                    echo "fail: the resolver does not export MSKSD_EGRESS_UPLINK"
                    exit 1
                  }
                  grep -qxF 'exec "$@"' "$script_auto" || {
                    echo "fail: the resolver does not exec its command line"
                    exit 1
                  }
                  cfg_auto=''${execAuto##* --config }
                  grep -qxF 'egress_enabled: true' "$cfg_auto" || {
                    echo "fail: the bare enable lost egress_enabled in msksd.yaml"
                    exit 1
                  }
                  if grep -qxE 'egress_uplink: .*' "$cfg_auto"; then
                    echo "fail: egress.uplink null wrote egress_uplink into msksd.yaml"
                    exit 1
                  fi
                  cfg_on=''${execOn##* --config }
                  grep -qxF 'egress_uplink: eno4' "$cfg_on" || {
                    echo "fail: the operator's egress.uplink never reached msksd.yaml"
                    exit 1
                  }
                  case "$execOn" in
                    *-msksd-uplink-exec\ *)
                      echo "fail: an explicit egress.uplink still runs the resolver"
                      exit 1
                      ;;
                  esac
                  case "$execOff" in
                    *-msksd-uplink-exec\ *)
                      echo "fail: egress off runs the resolver"
                      exit 1
                      ;;
                  esac
                  # #801: the access group. Enable alone creates msks, the
                  # inert branch contributes none, the operators named join
                  # it, and a socket shared with it joins the unit's
                  # SupplementaryGroups and the yaml's socket_group.
                  test "$accessGroupOn" = "true" || {
                    echo "fail: services.msksd.enable creates no msks group"
                    exit 1
                  }
                  test "$accessGroupInert" = "false" || {
                    echo "fail: the inert branch contributed an msks group"
                    exit 1
                  }
                  case " $operatorsShared " in
                    *" alice "*) ;;
                    *) echo "fail: services.msksd.operators never reached the msks group's members"; exit 1 ;;
                  esac
                  case " $suppGroupsShared " in
                    *" msks "*) ;;
                    *) echo "fail: socket.group = msks never reached the unit's SupplementaryGroups"; exit 1 ;;
                  esac
                  cfg_shared=''${execShared##* --config }
                  grep -qxF 'socket_group: msks' "$cfg_shared" || {
                    echo "fail: socket.group = msks never reached msksd.yaml"
                    exit 1
                  }
                  # #801: the host firewall passes the taps (msks- plus ten hex
                  # characters) under both backends, and nothing with egress off:
                  # the iptables backend trusts the prefix, the nftables backend
                  # takes the input and forward rules.
                  test "$tapsTrustedIpt" = "true" || {
                    echo "fail: the iptables backend trusts no msks-+ tap prefix"
                    exit 1
                  }
                  test -z "$tapsRulesIpt" || {
                    echo "fail: the iptables backend carries nftables rules"
                    exit 1
                  }
                  test "$tapsTrustedNft" = "false" || {
                    echo "fail: the nftables backend trusts the wildcard as a name"
                    exit 1
                  }
                  test "$tapsInputNft" = 'iifname "msks-*" accept' || {
                    echo "fail: the nftables backend passes no msks-* tap input"
                    exit 1
                  }
                  test "$tapsForwardNft" = 'iifname "msks-*" accept' || {
                    echo "fail: the nftables backend passes no msks-* tap forward"
                    exit 1
                  }
                  test "$tapsTrustedOff" = "false" || {
                    echo "fail: egress off trusts the tap prefix under iptables"
                    exit 1
                  }
                  test -z "$tapsRulesOffNft" || {
                    echo "fail: egress off passes the taps under nftables"
                    exit 1
                  }
                  # A scalar through settings reaches the server file, and
                  # a module-generated key under it is refused; a path value
                  # in the client layer refuses.
                  cfg_scalar=''${execScalar##* --config }
                  grep -qxF 'storage_warn_pct: 90' "$cfg_scalar" || {
                    echo "fail: a scalar through services.msksd.settings never reached msksd.yaml"
                    exit 1
                  }
                  test "$generatedRefused" = "true" || {
                    echo "fail: a module-generated key under services.msksd.settings was not refused"
                    exit 1
                  }
                  test "$tlsRefused" = "true" || {
                    echo "fail: a TLS pair under services.msksd.settings with the socket alone was not refused"
                    exit 1
                  }
                  test "$tlsAllowed" = "true" || {
                    echo "fail: a TLS pair under services.msksd.settings with TCP on was refused"
                    exit 1
                  }
                  test "$pathRefused" = "true" || {
                    echo "fail: a Nix path value in programs.msks.settings was not refused"
                    exit 1
                  }
                  # A null layer leaves the generated keys and the client
                  # file in place.
                  cfg_nulled=''${execNulled##* --config }
                  grep -qxF 'socket: /run/msks/msksd.sock' "$cfg_nulled" || {
                    echo "fail: a null settings layer dropped a generated key from msksd.yaml"
                    exit 1
                  }
                  test -s "$clientCfgNulled" || {
                    echo "fail: a null settings layer dropped the client file"
                    exit 1
                  }
                  # #1254: the share daemon's two keys in the generated
                  # file, on every eval that carries a unit above except
                  # virtiofsdPinned — the host's virtiofsd binary
                  # (the same package the wrapper's helper compiles in as
                  # its exec target, so the daemon's coherence probe
                  # passes), and the path security.wrappers installs the
                  # wrapper at. virtiofsdPinned's own grep block below
                  # carries the stand-in's binary instead. The unit's
                  # PATH carries neither directory, so a bare
                  # name in either key fails a share's start; a module that
                  # drops either key fails here. The format wraps a value
                  # past its line width onto an indented line under the key
                  # (`virtiofsd: ` alone, then `  /nix/store/...`), which
                  # the one-line greps above cannot read: yaml_value prints
                  # a key's value from either shape. A settings-layer
                  # virtiofsd_as is refused, like every generated key.
                  yaml_value() {
                    awk -v key="$1" '
                      $0 == key ": " { getline; sub(/^[ ]+/, ""); print; exit }
                      index($0, key ": ") == 1 { print substr($0, length(key) + 3); exit }
                    ' "$2"
                  }
                  cfg_off=''${execOff##* --config }
                  cfg_both_private=''${execBothPrivate##* --config }
                  cfg_opted_out=''${execOptedOut##* --config }
                  cfg_pinned=''${execPinned##* --config }
                  cfg_fw_ipt=''${execFwIpt##* --config }
                  cfg_fw_nft=''${execFwNft##* --config }
                  cfg_off_nft=''${execOffNft##* --config }
                  for cfg in "$cfg_on" "$cfg_off" "$cfg_socketed" "$cfg_both" "$cfg_auto" \
                    "$cfg_tcp_alone" "$cfg_tcpoptin" \
                    "$cfg_shared" "$cfg_layered" "$cfg_scalar" "$cfg_nulled" \
                    "$cfg_both_private" "$cfg_opted_out" "$cfg_pinned" \
                    "$cfg_fw_ipt" "$cfg_fw_nft" "$cfg_off_nft"; do
                    test "$(yaml_value virtiofsd "$cfg")" = "$virtiofsdBin" || {
                      echo "fail: $cfg does not pin the host's virtiofsd in msksd.yaml"
                      exit 1
                    }
                    test "$(yaml_value virtiofsd_as "$cfg")" = "$helperPath" || {
                      echo "fail: $cfg does not name the msks-virtiofsd-as wrapper in msksd.yaml"
                      exit 1
                    }
                  done
                  test "$helperRefused" = "true" || {
                    echo "fail: services.msksd.settings.virtiofsd_as was not refused"
                    exit 1
                  }
                  test "$virtiofsdRefused" = "true" || {
                    echo "fail: services.msksd.settings.virtiofsd was not refused"
                    exit 1
                  }
                  # #1274: the seeding branch. The option's packages and
                  # the settings layer's own list compose — the layer's
                  # path string keeps its place, the option's store path
                  # joins it — and default_image carries the option's
                  # package alone. The refusal eval pins the one-owner
                  # rule for the designation.
                  cfg_seeded=''${execSeeded##* --config }
                  grep -qxF -- '- /var/lib/msksd/seeds/fedora.tar' "$cfg_seeded" || {
                    echo "fail: the settings layer's seed_images entry lost its place in the composed list"
                    exit 1
                  }
                  grep -qxF -- "- $seededPkg" "$cfg_seeded" || {
                    echo "fail: services.msksd.seedImages never reached msksd.yaml's seed_images"
                    exit 1
                  }
                  test "$(yaml_value default_image "$cfg_seeded")" = "$seededPkg" || {
                    echo "fail: services.msksd.defaultImage never reached msksd.yaml's default_image"
                    exit 1
                  }
                  test "$seedDefaultRefused" = "true" || {
                    echo "fail: services.msksd.defaultImage beside settings.default_image was not refused"
                    exit 1
                  }
                  test "$seedListRefused" = "true" || {
                    echo "fail: a non-list settings.seed_images beside services.msksd.seedImages was not refused"
                    exit 1
                  }
                  # #1260: the virtiofsd pin — a stand-in package set
                  # through the option reaches both mount keys: the
                  # generated file's virtiofsd names the stand-in's
                  # binary, the wrapper's source derivation differs from
                  # the default branch's, and the helper's --print-target
                  # answer — the exact string the daemon's cross-owner
                  # start compares with its own resolved binary — is the
                  # stand-in's binary. virtiofsd_as stays the wrapper's
                  # path, the pair the pin must not disturb.
                  cfg_virtiofsd=''${execVirtiofsd##* --config }
                  test "$(yaml_value virtiofsd "$cfg_virtiofsd")" = "$virtiofsdBinPinned" || {
                    echo "fail: services.msksd.virtiofsd never reached msksd.yaml's virtiofsd"
                    exit 1
                  }
                  test "$(yaml_value virtiofsd_as "$cfg_virtiofsd")" = "$helperPath" || {
                    echo "fail: the pinned virtiofsd branch lost the wrapper path in msksd.yaml"
                    exit 1
                  }
                  test "$wrapperSourcePinned" != "$wrapperSource" || {
                    echo "fail: services.msksd.virtiofsd never reached the helper's build"
                    exit 1
                  }
                  test "$($wrapperSourcePinned --print-target)" = "$virtiofsdBinPinned" || {
                    echo "fail: services.msksd.virtiofsd never reached the helper's compile-time target"
                    exit 1
                  }
                    touch "$out"
                '';
          };
        };
    in
    {
      packages = forSystems (system: (perSystem system).packages);

      # #1289: the module is a function of the flake's own package
      # set, so the default `services.msksd.package` is the pinned
      # build this flake ships — whatever nixpkgs the consuming host
      # runs.
      nixosModules.msks = import ./nix/module.nix {
        packages = self.packages;
      };
      nixosModules.default = self.nixosModules.msks;

      checks = forSystems (system: (perSystem system).checks);
    };
}
