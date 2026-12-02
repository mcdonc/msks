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
      # build per arch (#821, #635, #537), and the certifi
      # tripwire resolves against each system's package set the
      # same way.
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forSystems = f: nixpkgs.lib.genAttrs systems f;
      perSystem =
        system:
        let
          # The certifi floor tripwire (#785 → #1290): the pinned
          # set carries a certifi that clears the
          # floor pyproject declares, and a pin below it aborts at
          # eval time instead of failing deep in the wheel's
          # runtime-deps check.
          pkgs = (import ./nix/certifi-floor.nix).asserted (
            import nixpkgs {
              inherit system;
              config = { };
            }
          );
          msksd = pkgs.python314.pkgs.callPackage ./nix/msks-pkg.nix {
            litellm = pkgs.python314.pkgs.callPackage ./nix/litellm-pkg.nix { };
            # The GUI in the closure (#1325): the exact wheel pair
            # uv.lock pins, auto-patched against the pinned set's
            # system sonames (the litellm pattern, one file per
            # wheel).
            pyside6-essentials =
              pkgs.python314.pkgs.callPackage ./nix/pyside6-essentials-pkg.nix
                {
                  shiboken6 = pkgs.python314.pkgs.callPackage ./nix/shiboken6-pkg.nix { };
                  # The python package set carries its own `zstd`
                  # bindings that shadow the C library the wheels
                  # link, so the system zstd is explicit here.
                  zstd = pkgs.zstd;
                };
            pyghostty = pkgs.python314.pkgs.callPackage ./nix/pyghostty-pkg.nix { };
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

          # The module's eval-guard table (#1291): one row per guard
          # behavior — the module configuration it evaluates and the
          # frames it asserts, exactly the module shape a consumer's
          # host gets (nixosModules.msks applies the same packages).
          # The checks.module walker (nix/tests/module-check.nix)
          # walks the frames; a failing guard is a frame there, not
          # a throw here.
          guardFrames =
            (import ./nix/tests/eval-guards.nix {
              inherit (pkgs) lib;
              inherit pkgs system;
              packages = self.packages;
            }).frames;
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

            # The guard table walked at build time: the table is
            # guardFrames above (nix/tests/eval-guards.nix), the
            # walker nix/tests/module-check.nix.
            module = import ./nix/tests/module-check.nix {
              inherit pkgs;
              frames = guardFrames;
            };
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
