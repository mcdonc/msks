# The host check's daemon-restart subtest implementation plan (#1271)

> **For agentic workers:** REQUIRED SUB-SKILL: Use the sibling `executing-plans`
> skill for inline execution. Complete the task's full cycle before reporting.
> Planning review does not authorize implementation before the maintainer
> resolves the plan's open assumption.

**Goal:** Restart the `msksd` unit inside the NixOS host check while a
workspace runs, and pin the workspace's stop and return.

**Architecture:** One subtest in the existing lane, between the share-read
subtest and the stop subtest. No product code changes: the subtest observes
the unit's stop path (the cgroup kill), the new daemon's watcher reconcile,
and the client's start.

**Tech stack:** nixpkgs `testers.runNixOSTest` test script (Python),
`systemctl`, the `msks` client.

**Spec:** [The host check's daemon-restart subtest
design](../specs/2026-11-29-issue-1271-nixos-host-check-a-daemon-restart-stops-workspac-design.md).

## Inputs

Read the entire spec, its inline visual explanation, and its verified
restart behavior. Inspected base: `origin/main`, `bf60e08c`.

Read `AGENTS.md`, `nix/tests/host.nix` in full, the `systemd.services.msksd`
block in `nix/module.nix`, and the "Applying a change", "Upgrading", and
"The module's own checks" sections of `docs/nixos.md` before changes.

## Global constraints

- Run project toolchain commands through
  `devenv --quiet -O dotenv.enable:bool false shell --`. Host `nix build`
  commands run from the worktree root as-is.
- The lane needs nested KVM. This worktree's host (Intel, `/dev/kvm`) runs
  the full lane in about ninety seconds; the lane is not verified on AMD
  hosts (#1266).
- The subtest's restart bound is `dt.timedelta(seconds=90)`, the unit's
  stop timeout. The driver's bare-number timeout form is deprecated; use
  the `datetime` form.
- Do not change `nix/module.nix`, the daemon, or the client in this task.
- Do not weaken or remove the post-restart share-read assertion; the
  spec's open assumption owns that decision.
- Do not commit or push implementation without the applicable user
  authorization. Planning's commit authorization does not authorize
  product commits.

## File responsibilities

| File                 | Change and responsibility                                                                                                                       |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `nix/tests/host.nix` | `import datetime as dt` at the testScript's top; the new subtest between "the share is readable from the guest" and "the workspace stops clean" |
| `docs/nixos.md`      | The `checks.host` enumeration in "The module's own checks" gains the restart coverage                                                           |
| `docs/changes.md`    | Unreleased Added entry for the lane's new coverage                                                                                              |

## Review focus

Each condition has its owner named; the first is the subtest's own bound.

1. A restart whose stop path hangs must fail the subtest at the bound, not
   at the driver's 15-minute default (the 90-second `succeed` timeout).
2. A `virtiofsd` left behind by the stop must fail the `ps` assertion (the
   cgroup-kill check, the same shape the existing stop subtest carries).
3. The subtest must restart a running workspace, or its stop assertions
   pass for nothing (the precondition grep on `running`).
4. The row's reconcile must not race the socket's rebind (the
   `wait_until_succeeds` retry reconnects on each attempt).
5. The final stop subtest must still stop a workspace the restart subtest
   restarted (the subtest order leaves `module-ws` running and its share
   readable).

## Task 1: The restart subtest

**Files:** Modify `nix/tests/host.nix`, `docs/nixos.md`,
`docs/changes.md`.

**Consumes:** The lane's existing state after "the share is readable from
the guest": `module-ws` running, its share mounted, alice's identity at
`~/.ssh/id_msks`, and the `su - alice -c` command shape.

**Produces:** The lane's restart coverage. Nothing outside the lane
consumes a new interface.

- [ ] **Step 1: Add the subtest to `nix/tests/host.nix`.**

Put `import datetime as dt` at the top of `testScript` (before
`start_all()`). Insert this subtest between the "the share is readable
from the guest" subtest and the "the workspace stops clean" subtest:

```python
with subtest("a unit restart stops the running workspace"):
    # The upgrade path: `nixos-rebuild switch` restarts the unit
    # while the workspace runs. The restart stops it on the way
    # down, and the operator's start afterwards brings the
    # workspace back with its share readable. The 90s bound is the
    # unit's stop timeout (systemd's DefaultTimeoutStopSec — the
    # module sets no TimeoutStopSec): a restart that outlives it
    # means the stop path hung and systemd is killing the cgroup,
    # and the lane fails here instead of sitting out the driver's
    # 15-minute default.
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
    out = machine.wait_until_succeeds(
        "su - alice -c 'MSKSC_IDENTITY_FILE=~/.ssh/id_msks "
        "msks ssh module-ws cat /mnt/share/who.txt'"
    )
    assert "module-host-share" in out, f"guest read {out!r}"
```

- [ ] **Step 2: Extend `docs/nixos.md`.**

In "The module's own checks", the `checks.host` sentence ends "...the
share's `virtiofsd` running as the workspace's owner, and the share
readable from the guest." Append one sentence after it, in the chapter's
plain style:

```markdown
A restart of the unit while the workspace runs stops the workspace.
Every `nixos-rebuild switch` takes this path. `msks start` afterwards
brings the workspace back with its share readable.
```

- [ ] **Step 3: Add the changelog entry.**

Under `## \[Unreleased]` → `### Added` in `docs/changes.md`, above
the #1269 entry, in that entry's shape:

```markdown
- **The host check's daemon-restart subtest (#1271).**
  `nix build .#checks.x86_64-linux.host` now restarts the `msksd`
  unit while a workspace runs: the workspace stops on the way down,
  the share's `virtiofsd` leaves with it, and `msks start` brings the
  workspace back with its share readable. The restart is bounded at
  the unit's stop timeout, so a stop path that hangs fails the lane
  instead of outliving it. See
  [docs/nixos.md](nixos.md#the-modules-own-checks).
```

- [ ] **Step 4: Run the lane.**

Run from the worktree root:

```bash
nix build -L .#checks.x86_64-linux.host
```

Expected on this base: the lane reaches the new subtest, passes the
precondition, the restart (about one second), the `stopped` row (about
five seconds), the `ps` assertion, the start, and the `running` wait —
and **fails at the final share read**: every `msks ssh` attempt fails
with `forward unavailable ... Connect call failed`, the refusals persist,
and the driver's 15-minute default closes the wait. This is the spec's
open assumption, verified in
every planner run that reached it (four runs on this base). Capture the
failure output and stop: the maintainer decides between the spec's two
resolutions (fix the restart-then-start path in the issue, or land the
subtest without the post-restart share read and file the defect). Do not
weaken, remove, or re-balance the assertion, and do not begin product
changes to the daemon, the client, or the module, without that decision.

If instead the share read passes (a resolved base, or a fix that landed
first), continue: the subtest ends with the workspace running and its
share readable, and the lane's final subtest stops it as before.

- [ ] **Step 5: Run the project gates.**

```bash
devenv --quiet -O dotenv.enable:bool false shell -- msks-preflight
```

Expected: green. This change touches no Python under `src/msks/`, so the
preflight's coverage gate does not run the gated suite; lint, complexity,
import graph, and the test-assertion gates still run.

```bash
uvx --from zensical==0.0.71 zensical build --strict
```

Expected: a successful docs build (the `docs/nixos.md` and
`docs/changes.md` edits). Inspect the changed links directly rather than
adding tests for their text.

- [ ] **Step 6: Review the diff and commit.**

Run `git diff --check`. Confirm only the three intended files changed.
Once implementation commit authorization exists, stage exactly those
files and commit with a message in the lane's own voice, for example
`NixOS host check: the unit-restart subtest (#1271)`. Patchmill owns push
and publication; the implementation PR contains `Closes #1271.` only if
the landed shape still closes the issue (the open assumption's weaker
resolution does not).

## Testing value gate

The subtest pins the documented upgrade path's runtime behavior: the stop
on the way down, the process-level teardown, and the workspace's return.
No test asserts document text, static configuration, or script structure;
the docs edits are inspected directly and the changelog entry is release
prose.

## Visual explanation

One task, one lane, three files. The known-red assertion is the decision
point the implementer stops at.

```text
nix/tests/host.nix
  import datetime as dt
  + subtest "a unit restart stops the running workspace"
      restart bounded at 90s -> stopped row -> no virtiofsd as alice
      -> start -> running -> share read   <-- red on bf60e08c (the open assumption)
docs/nixos.md        the checks.host enumeration gains the restart
docs/changes.md      the Unreleased Added entry
        |
        v
nix build -L .#checks.x86_64-linux.host  -- the lane is the only gate
        |
        v
msks-preflight + the docs build          -- the repo's standing gates
```

## Open assumptions

The spec's open assumption is this plan's stop condition: the share read
after the restart fails on the inspected base, and the maintainer chooses
between fixing the restart-then-start path in this issue or landing the
subtest without that assertion plus a defect follow-up. The implementer
stops at the red assertion and reports; the plan does not authorize
product changes or a weakened assertion without that decision.

The docs sentence and the changelog entry describe the landed shape, so
they follow whichever resolution the maintainer picks. If the weaker
resolution lands, the implementer drops the share-readable clause from
both in the same change.

## Planning review

### Initial combined review

- Scope: this plan and `docs/specs/2026-11-29-issue-1271-nixos-host-check-a-daemon-restart-stops-workspac-design.md`, including both inline explanations. No gate applies to this issue; the stage is `implementation`.
- Reviewer: fresh-context canonical `reviewer`, model `zai-coding-cn/glm-5.3`, thinking `high`. Run `d9f1e85a-cf5f-417e-b491-4d8af11005fc`.
- Base: `bf60e08c` (`origin/main`).
- Reviewed plan body SHA-256: `5adecf67ea0342290500bf51d8ce66adfc35520193a1fca0c756f4dd6b253328`.
- Compared specification body SHA-256: `efe7efcd3ef05955a67c3589c3a557a85280f08885c4e55eff0d6bd69127a44d`.
- Survey: the reviewer independently inspected the lane, the unit block in `nix/module.nix`, the daemon's shutdown and watcher paths, the forward path behind the 4501 refusal, the installed `nixos-test-driver-1.1` API, the docs enumeration and changelog precedent, and the planner's spike logs. Every path, symbol, command, and expected outcome in the plan checks out against the inspected base; the step order and the subtest's insertion point are sound; the Testing Value Gate holds.
- Findings: no blockers. S1, suggestion, Accepted: Step 2's landed sentence is now three plain sentences. S2, suggestion, Accepted: the open assumptions now tie the docs sentence and the changelog entry to the maintainer's resolution. S3, suggestion, Accepted: the spec now carries the corrected refusal wording this plan's Step 4 depends on. S4, suggestion, Accepted: banned verbs removed from both documents' prose.
- Inspection limits: the reviewer did not run the VM lane; the red assertion's terminal 15-minute wait rests on the driver's verified default plus the observed persistent refusals, not an observed terminal event; the root cause of the refused forward is not established.
- Confirmation: not required — no blocker was found.
- Receipt: the commit-time prettier hook reflowed one table, and a markdownlint fix moved the #1269 mention off a line start; the hashes below are post-hook.
- Final plan body SHA-256: `d5c32dfe2bf45925a72d1a75692ce6236e321bcdb650a9b6101bab3267c26e32`.
- Final compared specification body SHA-256: `89bb8026010c9a15f7d4edfb8877a1210fc1dd7a285b174ae2991e7cfa8f82ad`.
- Outcome: `ready`. The open assumption above stays the implementer's stop condition; this record grants no maintainer approval.
