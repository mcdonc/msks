# The host check's daemon-restart subtest (#1271)

## Purpose and scope

`nixos-rebuild switch` restarts the `msksd` unit, the unit's stop path stops
the running workspaces, and the operator starts them again afterwards. The
NixOS host check never restarts the unit while a workspace runs. This
specification adds one subtest to `nix/tests/host.nix` that restarts the
unit with `module-ws` running, pins the stop on the way down, and pins the
workspace's return on the next start.

The lane is the deliverable. No daemon code changes are in scope unless the
open assumption below is resolved to include them.

## Inputs and current behavior

Inspected base: `origin/main`, `bf60e08c`, the tree this branch carries.

- `nix/tests/host.nix` boots the module's VM, imports the guest archive,
  creates `module-ws` with alice's share, reads the share through
  `msks ssh`, and stops the workspace through `msks stop`. No step restarts
  the unit. The lane's last subtest, "the workspace stops clean", asserts
  the row reads `stopped` and no `virtiofsd` runs as alice.
- `nix/module.nix` defines `systemd.services.msksd` with `Restart = "always"`
  and no `TimeoutStopSec` and no `KillMode`. The stop timeout is systemd's
  default (`DefaultTimeoutStopSec`, 90 seconds), and the default
  `KillMode` of `control-group` applies: the stop signal goes to the whole
  unit cgroup at once, which holds the daemon, each workspace's
  cloud-hypervisor, and each share's `virtiofsd`.
- The daemon has no loop that stops running workspaces at process exit.
  The lifespan teardown in `src/msks/msks/server/api/__init__.py` cancels
  the watcher, stops consent, detaches every workspace's egress
  (`src/msks/msks/net/manager/core.py::stop`), stops the interceptor, and
  closes the model. The workspaces stop through the unit's cgroup kill.
- The new daemon reconciles the rows: `src/msks/msks/server/watcher.py`
  scans every `event_poll_s` (1.0 by default) and writes the transition
  when the seam reads the VMM gone. The client's `msks ls` then reads
  `stopped`.
- `docs/nixos.md` states the contract twice: "Applying a change" (a changed
  settings file is a new store path and a new unit, the switch restarts the
  daemon, workspaces stop on the way down and stay stopped) and "Upgrading"
  (the switch restarts the daemon on the new version, workspaces stop on
  the way down and stay stopped, and the client upgrades in the same
  switch).

### The verified restart behavior on this base

The planner ran the host check's own VM against this base with the
restart subtest drafted in. The method was the built test driver's
`--test-script` override: the same machine closure and the same commands
a landed subtest would run. Four runs reached the restart; all four held
the findings below.

- The restart completes in under one second. The stop path is prompt: the
  daemon exits on `SIGTERM` through uvicorn's graceful shutdown, and the
  cgroup empties with it.
- The row reads `stopped` within about five seconds of the restart.
- No `virtiofsd` runs as alice after the restart.
- `msks start module-ws` returns the row to `running` in about five
  seconds, and the share's `virtiofsd` execs again as alice.
- **The share read through `msks ssh` never succeeds afterwards.** Every
  forward connection attempt to the workspace's tap address fails with
  `[Errno 111] Connect call failed`, the daemon's own message
  "forward unavailable (no NIC, not running, or service not listening?)".
  The refusals continued for over eight minutes in the first run. The tap
  is up with its `/30` host address and cloud-hypervisor reopened it. The
  connect attempts are refused, not timed out: something answers on the
  guest's address. What answers was not pinned down — the host's nftables
  ruleset was not inspectable in the runs, so a host-side reject is not
  excluded. The first-boot read in the same run succeeded in about
  seventeen seconds.

The issue's current-state claim that "a `msks start` afterwards brings the
workspace back with its share readable" does not hold on this base. The
share-level recovery after a daemon restart is broken; the row-level
recovery works.

## Approaches

Add one subtest to the existing host-check lane, between "the share is
readable from the guest" and "the workspace stops clean", that runs the
restart cycle with the issue's four assertions. This is the issue's
proposal, and it keeps every assertion in the lane whose closure already
carries the pieces.

Two alternatives were dropped. A separate `checks.host-restart` lane would
boot a second VM to reach a state one subtest reaches, and the lane count
is a maintenance cost the issue did not ask for. Covering the restart in
the Python unit suite with a fake unit manager would test the fake, not
the unit's stop path: the cgroup kill, the socket's return, and the
watcher's reconcile only exist in the VM.

## Domain and architecture

This is a test-lane extension, not an architectural change. It defines no
module, interface, seam, or adapter; it observes the module's existing
unit and the daemon's existing restart behavior through the client. No
glossary, context map, or ADR exists in this checkout, and none is needed
for a subtest. Domain modeling and codebase design do not apply.

Frontend design does not apply: the change has no browser-visible
surface. It is a VM test lane and two documentation edits.

## The subtest

The subtest goes after "the share is readable from the guest", so it
restarts the unit while `module-ws` is running with its share mounted, and
before "the workspace stops clean", which then stops the restarted
workspace exactly as it stops the first boot's.

1. Pin the precondition: `msks ls` reads `running` for `module-ws`. The
   restart must stop a running workspace, or the assertions below it pass
   for nothing.
2. Restart the unit and bound the wait at the unit's stop timeout: the
   driver call is `machine.succeed("systemctl restart msksd.service",
timeout=dt.timedelta(seconds=90))`. The 90 seconds is the unit's stop
   timeout (systemd's `DefaultTimeoutStopSec`, because the module sets no
   `TimeoutStopSec`). A restart that outlives it means the stop path hung
   and systemd is killing the cgroup; the subtest fails there instead of
   sitting out the driver's 15-minute default. The driver's
   `datetime.timedelta` form is used because the bare-number form is
   deprecated in this nixpkgs test driver.
3. Wait for the unit, then for `msks ls` to read `stopped`. The wait also
   covers the window between the unit's activation and the socket's bind,
   because the retry reconnects on each attempt.
4. Assert no `virtiofsd` runs as alice, with the same `ps -eo user:32,comm=`
   shape the existing stop subtest carries. The stop job completes only
   when the cgroup is empty, so the check is valid the moment the restart
   returns.
5. `msks start module-ws`, wait for `running`, and read the share through
   `msks ssh cat /mnt/share/who.txt` again, asserting the file's content.

The lane's `testScript` gains `import datetime as dt` at its top for the
bound.

`docs/nixos.md`'s "The module's own checks" paragraph enumerates what
`checks.host` asserts. It gains the restart: the unit restarts while the
workspace runs, the workspace stops on the way down, and `msks start`
brings it back with its share readable. `docs/changes.md` gains an
Unreleased Added entry in the shape the two lane entries before it
(#1256, #1269) use.

## Visual explanation

The subtest's cycle over the lane's existing pieces:

```text
the share is readable from the guest        (module-ws running, share mounted)
        |
        v
a unit restart stops the running workspace  (the new subtest)
  msks ls: running                          the precondition
  systemctl restart msksd.service           bounded at 90s, the stop timeout
  msks ls: stopped                          the watcher's reconcile
  ps: no virtiofsd as alice                 the cgroup kill left nothing
  msks start module-ws -> running           the operator's start
  msks ssh cat /mnt/share/who.txt           the share read (see Open assumptions)
        |
        v
the workspace stops clean                   (unchanged, now on the restarted workspace)
```

## Verification and acceptance

The lane is the verification: `nix build -L .#checks.x86_64-linux.host` on
a host with nested KVM (this worktree's host is Intel and the full lane
passes on it in about ninety seconds).

| Requirement                                               | Verification                                                                                                   |
| --------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| The subtest passes on `main`                              | The lane run; blocked by the open assumption below, because the share read fails on this base                  |
| A stop path that hangs fails the lane                     | The 90-second bound on the restart fires and the subtest fails there, not after the driver's 15-minute default |
| A stop path that leaves `virtiofsd` behind fails the lane | The `ps` assertion after the restart                                                                           |
| The row reads `stopped` and the workspace starts again    | The `msks ls` waits and the start's `running` wait                                                             |
| The share reads again after the restart                   | The `msks ssh` content assertion; red on this base, see Open assumptions                                       |

The Testing Value Gate holds: the subtest pins documented behavior a
regression would break (the upgrade path every settings change and every
flake bump takes), not document text or static configuration.

## Open assumptions

**The share read after the restart fails on the inspected base.** The
verified behavior above shows the workspace comes back as a row and as a
`virtiofsd`, but the guest is not reachable over its tap: every forward
connection attempt is refused, persistently, for minutes. Only the
maintainer can choose how this lands, because each choice changes the
issue's scope:

1. Fix the restart-then-start path in this issue, so the subtest lands
   whole and green. The fix is product work with its own root-cause
   investigation (the connect attempts are refused rather than timed out,
   which points at an answering stack on the guest's address — a host-side
   ruleset cause is not excluded, because the runs could not inspect it).
2. Land the subtest without the post-restart share read, and file the
   unreachable-forward defect as its own issue. The lane then covers the
   documented stop-and-stay-stopped contract and the row-level restart,
   and the follow-up owns the share-level recovery.

The plan implements the subtest as specified, with the share read
included, and stops at the red assertion for this decision. Weakening or
removing the assertion is a maintainer decision, not an implementer's.

## Planning review

### Initial combined review

- Scope: this specification and `docs/plans/2026-11-29-issue-1271-nixos-host-check-a-daemon-restart-stops-workspac-plan.md`, including both inline explanations. No gate applies to this issue; the stage is `implementation`.
- Reviewer: fresh-context canonical `reviewer`, model `zai-coding-cn/glm-5.3`, thinking `high`. Run `d9f1e85a-cf5f-417e-b491-4d8af11005fc`.
- Base: `bf60e08c` (`origin/main`).
- Reviewed specification body SHA-256: `efe7efcd3ef05955a67c3589c3a557a85280f08885c4e55eff0d6bd69127a44d`.
- Reviewed plan body SHA-256: `5adecf67ea0342290500bf51d8ce66adfc35520193a1fca0c756f4dd6b253328`.
- Survey: the reviewer independently inspected the lane, the module's unit block, the lifespan teardown, the watcher, the forward path, the installed test driver, the docs contract, and the planner's spike logs in `/tmp/spike-1271/`. Every checkable claim held: no restart exists in the lane; the unit carries systemd's defaults; the daemon stops no workspaces at exit; the driver prefers `datetime.timedelta`; the four runs show the restart, the stopped row, the clean process table, the restarted row, and the refused post-restart share read.
- Findings: no blockers. S1, suggestion, Accepted: the plan's landed `docs/nixos.md` sentence now uses three plain sentences instead of an em-dash aside. S2, suggestion, Accepted: the plan's open assumptions now state that the docs sentence and the changelog entry follow the maintainer's resolution. S3, suggestion, Accepted: the refusal's source is now stated as the observed fact (refused, not timed out) with the guest attribution as an open question, and the uninspectable ruleset recorded. S4, suggestion, Accepted: the banned `dial` verb and the `names` verb are gone from both documents' prose.
- Inspection limits: the reviewer did not run the VM lane (the planner's logs are the run evidence); the root cause of the refused forward is not established (no nftables or guest-side inspection was possible); the issue text was supplied by the task, not fetched; `DefaultTimeoutStopSec` is systemd's documented default, not read from the VM.
- Confirmation: not required — no blocker was found. The accepted corrections are prose and contingency fixes that do not change the design.
- Receipt: the commit-time prettier hook reflowed one table and one list continuation; the hash below is post-hook.
- Final specification body SHA-256: `89bb8026010c9a15f7d4edfb8877a1210fc1dd7a285b174ae2991e7cfa8f82ad`.
- Outcome: `ready`. The open assumption above stays the gate on implementation; this record grants no maintainer approval.
