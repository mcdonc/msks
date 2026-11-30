# The NixOS-host module test (#1256): the module run, not just
# evaluated. `checks.module` reads a configuration; this check boots
# two — NixOS VMs under the test framework's QEMU, the module's
# unit running inside them, and a workspace with a host share started
# by the module's own client. It is the lane that would have caught
# #1254 (a module whose generated msksd.yaml could not start a
# share, on a green tree): the share's start is the assertion.
#
# The shapes it covers, and the lanes they stay with:
#
#   - the module's default posture on `machine` — the shared socket on,
#     egress on, the uplink the test network's eth0 provides. The forward
#     the client's ssh uses needs the NIC.
#   - the egress-off branch on `egressoff` — the socket on, no egress
#     machinery at all: the unit carries no ambient egress capability,
#     the host loads no egress kernel module and arms no tap rule, and a
#     workspace created with --no-egress boots NIC-less over the
#     virtio-serial console. The egress stack's own runtime verdicts (the
#     consent chain, NAT, the resolver) stay with smoke-egress.yml, which
#     runs the dev daemon.
#   - nested KVM: the workspace's microvm runs first-level inside
#     the test VM, over the guest's own /dev/kvm. The framework's
#     QEMU passes the host CPU through (-cpu max, KVM acceleration
#     on a host that has /dev/kvm), and the kernel's kvm_intel
#     nests by default, so the guest's CPU carries VMX. A host
#     without nested KVM fails the KVM subtest's assertion by
#     name — the runner's /dev/kvm posture, not the module's.
#
# The guest archive rides the test VM's closure (environment.etc),
# imported through the module's client exactly as an operator
# would: `msks image import`, `msks create --share`, `msks ssh`.
{
  pkgs,
  guestArchive,
}:
pkgs.testers.runNixOSTest {
  name = "msks-host";

  meta = {
    maintainers = [ ];
    timeout = 1800;
  };
  nodes.machine =
    { ... }:
    {
      imports = [ ../module.nix ];

      # The module under its default listener (the socket) with one
      # operator: alice creates workspaces over it, bob is the
      # non-member the socket's group gate refuses. The uplink is
      # the test network's eth0 (a static 192.168.1.2/24 with no
      # default route — the workspace NATs behind it and the lane
      # asserts nothing about the internet).
      services.msksd = {
        enable = true;
        egress.uplink = "eth0";
        operators = [ "alice" ];
        # The host-share gate: alice's home is the one allowed root,
        # so the share below is expressible and nothing else is.
        settings.mount_host_roots = [ "/home/alice" ];
      };

      users.users.alice = {
        isNormalUser = true;
        # The operator: a socket member whose share mounts into the
        # workspace. 711 lets the daemon traverse the home it gates
        # and stats the share path (homeMode's default 700 would
        # refuse the create with "does not exist or is not a
        # directory" — the daemon's own view, not alice's).
        homeMode = "711";
        description = "the module test operator";
      };
      users.users.bob = {
        isNormalUser = true;
        # The non-member the socket's group gate refuses.
        description = "the module test non-member";
      };

      # The daemon's NFQUEUE pieces: the module loads the nftables
      # family and tun; the consent chain's queue modules land here,
      # the guest side of what the Debian setup tool's modprobe lands.
      # `kvm` warms the module cache; the vendor module
      # (kvm-intel/kvm-amd) is loaded by the script, whichever the
      # host CPU carries.
      boot.kernelModules = [
        "kvm"
        "nft_queue"
        "nfnetlink_queue"
      ];

      # The client's ssh session execs the host's ssh, and the
      # operator's key pair comes from ssh-keygen: nothing here
      # comes from the module.
      environment.systemPackages = [ pkgs.openssh ];

      # The guest archive, a store path the whole VM closure
      # carries: the import below reads it through /etc, the path
      # an operator would name.
      environment.etc."msks/guest-debian.tar".source = guestArchive;

      # The workspace's microvm: 2 GiB of the 6 GiB the daemon,
      # the daemon's tools, and the share's virtiofsd share with
      # it; the disk holds the store, the imported image, and the
      # workspace's volumes.
      virtualisation.memorySize = 6144;
      virtualisation.cores = 4;
      virtualisation.diskSize = 12288;
    };

  nodes.egressoff =
    { ... }:
    {
      imports = [ ../module.nix ];

      # The branch under test: the socket on (the module's default
      # listener) and egress off — no capability, no kernel modules,
      # no ip_forward, no tap rules, and the direct ExecStart. The
      # operator list joins the socket's access group; the module's
      # generated client config fills the socket listener in, so
      # alice's msks needs no environment.
      services.msksd = {
        enable = true;
        egress.enable = false;
        operators = [ "alice" ];
      };

      users.users.alice = {
        isNormalUser = true;
        # No share is configured, so the home keeps its default mode:
        # the share paths stay with the machine's egress-on posture.
        description = "the egress-off module test operator";
      };

      # The workspace's microvm needs nested KVM; the egress queue
      # modules the machine carries beside kvm stay off — the branch's
      # own posture. The vendor module (kvm-intel/kvm-amd) is loaded by
      # the script, whichever the host CPU carries.
      boot.kernelModules = [ "kvm" ];

      # The operator's key pair: the create plants it as the
      # workspace's identity, the same shape the machine's create uses.
      environment.systemPackages = [ pkgs.openssh ];

      # This VM's closure carries the guest archive too, imported
      # through the module's client at the path an operator would
      # name.
      environment.etc."msks/guest-debian.tar".source = guestArchive;

      # The workspace's microvm without a share: 2 GiB of 4 for the
      # guest, the daemon, and the imported image; no virtiofsd to
      # share memory with. The disk mirrors the machine's for the same
      # reasons: the store, the imported image, and the volumes.
      virtualisation.memorySize = 4096;
      virtualisation.cores = 2;
      virtualisation.diskSize = 12288;
    };

  testScript = ''
    import datetime as dt

    start_all()

    machine.wait_for_unit("msksd.service")
    machine.wait_for_file("/run/msks/msksd.sock")

    with subtest("the shared socket"):
        # The socket the module's unit serves: group msks (the
        # access group, its members connect with no token) and
        # mode 0660 (the daemon and the group, no one else).
        stat = machine.succeed("stat -c '%G %a' /run/msks/msksd.sock").strip()
        assert stat == "msks 660", f"socket is {stat!r}, not 'msks 660'"

    with subtest("the workspace VM's KVM"):
        # Nested KVM: the framework's QEMU exposed VMX/SVM to the
        # guest. A failure here names the host's /dev/kvm posture,
        # not the module's.
        machine.succeed(
            "grep -Eq 'vmx|svm' /proc/cpuinfo"
            " || { echo 'the test VM CPU carries no VMX/SVM: nested KVM"
            " is unavailable (this host /dev/kvm does not nest)'; exit 1; }"
        )
        machine.succeed("modprobe kvm-intel || modprobe kvm-amd")
        machine.succeed("test -e /dev/kvm")

    with subtest("the helper's wrapper is installed setuid"):
        # The wrapper service composes one chmod string —
        # u+s,g-s,<permissions> — and a `u=` permissions clause
        # clears the setuid bit the u+s before it just set, so the
        # wrapper lands 0750 and every cross-owner share fails at
        # the helper's euid check (the eval check reads the option,
        # not the file: this is the assertion that caught it).
        mode = machine.succeed(
            "stat -c '%A %U:%G' /run/wrappers/bin/msks-virtiofsd-as"
        ).strip()
        assert mode == "-rwsr-x--- root:msksd", (
            f"the wrapper is {mode!r}, not '-rwsr-x--- root:msksd'"
        )

    # The operator's pieces: a key pair the create plants as the
    # workspace's identity, and the share's host tree.
    machine.succeed("su - alice -c 'mkdir -p ~/.ssh ~/share'")
    machine.succeed(
        "su - alice -c 'ssh-keygen -t ed25519 -N \"\" "
        "-C module-host-test -f ~/.ssh/id_msks >/dev/null'"
    )
    machine.succeed(
        "su - alice -c 'echo module-host-share > ~/share/who.txt'"
    )

    with subtest("a member connects with no token"):
        # Over the socket, peer-credential authentication: the
        # msks group is the whole configuration.
        machine.succeed("su - alice -c 'msks image ls'")

    with subtest("a non-member cannot connect"):
        # bob holds no msks membership: the connect fails at the
        # socket, and the client names the dial failure.
        machine.fail("su - bob -c 'msks image ls'")

    with subtest("the guest image import"):
        machine.succeed(
            "su - alice -c 'msks image import /etc/msks/guest-debian.tar'"
        )

    with subtest("the workspace boots with a share"):
        # Small for a lane VM: 2 vCPU, 2 GiB, a 1 GiB root
        # overlay and a 128 MiB home. The share is alice's tree,
        # mounted at /mnt/share in the guest.
        machine.succeed(
            "su - alice -c 'MSKSC_IDENTITY_FILE=~/.ssh/id_msks "
            "msks create --start --cpus 2 --mem-mib 2048 "
            "--root-mib 1024 --home-mib 128 "
            "--share ~/share:/mnt/share module-ws'"
        )
        try:
            machine.wait_until_succeeds(
                "su - alice -c 'msks ls' | grep -w running"
            )
        except Exception:
            machine.succeed(
                "journalctl -u msksd --no-pager -n 100 || true"
            )
            machine.succeed("su - alice -c 'msks ls' || true")
            raise

    with subtest("the share's virtiofsd runs as the owner"):
        # #1254's own regression class, asserted at the process
        # level: the daemon execs the share's virtiofsd through
        # the setuid helper as the workspace's owner, not as the
        # daemon's account.
        ps = machine.succeed("ps -eo user:32,comm=")
        rows = [line.split() for line in ps.splitlines() if line.strip()]
        owners = {row[0] for row in rows if row[-1] == "virtiofsd"}
        assert "alice" in owners, f"no virtiofsd running as alice:\n{ps}"

    with subtest("the share is readable from the guest"):
        # The whole path: the guest mounted the share's virtiofs
        # device, and the bytes the host wrote read back through
        # the workspace's ssh (the forward over the tap, the
        # identity the create planted).
        out = machine.wait_until_succeeds(
            "su - alice -c 'MSKSC_IDENTITY_FILE=~/.ssh/id_msks "
            "msks ssh module-ws cat /mnt/share/who.txt'"
        )
        assert "module-host-share" in out, f"guest read {out!r}"

    with subtest("a unit restart stops the running workspace"):
        # The upgrade path: `nixos-rebuild switch` restarts the unit
        # while the workspace runs. The restart stops it on the way
        # down, and the operator's start afterwards brings the
        # workspace back to running and its share back to reading
        # (#1278): the unit's KillMode=mixed leaves the VMMs alone
        # while the daemon's exit stop presses each guest's power
        # button, so the first boot's ssh host keys reach the overlay
        # and the started-again guest's sshd listens again. The 90s
        # bound is the unit's stop timeout (systemd's
        # DefaultTimeoutStopSec — the module sets no TimeoutStopSec):
        # a restart that outlives it means the stop path hung and
        # systemd is killing the cgroup, and the lane fails here
        # instead of sitting out the driver's 15-minute default.
        machine.succeed("su - alice -c 'msks ls' | grep -w running")
        machine.succeed(
            "systemctl restart msksd.service",
            timeout=dt.timedelta(seconds=90),
        )
        machine.wait_for_unit("msksd.service")
        machine.wait_until_succeeds(
            "su - alice -c 'msks ls' | grep -w stopped"
        )
        ps = machine.succeed("ps -eo user:32,comm=")
        rows = [line.split() for line in ps.splitlines() if line.strip()]
        owners = {row[0] for row in rows if row[-1] == "virtiofsd"}
        assert "alice" not in owners, (
            f"a virtiofsd survived the restart:\n{ps}"
        )
        machine.succeed("su - alice -c 'msks start module-ws'")
        machine.wait_until_succeeds(
            "su - alice -c 'msks ls' | grep -w running"
        )
        # The restarted workspace reads its share again inside the
        # first-boot window (the first boot's read above measured
        # 16-19s; 60s is three times that, and the driver's default
        # wait of 15 minutes would pass a fix that only shortens a
        # stall instead of removing it).
        out = machine.wait_until_succeeds(
            "su - alice -c 'MSKSC_IDENTITY_FILE=~/.ssh/id_msks "
            "msks ssh module-ws cat /mnt/share/who.txt'",
            timeout=dt.timedelta(seconds=60),
        )
        assert "module-host-share" in out, f"guest read {out!r}"

    with subtest("the workspace stops clean"):
        # The stop path on the module host: the row reads stopped,
        # and the share's virtiofsd leaves with the workspace — the
        # teardown reaps it with the VMM (the daemon cannot signal
        # another uid's process).
        machine.succeed("su - alice -c 'msks stop module-ws'")
        machine.wait_until_succeeds(
            "su - alice -c 'msks ls' | grep -w stopped"
        )
        ps = machine.succeed("ps -eo user:32,comm=")
        rows = [line.split() for line in ps.splitlines() if line.strip()]
        owners = {row[0] for row in rows if row[-1] == "virtiofsd"}
        assert "alice" not in owners, f"a virtiofsd survived the stop:\n{ps}"

    # --- the egress-off branch (#1272) --------------------------------
    # The second posture: the module with egress off, the socket on,
    # and a workspace that boots without a NIC. The daemon's console
    # serves over virtio-serial, which needs no net machinery, so the
    # row's `running` is the whole boot verdict; the share and forward
    # paths stay with the machine's egress-on posture.

    egressoff.wait_for_unit("msksd.service")
    egressoff.wait_for_file("/run/msks/msksd.sock")

    with subtest("the egress-off unit serves the socket"):
        # Over the socket, peer-credential authentication: the msks
        # group is the whole configuration, no token involved.
        egressoff.succeed("su - alice -c 'msks image ls'")

    with subtest("the egress-off branch carries no egress capability"):
        # The branch's set is empty: with the socket on and no TCP
        # listener, nothing arms CAP_NET_ADMIN or
        # CAP_NET_BIND_SERVICE. systemd prints the property with an
        # empty value (the bounding set, by contrast, prints
        # lowercased and reordered — the ambient property is the one
        # with a stable spelling).
        caps = egressoff.succeed(
            "systemctl show msksd -p AmbientCapabilities"
        ).strip()
        assert caps == "AmbientCapabilities=", (
            f"the branch's ambient set is {caps!r}, not empty"
        )

    with subtest("the egress-off branch loads no egress kernel module"):
        # tun is the tap module: loaded by nothing else in this VM, so
        # its absence is the branch's unarmed posture. The pin covers
        # tun alone: the list's other six modules need a per-module
        # grep to pin (conntrack has host-side users), and the
        # capability subtest carries the executed sensitivity proof.
        egressoff.fail("lsmod | grep -w tun")

    with subtest("the egress-off branch arms no forwarding"):
        # The module sets ip_forward only with egress on; the kernel
        # default and the branch both read 0.
        fwd = egressoff.succeed(
            "cat /proc/sys/net/ipv4/ip_forward"
        ).strip()
        assert fwd == "0", f"ip_forward reads {fwd!r}"

    with subtest("the egress-off branch adds no firewall rule"):
        # The landed ruleset view: with egress off the module trusts
        # no tap prefix, so iptables-save holds no msks- string. The
        # node keeps the framework's default iptables backend: the
        # evaluated nftables branch is pinned by checks.module, and
        # a nftables-pinned node's runtime is unproven here.
        rules = egressoff.succeed("iptables-save")
        assert "msks-" not in rules, (
            "a msks- rule landed in the host firewall"
        )

    with subtest("the egress-off workspace VM's KVM"):
        # Nested KVM, the machine's own check: the framework's QEMU
        # exposed VMX/SVM to the guest. A failure here is the host's
        # /dev/kvm posture, not the module's.
        egressoff.succeed(
            "grep -Eq 'vmx|svm' /proc/cpuinfo"
            " || { echo 'the test VM CPU carries no VMX/SVM: nested KVM"
            " is unavailable (this host /dev/kvm does not nest)'; exit 1; }"
        )
        egressoff.succeed("modprobe kvm-intel || modprobe kvm-amd")
        egressoff.succeed("test -e /dev/kvm")

    egressoff.succeed("su - alice -c 'mkdir -p ~/.ssh'")
    egressoff.succeed(
        "su - alice -c 'ssh-keygen -t ed25519 -N \"\" "
        "-C module-host-egress-off -f ~/.ssh/id_msks >/dev/null'"
    )

    with subtest("the egress-off guest image import"):
        egressoff.succeed(
            "su - alice -c 'msks image import /etc/msks/guest-debian.tar'"
        )

    with subtest("a workspace boots without a NIC"):
        # --no-egress: the client defaults to a networked workspace,
        # and the daemon refuses that ask under the branch (the
        # egress manager is disabled). The NIC-less boot is the
        # branch's own posture; the console and the row's running
        # need no tap.
        egressoff.succeed(
            "su - alice -c 'MSKSC_IDENTITY_FILE=~/.ssh/id_msks "
            "msks create --start --no-egress --cpus 2 --mem-mib 2048 "
            "--root-mib 1024 --home-mib 128 module-ws-off'"
        )
        try:
            egressoff.wait_until_succeeds(
                "su - alice -c 'msks ls' | grep -w running"
            )
        except Exception:
            egressoff.succeed(
                "journalctl -u msksd --no-pager -n 100 || true"
            )
            egressoff.succeed("su - alice -c 'msks ls' || true")
            raise

    with subtest("the host holds no msks tap"):
        # The daemon armed no tap for the NIC-less workspace: no
        # interface matching the module's tap prefix exists.
        egressoff.fail("ip -o link show | grep 'msks-'")

    with subtest("the NIC-less workspace stops clean"):
        # The stop path under the branch: the row reads stopped,
        # and the teardown armed nothing to leave behind.
        egressoff.succeed("su - alice -c 'msks stop module-ws-off'")
        egressoff.wait_until_succeeds(
            "su - alice -c 'msks ls' | grep -w stopped"
        )
        egressoff.fail("ip -o link show | grep 'msks-'")
  '';
}
