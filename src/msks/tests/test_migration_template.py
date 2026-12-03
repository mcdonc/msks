"""The preseeded migration template is shared, not rebuilt (#1341).

The session template used to walk Alembic once per xdist worker — 72
walks for a 72-worker run, and one walk for every cold scoped run.
It now builds one template per chain content under the temp root and
every later worker and run copies it. These pin the sharing from the
outside, the way a scoped suite run sees it: two runs under the same
temp root leave one template behind, and the second run leaves that
file untouched; a run whose keyed path cannot host the shared store
still passes on its private template.
"""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CONFTEST = Path(__file__).resolve().parent / "conftest.py"
A_LIGHT_TEST = "src/msks/tests/test_agecrypto.py::test_round_trip_ed25519"


def run_once(temp_root: Path) -> None:
    """One scoped suite run with *temp_root* as the temp root; a
    nonzero exit fails the caller (the run must stay green for the
    sharing to mean anything)."""
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            A_LIGHT_TEST,
            "--no-cov",
            "-p",
            "no:cacheprovider",
            "-q",
        ],
        check=True,
        cwd=ROOT,
        env={**os.environ, "TMPDIR": str(temp_root)},
    )


def conftest_chain_key() -> str:
    """The conftest's chain key, loaded from the file the suite
    actually runs (a conftest has no importable name)."""
    # The tests directory must precede the load: the conftest's own
    # `from guestassets import ...` needs it on sys.path, and a
    # by-path loader provides no rootdir magic.
    sys.path.insert(0, str(CONFTEST.parent))
    spec = importlib.util.spec_from_file_location("unit_conftest", CONFTEST)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.chain_key()


def test_the_second_run_reuses_the_first_runs_template(
    tmp_path: Path,
) -> None:
    run_once(tmp_path)
    templates = sorted(tmp_path.glob("msks-pytest-migrations-*/head.db"))
    assert len(templates) == 1, "one template directory per chain content"
    before = templates[0].stat()
    run_once(tmp_path)
    templates = sorted(tmp_path.glob("msks-pytest-migrations-*/head.db"))
    assert len(templates) == 1, "the same chain keys the same directory"
    after = templates[0].stat()
    assert (after.st_ino, after.st_mtime_ns) == (
        before.st_ino,
        before.st_mtime_ns,
    ), (
        "the second run copied the template — a second walk would "
        "have replaced the file"
    )


def test_a_run_without_a_usable_shared_store_still_passes(
    tmp_path: Path,
) -> None:
    """The private-template fallback: a regular file standing at the
    keyed path keeps the run green — the fixture builds its private
    template (Python's tempdir picker skips an unwritable TMPDIR, so
    an unusable *path* is the honest trigger, not an unusable root)."""
    keyed = tmp_path / (f"msks-pytest-migrations-{conftest_chain_key()[:16]}")
    keyed.write_text("a file, not the directory the shared store wants")
    run_once(tmp_path)
    assert not list(tmp_path.glob("msks-pytest-migrations-*/head.db")), (
        "the keyed path stayed a file — no shared template landed"
    )
