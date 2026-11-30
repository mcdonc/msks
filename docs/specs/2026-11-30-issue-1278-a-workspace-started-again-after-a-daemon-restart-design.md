# The share-level recovery after a daemon restart (#1278)

## Purpose and scope

A unit restart stops the running workspaces, and the operator starts them
again. The row returns to `running`, but the workspace stays unreachable
over its tap: every forward connection to the guest is refused. This
specification fixes the restart-then-start path, so the restarted
workspace's forward answers again. It also returns the final assertion to
the host check's restart subtest: the share read through `msks ssh` after
the restart.

The lane is the verification. The daemon and the guest image carry the
fix, wherever the root cause lands.

## Inputs and current behavior

Inspected base: `origin/main`, `57f50ee3` (PR #1279, which landed the
restart subtest without the post-restart share read).

- `nix/tests/host.nix` restarts the unit while `module-ws` runs, waits for
  the `stopped` row, asserts no `virtiofsd` survives, starts the workspace
  again, and waits for `running`. The share read after the start is the
  assertion #1279 deferred to this issue.
- The daemon stops no VMs at process exit. The lifespan teardown in
  `src/msks/msks/server/api/__init__.py` cancels the watcher, stops
  consent, detaches every workspace's egress
  (`src/msks/msks/net/manager/core.py::stop`), stops the interceptor, and
  closes the model. systemd's default `KillMode=control-group` kills the
  unit's remaining processes: the VMM and each share's `virtiofsd`. The
  guest dies without a shutdown.
- `msks start` then runs the ordinary launch path
  (`src/msks/msks/microvm/local/driver.py::launch`): `_ensure_launchable`
  clears the dead VMM's residue, `_net_attach` rebuilds the tap, the
  nftables table, DHCP, and DNS, and `_boot` spawns a fresh
  cloud-hypervisor with the same disks, MAC, and tap name.
- The forward dials the guest's address with a retry deadline
  (`src/msks/msks/net/manager/helpers.py::dial_with_retry`). A refused
  connect retries under the deadline; the deadline's expiry names the last
  refusal.

### The verified failure, pinned by diagnostic runs

The planner ran the host check's built driver with a `--test-script`
override on this base. Three runs reached the restart (the artifacts
are `/tmp/spike-1278/run6.log`, `run7.log`, and `run8.log`; earlier
attempts aborted on a script error before the restart). Every run that
reached it held the findings below.

The host side is correct after the restart-then-start. The probes:
`ip route get` answers `dev msks-… src <tap address>`; the per-workspace
nftables table is installed once, in the exact shape
`src/msks/msks/net/nft.py::vm_ruleset` builds; the host firewall accepts
the tap's traffic (the module's `trustedInterfaces` entry); the tap is up
with its `/30` host address and `LOWER_UP`; the share's `virtiofsd`
execs as the owner and the vhost-user socket is connected (`ss -x` shows
`ESTAB`); one cloud-hypervisor and one `virtiofsd` run.

The refusal is a TCP RST from the guest's kernel. The probes: the host's
SYN leaves on the tap; the guest's MAC resolves in `ip neigh` with the
workspace's deterministic `02:…` address and stays `REACHABLE`; ICMP echo
to the guest answers in about one millisecond; the kernel's port 22 is
closed, so it answers each SYN with an RST; `conntrack -L` shows the
dials as `SYN_SENT [UNREPLIED]`, because an RST for a `SYN_SENT` entry is
not a reply. `dial_with_retry` names the last refusal
(`[Errno 111] Connect call failed`) when its deadline closes.

The restarted guest stalls mid-boot. The probes: the fresh VMM consumes
about sixteen CPU-seconds in its first twenty seconds, then stops
consuming CPU at all while the row reads `running`; the kernel answers
ARP and ICMP (interrupt-driven work), but no listener ever binds port 22
and the console's autologin getty never answers. One run's console
capture (run7) held only the kernel's early boot lines and never reached
a shell; the count and rate quoted there are a single run's observation.
The first boot of the same workspace in the same run reads the share in
about seventeen seconds.

One host-side defect surfaced beside the main failure, and this issue
takes it: the daemon's startup re-applies the shared NAT table by merging
into the live table, so every daemon start duplicates the masquerade rule
(`nft list ruleset` shows two `oifname "eth0" masquerade` lines after one
restart). The merge shape comes from `nft.apply_base`, which adds the
same ruleset again instead of replacing the table.

## Root cause

The restart-then-start path is broken inside the guest, not on the host.
The restarted workspace's VM boots its kernel, but its userspace stops
making progress partway through the boot: the vCPUs go idle, the serial
console never advances past the kernel's early lines, no getty runs, and
sshd never binds port 22. The host's forward therefore meets a closed
port and gets an RST, and the daemon's dialer reports
`ECONNREFUSED` until its deadline. The row-level recovery works because
the VMM, the tap, the table, and the share's daemons all come back; the
share-level recovery fails because the guest itself never finishes
booting.

The exact stall point inside the guest is the one fact the runs could not
read: the console is the only way in, and the stalled boot never brings
up the getty the console needs, so typed commands go unanswered. The
two candidates the evidence supports, and the probes that separate
them, are the plan's first task:

1. A boot unit blocked on a device or a service the restart changed. The
   share's systemd `.mount` unit (written by the seed from
   `src/msks/msks/spec/mounts.py::mount_unit`, started every boot by the
   seed's installer) carries no bounded wait, unlike the image's `/home`
   fstab line. The probe: the guest's own boot output — systemd's
   `A start job is running for …` status lines and the kernel's
   `blocked for more than 120 seconds` lines — read from a long console
   drain, plus the daemon-side logs the runs never printed
   (`fs-*.log`, `ch.log`). Typed commands run only if a prompt answers.
2. A kernel-side timing failure (the guest's clock or timer interrupts
   running far slower than wall time), which would make every sleep and
   timeout in the boot take minutes. The probe: compare the kernel's
   `dmesg` timestamps against wall time, and read the guest's clock if a
   prompt answers.

The fixing PR records the pinned stall point beside these facts.

## Approaches

Fix the guest-side stall, then return the assertion to the subtest. This
is the issue's own proposal and the only path that satisfies the
acceptance criteria: the row already recovers, so only the guest's boot
can be repaired.

Two alternatives were dropped. Leaving the subtest without the share
read keeps a documented upgrade path broken, which is what #1271
explicitly deferred to this issue. Restarting workspaces from the daemon
at process exit (a supervisor-shaped change) would change the documented
stop-and-stay-stopped contract and still would not fix a broken
restart-then-start, because the same guest-side stall would follow any
hard stop.

## Domain and architecture

The change touches the daemon's egress manager and the guest image's boot
units, within the existing module shapes. No new module, interface, seam,
or adapter is introduced.

- `src/msks/msks/net/nft.py` owns the rulesets. The defect to fix is
  `apply_base`'s merge: an idempotent re-apply must replace the base
  table (the per-workspace `install_vm` already does this with its
  delete-and-add transaction), not add a second copy of each rule.
- The guest's boot path (`nix/guest-debian.nix`: `msks-wait-address`,
  the sshd ordering; `src/msks/msks/spec/mounts.py`: the share's
  `.mount` unit the seed writes) owns whatever the
  diagnostic names. Callers of these pieces are the launch path and the
  image build; no interface changes are expected beyond the units
  themselves.
- The host check's subtest (`nix/tests/host.nix`) owns the restored
  assertion. Tests exercise the fix through the observable behavior the
  lane already drives: the share read through the forward.

Frontend design does not apply: the change has no browser-visible
surface.

## The fix and the subtest

1. Pin the stall point with the diagnostic lane run the plan's first task
   specifies, and record it in the PR body (the issue's acceptance
   criterion).
2. Repair the named cause in its owning module: the guest image's boot
   units, or the daemon's launch path, whichever the stall names.
3. Make `nft.apply_base` idempotent under re-apply: the base table is
   replaced, so a daemon restart leaves one masquerade rule and one
   loopback guard.
4. Return the subtest's final assertion: after the restart and the start,
   `msks ssh module-ws cat /mnt/share/who.txt` reads the share inside
   the lane's first-boot window (about twenty seconds), under an
   explicit 60-second bound.

## Visual explanation

The restart cycle and where it breaks:

```text
the share reads (first boot)                    module-ws running, share mounted
        |
        v
systemctl restart msksd.service                daemon exits, cgroup kill ends the VM
        |
        v
msks start module-ws                           row running, tap + table + virtiofsd rebuilt
        |
        v
the guest boots ──> STALLS mid-boot            vCPUs idle, no getty, no sshd
        |                                          kernel still answers ARP and RST
        v
msks ssh forward: SYN -> RST                    closed port, ECONNREFUSED per dial
        |
        v
THE FIX: the guest's boot completes            sshd binds 22 inside the first-boot window
        |
        v
the subtest's share read passes                 the deferred assertion returns
```

The full visual explanation is
[the HTML companion](2026-11-30-issue-1278-a-workspace-started-again-after-a-daemon-restart-design-show-me.html).

## Verification and acceptance

The lane is the verification: `nix build -L .#checks.x86_64-linux.host`
on a host with nested KVM. The pre-flight and the unit suite cover the
`apply_base` change (`src/msks/tests/test_net_nft.py` carries the nft
module's tests).

| Requirement                                             | Verification                                                                                                |
| ------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| After a unit restart and a start, the share reads again | The subtest's `msks ssh cat /mnt/share/who.txt` content assert                                              |
| The read lands inside the first-boot window             | The subtest's read waits under an explicit 60-second bound (about three times the measured first-boot read) |
| The host check's restart subtest carries the read again | The lane passes with the assertion restored                                                                 |
| The fixing PR records the root cause                    | The PR body carries the pinned stall point                                                                  |
| A daemon restart does not duplicate the base NAT rules  | `nft list ruleset` shows one masquerade line; a unit test pins it                                           |

The Testing Value Gate holds: the subtest pins the documented upgrade
path (every settings change restarts the unit), and the unit test pins
idempotent re-apply of the base table.

## Companion artifacts

- `docs/specs/2026-11-30-issue-1278-a-workspace-started-again-after-a-daemon-restart-design-show-me.html`:
  [Visual explanation](2026-11-30-issue-1278-a-workspace-started-again-after-a-daemon-restart-design-show-me.html)

## Open assumptions

**The exact stall point inside the restarted guest is open.** The
diagnostic runs pinned the failure to the guest's boot (vCPUs idle, no
getty, no sshd, console frozen at the kernel's early lines) and
exonerated the host side. Only a run can answer which boot unit or kernel
timing path stalls, and the plan's first task is that run. The
conservative reading the issue supports: the fix lands in the guest
image's boot units or the daemon's launch path, whichever the stall
names, and the subtest's assertion returns with it. A finding that names
a cause outside both (a cloud-hypervisor or KVM defect, for example)
escalates back to the maintainer with the pinned evidence, because the
fix would then live outside this repository

## Planning review

### Initial combined review

- Scope: this specification and `docs/plans/2026-11-30-issue-1278-a-workspace-started-again-after-a-daemon-restart-plan.md`, including both inline explanations and both HTML companions. No gate applies to this issue; the stage is `implementation`.
- Reviewer: fresh-context canonical `reviewer`, model `zai-coding-cn/glm-5.4`, thinking `high`. Run `23fb2844-e77e-4f34-8ffe-0097ccd21ad6`.
- Base: `57f50ee3` (`origin/main`).
- Reviewed specification body SHA-256: `d4d4bdf5a9dd6fa1bc0a6ebd2a3bcf9ca831b89dc9702642f4f5e62c28fb7905`.
- Reviewed plan body SHA-256: `6a6ed62f88ea989194574982db169c9e2070a726dd0486f548fd401a27b68cdd`.
- Survey: the reviewer independently inspected the net package (`nft.py`, `manager/core.py`, `helpers.py`), the launch and shutdown paths, the guest image's boot units, the seed machinery, the test surfaces, and the planner's spike logs. All five resolved decisions verified against source and logs (the stall's console figures were marked one-run, and only three of eight runs reached the restart).
- Findings and dispositions: B-1 (the diagnostic's typed console commands cannot be answered; no getty ever appears) — Accepted: the file-drain probes are now primary, typed commands conditional, and a third gate branch added. B-2 (the twenty-second criterion had no discriminating verification; the driver's default wait is 15 minutes) — Accepted: the restored read carries an explicit 60-second bound. B-3 (Task 3's test snippet read rule text from argv lines and could not fail or pass as stated) — Accepted: rewritten on the monkeypatched `nft_run` capture shape. S-1 (an existing test's expectations change), S-2 (wrong test filename), S-3 (the share mount is a `.mount` unit, not an fstab entry), S-4 (amend the Unreleased #1271 sentence), S-5 (three runs, not five; console figures one-run), S-6 (a re-plan checkpoint replaces the wedged-overlay fix shape), S-7 (the pipefail guard) — all Accepted and applied.
- Inspection limits: the VM lane was not run; the spike logs are the run evidence; the stall point is as unknown to the reviewer as to the planner; the HTML was inspected as source.

### Scoped confirmation

- Reviewer: fresh-context canonical `reviewer`, model `zai-coding-cn/glm-5.4`, thinking `high`. Run `efd3c526-a433-4101-8dc0-1b58649689b6`.
- Base: `57f50ee3` (`origin/main`).
- Survey: the reviewer checked the corrections against the pinned test driver's source, the stub's log shapes, and the guest boot units, and ran the existing nft tests read-only (2 passed).
- Findings and dispositions: B-1, B-2, and the folded suggestions landed as claimed with no new contradictions. C-1, blocker, Accepted: the corrected Task 3 assertion (`split(b"table inet", 1)[0]`) could never pass — the delete line itself contains the split marker — so the assertion is now the reviewer's own replacement, `text.startswith(b"delete table inet msks-egress\n")`, applied verbatim. S-1 through S-6 of the confirmation (the third gate branch in the plan's sketch and HTML, the dropped `driver.py` owner, the 60-second wording here and in the design companion, the three-run count in the design companion, the wedged-overlay shape removed from the fix list, and the console-capture pipefail guards) — all Accepted and applied.
- Inspection limits: neither the lane nor the diagnostic run was executed; the corrected Task 3 test was not executed (C-1 was established by evaluating the assertion's bytes); the mechanism of the `.mount`-unit stall remains Task 1's question. The C-1 correction was applied after the confirmation, from the confirmation's own smallest-correction text; a third pass was not run within the session's time bound.
- Confirmation result: the blockers of the initial pass are corrected; the confirmation's blocker is corrected by its own supplied text.
- Final specification body SHA-256: `5dd360507f8fcf659756c4bed6e570d5f735d8b2f36d9590e4f2ddcd72109337`.
- Outcome: `ready`. The open assumption above stays the gate on the diagnosis; this record grants no maintainer approval..
