"""The workspace image catalog (#40): import, list, resolve, default."""

import asyncio
import bz2
import gzip
import hashlib
import json
import os
import shutil
import tarfile
import threading
import time
import uuid
from compression import zstd as zstd
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import certifi
import guestassets
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from msks.app import build_app
from msks.imagestore import (
    IMPORTED_STAMP,
    ImageCollision,
    ImageError,
    default_image,
    import_archive,
    list_images,
    remove,
    rename_image,
    resolve,
    set_default,
    sweep_crash_leftovers,
    unset_default,
    warm_import,
)
from msks.server.api import build_api
from msks.settings import NetSettings, ServerSettings, Settings, VmmSettings
from test_api import TOKEN, StubMicrovm, auth

from msks import imagestore


def must(record):
    """The record a lookup answered — the suite's own pin that it
    is not None, so the attribute reads below it check clean."""
    assert record is not None
    return record


def build_containerdisk(
    path: Path,
    name: str = "debian",
    version: str = "13.6",
    schema: int | None = None,
    members: dict | None = None,
    description: str | None = None,
    arch: str | None = None,
) -> None:
    """Write a minimal-but-valid container-image tar
    in containerDisk layout. *description* bakes the human
    identity (#564) into the layer's image.json; *arch* bakes the
    declared machine name (#638)."""
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        payload = members or {
            "boot/vmlinuz": b"kernel-bytes",
            "boot/initrd.img": b"initrd-bytes",
            "disk/rootfs.ext4": b"rootfs-bytes",
        }
        if schema is not False:
            manifest = {
                "schema": 2 if schema is None else schema,
                "name": name,
                "version": version,
                "cmdline": "console=ttyS0 root=/dev/vda ro",
            }
            if description is not None:
                manifest["description"] = description
            if arch is not None:
                manifest["arch"] = arch
            payload = dict(payload)
            payload["disk/image.json"] = json.dumps(manifest).encode()
        for member, content in payload.items():
            info = tarfile.TarInfo(f"./{member}")
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    layer.seek(0)
    with tarfile.open(path, "w") as outer:
        info = tarfile.TarInfo("layer.tar")
        info.size = layer.getbuffer().nbytes
        outer.addfile(info, layer)
        manifest = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(manifest)
        outer.addfile(info, BytesIO(manifest))


def test_import_and_list(tmp_path: Path) -> None:
    archive = tmp_path / "workspace-test-1.0.tar"
    build_containerdisk(archive)
    record = import_archive(archive, tmp_path)
    assert (record.name, record.version) == ("debian", "13.6")
    assert record.kernel.read_bytes() == b"kernel-bytes"
    assert record.rootfs.read_bytes() == b"rootfs-bytes"
    listed = list_images(tmp_path)
    assert [r.ref for r in listed] == ["debian:13.6"]
    # The archive itself is retained as the manageable artifact.
    assert (tmp_path / "images" / f"archive-{record.hash}.tar").is_file()


def test_import_is_idempotent_and_repairing(tmp_path: Path) -> None:
    archive = tmp_path / "a.tar"
    build_containerdisk(archive)
    first = import_archive(archive, tmp_path)
    second = import_archive(archive, tmp_path)
    assert first.hash == second.hash
    # A corrupted cache entry (missing kernel) is invisible until the
    # import re-populates it.
    first.kernel.unlink()
    assert list_images(tmp_path) == []
    repaired = import_archive(archive, tmp_path)
    assert repaired.kernel.is_file()


def test_resolve_forms(tmp_path: Path) -> None:
    a, b, c = (tmp_path / f"i{i}.tar" for i in range(3))
    build_containerdisk(a, version="13.5")
    build_containerdisk(b, version="13.6")
    build_containerdisk(c, name="alpine", version="3.22")
    for archive in (a, b, c):
        import_archive(archive, tmp_path)
    assert must(resolve("alpine", tmp_path)).ref == "alpine:3.22"
    assert must(resolve("debian", tmp_path)).ref == "debian:13.6"  # newest
    assert must(resolve("debian:13.5", tmp_path)).ref == "debian:13.5"
    by_hash = resolve(list_images(tmp_path)[0].hash, tmp_path)
    assert by_hash is not None
    assert resolve("nope", tmp_path) is None
    assert resolve("debian:99", tmp_path) is None


def rebuilt_members(i: int) -> dict:
    """Member bytes that vary per build: same reference, distinct
    content hashes — the rebuilt-archive shape (#186)."""
    return {
        "boot/vmlinuz": f"kernel-{i}".encode(),
        "boot/initrd.img": b"initrd-bytes",
        "disk/rootfs.ext4": b"rootfs-bytes",
    }


def test_import_stamps_and_refreshes_the_time(tmp_path: Path) -> None:
    """The cache carries an ``imported`` stamp (#186); the stamp —
    not the wall clock — is the record's truth, and a re-import
    moves it forward with the cache it swaps in."""
    archive = tmp_path / "a.tar"
    build_containerdisk(archive)
    record = import_archive(archive, tmp_path)
    assert record.imported is not None
    assert record.imported.tzinfo is not None
    recent = datetime.now(UTC) - timedelta(hours=1)
    assert record.imported > recent
    assert list_images(tmp_path)[0].imported == record.imported
    # An old stamp reads back as itself.
    old = datetime(2020, 1, 1, tzinfo=UTC)
    (tmp_path / "images" / record.hash / IMPORTED_STAMP).write_text(
        old.isoformat() + "\n"
    )
    assert list_images(tmp_path)[0].imported == old
    # A re-import refreshes the stamp along with the cache.
    reimported = import_archive(archive, tmp_path)
    assert reimported.imported is not None
    assert reimported.imported > old


def test_import_time_falls_back_to_the_cache_mtime(tmp_path: Path) -> None:
    """A cache that predates stamps (#186) — the stamp file gone or
    mangled — still reports a time: the directory's own."""
    archive = tmp_path / "a.tar"
    build_containerdisk(archive)
    record = import_archive(archive, tmp_path)
    cache = tmp_path / "images" / record.hash
    stamp = cache / IMPORTED_STAMP
    mtime = datetime(2019, 5, 4, tzinfo=UTC)
    stamp.unlink()
    os.utime(cache, (mtime.timestamp(), mtime.timestamp()))
    assert list_images(tmp_path)[0].imported == mtime
    # A stamp too mangled to parse falls back the same way (the
    # write itself bumps the directory's mtime, so re-pin it).
    stamp.write_text("not a date\n")
    os.utime(cache, (mtime.timestamp(), mtime.timestamp()))
    assert list_images(tmp_path)[0].imported == mtime


def test_same_reference_entries_order_by_import_time(tmp_path: Path) -> None:
    """Rebuilt archives pile up under one reference (#186); the
    listing orders them oldest-first, never by directory-listing
    order."""
    base = datetime(2026, 9, 1, tzinfo=UTC)
    hashes = []
    for i in range(3):
        archive = tmp_path / f"i{i}.tar"
        build_containerdisk(archive, members=rebuilt_members(i))
        hashes.append(import_archive(archive, tmp_path).hash)
    # Stamp the first import newest and the last oldest: import
    # time, not directory order, decides the listing.
    for i, digest in enumerate(hashes):
        when = base + timedelta(days=2 - i)
        (tmp_path / "images" / digest / IMPORTED_STAMP).write_text(
            when.isoformat() + "\n"
        )
    listed = list_images(tmp_path)
    assert [r.hash for r in listed] == [hashes[2], hashes[1], hashes[0]]


def test_naive_stamp_reads_as_utc(tmp_path: Path) -> None:
    """A hand-written stamp without an offset reads as UTC (#186
    review): two entries sharing a reference still order — the
    aware comparison never meets a naive stamp."""
    a, b = tmp_path / "a.tar", tmp_path / "b.tar"
    build_containerdisk(a, members=rebuilt_members(0))
    build_containerdisk(b, members=rebuilt_members(1))
    first = import_archive(a, tmp_path)
    second = import_archive(b, tmp_path)
    (tmp_path / "images" / first.hash / IMPORTED_STAMP).write_text(
        "2020-01-01T00:00:00\n"
    )
    (tmp_path / "images" / second.hash / IMPORTED_STAMP).write_text(
        "2021-06-01T00:00:00+00:00\n"
    )
    listed = list_images(tmp_path)
    assert [r.hash for r in listed] == [first.hash, second.hash]
    assert listed[0].imported == datetime(2020, 1, 1, tzinfo=UTC)


def test_default_selection(tmp_path: Path) -> None:
    a, b = tmp_path / "a.tar", tmp_path / "b.tar"
    build_containerdisk(a, name="one", version="1")
    build_containerdisk(b, name="two", version="2")
    import_archive(a, tmp_path)
    # Sole entry: the implicit default.
    assert must(default_image(tmp_path)).ref == "one:1"
    two = import_archive(b, tmp_path)
    # Two entries, no pointer: nothing is silently picked.
    assert default_image(tmp_path) is None
    set_default(two.hash, tmp_path)
    assert must(default_image(tmp_path)).ref == "two:2"
    # A stale pointer falls back to nothing (never a wrong image).
    set_default("f" * 64, tmp_path)
    assert default_image(tmp_path) is None


def test_unset_default(tmp_path: Path) -> None:
    """#270: clearing the pointer is idempotent, and the fallback
    rule takes over — the sole entry answers, several answer
    nothing."""
    a, b = tmp_path / "a.tar", tmp_path / "b.tar"
    build_containerdisk(a, name="one", version="1")
    build_containerdisk(b, name="two", version="2")
    one = import_archive(a, tmp_path)
    two = import_archive(b, tmp_path)
    set_default(two.hash, tmp_path)
    assert must(default_image(tmp_path)).ref == "two:2"
    unset_default(tmp_path)
    assert not (tmp_path / "images" / "default").exists()
    # Two entries, no pointer: nothing is silently picked.
    assert default_image(tmp_path) is None
    # The sole-entry fallback once one is gone.
    remove(one.hash, tmp_path)
    unset_default(tmp_path)
    assert must(default_image(tmp_path)).ref == "two:2"
    # A catalog without a pointer unsets cleanly.
    unset_default(tmp_path)
    assert must(default_image(tmp_path)).ref == "two:2"


@pytest.mark.parametrize(
    "mangle",
    [
        "no-manifest",
        "empty-layers",
        "missing-image-json",
        "missing-rootfs",
        "bad-schema",
        "bad-json",
    ],
)
def test_import_rejects_malformed(tmp_path: Path, mangle: str) -> None:
    archive = tmp_path / "bad.tar"
    if mangle == "no-manifest":
        with tarfile.open(archive, "w"):
            pass  # empty archive
    elif mangle == "empty-layers":
        with tarfile.open(archive, "w") as outer:
            blob = json.dumps([{"Layers": []}]).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(blob)
            outer.addfile(info, BytesIO(blob))
    elif mangle in ("missing-image-json", "missing-rootfs", "bad-schema"):
        members = {
            "boot/vmlinuz": b"k",
            "boot/initrd.img": b"i",
            "disk/rootfs.ext4": b"r",
        }
        if mangle == "missing-rootfs":
            del members["disk/rootfs.ext4"]
        build_containerdisk(
            archive,
            members=members,
            schema=(
                7
                if mangle == "bad-schema"
                else False
                if mangle == "missing-image-json"
                else None
            ),
        )
    else:  # bad-json: hand-roll an archive with junk image.json
        layer = BytesIO()
        with tarfile.open(fileobj=layer, mode="w") as tar:
            for member, content in {
                "boot/vmlinuz": b"k",
                "boot/initrd.img": b"i",
                "disk/rootfs.ext4": b"r",
                "disk/image.json": b"{not json",
            }.items():
                info = tarfile.TarInfo(f"./{member}")
                info.size = len(content)
                tar.addfile(info, BytesIO(content))
        layer.seek(0)
        with tarfile.open(archive, "w") as outer:
            info = tarfile.TarInfo("layer.tar")
            info.size = layer.getbuffer().nbytes
            outer.addfile(info, layer)
            blob = json.dumps([{"Layers": ["layer.tar"]}]).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(blob)
            outer.addfile(info, BytesIO(blob))
    with pytest.raises(ImageError):
        import_archive(archive, tmp_path)
    assert list_images(tmp_path) == []


def test_import_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ImageError, match="no such image archive"):
        import_archive(tmp_path / "absent.tar", tmp_path)


def test_gzip_layer_supported(tmp_path: Path) -> None:
    """dockerTools may emit compressed layers; the reader copes."""

    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        for member, content in {
            "boot/vmlinuz": b"k",
            "boot/initrd.img": b"i",
            "disk/rootfs.ext4": b"r",
            "disk/image.json": json.dumps(
                {
                    "schema": 2,
                    "name": "gz",
                    "version": "1",
                    "cmdline": "c",
                }
            ).encode(),
        }.items():
            info = tarfile.TarInfo(f"./{member}")
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    raw = layer.getvalue()
    archive = tmp_path / "gz.tar"
    with tarfile.open(archive, "w") as outer:
        info = tarfile.TarInfo("layer.tar.gz")
        info.size = len(gzip.compress(raw))
        outer.addfile(info, BytesIO(gzip.compress(raw)))
        blob = json.dumps([{"Layers": ["layer.tar.gz"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(blob)
        outer.addfile(info, BytesIO(blob))
    record = import_archive(archive, tmp_path)
    assert record.name == "gz"
    assert record.kernel.read_bytes() == b"k"


def test_import_of_the_shipped_zstd_outer_archive(tmp_path: Path) -> None:
    """#1434: the build's own artifact form — a zstd-compressed
    outer archive around an UNcompressed containerDisk layer —
    imports through the same stream (tarfile auto-detects zst on
    the project's Python), and the retained copy holds the exact
    compressed bytes: the digest, the retained file, and the
    published artifact stay one identity."""

    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        for member, content in {
            "boot/vmlinuz": b"k",
            "boot/initrd.img": b"i",
            "disk/rootfs.ext4": b"r",
            "disk/image.json": json.dumps(
                {
                    "schema": 2,
                    "name": "zst",
                    "version": "1",
                    "cmdline": "c",
                }
            ).encode(),
        }.items():
            info = tarfile.TarInfo(f"./{member}")
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    archive = tmp_path / "workspace-zst-1.tar.zst"
    layer.seek(0)
    with tarfile.open(archive, "w:zst") as outer:
        info = tarfile.TarInfo("layer.tar")
        info.size = layer.getbuffer().nbytes
        outer.addfile(info, layer)
        blob = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(blob)
        outer.addfile(info, BytesIO(blob))
    record = import_archive(archive, tmp_path)
    assert record.name == "zst"
    assert record.kernel.read_bytes() == b"k"
    assert record.rootfs.read_bytes() == b"r"
    retained = tmp_path / "images" / f"archive-{record.hash}.tar"
    assert retained.read_bytes() == archive.read_bytes()
    assert record.hash == hashlib.sha256(archive.read_bytes()).hexdigest()


def test_import_of_the_producer_shape_manifest_first(tmp_path: Path) -> None:
    """The packers' own layout (#1360's target shape): manifest.json
    first, the layer under an image-id directory with its config and
    VERSION beside it, and repositories last. The walk reads the
    layer by name, skips the bookkeeping members, and skips a layer
    member the cache keeps no file for."""
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        image = json.dumps(
            {
                "schema": 2,
                "name": "podman",
                "version": "1.0",
                "cmdline": "console=ttyS0",
            }
        ).encode()
        # --sort=name order, the real packer's: image.json before
        # the rootfs, a bookkeeping member the cache ignores.
        for name, content in (
            ("./disk/image.json", image),
            ("./boot/vmlinuz", b"kernel-bytes"),
            ("./boot/initrd.img", b"initrd-bytes"),
            ("./disk/rootfs.ext4", b"rootfs-bytes"),
            ("./etc/hostname", b"podman"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    image_id = "msks0123456789abcdef"
    archive = tmp_path / "podman.tar"
    with tarfile.open(archive, "w") as outer:
        manifest = json.dumps(
            [
                {
                    "Config": f"{image_id}/json",
                    "RepoTags": ["workspace-podman:1.0"],
                    "Layers": [f"{image_id}/layer.tar"],
                }
            ]
        ).encode()
        for name, blob in (
            ("manifest.json", manifest),
            (f"{image_id}/json", b'{"architecture":"amd64"}'),
            (f"{image_id}/layer.tar", layer.getvalue()),
            (f"{image_id}/VERSION", b"1.0"),
            ("repositories", b"{}"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(blob)
            outer.addfile(info, BytesIO(blob))
    record = import_archive(archive, tmp_path)
    assert (record.name, record.version) == ("podman", "1.0")
    assert record.kernel.read_bytes() == b"kernel-bytes"
    assert record.rootfs.read_bytes() == b"rootfs-bytes"
    assert (tmp_path / "images" / f"archive-{record.hash}.tar").is_file()


def test_import_reads_a_large_layer_before_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A layer that streams by before the manifest (the dockerTools
    shape) is read as the layer itself once it passes the presume
    bound, and the manifest's own Layers[0] must agree (#1360)."""
    monkeypatch.setattr(imagestore.importing, "LAYER_PRESUME_BYTES", 512)
    archive = tmp_path / "early-layer.tar"
    build_containerdisk(archive, name="early", version="1")
    record = import_archive(archive, tmp_path)
    assert record.kernel.read_bytes() == b"kernel-bytes"
    assert (tmp_path / "images" / f"archive-{record.hash}.tar").is_file()


def test_import_skips_a_large_junk_member_before_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unnamed large member that is no tar at all was never the
    layer: the presumption misses quietly, and the layer the
    manifest names (still ahead of it) wins (#1360 review)."""
    monkeypatch.setattr(imagestore.importing, "LAYER_PRESUME_BYTES", 512)
    archive = tmp_path / "junk-first.tar"
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        for name, content in (
            (
                "./disk/image.json",
                json.dumps(
                    {"schema": 2, "name": "jf", "version": "1", "cmdline": "c"}
                ).encode(),
            ),
            ("./boot/vmlinuz", b"kernel-bytes"),
            ("./boot/initrd.img", b"initrd-bytes"),
            ("./disk/rootfs.ext4", b"rootfs-bytes"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    with tarfile.open(archive, "w") as outer:
        for name, blob in (
            ("big.bin", b"J" * 600),
            ("layer.tar", layer.getvalue()),
            (
                "manifest.json",
                json.dumps([{"Layers": ["layer.tar"]}]).encode(),
            ),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(blob)
            outer.addfile(info, BytesIO(blob))
    record = import_archive(archive, tmp_path)
    assert record.kernel.read_bytes() == b"kernel-bytes"
    assert record.rootfs.read_bytes() == b"rootfs-bytes"


def test_import_covers_bytes_past_the_end_marker(tmp_path: Path) -> None:
    """The digest keys the whole file, not the tar inside it (#1360
    review): bytes past the end marker — padding, trailing garbage —
    still hash and retain, so the warm path keeps hitting for a
    source the daemon re-imports every start otherwise."""
    archive = tmp_path / "trailing.tar"
    build_containerdisk(archive, name="trailing", version="1")
    with archive.open("ab") as handle:
        handle.write(b"trailing garbage" * (2 << 20))
    record = import_archive(archive, tmp_path)
    assert record.hash == imagestore.hash_file(archive)
    retained = tmp_path / "images" / f"archive-{record.hash}.tar"
    assert retained.read_bytes() == archive.read_bytes()
    warm = warm_import(archive, tmp_path)
    assert warm is not None and warm.hash == record.hash


def test_walk_archive_reads_the_source_once(tmp_path: Path) -> None:
    """#1360's contract: one forward walk. The digest, the retained
    copy, and the boot-file extraction all key the same in-flight
    bytes; the source is read exactly once and never rewound."""
    archive = tmp_path / "one-pass.tar"
    build_containerdisk(archive, name="once", version="1")
    size = archive.stat().st_size
    retained = tmp_path / "retained.tar"
    staging = tmp_path / "staging"
    staging.mkdir()

    class ForwardSpy:
        """Delegating reader recording the walk's read positions."""

        def __init__(self, handle) -> None:
            self.handle = handle
            self.total = 0
            self.backwards = 0

        def read(self, size: int = -1) -> bytes:
            before = self.handle.tell()
            chunk = self.handle.read(size)
            if self.handle.tell() < before:
                self.backwards += 1
            self.total += len(chunk)
            return chunk

    with archive.open("rb") as handle, retained.open("wb") as sink:
        spy = ForwardSpy(handle)
        digest, manifest = imagestore.walk_archive(archive, spy, sink, staging)

    assert spy.backwards == 0
    assert spy.total == size
    assert digest == imagestore.hash_file(archive)
    assert retained.read_bytes() == archive.read_bytes()
    assert (manifest["name"], manifest["version"]) == ("once", "1")
    assert (staging / "kernel").read_bytes() == b"kernel-bytes"
    assert (staging / "rootfs.ext4").read_bytes() == b"rootfs-bytes"


def test_prefixed_reader_replays_then_reads_on() -> None:
    """The sniff's head replays ahead of the source (#1438): short
    reads may hand back head bytes alone, a sizeless read drains
    head and source together, and closing the replay leaves the
    source it fronts alone."""
    replay = imagestore.PrefixedReader(b"sniffed!", BytesIO(b"0123456789"))
    assert replay.read(4) == b"snif"
    assert replay.read(4) == b"fed!"
    assert replay.read() == b"0123456789"
    assert replay.read() == b""
    replay.close()
    whole = imagestore.PrefixedReader(b"head-", BytesIO(b"tail"))
    assert whole.read() == b"head-tail"


def test_the_readers_serve_the_raw_io_protocol() -> None:
    """Both readers answer ``readinto`` from ``read`` (#1438): the
    codec file objects hand their pulls to whichever method the
    reader below them exposes."""
    replay = imagestore.PrefixedReader(b"sniffed!", BytesIO(b"0123456789"))
    served = bytearray(6)
    assert replay.readinto(served) == 6
    assert bytes(served) == b"sniffe"
    bounded = imagestore.BoundedReader(BytesIO(b"layer-bytes"), 6)
    served = bytearray(4)
    assert bounded.readinto(served) == 4
    assert bytes(served) == b"laye"
    rest = bytearray(8)
    assert bounded.readinto(rest) == 2  # the member's remainder
    assert bytes(rest) == b"r-\0\0\0\0\0\0"
    decoded = imagestore.importing.Bz2Reader(
        bz2.BZ2File(BytesIO(bz2.compress(b"bz2-bytes")))
    )
    served = bytearray(4)
    assert decoded.readinto(served) == 4
    assert bytes(served) == b"bz2-"
    decoded.close()


def test_bounded_reader_delivers_only_the_member() -> None:
    """The member view (#1438) hands out the member's bytes and
    nothing past them: reads clamp at the size, a sizeless read
    drains the rest, and the stream underneath keeps whatever
    follows the member for the archive's next skip."""
    stream = BytesIO(b"layer-bytes-trailing")
    bounded = imagestore.BoundedReader(stream, 11)
    assert bounded.read(4) == b"laye"
    assert bounded.read() == b"r-bytes"
    assert bounded.read(4) == b""
    assert stream.read() == b"-trailing"


@pytest.mark.timeout(300)
@pytest.mark.real_guest
def test_import_of_the_real_built_image(tmp_path: Path) -> None:
    """The msks-build-guest containerDisk, when present, imports as-is.

    The ceiling lifts for this one test: the archive the toolchain
    bake grew past 2 GB (#266), and the import's plain file copy
    takes longer than the suite's 30 s default on CI runners'
    disks. The copy is the behavior under test — shrinking or
    parallel-cutting it would test something else — so the test
    names its own ceiling instead.
    """

    assets = guestassets.load_guest_assets()
    if assets is None:
        pytest.skip("guest assets not built")
    # .tar* matches both the shipped .tar.zst (#1434) and a
    # plain .tar an older build left in the dir.
    archives = sorted(assets.vmlinux.parent.glob("workspace-debian-*.tar*"))
    if not archives:
        pytest.skip("built image archive not present")
    record = import_archive(archives[-1], tmp_path)
    assert record.name == "debian"
    assert record.kernel.stat().st_size > 1_000_000
    assert record.rootfs.stat().st_size > 1_000_000_000
    # The retained archive is loadable by stock tooling: the RepoTag
    # must be a valid reference (the ''-escape bug shipped a literal
    # pair of quotes here once).
    with tarfile.open(archives[-1]) as tf:
        manifest = tf.extractfile("manifest.json")
        assert manifest is not None  # the archive carries a manifest
        tag = json.load(manifest)[0]["RepoTags"][0]
    assert "'" not in tag and "''" not in tag, tag


def nixos_guest_dir() -> Path:
    """The NixOS guest state dir (#250), mirroring the Debian one's
    resolution: GUEST_NIXOS_DIR relocates it (absolute as-is,
    relative below the repo root)."""
    override = os.environ.get("GUEST_NIXOS_DIR")
    base = Path(os.environ.get("DEVENV_ROOT", "."))
    if override is None:
        return base / ".devenv/state/guest-nixos"
    path = Path(override)
    return path if path.is_absolute() else base / path


def fedora_guest_dir() -> Path:
    """The Fedora guest state dir (#651), mirroring the Debian
    one's resolution: GUEST_FEDORA_DIR relocates it (absolute
    as-is, relative below the repo root)."""
    override = os.environ.get("GUEST_FEDORA_DIR")
    base = Path(os.environ.get("DEVENV_ROOT", "."))
    if override is None:
        return base / ".devenv/state/guest-fedora"
    path = Path(override)
    return path if path.is_absolute() else base / path


@pytest.mark.timeout(300)
@pytest.mark.real_guest
def test_import_of_the_real_built_nixos_image(tmp_path: Path) -> None:
    """The `msks-build-guest nixos` containerDisk (#250), when
    present, imports through the same schema — and the capabilities
    carry the whole NixOS-vs-Debian difference the daemon acts on:
    the same declared cloud-init provisioner, the same serial
    console getty. The ceiling lifts for the same reason as the Debian
    twin's: the toolchain bake (#268) grew the archive past the
    suite's 30 s copy budget on CI runners' disks."""

    archives = sorted(nixos_guest_dir().glob("workspace-nixos-*.tar*"))
    if not archives:
        pytest.skip("nixos guest assets not built")
    record = import_archive(archives[-1], tmp_path)
    assert record.name == "nixos"
    assert record.kernel.stat().st_size > 1_000_000
    assert record.rootfs.stat().st_size > 1_000_000_000
    assert record.provisioner == "cloud-init"
    with tarfile.open(archives[-1]) as tf:
        manifest = tf.extractfile("manifest.json")
        assert manifest is not None  # the archive carries a manifest
        tag = json.load(manifest)[0]["RepoTags"][0]
    assert "'" not in tag and "''" not in tag, tag


@pytest.mark.timeout(300)
@pytest.mark.real_guest
def test_import_of_the_real_built_fedora_image(tmp_path: Path) -> None:
    """The `msks-build-guest fedora` containerDisk (#651), when
    present, imports through the same schema and declares the same
    cloud-init provisioner the Debian and NixOS twins do. The
    ceiling lifts for the same reason as the Debian twin's: the
    archive's toolchain bake outweighs the suite's 30 s copy
    budget on CI runners' disks."""

    archives = sorted(fedora_guest_dir().glob("workspace-fedora-*.tar*"))
    if not archives:
        pytest.skip("fedora guest assets not built")
    record = import_archive(archives[-1], tmp_path)
    assert record.name == "fedora"
    assert record.kernel.stat().st_size > 1_000_000
    assert record.rootfs.stat().st_size > 1_000_000_000
    assert record.provisioner == "cloud-init"
    with tarfile.open(archives[-1]) as tf:
        manifest = tf.extractfile("manifest.json")
        assert manifest is not None  # the archive carries a manifest
        tag = json.load(manifest)[0]["RepoTags"][0]
    assert "'" not in tag and "''" not in tag, tag


async def test_image_endpoints_and_create_by_ref(tmp_path) -> None:
    """The catalog surfaces over the API and fills workspace boots."""

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        server=ServerSettings(
            db_path=tmp_path / "ws.db",
            bootstrap_token=TOKEN,
            event_poll_s=0.05,
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    api = build_api(app)

    archive = tmp_path / "in.tar"
    build_containerdisk(archive, name="debian", version="13.6")

    async with api.router.lifespan_context(api):
        async with AsyncClient(
            transport=ASGITransport(app=api), base_url="http://t"
        ) as http:
            await _drive_image_flow(http, archive)


async def _drive_image_flow(http, archive) -> None:

    listed = await http.get("/api/v1/images", headers=auth())
    assert listed.status_code == 200
    assert listed.json() == []

    imported = await http.post(
        "/api/v1/images", json={"source": str(archive)}, headers=auth()
    )
    assert imported.status_code == 201, imported.text
    assert imported.json()["ref"] == "debian:13.6"

    # First import became the default: bare create resolves.
    made = await http.post(
        "/api/v1/workspaces", json={"id": "ws-img"}, headers=auth()
    )
    assert made.status_code == 201, made.text
    row = made.json()
    assert row["kernel"].endswith("/kernel")
    assert row["rootfs"].endswith("/rootfs.ext4")
    assert row["cmdline"] == "console=ttyS0 root=/dev/vda ro"

    # Explicit ref, and an unknown one.
    made2 = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-img2", "image": "debian:13.6"},
        headers=auth(),
    )
    assert made2.status_code == 201
    missing = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-x", "image": "nope"},
        headers=auth(),
    )
    assert missing.status_code == 404

    listed = await http.get("/api/v1/images", headers=auth())
    assert listed.json()[0]["default"] is True

    bad = await http.post(
        "/api/v1/images", json={"source": "/absent.tar"}, headers=auth()
    )
    assert bad.status_code == 400

    # A second import must not steal the default designation.
    second_archive = archive.parent / "second.tar"
    build_containerdisk(second_archive, name="other", version="1")
    again = await http.post(
        "/api/v1/images", json={"source": str(second_archive)}, headers=auth()
    )
    assert again.status_code == 201
    listed = await http.get("/api/v1/images", headers=auth())
    defaults = [image for image in listed.json() if image["default"]]
    assert len(defaults) == 1
    assert defaults[0]["name"] == "debian"


async def test_create_explicit_artifacts_without_catalog(tmp_path) -> None:
    """Explicit kernel/rootfs with no catalog at all: the old shape."""

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "ws.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    with TestClient(build_api(app)) as client:
        made = client.post(
            "/api/v1/workspaces",
            json={"id": "ws-plain", "kernel": "/k", "rootfs": "/r"},
            headers={"authorization": f"Bearer {TOKEN}"},
        )
        assert made.status_code == 201, made.text
        row = made.json()
        assert row["initrd"] is None
        assert row["cmdline"] == "console=ttyS0 root=/dev/vda rw"
        explicit = client.post(
            "/api/v1/workspaces",
            json={
                "id": "ws-cmd",
                "kernel": "/k",
                "rootfs": "/r",
                "cmdline": "console=ttyS0 custom=1",
            },
            headers={"authorization": f"Bearer {TOKEN}"},
        )
        assert explicit.json()["cmdline"] == "console=ttyS0 custom=1"


def test_import_rejects_not_a_tar(tmp_path: Path) -> None:
    junk = tmp_path / "junk.tar"
    junk.write_bytes(b"this is not a tar archive at all")
    with pytest.raises(ImageError, match="not a tar archive"):
        import_archive(junk, tmp_path)


def test_import_rejects_a_layer_that_is_not_a_tar(tmp_path: Path) -> None:
    """The manifest names a member whose content is no tar at all:
    a named refusal, nothing installed."""
    archive = tmp_path / "junk-layer.tar"
    with tarfile.open(archive, "w") as outer:
        blob = b"this is not a tar archive at all"
        info = tarfile.TarInfo("layer.tar")
        info.size = len(blob)
        outer.addfile(info, BytesIO(blob))
        man = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(man)
        outer.addfile(info, BytesIO(man))
    with pytest.raises(ImageError, match="malformed container image"):
        import_archive(archive, tmp_path)
    assert list_images(tmp_path) == []


def test_import_rejects_directory_manifest(tmp_path: Path) -> None:
    """A directory named manifest.json is no manifest at all."""
    archive = tmp_path / "d.tar"
    with tarfile.open(archive, "w") as outer:
        outer.addfile(
            tarfile.TarInfo("manifest.json"), BytesIO(b"")
        ) if False else None
        info = tarfile.TarInfo("manifest.json")
        info.type = tarfile.DIRTYPE
        outer.addfile(info)
    with pytest.raises(ImageError, match="no manifest.json"):
        import_archive(archive, tmp_path)


def test_import_rejects_missing_layer_member(tmp_path: Path) -> None:
    archive = tmp_path / "ml.tar"
    with tarfile.open(archive, "w") as outer:
        blob = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(blob)
        outer.addfile(info, BytesIO(blob))
        # layer.tar deliberately absent
    with pytest.raises(ImageError, match="malformed container image"):
        import_archive(archive, tmp_path)


def test_import_rejects_bad_manifest_field(tmp_path: Path) -> None:
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        image = json.dumps(
            {"schema": 2, "name": "x", "version": "1"}  # no cmdline/port
        ).encode()
        info = tarfile.TarInfo("./disk/image.json")
        info.size = len(image)
        tar.addfile(info, BytesIO(image))
        for member, content in {
            "boot/vmlinuz": b"k",
            "boot/initrd.img": b"i",
            "disk/rootfs.ext4": b"r",
        }.items():
            info = tarfile.TarInfo(f"./{member}")
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    archive = tmp_path / "mf.tar"
    _wrap_layer(archive, layer)
    with pytest.raises(ImageError, match="missing 'cmdline'"):
        import_archive(archive, tmp_path)


def _wrap_layer(archive: Path, layer: BytesIO) -> None:
    layer.seek(0)
    with tarfile.open(archive, "w") as outer:
        info = tarfile.TarInfo("layer.tar")
        info.size = layer.getbuffer().nbytes
        outer.addfile(info, layer)
        blob = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(blob)
        outer.addfile(info, BytesIO(blob))


def test_list_skips_corrupt_cache_entries(tmp_path: Path) -> None:
    images = tmp_path / "images"
    bad = images / ("a" * 64)
    bad.mkdir(parents=True)
    (bad / "image.json").write_text("{not json")
    for member in ("kernel", "initrd", "rootfs.ext4"):
        (bad / member).write_bytes(b"x")
    assert list_images(tmp_path) == []


def test_resolve_well_formed_unknown_hash(tmp_path: Path) -> None:
    assert resolve("e" * 64, tmp_path) is None


async def test_default_image_bootstrap(tmp_path, capsys) -> None:
    """MSKSD_DEFAULT_IMAGE imports once at startup, as the default."""

    archive = tmp_path / "boot.tar"
    build_containerdisk(archive, name="boot", version="1")

    settings = Settings(
        vmm=VmmSettings(
            state_dir=tmp_path / "vms", default_image=str(archive)
        ),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "ws.db", bootstrap_token="t", event_poll_s=10.0
        ),
    )
    app = build_app(settings)
    api = build_api(app)
    with TestClient(api):
        default = default_image(tmp_path / "vms")
        assert default is not None
        assert default.ref == "boot:1"
        assert "default image boot:1" in capsys.readouterr().out

    # Second startup with the same archive: the warm path skips the
    # re-import entirely (no second "imported" line).
    app2 = build_app(settings)
    with TestClient(build_api(app2)):
        assert must(default_image(tmp_path / "vms")).ref == "boot:1"
        assert capsys.readouterr().out == ""

    # A REBUILT archive (content changed) is a fresh import and takes
    # the default slot however full the catalog is (#141): the dev
    # loop's console-helper edit must become what `msks create`
    # boots, not land silently beside the old default.
    rebuilt = tmp_path / "boot-rebuilt.tar"
    build_containerdisk(
        rebuilt,
        name="boot",
        version="1",
        members={
            "boot/vmlinuz": b"kernel-bytes-v2",
            "boot/initrd.img": b"initrd-bytes",
            "disk/rootfs.ext4": b"rootfs-bytes",
        },
    )
    settings = Settings(
        vmm=VmmSettings(
            state_dir=tmp_path / "vms", default_image=str(rebuilt)
        ),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "ws.db", bootstrap_token="t", event_poll_s=10.0
        ),
    )
    app3 = build_app(settings)
    with TestClient(build_api(app3)):
        assert must(
            default_image(tmp_path / "vms")
        ).hash == imagestore.hash_file(rebuilt)
        assert "default image boot:1" in capsys.readouterr().out

    # A broken pointer is loud but non-fatal: the API still serves.
    settings = Settings(
        vmm=VmmSettings(
            state_dir=tmp_path / "vms2", default_image="/absent.tar"
        ),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "ws2.db", bootstrap_token="t", event_poll_s=10.0
        ),
    )
    app = build_app(settings)
    api = build_api(app)
    with TestClient(api) as client:
        assert client.get("/api/v1/health").status_code == 200
        assert "default image import failed" in capsys.readouterr().out


async def test_seed_images_bootstrap(tmp_path, capsys) -> None:
    """MSKSD_SEED_IMAGES imports at every start, never designated
    (#448): a rebuilt guest converges into the catalog while the
    default designation stays the default image's own."""

    seeded = tmp_path / "nixos.tar"
    build_containerdisk(seeded, name="nixos", version="26.05pre-git-a")
    designated = tmp_path / "boot.tar"
    build_containerdisk(designated, name="boot", version="1")

    def make_state(seed: str) -> Settings:
        return Settings(
            vmm=VmmSettings(
                state_dir=tmp_path / "vms",
                default_image=str(designated),
                seed_images=(seed,),
            ),
            net=NetSettings(enabled=False),
            server=ServerSettings(
                db_path=tmp_path / "ws.db",
                bootstrap_token="t",
                event_poll_s=10.0,
            ),
        )

    # First start: both the default and the seed land; only the
    # default image owns the designation.
    with TestClient(build_api(build_app(make_state(str(seeded))))):
        refs = {row.ref for row in list_images(tmp_path / "vms")}
        assert "nixos:26.05pre-git-a" in refs
        assert must(default_image(tmp_path / "vms")).ref == "boot:1"
        assert "seed image nixos:26.05pre-git-a" in capsys.readouterr().out

    # Second start, archive unchanged: the warm path imports
    # nothing and prints nothing.
    with TestClient(build_api(build_app(make_state(str(seeded))))):
        assert capsys.readouterr().out == ""

    # A rebuilt archive is a fresh row, and a bare name resolves it
    # (the numeric tie breaks on import recency) while the default
    # designation stays untouched.
    rebuilt = tmp_path / "nixos-rebuilt.tar"
    build_containerdisk(
        rebuilt,
        name="nixos",
        version="26.05pre-git-b",
        members={
            "boot/vmlinuz": b"kernel-bytes-v2",
            "boot/initrd.img": b"initrd-bytes",
            "disk/rootfs.ext4": b"rootfs-bytes",
        },
    )
    with TestClient(build_api(build_app(make_state(str(rebuilt))))):
        assert (
            must(resolve("nixos", tmp_path / "vms")).version
            == "26.05pre-git-b"
        )
        assert must(default_image(tmp_path / "vms")).ref == "boot:1"
        assert "seed image nixos:26.05pre-git-b" in capsys.readouterr().out

    # A broken seed is loud but non-fatal, and blocks nothing: the
    # API still serves with the failure named.
    with TestClient(
        build_api(build_app(make_state(str(tmp_path / "absent.tar"))))
    ) as client:
        assert client.get("/api/v1/health").status_code == 200
        assert "seed image import failed" in capsys.readouterr().out


def test_resolve_newest_breaks_numeric_ties_by_import_recency(
    tmp_path: Path,
) -> None:
    """Two builds of one numeric version (#448) — the NixOS
    version's trailing store hash is the live case — resolve by
    import recency, never by the hash's lexical accident."""
    early = tmp_path / "early.tar"
    late = tmp_path / "late.tar"
    # The stale row carries the lexically larger version: the old
    # full-string ordering would keep booting it forever.
    build_containerdisk(early, version="26.05pre-git-zzzzzzzz")
    build_containerdisk(late, version="26.05pre-git-aaaaaaaa")
    hashes = [
        import_archive(archive, tmp_path).hash for archive in (early, late)
    ]
    base = datetime(2026, 9, 1, tzinfo=UTC)
    for i, digest in enumerate(hashes):
        when = base + timedelta(days=i)
        (tmp_path / "images" / digest / IMPORTED_STAMP).write_text(
            when.isoformat() + "\n"
        )
    newest = resolve("debian", tmp_path)
    assert newest is not None
    assert newest.version == "26.05pre-git-aaaaaaaa"


def test_resolve_newest_keeps_numeric_order_across_prerelease_minors(
    tmp_path: Path,
) -> None:
    """The numeric walk reads a fused prerelease tag's numbers
    (``05pre`` → ``5``) and stops at the first alpha-only segment:
    a newer minor outranks an older one however their store hashes
    spell, and recency never overrides the numbers (#448 review —
    the dropped-digit form tied 26.05pre with 26.11pre)."""
    early_minor = tmp_path / "old.tar"
    late_minor = tmp_path / "new.tar"
    build_containerdisk(early_minor, version="26.11pre-git-aaaaaaaa")
    build_containerdisk(late_minor, version="26.05pre-git-zzzzzzzz")
    hashes = [
        import_archive(archive, tmp_path).hash
        for archive in (early_minor, late_minor)
    ]
    base = datetime(2026, 9, 1, tzinfo=UTC)
    for i, digest in enumerate(hashes):
        when = base + timedelta(days=i)
        (tmp_path / "images" / digest / IMPORTED_STAMP).write_text(
            when.isoformat() + "\n"
        )
    # 26.11 wins although 26.05 imported later: (26, 11) > (26, 5).
    newest = resolve("debian", tmp_path)
    assert newest is not None
    assert newest.version == "26.11pre-git-aaaaaaaa"


def test_resolve_newest_keeps_a_newer_minor_prerelease_above_the_older_release(
    tmp_path: Path,
) -> None:
    """A prerelease of a newer minor outranks the older release
    (``6rc1``'s leading digits count): the dropped-digit form sank
    13.6rc1 below 13.5 forever."""
    release = tmp_path / "release.tar"
    prerelease = tmp_path / "prerelease.tar"
    build_containerdisk(release, version="13.5")
    build_containerdisk(prerelease, version="13.6rc1")
    import_archive(release, tmp_path)
    import_archive(prerelease, tmp_path)
    newest = resolve("debian", tmp_path)
    assert newest is not None
    assert newest.version == "13.6rc1"


def test_resolve_newest_prefers_the_recent_rebuild_under_one_reference(
    tmp_path: Path,
) -> None:
    """Two rows under one name:version (the rebuilt-archive shape,
    #186): the later import is what a bare name boots — the old
    ordering kept the oldest row."""
    hashes = []
    for i in range(2):
        archive = tmp_path / f"i{i}.tar"
        build_containerdisk(archive, members=rebuilt_members(i))
        hashes.append(import_archive(archive, tmp_path).hash)
    # Stamp the second import a day older than the first: recency,
    # not import-call order or directory listing, decides.
    base = datetime(2026, 9, 1, tzinfo=UTC)
    for i, digest in enumerate(hashes):
        when = base + timedelta(days=1 - i)
        (tmp_path / "images" / digest / IMPORTED_STAMP).write_text(
            when.isoformat() + "\n"
        )
    newest = resolve("debian", tmp_path)
    assert newest is not None
    assert newest.hash == hashes[0]


def test_import_layer_entry_is_directory(tmp_path: Path) -> None:
    archive = tmp_path / "ld.tar"
    with tarfile.open(archive, "w") as outer:
        info = tarfile.TarInfo("layer.tar")
        info.type = tarfile.DIRTYPE
        outer.addfile(info)
        blob = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(blob)
        outer.addfile(info, BytesIO(blob))
    with pytest.raises(ImageError, match="layer member missing"):
        import_archive(archive, tmp_path)


def test_import_image_json_is_directory(tmp_path: Path) -> None:
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        info = tarfile.TarInfo("./disk/image.json")
        info.type = tarfile.DIRTYPE
        tar.addfile(info)
    archive = tmp_path / "ijd.tar"
    _wrap_layer(archive, layer)
    with pytest.raises(ImageError, match="no disk/image.json"):
        import_archive(archive, tmp_path)


async def test_bootstrap_repoint_takes_default(tmp_path) -> None:
    """A changed MSKSD_DEFAULT_IMAGE owns the default slot (#141).

    The setting names the archive the environment just built: when
    its content changes (a rebuild, or an operator repoint), the
    fresh import becomes what bare creates boot — the first
    implementation only designated an empty catalog, so every
    rebuild after the first landed silently while creates kept
    booting the old default. A warm hit (content unchanged) never
    touches the pointer.
    """

    first, second = tmp_path / "a.tar", tmp_path / "b.tar"
    build_containerdisk(first, name="first", version="1")
    build_containerdisk(second, name="second", version="2")
    state = tmp_path / "vms"
    for archive, expected in ((first, "first:1"), (second, "second:2")):
        settings = Settings(
            vmm=VmmSettings(state_dir=state, default_image=str(archive)),
            net=NetSettings(enabled=False),
            server=ServerSettings(
                db_path=tmp_path / "ws.db",
                bootstrap_token="t",
                event_poll_s=10.0,
            ),
        )
        app = build_app(settings)
        with TestClient(build_api(app)):
            pass
        assert must(default_image(state)).ref == expected

    # Warm restart with the same pointer: no fresh import, the slot
    # stays exactly as the last fresh import left it.
    app = build_app(settings)
    with TestClient(build_api(app)):
        assert must(default_image(state)).ref == "second:2"


async def test_create_explicit_kernel_keeps_own_initrd(tmp_path) -> None:
    """Explicit artifacts win; the default image fills only cmdline."""

    archive = tmp_path / "d.tar"
    build_containerdisk(archive)
    settings = Settings(
        vmm=VmmSettings(
            state_dir=tmp_path / "vms", default_image=str(archive)
        ),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "ws.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    app = build_app(settings)

    app.state.microvm = StubMicrovm()
    with TestClient(build_api(app)) as client:
        made = client.post(
            "/api/v1/workspaces",
            json={
                "id": "ws-k",
                "kernel": "/my/kernel",
                "rootfs": "/my/rootfs",
            },
            headers={"authorization": f"Bearer {TOKEN}"},
        )
        assert made.status_code == 201, made.text
        row = made.json()
        assert row["kernel"] == "/my/kernel"
        assert row["initrd"] is None
        # No cmdline given and a record exists: the image's cmdline.
        assert row["cmdline"] == "console=ttyS0 root=/dev/vda ro"

        partial = client.post(
            "/api/v1/workspaces",
            json={"id": "ws-half", "kernel": "/k"},
            headers={"authorization": f"Bearer {TOKEN}"},
        )
        assert partial.status_code == 400
        assert "together" in partial.json()["detail"]


def test_import_manifest_not_json(tmp_path: Path) -> None:
    archive = tmp_path / "nj.tar"
    with tarfile.open(archive, "w") as outer:
        blob = b"{definitely not json"
        info = tarfile.TarInfo("manifest.json")
        info.size = len(blob)
        outer.addfile(info, BytesIO(blob))
    with pytest.raises(ImageError, match="malformed container image"):
        import_archive(archive, tmp_path)


def test_import_manifest_empty_layers_entry(tmp_path: Path) -> None:
    archive = tmp_path / "el.tar"
    with tarfile.open(archive, "w") as outer:
        blob = json.dumps([{"Layers": []}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(blob)
        outer.addfile(info, BytesIO(blob))
    with pytest.raises(ImageError, match="no layers"):
        import_archive(archive, tmp_path)


def test_import_manifest_empty_list(tmp_path: Path) -> None:
    archive = tmp_path / "e.tar"
    with tarfile.open(archive, "w") as outer:
        blob = json.dumps([]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(blob)
        outer.addfile(info, BytesIO(blob))
    with pytest.raises(ImageError, match="no layers"):
        import_archive(archive, tmp_path)


async def test_concurrent_same_hash_imports() -> None:
    """Two simultaneous imports of one archive cannot collide."""

    async def run(tmpdir):
        return await asyncio.to_thread(
            import_archive, tmpdir / "c.tar", tmpdir
        )

    root = Path("/tmp") / f"msks-conc-{uuid4hex()}"
    root.mkdir(parents=True)
    try:
        build_containerdisk(root / "c.tar", name="cc", version="1")
        results = await asyncio.gather(run(root), run(root), run(root))
        refs = {r.hash for r in results}
        assert len(refs) == 1
        assert len(list_images(root)) == 1
    finally:
        shutil.rmtree(root, ignore_errors=True)


def uuid4hex() -> str:

    return uuid.uuid4().hex[:10]


def test_resolve_numeric_versions(tmp_path: Path) -> None:
    """13.10 is newer than 13.9 (not lexically older)."""
    for version in ("13.9", "13.10"):
        archive = tmp_path / f"v{version}.tar"
        build_containerdisk(archive, version=version)
        import_archive(archive, tmp_path)
    assert must(resolve("debian", tmp_path)).ref == "debian:13.10"


def test_warm_import_skips_complete_cache(tmp_path: Path) -> None:

    archive = tmp_path / "w.tar"
    build_containerdisk(archive, name="warm", version="1")
    first = import_archive(archive, tmp_path)
    # Re-import via the warm path: same identity, no re-extraction
    # (the cache dir's inode survives).
    cache_dir = tmp_path / "images" / first.hash
    marker_stat = cache_dir.stat()
    warm = warm_import(archive, tmp_path)
    assert warm is not None and warm.hash == first.hash
    assert cache_dir.stat().st_ino == marker_stat.st_ino
    assert warm_import(tmp_path / "absent.tar", tmp_path) is None
    # A different archive is a miss, not a stale hit.
    other = tmp_path / "other.tar"
    build_containerdisk(other, name="other", version="9")
    assert warm_import(other, tmp_path) is None


def test_resolve_name_at_hash_pin(tmp_path: Path) -> None:
    a, b = tmp_path / "a.tar", tmp_path / "b.tar"
    build_containerdisk(a, name="debian", version="1")
    build_containerdisk(b, name="alpine", version="1")
    first = import_archive(a, tmp_path)
    second = import_archive(b, tmp_path)
    pinned = resolve(f"debian@{first.hash}", tmp_path)
    assert must(pinned).ref == "debian:1"
    # The pin names a different image: a miss, not a wrong answer.
    assert resolve(f"debian@{second.hash}", tmp_path) is None
    with pytest.raises(ImageError, match="malformed image hash"):
        resolve("debian@nothex", tmp_path)


async def test_image_delete_with_reference_guard(tmp_path) -> None:

    archive = tmp_path / "del.tar"
    build_containerdisk(archive, name="gone", version="1")
    settings = Settings(
        vmm=VmmSettings(
            state_dir=tmp_path / "vms", default_image=str(archive)
        ),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "ws.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    with TestClient(build_api(app)) as client:
        headers = {"authorization": f"Bearer {TOKEN}"}
        listed = client.get("/api/v1/images", headers=headers).json()
        digest = listed[0]["hash"]
        plain = client.post(
            "/api/v1/workspaces",
            json={"id": "ws-plain", "kernel": "/k", "rootfs": "/r"},
            headers=headers,
        )
        assert plain.status_code == 201
        made = client.post(
            "/api/v1/workspaces", json={"id": "ws-keep"}, headers=headers
        )
        assert made.status_code == 201
        malformed = client.post(
            "/api/v1/workspaces",
            json={"id": "ws-badref", "image": "gone@nothex"},
            headers=headers,
        )
        assert malformed.status_code == 400
        assert "malformed image hash" in malformed.json()["detail"]
        guarded = client.delete(f"/api/v1/images/{digest}", headers=headers)
        assert guarded.status_code == 409
        assert made.json()["id"] in guarded.json()["detail"]
        assert (
            client.delete(
                f"/api/v1/images/{'f' * 64}", headers=headers
            ).status_code
            == 404
        )
        gone = client.delete("/api/v1/workspaces/ws-keep", headers=headers)
        assert gone.status_code == 200
        freed = client.delete(f"/api/v1/images/{digest}", headers=headers)
        assert freed.status_code == 200
        assert client.get("/api/v1/images", headers=headers).json() == []


def test_image_json_carries_kernel_facts(tmp_path: Path) -> None:
    archive = tmp_path / "kv.tar"
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        image = json.dumps(
            {
                "schema": 2,
                "name": "kv",
                "version": "1",
                "cmdline": "c",
                "kernel_version": "6.12.107+deb13-amd64",
                "kernel_format": "bzImage",
            }
        ).encode()
        info = tarfile.TarInfo("./disk/image.json")
        info.size = len(image)
        tar.addfile(info, BytesIO(image))
        for member, content in {
            "boot/vmlinuz": b"k",
            "boot/initrd.img": b"i",
            "disk/rootfs.ext4": b"r",
        }.items():
            info = tarfile.TarInfo(f"./{member}")
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    _wrap_layer(archive, layer)
    record = import_archive(archive, tmp_path)
    assert record.kernel_version == "6.12.107+deb13-amd64"
    assert record.kernel_format == "bzImage"


def test_import_archive_retained_wins_race(tmp_path: Path) -> None:
    """A pre-existing retained archive: the copy rename is skipped."""
    archive = tmp_path / "r.tar"
    build_containerdisk(archive, name="rr", version="1")
    first = import_archive(archive, tmp_path)
    # Simulate a concurrent winner: keep the retained archive, drop
    # only the cache, then re-import.
    shutil.rmtree(tmp_path / "images" / first.hash)
    again = import_archive(archive, tmp_path)
    assert again.hash == first.hash
    assert (tmp_path / "images" / f"archive-{first.hash}.tar").is_file()


async def test_concurrent_import_swap_paths(tmp_path, monkeypatch) -> None:
    """Concurrent identical imports overlap at the swap: both hold
    the digest and separate stagings, and whichever renames second
    still lands an identical cache."""

    archive = tmp_path / "s.tar"
    build_containerdisk(archive, name="ss", version="1")

    barrier = threading.Barrier(2, timeout=10)
    real_read_override = imagestore.read_override
    synced = False

    def slow_read_override(cache):
        nonlocal synced
        override = real_read_override(cache)
        if not synced:
            # Both importers have finished their single pass (same
            # digest, separate stagings) and sit at the swap's door:
            # the swap window overlaps by force. One sync — the
            # listing's own read_override calls skip the barrier.
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            synced = True
        return override

    monkeypatch.setattr(
        imagestore.importing, "read_override", slow_read_override
    )

    async def run():
        return await asyncio.to_thread(
            imagestore.import_archive, archive, tmp_path
        )

    first, second = await asyncio.gather(run(), run())
    assert first.hash == second.hash
    assert imagestore.list_images(tmp_path)[0].ref == "ss:1"


def test_malformed_manifest_shapes_are_400s(tmp_path: Path) -> None:
    """Round-2 finding 1: non-dict manifest entries, non-dict image.json."""
    # manifest.json whose first entry is a list, not an object.
    archive = tmp_path / "bad-manifest.tar"
    with tarfile.open(archive, "w") as outer:
        info = tarfile.TarInfo("manifest.json")
        blob = b'[["layer.tar"]]'
        info.size = len(blob)
        outer.addfile(info, BytesIO(blob))
    with pytest.raises(ImageError, match="manifest carries no layers"):
        import_archive(archive, tmp_path)

    # image.json that is valid JSON but not an object.
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as disk:
        image = b"[1, 2]"
        info = tarfile.TarInfo("./disk/image.json")
        info.size = len(image)
        disk.addfile(info, BytesIO(image))
        for member, content in {
            "boot/vmlinuz": b"k",
            "boot/initrd.img": b"i",
            "disk/rootfs.ext4": b"r",
        }.items():
            info = tarfile.TarInfo(f"./{member}")
            info.size = len(content)
            disk.addfile(info, BytesIO(content))
    archive = tmp_path / "bad-image-json.tar"
    _wrap_layer(archive, layer)
    with pytest.raises(ImageError, match="not a JSON object"):
        import_archive(archive, tmp_path)


def test_corrupt_cache_manifest_degrades(tmp_path: Path) -> None:
    """Round-2 finding 2: a corrupt entry is invisible, not a crash."""
    archive = tmp_path / "c.tar"
    build_containerdisk(archive, name="cc", version="1")
    record = import_archive(archive, tmp_path)
    cache = tmp_path / "images" / record.hash
    (cache / "image.json").write_text("[1, 2]")  # valid JSON, wrong shape
    assert list_images(tmp_path) == []
    # warm_import misses and re-import repairs.
    repaired = import_archive(archive, tmp_path)
    assert repaired.hash == record.hash
    assert list_images(tmp_path)[0].ref == "cc:1"


def test_tagged_versions_order_without_type_errors(tmp_path: Path) -> None:
    """Round-2 finding 3's rule under #448's ranking: mixed
    numeric/tagged versions order, never TypeError. The pieces are
    all ints by construction, and a numbered segment outranks its
    absence — 1.0 sorts above 1.rc, so a prerelease tag never
    decides bare-name resolution."""
    first = tmp_path / "v1.tar"
    second = tmp_path / "v2.tar"
    third = tmp_path / "v3.tar"
    build_containerdisk(first, name="vv", version="1.0")
    build_containerdisk(second, name="vv", version="1.rc")
    build_containerdisk(third, name="vv", version="1.pre1")
    import_archive(first, tmp_path)
    import_archive(second, tmp_path)
    import_archive(third, tmp_path)
    newest = resolve("vv", tmp_path)
    assert newest is not None
    # (1, 0) outranks (1,) — the numeric pieces decide, no tags;
    # "rc" stops the walk, "pre1"'s empty digit run contributes
    # nothing without stopping it.
    assert newest.version == "1.0"


def test_sweep_crash_leftovers(tmp_path: Path) -> None:
    """Startup sweep drops interrupted-import debris."""
    root = tmp_path / "images"
    root.mkdir(parents=True)
    (root / ".src-1234-abcd.tar").write_bytes(b"partial")
    (root / ".abc.1234.tmp").mkdir()
    (root / "dd.5678.old").mkdir()
    keep = root / ("a" * 64)
    keep.mkdir()
    (keep / "image.json").write_text("{}")
    sweep_crash_leftovers(tmp_path)
    assert list(root.iterdir()) == [keep]


def test_sweep_drops_ruleset_files_a_killed_daemon_left(
    tmp_path: Path,
) -> None:
    """#641: every ruleset apply removes its own file, so the ones
    that survive to startup are a killed run's debris — the sweep
    drops them from the state directory's root, and an absent
    directory answers nothing."""
    (tmp_path / "nft-ruleset-abcd.nft").write_text("table inet x {}")
    (tmp_path / "nft-ruleset-efgh.nft").write_text("table inet y {}")
    sweep_crash_leftovers(tmp_path)
    assert list(tmp_path.iterdir()) == []
    sweep_crash_leftovers(tmp_path / "absent")  # no error, no debris


def test_foreign_archive_has_no_fabricated_kernel_format(
    tmp_path: Path,
) -> None:
    """kernel_format is a declared fact, not a default."""
    archive = tmp_path / "foreign.tar"
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as disk:
        image = json.dumps(
            {
                "schema": 2,
                "name": "foreign",
                "version": "9",
                "cmdline": "c",
            }
        ).encode()
        info = tarfile.TarInfo("./disk/image.json")
        info.size = len(image)
        disk.addfile(info, BytesIO(image))
        for member, content in {
            "boot/vmlinuz": b"k",
            "boot/initrd.img": b"i",
            "disk/rootfs.ext4": b"r",
        }.items():
            info = tarfile.TarInfo(f"./{member}")
            info.size = len(content)
            disk.addfile(info, BytesIO(content))
    _wrap_layer(archive, layer)
    record = import_archive(archive, tmp_path)
    assert record.kernel_version == ""
    assert record.kernel_format == ""


def test_provisioner_round_trip(tmp_path: Path) -> None:
    """capabilities.provisioner (#41) parses, survives listing, and
    absent stays None."""
    archive = tmp_path / "a.tar"
    build_containerdisk(
        archive,
        schema=False,
        members={
            "boot/vmlinuz": b"kernel-bytes",
            "boot/initrd.img": b"initrd-bytes",
            "disk/rootfs.ext4": b"rootfs-bytes",
            "disk/image.json": json.dumps(
                {
                    "schema": 2,
                    "name": "debian",
                    "version": "13.6",
                    "cmdline": "console=ttyS0 root=/dev/vda ro",
                    "capabilities": {"provisioner": "cloud-init"},
                }
            ).encode(),
        },
    )
    record = import_archive(archive, tmp_path)
    assert record.provisioner == "cloud-init"
    assert list_images(tmp_path)[0].provisioner == "cloud-init"
    plain = tmp_path / "b.tar"
    build_containerdisk(plain, name="plain")
    assert import_archive(plain, tmp_path).provisioner is None


def test_unknown_provisioner_is_a_named_import_error(tmp_path: Path) -> None:
    """A typo'd provisioner fails the import with the value named —
    it is the field create-time payload checks key off."""
    archive = tmp_path / "a.tar"
    build_containerdisk(
        archive,
        schema=False,
        members={
            "boot/vmlinuz": b"kernel-bytes",
            "boot/initrd.img": b"initrd-bytes",
            "disk/rootfs.ext4": b"rootfs-bytes",
            "disk/image.json": json.dumps(
                {
                    "schema": 2,
                    "name": "debian",
                    "version": "13.6",
                    "cmdline": "console=ttyS0 root=/dev/vda ro",
                    "capabilities": {"provisioner": "cloudinit!"},
                }
            ).encode(),
        },
    )
    with pytest.raises(ImageError, match="capabilities.provisioner"):
        import_archive(archive, tmp_path)
    # The refusal lands before anything installs: no cache, no
    # retained archive, only the (swept) private copy's absence.
    assert list((tmp_path / "images").iterdir()) == []


def fake_host(monkeypatch, machine: str) -> None:
    """Pin the host the import checks against (#638): uname's
    machine name, as a struct with the one field the check reads."""
    monkeypatch.setattr(os, "uname", lambda: SimpleNamespace(machine=machine))


def test_foreign_arch_image_is_a_named_import_error(
    tmp_path: Path, monkeypatch
) -> None:
    """A declared arch naming another machine is refused with both
    sides named (#638) — a foreign-arch kernel hangs wordlessly at
    boot, so the mismatch is named where the bytes are still just a
    download, and nothing installs behind the refusal."""
    fake_host(monkeypatch, "x86_64")
    archive = tmp_path / "a.tar"
    build_containerdisk(archive, arch="aarch64")
    with pytest.raises(ImageError) as excinfo:
        import_archive(archive, tmp_path)
    text = str(excinfo.value)
    assert "arch 'aarch64'" in text
    assert "'x86_64'" in text
    assert list((tmp_path / "images").iterdir()) == []


def test_matching_arch_imports_and_the_record_carries_it(
    tmp_path: Path, monkeypatch
) -> None:
    """The declared machine name passes the import on its own host
    and rides the record (#638): the catalog row is the surface the
    listing and the channel manifest read."""
    fake_host(monkeypatch, "aarch64")
    archive = tmp_path / "a.tar"
    build_containerdisk(archive, arch="aarch64")
    record = import_archive(archive, tmp_path)
    assert record.arch == "aarch64"
    listed = list_images(tmp_path)
    assert listed[0].arch == "aarch64"


def test_an_image_without_arch_imports_as_before(
    tmp_path: Path, monkeypatch
) -> None:
    """No declared arch, nothing checked (#638): the field is
    optional, and an image that ships without it imports exactly
    as it did before the check existed, with an empty value on the
    record."""
    fake_host(monkeypatch, "x86_64")
    archive = tmp_path / "a.tar"
    build_containerdisk(archive)
    record = import_archive(archive, tmp_path)
    assert record.arch == ""


def test_non_object_capabilities_is_a_named_import_error(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "a.tar"
    build_containerdisk(
        archive,
        schema=False,
        members={
            "boot/vmlinuz": b"kernel-bytes",
            "boot/initrd.img": b"initrd-bytes",
            "disk/rootfs.ext4": b"rootfs-bytes",
            "disk/image.json": json.dumps(
                {
                    "schema": 2,
                    "name": "debian",
                    "version": "13.6",
                    "cmdline": "console=ttyS0 root=/dev/vda ro",
                    "capabilities": ["cloud-init"],
                }
            ).encode(),
        },
    )
    with pytest.raises(ImageError, match="capabilities must be an object"):
        import_archive(archive, tmp_path)


def test_cached_manifest_with_bad_provisioner_is_invisible(
    tmp_path: Path,
) -> None:
    """A hand-edited cache entry with a bogus provisioner is an
    invisible image, not a daemon crash; re-import repairs it."""
    archive = tmp_path / "a.tar"
    build_containerdisk(archive)
    record = import_archive(archive, tmp_path)
    manifest_path = tmp_path / "images" / record.hash / "image.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["capabilities"] = {"provisioner": "bogus"}
    manifest_path.write_text(json.dumps(manifest))
    assert list_images(tmp_path) == []
    repaired = import_archive(archive, tmp_path)
    assert repaired.provisioner is None


def test_capabilities_without_provisioner_reads_as_none(
    tmp_path: Path,
) -> None:
    """capabilities may exist without a provisioner (future keys):
    the provisioner reads as absent, not as an error."""
    archive = tmp_path / "a.tar"
    build_containerdisk(
        archive,
        schema=False,
        members={
            "boot/vmlinuz": b"kernel-bytes",
            "boot/initrd.img": b"initrd-bytes",
            "disk/rootfs.ext4": b"rootfs-bytes",
            "disk/image.json": json.dumps(
                {
                    "schema": 2,
                    "name": "debian",
                    "version": "13.6",
                    "cmdline": "console=ttyS0 root=/dev/vda ro",
                    "capabilities": {"future-key": True},
                }
            ).encode(),
        },
    )
    assert import_archive(archive, tmp_path).provisioner is None


# --- console identity markers (#63) -----------------------------------


def minimal_manifest() -> dict:
    return {
        "name": "debian",
        "version": "13.6",
        "cmdline": "console=ttyS0 root=/dev/vda rw",
    }


# --- URL fetch (#258) --------------------------------------------------


import httpx  # noqa: E402
from msks.imagestore import fetch_archive, is_url  # noqa: E402


def test_is_url_separates_paths_from_urls() -> None:
    assert is_url("https://example.com/img.tar")
    assert not is_url("/srv/images/img.tar")
    assert not is_url("relative.tar")


def serving(
    body: bytes = b"archive-bytes",
    status: int = 200,
    headers: dict | None = None,
):
    """A transport serving one canned response."""
    return httpx.MockTransport(
        lambda request: httpx.Response(status, content=body, headers=headers)
    )


def redirecting(to: str):
    """A transport that redirects the https request once, then
    serves the redirected request plainly."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "https":
            return httpx.Response(302, headers={"location": to})
        return httpx.Response(200, content=b"payload")

    return httpx.MockTransport(handler)


def test_fetch_archive_downloads_to_staging(tmp_path: Path) -> None:
    staged = fetch_archive(
        "https://images.example.com/ws.tar",
        tmp_path,
        timeout_s=5.0,
        max_bytes=1 << 20,
        transport=serving(b"payload"),
    )
    assert staged.parent == imagestore.images_dir(tmp_path)
    assert staged.name.startswith(".dl-")  # crash-debris, swept at start
    assert staged.read_bytes() == b"payload"


def test_fetch_archive_refuses_non_https(tmp_path: Path) -> None:
    with pytest.raises(ImageError, match="must be https"):
        fetch_archive(
            "http://images.example.com/ws.tar",
            tmp_path,
            timeout_s=5.0,
            max_bytes=1 << 20,
            transport=serving(),
        )


def test_fetch_archive_refuses_redirect_downgrade(tmp_path: Path) -> None:
    """An https source that redirects to plain http is refused by
    name — the redirect must not silently drop the TLS posture."""
    with pytest.raises(ImageError, match="redirected away from https"):
        fetch_archive(
            "https://images.example.com/ws.tar",
            tmp_path,
            timeout_s=5.0,
            max_bytes=1 << 20,
            transport=redirecting("http://mirror.example.com/ws.tar"),
        )


def test_fetch_archive_names_a_bad_status(tmp_path: Path) -> None:
    with pytest.raises(ImageError, match="answered 404"):
        fetch_archive(
            "https://images.example.com/gone.tar",
            tmp_path,
            timeout_s=5.0,
            max_bytes=1 << 20,
            transport=serving(status=404),
        )


def test_fetch_archive_honors_declared_ceiling(tmp_path: Path) -> None:
    """A Content-Length over the ceiling refuses before the body
    is read."""
    with pytest.raises(ImageError, match="declares"):
        fetch_archive(
            "https://images.example.com/big.tar",
            tmp_path,
            timeout_s=5.0,
            max_bytes=8,
            transport=serving(b"x" * 16, headers={"content-length": "16"}),
        )


def test_fetch_archive_enforces_ceiling_while_streaming(
    tmp_path: Path,
) -> None:
    """A server that understates its length is cut off mid-stream;
    the partial file does not survive."""
    lying = httpx.MockTransport(
        lambda request: httpx.Response(
            200, content=b"x" * 64, headers={"content-length": "1"}
        )
    )
    with pytest.raises(ImageError, match="ceiling"):
        fetch_archive(
            "https://images.example.com/big.tar",
            tmp_path,
            timeout_s=5.0,
            max_bytes=8,
            transport=lying,
        )
    assert not list(imagestore.images_dir(tmp_path).glob(".dl-*"))


def test_fetch_archive_refuses_empty_body(tmp_path: Path) -> None:
    with pytest.raises(ImageError, match="empty"):
        fetch_archive(
            "https://images.example.com/void.tar",
            tmp_path,
            timeout_s=5.0,
            max_bytes=1 << 20,
            transport=serving(b""),
        )


def test_fetch_archive_names_transport_failures(tmp_path: Path) -> None:
    def refused(request):
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(ImageError, match="image download failed"):
        fetch_archive(
            "https://images.example.com/ws.tar",
            tmp_path,
            timeout_s=5.0,
            max_bytes=1 << 20,
            transport=httpx.MockTransport(refused),
        )


def test_fetch_archive_names_write_failures(tmp_path: Path) -> None:
    """A staging area that cannot be written fails with the path
    named, not a traceback."""
    import os

    root = imagestore.images_dir(tmp_path)
    root.mkdir(parents=True)
    os.chmod(root, 0o500)
    try:
        with pytest.raises(ImageError, match="cannot write"):
            fetch_archive(
                "https://images.example.com/ws.tar",
                tmp_path,
                timeout_s=5.0,
                max_bytes=1 << 20,
                transport=serving(b"payload"),
            )
    finally:
        os.chmod(root, 0o700)


# --- URL import through the API (#258) ---------------------------------


def test_api_import_from_url_stages_and_unlinks(tmp_path: Path) -> None:
    """A URL source: the daemon stages the download privately,
    imports from the staged copy (the hash keys the fetched bytes),
    and unlinks the staging file."""

    archive = tmp_path / "ws.tar"
    build_containerdisk(archive)
    staged_names: list[str] = []

    def fake_fetch(url, state_dir, *, timeout_s, max_bytes, transport=None):
        dest = (
            imagestore.images_dir(state_dir)
            / f".dl-test-{len(staged_names)}.tar"
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(archive, dest)
        staged_names.append(dest.name)
        return dest

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "api.db", bootstrap_token=TOKEN
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    monkey = pytest.MonkeyPatch()
    monkey.setattr("msks.server.api.images.fetch_archive", fake_fetch)
    try:
        with TestClient(build_api(app)) as client:
            made = client.post(
                "/api/v1/images",
                json={"source": "https://images.example.com/ws.tar"},
                headers=auth(),
            )
            assert made.status_code == 201, made.text
            body = made.json()
            assert body["ref"] == "debian:13.6"
            # The staged copy is gone; the catalog carries the image.
            assert not list(
                imagestore.images_dir(tmp_path / "vms").glob(".dl-*")
            )
            assert resolve(body["hash"], tmp_path / "vms") is not None
    finally:
        monkey.undo()


def test_api_import_from_url_names_fetch_failures(
    tmp_path: Path,
) -> None:
    """A fetch that fails answers 400 with the named cause."""

    def fake_fetch(url, state_dir, *, timeout_s, max_bytes, transport=None):
        raise ImageError("image download answered 404: gone")

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "api.db", bootstrap_token=TOKEN
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    monkey = pytest.MonkeyPatch()
    monkey.setattr("msks.server.api.images.fetch_archive", fake_fetch)
    try:
        with TestClient(build_api(app)) as client:
            made = client.post(
                "/api/v1/images",
                json={"source": "https://images.example.com/gone.tar"},
                headers=auth(),
            )
            assert made.status_code == 400
            assert "answered 404" in made.json()["detail"]
    finally:
        monkey.undo()


def test_stream_to_enforces_the_overall_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drip-feed server cannot outlast the deadline: the transfer
    is cut mid-stream and the partial file removed."""

    class Resp:
        headers: dict = {}

        def iter_bytes(self, n: int):
            yield b"x" * 1024

    import time as time_mod

    ticks = [0.0]
    monkeypatch.setattr(
        time_mod,
        "monotonic",
        lambda: ticks.__setitem__(0, ticks[0] + 1000.0) or ticks[0],
    )
    dest = tmp_path / "dl.tar"
    from msks import imagestore as ist

    with pytest.raises(ImageError, match="deadline"):
        ist.stream_to(Resp(), dest, 1 << 20, 5.0, "https://x/y.tar")
    assert not dest.exists()


def test_download_ceiling_clamps_to_floor_headroom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The URL-import ceiling cannot spend the bytes the storage
    floor protects; an unprobeable disk keeps the setting."""
    from msks.server.api import images as images_mod

    vmm = VmmSettings(state_dir=Path("/tmp/ceiling"), storage_floor_mib=512)
    tight = {"free": 600 * 1024 * 1024, "total": 1 << 40, "used": 0}
    monkeypatch.setattr("msks.server.api.images.state_usage", lambda d: tight)
    assert images_mod.download_ceiling(vmm) == 88 * 1024 * 1024
    monkeypatch.setattr("msks.server.api.images.state_usage", lambda d: None)
    assert images_mod.download_ceiling(vmm) == vmm.image_import_max_mib * (
        1024 * 1024
    )


def test_api_url_import_answers_507_at_the_floor(tmp_path: Path) -> None:
    """A URL import on a disk sitting at the floor answers the named
    507 before any bytes are fetched."""

    from msks import storage

    settings = Settings(
        vmm=VmmSettings(
            state_dir=tmp_path / "vms",
            storage_floor_mib=8192,
        ),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "api.db", bootstrap_token=TOKEN
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()

    def must_not_fetch(*args, **kwargs):
        raise AssertionError("fetched past the floor refusal")

    tight = {"free": 100 << 20, "total": 1 << 40, "used": 0}
    monkey = pytest.MonkeyPatch()
    monkey.setattr("msks.server.api.images.state_usage", lambda d: tight)
    # The refusal names itself through floor_refusal, which probes
    # via storage's own state_usage — patch the defining module too
    # or the fallback string answers instead of the named refusal.
    monkey.setattr(storage, "state_usage", lambda d: tight)
    monkey.setattr("msks.server.api.images.fetch_archive", must_not_fetch)
    try:
        with TestClient(build_api(app)) as client:
            made = client.post(
                "/api/v1/images",
                json={"source": "https://images.example.com/ws.tar"},
                headers=auth(),
            )
            assert made.status_code == 507, made.text
            assert "floor" in made.json()["detail"]
    finally:
        monkey.undo()


async def test_api_concurrent_url_imports_serialize(tmp_path) -> None:
    """The daemon-wide import lock: two concurrent URL imports never
    stage at the same time — the floor clamp one measured while the
    other streams would be a lie."""
    import time as time_mod

    archive = tmp_path / "ws.tar"
    build_containerdisk(archive)
    events: list[tuple[str, str]] = []

    def slow_fetch(url, state_dir, *, timeout_s, max_bytes, transport=None):
        tag = url.rsplit("/", 1)[-1]
        dest = imagestore.images_dir(state_dir) / f".dl-serial-{tag}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(archive, dest)
        events.append(("enter", tag))
        time_mod.sleep(0.25)
        events.append(("exit", tag))
        return dest

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "api.db", bootstrap_token=TOKEN
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    api = build_api(app)
    monkey = pytest.MonkeyPatch()
    monkey.setattr("msks.server.api.images.fetch_archive", slow_fetch)
    try:
        async with api.router.lifespan_context(api):
            async with AsyncClient(
                transport=httpx.ASGITransport(app=api),
                base_url="https://test",
            ) as client:
                posts = [
                    client.post(
                        "/api/v1/images",
                        json={"source": f"https://images.example.com/{n}.tar"},
                        headers={"authorization": f"Bearer {TOKEN}"},
                    )
                    for n in range(2)
                ]
                both = await asyncio.gather(*posts)
            assert [made.status_code for made in both] == [201, 201]
    finally:
        monkey.undo()
    # Strict enter/exit alternation: no overlap between the two.
    kinds = [kind for kind, _ in events]
    assert kinds == ["enter", "exit", "enter", "exit"]
    assert len({tag for _, tag in events}) == 2


# --- Name/version overrides and renames (#340) ------------------------


def test_import_override_registers_the_chosen_pair(tmp_path: Path) -> None:
    """The override changes the registered pair only: the cache's
    image.json carries the manifest verbatim, and the manifest pair
    stays reachable as the origin."""
    archive = tmp_path / "mine.tar"
    build_containerdisk(archive, name="debian", version="13.6")
    record = import_archive(archive, tmp_path, name="mine", version="1.0")
    assert record.ref == "mine:1.0"
    assert (record.origin_name, record.origin_version) == ("debian", "13.6")
    assert record.origin_ref == "debian:13.6"
    # The manifest copy in the cache stays byte-identical in meaning:
    # the archive's own pair, untouched by the override.
    manifest = json.loads(
        (tmp_path / "images" / record.hash / "image.json").read_text()
    )
    assert (manifest["name"], manifest["version"]) == ("debian", "13.6")
    assert [r.ref for r in list_images(tmp_path)] == ["mine:1.0"]
    assert must(resolve("mine:1.0", tmp_path)).hash == record.hash
    assert resolve("debian:13.6", tmp_path) is None


def test_import_override_falls_back_per_key(tmp_path: Path) -> None:
    """A partial override: the given key wins, the other falls back
    to the manifest value."""
    archive = tmp_path / "alias.tar"
    build_containerdisk(archive, name="debian", version="13.6")
    record = import_archive(archive, tmp_path, name="myorg/debian")
    assert record.ref == "myorg/debian:13.6"
    only_version = import_archive(
        _rebuilt(tmp_path, "alpine", "3.22"), tmp_path, version="3"
    )
    assert only_version.ref == "alpine:3"


def _rebuilt(directory: Path, name: str, version: str) -> Path:
    """A second distinct archive under a fresh name."""
    archive = directory / f"{name}-{version}.tar"
    build_containerdisk(archive, name=name, version=version)
    return archive


def test_override_survives_plain_reimport_and_warm_import(
    tmp_path: Path,
) -> None:
    """A plain re-import refreshes the cache without resetting the
    rename the operator made; the warm path serves the renamed
    pair from the cache."""
    archive = tmp_path / "keep.tar"
    build_containerdisk(archive, name="debian", version="13.6")
    renamed = import_archive(archive, tmp_path, name="mine", version="1.0")
    refreshed = import_archive(archive, tmp_path)
    assert refreshed.ref == "mine:1.0"
    assert refreshed.origin_ref == "debian:13.6"
    assert refreshed.imported is not None
    assert renamed.imported is not None
    assert refreshed.imported > renamed.imported
    warm = warm_import(archive, tmp_path)
    assert warm is not None
    assert warm.ref == "mine:1.0"


def test_reimport_with_a_new_override_renames_the_row(
    tmp_path: Path,
) -> None:
    """The same bytes imported again under a new override rename the
    row: identity stays the hash, so the hash forms keep resolving."""
    archive = tmp_path / "twice.tar"
    build_containerdisk(archive, name="debian", version="13.6")
    first = import_archive(archive, tmp_path)
    second = import_archive(archive, tmp_path, name="mine", version="2")
    assert second.hash == first.hash
    assert must(resolve("mine:2", tmp_path)).hash == first.hash
    assert must(resolve(first.hash, tmp_path)).ref == "mine:2"
    assert resolve("debian:13.6", tmp_path) is None


def test_rename_image_in_place(tmp_path: Path) -> None:
    """Rename changes the registered pair and nothing else: the
    hash references keep resolving, the origin pair stays, and the
    cache bytes are untouched (only the override file is added)."""
    archive = tmp_path / "rename.tar"
    build_containerdisk(archive, name="debian", version="13.6")
    record = import_archive(archive, tmp_path)
    renamed = rename_image(record.hash, tmp_path, name="mine", version="1.1")
    assert renamed is not None
    assert renamed.ref == "mine:1.1"
    assert renamed.origin_ref == "debian:13.6"
    assert renamed.hash == record.hash
    assert renamed.imported == record.imported
    assert renamed.kernel == record.kernel
    # The old pair stops resolving; the hash forms still do.
    assert resolve("debian:13.6", tmp_path) is None
    assert must(resolve(f"mine@{record.hash}", tmp_path)).ref == "mine:1.1"
    # A version-only rename keeps the registered name.
    again = rename_image(record.hash, tmp_path, version="1.2")
    assert again is not None
    assert again.ref == "mine:1.2"


def test_rename_collision_is_refused_naming_both_rows(
    tmp_path: Path,
) -> None:
    a = import_archive(_rebuilt(tmp_path, "debian", "13.6"), tmp_path)
    b = import_archive(_rebuilt(tmp_path, "alpine", "3.22"), tmp_path)
    with pytest.raises(ImageCollision) as excinfo:
        rename_image(b.hash, tmp_path, name="debian", version="13.6")
    # The refusal names the holding row by hash — the pair repeats
    # by construction — and by its origin when a rename moved it.
    assert f"debian:13.6 is already held by {a.hash[:12]}" in str(
        excinfo.value
    )
    rename_image(a.hash, tmp_path, name="mine", version="1")
    with pytest.raises(ImageCollision) as renamed_hold:
        rename_image(b.hash, tmp_path, name="mine", version="1")
    assert "renamed from debian:13.6" in str(renamed_hold.value)
    # The row is unchanged after the refusal.
    assert must(resolve(b.hash, tmp_path)).ref == "alpine:3.22"


@pytest.mark.parametrize(
    "field",
    ["name", "version"],
)
@pytest.mark.parametrize(
    "value",
    ["", "   ", " spaced ", "with:colon", "with@at"],
)
def test_override_validation(tmp_path: Path, field: str, value: str) -> None:
    """An override passes the same checks at import and rename:
    non-empty, no surrounding whitespace, and none of the two
    characters the reference forms key on."""
    archive = tmp_path / "check.tar"
    build_containerdisk(archive, name="debian", version="13.6")
    kwargs = {field: value}
    with pytest.raises(ImageError, match=f"image {field} override"):
        import_archive(archive, tmp_path, **kwargs)
    # Nothing was installed: the refused import leaves no row.
    assert list_images(tmp_path) == []


def test_rename_missing_digest_returns_none(tmp_path: Path) -> None:
    assert rename_image("f" * 64, tmp_path, name="mine") is None


def test_carried_forward_override_skips_the_collision_check(
    tmp_path: Path,
) -> None:
    """The refusal holds for overrides and renames; a plain
    re-import carries the row's own registration forward without
    the check — a pair a later plain import duplicated must not
    strand the row from refreshing."""
    archive = tmp_path / "a.tar"
    build_containerdisk(archive, name="debian", version="13.6")
    record = import_archive(archive, tmp_path, name="mine", version="1")
    # A rebuilt archive whose manifest carries the same pair:
    # the long-standing plain-import shape, accepted.
    duplicate = import_archive(_rebuilt(tmp_path, "mine", "1"), tmp_path)
    assert duplicate.hash != record.hash
    assert [r.name for r in list_images(tmp_path)] == ["mine", "mine"]
    # The renamed row still refreshes: no refusal, no reset.
    refreshed = import_archive(archive, tmp_path)
    assert refreshed.ref == "mine:1"
    assert refreshed.origin_ref == "debian:13.6"


async def test_rename_serializes_against_a_reimport(
    tmp_path, monkeypatch
) -> None:
    """The catalog lock (#340 review): a rename arriving while a
    re-import holds the lock waits its turn — without it, the
    rename wrote its override into the cache the import then
    swapped away, a committed rename silently lost."""
    archive = tmp_path / "race.tar"
    build_containerdisk(archive, name="debian", version="13.6")
    state = tmp_path / "vms"

    settings = Settings(
        vmm=VmmSettings(state_dir=state),
        server=ServerSettings(
            db_path=tmp_path / "ws.db",
            bootstrap_token=TOKEN,
            event_poll_s=0.05,
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    api = build_api(app)

    async with api.router.lifespan_context(api):
        async with AsyncClient(
            transport=ASGITransport(app=api), base_url="http://t"
        ) as http:
            imported = await http.post(
                "/api/v1/images",
                json={"source": str(archive)},
                headers=auth(),
            )
            assert imported.status_code == 201, imported.text
            first = imagestore.list_images(state)[0]

            real_stage_member = imagestore.stage_member
            loop = asyncio.get_running_loop()
            rename_future = None

            def racing_stage_member(handle, dest):
                nonlocal rename_future
                # Mid-import, with the catalog lock held: fire the
                # rename and give it time to reach the lock. Under the
                # lock it blocks; without one it would commit into the
                # old cache before the swap destroys it.
                if dest.name == "kernel" and rename_future is None:
                    rename_future = asyncio.run_coroutine_threadsafe(
                        http.patch(
                            f"/api/v1/images/{first.hash}",
                            json={"name": "mine", "version": "1"},
                            headers=auth(),
                        ),
                        loop,
                    )
                    time.sleep(0.2)
                return real_stage_member(handle, dest)

            monkeypatch.setattr(
                imagestore.importing, "stage_member", racing_stage_member
            )

            # The re-import goes through the route, so it holds the
            # catalog lock across its cache swap.
            refreshed = await http.post(
                "/api/v1/images",
                json={"source": str(archive)},
                headers=auth(),
            )
            assert refreshed.status_code == 201, refreshed.text
            assert refreshed.json()["hash"] == first.hash
            assert rename_future is not None  # the racing rename fired
            renamed = await asyncio.wrap_future(rename_future)
            assert renamed.status_code == 200, renamed.text
            assert renamed.json()["ref"] == "mine:1"
    # The committed override survived the import's cache swap.
    assert imagestore.list_images(state)[0].ref == "mine:1"
    assert must(resolve("mine:1", state)).hash == first.hash


def test_rename_pins_a_derived_import_time(tmp_path: Path) -> None:
    """A rename writes inside the cache dir, which moves the
    directory mtime — the fallback import time for entries that
    predate stamps. The rename freezes that derived moment into a
    stamp, so the listed time holds (#340 review)."""
    archive = tmp_path / "stamp.tar"
    build_containerdisk(archive, name="debian", version="13.6")
    record = import_archive(archive, tmp_path)
    cache = tmp_path / "images" / record.hash
    (cache / IMPORTED_STAMP).unlink()
    before = list_images(tmp_path)[0].imported
    assert before is not None and before != record.imported
    time.sleep(0.01)
    renamed = rename_image(record.hash, tmp_path, name="mine")
    assert renamed is not None
    assert (cache / IMPORTED_STAMP).is_file()
    after = list_images(tmp_path)[0]
    assert after.imported == before
    assert after.ref == "mine:13.6"


def test_import_override_collision_is_refused_cleanly(
    tmp_path: Path,
) -> None:
    """An override that would register a pair another row holds
    fails the import with nothing installed for the new bytes."""
    import_archive(_rebuilt(tmp_path, "debian", "13.6"), tmp_path)
    with pytest.raises(ImageCollision, match="debian:13.6"):
        import_archive(
            _rebuilt(tmp_path, "alpine", "3.22"),
            tmp_path,
            name="debian",
            version="13.6",
        )
    assert [r.ref for r in list_images(tmp_path)] == ["debian:13.6"]


@pytest.mark.parametrize(
    "garbage",
    ["{", "[1, 2]", '{"name": 5}', '{"name": " spaced "}'],
)
def test_corrupt_override_degrades_to_the_manifest_pair(
    tmp_path: Path, garbage: str
) -> None:
    """A hand-mangled override file reads as absent — or as its
    valid keys only: the entry keeps the manifest's pair, the same
    degradation a corrupt image.json takes."""
    archive = tmp_path / "degrade.tar"
    build_containerdisk(archive, name="debian", version="13.6")
    record = import_archive(archive, tmp_path, name="mine", version="1.0")
    (tmp_path / "images" / record.hash / "override.json").write_text(garbage)
    degraded = list_images(tmp_path)[0]
    assert degraded.ref == "debian:13.6"
    assert degraded.origin_ref == "debian:13.6"


async def test_image_rename_endpoints(tmp_path) -> None:
    """The override and rename surface over the API: import under a
    chosen pair, rename in place, and the named refusals."""
    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        server=ServerSettings(
            db_path=tmp_path / "ws.db",
            bootstrap_token=TOKEN,
            event_poll_s=0.05,
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    api = build_api(app)

    archive = tmp_path / "in.tar"
    build_containerdisk(archive, name="debian", version="13.6")
    other = tmp_path / "other.tar"
    build_containerdisk(other, name="alpine", version="3.22")

    async with api.router.lifespan_context(api):
        async with AsyncClient(
            transport=ASGITransport(app=api), base_url="http://t"
        ) as http:
            imported = await http.post(
                "/api/v1/images",
                json={"source": str(archive), "name": "mine", "version": "1"},
                headers=auth(),
            )
            assert imported.status_code == 201, imported.text
            body = imported.json()
            assert (body["ref"], body["hash"]) == ("mine:1", body["hash"])

            listed = await http.get("/api/v1/images", headers=auth())
            row = listed.json()[0]
            assert (row["name"], row["version"]) == ("mine", "1")
            assert (row["origin_name"], row["origin_version"]) == (
                "debian",
                "13.6",
            )

            # A workspace boots by the renamed reference.
            made = await http.post(
                "/api/v1/workspaces",
                json={"id": "ws-renamed", "image": "mine:1"},
                headers=auth(),
            )
            assert made.status_code == 201, made.text

            # Rename in place: the answer carries both pairs.
            digest = body["hash"]
            renamed = await http.patch(
                f"/api/v1/images/{digest}",
                json={"version": "2"},
                headers=auth(),
            )
            assert renamed.status_code == 200, renamed.text
            assert renamed.json() == {
                "hash": digest,
                "name": "mine",
                "version": "2",
                "ref": "mine:2",
                "origin": "debian:13.6",
            }
            assert renamed.json()["origin"] == "debian:13.6"

            # Misses, collisions, and bad pairs are named.
            missing = await http.patch(
                f"/api/v1/images/{'f' * 64}",
                json={"name": "x"},
                headers=auth(),
            )
            assert missing.status_code == 404
            assert "no such image" in missing.json()["detail"]

            collision_import = await http.post(
                "/api/v1/images",
                json={"source": str(other), "name": "mine", "version": "2"},
                headers=auth(),
            )
            assert collision_import.status_code == 409
            assert "mine:2" in collision_import.json()["detail"]

            imported_other = await http.post(
                "/api/v1/images", json={"source": str(other)}, headers=auth()
            )
            assert imported_other.status_code == 201
            collision_rename = await http.patch(
                f"/api/v1/images/{imported_other.json()['hash']}",
                json={"name": "mine", "version": "2"},
                headers=auth(),
            )
            assert collision_rename.status_code == 409
            assert collision_rename.json()["detail"].startswith("mine:2")

            bad = await http.patch(
                f"/api/v1/images/{digest}",
                json={"name": "with:colon"},
                headers=auth(),
            )
            assert bad.status_code == 400
            assert "image name override" in bad.json()["detail"]


def test_a_baked_description_flows_through_the_catalog(tmp_path) -> None:
    """#564: the identity the build writes into the layer's
    image.json rides the import into the record, the listing, and
    the cached manifest — and an image without one lists empty,
    never crashing a surface that prints it."""
    baked = tmp_path / "workspace-baked-1.0.tar"
    build_containerdisk(
        baked,
        name="baked",
        version="1.0",
        description="Baked 1.0, kernel 6.12",
    )
    record = import_archive(baked, tmp_path)
    assert record.description == "Baked 1.0, kernel 6.12"
    listed = list_images(tmp_path)
    assert listed[0].description == "Baked 1.0, kernel 6.12"
    # The cached manifest carries it (the listing reloads from it).
    cached = json.loads(
        (tmp_path / "images" / record.hash / "image.json").read_text()
    )
    assert cached["description"] == "Baked 1.0, kernel 6.12"
    plain = tmp_path / "workspace-plain-1.0.tar"
    build_containerdisk(plain, name="plain", version="1.0")
    assert import_archive(plain, tmp_path).description == ""


def test_a_zstd_archive_imports(tmp_path) -> None:
    """The channel's whole fetch story (#564): the published form
    is the zstd-compressed archive, and the import reads it —
    tarfile's transparent detection, pinned so a Python change
    fails here, not a release-day download."""
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        manifest = {
            "schema": 2,
            "name": "zst",
            "version": "1.0",
            "cmdline": "console=ttyS0",
            "description": "Zstd 1.0",
        }
        for name, content in (
            ("./boot/vmlinuz", b"kernel"),
            ("./boot/initrd.img", b"initrd"),
            ("./disk/rootfs.ext4", b"rootfs"),
            ("./disk/image.json", json.dumps(manifest).encode()),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    layer.seek(0)
    archive = tmp_path / "zst.tar.zst"
    with tarfile.open(archive, "w:zst") as outer:
        info = tarfile.TarInfo("layer.tar")
        info.size = layer.getbuffer().nbytes
        outer.addfile(info, layer)
        man = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(man)
        outer.addfile(info, BytesIO(man))
    record = import_archive(archive, tmp_path)
    assert (record.name, record.version, record.description) == (
        "zst",
        "1.0",
        "Zstd 1.0",
    )


@pytest.mark.parametrize("mode", ["w:bz2", "w:xz", "w:gz"])
def test_every_compressed_outer_archive_imports(
    tmp_path: Path, mode: Literal["w:bz2", "w:xz", "w:gz"]
) -> None:
    """#1438: the walk sniffs the outer codec itself and routes it
    to the stdlib's file object — every compression the channel
    could publish imports through the same bounded-read path, and
    the sniff's dispatch (not tarfile's stream detection) is what
    picks the decoder."""
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        manifest = {
            "schema": 2,
            "name": "codec",
            "version": "1.0",
            "cmdline": "console=ttyS0",
        }
        for name, content in (
            ("./boot/vmlinuz", b"kernel"),
            ("./boot/initrd.img", b"initrd"),
            ("./disk/rootfs.ext4", b"rootfs"),
            ("./disk/image.json", json.dumps(manifest).encode()),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    archive = tmp_path / "workspace-codec.tar"
    layer.seek(0)
    with tarfile.open(archive, mode) as outer:
        info = tarfile.TarInfo("layer.tar")
        info.size = layer.getbuffer().nbytes
        outer.addfile(info, layer)
        man = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(man)
        outer.addfile(info, BytesIO(man))
    record = import_archive(archive, tmp_path)
    assert (record.name, record.version) == ("codec", "1.0")
    assert record.kernel.read_bytes() == b"kernel"
    assert record.rootfs.read_bytes() == b"rootfs"


def test_a_gzipped_layer_member_imports(tmp_path: Path) -> None:
    """A docker-save layer blob can carry its own compression: the
    nested walk sniffs and decodes the layer the same way the
    outer archive is decoded (#1438), instead of meeting
    tarfile's stream decoder head-on."""
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        manifest = {
            "schema": 2,
            "name": "gzlayer",
            "version": "1.0",
            "cmdline": "console=ttyS0",
        }
        for name, content in (
            ("./boot/vmlinuz", b"kernel"),
            ("./boot/initrd.img", b"initrd"),
            ("./disk/rootfs.ext4", b"rootfs"),
            ("./disk/image.json", json.dumps(manifest).encode()),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    blob = gzip.compress(layer.getvalue())
    archive = tmp_path / "gz-layer.tar"
    with tarfile.open(archive, "w") as outer:
        info = tarfile.TarInfo("layer.tar")
        info.size = len(blob)
        outer.addfile(info, BytesIO(blob))
        man = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(man)
        outer.addfile(info, BytesIO(man))
    record = import_archive(archive, tmp_path)
    assert (record.name, record.version) == ("gzlayer", "1.0")
    assert record.kernel.read_bytes() == b"kernel"
    assert record.rootfs.read_bytes() == b"rootfs"


def test_a_tailed_zst_archive_imports(tmp_path: Path) -> None:
    """Trailing bytes past a completed zstd frame import (#1438
    review): a frame that declares its content size bounds the
    decode, the codec never reads past the frame, and the tail
    itself still flows through the tee — the digest keys the whole
    file, exactly as the plain form's trailing-bytes test pins."""
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        manifest = {
            "schema": 2,
            "name": "tailed",
            "version": "1.0",
            "cmdline": "console=ttyS0",
        }
        for name, content in (
            ("./boot/vmlinuz", b"kernel"),
            ("./boot/initrd.img", b"initrd"),
            ("./disk/rootfs.ext4", b"rootfs"),
            ("./disk/image.json", json.dumps(manifest).encode()),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    outer = BytesIO()
    layer.seek(0)
    with tarfile.open(fileobj=outer, mode="w") as tar:
        info = tarfile.TarInfo("layer.tar")
        info.size = layer.getbuffer().nbytes
        tar.addfile(info, layer)
        man = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(man)
        tar.addfile(info, BytesIO(man))
    # One-shot compression declares the frame's content size, the
    # form a zstd CLI or the build pipeline writes.
    archive = tmp_path / "workspace-tailed.tar.zst"
    archive.write_bytes(zstd.compress(outer.getvalue()))
    with archive.open("ab") as handle:
        handle.write(b"\0 trailing garbage \0")
    record = import_archive(archive, tmp_path)
    assert (record.name, record.version) == ("tailed", "1.0")
    assert record.hash == imagestore.hash_file(archive)
    retained = tmp_path / "images" / f"archive-{record.hash}.tar"
    assert retained.read_bytes() == archive.read_bytes()


def test_a_tar_split_across_declared_zst_frames_refuses(
    tmp_path: Path,
) -> None:
    """The frame's declared content bounds the decode (#1438
    review): one tar split across two declared frames — a stream
    the codec itself would decode whole — stops at the first
    frame's bound, and the walk refuses the truncated tar it then
    sees. The unsplit forms pin the other side: a complete tar in
    one declared frame imports, tail and all."""
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        for name, content in (
            (
                "./disk/image.json",
                json.dumps(
                    {
                        "schema": 2,
                        "name": "split",
                        "version": "1.0",
                        "cmdline": "console=ttyS0",
                    }
                ).encode(),
            ),
            ("./boot/vmlinuz", b"kernel"),
            ("./boot/initrd.img", b"initrd"),
            ("./disk/rootfs.ext4", b"rootfs"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    outer = BytesIO()
    layer.seek(0)
    with tarfile.open(fileobj=outer, mode="w") as tar:
        info = tarfile.TarInfo("layer.tar")
        info.size = layer.getbuffer().nbytes
        tar.addfile(info, layer)
        man = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(man)
        tar.addfile(info, BytesIO(man))
    whole = outer.getvalue()
    split = len(whole) // 2
    archive = tmp_path / "workspace-split.tar.zst"
    archive.write_bytes(
        zstd.compress(whole[:split]) + zstd.compress(whole[split:])
    )
    with pytest.raises(ImageError, match="not a tar archive"):
        import_archive(archive, tmp_path)
    assert list_images(tmp_path) == []


def test_a_corrupt_bz2_archive_refuses_by_name(tmp_path: Path) -> None:
    """bz2's corruption error arrives as a plain OSError — the
    class a failed disk read raises — so the decode translates it
    (#1438 delta review): the refusal stays named as a broken
    archive, and a disk failure under the same walk keeps its raw
    OSError (the disk-failure test pins that side)."""
    blob = bz2.compress(b"x" * 4096)
    damaged = bytearray(blob)
    damaged[len(damaged) // 2] ^= 0xFF
    damaged[len(damaged) // 2 + 1] ^= 0xFF
    junk = tmp_path / "corrupt.tar.bz2"
    junk.write_bytes(bytes(damaged))
    with pytest.raises(ImageError, match="not a tar archive"):
        import_archive(junk, tmp_path)
    assert list_images(tmp_path) == []


def test_a_corrupt_bz2_layer_refuses_by_name(tmp_path: Path) -> None:
    """The same translation on the nested side (#1438 delta
    review): a corrupt bz2 layer member refuses as a malformed
    container image, not a raw OSError out of the catalog."""
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        for name, content in (
            (
                "./disk/image.json",
                json.dumps(
                    {
                        "schema": 2,
                        "name": "bzlayer",
                        "version": "1.0",
                        "cmdline": "console=ttyS0",
                    }
                ).encode(),
            ),
            ("./boot/vmlinuz", b"kernel"),
            ("./boot/initrd.img", b"initrd"),
            ("./disk/rootfs.ext4", b"rootfs"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    blob = bz2.compress(layer.getvalue())
    damaged = bytearray(blob)
    damaged[len(damaged) // 2] ^= 0xFF
    damaged[len(damaged) // 2 + 1] ^= 0xFF
    archive = tmp_path / "bz2-layer.tar"
    with tarfile.open(archive, "w") as outer:
        info = tarfile.TarInfo("layer.tar")
        info.size = len(damaged)
        outer.addfile(info, BytesIO(bytes(damaged)))
        man = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(man)
        outer.addfile(info, BytesIO(man))
    with pytest.raises(ImageError, match="malformed container image"):
        import_archive(archive, tmp_path)
    assert list_images(tmp_path) == []


def test_an_undeclared_zst_frame_tail_refuses(tmp_path: Path) -> None:
    """A streaming compressor's zstd frame declares no content
    size, so the decode runs unbounded and a trailing-garbage tail
    refuses the import (#1438): the codec's next-frame parse
    raises mid-read and takes the frame's undelivered output with
    it — a named refusal, not a silent truncation."""
    layer = BytesIO()
    with tarfile.open(fileobj=layer, mode="w") as tar:
        for name, content in (
            (
                "./disk/image.json",
                json.dumps(
                    {
                        "schema": 2,
                        "name": "undeclared",
                        "version": "1.0",
                        "cmdline": "console=ttyS0",
                    }
                ).encode(),
            ),
            ("./boot/vmlinuz", b"kernel"),
            ("./boot/initrd.img", b"initrd"),
            ("./disk/rootfs.ext4", b"rootfs"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
    archive = tmp_path / "workspace-undeclared.tar.zst"
    layer.seek(0)
    with tarfile.open(archive, "w:zst") as outer:
        info = tarfile.TarInfo("layer.tar")
        info.size = layer.getbuffer().nbytes
        outer.addfile(info, layer)
        man = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(man)
        outer.addfile(info, BytesIO(man))
    with archive.open("ab") as handle:
        handle.write(b"\0 trailing garbage \0")
    with pytest.raises(ImageError, match="not a tar archive"):
        import_archive(archive, tmp_path)
    assert list_images(tmp_path) == []


def test_a_disk_failure_on_the_walk_surfaces_raw(tmp_path: Path) -> None:
    """A full state disk under the retained copy is not a decode
    failure (#1438 review): the OSError propagates unnamed — the
    callers catch it beside ImageError and report the real cause —
    instead of wearing "not a tar archive", on the plain form and
    through the bz2 decode alike (whose corruption translation
    must not swallow it)."""
    plain = tmp_path / "full-disk.tar"
    build_containerdisk(plain, name="full", version="1")
    compressed = tmp_path / "full-disk.tar.bz2"
    with tarfile.open(compressed, "w:bz2") as dst, tarfile.open(plain) as src:
        for info in src:
            dst.addfile(info, src.extractfile(info))
        # Incompressible padding: the compressed form stays past
        # the sink's ceiling, so the failure lands mid-decode.
        pad = tarfile.TarInfo("padding")
        pad.size = 64 * 1024
        dst.addfile(pad, BytesIO(os.urandom(pad.size)))

    class FullDisk:
        """The retained copy's sink once the state disk fills: the
        first writes land, the one past the ceiling does not — the
        failure reaches the walk mid-decode, not at the sniff."""

        def __init__(self) -> None:
            self.written = 0

        def write(self, chunk: bytes) -> int:
            self.written += len(chunk)
            if self.written > 4096:
                raise OSError(28, "No space left on device")
            return len(chunk)

    staging = tmp_path / "staging"
    staging.mkdir()
    for archive in (plain, compressed):
        with archive.open("rb") as source:
            with pytest.raises(OSError, match="No space left"):
                imagestore.walk_archive(archive, source, FullDisk(), staging)


@pytest.mark.timeout(30)
def test_a_compressible_zst_import_completes_promptly(
    tmp_path: Path,
) -> None:
    """#1438's regression pin: a zero-heavy rootfs makes one zstd
    chunk expand to the whole member, and the import must read the
    expansion in bounded pieces. The walk decoded through
    tarfile's stream decoder, which buffered the whole expansion
    and re-copied the undelivered remainder on every member read —
    a member this size spent the whole ceiling copying — so the
    timeout carries the assertion: the prompt import lands far
    inside it. The outer layout mirrors the published channel
    form (manifest first, layer last)."""

    class Zeros:
        """A read-only stream of zero bytes: compressible member
        content without a resident copy."""

        def __init__(self, size: int) -> None:
            self.remaining = size

        def read(self, size: int = -1) -> bytes:
            if size is None or size < 0:
                size = self.remaining
            size = min(size, self.remaining)
            self.remaining -= size
            return b"\0" * size

    rootfs = 1 << 30
    layer = tmp_path / "layer.tar"
    with tarfile.open(layer, "w") as tar:
        manifest = json.dumps(
            {
                "schema": 2,
                "name": "zeros",
                "version": "1.0",
                "cmdline": "console=ttyS0",
            }
        ).encode()
        for name, content in (
            ("./disk/image.json", manifest),
            ("./boot/vmlinuz", b"kernel"),
            ("./boot/initrd.img", b"initrd"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, BytesIO(content))
        info = tarfile.TarInfo("./disk/rootfs.ext4")
        info.size = rootfs
        tar.addfile(info, Zeros(rootfs))
    archive = tmp_path / "workspace-zeros.tar.zst"
    with layer.open("rb") as blob, tarfile.open(archive, "w:zst") as outer:
        man = json.dumps([{"Layers": ["layer.tar"]}]).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(man)
        outer.addfile(info, BytesIO(man))
        info = tarfile.TarInfo("layer.tar")
        info.size = layer.stat().st_size
        outer.addfile(info, blob)
    record = import_archive(archive, tmp_path)
    assert (record.name, record.version) == ("zeros", "1.0")
    assert record.rootfs.stat().st_size == rootfs
    assert record.hash == imagestore.hash_file(archive)


def test_the_download_trusts_the_system_store_beside_certifi(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#567's intercepted-egress finding: a nested msks downloads
    through its host's egress interceptor, whose CA the guest seed
    stages into the SYSTEM store — ``verify=True`` reads only
    certifi and refuses the re-signed chain. The download's trust
    is the system's default context (the store the seed, and a
    corporate proxy's operator, stage into) with certifi's bundle
    loaded on top; the pin observes both halves without depending
    on any one host's OpenSSL env semantics."""
    import ssl

    real_context = ssl.create_default_context
    built: list = []
    loaded: list = []
    bundle = tmp_path / "bundle.pem"
    bundle.write_bytes(Path(certifi.where()).read_bytes())

    def recording_context(*args, **kwargs):
        context = real_context(*args, **kwargs)
        built.append(context)
        original = context.load_verify_locations

        def recording_load(*args, **kwargs):
            loaded.append((args, kwargs))
            return original(*args, **kwargs)

        context.load_verify_locations = recording_load
        return context

    monkeypatch.setattr(ssl, "create_default_context", recording_context)
    monkeypatch.setattr(certifi, "where", lambda where=None: str(bundle))
    context = imagestore.fetch_verify_context()
    assert built == [context]  # the system's default context, not a bare one
    assert loaded == [((), {"cafile": str(bundle)})]
    # certifi's own first root rides in it (the fallback an empty
    # system store needs).
    raw = bundle.read_bytes()
    first = hashlib.sha256(cert_der_of(raw)).hexdigest()
    assert first in {
        hashlib.sha256(der).hexdigest()
        for der in context.get_ca_certs(binary_form=True)
    }


def cert_der_of(pem_bundle: bytes) -> bytes:
    """The first certificate in a PEM bundle, as DER."""
    import base64
    import re as re_mod

    body = pem_bundle.split(b"-----BEGIN CERTIFICATE-----")[1].split(
        b"-----END CERTIFICATE-----"
    )[0]
    return base64.b64decode(re_mod.sub(rb"\s+", b"", body))
