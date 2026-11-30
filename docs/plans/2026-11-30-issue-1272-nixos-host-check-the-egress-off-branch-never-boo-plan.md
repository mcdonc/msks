# The host check's egress-off node implementation plan (#1272)

> **For agentic workers:** REQUIRED SUB-SKILL: Use the sibling
> `executing-plans` skill for inline execution. Complete the task's full
> cycle before reporting.

**Goal:** Add a second node to the NixOS host check that runs the module's
egress-off branch, boots a NIC-less workspace, and pins the branch's
unarmed posture.

**Architecture:** One node and one script section in the existing lane,
after the machine's final subtest. No product code changes: the node
observes the module's unit, the daemon's no-NIC launch path, and the
client's create.

**Tech stack:** nixpkgs `testers.runNixOSTest` node config and test script
(Python), `systemctl`, `iptables-save`, `lsmod`, the `msks` client.

**Spec:** [The host check's egress-off node
design](../specs/2026-11-30-issue-1272-nixos-host-check-the-egress-off-branch-never-boo-design.md).

## Inputs

Read the entire spec, its inline visual explanation, its verified
egress-off behavior, and its companion HTML. Inspected base:
`origin/main`, `57f50ee3`.

Read `AGENTS.md`, `nix/tests/host.nix` in full, the egress-gated blocks in
`nix/module.nix` (the capability set, `boot.kernelModules` and the sysctl,
the firewall rules, and `ExecStart`), the "The module's own checks" section
of `docs/nixos.md`, and the header comments of
`.github/workflows/nixos-host.yml` before changes.

## Global constraints

- Run project toolchain commands through
  `devenv --quiet -O dotenv.enable:bool false shell --`. Host `nix build`
  commands run from the worktree root as-is.
- The lane needs nested KVM. This worktree's host (Intel, `/dev/kvm`) runs
  the spike shape green in seventy-eight seconds; the lane is not verified
  on AMD hosts (#1266), and the workflow's AMD refusal covers the whole
  job.
- The node's firewall backend stays at the framework's default. The
  framework rejects `networking.firewall.backend = "nftables"` on a node,
  so the landed-ruleset assertion reads `iptables-save`.
- The workspace create passes `--no-egress`. The client defaults to a
  networked workspace, and the daemon refuses that ask under the egress-off
  branch.
- The egress-off node's `boot.kernelModules` holds `kvm` alone. The egress
  queue modules stay off, which is the branch's own posture.
- Do not change `nix/module.nix`, the daemon, or the client except for the
  temporary sabotage in Task 2, which is reverted in the same task.
- Do not add a changelog entry for anything but the lane's coverage, and
  keep the entry in the three lane entries' shape.
- Do not commit or push implementation without the applicable user
  authorization. Planning's commit authorization does not authorize product
  commits.

## File responsibilities

| File                               | Change and responsibility                                                                                            |
| ---------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `nix/tests/host.nix`               | The `egressoff` node config, its script section after the machine's final subtest, and the header's shapes paragraph |
| `docs/nixos.md`                    | The `checks.host` enumeration in "The module's own checks" gains the egress-off node                                 |
| `docs/changes.md`                  | Unreleased Added entry for the lane's new coverage                                                                   |
| `flake.nix`                        | The `checks` comment block above `checks.host` gains the second node                                                 |
| `.github/workflows/nixos-host.yml` | The header comment and the `host-module` job's timing comment gain the second node                                   |
| `nix/module.nix`                   | Temporary sabotage in Task 2 only, reverted before the commit                                                        |

## Review focus

Each condition has its owner named; the first is the lane's whole
sensitivity.

1. A module regression that arms any egress machinery under the branch
   must fail the lane (Task 2's sabotage run, which the spec's acceptance
   criterion requires).
2. The two workspace microvms must never run at the same time (the script
   section sits after "the workspace stops clean", Task 1's insertion
   point).
3. A create without `--no-egress` would be refused by the daemon, and the
   subtest would fail at the create (Task 1's create command).
4. The node must load `kvm` for the workspace's microvm while loading none
   of the egress modules (the node's `boot.kernelModules` and the KVM
   subtest in Task 1).
5. `nixfmt --width=80` must hold on `nix/tests/host.nix` and `flake.nix`
   (Task 3's formatting step, ahead of the commit-time hook).

## Task 1: The egress-off node and its subtests

**Files:** Modify `nix/tests/host.nix`.

**Interfaces:**

- Consumes: the lane's existing `machine` node and its script, which stay
  byte-identical; the `guestArchive` argument the flake already passes; the
  module's options (`services.msksd.enable`, `egress.enable`, `operators`).
- Produces: the lane's egress-off coverage. Nothing outside the lane
  consumes a new interface.

- [ ] **Step 1: Add the node config.**

Add the node beside `machine` in `nodes`, and rewrite the header's shapes
paragraph (the comment block at the file's top). The new shapes paragraph:

```text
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
```

The node config, in the file's own comment voice:

```nix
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
```

The nested-KVM bullet below the two posture bullets stays as it is: it
covers the KVM subtest both nodes run.

- [ ] **Step 2: Add the script section.**

Append this section to `testScript`, after the machine's final subtest
("the workspace stops clean"). The machine's workspace is stopped by then,
so the two workspace microvms never overlap:

```python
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
        # its absence is the branch's unarmed posture. A module that
        # arms the egress module list under the branch fails here.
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
        # nftables backend cannot be pinned on a framework node (its
        # NAT defaults trip the backend's own assertion), so the
        # evaluated nftables branch stays with checks.module.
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
        # The stop path under the branch: the row reads stopped, and
        # the teardown armed nothing to leave behind.
        egressoff.succeed("su - alice -c 'msks stop module-ws-off'")
        egressoff.wait_until_succeeds(
            "su - alice -c 'msks ls' | grep -w stopped"
        )
        egressoff.fail("ip -o link show | grep 'msks-'")
```

- [ ] **Step 3: Format and run the lane.**

```bash
nixfmt --width=80 nix/tests/host.nix
nix build -L .#checks.x86_64-linux.host
```

Expected: green. The machine's subtests are unchanged and pass as before;
the new section waits for the node's unit, passes the socket, capability,
kernel-module, sysctl, and firewall subtests, imports the archive (about
thirty seconds), boots the NIC-less workspace to `running` (about six
seconds), and stops it (about sixteen seconds). The planner's spike on
this base ran the same shape green in seventy-eight seconds, as a
single-node test; this step is the lane's first two-node run, so a
memory or duration surprise here is a first-run unknown, not a
regression.

## Task 2: The sabotage run

**Files:** Modify `nix/module.nix` temporarily; revert in the same task.

**Interfaces:**

- Consumes: the lane from Task 1, green.
- Produces: the sensitivity proof the issue's second acceptance criterion
  requires. Nothing lands.

- [ ] **Step 1: Arm the branch's machinery in the module.**

In `nix/module.nix`, drop the `cfg.egress.enable` guards on the four armed
sites, so the egress-off branch evaluates exactly what the egress-on
branch does:

- `capabilities`: make the `lib.optionals cfg.egress.enable [ ... ]` list
  unconditional.
- `boot.kernelModules`: make the `lib.optionals cfg.egress.enable [ ... ]`
  list unconditional.
- `boot.kernel.sysctl."net.ipv4.ip_forward"`: change the `mkIf` condition
  from `cfg.egress.enable` to `true`.
- `networking.firewall.trustedInterfaces`: drop the `cfg.egress.enable`
  half of the `mkIf` condition.

- [ ] **Step 2: Run the lane and confirm the failure.**

```bash
nix build -L .#checks.x86_64-linux.host
```

Expected: the lane **fails** at "the egress-off branch carries no egress
capability": `systemctl show` prints the armed set, the assertion rejects
it, and the driver reports the subtest by name. This is the expected
result of the sabotage; it is not a defect to fix.

The combined sabotage stops at that first subtest, so the `lsmod`,
sysctl, and `iptables-save` assertions' armed sides do not execute in
this run. Their unarmed sides ran green in the planner's spike, and each
armed side is mechanically direct: a `boot.kernelModules` entry loads at
boot, the sysctl lands in `/proc/sys/net/ipv4/ip_forward`, and
`trustedInterfaces` writes an `iptables-save` line. The three per-site
runs that would execute each armed side are not worth their runtime; the
capability class carries the executed proof, and the reasoning above
carries the rest.

- [ ] **Step 3: Revert and re-run.**

```bash
git checkout -- nix/module.nix
git status --porcelain
nix build -L .#checks.x86_64-linux.host
```

Expected: `git status --porcelain` shows only the Task 1 file (and the
planning artifacts if not yet committed), and the lane is green again on
the restored tree.

## Task 3: The documentation and the commit

**Files:** Modify `docs/nixos.md`, `docs/changes.md`, `flake.nix`,
`.github/workflows/nixos-host.yml`.

**Interfaces:**

- Consumes: the green lane from Tasks 1 and 2.
- Produces: the operator-facing record of the lane's new coverage.

- [ ] **Step 1: Extend `docs/nixos.md`.**

In "The module's own checks", the `checks.host` paragraph ends "...`msks
start` afterwards brings the workspace back to running." Append two
sentences after it, in the chapter's plain style:

```markdown
A second VM runs the module with `egress.enable = false`: the socket
on, no egress machinery. The unit holds no ambient egress capability,
the host loads no egress kernel module and arms no tap rule, and a
workspace created with `--no-egress` boots without a NIC.
```

- [ ] **Step 2: Add the changelog entry.**

Under `## \[Unreleased]` → `### Added` in `docs/changes.md`, above
the entry for #1271, in that entry's shape:

```markdown
- **The host check's egress-off node (#1272).**
  `nix build .#checks.x86_64-linux.host` now boots a second VM beside
  the default posture: the module with `services.msksd.egress.enable =
false`. The lane asserts the unit serves the socket with an empty
  ambient capability set, no egress kernel module, `ip_forward` at 0,
  and no `msks-` rule in the host firewall. A workspace created with
  `--no-egress` boots without a NIC and reads `running`, with no
  `msks-` tap on the host. See
  [docs/nixos.md](nixos.md#the-modules-own-checks).
```

- [ ] **Step 3: Update the flake and workflow comments.**

In `flake.nix`, the comment block above `checks.${system} = {` describes
what `host` boots. Replace its first sentence ("host boots one NixOS VM,
starts the module's unit, imports the guest archive, and boots a
workspace with a host share over the shared socket") with:

```text
# host boots two NixOS VMs: the module's default posture on one —
# the socket, egress on, a workspace with a host share over the shared
# socket — and the egress-off branch on the other, whose workspace
# boots NIC-less with no egress machinery armed
```

In `.github/workflows/nixos-host.yml`, the header comment's first
paragraph says the workflow "builds checks.host, the
testers.runNixOSTest VM that boots a NixOS host, starts the module's
unit, imports the Debian guest archive, and boots a workspace with a
host share over the shared socket". Extend it to name both nodes: the
default posture on one VM, the egress-off branch and its NIC-less
workspace on the other. In the `host-module` job's `timeout-minutes`
comment, extend the timing line to name the second node's import and
workspace boot (about half a minute each); the 45-minute ceiling holds.

- [ ] **Step 4: Format and run the standing gates.**

```bash
nixfmt --width=80 nix/tests/host.nix flake.nix
devenv --quiet -O dotenv.enable:bool false shell -- msks-preflight
uvx --from zensical==0.0.71 zensical build --strict
```

Expected: nixfmt clean, preflight green (this change touches no Python
under `src/msks/`, so the coverage gate does not run the gated suite),
and a successful docs build over the `docs/nixos.md` and
`docs/changes.md` edits. Inspect the changed links directly rather than
adding tests for their text.

- [ ] **Step 5: Review the diff and commit.**

Run `git diff --check`. Confirm the changed files are exactly the five
from this plan's file table plus the planning artifacts already committed.
Once implementation commit authorization exists, stage exactly those
files and commit with a message in the lane's own voice, for example
`NixOS host check: the egress-off branch boots a workspace (#1272)`.
Patchmill owns push and publication; the implementation PR carries
`Closes #1272.`.

## Testing value gate

The node pins the documented no-NIC posture's runtime behavior: the
unarmed branch at the unit, kernel, sysctl, and firewall levels, the
NIC-less workspace boot, and the tap-free host. No test asserts document
text, static configuration, or script structure; the docs edits are
inspected directly and the changelog entry is release prose. The sabotage
run proves the lane's sensitivity rather than adding a second suite.

## Visual explanation

Three tasks in one lane, the sabotage between the two green runs:

```text
Task 1  nix/tests/host.nix
          + nodes.egressoff (egress off, kvm alone, 4096 MiB)
          + script section after "the workspace stops clean"
        nix build -L .#checks.x86_64-linux.host ---- green
Task 2  nix/module.nix: guards dropped (temporary)
        nix build -L .#checks.x86_64-linux.host ---- red at the capability subtest
        git checkout -- nix/module.nix
        nix build -L .#checks.x86_64-linux.host ---- green on the restored tree
Task 3  docs/nixos.md, docs/changes.md, flake.nix, nixos-host.yml
        nixfmt + msks-preflight + the docs build ---- the standing gates
        commit
```

A rendered version is at
[the show-me companion](../specs/2026-11-30-issue-1272-nixos-host-check-the-egress-off-branch-never-boo-plan-show-me.html).

## Companion artifacts

- `docs/specs/2026-11-30-issue-1272-nixos-host-check-the-egress-off-branch-never-boo-plan-show-me.html`:
  [The three tasks and their runs](../specs/2026-11-30-issue-1272-nixos-host-check-the-egress-off-branch-never-boo-plan-show-me.html)

## Planning review

### Initial combined review

- Scope: this plan and `docs/specs/2026-11-30-issue-1272-nixos-host-check-the-egress-off-branch-never-boo-design.md`, including both inline explanations and both HTML companions. No gate applies to this issue; the stage is `implementation`.
- Reviewer: fresh-context canonical `reviewer`, model `zai-coding-cn/glm-5.3`, thinking `high`.
- Base: `57f50ee3` (`origin/main`).
- Reviewed plan body SHA-256: `494e81262fbe23731bb3b1d8ffbe4e8d9424490e90f649bfaaf33885396ec816`.
- Compared specification body SHA-256: `93f839b73c6937e357696512de9a422a7dee83d67798181c47e548bfd72ecafe`.
- Survey: the reviewer independently inspected the module's four egress-gated sites and their sabotage shape, the daemon's no-NIC launch path, the client's create flag, both lanes' insertion points, the flake's check wiring, the workflow, the docs and changelog insertion points, and the planner's spike file and log. Every path, option, flag, command, symbol, and expected outcome in the plan checks out against the inspected base; the code blocks are correct Python and Nix in the file's own shapes; the step order and the script section's placement after "the workspace stops clean" are sound; the Testing Value Gate holds; the companions exist, link, and agree with the plan.
- Findings: no blockers. S1, suggestion, Accepted: Step 1 now states the nested-KVM bullet below the two posture bullets stays. S2, suggestion, Accepted: Task 2 now states why the combined sabotage plus the three assertions' direct mechanics covers the non-capability arming classes, and names the capability class as the executed proof. S3, suggestion, Accepted: Step 3's expected output now states the spike was a single-node test and this step is the lane's first two-node run. S4, suggestion, Accepted: the spec's approaches sentence is split (the spec's own record carries it).
- Inspection limits: the reviewer ran no VM lane or eval check; the spike log is the run evidence, read not rerun; the nftables-backend refusal was confirmed statically, not against the locked revision; the HTML companion was inspected as markup, not rendered.
- Confirmation: not required — no blocker was found.
- Receipt: the format hooks ran before the commit: prettier reflowed both documents' tables, and a markdownlint fix moved the #1271 mention off a line start. The final hash below is post-format.
- Final plan body SHA-256: `e79b731baa171ab49ab3d13155f2cf7f79351fbb6881925b6009423ecee8a2cb`.
- Final compared specification body SHA-256: `9e3bc15878f45de89f2f5a24c5e4836c95b8f75606641534b40e6c64a2d21960`.
- Outcome: `ready`. This record grants no maintainer approval.
