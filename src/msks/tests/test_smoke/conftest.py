"""The smoke suite runs under its own timeout ceiling (#157),
and every smoke test carries the ``real_guest`` marker (#1250).

Smoke tests boot real VMs; a single run spends
minutes in legitimate waiting. The unit ceiling (30s, from
pyproject's addopts) would cut them off mid-boot, so every test
collected from THIS directory gets the marker-level override
pytest-timeout honors over the ini default: 30 minutes -- still a
ceiling (a wedged boot fails loudly, named, instead of hanging the
nightly until the job timeout kills it silently).

The same items carry ``real_guest``: the marker the gated local
runs deselect (``msks-preflight``, ``unit-tests``, ``testmon`` pass
``-m "not real_guest"``), because CI's unit job never runs these
tests (no built guest assets) while a dev host with them built
turns them on through conftest's ``TEST_*`` defaults. The smoke
workflows and ``guest-assets.yml`` run them by path, with no
``-m``. pytest's own ``-m`` deselection reads the markers this hook
adds, and ``tryfirst`` states that ordering instead of leaning on
the registration order that happens to give it today.

The path filter is load-bearing: this hook receives EVERY item in
the session (conftest hooks are session-wide regardless of where the
conftest lives), and marking unit tests would lift the ceiling from
precisely the runs it exists to protect.
"""

from pathlib import Path

import pytest

_HERE = Path(__file__).parent


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if item.path.is_relative_to(_HERE):
            item.add_marker(pytest.mark.real_guest)
            if item.get_closest_marker("timeout") is not None:
                # A test that carries its own budget (the opt-in dev
                # bootstrap: downloads past the default ceiling)
                # keeps it; the marker closest to the item wins.
                continue
            item.add_marker(pytest.mark.timeout(1800))
