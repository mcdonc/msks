# The NixOS-host module test (#1256): the module run, not just
# evaluated. `checks.module` reads a configuration; this check boots
# four NixOS VMs under the test framework's QEMU, the module's unit
# running inside them, and a workspace with a host share started by
# the module's own client. It is the lane that would have caught
# #1254 (a module whose generated msksd.yaml could not start a
# share, on a green tree): the share's start is the assertion.
#
# The shapes it covers, and the lanes they stay with:
#
#   - the module's default posture on `machine` — the shared socket on,
#     egress on, the uplink pinned to eth0, the user-mode NIC the
#     framework's QEMU serves. The forward the client's ssh uses needs
#     an uplink.
#   - the egress-off branch on `egressoff` — the socket on, no egress
#     machinery at all: the unit carries no ambient egress capability,
#     the host loads no egress kernel module and arms no tap rule, and a
#     workspace created with --no-egress boots NIC-less over the
#     virtio-serial console. The egress stack's deeper runtime
#     verdicts (the consent chain, NAT behind real guest traffic)
#     stay with smoke-egress.yml, which runs the dev daemon.
#   - the egress uplink resolver on `routed` and `unrouted` — the
#     bare enable's branch a pinned egress.uplink never reaches.
#     `routed` boots with a default route: the unit's ExecStartPre
#     resolves the route's device into MSKSD_EGRESS_UPLINK and the
#     daemon's NAT masquerade names it. `unrouted` boots without one:
#     the pre-start's refusal loops (the journal sentence, NRestarts
#     climbing) until the route the test adds brings the unit up.
#   - nested KVM: the workspace's microvm runs first-level inside
#     the test VM, over the guest's own /dev/kvm. The framework's
#     QEMU passes the host CPU through (-cpu max, KVM acceleration
#     on a host that has /dev/kvm), and the kernel's kvm_intel
#     nests by default, so the guest's CPU carries VMX. A host
#     without nested KVM fails the KVM subtest's assertion by
#     name — the runner's /dev/kvm posture, not the module's.
#
# The guest archive is in the test VM's closure twice over:
# seeded through the module on `machine`
# (services.msksd.seedImages and defaultImage, #1274 — the paved
# path a fresh host takes, asserted at the unit's first start
# before any import the test types), and imported through the
# module's client exactly as an operator would (`msks image
# import`, the client path, a re-registration of the already-seeded
# content; `msks create --share`, `msks ssh`).
{
  pkgs,
  packages,
  guestArchive,
}:
let
  # #1289: the module the way a consumer's host imports it — the
  # flake's package set applied, so the daemon the VMs run is the
  # flake's pinned build, the default every consumer gets.
  module = import ../module.nix { inherit packages; };
in
pkgs.testers.runNixOSTest {
  name = "msks-host";

  meta = {
    maintainers = [ ];
    # 2700s→5400s: the first boot's skeleton copies (the
    # per-user pi and Claude Code installs, #1428 and #1429)
    # write ~1 GiB and ~35,000 inodes through two levels of
    # virtual disks on the pool's slower runner class, past the
    # 900s the first ssh read's wait once allowed — the budget
    # holds that plus the restart and egress legs.
    timeout = 5400;
  };
  nodes.machine =
    { ... }:
    {
      imports = [ module ];

      # The module under its default listener (the socket) with one
      # operator: alice creates workspaces over it, bob is the
      # non-member the socket's group gate refuses. The uplink is
      # eth0, the user-mode NIC the framework's QEMU serves (the
      # test network's static 192.168.1.2/24 lives on eth1): the
      # workspace NATs behind it and the lane asserts nothing about
      # the internet.
      services.msksd = {
        enable = true;
        egress.uplink = "eth0";
        operators = [ "alice" ];
        # The host-share gate: alice's home is the one allowed root,
        # so the share below is expressible and nothing else is.
        settings.mount_host_roots = [ "/home/alice" ];
        # The Nix-native seeding (#1274): the option writes the
        # archive's store path into the generated msksd.yaml, and
        # the daemon imports it at startup — the paved path a fresh
        # module host takes to its first workspace, asserted below
        # before any import the test types. defaultImage designates
        # it, so the create below boots it with no import typed.
        seedImages = [ guestArchive ];
        defaultImage = guestArchive;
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
      # carries: the seeding above names the store path directly,
      # and the import below reads it through /etc, the path an
      # operator would name.
      environment.etc."msks/guest-debian.tar".source = guestArchive;

      # The workspace's microvm: 2 GiB of the 6 GiB the daemon,
      # the daemon's tools, and the share's virtiofsd share with
      # it; the disk holds the store, the imported image, and the
      # workspace's volumes. The image grew with the per-user
      # Claude Code staging (#1429, ~1 GiB baked into the
      # archive): the import's admission counts the archive twice
      # (the retained copy plus its unpacked cache), and 12 GiB
      # no longer cleared the floor plus the bytes.
      virtualisation.memorySize = 6144;
      virtualisation.cores = 4;
      virtualisation.diskSize = 16384;
    };

  nodes.egressoff =
    { ... }:
    {
      imports = [ module ];

      # The branch under test: the socket on (the module's default
      # listener) and egress off — no capability, no kernel modules,
      # no ip_forward, no tap rules, and no uplink resolver. The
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
      # reasons: the store, the imported image, and the volumes —
      # and the same #1429 image growth.
      virtualisation.memorySize = 4096;
      virtualisation.cores = 2;
      virtualisation.diskSize = 16384;
    };

  # The resolver's success path (#1270): the bare enable — egress
  # on, no egress.uplink — on a host whose default route exists at
  # boot. The framework's QEMU hands every VM a user-mode NIC that
  # takes eth0, and the vlan NICs land at eth1 and eth2; the DHCP
  # client is off so the user NIC's lease (and the default route it
  # installs) never lands, and the only default route is the one
  # declared here, over the second vlan's eth2. The route's device
  # is not eth0 on purpose: the settings layer's own fallback
  # uplink is eth0, so a resolver whose environment line no longer
  # reaches the daemon masquerades behind eth0 and the lane's
  # oifname assertion fails — the mutation the pinned egress.uplink
  # on `machine` can never catch. The gateway address answers
  # nothing (no node holds it, nothing routes through it): the
  # resolver reads the entry, and the NAT rule it drives is the
  # assertion. No workspace boots, so the node carries no operator,
  # no guest archive, and no KVM.
  nodes.routed =
    { ... }:
    {
      imports = [ module ];

      services.msksd.enable = true;

      # The default route the resolver reads at each start: the
      # scripted networking lands it in network-addresses-eth2,
      # wanted by network-online.target, before the unit starts.
      networking.defaultGateway = {
        address = "192.168.2.1";
        interface = "eth2";
      };

      # The DHCP client off (the user NIC's lease carries a default
      # route) and two vlan NICs: eth1 on the test network, eth2 on
      # the route's vlan (192.168.2.3/24).
      networking.useDHCP = false;
      virtualisation.vlans = [
        1
        2
      ];

      # The lane's own tooling: nft reads the daemon's ruleset.
      environment.systemPackages = [ pkgs.nftables ];

      # The daemon alone: 2 GiB, no workspace to boot.
      virtualisation.memorySize = 2048;
    };

  # The resolver's failure path (#1270): the same bare enable with
  # no default route at all — the refusal loop from boot. The DHCP
  # client is off for the same reason as routed's, so nothing
  # installs a default route until the test adds one; the recovery
  # route below names eth2, so the daemon that comes up
  # masquerades behind the device the resolver found, not the
  # settings layer's eth0 fallback. No workspace boots: the loop
  # and its recovery are the whole subject.
  nodes.unrouted =
    { ... }:
    {
      imports = [ module ];

      services.msksd.enable = true;

      # No DHCP lease, no gateway: no default route exists until
      # the test adds one.
      networking.useDHCP = false;
      virtualisation.vlans = [
        1
        2
      ];

      # The lane's own tooling: nft reads the daemon's ruleset and
      # ip adds the recovery route.
      environment.systemPackages = [
        pkgs.nftables
        pkgs.iproute2
      ];

      # The daemon alone, once the route arrives: 2 GiB.
      virtualisation.memorySize = 2048;
    };

  testScript = ''
    import datetime as dt
    import json

    start_all()

    # --- the egress uplink resolver (#1270) --------------------------
    # First in the script on purpose: unrouted's refusal loop
    # starts at that node's boot, and this section's route-add is
    # what ends it. Ahead of the machine's workspace section the
    # loop is bounded by the nodes' own boots; behind it the loop
    # runs as long as the machine's workspaces take, and the
    # #1266 pool carries those several times slower than a hosted
    # draw.
    # The bare enable's branch (#801, #1295): egress on with no
    # egress.uplink, the unit's ExecStart names the daemon directly
    # and its ExecStartPre reads the default route's device off
    # ip(8) into an environment file the unit reads as
    # MSKSD_EGRESS_UPLINK. Both nodes keep the DHCP client off, so
    # the user-mode NIC the framework's QEMU serves at eth0
    # installs no default route: the routes below are the whole
    # routing story. The settings layer's own fallback uplink is
    # eth0, so the routes name the second vlan NIC: a resolver whose
    # environment line no longer reaches the daemon masquerades
    # behind eth0 and the oifname assertions below fail — the
    # mutation the pinned egress.uplink on `machine` can never
    # catch. Neither node boots a workspace: the daemon and its
    # shared NAT table are the whole subject.

    with subtest("the resolver starts the daemon behind the route's device"):
        # routed boots with its default route installed: the
        # pre-start resolves eth2, the daemon reads it as
        # MSKSD_EGRESS_UPLINK, and the shared NAT table the daemon
        # arms at startup masquerades out the device the pre-start
        # picked — an oifname only that variable can spell.
        routed.wait_for_unit("msksd.service", timeout=dt.timedelta(seconds=300))
        routed.wait_for_file(
            "/run/msks/msksd.sock",
            timeout=dt.timedelta(seconds=300),
        )
        # The pre-start's own output, the file the unit read: the
        # device the resolver found off the route, as the
        # environment line the daemon's start consumed (#1295).
        line = routed.succeed("cat /run/msks/egress-uplink").strip()
        assert line == "MSKSD_EGRESS_UPLINK=eth2", (
            f"the resolver wrote {line!r}, not 'MSKSD_EGRESS_UPLINK=eth2'"
        )
        routed.wait_until_succeeds(
            "nft list ruleset | grep 'oifname \"eth2\" masquerade'",
            timeout=dt.timedelta(seconds=120),
        )

    with subtest("a missing route fails the start with the resolver's sentence"):
        # unrouted holds no default route: the pre-start exits 1
        # with the sentence naming the setting, and Restart=always
        # (StartLimitIntervalSec=0) keeps the retry loop running —
        # the same auto-restart shape the TCP lane's fail-closed
        # secrets contract holds. The wait spans the VM's boot.
        unrouted.wait_until_succeeds(
            "systemctl show -p SubState msksd | grep -qw auto-restart",
            timeout=dt.timedelta(seconds=300),
        )
        unrouted.wait_until_succeeds(
            "journalctl -u msksd --no-pager | grep -F"
            " 'msksd: no default route to NAT egress behind;"
            " set services.msksd.egress.uplink'",
            timeout=dt.timedelta(seconds=300),
        )
        # The loop's own clock: the restart count climbs while the
        # route stays missing.
        before = int(
            unrouted.succeed("systemctl show msksd -p NRestarts")
            .strip()
            .split("=")[1]
        )
        unrouted.succeed("sleep 5")
        after = int(
            unrouted.succeed("systemctl show msksd -p NRestarts")
            .strip()
            .split("=")[1]
        )
        assert after > before, (
            f"NRestarts sat at {before} while the retry loop ran"
        )

    with subtest("the route's arrival brings the unit up"):
        # The retry loop's documented payoff: the next restart
        # re-runs the pre-start, the route now resolves, and the
        # daemon comes up masquerading behind the device it found.
        # The gateway is on-link through eth2 and answers nothing —
        # the resolver reads the entry, no traffic routes through it.
        unrouted.succeed("ip route add default via 192.168.2.1 dev eth2")
        unrouted.wait_for_unit("msksd.service", timeout=dt.timedelta(seconds=300))
        unrouted.wait_for_file(
            "/run/msks/msksd.sock",
            timeout=dt.timedelta(seconds=300),
        )
        unrouted.wait_until_succeeds(
            "nft list ruleset | grep 'oifname \"eth2\" masquerade'",
            timeout=dt.timedelta(seconds=120),
        )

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
        # msks group is the whole configuration. The wait, not a
        # bare succeed: this first ls can sit inside the lifespan's
        # seed sweep (the socket binds before the sweep finishes),
        # and on a slow-enough runner the sweep outlasts the
        # client's 120-second read window — the #1266 pool drew
        # one (its import ran past 135s against ~48s hosted), and
        # the bare succeed failed on that timeout, not on auth.
        # The subtest below waits the same wait.
        machine.wait_until_succeeds("su - alice -c 'msks image ls'")

    with subtest("the seeded catalog at first start"):
        # The module's seeding (#1274): seedImages put the guest
        # archive's store path into the generated msksd.yaml, the
        # daemon imported it at startup, and defaultImage designated
        # it as the image a bare create boots. The row and the
        # designation read back through the client, with no import
        # typed by the test. The listing's own answer is the
        # synchronization: the unit binds the socket before the
        # lifespan's seed sweep finishes, and the first ls that
        # answers arrives after it (the member subtest above sat
        # ~48s in the import on the verified run); the wait below is
        # belt-and-braces over that ordering.
        machine.wait_until_succeeds(
            "su - alice -c 'msks image ls' | grep -w debian"
        )
        rows = json.loads(
            machine.succeed("su - alice -c 'msks image ls --json'")
        )
        assert len(rows) == 1, f"the seeded catalog holds {len(rows)} rows"
        assert rows[0]["name"] == "debian", rows[0]
        assert rows[0]["default"] is True, (
            "the seeded image holds no default designation"
        )
        # The designation itself, not the sole-entry fallback the
        # listing's default flag also answers to: the daemon's
        # bootstrap_default_image wrote the pointer file, and its
        # content is the row's hash. Without defaultImage reaching
        # the yaml the file is absent and a sole row still reads
        # default — this is the assertion that tells them apart.
        pointer = machine.succeed(
            "cat /var/lib/msksd/images/default"
        ).strip()
        assert pointer == rows[0]["hash"], (
            f"the default pointer holds {pointer!r}, not the row's hash"
        )

    with subtest("a non-member cannot connect"):
        # bob holds no msks membership: the connect fails at the
        # socket, and the client names the dial failure.
        machine.fail("su - bob -c 'msks image ls'")

    with subtest("the guest image import"):
        # The client path: the import POSTs the archive over the
        # shared socket, from the /etc path an operator would name.
        # The content is already seeded, and the re-registration is
        # idempotent — the row refreshes in place and the endpoint
        # answers with the same identity (#1274 keeps this subtest
        # for the import path a module-seeded host no longer needs).
        machine.succeed(
            "su - alice -c 'msks image import /etc/msks/guest-debian.tar'"
        )

    with subtest("the workspace boots with a share"):
        # Small for a lane VM: 2 vCPU, 2 GiB, a 1 GiB root
        # overlay (clamped up to the image's own size) and a
        # 2048 MiB home (the create floor since #1429 — the home
        # carries two skeleton copies, the placeholder msks
        # user's and the login user's, each with the per-user pi
        # and Claude Code installs). The share is alice's tree,
        # mounted at /mnt/share in the guest.
        machine.succeed(
            "su - alice -c 'MSKSC_IDENTITY_FILE=~/.ssh/id_msks "
            "msks create --start --cpus 2 --mem-mib 2048 "
            "--root-mib 1024 --home-mib 2048 "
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
        # identity the create planted). The bound is the default
        # wait's 900s grown past: this read waits out the first
        # boot's skeleton copies (the per-user pi and Claude Code
        # installs, #1428 and #1429, ~1 GiB), which a fast host
        # finishes in under a minute and the pool's nested disks
        # take many more — the pre-#1426 pool read already ran 9x
        # a hosted one. A timeout
        # dumps the guest's own serial log and the daemon's tail
        # before failing: the wait's verdict alone cannot say
        # whether the guest was still copying or wedged.
        try:
            out = machine.wait_until_succeeds(
                "su - alice -c 'MSKSC_IDENTITY_FILE=~/.ssh/id_msks "
                "msks ssh module-ws cat /mnt/share/who.txt'",
                timeout=dt.timedelta(seconds=3600),
            )
        except Exception:
            # The guest's own console is the only window into its
            # boot state (the serial log does not exist here):
            # drive the autologin root shell through the client
            # and print what the guest says about itself.
            _status, out = machine.execute(
                "printf '\\ncloud-init status --long; "
                "tail -n 20 /var/log/cloud-init.log; "
                "df -h / /home; ls -la /home; "
                "ps -eo comm= | sort | uniq -c | sort -rn | head -6"
                "\\n' "
                "| timeout 90 script -qec "
                "\"su - alice -c 'MSKSC_IDENTITY_FILE=~/.ssh/id_msks "
                "msks console module-ws'\" /dev/null 2>&1 | tail -n 260"
            )
            print(f"=== guest console evidence:\n{out}")
            _status, out = machine.execute(
                "journalctl -u msksd --no-pager | tail -n 40"
            )
            print(f"=== msksd tail:\n{out}")
            raise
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
        # 16-19s hosted). The bound spans the lane's two runner
        # classes: the #1266 pool boots the workspace guest several
        # times slower (its first read ran ~187s, and the restarted
        # one blew the 60s bound this replaces at 97s), so 300s
        # clears a healthy pool run with margin while staying far
        # under the driver's 15-minute default — a fix that only
        # shortens a stall still trips it.
        out = machine.wait_until_succeeds(
            "su - alice -c 'MSKSC_IDENTITY_FILE=~/.ssh/id_msks "
            "msks ssh module-ws cat /mnt/share/who.txt'",
            timeout=dt.timedelta(seconds=300),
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
            "--root-mib 1024 --home-mib 2048 module-ws-off'"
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
