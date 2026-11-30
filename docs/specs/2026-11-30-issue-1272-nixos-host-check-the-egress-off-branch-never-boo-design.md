# The host check's egress-off node (#1272)

## Purpose and scope

The NixOS module's egress-off branch runs the daemon with no egress
capability, no egress kernel modules, no `ip_forward`, and no tap rules in
the host firewall. A workspace boots under it without a NIC, over the
virtio-serial console. No check boots a host on this branch today: the host
check runs the socket-plus-egress posture, the TCP lane boots no workspace,
the eval check reads the branch as strings, and the egress smoke suite runs
the dev daemon, not the module unit.

This specification adds a second node to the host check's lane
(`nix/tests/host.nix`, `checks.host`). The node runs the module with
`services.msksd.egress.enable = false`, serves the shared socket, boots a
NIC-less workspace, and pins the branch's unarmed posture. The lane is the
deliverable. No daemon, client, or module code changes are in scope.

## Inputs and current behavior

Inspected base: `origin/main`, `57f50ee3`, the tree this branch carries.

- `nix/tests/host.nix` boots one node, `machine`, with the module's default
  posture: the socket on, egress on, the uplink the test network provides.
  Its header scopes egress-off out of the lane and leaves the egress
  verdicts with `smoke-egress.yml`. That workflow boots the dev daemon on
  an Ubuntu runner. The module's unit is never imported there.
- `nix/tests/host-tcp.nix` runs the module's egress-off unit on its server
  node, but boots no workspace. Its comment defers workspace boots to
  `checks.host`. The lane's value is that it runs on every runner class,
  and a workspace boot would end that.
- `nix/module.nix` branches on `cfg.egress.enable` in four places: the
  capability set (`capabilities`), `boot.kernelModules` and the
  `net.ipv4.ip_forward` sysctl, the host firewall's tap rules
  (`trustedInterfaces` under iptables, `extraInputRules` and
  `extraForwardRules` under nftables), and the `ExecStart` choice. The
  egress-off socket host evaluates to an empty ambient set and a bounding
  set of the helper's three.
- `checks.module` pins both branches as evaluated values, including the
  empty capability set, the missing `tun` module, and both firewall
  backends' evaluated rules. Nothing executes them.
- The daemon's no-NIC path: `NetManager.start`
  (`src/msks/msks/net/manager/core.py`) reads the settings and records
  `disabled` when `settings.net.enabled` is false. It applies no nftables
  table and loads nothing. `attach` returns `None` for a workspace that
  asks for no egress, `vm_net` (`src/msks/msks/microvm/local/config.py`)
  builds no net device for a `None` attachment, and the start path sets the
  row to `running` after the launch. A workspace that asks for egress under
  a disabled manager is refused with `requests egress but egress is not
enabled`.
- The client's create defaults to egress on
  (`src/msks/msks/spec/vm.py`, `egress: bool = True`). The operator must
  pass `--no-egress` to boot NIC-less. The row's status comes from the
  launch path, not from the console: `running` means the microvm launched.

## The verified egress-off behavior on this base

The planner ran a throwaway `runNixOSTest` against this base with the node
this specification proposes: the module imported, `egress.enable = false`,
one operator, `kvm` alone in `boot.kernelModules`, the Debian guest archive
through `environment.etc`, and a 4096 MiB VM. The run was green in
seventy-eight seconds. The findings:

- The unit is active and the socket serves `msks image ls` for the operator
  with no token.
- `systemctl show msksd -p AmbientCapabilities` prints
  `AmbientCapabilities=` with nothing after it. The branch's set is empty,
  and the runtime spelling matches.
- `systemctl show msksd -p CapabilityBoundingSet` prints
  `cap_setgid cap_setuid cap_setpcap`. systemd lowercases and reorders the
  bounding set, so the runtime assertion reads the ambient property, whose
  spelling is stable.
- `lsmod` holds no `tun`. `/proc/sys/net/ipv4/ip_forward` reads `0`.
  `iptables-save` holds no `msks-` string.
- `msks image import` completes in about twenty-eight seconds.
  `msks create --start --no-egress` with a 2 GiB guest reaches `running`
  in about five and a half seconds. No `msks-` interface exists on the
  host while the workspace runs.
- `msks stop` reads `stopped` in about sixteen seconds. Still no `msks-`
  interface.
- The test framework rejects `networking.firewall.backend = "nftables"`
  on a node: the NAT module's default `extraCommands` trip the nftables
  backend's incompatibility assertion. A lane node cannot pin the nftables
  backend, so the landed firewall view is `iptables-save`.

## Approaches

A second node in the existing host-check lane. The node is the issue's own
proposal, and the lane's closure already carries every piece the node
needs: the module, the wheel, the guest archive, and an operator. The CI
cost is the same job, about fifty seconds longer.

Three alternatives were dropped. A separate `checks.host-egress-off` lane
would add a third workflow job that rebuilds the same closure to reach a
state one node reaches, and the issue asks for the node in this check.
Booting a workspace on `host-tcp`'s server node would break that lane's
contract. That lane boots no workspace, which is why it runs on every
runner class. Its own comment defers workspace boots to `checks.host`. A
mid-test `nixos-rebuild switch` on the existing machine would conflate
both postures on one host and rest on a fragile config swap where a fresh
node is deterministic.

## Domain and architecture

This is a test-lane extension, not an architectural change. It defines no
module, interface, seam, or adapter. It observes the module's existing unit
and the daemon's existing no-NIC path through the module's own client. No
glossary, context map, or ADR exists in this checkout, and none is needed
for a test node. Domain modeling and codebase design do not apply.

Frontend design does not apply: the change has no browser-visible surface.
It is a VM test node and documentation edits.

## The node

The node joins `nix/tests/host.nix` beside `machine` as `egressoff`, and
its script section runs after the machine's last subtest, "the workspace
stops clean". The machine's workspace is stopped by then, so the two
workspace microvms never run at the same time.

```nix
nodes.egressoff =
  { ... }:
  {
    imports = [ ../module.nix ];

    services.msksd = {
      enable = true;
      egress.enable = false;
      operators = [ "alice" ];
    };

    users.users.alice = {
      isNormalUser = true;
      description = "the egress-off module test operator";
    };

    boot.kernelModules = [ "kvm" ];

    environment.systemPackages = [ pkgs.openssh ];

    environment.etc."msks/guest-debian.tar".source = guestArchive;

    virtualisation.memorySize = 4096;
    virtualisation.cores = 2;
    virtualisation.diskSize = 12288;
  };
```

The decisions:

- The socket stays on (the module's default listener) and no TCP listener
  is configured, so the ambient set is the branch's empty one. No port
  below 1024 is served, so nothing adds `CAP_NET_BIND_SERVICE`.
- `operators = [ "alice" ]` joins the socket's access group. The module's
  generated client config fills the socket listener in, so the operator's
  `msks` needs no environment.
- `boot.kernelModules` holds `kvm` alone. The machine's node carries the
  egress queue modules beside it; this node carries none of them, which is
  the branch's own posture. The script loads the vendor module the same
  way the machine's KVM subtest does.
- No share is configured, so `mount_host_roots` stays unset and alice's
  home keeps its default mode. The share paths stay with the machine's
  egress-on posture, where the forward the client's ssh uses exists.
- The firewall backend is left at the framework's default. The node cannot
  pin nftables (see the verified behavior above), and the default iptables
  view is the one the assertion reads.
- 4096 MiB and 2 cores hold the 2 GiB guest, the daemon, and the imported
  image with no share to share memory with. The disk mirrors the machine's
  12288 MiB for the same reasons: the store, the imported image, and the
  workspace's volumes.

The script section, after the machine's final subtest:

1. `egressoff.wait_for_unit("msksd.service")` and
   `wait_for_file("/run/msks/msksd.sock")`. The unit is active and the
   daemon serves the socket.
2. `su - alice -c 'msks image ls'`. The socket serves the API, not only
   the file.
3. The capability subtest: `systemctl show msksd -p AmbientCapabilities`
   must print `AmbientCapabilities=`. A module that arms
   `CAP_NET_ADMIN` or `CAP_NET_BIND_SERVICE` under the branch fails here.
4. The kernel-module subtest: `lsmod | grep -w tun` must fail. A module
   that loads the egress modules under the branch fails here.
5. The sysctl subtest: `/proc/sys/net/ipv4/ip_forward` must read `0`. A
   module that arms forwarding under the branch fails here.
6. The firewall subtest: `iptables-save` must hold no `msks-` string. A
   module that trusts the tap prefix under the branch fails here.
7. The KVM subtest, the machine's own shape: the CPU carries VMX or SVM,
   `modprobe kvm-intel || modprobe kvm-amd`, and `/dev/kvm` exists.
8. alice's key pair, then `msks image import
/etc/msks/guest-debian.tar`.
9. `msks create --start --no-egress --cpus 2 --mem-mib 2048
--root-mib 1024 --home-mib 128 module-ws-off`, then wait for
   `msks ls` to read `running`. The create passes `--no-egress` because
   the client defaults to a networked workspace and the daemon refuses
   that ask under a disabled egress manager.
10. `ip -o link show` must hold no `msks-` interface while the workspace
    runs. The daemon armed no tap.
11. `msks stop module-ws-off`, wait for `stopped`, and assert again that
    no `msks-` interface exists.

The header comment's shapes paragraph is rewritten: the lane covers the
module's default posture on `machine` and the egress-off branch on
`egressoff`, whose workspace boots NIC-less over the virtio-serial console;
the egress stack's own runtime verdicts (the consent chain, NAT, the
resolver) stay with `smoke-egress.yml`, which runs the dev daemon. The
flake's `checks` comment and the `nixos-host.yml` comments gain the second
node: two VMs in one check, two workspace boots, the same nested-KVM need
and the same `#1266` AMD refusal.

`docs/nixos.md`'s "The module's own checks" paragraph for `checks.host`
gains the egress-off sentence: a second node runs the branch with the
socket on, boots a workspace without a NIC, and holds no egress capability,
kernel module, or firewall rule. `docs/changes.md` gains an Unreleased
Added entry in the shape the three lane entries before it use.

## Visual explanation

The lane's two postures and what each asserts:

```text
checks.host (nix/tests/host.nix)
├── machine: egress on (the default posture)
│   ├── the shared socket, the group gate, the share's virtiofsd
│   └── module-ws: a networked workspace, its share read over the forward
└── egressoff: egress off (the branch)                <- the new node
    ├── the unit active, the socket serving
    ├── AmbientCapabilities: empty (the branch's set)
    ├── lsmod: no tun; ip_forward: 0; iptables-save: no msks- rule
    └── module-ws-off: create --no-egress -> running, no msks- tap
```

A rendered version is at
[the show-me companion](2026-11-30-issue-1272-nixos-host-check-the-egress-off-branch-never-boo-design-show-me.html).

## Verification and acceptance

The lane is the verification: `nix build -L
.#checks.x86_64-linux.host` on a host with nested KVM. This worktree's
host is Intel. The planner's spike ran the node's shape green on it in
seventy-eight seconds, as a single-node test; the landed lane's first
two-node run is the implementer's own step.

| Requirement                                               | Verification                                                       |
| --------------------------------------------------------- | ------------------------------------------------------------------ |
| The subtest passes on `main`                              | The lane run with the node drafted in, green on the inspected base |
| A module that arms a capability under the branch fails    | The `systemctl show -p AmbientCapabilities` assertion              |
| A module that arms a kernel module under the branch fails | The `lsmod` assertion                                              |
| A module that arms a firewall rule under the branch fails | The `iptables-save` assertion                                      |
| The workspace boots and reads `running`                   | The create's `--no-egress` and the `msks ls` wait                  |
| The host holds no `msks-*` tap device                     | The `ip -o link show` assertion, while running and after the stop  |

The sensitivity criterion is proven by a sabotage run in the plan: the
implementer temporarily drops the `cfg.egress.enable` guards in
`nix/module.nix` so the off branch arms the capability set, the kernel
modules, the sysctl, and the trusted interface, runs the lane, and confirms
it fails at the capability subtest. The tree is then restored. The combined
sabotage stops at that first subtest, so the other assertions' armed sides
are covered by their unarmed green in the spike and by their direct
mechanics (a `boot.kernelModules` entry loads at boot, the sysctl lands in
`/proc`, `trustedInterfaces` writes the firewall), not by execution.

The Testing Value Gate holds: the node pins documented behavior a
regression would break (the no-NIC posture `docs/nixos.md` states for
`egress.enable = false`), not document text or static configuration. The
eval check keeps the evaluated posture of both firewall backends; this
node pins the landed iptables view, which is the only one a framework node
can carry.

## Companion artifacts

- `docs/specs/2026-11-30-issue-1272-nixos-host-check-the-egress-off-branch-never-boo-design-show-me.html`:
  [The lane's two postures](2026-11-30-issue-1272-nixos-host-check-the-egress-off-branch-never-boo-design-show-me.html)

## Planning review

### Initial combined review

- Scope: this specification and `docs/plans/2026-11-30-issue-1272-nixos-host-check-the-egress-off-branch-never-boo-plan.md`, including both inline explanations and both HTML companions. No gate applies to this issue; the stage is `implementation`.
- Reviewer: fresh-context canonical `reviewer`, model `zai-coding-cn/glm-5.3`, thinking `high`.
- Base: `57f50ee3` (`origin/main`).
- Reviewed specification body SHA-256: `93f839b73c6937e357696512de9a422a7dee83d67798181c47e548bfd72ecafe`.
- Reviewed plan body SHA-256: `494e81262fbe23731bb3b1d8ffbe4e8d9424490e90f649bfaaf33885396ec816`.
- Survey: the reviewer independently inspected the module's four egress-gated sites, the capability and bounding-set evaluation against `checks.module`, the operators and client-config wiring, the daemon's no-NIC path (`NetManager.start`, `attach`, `vm_net`, the start path's `running`), the tap-name prefix, the client's `--no-egress` flag, both lanes, the flake's check wiring, the workflow, the docs and changelog precedents, and the planner's spike file and log. Every checkable claim held, including the empty `AmbientCapabilities` spelling, the lowercased bounding set, `ip_forward` at `0`, the timings, and the framework's nftables-backend refusal (verified statically in the pinned nixpkgs' firewall and NAT modules).
- Findings: no blockers. S1, suggestion, Accepted: the plan's header-rewrite step now states that the nested-KVM bullet below the two posture bullets stays. S2, suggestion, Accepted: the spec and the plan now state why the combined sabotage plus each assertion's direct mechanics covers the three non-capability arming classes, and that the capability class carries the executed proof. S3, suggestion, Accepted: both documents now state the spike was a single-node test and the lane's first two-node run is the implementer's step, with a first-run surprise named as an unknown, not a regression. S4, suggestion, Accepted: the approaches paragraph's `host-tcp` sentence is now three plain sentences.
- Inspection limits: the reviewer ran no VM lane or eval check; the spike log is the run evidence, read not rerun. The nftables-backend refusal was confirmed in kind against the nixpkgs store copy, not tied to the locked revision. The issue text came from the task, not a fetch. The HTML companions were inspected as markup, not rendered.
- Confirmation: not required — no blocker was found. The accepted corrections are precision fixes that do not change the design.
- Receipt: the format hooks ran before the commit: prettier reflowed both documents' tables, and a markdownlint fix moved the #1271 mention off a line start. The final hash below is post-format.
- Final specification body SHA-256: `9e3bc15878f45de89f2f5a24c5e4836c95b8f75606641534b40e6c64a2d21960`.
- Outcome: `ready`. This record grants no maintainer approval.
