"""The ty type-check gate (#1373).

Astral's ``ty`` type-checks the whole tree; this script compares the
diagnostics it names against ``scripts/ty-baseline.json`` so the gate
landed green on a tree that already carries 2,200 findings. The
baseline is a ratchet, the same shape as the import-graph coupling
snapshots: a diagnostic the tree does not have yet fails the gate
(new), an entry whose diagnostic was fixed fails it too (stale), and
growth happens only as a visible same-commit baseline diff with the
reason. The commit-time hook, ``msks-preflight``, and the ``msks-ty``
shell script all run this one script, so the invocation has a single
definition.

ty's own ``--update-baseline`` writes the file (its JSON keys the
entries by rule and columns, without line numbers, so an unrelated
line shift does not churn the baseline); this script only parses
``--output-format concise`` lines and compares the same keys. The ty
subprocess runs with ``PYTHONPATH`` set to an empty string: with the
variable unset, or holding the devenv shell's ``sitecustomize.py``
file path, ty 0.0.99 mis-resolves every first-party relative import
(``from .bridge import ...`` reads as ``import-not-found``). Third-
party resolution comes from ``[tool.ty.environment] python`` in
pyproject.toml, which pins the devenv venv, so the gate does not read
``VIRTUAL_ENV``.

Usage:
    check_ty_baseline.py [--update-baseline] [--ty PATH]
                         [--root DIR] [--baseline PATH]

    --update-baseline re-records the live diagnostic set (the fix
    flow for both directions; commit the diff with the reason).
    --ty names the ty binary (default: ``ty`` from PATH). --root and
    --baseline point the gate at another tree (the test suite does).
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

# A baseline key: (path, 0-based column, rule). The column shifts by
# one from ty's printed output, which is 1-based; the baseline JSON
# stores 0-based startColumn. The line number is not part of the key,
# so a diagnostic that moves when unrelated code shifts above it
# stays the same entry.
Key = tuple[str, int, str]

CONCISE = re.compile(
    r"^(?P<path>[^:\n]+):(?P<line>\d+):(?P<col>\d+): "
    r"(?P<severity>error|warning)\[(?P<rule>[a-z0-9-]+)\] (?P<message>.*)$"
)


@dataclass(frozen=True)
class Entry:
    """One parsed ty diagnostic, in the shape ty prints it."""

    path: str
    line: int
    col: int
    severity: str
    rule: str
    message: str


def parse_concise(output: str) -> list[Entry]:
    """Parse ``ty check --output-format concise`` lines into entries.

    Lines that do not match a diagnostic (ty's trailer, stray shell
    noise) drop out: the count comes from the matched lines.
    """
    entries = []
    for text in output.splitlines():
        found = CONCISE.match(text)
        if found:
            entries.append(
                Entry(
                    path=found.group("path"),
                    line=int(found.group("line")),
                    col=int(found.group("col")),
                    severity=found.group("severity"),
                    rule=found.group("rule"),
                    message=found.group("message"),
                )
            )
    return entries


def live_key(entry: Entry) -> Key:
    """The baseline-space key of a parsed diagnostic."""
    return (entry.path, entry.col - 1, entry.rule)


def load_baseline(path: Path) -> Counter[Key]:
    """Read ty's baseline JSON into the key multiset it names.

    A count above one means the same rule fired at the same column of
    the same file more than once; the multiset keeps both sides of
    the comparison honest. Corrupt JSON fails with the re-record
    flow, not a traceback: a hand edit or a merge conflict is how a
    tracked baseline turns unreadable (the staged rename in
    update_baseline keeps a dying ty out of that set).
    """
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        print(
            f"check_ty_baseline: FAIL — {path} is not valid JSON ({exc}); "
            "re-record it with --update-baseline",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    entries: Counter[Key] = Counter()
    for file, findings in data.get("files", {}).items():
        for finding in findings:
            entries[(file, finding["startColumn"], finding["rule"])] += 1
    return entries


def entry_counter(entries: list[Entry]) -> Counter[Key]:
    """Count parsed diagnostics the way the baseline counts them."""
    live: Counter[Key] = Counter()
    for entry in entries:
        live[live_key(entry)] += 1
    return live


def gate_env() -> dict[str, str]:
    """The ty subprocess env: PYTHONPATH empty (module docstring)."""
    return {**os.environ, "PYTHONPATH": ""}


def plural(count: int, singular: str, plural_form: str) -> str:
    """The count with the right noun form: 1 entry, 2 entries."""
    if count == 1:
        return f"1 {singular}"
    return f"{count} {plural_form}"


def report_missing_ty(ty: str) -> None:
    """Fail readably when the ty binary does not resolve."""
    print(
        f"check_ty_baseline: FAIL — ty not found at '{ty}'. ty comes from "
        "the devenv packages; run msks-ty (or the checker) inside the "
        "devenv shell.",
        file=sys.stderr,
    )


def spawn(
    ty: str, root: Path, extra: list[str]
) -> subprocess.CompletedProcess:
    """Run ty from the tree root with the gate's environment.

    ``PYTHONPATH`` is set to an empty string on purpose (see the
    module docstring); everything else passes through, so the pinned
    venv from pyproject.toml resolves third-party imports. A missing
    binary exits the gate with a named failure, not a traceback.
    """
    try:
        return subprocess.run(
            [ty, "check", *extra, "--no-progress"],
            cwd=root,
            env=gate_env(),
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        report_missing_ty(ty)
        raise SystemExit(2) from None


def run_ty(ty: str, root: Path) -> subprocess.CompletedProcess:
    """Type-check the whole tree, one diagnostic per output line."""
    return spawn(ty, root, ["--output-format", "concise"])


def print_new(entries: list[Entry], new: Counter[Key]) -> bool:
    """Name the diagnostics the baseline does not carry.

    Consumes the counter while printing, in ty's run order, so a rule
    that fired twice at one column prints twice when both firings are
    new and once when one is. Returns whether anything printed.
    """
    remaining = Counter(new)
    lines = []
    for entry in entries:
        key = live_key(entry)
        if remaining[key] > 0:
            remaining[key] -= 1
            lines.append(
                f"  {entry.path}:{entry.line}:{entry.col}: "
                f"{entry.severity}[{entry.rule}] {entry.message}"
            )
    if not lines:
        return False
    print(
        f"check_ty_baseline: FAIL — "
        f"{plural(len(lines), 'diagnostic', 'diagnostics')} the baseline "
        "does not carry:",
        file=sys.stderr,
    )
    for line in lines:
        print(line, file=sys.stderr)
    print(
        "Fix the code, or record the findings deliberately: run\n"
        "  devenv --quiet shell -- msks-ty --update-baseline\n"
        "and commit the baseline diff with the reason.",
        file=sys.stderr,
    )
    return True


def print_stale(stale: Counter[Key]) -> bool:
    """Name the baseline entries no live diagnostic matches."""
    if not stale:
        return False
    total = sum(stale.values())
    print(
        f"check_ty_baseline: FAIL — {plural(total, 'entry', 'entries')} in "
        "the baseline without a live diagnostic:",
        file=sys.stderr,
    )
    for path, column, rule in sorted(stale):
        count = stale[(path, column, rule)]
        suffix = f" x{count}" if count > 1 else ""
        print(
            f"  {path}: [{rule}] at column {column + 1}{suffix}",
            file=sys.stderr,
        )
    print(
        "A diagnostic was fixed or removed; prune the baseline so it only "
        "names live findings: run\n"
        "  devenv --quiet shell -- msks-ty --update-baseline\n"
        "and commit the shrinkage.",
        file=sys.stderr,
    )
    return True


def report_tool_failure(done: subprocess.CompletedProcess) -> None:
    """Show ty's own output when the tool itself fails (not rc 0/1)."""
    sys.stdout.write(done.stdout)
    sys.stderr.write(done.stderr)
    print(
        f"check_ty_baseline: FAIL — ty exited {done.returncode}",
        file=sys.stderr,
    )


def check(ty: str, root: Path, baseline: Path) -> int:
    """Fail on new diagnostics and on stale baseline entries."""
    if not baseline.is_file():
        print(
            f"check_ty_baseline: FAIL — no baseline at {baseline}; record the "
            "current set with --update-baseline",
            file=sys.stderr,
        )
        return 1
    done = run_ty(ty, root)
    if done.returncode not in (0, 1):
        report_tool_failure(done)
        return max(done.returncode, 1)
    live_entries = parse_concise(done.stdout)
    live = entry_counter(live_entries)
    recorded = load_baseline(baseline)
    found_new = print_new(live_entries, live - recorded)
    found_stale = print_stale(recorded - live)
    if found_new or found_stale:
        return 1
    print(
        f"check_ty_baseline: {sum(live.values())} diagnostics, all recorded "
        "in the baseline"
    )
    return 0


def update_baseline(ty: str, root: Path, baseline: Path) -> int:
    """Re-record the baseline with ty's own writer (update mode).

    ty writes the file itself, keeping its JSON shape (rule, columns,
    and line count per file); this script never synthesizes entries.
    ty writes a staging sibling and the rename lands it, so a ty that
    dies mid-write cannot leave a half-written tracked baseline.
    """
    staged = baseline.with_name(baseline.name + ".staged")
    done = spawn(ty, root, ["--baseline", str(staged), "--update-baseline"])
    sys.stdout.write(done.stdout)
    sys.stderr.write(done.stderr)
    if done.returncode != 0:
        staged.unlink(missing_ok=True)
        return done.returncode
    os.replace(staged, baseline)
    print(
        "check_ty_baseline: baseline updated — review the diff and commit it "
        "with the reason (growth) or the shrinkage (fixes)."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the gate over this repository (or the tree given)."""
    here = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root", type=Path, default=here, help="tree to check (default: here)"
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="baseline file (default: ROOT/scripts/ty-baseline.json)",
    )
    parser.add_argument("--ty", default="ty", help="ty binary (default: PATH)")
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="re-record the live diagnostic set into the baseline",
    )
    args = parser.parse_args(argv)
    baseline = (
        args.baseline or args.root / "scripts" / "ty-baseline.json"
    ).resolve()
    if not (args.root / "pyproject.toml").is_file():
        print(
            f"check_ty_baseline: FAIL — {args.root} holds no pyproject.toml. "
            "ty discovers the project, and its [tool.ty] config, from one; "
            "run from a root that has its own, or an ancestor's tree gets "
            "checked instead.",
            file=sys.stderr,
        )
        return 2
    if args.update_baseline:
        return update_baseline(args.ty, args.root, baseline)
    return check(args.ty, args.root, baseline)


if __name__ == "__main__":
    raise SystemExit(main())
