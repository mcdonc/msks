# msks agent instructions

Project-specific guidance for coding agents working in this repo.

## Prefix most commands with `devenv --quiet shell --`

Msks uses [devenv](https://devenv.sh) (Nix-based) for its dev environment. **Every command that touches the project toolchain must be run through the devenv shell**, including git. The toolchain — Python venv, Node, Dart/Flutter, podman, pre-commit hooks, etc. — only exists inside the shell.

```bash
devenv --quiet -- git commit -m "..."
devenv --quiet -- pytest
```

The flags: `--quiet` suppresses noisy devenv output; `-O dotenv.enable:bool false` prevents devenv from loading `.env` (which can interfere with test environments that set their own env vars via monkeypatch). `shell --` launches an ephemeral shell with the full environment, runs the command, and exits — this is the pattern agents should use for one-off commands. (`devenv shell` with no `--` drops into an interactive shell; not useful for non-interactive agents.) This applies to **all** commands: builds, tests, lint, `git`, `podman`, `flutter`, `gh`.

A long-running interactive `devenv up` (backend + proxy + workspace image build) is a human-facing workflow; agents generally don't run it. If you need the backend up for something, ask.

## Never run project Python on the ambient interpreter

`python3` outside the devenv shell is whatever the host happens to
provide — here 3.13 — while the project pins 3.14 (`devenv.nix`,
`languages.python.package`). The gap is not cosmetic: 3.14 changed the
grammar (PEP 758 permits `except A, B:` without parentheses), so code
that imports and runs on the project interpreter is a `SyntaxError` on
3.13. A bare `python3 -c` (or `python3 - <<EOF`) used to inspect,
parse, or run anything from this repo — even a one-liner like
`ast.parse(open(f).read())` — yields false failures or validates against
the wrong semantics. Every Python invocation, however small, goes
through the shell:

```bash
devenv --quiet -O dotenv.enable:bool false shell -- python -c "..."
```

Inside the shell, `python` and `python3` both resolve to the venv's
3.14 with the project's dependencies installed.

## macOS dev hosts: what runs where (#707)

A macOS checkout runs the whole edit→lint→test loop locally: `msks-preflight`
(every gate, with the suite under the off-Linux coverage floor), the client,
and the docs build. The dev daemon, the `msksd` process, and the smoke tests
need Linux — they drive cloud-hypervisor on `/dev/kvm` — so `devenv processes
up` registers the `msksd` process on Linux hosts only (on a Mac it exits at
once: `No processes defined`), and `msks-dev` refuses on a Mac, naming the
development chapter. A Mac reaches a live daemon two
ways: the client pointed at the Linux dev host's daemon over an ssh tunnel,
or the product Lima host installed from a built wheel
(`msks-setup-macos-host --wheel`). Both are documented in
`docs/development.md` → "Developing on a macOS host" — on a Mac, never
attempt `devenv processes up` as a route to a daemon.

## Process manager: devenv 2.x native (not process-compose)

`devenv processes up` / `devenv up` use **devenv 2.x's built-in process manager**,
not process-compose. Consequences when debugging a managed stack:

- `devenv processes list|status|logs|restart <NAME>` work without a separate
  `process-compose` daemon running — there is no `process-compose` binary or
  socket to look for. `ps` will **not** show a `process-compose` process; the
  manager is devenv itself.
- A crashed process is restarted by devenv's own supervisor (the journal shows
  `Process exited (Failure), restarting` / `Restarted (attempt N)`), and after
  enough attempts the whole `devenv processes up` invocation exits.
- On hosts that run the stack under systemd, the unit's `ExecStart` is
  `devenv processes up` (foreground, `DEVENV_TUI=false`); a crash loop in one
  process takes the unit down. Debug by running the suspect process directly
  under the devenv shell (bypassing the supervisor) to see its real stderr.

Background lifecycle semantics (all verified live):

**The supervised process is the dev-mode msksd (#231)** — `processes
msksd`, nothing else. The process exec runs
`scripts/dev-daemon.sh` (also the `msks-dev` hand entry point): it
seeds the worktree's daemon state (bootstrap token, API port, the
port-derived egress subnet) and execs msksd through the host's
`msks-caps` capability wrapper. `devenv processes up` runs it
attached (foreground — the user never backgrounds it), and
`devenv processes up/down/restart/logs msksd` manage the same
process, with a 90s shutdown grace covering a running workspace's
stop cycle. A state-dir `flock` refuses a second daemon on the same
catalog.

- `devenv processes up -d` starts the manager detached — it survives
  the shell that launched it, and a second `up -d` is a no-op.
- `devenv processes down` (from any fresh shell) stops gracefully:
  the manager TERMs the msksd process, whose shutdown path stops
  running workspaces inside the 90s grace.
- The client env presets to the dev daemon (`MSKSC_URL`/`TOKEN`/
  `CAFILE` from the worktree's daemon state dir,
  `.devenv/state/msksd` by default — `MSKSD_STATE_DIR` relocates
  it, and the daemon writes `msks-ca.pem` there on first serve, so
  a fresh shell verifies).
- A crashed msksd crash-restarts under the supervisor; a
  repeatedly-failing process reaches `gave_up` after five restarts
  (`devenv processes logs` shows why).
- If the manager daemon itself dies while msksd runs, the
  per-process **scope guardian** (its config lives under
  `.devenv/run/processes/guardians/`) TERMs the whole process tree
  with the process's grace — the daemon stops gracefully, it does
  NOT keep running unsupervised (probe-verified on devenv 2.3.1 in a
  throwaway project: a SIGKILL'd manager took the tree down within
  seconds). `devenv processes down` afterwards reports "No process
  manager is running" because nothing is left.

## Naming: no leading underscores on helper functions

Module-level helper functions are named without a leading underscore
(`resolve_boot`, not `_resolve_boot`). The prefix buys nothing at
module scope — there are no star imports and the modules are small —
and the complexity-gate splits create many single-use helpers where
it reads as ceremony. Underscores stay on names that genuinely
shadow or collude with builtins.

## Exception handling: no bare return from a raw catch

A handler that catches the raw `Exception` class must not
answer with an implicit `None`: neither a bare `return` nor
`return None`. The same holds for `BaseException` and for a bare
`except:`, which also traps `KeyboardInterrupt` and
`SystemExit`. The silent `None` turns every error into the same
answer: a daemon outage and a `TypeError` vanish the same way,
and the caller cannot tell a failure from an answer.

```python
Wrong:
    try:
        rows = await self.data.workspaces()
    except Exception:
        return

Right:
    try:
        rows = await self.data.workspaces()
    except RestFailure:
        return  # the listing's own refresh names the failure
```

Catch the narrowest type the call can actually raise: the seam's
named error (`RestFailure` in the TUI, `ApiExit` in the CLI) for a
REST exchange, `OSError` for a file read,
`subprocess.SubprocessError` for a child process. When a failure
must be absorbed, make it visible somewhere: log it, flash it, or
return an explicit failure value. A handler that flashes or logs
the error first is fine. Its `return` is control flow, not the
answer.

Two designs keep the raw catch, and the comment beside it names
the design: a best-effort probe (any failure it touches is the
caller's silence, as `fetch_health` and `probed_health` document)
and a fire-and-forget task (a raising body must not reach the
event loop, as the popup scheduler's show worker pins).

The rule governs shipped code under `src/msks/msks/`. A test
helper may flatten every failure into a sentinel value; that is
the harness's own contract, not a swallow.

## Coverage gates

Local `unit-tests` reproduces the CI coverage gate exactly at the
same tree (#27). Run it on the tree being pushed: commit first, or
confirm `git status --porcelain` is empty. Any change after the last
run — including a post-review `--amend` — requires re-running it. If
CI reports a gap local runs missed, the gap is real: check out the
failing commit and write the pinning test. On a non-Linux host the
suite passes with its Linux-only surfaces named as skips (#691), so
the suite's own total sits under 100 there — the pre-flight's
covgaps pass over the changed sources stays the exact gate on every
host, and CI's Linux run keeps the 100% bar. Off Linux, use
`msks-preflight`, not bare `unit-tests`: a bare run there exits
nonzero on the coverage total alone, green tests notwithstanding.

`unit-tests`, `testmon`, and `msks-preflight` deselect the tests
marked `real_guest` (#1250): the real-VM smoke tests under
`src/msks/tests/test_smoke/` and the three real-image imports in
`test_imagestore.py`. CI's unit job carries no built guest assets and
never runs them, so the deselection is what makes the gate match CI
on a dev host with the assets built. There they are the slowest tests
in the run, and one of them fails on a stale guest whatever the tree
holds. The smoke workflows and `guest-assets.yml` run them by path.
To run the lane by hand, use the smoke lanes' path with `--no-cov`,
after `msks-build-guest`: `pytest src/msks/tests/test_smoke/core --no-cov`.

## Tests assert an outcome

Every test under `src/msks/tests/` checks an outcome (#1219). A test
that calls a path and ends passes when nothing raises, and a
regression in the behavior its name describes leaves it green. Name
the outcome in the assertion: the log line through `caplog`, the
returned value, a task's `done()` or `cancelled()`, a file's presence
or absence, or a fake's recorded calls. A tolerance test ("survives a
dead hub") asserts the state its docstring promises.

`scripts/check_test_assertions.py` grades the suite at commit time
and in `msks-preflight`. A test carries a signal when its body holds
an `assert`, an `assert*` or `fail` call, or a `raises`/`warns`
context manager, or when a helper it calls holds one. Calls resolve
through imports, re-exports, and class hierarchies, so a test that
checks through `assert_tabs_whole(bar)` passes. A resolved helper
grades by its body, never by its name, and a fixture's own asserts
check the setup, not the test's outcome. Three weaker signals count
too: a poll helper that raises on timeout (`wait_for`, `poll`,
`press_until`, `call_until`, `until`, `asyncio.wait_for`), a helper that
raises on a failed condition when the test calls it as a statement
(`subprocess.run(check=True)` counts either way), and an `assert`
inside a nested `scenario()` the test runs.

A test marked `pytest.mark.skip` is not graded. A test that is
assertion-free by design marks its `def` line (or the comment line
above it) with `# no-assert: <reason>`. The marker on a graded test
that does carry a signal fails the gate as stale; remove it in the
same change.

## Pre-flight the commit gates before the first commit attempt

The pre-commit hooks run their gates over the staged tree at commit
time; each rejection costs a full edit → test → commit round, and
reading one gate's failure at a time grows a one-offender-per-round
loop. `msks-preflight` delivers the same feedback before the first
commit attempt, all offenders at once:

```bash
devenv --quiet -O dotenv.enable:bool false shell -- msks-preflight
```

It prints every ruff violation, every deferred import, every
import cycle (`scripts/check_import_cycles.py`), every import-graph
gate violation (`scripts/check_import_graph.py` over
`import-graph.toml` — package DAG, ranks, snapshot counts, fan-in
ceiling, reachability, facades), every test without an assertion
signal (`scripts/check_test_assertions.py`), every ty diagnostic
over the baseline (`scripts/check_ty_baseline.py`: new findings,
and baseline entries a fix retired), every xenon
block above rank A, and the jscpd clone report over the full tree.
The ten sections run concurrently, and the collect-only pass runs
beside them, so the phase takes the slowest section. The gated
suite run carries a six-minute wall-clock budget (#1504): a wedged
run fails loudly inside it instead of sitting silent, and a TERM,
INT, or HUP aimed at the pre-flight takes the whole
`timeout`/pytest chain down with it, so nothing lingers to contend
with the next run — kill a stuck run by signal instead of waiting
it out. When anything
under `src/msks/` differs from the fork point on
`origin/main` (committed or working tree), it then runs the gated
suite — the `unit-tests` suite under the same coverage gate, with
quiet output and the `real_guest` tests deselected — so a green
coverage section satisfies the rule above
— and prints every missing line and
branch arc for the changed sources (`scripts/covgaps.py` reads the
`.coverage` the suite leaves; `bash scripts/preflight.sh --fast`
skips the suite for an instant lint/complexity pass). Off Linux the
suite's 100% total drops to a coarse floor (#691): the vendored
NFQUEUE binding and the Linux-only socket surfaces cannot execute
there, so their lines stay dark however green the run — the exact
changed-sources gate above holds on every host.

The working rule: run the pre-flight after writing code, fix
EVERYTHING it names in one editing pass, re-run, then commit. A green
pre-flight means the Python gates hold at commit time; the doc, nix,
shell, and yaml hooks still run there, and their failures name one
file and one rule apiece — a single extra round settles them.

Triage a coverage gap at write time, not after a red gate:

- Reach for deterministic cover first: a barrier/threading fixture
  for concurrency-order branches, rigged filesystem state for error
  paths (the suite has precedent for both).
- A branch the test host cannot reach (platform-specific, or only
  schedulable through a race the suite cannot arrange) takes
  `# pragma: no cover` with a comment naming the reason.

## Client subpackage isolation (`msks.client`)

Code in `src/msks/msks/client/` (the `msks` client: CLI, TUI, term
popup, forward helpers) imports stdlib, third-party packages, sibling
modules within `client/` itself, and a named allowlist of shared
leaves: `msks.identity` (key minting and vocabulary, used by the
daemon too), `msks.conformance_args` (the `image check` surface,
shared with the standalone parser), `msks.spec` (the leaf
vocabulary), and `msks.configio` (config-file reading and first-run
writing). The client ships in the same wheel but runs in the user's
environment against the daemon's HTTP API: it reaches app.state,
settings, and process-local singletons only through API responses.
The local `image check` runs the standalone conformance entry as a
child process (`python -m msks.conformance`), so the engine's daemon
composition never loads in the client. `src/msks/tests/test_layering.py`
enforces the rule (`test_client_imports_stay_within_the_allowlist`);
widening the allowlist is a deliberate edit there and in
`ALLOWED_EDGES`, with a shared-leaf reason.

## Import-graph gates

The import graph is checked by gates. Each gate is a rule plus a
small config file, so any codebase can adopt them by writing config,
not code.

- **No cycles.** Modules must not import in circles. Neither may
  packages. A package cycle needs a named exemption; exemptions only
  shrink, never grow.
- **Imports point down.** Each package has a rank number. An import
  may only go from a higher rank to a lower one. A new package gets
  a rank before it gets imports.
- **Coupling only shrinks.** Import counts between each package pair
  are stored in a snapshot file. A count may not grow unless the
  snapshot is updated in the same commit, with the reason.
- **No module is imported by too many others.** A ceiling is recorded
  in a file. When a module hits it, split the module. The ceiling
  only goes down.
- **Shipped code must be reachable.** Every module in the shipped
  package must be imported, directly or indirectly, from a declared
  entry point. Test-only code lives in the test tree.
- **Config files must match the code.** An allowlist entry nothing
  uses fails the gate. Remove it in the same PR that removed its last
  use.
- **Import names from the module that defines them.** Importing
  through a module that only re-exports fails, unless that module is
  on the facade list.

Run the gates after writing code and fix all findings in one pass.
Widening a config file is a deliberate edit: the diff states why.

## Type-check gate

Astral's `ty` type-checks the whole tree; `scripts/check_ty_baseline.py`
compares its diagnostics against `scripts/ty-baseline.json` (#1373).
The commit hook, `msks-preflight`, and `msks-ty` all run the one
script, and `--update-baseline` re-records the file. The baseline is
a ratchet, the same contract as the import-graph snapshots:

- **New diagnostics fail.** Fix the code, or run
  `msks-ty --update-baseline` and commit the baseline diff with the
  reason in the same commit.
- **Stale entries fail.** A baseline entry whose diagnostic was fixed
  must be pruned in the same commit that fixed it.
- **The keys carry no line numbers.** The gate matches diagnostics on
  path, column, and rule, the same shape ty's baseline JSON uses, so
  shifting lines above an unchanged diagnostic does not churn the
  baseline. The key is coarse by design: the same rule firing again
  at the same column of the same file counts as the same entry.

The ty subprocess runs with `PYTHONPATH` empty (ty 0.0.99 mis-resolves
first-party relative imports when the variable is unset, or holds a
file path), and `[tool.ty.environment]` in pyproject.toml pins the
venv. The spikes are outside the gate (`[tool.ty.src]` exclude).

## Lines gate

`scripts/lines-gate.sh` fails when a module under `src/msks/msks/`
exceeds the ceiling the script carries (1,000 lines; the ceiling only
goes down). The gate names the file and its count and does nothing
else. Do not grow the file past the ceiling, and do not reach for the
exemption list first.

Split the module into a package. Read it and group what belongs
together: one responsibility per submodule, each submodule's docstring
stating that responsibility. A mechanical cut (midpoint halves,
fixed-size chunks) passes the gate and is still the wrong split. The
import-graph rules apply to the new package: it gets a rank before it
gets imports, and pair counts resnapshot in the same commit.

`scripts/lines-exemptions.txt` is the last resort, for a file whose
split cannot land in the change that crossed the ceiling. An entry
whose file is at or under the ceiling fails the gate as stale; the
commit that brings a listed file back under removes its entry.

## TUI spatial navigation (no focus traps)

The textual TUI must use **spatial navigation** — arrow keys move focus
between logical areas (tab strips, lists, form fields) without requiring
Tab/Shift-Tab to cross boundaries. Never create **focus traps** (a
composite widget that swallows all keys and won't release focus without
Tab). Specifically:

- Down from a tab strip or section header enters the list/pane below it.
- Up from the first row of a list returns focus to the tab strip above.
- Left/Right move between sibling columns or tab pages.
- Tab/Shift-Tab still works as a fallback, but arrows must always be
  sufficient to reach any element in reading order (top-to-bottom,
  left-to-right).
- When implementing a new screen or widget, add the key bridges that let
  arrows cross its boundaries.

## Prose writing: state what the feature does

In docs, docstrings, config comments, GitHub issue and PR bodies, and
review or issue comments that document operator-facing behavior,
describe what a mode or setting **does**, not a list of what it lacks.
"No public name needed, no ACME account, no ports 80/443, no
redirect" is negative parallelism — the reader must reconstruct the
behavior from its absences, and the list drifts into jargon
compression ("no ACME account" instead of "msks does not contact a
certificate authority"). Write the positive statements instead:

```markdown
Wrong: - **No HTTP→HTTPS redirect** — the outer proxy owns port 80
and does its own redirecting; msks disables the automatic
one.
Right: - **The HTTPS listener binds `listen:port`, and that is the
only port involved.** The automatic HTTP→HTTPS redirect stays
off: your outer proxy already sends browsers to HTTPS, and an
enabled redirect would try to bind port 80 — a bind that
fails when msksd runs as an unprivileged user.
```

When an absence _is_ the behavior (a redirect that stays off, a
setting that is unused), state it as a fact and give the reason —
not as a headline "No X" bullet. Use concrete nouns over shorthand:
"certificates are stored in `<state_dir>/caddy-storage`", not
"leaves live under the storage path". Applies to `docs/` prose, the
env-var reference rows, the first-run config template comments, and
issue/PR bodies and comments alike. Docs-chapter diffs and PR
descriptions that introduce a run of "No …" bullets are a review
flag — rewrite before merging.

## Docs prose: plain sentences

`docs/` chapters read as machine-written when every sentence carries
three facts, two em-dash asides, and a verb no human picks. Operator
docs are instructions: write the simple sentence, and add complexity
only when the simple sentence is wrong. Docstrings keep their own
voice; this rule is for `docs/` prose.

- **One fact per sentence.** A sentence that states the behavior, its
  reason, and its exception wants to be three sentences. Break it.
- **No em-dash interjections.** "A bare `msks` — no arguments at all —
  launches the tree" is two facts jammed into one slot. Use a
  parenthesis, a comma, or a new sentence. Literal values (`msks —
{workspace}`) are exempt: they are content, not prose.
- **Unstack the relative clauses.** "the count of mounts the daemon's
  derived state holds unresolved" makes the reader hold three nouns
  in the air. Write "how many of the workspace's mounts are
  unresolved."
- **Plain verbs.** Files, settings, and commands _are_, _show_,
  _use_, _run_, _fail_, _report_. Nothing "names" a path, no option
  "rides" a command, no value "lands" in a cache, no key "sits" on a
  binding. "Names" is the strongest single tell: the tui.md rewrite
  removed 23 uses of it. "Ride" (every form) and "dial" (verb and
  noun) are banned outright (#872): a value is _sent as_ the header,
  a client _connects to_ the socket, the connection _is made as_
  `root`. Never "rides as", "dials", or "the dial is `root`".
- **Cut the filler.** "simply", "just", "note that", "it is worth
  noting" add nothing. Delete them.
- **No `, so` or semicolon hinges on long sentences.** A comma-plus-so
  or a semicolon that joins two complete sentences is a sentence break
  waiting to happen: end the sentence there and start a new one. Save
  `, so` for short sentences whose cause and effect fit in one breath.
- **Parentheses carry one aside, briefly.** A parenthetical that holds
  a clause of its own, or parentheses that make up most of a sentence,
  are a sentence in hiding. Promote the content to its own sentence.
  A short parenthetical (a name, a path, a quick gloss) is fine.

```markdown
Wrong: A workspace whose mounts skip carries a marker in the status
column — `✗1 stopped` — the count of mounts the daemon's derived state
holds unresolved; the marker stands until the config and the row agree
again, and the mounts chapter names every kind of skip and its reason.

Right: A workspace with unresolved mounts shows a marker in the status
column: `✗1 stopped` is how many of the workspace's mounts are
unresolved. The marker clears when the config and the workspace agree
again. The mounts chapter lists every kind of skip and its reason.
```

```markdown
Wrong: Both guests export `SSL_CERT_FILE` (a bundle of the platform's
own roots with the CA appended; the variable replaces the default
lookup, so it must carry both), `NODE_EXTRA_CA_CERTS` for node-based
clients, and `GIT_SSL_CAINFO` pointing at the same bundle for git.
NixOS's `/etc/profile` reads no `profile.d`, so its sanctioned
`/etc/profile.local` hook sources the same exports; that also brings
the LLM proxy's environment alive there.

Right: Both guests export three variables for the interception CA.
`SSL_CERT_FILE` points at a bundle of the platform's own roots with
the CA appended. The variable replaces the default lookup, so the
bundle must carry both. `NODE_EXTRA_CA_CERTS` serves node-based
clients, and `GIT_SSL_CAINFO` points git at the same bundle. NixOS's
`/etc/profile` reads no `profile.d`. Its sanctioned
`/etc/profile.local` hook sources the same exports, which also brings
the LLM proxy's environment alive there.
```

The wrong/right pairs are actual before and after sentences from the
chapters. A docs sentence over roughly 30 words, or carrying more
than one aside, or hinging on `, so` or a semicolon between two full
sentences, or hiding most of its content in parentheses, is a rewrite
signal: re-read it as a reader and split it.

## Changelog (`docs/changes.md`)

`docs/changes.md` is the single source of truth for human-authored release notes,
formatted as [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Version
headings escape the opening bracket (`## \[Unreleased]`, `## \[v1.2.3] - date`)
so the docs build does not parse them as Markdown link references (#3142); they
render as plain `## [Unreleased]`-style headings. The file has two
rendering surfaces:

- **Docs site** — the whole file renders as one page at `/changes/`, sidebar entry
  "Changelog" (nav is in `zensical.toml`). Includes the `## [Unreleased]`
  section, so in-flight work is visible.
- **Release tab** — when a `v*` tag is pushed, `release.yml` checks out the code
  **at the tag**, extracts that version's `## [<version>]` section, and prepends it
  to GitHub's auto-generated notes (PR list + compare link).

### When to add an entry

Add a bullet under `## \[Unreleased]` **in the same PR that introduces the change**
(not as an afterthought, not after merge). Use the matching subsection:

- **Added** — new feature, config var, CLI flag, endpoint.
- **Changed** — change to existing behavior, default, or signature.
- **Deprecated** — soon-to-be-removed.
- **Removed** — now removed.
- **Fixed** — notable bug fix.
- **Security** — vulnerability fix.
- **Breaking** — sub-section under any version for changes requiring operator/integrator
  action on upgrade. Call out the migration.

Each entry must be **2–4 sentences max**. Lead with the **bold setting or feature
name**, then the issue number in parens. State what changed and what operators
need to know. Link to docs if they exist. Do not include internal justification
("because X was broken"), migration history, implementation notes (module names,
internal APIs, code paths), or test infrastructure detail. Only explain old
behavior if the operator must act (Breaking section).

Example:

```markdown
- **`MSKSD_DNS_SEARCH` (#2055).** Comma-separated DNS search domains
  passed to workspace containers via `--dns-search`. Reloadable on SIGHUP.
```

Add an entry for anything an **operator, integrator, or end user** would notice:
new/changed config or defaults, behavior changes, security fixes, notable fixes,
new features.

**Skip** entries for: pure internal refactors (moving code between modules,
renaming internal classes/variables, restructuring state objects), test/CI/doc
churn with no user-visible effect, and dependency bumps that don't change
behavior. Internal architecture changes (e.g. "X is now a class instead of free
functions", "Y now takes app instead of app_state") are invisible to users and
create noise — do not add changelog entries for them.

### When to garden for a release

Right before pushing the tag — as two commits on `main` (either order,
both in or before the commit you tag):

1. Rename `## \[Unreleased]` → `## \[vX.Y.Z] - YYYY-MM-DD`
   (today's date). The `v` prefix and bracket form **must match the tag exactly**;
   the `- YYYY-MM-DD` date suffix is optional but conventional. Escape the
   opening bracket (`\[`) as shown — it keeps the docs build warning-free
   (#3142). The workflow matches the section heading as a prefix and strips
   backslashes first, so `## \[v1.0.5] - 2026-07-07` matches tag `v1.0.5` (a
   bare `## [v1.0.5]` would still match, but don't write it that way).
2. Insert a fresh, empty `## \[Unreleased]` heading directly above it.
3. Bump the version in the four files the release wheel reads —
   `pyproject.toml`, `src/msks/msks/spec/version.py`, `nix/msks-pkg.nix`,
   and `uv.lock` (`uv lock` refreshes the lock's own entry) — and commit
   it, e.g. `chore(release): the vX.Y.Z version bump`.
4. Commit the changelog, e.g. `chore(changelog): cut vX.Y.Z`.
5. Tag and cut: `devenv --quiet -O dotenv.enable:bool false shell -- git tag vX.Y.Z && devenv --quiet -O dotenv.enable:bool false shell -- scripts/cut-release.sh vX.Y.Z`. The script pushes the tag ALONE, waits for its Deploy Docs run to finish green, then pushes main — pushing tag and main together races the docs workflow's concurrency group and silently loses the versioned snapshot (#805). The script refuses a tag whose tree disagrees with the tag's version or lacks its changelog section, before anything is pushed (#922). Re-running the script after an interrupted cut is safe.

**Critical sequencing:** `release.yml` checks out the tagged
commit's tree, so both the `[Unreleased]` → `[vX.Y.Z]` rename **and the
version bump must land in (or before) the commit you tag**. A tag whose
`pyproject.toml` version disagrees fails the workflow's wheel gate seven
seconds in (#922). If you tag a commit that still has the changes under
`[Unreleased]`, the workflow finds no `## [vX.Y.Z]` section and the release body
falls back to pure auto-generated notes — the human-authored section is silently lost.

### After a release

Nothing to do in `docs/changes.md` itself — the `[Unreleased]` heading you created
at cut time is already in place for the next cycle's entries. Just start adding new
entries under it.

## Worktrees

- When asked to create a worktree, put the worktree inside the repository
  root's `.worktrees` subdirectory. When using a worktree, do not commit
  anything to the main branch or use the main repository to commit anything —
  all commits go on the worktree's own branch within the worktree.
- Worktrees should have a directory name no longer than 16 characters.

## Pull request titles

- Every PR created to address a GitHub issue must include that issue's
  number in the PR title, as a parenthesized suffix — e.g.
  `Add DNS search domains (#2055)`. GitHub appends the PR's own number
  at squash-merge time, so the issue number in the title is what ties
  the PR back to its originating issue in lists, history, and
  notifications.
- This applies to every PR opened from a `gh issue` (via `/workon`,
  `/stackon`, or directly) — check the title before `gh pr create`.

## Closing the issue on merge

- The PR body must contain the exact phrase `Closes #<issue>` (or
  `Fixes`/`Resolves #<issue>`) for the originating issue. GitHub closes the
  issue automatically only on those keyword forms; near-misses such as
  "closing #3447" do nothing, and the issue stays open after the merge
  until someone closes it by hand.
- Put the phrase in its own sentence in the Summary (e.g. "Closes #2055."),
  and check the issue state after merging; if it is still open, close it
  with a comment recording the landing commits.
