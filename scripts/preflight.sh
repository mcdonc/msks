#!/usr/bin/env bash
# Pre-commit gate feedback in one pass, BEFORE the commit attempt (#43).
#
# The hook suite runs the same gates this script runs; the difference
# is timing and what you get to read. A hook rejection arrives after a
# full edit -> test -> commit round and shows one gate's output at a
# time, which grows a one-offender-per-round habit (fix the first xenon
# block or the first missing branch, re-run, meet the next one). This
# script prints, in a single output:
#
#   - every ruff check violation and every file ruff format would
#     rewrite, over every Python file in the tree, tracked or untracked
#   - every deferred import scripts/check_deferred_imports.py finds
#   - every import cycle scripts/check_import_cycles.py names (#387)
#   - every import-graph gate violation scripts/check_import_graph.py
#     names over import-graph.toml (package DAG, ranks, snapshot
#     counts, fan-in ceiling, reachability, facades)
#   - every test without an assertion signal
#     (scripts/check_test_assertions.py, #1219)
#   - every ty diagnostic scripts/check_ty_baseline.py names
#     (new over the baseline, or a baseline entry no live
#     diagnostic matches) (#1373)
#   - every xenon offender in the graded set (scripts/xenon-gate.sh)
#   - the jscpd clone report (scripts/jscpd-gate.sh)
#   - every module-length offender (scripts/lines-gate.sh: the
#     2000-line ceiling and the shrinking exemption list)
#     The ten sections above run concurrently (#1250): the phase
#     takes the slowest section, not the sum of them.
#   - a --collect-only pass before the suite (#690): a module that
#     cannot import is named in seconds instead of a long suite run
#     that fails the same way at the end. The pass runs beside the
#     ten sections and is read before the suite starts.
#   - when anything under src/msks/ differs from the fork point on
#     origin/main (committed or working tree): the gated suite run —
#     `unit-tests` under the same coverage gate, -q output, with the
#     real_guest tests deselected (the marker the unit-tests script
#     carries too) — then every missing coverage line and branch arc
#     for the changed backend sources (scripts/covgaps.py)
#
#   The suite run is bounded and kill-whole (#1504): a wall-clock
#   budget of minutes fails a wedged run loudly (the 124 exit path)
#   instead of letting it sit silent, the suite runs in its own
#   process group with its output buffered to a file, and a TERM,
#   INT, or HUP aimed at this script takes the whole timeout/pytest
#   chain down at once — a killed pre-flight leaves nothing behind
#   to contend with the next run.
#
# Every section is timed (#690) and the summary carries a duration
# column plus a total, so the slow phase of a run is visible without
# reaching for a stopwatch. The ten cheap sections overlap, so the
# total is less than the column's sum.
#
# Usage: preflight.sh [--fast]
#   --fast skips the suite run: an instant lint/complexity pass.
#
# The intended loop: run this before the FIRST commit attempt, fix
# everything it names in one editing pass, re-run, then commit. A
# green pre-flight means the Python gates hold at commit time; the
# doc, nix, shell, and yaml hooks still run there, and their failures
# name one file and one rule apiece.
set -uo pipefail

cd "$(dirname "$0")/.." || exit 1

fast=0
if [ "${1:-}" = "--fast" ]; then
  fast=1
  shift
fi

fail=0
summary=()
gaps_out=""
# The cheap sections' job files (#1250): one output, one exit status,
# and one duration per job, under a directory the EXIT trap removes
# with the suite's own temp files.
section_names=()
section_dir=$(mktemp -d)
trap 'rm -rf "$section_dir"; [ -z "$gaps_out" ] || rm -f "$gaps_out"' EXIT

note() { printf '\n== %s ==\n' "$1"; }

# Wall-clock seconds since the script started (bash's SECONDS ticks
# from shell startup; capture an explicit zero point so the total
# describes this script, not the enclosing shell's age).
start_seconds=$SECONDS

fmt_duration() {
  s=$1
  if [ "$s" -ge 60 ]; then
    printf '%dm%02ds' $((s / 60)) $((s % 60))
  else
    printf '%ds' "$s"
  fi
}

record() {
  # name|status|seconds — the seconds feed the summary's timing
  # column (#690): the slow section is visible in every run, not
  # only when someone thinks to reach for a stopwatch.
  summary+=("$1|$2|${3:-0}")
  if [ "$2" = FAIL ]; then
    fail=1
  fi
}

# The cheap sections run concurrently (#1250): start_section spawns
# each command as its own job, writing output, exit status, and
# duration to files under section_dir; wait_sections waits for every
# job (the collect-only pass included) and then prints each
# section's output in start order, so the reading order and the
# summary table keep the shape the sequential run had. On the host
# that measured it the ten sections summed to about 21s one after
# another; concurrent, the phase takes the slowest (about 2s for
# ty, whose whole-tree check parallelizes across cores). A job that
# dies before writing its status reads as FAIL.
start_section() {
  name=$1
  shift
  local n=${#section_names[@]}
  local out=$section_dir/$n.out rc=$section_dir/$n.rc secs=$section_dir/$n.secs
  (
    s=$SECONDS
    if "$@" >"$out" 2>&1; then
      echo 0 >"$rc"
    else
      echo 1 >"$rc"
    fi
    echo $((SECONDS - s)) >"$secs"
  ) &
  section_names+=("$name")
}

wait_sections() {
  local i name out rc secs status
  wait
  for i in "${!section_names[@]}"; do
    name=${section_names[$i]}
    out=$section_dir/$i.out rc=$section_dir/$i.rc secs=$section_dir/$i.secs
    note "$name"
    cat "$out"
    if [ "$(cat "$rc" 2>/dev/null)" = 0 ]; then
      status=PASS
    else
      status=FAIL
    fi
    record "$name" "$status" "$(cat "$secs" 2>/dev/null || echo 0)"
  done
}

# Tracked-or-untracked Python files: the set the ruff and
# deferred-imports hooks grade. --cached --others --exclude-standard
# includes new files git ls-files alone would miss until staging (the
# commit-time hook grades them) and keeps gitignored scratch out.
pyfiles=()
while IFS= read -r f; do
  pyfiles+=("$f")
done < <(git ls-files --cached --others --exclude-standard '*.py')

# The gated suite and covgaps need the venv's pytest/coverage:
# resolve the interpreter explicitly so the run works however this
# script is invoked (inside `devenv shell` plain `python` is the venv
# interpreter; a bare nix python ships neither package), keeping
# plain `python` as the fallback.
venv_python=.devenv/state/venv/bin/python
if [ ! -x "$venv_python" ]; then
  venv_python=python
fi

# Everything under src/msks/ that differs from the fork point on
# origin/main, plus staged, unstaged, and untracked files (new files
# count: an unmeasured module fails the coverage gate). Without
# origin/main the base is HEAD: the diff side then sees only
# working-tree changes, so committed changes escape detection (the
# warning below says so). Deletions drop out on both sides — a file
# that no longer exists has no gaps to fix. -uall lists untracked
# files individually instead of collapsed directories.
if base=$(git merge-base HEAD origin/main 2>/dev/null); then
  :
else
  base=$(git rev-parse HEAD)
  echo "preflight: origin/main not found — comparing against HEAD;" \
    "committed changes escape the coverage trigger" >&2
fi
changed_all=$(
  {
    git diff --name-only --diff-filter=ACMR "$base" -- src/msks
    git status --porcelain -uall -- src/msks |
      grep -Ev '^(D|.D)' |
      sed -e 's/^...//' -e 's/.* -> //'
  } | sort -u
)

# Alembic loads the migration tree (env.py and the version files)
# by exec, outside the import system, so the suite's coverage never
# measures them — the same blindness CI's fail-under gate has. They
# stay out of the covgaps list instead of failing as "never measured",
# and so do non-Python assets (the Lima template, #721): coverage
# records .py files only, so an asset can never appear as measured.
backend=()
while IFS= read -r f; do
  backend+=("$f")
done < <(
  printf '%s\n' "$changed_all" |
    grep '^src/msks/msks/' |
    grep '\.py$' |
    grep -v '^src/msks/msks/migrations/' || true
)

# Collection gate (#690): a module that cannot import — a
# Linux-only .so on a Mac, a syntax error — fails the suite run
# minutes in and under xdist the error surfaces only in the final
# report. A --collect-only pass costs seconds and names the
# offender up front; the suite result is unchanged (a collection
# error fails the run either way), only the wait to learn it. The
# pass runs beside the cheap sections (#1250) when a suite run will
# follow it, and its verdict is read before the suite starts.
collect_out=""
collect_rc=""
if [ "$fast" -eq 0 ] && [ -n "$changed_all" ]; then
  collect_out=$section_dir/collect.out
  collect_rc=$section_dir/collect.rc
  {
    if "$venv_python" -m pytest src/msks/tests --collect-only -q >"$collect_out" 2>&1; then
      echo 0 >"$collect_rc"
    else
      echo 1 >"$collect_rc"
    fi
  } &
fi

start_section "ruff check" ruff check ${pyfiles[@]+"${pyfiles[@]}"}
start_section "ruff format" ruff format --check ${pyfiles[@]+"${pyfiles[@]}"}
start_section "deferred-imports" "$venv_python" scripts/check_deferred_imports.py ${pyfiles[@]+"${pyfiles[@]}"}
start_section "import-cycles" "$venv_python" scripts/check_import_cycles.py
start_section "import-graph" "$venv_python" scripts/check_import_graph.py
start_section "test-assertions" "$venv_python" scripts/check_test_assertions.py
start_section "ty" "$venv_python" scripts/check_ty_baseline.py
start_section "xenon" bash scripts/xenon-gate.sh
start_section "jscpd" bash scripts/jscpd-gate.sh
start_section "lines" bash scripts/lines-gate.sh
echo "preflight: running the ten lint and complexity sections concurrently; their output follows in order" >&2
wait_sections

note "coverage"
coverage_start=$SECONDS
if [ "$fast" -eq 1 ]; then
  echo "skipped (--fast: lint and complexity only)"
  record "coverage" SKIP
elif [ -z "$changed_all" ]; then
  echo "nothing changed under src/msks — skipping the suite run"
  record "coverage" SKIP
else
  echo "changed under src/msks (vs $base and the working tree):"
  while IFS= read -r f; do
    echo "  $f"
  done < <(printf '%s\n' "$changed_all")
  if [ "$(cat "$collect_rc")" -ne 0 ]; then
    echo
    echo "collection failed — the suite cannot start; the error names the module:"
    tail -25 "$collect_out"
    record "coverage" FAIL "$((SECONDS - coverage_start))"
  else
    # The suite writes .coverage fresh: a stale file from an earlier run
    # would let covgaps report gaps that no longer exist (or hide new
    # ones) — delete first so the gap list describes THIS run.
    rm -f .coverage
    echo
    # A wall-clock budget (#690, cut to minutes by #1504): a wedged
    # run fails loudly inside it instead of sitting silent for the
    # rest of a 40-minute allowance. The healthy dev-host path is
    # about 90s for the suite and two minutes for the whole
    # pre-flight; six minutes bounds the gate with headroom for a
    # loaded host. The cold CI-class Linux box no longer sizes this
    # budget — CI runs the suite as its own job and never runs this
    # script, and a host that cannot fit the suite inside the budget
    # runs --fast and lets CI carry the suite; the budget is not
    # widened, because the gate's value is its speed. GNU coreutils'
    # timeout (the devenv shell provides it); -k follows up a TERM a
    # pytest child ignores with a KILL, so even a stubborn teardown
    # cannot outlast the budget.
    suite_budget=$((6 * 60))
    # Off Linux the suite's 100% total is the wrong bar (#691): the
    # vendored NFQUEUE binding dlopens a Linux library at import and
    # dies mid-module, and the Linux-only surfaces the suite names
    # with skips (SO_PEERCRED, SO_BINDTODEVICE, the ext4 resize
    # pair, the 127/8 live-interceptor replay) keep their lines
    # dark however green the run. The exact gate stays the covgaps
    # pass below over the changed sources; this coarse floor only
    # catches a run that stopped measuring outright. Linux keeps
    # the config's exact 100 as its explicit bar.
    cov_floor=(--cov-fail-under=100)
    if [ "$(uname -s)" != "Linux" ]; then
      cov_floor=(--cov-fail-under=90)
    fi
    # The real_guest tests stay out (#1250): CI's unit job carries
    # no built guest assets, so the real boots and the real-image
    # imports skip there and the coverage gate passes at 100 without
    # them. On a dev host with the assets built, conftest's TEST_*
    # defaults turn the same tests on, and they are the slowest tests
    # in the run. The smoke workflows and guest-assets.yml run them by
    # path; the unit-tests script carries the same -m.
    # #1504: the suite runs in the background, in its own process
    # group, with its output buffered to a file. timeout makes
    # itself the group leader, and pytest, the xdist workers, and
    # every child they spawn stay in that group, so the group id is
    # $! and one group signal reaches the whole chain. Backgrounding
    # is what makes a caller's kill whole: bash defers a signal trap
    # while a foreground command runs, so a TERM on this script left
    # today's foreground chain running out the whole budget, but a
    # trap set over a background job fires at once and takes the
    # group down with it. The buffered output decouples the suite
    # from the caller's drain: a caller that stops reading stdout
    # cannot wedge pytest's writes.
    suite_out=$section_dir/suite.out
    # The traps are installed BEFORE the suite forks: a signal in
    # the window after the fork but before the traps existed would
    # hit the script's default disposition, kill nothing, and leave
    # the chain running out the budget — the exact orphan the traps
    # exist to prevent. kill_suite guards on suite_pid for the
    # pre-fork case, so a signal that lands before the fork exits
    # cleanly with nothing to kill.
    # shellcheck disable=SC2329  # invoked from the signal traps below
    kill_suite() {
      # Whole-chain death on the caller's signal: TERM the group
      # (timeout, pytest, the workers, their children), give the
      # chain five seconds to die, then KILL what is left, and
      # show how far the run had gotten before the kill.
      if [ -n "${suite_pid:-}" ]; then
        kill -TERM -- "-$suite_pid" 2>/dev/null || true
        sleep 5
        kill -KILL -- "-$suite_pid" 2>/dev/null || true
        wait "$suite_pid" 2>/dev/null || true
        echo "preflight: killed with the suite running — its output so far:" >&2
        tail -15 "$suite_out" >&2
      fi
    }
    trap 'kill_suite; exit 130' INT
    trap 'kill_suite; exit 143' TERM
    trap 'kill_suite; exit 129' HUP
    timeout -k 30 "$suite_budget" \
      "$venv_python" -m pytest src/msks/tests -q -n auto \
      -m "not real_guest" "${cov_floor[@]}" >"$suite_out" 2>&1 &
    suite_pid=$!
    echo "preflight: suite running under a ${suite_budget}s budget; its output prints when it finishes" >&2
    echo "preflight: the buffered output can be watched live at $suite_out" >&2
    wait "$suite_pid"
    suite_rc=$?
    trap - INT TERM HUP
    cat "$suite_out"
    if [ "$suite_rc" -eq 124 ]; then
      echo
      echo "preflight: the suite exceeded its ${suite_budget}s budget —"
      echo "a test wedged past every per-test timeout, a session-end"
      echo "leak (a parked non-daemon thread) kept the run from exiting,"
      echo "or the xdist controller sat waiting on dead workers (#1504)."
      echo "Re-run once to rule out a one-off; a repeat wants the wedged"
      echo "lane scoped by path, or --fast with CI carrying the suite."
      suite=FAIL
    elif [ "$suite_rc" -eq 0 ]; then
      suite=PASS
    else
      suite=FAIL
    fi
    if [ -f .coverage ]; then
      if [ ${#backend[@]} -eq 0 ] && [ "$(uname -s)" != "Linux" ]; then
        # No product source changed (tests, scripts, docs alone) and
        # this host is off Linux: covgaps defaults to every measured
        # file, which here reports the platform-dark surfaces the
        # suite names with skips (#691) — with nothing changed to
        # grade, the pass is empty-handed, not all-files. Linux keeps
        # the all-files grade for a tests-only change: the per-arc
        # report is strictly sharper than the suite's aggregate
        # fail_under and catches a weakened test the aggregate hides.
        echo "no product sources under src/msks/msks changed — nothing for covgaps to grade"
        gaps=PASS
      else
        gaps_out=$(mktemp)
        if "$venv_python" scripts/covgaps.py ${backend[@]+"${backend[@]}"} >"$gaps_out" 2>&1; then
          gaps=PASS
        else
          gaps=FAIL
        fi
        cat "$gaps_out"
        rm -f "$gaps_out"
        gaps_out=""
      fi
    else
      echo "no coverage data written — the suite run above failed before measuring"
      gaps=FAIL
    fi
    if [ "$suite" = PASS ] && [ "$gaps" = PASS ]; then
      record "coverage" PASS "$((SECONDS - coverage_start))"
    else
      record "coverage" FAIL "$((SECONDS - coverage_start))"
    fi
  fi
fi

note "preflight summary"
for item in "${summary[@]}"; do
  name=${item%%|*}
  rest=${item#*|}
  status=${rest%%|*}
  secs=${rest##*|}
  printf '  %-16s %-4s %8s\n' "$name" "$status" "$(fmt_duration "$secs")"
done
printf '  %-16s %-4s %8s\n' "total" "" "$(fmt_duration "$((SECONDS - start_seconds))")"
if [ "$fail" -eq 0 ]; then
  echo "preflight: green — the Python gates hold; ready to commit."
  exit 0
fi
echo "preflight: fix every item above in one editing pass, then re-run."
exit 1
