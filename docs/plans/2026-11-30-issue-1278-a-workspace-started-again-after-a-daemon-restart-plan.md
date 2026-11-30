# The share-level recovery after a daemon restart (#1278) — implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** After a unit restart and a `msks start`, the restarted workspace's forward answers again and the host check's restart subtest reads the share through `msks ssh`.

**Architecture:** The failure is inside the restarted guest: its boot stalls (vCPUs idle, no getty, no sshd) while the host-side plumbing (tap, table, DHCP, virtiofsd) recovers correctly. The plan pins the exact stall point with a diagnostic lane run, repairs it where it lives, makes the daemon's base-table re-apply idempotent (a restart currently duplicates the masquerade rule), and returns the subtest's deferred assertion.

**Tech Stack:** Python 3.14 (the project venv), nftables rulesets via `src/msks/msks/net/nft.py`, the NixOS host check (`nix/tests/host.nix`, `nix/guest-debian.nix`, `src/msks/msks/spec/mounts.py` for the seed's guest units).

**Spec:** `docs/specs/2026-11-30-issue-1278-a-workspace-started-again-after-a-daemon-restart-design.md`

## Global Constraints

- Run every project command through `devenv --quiet -O dotenv.enable:bool false shell --`, including git.
- Project Python is 3.14; never run repo code on the ambient interpreter.
- `msks-preflight` must pass before the commit; fix every finding it names in one pass.
- A module under `src/msks/msks/` stays under 1,000 lines (the lines gate).
- `docs/changes.md` gains the Unreleased entry in the same PR (the shape the #1256/#1279 lane entries use).
- The implementation PR's title carries the issue number: `Fix the share-level recovery after a daemon restart (#1278)`; its body contains `Closes #1278` in its own sentence and records the pinned root cause.

## Review Focus

- A restarted guest whose boot stalls on the share's mount device: the seed's `.mount` unit (`src/msks/msks/spec/mounts.py::mount_unit`) carries no bounded wait, unlike the image's `/home` fstab line's `nofail,x-systemd.device-timeout=30s` plus udev retry (#688). The lane asserts the read after the restart, which fails while the mount waits.
- A guest clock or timer running slower than wall time: every sleep in `msks-wait-address.service` and every systemd timeout stretches. The diagnostic compares `dmesg` timestamps against wall time and reads the guest's clock if a prompt answers.
- A restart with two workspaces running: the cgroup kill takes both VMs down and both must come back. The lane starts only one; a manual check with two rows covers the second.
- `apply_base`'s re-apply under a drifted loopback-guard shape (`ensure_base_guard` calls it on attach): the replace-not-merge fix must not drop the guard a SIGHUP just added. A unit test applies twice with changed shapes.
- An operator's existing workspace after the guest-unit text changes: the seed's mount-set fingerprint does not cover unit text, so a changed unit must still renew an existing seed or the old unit keeps stalling that workspace. Check `seed_bake_pending`'s renewal marks in `src/msks/msks/persist.py`.

---

### Task 1: Pin the stall point inside the restarted guest

**Files:**

- Create: `/tmp/spike-1278/run9.py` (the diagnostic test script; not committed)
- Read: `/tmp/spike-1278/run9.log` (the run's output; not committed)

**Interfaces:**

- Consumes: the built host-check driver (`devenv --quiet -O dotenv.enable:bool false shell -- nix build -L .#checks.x86_64-linux.host --out-link /tmp/host-check-driver`), the `--test-script` override of its `driver` executable, and the spike method the planner's runs used (`/tmp/spike-1278/run*.py` are the templates; recreate them if the directory is gone).
- Produces: the pinned stall point — the stalled systemd job (`systemctl list-jobs`) or the clock measurement — recorded as the root cause in the implementation PR's body.

- [ ] **Step 1: Write the diagnostic script**

Base it on `/tmp/spike-1278/run6.py` (the tool discovery and the restart subtest are already correct there). The script boots the workspace, restarts the unit, starts the workspace again, then:

- Sample the fresh VMM's CPU twice 30 seconds apart (`ps -o time=,pcpu= -p $(cat /var/lib/msksd/vms/*/ch.pid)`); the stall shows ~0 CPU after the first ~20 seconds.
- Print the daemon-side logs every run carries and none of the planner's runs printed: `cat /var/lib/msksd/vms/*/fs-*.log /var/lib/msksd/vms/*/ch.log`.
- Capture the console for 300 seconds into a file (`timeout 300 script -qec "su - alice -c 'msks console module-ws'" /dev/null > /tmp/console.txt 2>&1 || true`), then print the line count, the last five `[  X.XXXXXX]` dmesg timestamps, and the tail.
- The stalled unit names itself in that file's output: systemd prints `A start job is running for <unit>` and `Timed out waiting for <device>` to the console, and the kernel prints `INFO: task <name> blocked for more than 120 seconds`. Grep the capture for all three shapes. Typed commands (`systemctl --no-pager list-jobs`, `systemctl --no-pager --failed`, `date`) run only if a prompt answers — the getty may never appear.
- Probe the guest twice, 60 wall-seconds apart: `ping -c 3` (kernel liveness) and one `/dev/tcp/172.31.x.y/22` connect (the RST).

The driver's `machine.succeed` runs commands under `set -euo pipefail`, and
a failing probe aborts before any trailing `; true` (the trap run6.py's
`dump()` helper fell into). Give every dump command its own `|| true`
guard, or use `machine.execute`; note that `timeout 300` exits 124 by
design and needs the guard too, or its output never prints.

- [ ] **Step 2: Run it against the built driver**

Run: `devenv --quiet -O dotenv.enable:bool false shell -- /nix/store/<driver-hash>-nixos-test-driver-msks-host/bin/nixos-test-driver --test-script /tmp/spike-1278/run9.py > /tmp/spike-1278/run9.log 2>&1`
Expected: the run finishes; the log holds the console capture, the job list, and the CPU samples.

- [ ] **Step 3: Read the finding and record it**

Decide between the spec's two candidates:

1. A stalled unit is named (systemd's `A start job is running for <unit>`
   or a kernel hung-task line names it, or a prompt answers and
   `list-jobs` does): the boot unit is the one to fix in Task 2. The
   likely shapes: the share's `.mount` unit waiting on its device, or
   `msks-wait-address.service`.
2. No unit is named, the console's dmesg timestamps advance far slower
   than wall time, and the ping RTT stays ~1 ms: the guest's clock is
   the defect. This outcome escalates per the spec's open assumption:
   record the evidence, stop, and report to the maintainer.
3. Neither signal appears: the diagnosis returns to planning with the
   capture as evidence, before any Task 2 edit.

The pinned finding goes into the implementation PR's body as the root cause (the issue's acceptance criterion).

### Task 2: Repair the stall in its owning module

**Files:**

- Modify: the file Task 1 names — `src/msks/msks/spec/mounts.py` (the seed's mount unit text), `nix/guest-debian.nix` (the guest's boot units), and `src/msks/msks/persist.py` (the seed renewal that must carry the changed unit text to existing workspaces).

**Interfaces:**

- Consumes: Task 1's pinned stall point.
- Produces: a restarted workspace whose guest boots to a listening sshd inside the first-boot window (~20 seconds).

- [ ] **Step 1: Write the failing lane assertion first**

Add the post-restart share read to the restart subtest exactly as Task 4 specifies it. Run the lane once: the read fails on this tree (the red the fix turns green).

- [ ] **Step 2: Apply the named fix**

For a stalled share mount: give the mount unit a bounded wait and a recovery path, in the shape the `/home` fstab line already carries (#688's lesson — `nofail`, a device timeout, and a udev-driven retry). The unit text comes from `mount_unit` in `src/msks/msks/spec/mounts.py`; the changed text must renew an existing workspace's seed, so extend `seed_bake_pending`'s renewal check in `src/msks/msks/persist.py` to cover the unit text's identity, not only the mount-set fingerprint.

For a stalled `msks-wait-address.service`: bound the wait in wall time (the unit lives in `nix/guest-debian.nix`).

For a stall outside the mount-unit and wait-address shapes (a wedged
overlay, a cloud-hypervisor or KVM-side cause): return to planning with
Task 1's capture as evidence, before any edit — the fix's shape is not
this plan's to guess.

- [ ] **Step 3: Run the lane and verify the read**

Run: `devenv --quiet -O dotenv.enable:bool false shell -- nix build -L .#checks.x86_64-linux.host`
Expected: PASS, with the restarted workspace's share read landing inside the first-boot window.

- [ ] **Step 4: Commit**

```bash
devenv --quiet -O dotenv.enable:bool false shell -- git add -A
devenv --quiet -O dotenv.enable:bool false shell -- git commit -m "Fix the restarted guest's stalled boot (#1278)"
```

### Task 3: Make the base-table re-apply idempotent

**Files:**

- Modify: `src/msks/msks/net/nft.py` (`apply_base`, and the table-existence probe it needs)
- Modify: `src/msks/tests/test_net_nft.py` (the new test, and `test_apply_base_and_install_vm`'s expectations: the probe adds a `list table inet msks-egress` invocation, and the first apply's text carries the delete line when the stub answers "exists")

**Interfaces:**

- Consumes: `nft_run(settings, input_text=..., what=...)`, the `table_exists` probe shape, `BASE_TABLE`.
- Produces: `apply_base` that replaces the base table in one transaction when a prior one exists (the same shape `install_vm` uses for the per-workspace table).

- [ ] **Step 1: Write the failing test**

Follow the capture shape `test_apply_base_ships_the_guard_only_with_models`
uses: monkeypatch `nft.nft_run` with an async capture that records every
`input_text`, then call `apply_base` twice and assert on the recorded
bytes — the stub's `log_lines` records argv, not ruleset text, so the
assertions cannot read the rule text from the log:

```python
async def test_apply_base_replaces_the_prior_table(
    tools, monkeypatch
) -> None:
    """A daemon restart re-applies the shared table: the apply must
    replace the live table, not merge into it — two applies leave
    one masquerade rule each, not a merged pair (the observed
    duplicate after a unit restart)."""
    settings, _log = tools
    seen: list[bytes] = []

    async def capture(
        settings, argv=None, *, what, input_text=None, absent_ok=False
    ):
        if input_text is not None:
            seen.append(input_text)

    monkeypatch.setattr(nft, "nft_run", capture)
    await nft.apply_base(settings)
    await nft.apply_base(settings)
    assert len(seen) == 2
    for text in seen:
        assert text.startswith(b"delete table inet msks-egress\n")
        assert text.count(b"masquerade") == 1
```

Also update `test_apply_base_and_install_vm` beside it: the probe adds
one `list table` invocation to the recorded log, and under the default
stub (which answers success, so "the table exists") the base apply's
recorded text now carries the delete line.

- [ ] **Step 2: Run the test to verify it fails**

Run: `devenv --quiet -O dotenv.enable:bool false shell -- pytest src/msks/tests/test_net_nft.py -k apply_base -x`
Expected: FAIL — the applies' recorded inputs carry no delete line.

- [ ] **Step 3: Implement the replace-not-merge apply**

Probe the base table's existence (the `table_exists` shape, keyed on `BASE_TABLE`), and when it exists prepend `delete table inet {BASE_TABLE}\n` to the applied ruleset so the delete and the add ride one `nft_run` invocation. Keep the guard-shape re-apply path (`ensure_base_guard`) working: a SIGHUP that adds a model list must still land the guard, now by replacement.

- [ ] **Step 4: Run the tests**

Run: `devenv --quiet -O dotenv.enable:bool false shell -- pytest src/msks/tests/test_net_nft.py`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
devenv --quiet -O dotenv.enable:bool false shell -- git add src/msks/msks/net/nft.py src/msks/tests/test_net_nft.py
devenv --quiet -O dotenv.enable:bool false shell -- git commit -m "nft: replace the base table on re-apply (#1278)"
```

### Task 4: Return the subtest's share read and the docs

**Files:**

- Modify: `nix/tests/host.nix` (the restart subtest)
- Modify: `docs/nixos.md` ("The module's own checks" paragraph)
- Modify: `docs/changes.md` (Unreleased)

**Interfaces:**

- Consumes: Task 2's fix (the read must pass) and Task 3's idempotent base apply.
- Produces: the lane's final assertion, restored.

- [ ] **Step 1: Add the share read to the restart subtest**

In the restart subtest, after the `msks start module-ws` running wait, append the read with the first-boot subtest's shape and an explicit bound (the first-boot reads measured 16–19 seconds; the driver's default wait is 15 minutes, which would pass a fix that only shortens the stall):

```python
        out = machine.wait_until_succeeds(
            "su - alice -c 'MSKSC_IDENTITY_FILE=~/.ssh/id_msks "
            "msks ssh module-ws cat /mnt/share/who.txt'",
            timeout=dt.timedelta(seconds=60),
        )
        assert "module-host-share" in out, f"guest read {out!r}"
```

Remove the comment sentence that defers the read to #1278; the subtest's comment now states that the restarted workspace reads its share inside the first-boot window.

- [ ] **Step 2: Update the docs**

`docs/nixos.md`'s "The module's own checks" paragraph: the restart sentence gains that the started workspace's share reads again through the forward. `docs/changes.md` gains one Unreleased Fixed entry: **`msksd` restart recovery (#1278).** A workspace started again after a daemon restart now boots to a reachable forward; the share reads again through `msks ssh`. The base NAT table no longer duplicates its masquerade rule on each daemon start. Amend the Unreleased #1271 entry's sentence that says the share is not readable after the restart in this release — the release now carries the fix.

- [ ] **Step 3: Run the lane**

Run: `devenv --quiet -O dotenv.enable:bool false shell -- nix build -L .#checks.x86_64-linux.host`
Expected: PASS, the restart subtest's read included.

- [ ] **Step 4: Pre-flight and commit**

Run: `devenv --quiet -O dotenv.enable:bool false shell -- msks-preflight`
Expected: PASS (commit first or confirm a clean tree, per the coverage gate).

```bash
devenv --quiet -O dotenv.enable:bool false shell -- git add nix/tests/host.nix docs/nixos.md docs/changes.md
devenv --quiet -O dotenv.enable:bool false shell -- git commit -m "NixOS host check: the post-restart share read (#1278)"
```

## Visual explanation

The task order, the gate between diagnosis and fix, and the seed-renewal
concern:

```text
Task 1  pin the stall      one diagnostic lane run (console drain, jobs, clock)
          |
          +--> a stalled job  -> Task 2  repair it in its owning file
          +--> a slow clock   -> escalate with the pinned evidence
          +--> neither signal -> back to planning with the capture
          |
Task 3  base table idempotency   (independent; the duplicate masquerade)
          |
Task 4  the subtest's read returns  ->  the lane passes whole
```

The full visual explanation is
[the HTML companion](../specs/2026-11-30-issue-1278-a-workspace-started-again-after-a-daemon-restart-plan-show-me.html).

## Companion artifacts

- `docs/specs/2026-11-30-issue-1278-a-workspace-started-again-after-a-daemon-restart-plan-show-me.html`:

  [Visual explanation](../specs/2026-11-30-issue-1278-a-workspace-started-again-after-a-daemon-restart-plan-show-me.html)

## Self-review

Spec coverage: the diagnostic (Task 1), the guest-side fix (Task 2), the base-table idempotency (Task 3), the subtest's read, the docs, and the root-cause record (Tasks 1 and 4) each map to a spec section. The escalation branch matches the spec's open assumption. Steps carry exact commands; the fix task's branch points name their owning files and the renewal concern the mount-unit change brings. Types and signatures match the inspected base: `apply_base(settings)`, `nft_run`'s keyword shape, `mount_unit(mount)`, `seed_bake_pending`.

## Planning review

The review record for the combined pass lives in the specification,
`docs/specs/2026-11-30-issue-1278-a-workspace-started-again-after-a-daemon-restart-design.md`
(its `## Planning review` section), because the spec and this plan were
reviewed together. The pass found three blockers in this plan (B-1 the
diagnostic's unreachable method, B-2 the unbounded read, B-3 the
unsatisfiable test snippet) and one in the confirmation (C-1, the split
marker inside the delete line); all were corrected, the last with the
reviewer's own replacement text. The plan's final body SHA-256 is
`ae86c5334e0cfa071064aa346fc67109840851514bfeab1ddc3f02f87a5e43bf`,
recorded against the specification's
`5dd360507f8fcf659756c4bed6e570d5f735d8b2f36d9590e4f2ddcd72109337`.
The outcome is `ready`; no maintainer approval is granted.
