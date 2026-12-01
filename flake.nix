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
          # The check derivation below walks the frames; a failing
          # guard is a frame there, not a throw here.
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

            # The guard table walked at build time: every frame prints
            # its guard's name and message when it fails, and the exit
            # is nonzero when any did. The frames carry the store paths
            # they read (the generated settings files, the client
            # files, the helper the pin runs), so the derivation's
            # inputs are the ones the old per-guard env attributes
            # pulled in.
            module =
              pkgs.runCommand "msks-module-eval-check"
                {
                  frames = builtins.toJSON guardFrames;
                  nativeBuildInputs = [ pkgs.jq ];
                }
                ''
                  failures=0
                  fail() {
                    echo "fail: $1"
                    failures=$((failures + 1))
                  }

                  yaml_value() {
                    awk -v key="$1" '
                      $0 == key ": " { getline; sub(/^[ ]+/, ""); print; exit }
                      index($0, key ": ") == 1 { print substr($0, length(key) + 3); exit }
                    ' "$2"
                  }

                  check_frame() {
                    frame="$1"
                    name=$(jq -r .name <<<"$frame")
                    kind=$(jq -r .kind <<<"$frame")
                    message=$(jq -r .message <<<"$frame")
                    case "$kind" in
                      assert)
                        if [ "$(jq -r .ok <<<"$frame")" != "true" ]; then
                          fail "$name: $message"
                        fi
                        ;;
                      line)
                        file=$(jq -r .file <<<"$frame")
                        text=$(jq -r .text <<<"$frame")
                        present=$(jq -r .present <<<"$frame")
                        regex=$(jq -r .regex <<<"$frame")
                        found=false
                        if [ "$regex" = "true" ]; then
                          if grep -qxE -- "$text" "$file"; then found=true; fi
                        else
                          if grep -qxF -- "$text" "$file"; then found=true; fi
                        fi
                        if [ "$found" != "$present" ]; then
                          fail "$name: $message"
                        fi
                        ;;
                      value)
                        file=$(jq -r .file <<<"$frame")
                        key=$(jq -r .key <<<"$frame")
                        expected=$(jq -r .expected <<<"$frame")
                        if [ "$(yaml_value "$key" "$file")" != "$expected" ]; then
                          fail "$name: $message"
                        fi
                        ;;
                      nonempty)
                        file=$(jq -r .file <<<"$frame")
                        if ! test -s "$file"; then
                          fail "$name: $message"
                        fi
                        ;;
                      exec)
                        program=$(jq -r .program <<<"$frame")
                        # Unquoted on purpose: args word-split, the
                        # program is a store path (no spaces). The
                        # stdin redirect keeps a program that reads
                        # stdin from eating the remaining frames.
                        args=$(jq -r '(.args // []) | join(" ")' <<<"$frame")
                        expected=$(jq -r .expected <<<"$frame")
                        if [ "$("$program" $args < /dev/null)" != "$expected" ]; then
                          fail "$name: $message"
                        fi
                        ;;
                      *)
                        # A kind the dispatcher does not know is a
                        # frame that asserts nothing — fail it loud
                        # instead of walking past it.
                        fail "$name: unknown frame kind: $kind"
                        ;;
                    esac
                  }

                  # Zero frames walked would mean an empty table or a
                  # broken read — both pass green without this check.
                  walked=$(jq length <<<"$frames")
                  if [ "$walked" -lt 1 ]; then
                    echo "fail: no guard frames to walk"
                    exit 1
                  fi
                  while IFS= read -r frame; do
                    check_frame "$frame"
                  done < <(jq -c '.[]' <<<"$frames")

                  if [ "$failures" -gt 0 ]; then
                    echo "$failures guard frame(s) failed"
                    exit 1
                  fi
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
