"""The archive import pipeline (#40, #1360, #1438): turning an
image archive file into a catalog row.

A source — a host path or a fetched URL — flows through one
forward pass: every raw byte feeds the digest, the retained copy,
and the tar walk (#1360). A compressed outer archive decodes
through the stdlib's own codec file objects — bounded reads, one
pass, no seek-and-copy member readers (#1438) — and the walk
stages the layer's boot files into the per-hash cache, which the
row construction and the catalog's file vocabulary
(:mod:`msks.imagestore.catalog`) then index.
"""

import bz2
import contextlib
import gzip
import hashlib
import json
import lzma
import os
import shutil
import ssl
import tarfile
import time
import uuid
from compression import zstd
from datetime import UTC, datetime
from io import BytesIO, RawIOBase
from pathlib import Path
from urllib.parse import urlparse

import certifi
import httpx

from .catalog import (
    IMPORTED_STAMP,
    ImageError,
    ImageRecord,
    images_dir,
    load_record,
    read_override,
    record_from,
    refuse_given,
    stage_override,
    validate_manifest,
    validated_override,
)


def is_url(source: str) -> bool:
    """Whether an import source is a URL rather than a host path
    (#258). A scheme separator is the marker: workspace paths never
    carry one."""
    return "://" in source


def stream_to(
    response, dest: Path, max_bytes: int, timeout_s: float, url: str
) -> int:
    """Write the open response's body to ``dest``, enforcing the
    ceiling and the OVERALL deadline while it streams; returns the
    byte count. A failure at any point removes the partial file —
    the caller never sees a half-written staging name.

    ``timeout_s`` bounds the whole transfer, not each read: a
    server that drips bytes slower than any per-read timeout
    would otherwise hold the worker and staging file forever.
    """
    deadline = time.monotonic() + timeout_s
    try:
        size = 0
        with dest.open("wb") as sink:
            for chunk in response.iter_bytes(1 << 20):
                size += len(chunk)
                guard_ceiling(size, max_bytes, url)
                guard_deadline(deadline, timeout_s, url)
                sink.write(chunk)
        if size == 0:
            raise ImageError(f"image download is empty: {url}")
        return size
    except BaseException:
        with contextlib.suppress(OSError):
            dest.unlink(missing_ok=True)
        raise


def guard_ceiling(size: int, max_bytes: int, url: str) -> None:
    """Refuse a stream that passed the ceiling."""
    if size > max_bytes:
        raise ImageError(
            f"image download passed the {max_bytes}-byte ceiling: {url}"
        )


def guard_deadline(deadline: float, timeout_s: float, url: str) -> None:
    """Refuse a stream that outlasted the overall deadline."""
    if time.monotonic() > deadline:
        raise ImageError(
            f"image download passed the {timeout_s:.0f}s deadline: {url}"
        )


def require_https(url: str) -> None:
    """Refuse a source whose scheme is not https, by name."""
    scheme = urlparse(url).scheme
    if scheme == "https":
        return
    named = scheme or "no scheme"
    raise ImageError(f"image source must be https://, got {named}: {url}")


def check_response(response, url: str, max_bytes: int) -> None:
    """Refuse, by name, a download that is not a plain https 200 —
    a bad status, a redirect chain that left https behind, or a
    declared length over the ceiling (checked before a byte of the
    body is read)."""
    if response.status_code != 200:
        code = response.status_code
        raise ImageError(f"image download answered {code}: {url}")
    if str(response.url).startswith("http://"):
        raise ImageError(f"image download redirected away from https: {url}")
    declared = 0
    with contextlib.suppress(ValueError):
        declared = int(response.headers.get("content-length") or 0)
    if declared > max_bytes:
        raise ImageError(
            f"image download declares {declared} bytes, over the "
            f"{max_bytes}-byte ceiling: {url}"
        )


def fetch_verify_context() -> ssl.SSLContext:
    """The download's trust: the system store with certifi's
    bundle behind it. A nested msks downloads through its host's
    egress interceptor, whose CA the guest seed stages into the
    system store (#424); a corporate proxy stages its own the same
    way — and a container's system store can sit empty, where
    certifi alone still verifies the public roots.
    ``verify=True`` would take only certifi's bundle and refuse
    both."""
    context = ssl.create_default_context()
    with contextlib.suppress(OSError):
        context.load_verify_locations(cafile=certifi.where())
    return context


def fetch_archive(
    url: str,
    state_dir: Path,
    *,
    timeout_s: float,
    max_bytes: int,
    transport=None,
) -> Path:
    """Download an ``https://`` image archive into the catalog's
    staging area (#258).

    Returns the staged copy's path — dot-prefixed, so a crash's
    leftovers are swept at the next startup — for the caller to
    import and unlink. The download verifies TLS against the
    system roots and refuses, by name: non-https schemes (a
    redirect downgrade included), non-200 statuses, empty bodies,
    and bodies over ``max_bytes``.
    """
    require_https(url)
    root = images_dir(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    dest = root / f".dl-{os.getpid()}-{uuid.uuid4().hex[:8]}.tar"
    try:
        with httpx.Client(
            verify=fetch_verify_context(),
            follow_redirects=True,
            timeout=timeout_s,
            transport=transport,
        ) as client:
            with client.stream("GET", url) as response:
                check_response(response, url, max_bytes)
                stream_to(response, dest, max_bytes, timeout_s, url)
        return dest
    except httpx.HTTPError as exc:
        raise ImageError(f"image download failed: {exc}") from exc
    except OSError as exc:
        raise ImageError(f"cannot write {dest}: {exc}") from exc
    finally:
        if not dest.is_file():
            with contextlib.suppress(OSError):
                dest.unlink(missing_ok=True)


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def layer_of(layers) -> str:
    if (
        isinstance(layers, list)
        and layers
        and isinstance(layers[0], dict)
        and layers[0].get("Layers")
    ):
        return layers[0]["Layers"][0]
    raise ImageError("image manifest carries no layers")


class HashingTee(RawIOBase):
    """The import's single read pass over the source (#1360): every
    chunk feeds the digest, lands in the retained copy, and flows on
    to the tar parser — the bytes hashed are the bytes retained and
    unpacked."""

    def __init__(self, source, retained) -> None:
        self.source = source
        self.retained = retained
        self.digest = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        chunk = self.source.read(1 << 20 if size < 0 else size)
        if chunk:
            self.digest.update(chunk)
            self.retained.write(chunk)
        return chunk


#: What a failed decode raises anywhere on the walk: tarfile's
#: stream decoder surfaced codec failures as ReadErrors; the
#: stdlib file objects raise their own, and the walk names the
#: archive (or the layer) either way. A raw ``OSError`` — a full
#: disk under the retained copy, an unreadable source — is not a
#: decode failure and propagates unnamed: every caller catches it
#: beside ImageError already.
DECODE_ERRORS = (
    tarfile.TarError,
    EOFError,
    gzip.BadGzipFile,
    lzma.LZMAError,
    zstd.ZstdError,
)

#: The head the codec sniff reads: enough to carry every
#: compression signature the walk recognizes.
SNIFF_BYTES = 512


#: The compression signatures the sniff recognizes, each codec
#: mapped to its magic prefixes: a prefix names the codec (bz2's
#: carries the first block's magic past the stream magic's level
#: digit), and no match at all means an uncompressed tar.
CODEC_MAGICS = (
    ("gz", (b"\x1f\x8b\x08",)),
    ("bz2", tuple(b"BZh%d1AY&SY" % level for level in range(1, 10))),
    ("xz", (b"\x5d\x00\x00\x80", b"\xfd7zXZ")),
    ("zst", (b"\x28\xb5\x2f\xfd",)),
)


def codec_of(head: bytes) -> str | None:
    """The compression codec a stream's first bytes announce, or
    None when they open an uncompressed tar. The signatures are
    tarfile's own stream detection, kept where the walk can route
    each codec to the stdlib file object that decodes it."""
    for codec, magics in CODEC_MAGICS:
        if head.startswith(magics):
            return codec
    return None


class PrefixedReader(RawIOBase):
    """The sniff's head replayed ahead of the live source: the
    sniff consumes the source's first bytes once, and the reader
    downstream reads those same bytes back through the replay
    before the source continues underneath it."""

    def __init__(self, head: bytes, source) -> None:
        super().__init__()
        self.head = head
        self.source = source

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self.head + self.source.read()
            self.head = b""
            return chunk
        if self.head:
            chunk, self.head = self.head[:size], self.head[size:]
            return chunk
        return self.source.read(size)

    def readinto(self, buffer) -> int:
        """Serve the raw-IO protocol from ``read``: the codec file
        objects hand their pulls to whichever method the reader
        exposes."""
        chunk = self.read(len(buffer))
        buffer[: len(chunk)] = chunk
        return len(chunk)

    def close(self) -> None:
        """The replay owns nothing: closing it leaves the source,
        and the tee under the source, alone."""
        super().close()


#: bz2's decompressor surfaces corrupt input as a plain
#: ``OSError`` — the same class a failed disk read raises — with
#: this stable text; every other ``OSError`` out of the decode
#: stack is a source failure that must propagate unnamed.
BZ2_CORRUPT_DATA = "Invalid data stream"


class Bz2Reader(RawIOBase):
    """A bz2 decode that keeps its corrupt-data refusals named
    (#1438 delta review): the codec's corruption error arrives as
    a bare ``OSError``, so the reader re-raises that one message
    as a tar-level read error — the walk names the archive (or the
    layer) for it the way it does for the other codecs — while a
    disk failure under the source stays a raw ``OSError``."""

    def __init__(self, decoded) -> None:
        super().__init__()
        self.decoded = decoded

    def read(self, size: int = -1) -> bytes:
        try:
            return self.decoded.read(size)
        except OSError as exc:
            if str(exc) != BZ2_CORRUPT_DATA:
                raise
            raise tarfile.ReadError(f"invalid bz2 data: {exc}") from exc

    def readinto(self, buffer) -> int:
        """Serve the raw-IO protocol from ``read``."""
        chunk = self.read(len(buffer))
        buffer[: len(chunk)] = chunk
        return len(chunk)

    def close(self) -> None:
        """Closing the view releases the codec it fronts."""
        super().close()
        self.decoded.close()


def decoded_source(source):
    """A forward-only reader of the source's plain tar bytes (#1438).

    The sniff names the codec wrapping the tar, and the stdlib's
    own file objects decode it — their reads hand the consumer
    bounded chunks straight out of the codec. tarfile's internal
    stream decoder buffered a whole compressible chunk per raw
    read and re-copied the undelivered remainder on every read
    after it: one zstd chunk expanding to hundreds of megabytes
    made each member read copy that much (#1438's crawl). The
    source still flows through the caller's tee — sniffed,
    hashed, retained, decoded, exactly once."""
    head = source.read(SNIFF_BYTES)
    replay = PrefixedReader(head, source)
    codec = codec_of(head)
    if codec == "gz":
        return gzip.GzipFile(fileobj=replay)
    if codec == "bz2":
        return Bz2Reader(bz2.BZ2File(replay))
    if codec == "xz":
        # lzma's stub wants a BinaryIO; at runtime the reader takes
        # any raw reader, the same object the other codecs accept.
        return lzma.LZMAFile(replay)  # ty: ignore[invalid-argument-type]
    if codec == "zst":
        return zstd_source(replay, head)
    return replay


def zstd_source(replay, head: bytes):
    """The zstd decode of one frame, bounded by the frame's own
    declared content (#1438 review): the codec's next-frame parse
    refuses trailing bytes mid-read — losing the frame's
    undelivered output with the error — so a frame that declares
    its content size never feeds the parse, and the walk stops at
    the bound. An archive whose tar ends inside that one frame
    imports with the rest of the file — a later frame, transfer
    garbage — as tail that still flows through the tee and keys
    the identity, the same contract the plain form's trailing
    bytes hold; an archive whose tar spans into a second declared
    frame refuses at the bound instead, and a frame with no
    declared size (a streaming compressor's) decodes unbounded
    and its tail refuses the import."""
    declared = zstd.get_frame_info(head).decompressed_size
    if declared is None:
        return zstd.ZstdFile(replay)
    return BoundedReader(zstd.ZstdFile(replay), declared)


#: The layer members the cache keeps, by the cache file each stages.
#: The manifest leads: a layer missing it is named before a layer
#: missing a boot member.
CACHE_FILES = {
    "disk/image.json": "image.json",
    "boot/vmlinuz": "kernel",
    "boot/initrd.img": "initrd",
    "disk/rootfs.ext4": "rootfs.ext4",
}

#: A member this size, met before the manifest names the layer, is
#: read as the layer itself; smaller pre-manifest members buffer in
#: memory, and an import never holds a real layer's 2 GB in RAM
#: (per member, no total bound — the import path is authenticated).
LAYER_PRESUME_BYTES = 64 * 1024 * 1024

#: The stream block size (the default 10 KiB costs a per-call hash
#: and write overhead on a 2.26 GB archive).
STREAM_CHUNK = 1 << 20


def stage_member(handle, dest: Path) -> None:
    """Stream one layer member into the staging cache."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as out:
        shutil.copyfileobj(handle, out)


class BoundedReader(RawIOBase):
    """A forward-only, size-clamped view of one member's data under
    a stream-tar cursor (#1438): handed to the nested layer walk in
    place of tarfile's seek-based member reader, which re-seeked
    the outer stream and copied through its own buffers on every
    read. The stream sits at the member's start when the reader is
    made; whatever the walk leaves unread, the outer archive's next
    skip consumes forward. The view serves the member's stored
    bytes — a GNU-sparse layer (stored length under the declared
    size) is outside the containerDisk contract."""

    def __init__(self, stream, size: int) -> None:
        super().__init__()
        self.stream = stream
        self.remaining = size

    def read(self, size: int = -1) -> bytes:
        if self.remaining <= 0:
            return b""
        if size is None or size < 0:
            size = self.remaining
        size = min(size, self.remaining)
        chunk = self.stream.read(size)
        self.remaining -= len(chunk)
        return chunk

    def readinto(self, buffer) -> int:
        """Serve the raw-IO protocol from ``read``: the codec file
        objects hand their pulls to whichever method the reader
        exposes."""
        chunk = self.read(len(buffer))
        buffer[: len(chunk)] = chunk
        return len(chunk)


def capture_layer(fileobj, staging: Path) -> dict:
    """Stream the containerDisk layer as it passes, staging every
    member the cache keeps, then check the set that arrived. The
    layer decodes through the same sniffed reader the outer archive
    uses, so a compressed layer never meets tarfile's stream
    decoder either."""
    seen = set()
    decoded = decoded_source(fileobj)
    try:
        with tarfile.open(
            fileobj=decoded, mode="r|", bufsize=STREAM_CHUNK
        ) as layer:
            for info in layer:
                if not info.isreg():
                    continue
                name = info.name.removeprefix("./")
                if name not in CACHE_FILES:
                    continue
                stage_member(
                    layer.extractfile(info), staging / CACHE_FILES[name]
                )
                seen.add(name)
    except DECODE_ERRORS as exc:
        raise ImageError(f"malformed container image: {exc}") from exc
    finally:
        decoded.close()
    return require_layer(staging, seen)


def require_layer(staging: Path, seen: set) -> dict:
    """Every member the cache keeps arrived; image.json validates."""
    for member_name in CACHE_FILES:
        if member_name in seen:
            continue
        if member_name == "disk/image.json":
            raise ImageError(
                "no disk/image.json in the layer: not a containerDisk"
            )
        raise ImageError(f"containerDisk member missing: {member_name}")
    return validate_manifest((staging / "image.json").read_bytes())


def walk_archive(path, source, retained, staging) -> tuple[str, dict]:
    """One streaming pass over the archive (#1360): hash the bytes,
    tee them into the retained copy, and pull the boot files out of
    the layer. The source decodes outside tarfile (#1438): the
    sniffed codec file object feeds the tar stream bounded reads."""
    tee = HashingTee(source, retained)
    layer_name = None
    captured = None
    manifest: dict = {}
    buffered: dict[str, bytes] = {}
    unusable = set()

    def note(archive, info) -> None:
        """Route one member by what is known yet."""
        if not info.isreg():
            unusable.add(info.name)
            return
        if info.name == "manifest.json":
            note_manifest(archive, info)
        else:
            read_or_buffer(archive, info)

    def note_manifest(archive, info) -> None:
        nonlocal layer_name, captured, manifest
        try:
            layer_name = layer_of(json.loads(archive.extractfile(info).read()))
        except json.JSONDecodeError as exc:
            raise ImageError(f"malformed container image: {exc}") from exc
        if layer_name in buffered and captured != layer_name:
            manifest = capture_layer(
                BytesIO(buffered.pop(layer_name)), staging
            )
            captured = layer_name

    def read_or_buffer(archive, info) -> None:
        """The named member is the layer; unnamed ones buffer or presume."""
        nonlocal captured, manifest
        if layer_name is not None and info.name != layer_name:
            return
        if info.name == layer_name:
            captured = info.name
            manifest = capture_layer(
                BoundedReader(archive.fileobj, info.size), staging
            )
        elif info.size <= LAYER_PRESUME_BYTES:
            buffered[info.name] = archive.extractfile(info).read()
        else:
            with contextlib.suppress(ImageError):
                manifest = capture_layer(
                    BoundedReader(archive.fileobj, info.size), staging
                )
                captured = info.name

    def finish() -> None:
        if layer_name is None:
            raise ImageError("no manifest.json: not a container image")
        if captured == layer_name:
            return
        if layer_name in unusable:
            raise ImageError("layer member missing from archive")
        raise ImageError(f"malformed container image: {layer_name!r}")

    try:
        decoded = decoded_source(tee)
        try:
            archive = tarfile.open(
                fileobj=decoded, mode="r|", bufsize=STREAM_CHUNK
            )
            for info in archive:
                note(archive, info)
        finally:
            decoded.close()
    except DECODE_ERRORS as exc:
        raise ImageError(f"not a tar archive: {path} ({exc})") from exc
    # Bytes past the end marker still key the identity: drain them
    while tee.read(1 << 20):
        pass
    finish()
    return tee.digest.hexdigest(), manifest


def import_archive(
    path: Path,
    state_dir: Path,
    *,
    name: str | None = None,
    version: str | None = None,
) -> ImageRecord:
    """Register one archive: one pass hashes it, retains it, and
    unpacks the boot files; the swap indexes them.

    Idempotent in identity; re-importing the same archive refreshes
    the cache in place and returns the existing identity. The pass
    reads the source once, feeding the digest, the retained copy, and
    the boot-file extraction from one stream (#1360: the old
    copy-then-hash-then-extract walked the archive four-plus times),
    under a per-attempt staging name (concurrent imports cannot
    collide), and the swap into place is rename-aside (an interrupted
    re-import can never destroy the previously-good cache).

    A ``name``/``version`` override (#340) registers the archive
    under an operator-chosen pair; the manifest's own pair stays
    recorded as the origin, and the pair another row already holds
    is refused. A plain re-import carries the row's current
    override forward without that check — refreshing an unchanged
    archive must neither reset a rename the operator made nor
    strand the row behind a pair a later import duplicated.
    """
    if not path.is_file():
        raise ImageError(f"no such image archive: {path}")
    root = images_dir(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    attempt = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    source_copy = root / f".src-{attempt}.tar"
    staging = root / f".{attempt}.tmp"
    given = validated_override(name, version)
    try:
        staging.mkdir(parents=True)
        with path.open("rb") as source, source_copy.open("wb") as retained:
            digest, manifest = walk_archive(path, source, retained, staging)
        now = datetime.now(UTC)
        cache = root / digest
        register = given if given is not None else read_override(cache)
        refuse_given(given, manifest, digest, state_dir)
        stage_override(staging, register, manifest)
        (staging / IMPORTED_STAMP).write_text(now.isoformat() + "\n")
        # Concurrent imports of the same archive race here; the
        # boot files are identical (same digest), the override
        # file is last-writer-wins — a race the API's catalog
        # lock keeps off the daemon's paths.
        aside = root / f".{digest}.{attempt}.old"
        try:
            cache.rename(aside)
        except FileNotFoundError:
            pass  # a concurrent import already swapped it away
        try:
            staging.rename(cache)
        except OSError:  # pragma: no cover
            # A concurrent identical import won the swap; discard
            # our duplicate. Only reachable when one importer's
            # renames straddle another's; the concurrent-swap test
            # overlaps the window without pinning the loser.
            shutil.rmtree(staging, ignore_errors=True)  # pragma: no cover
        shutil.rmtree(aside, ignore_errors=True)
        # The pass's retained copy IS the archived image; POSIX
        # rename replaces a concurrent winner's identical file
        # atomically.
        source_copy.rename(root / f"archive-{digest}.tar")
        return record_from(cache, digest, manifest, imported=now)
    finally:
        # The private copy is either renamed into place or discarded,
        # and a failed import's partial staging goes with it: named
        # refusals land with nothing installed. On success the
        # staging directory is already the cache.
        shutil.rmtree(staging, ignore_errors=True)
        with contextlib.suppress(FileNotFoundError):
            source_copy.unlink()


def warm_import(path: Path, state_dir: Path) -> ImageRecord | None:
    """The already-imported record when the archive is unchanged.

    A cheap (hash-only) fast path for repeated daemon starts: one
    pass over the ~1.5G archive replaces a multi-second re-extract
    of the boot-file cache.
    """
    if not path.is_file():
        return None
    digest = hash_file(path)
    record = load_record(images_dir(state_dir) / digest)
    if record is not None and record.hash == digest:
        return record
    return None
