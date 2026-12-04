"""The workspace image catalog (#40).

Images are container-image tars (`podman load` compatible) in
the containerDisk convention: one layer
whose root carries ``boot/vmlinuz``, ``boot/initrd.img``,
``disk/rootfs.ext4``, and ``disk/image.json`` (schema 2). The store
lives under ``<state_dir>/images``:

- ``<sha256>/`` — the per-hash boot-file cache: the unpacked kernel,
  initrd, rootfs, the image manifest, and an ``imported`` stamp
  (when the archive last came in, #186). Workspace launches read
  only these; nothing unpacks on the launch path.
- ``archive-<sha256>.tar`` — the imported archive itself (the
  artifact users copy around and export).
- ``default`` — a one-line file naming the default image's hash.

The catalog is the filesystem: directories are self-describing
(``image.json`` inside), hash-keyed, and crash-safe — an interrupted
import leaves a cache dir without a complete file set, which
``list_images`` ignores until the import re-runs.
"""

import contextlib
import hashlib
import json
import os
import shutil
import ssl
import tarfile
import time
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from io import BytesIO, RawIOBase
from pathlib import Path
from urllib.parse import urlparse

import certifi
import httpx

from .spec.images import is_hash_shape, newest_rank

#: The cache file that carries an entry's import time (#186): one
#: ISO-8601 line, rewritten by every import (a re-import refreshes
#: the stamp along with the cache it swaps in).
IMPORTED_STAMP = "imported"

#: The cache file that carries a name/version override (#340): one
#: JSON object with the registered ``name``/``version`` pair. Absent
#: — the manifest's own pair is the registered one. The manifest
#: pair stays recorded in ``image.json`` as the row's origin.
OVERRIDE_FILE = "override.json"

#: The override's two keys, in record order.
KEYS = ("name", "version")

#: The floor of import-time ordering: entries whose time is
#: unreadable sort deterministically — first, before every
#: stamped entry.
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class ImageError(Exception):
    """A catalog operation failed; the message is operator-readable."""


class ImageCollision(ImageError):
    """A name:version another catalog row already holds (#340) —
    the registered references must stay unambiguous."""


@dataclass(frozen=True)
class ImageRecord:
    """One catalog entry; every path is absolute and launch-ready."""

    hash: str
    name: str
    version: str
    #: The pair the archive's own manifest carries (#340) — set at
    #: import, never changed by an override or a rename. For an
    #: unrenamed row it equals ``name``/``version``.
    origin_name: str
    origin_version: str
    cmdline: str
    kernel_version: str
    kernel_format: str
    kernel: Path
    initrd: Path
    rootfs: Path
    #: When the entry last came in (#186): the stamp the import
    #: writes, or the cache's filesystem time for entries that
    #: predate stamps. Sorts same-reference entries oldest-first.
    imported: datetime | None = None
    # The image's declared first-boot provisioner (#41): None (the
    # field is absent) or one of PROVISIONERS.
    provisioner: str | None = None
    #: The human identity the build baked (#564): one line naming
    #: what the image is. Empty for an image whose manifest carries
    #: none (a foreign import) — every surface prints a dash for
    #: it, never the empty string.
    description: str = ""
    #: The machine name the build declares (#638): a uname
    #: ``machine`` value (``x86_64``, ``aarch64``). Empty for an
    #: image whose manifest declares nothing — the import checks
    #: a present value against this host and refuses the mismatch,
    #: and an empty one imports exactly as before.
    arch: str = ""

    @property
    def ref(self) -> str:
        return f"{self.name}:{self.version}"

    @property
    def origin_ref(self) -> str:
        """The archive's own ``name:version`` (#340)."""
        return f"{self.origin_name}:{self.origin_version}"


def images_dir(state_dir: Path) -> Path:
    return state_dir / "images"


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


def first_layer_name(blob: bytes | None) -> str:
    """The first layer path from the manifest.json member's bytes;
    None when the archive held no regular manifest.json."""
    if blob is None:
        raise ImageError("no manifest.json: not a container image")
    try:
        layers = json.loads(blob)
    except json.JSONDecodeError as exc:
        raise ImageError(f"malformed container image: {exc}") from exc
    return layer_of(layers)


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
    """The import's single read pass over the source (#1360):
    every chunk feeds the digest, lands in the retained copy, and
    flows on to the tar parser, so the bytes hashed are the bytes
    retained and unpacked — no window remains for the source to
    change between hashing and unpacking. Reads stay chunked, so a
    huge archive never loads into memory."""

    def __init__(self, source, retained) -> None:
        self.source = source
        self.retained = retained
        self.digest = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        chunk = self.source.read(size if size > 0 else 1 << 20)
        if chunk:
            self.digest.update(chunk)
            self.retained.write(chunk)
        return chunk


#: The layer members the cache keeps, by the cache file each stages
#: as. The manifest leads the order: a layer missing it is named
#: before a layer missing a boot member.
CACHE_FILES = {
    "disk/image.json": "image.json",
    "boot/vmlinuz": "kernel",
    "boot/initrd.img": "initrd",
    "disk/rootfs.ext4": "rootfs.ext4",
}

#: A member this size is read as the layer itself while it streams
#: by (docker-style bookkeeping members are kilobytes); smaller
#: members buffer in memory, so the layer-first shapes keep a small
#: layer whole and an import never holds a real layer's 2 GB in RAM.
#: Per-member with no total bound: the import path is authenticated,
#: and manifest.json is read whole already.
LAYER_PRESUME_BYTES = 64 * 1024 * 1024

#: The stream block size (the default 10 KiB costs a per-call hash
#: and write overhead on a 2.26 GB archive).
STREAM_CHUNK = 1 << 20


def stage_member(handle, dest: Path) -> None:
    """Stream one layer member into the staging cache."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as out:
        shutil.copyfileobj(handle, out)


def capture_layer(fileobj, staging: Path) -> dict:
    """Stream the containerDisk layer as it passes, staging every
    member the cache keeps in the layer's own order (a stream
    cannot seek), then check the set that arrived."""
    seen = set()
    try:
        layer = tarfile.open(fileobj=fileobj, mode="r|*", bufsize=STREAM_CHUNK)
        for info in layer:
            if not info.isreg():
                continue
            name = info.name.removeprefix("./")
            if name not in CACHE_FILES:
                continue
            stage_member(layer.extractfile(info), staging / CACHE_FILES[name])
            seen.add(name)
    except tarfile.TarError as exc:
        raise ImageError(f"malformed container image: {exc}") from exc
    return require_layer(staging, seen)


def require_layer(staging: Path, seen: set) -> dict:
    """The layer's end checks: every member the cache keeps arrived,
    and the staged image.json validates."""
    for member_name in CACHE_FILES:
        if member_name in seen:
            continue
        if member_name == "disk/image.json":
            raise ImageError(
                "no disk/image.json in the layer: not a containerDisk"
            )
        raise ImageError(f"containerDisk member missing: {member_name}")
    return validate_manifest((staging / "image.json").read_bytes())


def walk_archive(
    path: Path, source, retained, staging: Path
) -> tuple[str, dict]:
    """One streaming pass over the archive (#1360): hash the bytes,
    tee them into the retained copy, and pull the boot files out of
    the layer. Returns (digest, manifest). Small members buffer
    (manifest.json and its bookkeeping are kilobytes); a member past
    the presume bound is read as the layer itself, and the manifest,
    parsed once the pass ends, must name the layer that won."""
    tee = HashingTee(source, retained)
    captured = None
    manifest = None
    buffered: dict[str, bytes] = {}
    seen = set()

    def note(archive, info) -> None:
        """One streamed member: a directory skips, a member past the
        presume bound is read as the layer, the rest buffer."""
        nonlocal captured, manifest
        seen.add(info.name)
        if not info.isreg():
            return
        if info.size > LAYER_PRESUME_BYTES:
            captured = info.name
            manifest = capture_layer(archive.extractfile(info), staging)
        else:
            buffered[info.name] = archive.extractfile(info).read()

    def finish() -> None:
        """The pass is over: the buffered manifest names the layer;
        read it back when it buffered, else name the miss."""
        nonlocal captured, manifest
        layer_name = first_layer_name(buffered.pop("manifest.json", None))
        if captured != layer_name and layer_name in buffered:
            manifest = capture_layer(
                BytesIO(buffered.pop(layer_name)), staging
            )
            captured = layer_name
        if captured != layer_name:
            if layer_name in seen:
                raise ImageError("layer member missing from archive")
            raise ImageError(f"malformed container image: {layer_name!r}")

    try:
        archive = tarfile.open(fileobj=tee, mode="r|*", bufsize=STREAM_CHUNK)
        for info in archive:
            note(archive, info)
    except tarfile.TarError as exc:
        raise ImageError(f"not a tar archive: {path} ({exc})") from exc
    finish()
    return tee.digest.hexdigest(), manifest


def validate_manifest(raw: bytes) -> dict:
    try:
        manifest = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ImageError(f"image.json is not JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ImageError("image.json is not a JSON object")
    if manifest.get("schema") != 2:
        raise ImageError(
            f"image.json schema {manifest.get('schema')!r}, expected 2"
        )
    require_fields(manifest)
    # Before any staging/renaming: a bad provisioner must fail the
    # import with nothing installed, not leave an invisible cache
    # behind the 400.
    provisioner_of(manifest)
    check_arch(manifest)
    return manifest


def require_fields(raw: dict) -> None:
    """Raise unless every schema-2 field is present."""
    missing = [
        field for field in ("name", "version", "cmdline") if field not in raw
    ]
    if missing:
        raise ImageError(f"image.json missing {missing[0]!r}")


#: The provisioners an image may declare (#41): which consumer eats
#: the workspace's cidata seed disk. cloud-init is the one consumer
#: the contract supports; the shipped image and any distro cloud
#: image ship it, so a #! script and a cloud-config document both
#: run.
PROVISIONERS = ("cloud-init",)


def provisioner_of(manifest: dict) -> str | None:
    """The declared provisioner from ``capabilities`` (None when
    absent). A present-but-unknown value is a named import error —
    create-time payload checks key off this field."""
    capabilities = manifest.get("capabilities")
    if capabilities is None:
        return None
    if not isinstance(capabilities, dict):
        raise ImageError("image.json capabilities must be an object")
    provisioner = capabilities.get("provisioner")
    if provisioner is None:
        return None
    if provisioner not in PROVISIONERS:
        raise ImageError(
            f"image.json capabilities.provisioner {provisioner!r} is unknown; "
            f"expected one of {PROVISIONERS}"
        )
    return provisioner


def check_arch(manifest: dict) -> None:
    """The declared architecture against this host's (#638).

    A present ``arch`` naming another machine is a named import
    refusal — a foreign-arch kernel hangs wordlessly at boot, so
    the mismatch is named here, where the bytes are still just a
    download. An image without the field declares nothing and
    checks nothing: it imports exactly as before.
    """
    arch = manifest.get("arch")
    if not arch:
        return
    host = os.uname().machine
    if arch != host:
        raise ImageError(
            f"image.json arch {arch!r} does not match this host "
            f"({host!r}): the image declares another architecture, "
            "and its kernel would hang wordlessly at boot here"
        )


def checked_pair(key: str, value: str) -> str:
    """One override value, checked (#340): a non-empty string the
    reference forms can still parse — no ``:`` or ``@`` (both forms
    key on them), no surrounding whitespace."""
    shape_error(key, value)
    delimiter_error(key, value)
    return value


def shape_error(key: str, value: str) -> None:
    """Refuse a value that is not a plain, trimmed, non-empty
    string."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise ImageError(
            f"image {key} override must be a non-empty string with no "
            f"surrounding whitespace, got {value!r}"
        )


def delimiter_error(key: str, value: str) -> None:
    """Refuse a value the reference forms cannot carry: ``:`` and
    ``@`` key the name:version and name@hash forms."""
    if ":" in value or "@" in value:
        raise ImageError(
            f"image {key} override must not contain ':' or '@' — the "
            f"reference forms key on them, got {value!r}"
        )


def validated_override(name: str | None, version: str | None) -> dict | None:
    """The checked override a caller passed (#340): only the given
    keys, each through :func:`checked_pair`. Neither key given — no
    override at all."""
    override: dict = {}
    for key, value in (("name", name), ("version", version)):
        if value is not None:
            override[key] = checked_pair(key, value)
    return override or None


def override_keys(raw: dict) -> dict:
    """The raw override's keys that pass the checks (#340); a key
    that fails is skipped, and the entry keeps the manifest's
    value for it."""
    override: dict = {}
    for key in KEYS:
        with contextlib.suppress(ImageError):
            override[key] = checked_pair(key, raw.get(key))
    return override


def read_override(cache: Path) -> dict | None:
    """The cache's override (#340), or None when it carries none.

    A key that fails :func:`checked_pair` reads as absent — the
    entry keeps the manifest's value for that key, the same
    degradation a corrupt ``image.json`` takes."""
    try:
        raw = json.loads((cache / OVERRIDE_FILE).read_text())
    except OSError, json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    return override_keys(raw) or None


def write_override(cache: Path, override: dict) -> None:
    """Install the override atomically: a dot-prefixed ``.tmp``
    staging name renames onto the override file, so a crash
    mid-write leaves an inert dot-file inside the cache dir —
    never a visible catalog artifact."""
    staging = cache / (
        f".{OVERRIDE_FILE}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp"
    )
    staging.write_text(json.dumps(override))
    staging.rename(cache / OVERRIDE_FILE)


def stage_override(
    staging: Path,
    override: dict | None,
    manifest: dict,
) -> None:
    """Stage the override the new cache carries (#340): the
    composed pair over the manifest. A None override stages
    nothing — the manifest's pair is the registered one."""
    if override is None:
        return
    pair = registered_pair(override, manifest)
    (staging / OVERRIDE_FILE).write_text(json.dumps(dict(zip(KEYS, pair))))


def pin_imported_stamp(cache: Path, imported: datetime | None) -> None:
    """Freeze a derived import time into a stamp (#340 review): a
    rename writes inside the cache dir, which moves the directory
    mtime — the fallback import time for entries that predate
    stamps. Writing the currently-derived moment as the stamp
    keeps the listed time stable across the rename."""
    if imported is None or (cache / IMPORTED_STAMP).is_file():
        return
    (cache / IMPORTED_STAMP).write_text(imported.isoformat() + "\n")


def registered_pair(override: dict | None, manifest: dict) -> tuple[str, str]:
    """The pair a row registers under (#340): the override's keys
    over the manifest's values, so a partial override (one key
    given) falls back per key."""
    override = override or {}
    return (
        override.get("name", manifest["name"]),
        override.get("version", str(manifest["version"])),
    )


def refuse_collision(
    pair: tuple[str, str], own_digest: str, state_dir: Path
) -> None:
    """Refuse a pair another catalog row already holds (#340):
    ``name:version`` references must name one row. The holder is
    named by hash (the pair repeats by construction) and by its
    origin pair when a rename moved it there."""
    name, version = pair
    for image in list_images(state_dir):
        if image.hash == own_digest:
            continue
        if (image.name, image.version) == (name, version):
            holder = image.hash[:12]
            if (image.name, image.version) != (
                image.origin_name,
                image.origin_version,
            ):
                holder += f" (renamed from {image.origin_ref})"
            raise ImageCollision(
                f"{name}:{version} is already held by {holder}"
            )


def refuse_given(
    given: dict | None, manifest: dict, digest: str, state_dir: Path
) -> None:
    """Refuse a caller-passed override whose composed pair another
    row holds (#340); a carried-forward registration passes — the
    row already owns the pair legitimately."""
    if given is not None:
        refuse_collision(registered_pair(given, manifest), digest, state_dir)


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
            # our duplicate. Only reachable under a tight race —
            # test_concurrent_import_swap_paths walks it.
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


def record_from(
    cache: Path,
    digest: str,
    manifest: dict,
    imported: datetime | None = None,
) -> ImageRecord:
    name, version = registered_pair(read_override(cache), manifest)
    return ImageRecord(
        hash=digest,
        name=name,
        version=version,
        origin_name=manifest["name"],
        origin_version=str(manifest["version"]),
        cmdline=manifest["cmdline"],
        kernel_version=str(manifest.get("kernel_version", "")),
        kernel_format=str(manifest.get("kernel_format", "")),
        kernel=cache / "kernel",
        initrd=cache / "initrd",
        rootfs=cache / "rootfs.ext4",
        provisioner=provisioner_of(manifest),
        description=str(manifest.get("description", "")),
        arch=str(manifest.get("arch", "")),
        imported=imported,
    )


def imported_at(cache: Path) -> datetime | None:
    """When the cache last came in (#186): the stamp the import
    writes, or the directory's own modification time for entries
    that predate stamps (a re-import swaps in a fresh directory,
    so its mtime is the import time). A stamp without an offset is
    read as UTC — a hand-written naive stamp must not crash the
    listing's aware ordering."""
    with contextlib.suppress(OSError, ValueError):
        parsed = datetime.fromisoformat(
            (cache / IMPORTED_STAMP).read_text().strip()
        )
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed
    with contextlib.suppress(OSError):
        return datetime.fromtimestamp(cache.stat().st_mtime, tz=UTC)
    # A cache removed between the manifest read and the stat —
    # a rename race the suite cannot arrange.
    return None  # pragma: no cover


def load_record(cache: Path) -> ImageRecord | None:
    manifest_path = cache / "image.json"
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text())
        record = record_from(
            cache, cache.name, manifest, imported=imported_at(cache)
        )
    except json.JSONDecodeError, TypeError, KeyError, ValueError, ImageError:
        # A corrupt entry is an invisible image, not a daemon crash;
        # re-importing the archive repairs it.
        return None
    for member in ("kernel", "initrd", "rootfs.ext4"):
        if not (cache / member).is_file():
            return None
    return record


def sweep_ruleset_files(state_dir: Path) -> None:
    """Drop egress ruleset files a killed daemon left behind
    (#641): every apply removes its own file when its invocation
    ends, so any that survive to startup belong to a run that
    died mid-flight."""
    for entry in state_dir.glob("nft-ruleset-*"):
        entry.unlink(missing_ok=True)


def sweep_crash_leftovers(state_dir: Path) -> None:
    """Drop temporary files an interrupted run left behind.

    Runs at daemon startup, before any import or egress apply can
    be in flight, so no live staging is ever removed: import
    debris in the images tree, and ruleset applies in the state
    directory's root a killed daemon never removed (#641).
    """
    sweep_ruleset_files(state_dir)
    root = images_dir(state_dir)
    if not root.is_dir():
        return

    def is_debris(name: str) -> bool:
        # Staging copies (.src-<pid>-<uuid>.tar), swap temporaries
        # (.*.tmp), and rename-aside caches (.*.old).
        return name.startswith(".") or name.endswith((".tmp", ".old"))

    for entry in root.iterdir():
        if not is_debris(entry.name):
            continue
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)


def cache_entries(root: Path) -> list[Path]:
    """Hash-keyed directories only (staging dirs are dot-prefixed)."""
    if not root.is_dir():
        return []
    return [
        entry
        for entry in root.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    ]


def list_images(state_dir: Path) -> list[ImageRecord]:
    """Every complete cache entry, sorted by reference — then by
    import time, so entries sharing a reference order oldest-first
    (#186) and never fall back to directory-listing order."""
    root = images_dir(state_dir)
    records = [
        record
        for entry in cache_entries(root)
        if (record := load_record(entry)) is not None
    ]
    return sorted(
        records, key=lambda r: (r.name, r.version, r.imported or EPOCH)
    )


def resolve_hash(ref: str, images: list) -> ImageRecord | None:
    by_hash = {image.hash: image for image in images}
    return by_hash.get(ref)


def resolve_name_version(ref: str, images: list) -> ImageRecord | None:
    name, _, version = ref.partition(":")
    for image in images:
        if image.name == name and image.version == version:
            return image
    return None


def resolve_newest(name: str, images: list) -> ImageRecord | None:
    candidates = [image for image in images if image.name == name]
    return max(candidates, key=record_rank, default=None)


def record_rank(image: ImageRecord) -> tuple:
    """A catalog row's bare-name ordering (#448): the shared newest
    rank over the row's import stamp, so recency decides between
    two builds of one numeric version."""
    stamp = image.imported.isoformat() if image.imported is not None else ""
    return newest_rank(image.version, stamp, image.hash)


def resolve(ref: str, state_dir: Path) -> ImageRecord | None:
    """A catalog reference: hash, name:version, name, or name@hash.

    A bare name resolves to its newest version — numeric ordering,
    with the most recently imported row winning every tie between
    builds whose versions carry the same leading numbers (#448);
    name@hash pins both identity and content. A malformed hash in
    an @-reference is a named error, not a silent miss.
    """
    images = list_images(state_dir)
    if is_hash_shape(ref):
        return resolve_hash(ref, images)
    if "@" in ref:
        return resolve_pinned(ref, images)
    if ":" in ref:
        return resolve_name_version(ref, images)
    return resolve_newest(ref, images)


def resolve_pinned(ref: str, images: list) -> ImageRecord | None:
    """name@hash: pin both identity and content."""
    name, _, digest = ref.partition("@")
    if not is_hash_shape(digest):
        raise ImageError(f"malformed image hash in {ref!r}")
    record = resolve_hash(digest, images)
    if record is not None and record.name != name:
        return None  # the pin names a different image
    return record


def rename_image(
    digest: str,
    state_dir: Path,
    *,
    name: str | None = None,
    version: str | None = None,
) -> ImageRecord | None:
    """Rename a cataloged image (#340): the registered pair
    changes, the bytes, the hash, and the origin pair stay.

    Either key given alone leaves the other at its registered
    value; the composed pair passes the override checks and must
    not collide with another row's ``name:version``. Returns the
    renamed record, or None when no complete entry holds the
    digest."""
    record = load_record(images_dir(state_dir) / digest)
    if record is None:
        return None
    override = validated_override(name, version) or {}
    pair = (
        override.get("name", record.name),
        override.get("version", record.version),
    )
    for key, value in zip(KEYS, pair):
        checked_pair(key, value)
    refuse_collision(pair, digest, state_dir)
    write_override(images_dir(state_dir) / digest, dict(zip(KEYS, pair)))
    pin_imported_stamp(images_dir(state_dir) / digest, record.imported)
    return replace(record, name=pair[0], version=pair[1])


def remove(digest: str, state_dir: Path) -> None:
    """Drop a catalog entry: the cache and the retained archive."""
    root = images_dir(state_dir)
    shutil.rmtree(root / digest, ignore_errors=True)
    with contextlib.suppress(FileNotFoundError):
        (root / f"archive-{digest}.tar").unlink()


def set_default(digest: str, state_dir: Path) -> None:
    root = images_dir(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    (root / "default").write_text(digest + "\n")


def unset_default(state_dir: Path) -> None:
    """Remove the designation pointer (#270).

    Idempotent: a catalog without a pointer unsets cleanly. From the
    next bare create, the sole-entry fallback applies — or nothing,
    on a multi-image catalog.
    """
    (images_dir(state_dir) / "default").unlink(missing_ok=True)


def default_image(state_dir: Path) -> ImageRecord | None:
    """The designated default, or the sole catalog entry, or None."""
    root = images_dir(state_dir)
    pointer = root / "default"
    if pointer.is_file():
        record = load_record(root / pointer.read_text().strip())
        if record is not None:
            return record
    images = list_images(state_dir)
    if len(images) == 1:
        return images[0]
    return None
