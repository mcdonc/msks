# The nested-VM micro-benchmark for #1327: one minimal test VM, and
# inside it the operations the nixos-host lane spends its slow
# stretches on, each timed on its own. The probe file is the lane's
# own guest archive, taken from the msks flake as a derivation (so
# the test VM's closure carries it and the store share exposes it).
# Run on the pool (L2) and on the pool host's bare metal (L1): the
# ratio per operation names where the nesting cost lands.
#
#   hash-share  : sha256 over the archive at its store path — through
#                 the store share (virtiofs, cache=always), the
#                 lane's own read path.
#   hash-disk   : sha256 over a copy on the VM's disk (virtio-blk).
#   read-*-dd   : plain 1 MiB reads of both paths, for a rate.
#   hash-cpu    : the same bytes hashed from a process's own memory
#                 (file read into RAM first) — no page cache, no IO.
#   spin-cpu    : a fixed integer loop — raw guest CPU speed.
{
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  # The msks flake is the checkout root this bench is a subdirectory
  # of. A relative path: input, resolved from this file's directory.
  inputs.msks.url = "path:../..";
  outputs =
    {
      self,
      nixpkgs,
      msks,
    }:
    let
      pkgs = import nixpkgs { system = "x86_64-linux"; };
      archive = msks.packages.x86_64-linux.guest-image-debian;
      script = pkgs.writeText "nestbench.sh" (builtins.readFile ./script.sh);
    in
    {
      checks.x86_64-linux.nestbench = pkgs.testers.runNixOSTest {
        name = "nestbench";
        meta.timeout = 900;
        nodes.machine = { pkgs, ... }: {
          virtualisation.memorySize = 8192;
          virtualisation.diskSize = 8192;
          virtualisation.cores = 2;
          environment.systemPackages = [ pkgs.python3 ];
          environment.etc."nestbench/archive.tar".source = archive;
        };
        testScript = ''
          machine.start()
          machine.wait_for_unit("multi-user.target")
          machine.succeed("ls -laL /etc/nestbench/archive.tar | head -1")
          machine.succeed("bash ${script} 2>&1 | tee /tmp/nestbench.out")
          print(machine.succeed("cat /tmp/nestbench.out"))
        '';
      };
    };
}
