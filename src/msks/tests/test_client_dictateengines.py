"""The dictation engines leaf's suite (#1465): the pins the
bundle bakes, the install state, the per-use digest
verification, the download and its failures, the tree it lands,
the shims it writes, and the PATH it arms. No network, no
microphone, no bundle: the pins come from a fixture tree the
tests build, the tarball from bytes they make, and the
app-support root from a monkeypatched home.

The download seam is the leaf's own ``urllib.request.urlopen``
(the model download's contract): a fake response answers it,
and every failure mode — a torn body, a digest mismatch, a
cancel — lands as a named refusal.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile
from pathlib import Path
from types import TracebackType

import pytest
from msks.client import dictateengines
from msks.client.dictate import DictateFailure


def write_engine(tree: Path, name: str, body: bytes) -> str:
    """One engine file under the tree; its sha256 back."""
    path = tree / "bin" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    path.chmod(0o755)
    return hashlib.sha256(body).hexdigest()


def pins_doc(url: str, sha256: str, whisper: str, ffmpeg: str) -> dict:
    """The pins JSON the bundle bakes, over the two engine
    digests the tests compute."""
    return {
        "url": url,
        "sha256": sha256,
        "ffmpeg_configuration": "--disable-gpl the-test-line",
        "engines": [
            {
                "file": "bin/whisper-cli",
                "sha256": whisper,
                "license": "MIT",
                "source": "whisper.cpp v1.9.6",
            },
            {
                "file": "bin/ffmpeg",
                "sha256": ffmpeg,
                "license": "LGPL-2.1-or-later",
                "source": "FFmpeg 8.1.2",
            },
        ],
    }


def write_pins(resources: Path, doc: dict) -> None:
    """A Resources dir carrying one pins file."""
    resources.mkdir(parents=True, exist_ok=True)
    (resources / dictateengines.PINS_RESOURCE).write_text(json.dumps(doc))


def pins_from_doc(doc: dict, base: Path) -> dictateengines.Pins:
    """The pins the leaf reads from a throwaway Resources dir
    under the test's own tree."""
    root = base / "resources"
    write_pins(root, doc)
    pins = dictateengines.read_pins(root)
    assert pins is not None
    return pins


def engines_tarball(
    whisper: bytes = b"#!/bin/sh\necho whisper\n",
    ffmpeg: bytes = b"#!/bin/sh\necho ffmpeg\n",
) -> bytes:
    """The engines tarball the tests serve: both engines, the
    license texts, the source record."""
    files = [
        ("bin/whisper-cli", whisper, 0o755),
        ("bin/ffmpeg", ffmpeg, 0o755),
        ("COPYING.whisper.cpp", b"MIT text\n", 0o644),
        ("COPYING.ffmpeg", b"LGPL-2.1 text\n", 0o644),
        ("SOURCE.txt", b"whisper.cpp pinned; FFmpeg pinned\n", 0o644),
    ]
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, body, mode in files:
            info = tarfile.TarInfo(name)
            info.size = len(body)
            info.mode = mode
            archive.addfile(info, io.BytesIO(body))
    return buffer.getvalue()


class FakeResponse(io.BytesIO):
    """The urlopen answer the download reads. ``total`` overrides
    the header's Content-Length, so a torn body can be served —
    a short body under the full length's header."""

    def __init__(self, body: bytes, total: int | None = None) -> None:
        super().__init__(body)
        length = len(body) if total is None else total
        self.headers = {"Content-Length": str(length)}

    def __enter__(self):
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None


@pytest.fixture
def engines_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A relocated app-support root: the leaf's engines tree
    lands under the test's own home, never the operator's."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(
        dictateengines, "engines_root", lambda: home / "dictation"
    )
    return home


def test_read_pins_none_outside_a_bundle(monkeypatch):
    monkeypatch.setattr(dictateengines, "bundle_resources", lambda: None)
    assert dictateengines.read_pins() is None


def test_read_pins_none_where_no_file_stands(tmp_path: Path):
    (tmp_path / "Resources").mkdir()
    assert dictateengines.read_pins(tmp_path) is None


def test_read_pins_reads_the_baked_file(tmp_path: Path):
    doc = pins_doc("https://x/y.tar.gz", "a" * 64, "b" * 64, "c" * 64)
    write_pins(tmp_path, doc)
    pins = dictateengines.read_pins(tmp_path)
    assert pins is not None
    assert pins.url == "https://x/y.tar.gz"
    assert pins.sha256 == "a" * 64
    assert pins.ffmpeg_configuration == "--disable-gpl the-test-line"
    assert [engine.file for engine in pins.engines] == [
        "bin/whisper-cli",
        "bin/ffmpeg",
    ]
    assert pins.engine("bin/ffmpeg").license == "LGPL-2.1-or-later"
    assert pins.engine("bin/whisper-cli").source == "whisper.cpp v1.9.6"


def test_read_pins_refuses_a_malformed_file(tmp_path: Path):
    root = tmp_path / "Resources"
    root.mkdir()
    (root / dictateengines.PINS_RESOURCE).write_text("{not json")
    with pytest.raises(DictateFailure, match="unreadable"):
        dictateengines.read_pins(root)


def test_installed_reads_the_tree(engines_home: Path):
    doc = pins_doc("https://x/y.tar.gz", "a" * 64, "b" * 64, "c" * 64)
    pins = pins_from_doc(doc, engines_home)
    root = engines_home / "dictation"
    assert not dictateengines.installed(pins, root)
    for engine in pins.engines:
        write_engine(root, Path(engine.file).name, b"bytes")
    for name in dictateengines.SHIM_NAMES:
        shim = root / "bin" / name
        shim.parent.mkdir(parents=True, exist_ok=True)
        shim.write_text("# shim\n")
    assert dictateengines.installed(pins, root)


def test_verify_passes_and_names_a_swapped_binary(
    engines_home: Path,
):
    root = engines_home / "dictation"
    whisper_digest = write_engine(root, "whisper-cli", b"whisper bytes")
    ffmpeg_digest = write_engine(root, "ffmpeg", b"ffmpeg bytes")
    doc = pins_doc(
        "https://x/y.tar.gz", "a" * 64, whisper_digest, ffmpeg_digest
    )
    pins = pins_from_doc(doc, engines_home)
    assert dictateengines.verify(pins, root) is None
    # a swapped binary: the digest fails, the file named
    (root / "bin" / "ffmpeg").write_bytes(b"tampered")
    reason = dictateengines.verify(pins, root)
    assert reason is not None
    assert "bin/ffmpeg" in reason
    assert "failed its digest check" in reason
    # a missing file names itself too
    (root / "bin" / "ffmpeg").unlink()
    reason = dictateengines.verify(pins, root)
    assert reason is not None
    assert "bin/ffmpeg is missing" in reason


def test_download_lands_the_tree(engines_home: Path, monkeypatch):
    tarball = engines_tarball()
    digest = hashlib.sha256(tarball).hexdigest()
    whisper = hashlib.sha256(b"#!/bin/sh\necho whisper\n").hexdigest()
    ffmpeg = hashlib.sha256(b"#!/bin/sh\necho ffmpeg\n").hexdigest()
    doc = pins_doc("https://x/engines.tar.gz", digest, whisper, ffmpeg)
    pins = pins_from_doc(doc, engines_home)
    seen: list[tuple[int, int]] = []
    asked: list[bool] = []
    armed: list[bool] = []
    monkeypatch.setattr(
        dictateengines.urllib.request,
        "urlopen",
        lambda url, timeout: FakeResponse(tarball),
    )
    monkeypatch.setattr(
        dictateengines,
        "arm",
        lambda root=None: armed.append(True) or False,
    )
    path = dictateengines.download(
        pins,
        progress=lambda done, total: seen.append((done, total)),
        cancel=lambda: asked.append(True) or False,
    )
    root = engines_home / "dictation"
    assert path == root
    assert (root / "bin" / "whisper-cli").read_bytes() == (
        b"#!/bin/sh\necho whisper\n"
    )
    # the shims landed beside the engines, from the package
    for name in dictateengines.SHIM_NAMES:
        shim = root / "bin" / name
        assert shim.is_file()
        assert shim.stat().st_mode & 0o111  # executable
        assert "exec" in shim.read_text()
    # the license texts and the inventory ride the tree
    assert (root / "COPYING.whisper.cpp").is_file()
    assert (root / "COPYING.ffmpeg").is_file()
    inventory = json.loads((root / "inventory.json").read_text())
    assert inventory["url"] == "https://x/engines.tar.gz"
    assert len(inventory["engines"]) == 2
    # no scratch survives
    assert not (engines_home / "dictation.download").exists()
    assert not (engines_home / "dictation.staging").exists()
    # the cancel hook was asked, the progress saw the bytes, and
    # the landing armed the PATH
    assert asked
    assert seen[-1][0] == len(tarball)
    assert armed == [True]


def test_download_refuses_a_digest_mismatch(engines_home: Path, monkeypatch):
    tarball = engines_tarball()
    whisper = hashlib.sha256(b"#!/bin/sh\necho whisper\n").hexdigest()
    ffmpeg = hashlib.sha256(b"#!/bin/sh\necho ffmpeg\n").hexdigest()
    doc = pins_doc("https://x/engines.tar.gz", "0" * 64, whisper, ffmpeg)
    pins = pins_from_doc(doc, engines_home)
    monkeypatch.setattr(
        dictateengines.urllib.request,
        "urlopen",
        lambda url, timeout: FakeResponse(tarball),
    )
    with pytest.raises(DictateFailure, match="checksum did not match"):
        dictateengines.download(pins)
    assert not (engines_home / "dictation").exists()


def test_download_refuses_a_torn_body(engines_home: Path, monkeypatch):
    tarball = engines_tarball()
    whisper = hashlib.sha256(b"#!/bin/sh\necho whisper\n").hexdigest()
    ffmpeg = hashlib.sha256(b"#!/bin/sh\necho ffmpeg\n").hexdigest()
    doc = pins_doc("https://x/engines.tar.gz", "0" * 64, whisper, ffmpeg)
    pins = pins_from_doc(doc, engines_home)
    monkeypatch.setattr(
        dictateengines.urllib.request,
        "urlopen",
        lambda url, timeout: FakeResponse(
            tarball[: len(tarball) // 2], total=len(tarball)
        ),
    )
    with pytest.raises(DictateFailure, match="download torn"):
        dictateengines.download(pins)
    assert not (engines_home / "dictation").exists()


def test_download_names_a_network_failure(engines_home: Path, monkeypatch):
    doc = pins_doc("https://x/engines.tar.gz", "0" * 64, "b" * 64, "c" * 64)
    pins = pins_from_doc(doc, engines_home)

    def broken(url, timeout):
        raise OSError("connection reset")

    monkeypatch.setattr(dictateengines.urllib.request, "urlopen", broken)
    with pytest.raises(DictateFailure, match="download failed"):
        dictateengines.download(pins)


def test_download_cancels(engines_home: Path, monkeypatch):
    doc = pins_doc("https://x/engines.tar.gz", "0" * 64, "b" * 64, "c" * 64)
    pins = pins_from_doc(doc, engines_home)
    monkeypatch.setattr(
        dictateengines.urllib.request,
        "urlopen",
        lambda url, timeout: FakeResponse(engines_tarball()),
    )
    with pytest.raises(DictateFailure, match="cancelled"):
        dictateengines.download(pins, cancel=lambda: True)
    assert not (engines_home / "dictation").exists()


def test_download_refuses_a_tarball_that_reaches_out(
    engines_home: Path, monkeypatch
):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("../../escape")
        info.size = 0
        archive.addfile(info)
    body = buffer.getvalue()
    doc = pins_doc(
        "https://x/engines.tar.gz",
        hashlib.sha256(body).hexdigest(),
        "b" * 64,
        "c" * 64,
    )
    pins = pins_from_doc(doc, engines_home)
    monkeypatch.setattr(
        dictateengines.urllib.request,
        "urlopen",
        lambda url, timeout: FakeResponse(body),
    )
    with pytest.raises(DictateFailure, match="does not sit inside"):
        dictateengines.download(pins)
    assert not (engines_home / "dictation").exists()


def test_download_refuses_a_tarball_short_an_engine(
    engines_home: Path, monkeypatch
):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("README")
        info.size = 0
        archive.addfile(info)
    body = buffer.getvalue()
    whisper = hashlib.sha256(b"#!/bin/sh\necho whisper\n").hexdigest()
    doc = pins_doc(
        "https://x/engines.tar.gz",
        hashlib.sha256(body).hexdigest(),
        whisper,
        "c" * 64,
    )
    pins = pins_from_doc(doc, engines_home)
    monkeypatch.setattr(
        dictateengines.urllib.request,
        "urlopen",
        lambda url, timeout: FakeResponse(body),
    )
    with pytest.raises(DictateFailure, match="no bin/whisper-cli"):
        dictateengines.download(pins)


def test_arm_prepends_once(engines_home: Path, monkeypatch):
    original = os.environ["PATH"]
    try:
        root = engines_home / "dictation" / "bin"
        assert dictateengines.arm(root) is True
        assert os.environ["PATH"].startswith(f"{root}{os.pathsep}")
        assert dictateengines.arm(root) is False  # idempotent
        assert os.environ["PATH"].count(str(root)) == 1
    finally:
        monkeypatch.setenv("PATH", original)


def test_notices_read_the_installed_inventory(engines_home: Path):
    root = engines_home / "dictation"
    assert dictateengines.notices(root) == []
    (root / "bin").mkdir(parents=True)
    (root / "inventory.json").write_text(
        json.dumps(
            {
                "engines": [
                    {"source": "whisper.cpp v1.9.6", "license": "MIT"},
                    {
                        "source": "FFmpeg 8.1.2",
                        "license": "LGPL-2.1-or-later",
                    },
                ]
            }
        )
    )
    assert dictateengines.notices(root) == [
        ("whisper.cpp v1.9.6", "MIT"),
        ("FFmpeg 8.1.2", "LGPL-2.1-or-later"),
    ]


def test_the_shims_ship_in_the_client_tree():
    for name in dictateengines.SHIM_NAMES:
        body = dictateengines.shim_body(name)
        assert "#!/bin/sh" in body
        assert "exec" in body


def test_the_bundle_walk_finds_the_resources_of_a_staged_tree(
    tmp_path: Path, monkeypatch
):
    leaf = tmp_path / "site-packages" / "msks" / "client" / "leaf.py"
    leaf.parent.mkdir(parents=True)
    leaf.write_text("")
    monkeypatch.setattr(
        dictateengines, "__file__", str(tmp_path / "elsewhere.py")
    )
    # the walk reads the module's own resolved place: point it
    # through a symlink whose resolution lands in the bundle
    staged = tmp_path / "msks.app" / "Contents" / "Resources" / "Python"
    staged.mkdir(parents=True)
    real_leaf = (
        staged
        / "lib"
        / "python3.14"
        / "site-packages"
        / "msks"
        / "client"
        / "dictateengines.py"
    )
    real_leaf.parent.mkdir(parents=True)
    real_leaf.write_text("")
    link = tmp_path / "link.py"
    link.symlink_to(real_leaf)
    monkeypatch.setattr(dictateengines, "__file__", str(link))
    assert dictateengines.bundle_resources() == (
        tmp_path / "msks.app" / "Contents" / "Resources"
    )
    # and answers None from a plain checkout
    plain = tmp_path / "checkout" / "src" / "msks" / "client" / "leaf.py"
    plain.parent.mkdir(parents=True)
    plain.write_text("")
    monkeypatch.setattr(dictateengines, "__file__", str(plain))
    assert dictateengines.bundle_resources() is None


def test_engine_lookup_refuses_an_unknown_file():
    """The pins' own lookup: a file the pins do not name raises
    — the caller's KeyError, never a silent None."""
    doc = pins_doc("https://x/y.tar.gz", "a" * 64, "b" * 64, "c" * 64)
    pins = pins_from_doc(doc, Path("/tmp"))
    with pytest.raises(KeyError):
        pins.engine("bin/other")


def test_the_engines_tarball_unreadable_is_named(
    engines_home: Path, monkeypatch
):
    """A tarball the extractor cannot read at all (#1465's
    named-refusal family): the digest check passes (the whole
    file's bytes), the extract's own failure names itself."""
    body = gzip.compress(b"not a tarball at all")
    doc = pins_doc(
        "https://x/engines.tar.gz",
        hashlib.sha256(body).hexdigest(),
        "b" * 64,
        "c" * 64,
    )
    pins = pins_from_doc(doc, engines_home)
    monkeypatch.setattr(
        dictateengines.urllib.request,
        "urlopen",
        lambda url, timeout: FakeResponse(body),
    )
    with pytest.raises(DictateFailure, match="unreadable"):
        dictateengines.download(pins)
    assert not (engines_home / "dictation").exists()


def test_a_per_file_digest_mismatch_inside_the_tarball_is_named(
    engines_home: Path, monkeypatch
):
    """The tarball's own digest verifies but a file inside it
    does not match its pin (#1465): the per-file check names the
    engine, the landing refuses."""
    tarball = engines_tarball()
    whisper = hashlib.sha256(b"not the engine\n").hexdigest()
    ffmpeg = hashlib.sha256(b"#!/bin/sh\necho ffmpeg\n").hexdigest()
    doc = pins_doc(
        "https://x/engines.tar.gz",
        hashlib.sha256(tarball).hexdigest(),
        whisper,
        ffmpeg,
    )
    pins = pins_from_doc(doc, engines_home)
    monkeypatch.setattr(
        dictateengines.urllib.request,
        "urlopen",
        lambda url, timeout: FakeResponse(tarball),
    )
    with pytest.raises(
        DictateFailure, match="bin/whisper-cli failed its digest check"
    ):
        dictateengines.download(pins)
    assert not (engines_home / "dictation").exists()


def test_notices_absorb_an_unreadable_inventory(engines_home: Path):
    """A malformed inventory reads as no notices (#1465): the
    About box names nothing rather than failing on a corrupt
    file it cannot heal."""
    root = engines_home / "dictation"
    root.mkdir(parents=True)
    (root / "inventory.json").write_text("{broken")
    assert dictateengines.notices(root) == []


def test_the_default_roots(monkeypatch, tmp_path: Path):
    """The per-user roots: the engines tree under the
    app-support root, its bin dir beside the shims. The home is
    the test's own tree, so the real composition runs without
    touching the operator's."""
    monkeypatch.setenv("HOME", str(tmp_path))
    expected = (
        tmp_path / "Library" / "Application Support" / "msks" / "dictation"
    )
    assert dictateengines.engines_root() == expected
    assert dictateengines.install_dir() == expected / "bin"
