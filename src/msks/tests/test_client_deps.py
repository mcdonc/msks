"""The client dependency set's pinning tests (#1451).

The gates themselves live in ``scripts/check_client_deps.py`` —
the same script the macOS verify job runs against a venv holding
only the client group (``macos.yml``): the suite wraps it here so
a client file that starts importing a daemon dependency fails
this test, not the bundle build. See the script's docstring for
what each gate pins.
"""

import importlib.util
import sys
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[3] / "scripts" / ("check_client_deps.py")
)
spec = importlib.util.spec_from_file_location("check_client_deps", SCRIPT)
assert spec is not None and spec.loader is not None  # the script exists
check_client_deps = importlib.util.module_from_spec(spec)
sys.modules["check_client_deps"] = check_client_deps
spec.loader.exec_module(check_client_deps)


def test_client_tree_imports_are_declared_in_the_client_group():
    problems = check_client_deps.declared_gate_problems()
    assert not problems, "\n".join(problems)


def test_client_tree_imports_with_the_daemon_dependencies_blocked():
    problems = check_client_deps.import_gate_problems()
    assert not problems, "\n".join(problems)


def test_client_group_closure_locks_macos_arm64_wheels():
    problems = check_client_deps.wheel_gate_problems()
    assert not problems, "\n".join(problems)
