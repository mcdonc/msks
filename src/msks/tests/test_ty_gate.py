"""The ty type-check gate (``scripts/check_ty_baseline.py``, #1373).

Pins the ratchet against throwaway trees driven by the real ty
binary: a recorded diagnostic set passes, a diagnostic the baseline
lacks fails and is named, a fixed diagnostic fails as a stale entry,
and a line shift above an unchanged diagnostic passes (the baseline
keys carry no line numbers, so unrelated churn does not touch the
file). The failure-mode tests drive stand-in binaries, so they run
wherever the checker does; the rest skip where ty is absent — the
macOS lane pip-installs the project on a stock runner with no
devenv toolchain, and the lint lane runs every gate with ty. The
parser is pinned against ty's concise output shape,
including the trailer lines it drops and the one-off column shift
between ty's printed columns and the baseline's 0-based keys.
"""

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "check_ty_baseline.py"
TY = shutil.which("ty")

# Parsed with the loader the timeout-config test uses: the checker
# lives under scripts/, outside the shipped package.
spec = importlib.util.spec_from_file_location("check_ty_baseline", SCRIPT)
assert spec is not None and spec.loader is not None
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def make_tree(tmp_path: Path, code: str) -> Path:
    """A throwaway project with one module of the given code."""
    root = tmp_path / "tree"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "tygate"\nversion = "0"\n'
    )
    (root / "app.py").write_text(code)
    return root


def make_fake_ty(tmp_path: Path, body: str) -> Path:
    """A stand-in ty binary the failure-mode tests drive."""
    fake = tmp_path / "fake-ty"
    fake.write_text("#!/bin/sh\n" + body)
    fake.chmod(0o755)
    return fake


def run_gate(
    root: Path, baseline: Path, *extra: str, ty: str | None = None
) -> subprocess.CompletedProcess:
    """Drive the checker over a throwaway tree.

        ``ty`` names a stand-in binary (the failure-mode tests); the
    default resolves the real ty. Where ty is absent the test skips
    (the macOS lane has no devenv toolchain; the lint lane runs every
    gate with ty).
    """
    if ty is None:
        if TY is None:  # pragma: no cover — foreign hosts, per the docstring
            pytest.skip("ty is not on PATH")
        ty = TY
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--root",
            str(root),
            "--baseline",
            str(baseline),
            "--ty",
            ty,
            *extra,
        ],
        capture_output=True,
        text=True,
    )


def test_parser_extracts_diagnostics_and_drops_noise() -> None:
    """Concise lines parse; trailers and blank noise drop out."""
    output = "\n".join(
        [
            "app.py:10:7: error[import-not-found] Cannot resolve `.bridge`",
            "app.py:12:41: warning[deprecated] `select` is deprecated",
            "Found 2 diagnostics",
            "",
        ]
    )
    entries = gate.parse_concise(output)
    assert [e.rule for e in entries] == ["import-not-found", "deprecated"]
    assert entries[0].path == "app.py"
    assert entries[0].line == 10
    assert entries[0].col == 7
    assert entries[1].severity == "warning"


def test_live_keys_shift_columns_into_baseline_space() -> None:
    """ty prints 1-based columns; the baseline stores 0-based keys.

    The shift is the one conversion between the two shapes, so an
    off-by-one there reads as every diagnostic being new and stale at
    once — the failure that motivated the key as a plain tuple.
    """
    entry = gate.parse_concise("app.py:10:41: error[no-op] message")[0]
    assert gate.live_key(entry) == ("app.py", 40, "no-op")


def test_recorded_set_passes(tmp_path: Path) -> None:
    """The gate lands green on a tree whose findings are recorded."""
    root = make_tree(tmp_path, "def f(x: int) -> str:\n    return x\n")
    baseline = tmp_path / "baseline.json"
    done = run_gate(root, baseline, "--update-baseline")
    assert done.returncode == 0, done.stderr
    done = run_gate(root, baseline)
    assert done.returncode == 0, done.stderr
    assert "1 diagnostic" in done.stdout


def test_new_diagnostic_fails_and_is_named(tmp_path: Path) -> None:
    """A finding the baseline lacks fails the gate, with the flow."""
    root = make_tree(tmp_path, "def f(x: int) -> str:\n    return x\n")
    baseline = tmp_path / "baseline.json"
    assert run_gate(root, baseline, "--update-baseline").returncode == 0
    (root / "app.py").write_text(
        "def f(x: int) -> str:\n    return x\n\n\n"
        "def g(y: int) -> str:\n    return y\n"
    )
    done = run_gate(root, baseline)
    assert done.returncode == 1
    assert "diagnostic the baseline does not carry" in done.stderr
    assert "invalid-return-type" in done.stderr
    assert "--update-baseline" in done.stderr


def test_fixed_diagnostic_fails_as_stale(tmp_path: Path) -> None:
    """A baseline entry with no live diagnostic fails the gate."""
    root = make_tree(tmp_path, "def f(x: int) -> str:\n    return x\n")
    baseline = tmp_path / "baseline.json"
    assert run_gate(root, baseline, "--update-baseline").returncode == 0
    (root / "app.py").write_text("def f(x: str) -> str:\n    return x\n")
    done = run_gate(root, baseline)
    assert done.returncode == 1
    assert "without a live diagnostic" in done.stderr
    assert "invalid-return-type" in done.stderr


def test_line_shift_above_a_diagnostic_passes(tmp_path: Path) -> None:
    """Baseline keys carry no line numbers, so line churn is inert."""
    root = make_tree(tmp_path, "def f(x: int) -> str:\n    return x\n")
    baseline = tmp_path / "baseline.json"
    assert run_gate(root, baseline, "--update-baseline").returncode == 0
    (root / "app.py").write_text(
        "# a comment block that shifts every line below it\n\n\n"
        "def f(x: int) -> str:\n    return x\n"
    )
    done = run_gate(root, baseline)
    assert done.returncode == 0, done.stderr


def test_missing_baseline_names_the_record_flow(tmp_path: Path) -> None:
    """No baseline file fails with the record hint, not a crash."""
    root = make_tree(tmp_path, "def f(x: int) -> str:\n    return x\n")
    done = run_gate(root, tmp_path / "absent.json")
    assert done.returncode == 1
    assert "no baseline at" in done.stderr
    assert "--update-baseline" in done.stderr


def test_missing_ty_binary_fails_with_the_devenv_hint(tmp_path: Path) -> None:
    """A ty that does not resolve names the devenv shell, not a traceback."""
    root = make_tree(tmp_path, "def f(x: int) -> str:\n    return x\n")
    baseline = tmp_path / "baseline.json"
    baseline.write_text("{}\n")
    done = run_gate(root, baseline, ty="/nonexistent/ty")
    assert done.returncode == 2
    assert "ty not found at '/nonexistent/ty'" in done.stderr
    assert "devenv shell" in done.stderr
    assert "Traceback" not in done.stderr


def test_ty_crash_fails_with_the_tool_exit(tmp_path: Path) -> None:
    """A ty that itself fails shows its output and exit code."""
    root = make_tree(tmp_path, "def f(x: int) -> str:\n    return x\n")
    baseline = tmp_path / "baseline.json"
    baseline.write_text("{}\n")
    fake = make_fake_ty(tmp_path, "echo boom >&2\nexit 3\n")
    done = run_gate(root, baseline, ty=str(fake))
    assert done.returncode == 3
    assert "ty exited 3" in done.stderr
    assert "boom" in done.stderr


def test_update_failure_leaves_the_tracked_baseline_alone(
    tmp_path: Path,
) -> None:
    """A ty that fails mid-update writes nothing the tree keeps."""
    root = make_tree(tmp_path, "def f(x: int) -> str:\n    return x\n")
    baseline = tmp_path / "baseline.json"
    baseline.write_text("{}\n")
    fake = make_fake_ty(tmp_path, "exit 4\n")
    done = run_gate(root, baseline, "--update-baseline", ty=str(fake))
    assert done.returncode == 4
    assert baseline.read_text() == "{}\n"
    assert list(tmp_path.glob("*.staged")) == []


def test_root_without_pyproject_is_refused(tmp_path: Path) -> None:
    """A root with no pyproject would check an ancestor's tree."""
    bare = tmp_path / "bare"
    bare.mkdir()
    done = run_gate(bare, tmp_path / "absent.json")
    assert done.returncode == 2
    assert "holds no pyproject.toml" in done.stderr


def test_corrupt_baseline_fails_with_the_rerecord_flow(tmp_path: Path) -> None:
    """Unreadable JSON names the file and the re-record flow."""
    root = make_tree(tmp_path, "def f(x: int) -> str:\n    return x\n")
    baseline = tmp_path / "baseline.json"
    baseline.write_text("{not json\n")
    done = run_gate(root, baseline)
    assert done.returncode == 2
    assert "not valid JSON" in done.stderr
    assert "--update-baseline" in done.stderr
