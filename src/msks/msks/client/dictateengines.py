"""The dictation engines' first-use install (#1465): the
app-bundle path's answer to a Mac with no Homebrew.

The CLI's macOS setup brews ``whisper-cli`` and ``ffmpeg`` and
lands the three PipeWire shims at the brew prefix. The bundled
app assumes no brew, so it ships neither: the build
(``scripts/build-app.sh``) compiles both engines from pinned
source — whisper.cpp (MIT) as one static binary, and a minimal
FFmpeg (LGPL-2.1-or-later, ``--disable-gpl``, the avfoundation
input device and the s16le muxer alone) — tars them as a release
asset, and bakes a pins file into the bundle naming that asset's
URL, its sha256, and every engine file's sha256.

At the pill's first click the app shows what will be downloaded
and under which licenses (the GUI module's ask), then this leaf
fetches the tarball, verifies it against the baked digest,
extracts it under ``~/Library/Application Support/msks/dictation``
(the app's per-user tree, the onboarding root's own), and lands
the three shims from the client's package resources beside the
engines. The engines' bin dir joins the app's own ``PATH`` —
:func:`arm` prepends it — so every bare-name lookup the
dictation leaf makes (``pw-record``, ``whisper-cli``, ``pw-cat``,
``notify-send``) finds the app's copies with no per-callsite
wiring. Each recording start re-verifies the engine files
against the pins: a swapped or corrupted binary refuses by name
(#1465's re-verify contract), and the pill's setup flow is the
remedy.

Standard library alone, Qt-free by the leaves' own law: the GUI
module adapts the blocking download to a worker thread, the way
the settings page drives the model download.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import tarfile
import urllib.request
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from .dictate import DictateFailure
from .hostsetup_macos.base import app_support_root

#: The pins file's name under the bundle's Resources: what
#: ``build-app.sh`` writes beside the wheel and the guest
#: template (#1465).
PINS_RESOURCE = "dictation-pins.json"

#: The engines' directory name under the app-support root — the
#: issue's own tree (#1465), beside the onboarding state file.
ENGINES_DIR = "dictation"

#: The binaries' directory inside the engines tree.
BIN = "bin"

#: The shims the install lands beside the engines (#1216's
#: three, the client's package assets): the capture, tone, and
#: notification commands the pill calls by bare name.
SHIM_NAMES = ("pw-record", "pw-cat", "notify-send")

#: The engines the pins name — the files whose digests the
#: install verifies and whose presence the pill's state reads.
ENGINE_FILES = ("bin/whisper-cli", "bin/ffmpeg")

#: How many bytes one download pass reads (#1214's own cadence).
CHUNK = 1 << 16

#: The license texts the tarball carries, landed under the
#: engines root at install: the LGPL's copy-with-the-binary
#: notice on the ffmpeg side, the plain courtesy on the other.
TEXTS = ("COPYING.whisper.cpp", "COPYING.ffmpeg", "SOURCE.txt")


@dataclass(frozen=True)
class Engine:
    """One pinned engine file: where it lands, the digest the
    pins bake, and the license line the consent ask and the
    About box name it by."""

    file: str
    sha256: str
    license: str
    source: str


@dataclass(frozen=True)
class Pins:
    """The bundle's baked engines pins (#1465): the tarball the
    app downloads, the digest it must answer, and the engine
    files inside it with their own digests — plus the exact
    ffmpeg configuration line, recorded beside the license so
    the LGPL build's shape is inspectable."""

    url: str
    sha256: str
    ffmpeg_configuration: str
    engines: tuple[Engine, ...]

    def engine(self, file: str) -> Engine:
        """One engine's pin by its file name."""
        for pinned in self.engines:
            if pinned.file == file:
                return pinned
        raise KeyError(file)


def bundle_resources() -> Path | None:
    """The running bundle's ``Contents/Resources`` dir when the
    client runs from one (#1456's own walk, the leaf's own): the
    site-packages tree under ``Resources/Python`` finds the
    bundle from this module's place. A wheel or checkout install
    answers None — the engines flow stands down outside the
    bundle (the CLI's brew path is that machine's own)."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if parent.name == "Resources" and parent.parent.name == "Contents":
            return parent
    return None


def engine_pin(entry) -> Engine:
    """One engine's pin from the pins file's own entry shape —
    all four fields strings, the wrong shape a named refusal
    through the caller's one catch."""
    return Engine(
        file=str(entry["file"]),
        sha256=str(entry["sha256"]),
        license=str(entry["license"]),
        source=str(entry["source"]),
    )


def pins_record(doc: dict) -> Pins:
    """The pins record from the parsed document — every field
    strung out of its shape, the wrong shape a named refusal
    through the caller's one catch."""
    return Pins(
        url=str(doc["url"]),
        sha256=str(doc["sha256"]),
        ffmpeg_configuration=str(doc["ffmpeg_configuration"]),
        engines=tuple(engine_pin(entry) for entry in doc["engines"]),
    )


def read_pins(resources: Path | None = None) -> Pins | None:
    """The bundle's engines pins, or None where none stand — a
    checkout, a wheel install, or a bundle built without them.
    A malformed file refuses by name rather than guessing at a
    half-read pin."""
    root = resources if resources is not None else bundle_resources()
    if root is None:
        return None
    path = root / PINS_RESOURCE
    if not path.is_file():
        return None
    try:
        return pins_record(json.loads(path.read_text()))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DictateFailure(
            f"the dictation engines' pins ({path}) are unreadable: {exc}"
        ) from exc


def engines_root() -> Path:
    """The engines' per-user tree (#1465): the app-support root
    the onboarding and the shims already share."""
    return app_support_root() / ENGINES_DIR


def install_dir() -> Path:
    """The engines' bin dir — the engines, the metallib-free
    static pair, and the three shims all stand here."""
    return engines_root() / BIN


def installed(pins: Pins, root: Path | None = None) -> bool:
    """Whether every engine file and shim stands in the tree
    (a stat, no digests — the fast presence read the pill's
    state uses; :func:`verify` is the digest read)."""
    tree = root if root is not None else engines_root()
    names = [engine.file for engine in pins.engines] + [
        f"{BIN}/{name}" for name in SHIM_NAMES
    ]
    return all((tree / name).is_file() for name in names)


def verify(pins: Pins, root: Path | None = None) -> str | None:
    """The digest read (#1465's per-use re-verification): every
    engine file's sha256 against its pin. None when the tree
    answers; the failing file's named refusal when it does not —
    a swapped or corrupted binary, refused by name, the setup
    flow the remedy."""
    tree = root if root is not None else engines_root()
    for engine in pins.engines:
        path = tree / engine.file
        if not path.is_file():
            return f"{engine.file} is missing from {tree}"
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != engine.sha256:
            return (
                f"{engine.file} failed its digest check — the "
                "engines tree is corrupt or was replaced; remove "
                f"{tree} and download again"
            )
    return None


def download(pins: Pins, progress=None, cancel=None, root: Path | None = None):
    """Fetch and land the engines (#1465): the tarball streamed
    to a part file, its digest checked against the pin, the
    tree replaced from it (the whole engines tree is this app's
    own — a re-download replaces it wholesale, never merging),
    the shims landed from the package's own assets, and the
    install inventory written. ``progress(done, total)`` and
    ``cancel()`` run on the caller's worker. Returns the engines
    root."""
    tree = root if root is not None else engines_root()
    part = tree.parent / f"{ENGINES_DIR}.download"
    tree.parent.mkdir(parents=True, exist_ok=True)
    try:
        fetch_tarball(pins, part, progress, cancel)
        land(pins, part, tree)
    finally:
        part.unlink(missing_ok=True)
    arm()
    return tree


def stream_to_file(url: str, part: Path, progress, cancel) -> tuple[int, int]:
    """The body's bytes to ``part`` under the one catch, the
    ``(done, total)`` pair back for the torn-body check: the
    caller owns the named refusals around it."""
    done = 0
    total = 0
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            total = int(response.headers.get("Content-Length") or 0)
            with open(part, "wb") as out:
                done = pump(response, out, progress, cancel, total)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        # URLError and the socket errors are OSError; the URL
        # the pins bake is the message's own name.
        raise DictateFailure(f"download failed: {exc}") from exc
    return done, total


def pump(response, out, progress, cancel, total: int) -> int:
    """Read the stream chunk by chunk into ``out`` — the cancel
    hook answered before every read — the byte count back."""
    done = 0
    while chunk := response.read(CHUNK):
        check_cancel(cancel)
        out.write(chunk)
        done += len(chunk)
        if progress is not None:
            progress(done, total)
    return done


def check_cancel(cancel) -> None:
    """The cancel's question before each chunk: a set flag
    raises, and the caller takes the partial file with it."""
    if cancel is not None and cancel():
        raise DictateFailure("download cancelled")


def check_whole(done: int, total: int) -> None:
    """The body's length against the one the server named: a
    body that ended short is a torn download, refused by name —
    a server that named no total is not checked."""
    if total and done != total:
        raise DictateFailure(f"download torn: {done} of {total} bytes")


def check_digest(part: Path, sha256: str, url: str) -> None:
    """The downloaded file's sha256 against the pin: a mismatch
    is the bundle's-own-pin refusal, the URL named."""
    digest = hashlib.sha256(part.read_bytes()).hexdigest()
    if digest != sha256:
        raise DictateFailure(
            "the engines download's checksum did not match the "
            f"bundle's pin ({url})"
        )


def fetch_tarball(pins: Pins, part: Path, progress, cancel) -> None:
    """Stream the tarball to ``part`` and check its digest: a
    torn download (the body short of the length the server
    named) and a digest mismatch are both named refusals, and a
    cancel answers mid-stream — the model download's own
    contract (#1214), the engines' own remedy."""
    check_cancel(cancel)
    done, total = stream_to_file(pins.url, part, progress, cancel)
    check_whole(done, total)
    check_digest(part, pins.sha256, pins.url)


def extract_confined(tarball: Path, staging: Path) -> None:
    """The tarball's members into the staging dir, each one
    confined under it — a tarball that reaches out (an absolute
    path, a ``..``) refuses by name, an unreadable one names
    itself."""
    try:
        with tarfile.open(tarball, "r:gz") as archive:
            for member in archive.getmembers():
                target = (staging / member.name).resolve()
                if staging not in target.parents:
                    raise DictateFailure(
                        f"the engines tarball carries {member.name}, "
                        "which does not sit inside it"
                    )
                archive.extract(member, staging)
    except tarfile.TarError as exc:
        raise DictateFailure(
            f"the engines tarball is unreadable: {exc}"
        ) from exc


def check_engines(pins: Pins, staging: Path) -> None:
    """The staged tree against the pins: every engine file and
    license text present, each engine file's digest its pin's —
    the tarball's own digests were verified as a whole, these
    are the per-file ones."""
    for name in ENGINE_FILES + TEXTS:
        if not (staging / name).is_file():
            raise DictateFailure(f"the engines tarball carries no {name}")
    for engine in pins.engines:
        path = staging / engine.file
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != engine.sha256:
            raise DictateFailure(
                f"{engine.file} failed its digest check inside "
                "the downloaded tarball"
            )


def land_shims(staging: Path) -> None:
    """The three shims from the client's package assets into the
    staged bin, each executable."""
    for name in SHIM_NAMES:
        shim = staging / BIN / name
        shim.write_text(shim_body(name))
        shim.chmod(0o755)


def land(pins: Pins, tarball: Path, tree: Path) -> None:
    """Replace the engines tree from the verified tarball: the
    extract into a staging dir, the pins' own checks, the shims
    and the inventory beside the engines, and the finished tree
    takes the old one's place in one rename."""
    staging = tree.parent / f"{ENGINES_DIR}.staging"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        extract_confined(tarball, staging)
        check_engines(pins, staging)
        land_shims(staging)
        write_inventory(pins, staging)
        shutil.rmtree(tree, ignore_errors=True)
        staging.rename(tree)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def shim_body(name: str) -> str:
    """One shim's script, shipped in the client's own package
    assets (#1216's scripts, moved beside the engines they
    answer for): the CLI's dictation phase reads the same
    bytes for the brew prefix's landing, so one copy serves
    both paths."""
    return (
        files("msks.client").joinpath(f"assets/dictation/{name}").read_text()
    )


def write_inventory(pins: Pins, tree: Path) -> None:
    """The install's own record: what landed, from which pins —
    the About box's notices read it, and an operator can see the
    tree's provenance without the bundle."""
    doc = {
        "url": pins.url,
        "sha256": pins.sha256,
        "ffmpeg_configuration": pins.ffmpeg_configuration,
        "engines": [
            {
                "file": engine.file,
                "sha256": engine.sha256,
                "license": engine.license,
                "source": engine.source,
            }
            for engine in pins.engines
        ],
    }
    (tree / "inventory.json").write_text(json.dumps(doc, indent=2))


def arm(root: Path | None = None) -> bool:
    """Prepend the engines' bin dir to this process's ``PATH``
    (#1465): every bare-name lookup the dictation leaf makes —
    the capture command, the transcription, the tones, the
    notification — finds the app's engines and shims with no
    per-callsite wiring. Idempotent; False when the dir is
    already first. The app's own process only: nothing of the
    user's shell is touched."""
    directory = str(root if root is not None else install_dir())
    path = os.environ.get("PATH", "")
    if path.startswith(f"{directory}{os.pathsep}"):
        return False
    os.environ["PATH"] = f"{directory}{os.pathsep}{path}"
    return True


def notices(root: Path | None = None) -> list[tuple[str, str]]:
    """The installed engines' license lines for the About box
    (#1465's notices page): ``(source, license)`` pairs when the
    tree stands, empty otherwise — a bundle that never ran the
    download names nothing."""
    tree = root if root is not None else engines_root()
    inventory = tree / "inventory.json"
    if not inventory.is_file():
        return []
    try:
        doc = json.loads(inventory.read_text())
        return [
            (str(engine["source"]), str(engine["license"]))
            for engine in doc["engines"]
        ]
    except OSError, ValueError, KeyError, TypeError:
        return []
