"""One shared image store for the daemon-flow egress smokes (#1359).

Every daemon-flow e2e here (daemon, probe, and the two NixOS
lane tests: the four that point a daemon at MSKSD_DEFAULT_IMAGE)
boots its own msksd against a fresh state dir, and the daemon's
startup bootstrap imports that archive before uvicorn binds. A
full import of the 2.26GB guest archive copies the archive
privately, hashes the copy, and extracts the 2.25GB rootfs member:
about 10GB of I/O per test, paid once per test in the lane. The session-scoped
fixture below pays it once per session instead: the first test
that asks for an archive imports it into one shared state dir,
and every test hardlinks the unpacked ``images/<digest>`` entry
into its own state dir. The links are free on the one filesystem
the state dirs share under /tmp; a TMPDIR on another device falls
back to a plain copy. The daemon's ``warm_import`` fast path then
finds the record already present, and each test's startup cost
drops to the archive hash that path still does.

The conformance egress smoke keeps its own full import: the
ARCHIVE row is a contract point, and the checker's own medicine
is the test.
"""

import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from msks.imagestore import import_archive, load_record, set_default


def link_file(source: Path, target: Path) -> None:
    """One file into a test's store: a hardlink while the shared
    store and the state dir sit on one filesystem (the 2.25GB
    rootfs is linked, not copied), a plain copy otherwise."""
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def clone_tree(source: Path, target: Path) -> None:
    """One unpacked cache entry into a test's store, file by file.
    The import's layout is flat today; a nested member would
    recurse the same way."""
    target.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        if item.is_dir():
            clone_tree(item, target / item.name)
        else:
            link_file(item, target / item.name)


@pytest.fixture(scope="session")
def prime_image_store() -> Iterator[Callable[[Path, Path], None]]:
    """Import each distinct archive once, into one shared state
    dir; yield the per-test primer."""
    shared = Path(tempfile.mkdtemp(prefix="msks-egress-prime-"))
    digests: dict[str, str] = {}

    def prime(archive: Path, state_dir: Path) -> None:
        digest = digests.get(str(archive))
        if digest is None:
            digest = import_archive(archive, shared).hash
            digests[str(archive)] = digest
        clone_tree(shared / "images" / digest, state_dir / "images" / digest)
        retained = shared / "images" / f"archive-{digest}.tar"
        if retained.is_file():
            link_file(retained, state_dir / "images" / retained.name)
        set_default(digest, state_dir)
        # The clone's own check: the record must load from the
        # cloned entry, or the daemon silently re-imports. An
        # archive rebuilt mid-session under the same path passes
        # this too — the daemon's warm hash is what notices, and a
        # miss self-heals into the full import.
        record = load_record(state_dir / "images" / digest)
        assert record is not None, (
            f"the primed entry {digest[:12]} does not load as a record"
        )

    yield prime
    shutil.rmtree(shared, ignore_errors=True)
