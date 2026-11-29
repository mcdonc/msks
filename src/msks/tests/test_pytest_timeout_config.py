"""The suite's own timeout ceiling is wired as claimed (#157).

#151's incident: a stall cost 10-15 minutes per run while "passing".
These pin the guardrails' wiring -- the ceiling in addopts, the
durations reporting, the registered marker the smoke override uses,
and the smoke conftest's hook that lifts the ceiling for real boots
and tags them ``real_guest`` for the gated local runs to deselect
(#1250).
"""

import importlib.util
from pathlib import Path

import pytest

SMOKE_CONFTEST = Path(__file__).parent / "test_smoke" / "conftest.py"


def test_ceiling_is_60s_in_addopts(pytestconfig) -> None:
    """60s, not the old 30s (#468): the TUI harness polls credit
    OS-descheduled spans back to their deadlines, so a healthy
    test under parallel-suite load can legitimately run past 30s
    of wall clock."""
    assert "--timeout=60" in pytestconfig.getini("addopts")


def test_addopts_report_durations(pytestconfig) -> None:
    assert "--durations=10" in pytestconfig.getini("addopts")


def test_timeout_marker_is_registered() -> None:
    """pytest-timeout's marker exists -- the smoke override and any
    per-test ceiling depend on it being registered by the plugin."""
    assert hasattr(pytest.mark, "timeout")


def test_real_guest_marker_is_registered(pytestconfig) -> None:
    """The marker is in the ini (#1250): the smoke conftest and the
    three real-image imports add it by name, and an unregistered
    marker would warn on every collection."""
    names = [m.split(":", 1)[0] for m in pytestconfig.getini("markers")]
    assert "real_guest" in names


def test_smoke_conftest_lifts_the_ceiling() -> None:
    """The smoke conftest owns the marker-level override hook that
    pytest-timeout honors above the ini/addopts default -- and the
    hook marks ONLY items from its own directory (#154 r3: the
    filter is load-bearing; without it every unit test in a
    full-tree run would run at the smoke ceiling). Every smoke item
    also carries ``real_guest`` (#1250), budgeted or not: the
    gated local runs deselect by it."""
    spec = importlib.util.spec_from_file_location(
        "smoke_conftest", SMOKE_CONFTEST
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module.pytest_collection_modifyitems)
    # pytest's -m deselection reads the markers the hook adds: the
    # hook states it runs first instead of leaning on registration
    # order. pluggy keeps the marker's options on the function under
    # the project name, the attribute pytest itself reads.
    opts = getattr(module.pytest_collection_modifyitems, "pytest_impl", {})
    assert opts.get("tryfirst") is True

    class Item:
        def __init__(self, path: Path, markers=None):
            self.path = path
            self.marks: list = []
            self._markers = list(markers or [])

        def add_marker(self, mark) -> None:
            self.marks.append(mark)

        def get_closest_marker(self, name: str):
            found = [m for m in self._markers if m.name == name]
            return found[-1] if found else None

    def names(item: Item) -> list[str]:
        return [m.name for m in item.marks]

    here = SMOKE_CONFTEST.parent
    smoke_item = Item(here / "test_egress.py")
    unit_item = Item(here.parent / "test_local_driver.py")
    lookalike = Item(here.parent / "test_smoke_harness.py")
    budgeted = Item(
        here / "test_egress.py",
        [pytest.mark.timeout(4000)],  # noqa: PT023 - a bare marker
    )
    module.pytest_collection_modifyitems(
        [smoke_item, unit_item, lookalike, budgeted]
    )
    assert names(smoke_item) == ["real_guest", "timeout"], (
        "smoke items must get the tag and the override"
    )
    assert not unit_item.marks, "unit items must keep the 60s ceiling"
    assert not lookalike.marks, "a test_smoke_* FILE is not the dir"
    assert names(budgeted) == ["real_guest"], (
        "an item carrying its own timeout budget keeps it — the "
        "opt-in dev bootstrap runs past the 30-minute ceiling; "
        "the tag rides regardless"
    )
