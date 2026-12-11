"""The app's own update check's leaf (#1462): the latest
release the API serves, the ordering against this app's word,
the surfaces' words, and the zip's fetch into the Downloads
folder — no Qt, the network and the filesystem faked.

The read tests pin the contract the issue names: one GET on
the GitHub releases API (nothing else asked, nothing else
sent), the tag and the ``.app.zip`` asset out of the answer,
and one silence for every failure the read can meet. The
fetch tests drive the model download's own shape: 1 MiB
chunks, the progress per chunk, the ``.part`` name the
finished download renames into place, a torn body and a
cancel both refused with the partial file gone.
"""

from __future__ import annotations

import email.message
import http.client
import io
import json
import urllib.error
from pathlib import Path
from types import TracebackType

import pytest
from msks.client import appupdate
from msks.client.dictate import DOWNLOAD_CHUNK

API_BODY = {
    "tag_name": "v0.16.0",
    "html_url": "https://github.com/mcdonc/msks/releases/tag/v0.16.0",
    "assets": [
        {
            "name": "msks-0.16.0-py3-none-any.whl",
            "browser_download_url": ("https://x/msks-0.16.0-py3-none-any.whl"),
        },
        {
            "name": "msks-0.16.0-macos-arm64.app.zip",
            "browser_download_url": (
                "https://x/msks-0.16.0-macos-arm64.app.zip"
            ),
        },
    ],
}


class FakeResponse(io.BytesIO):
    """The API's or the asset's answer, the urlopen seam's own
    shape (the dictation suite's FakeResponse)."""

    def __init__(self, body: bytes, length: bool = True) -> None:
        super().__init__(body)
        headers = {"Content-Length": str(len(body))} if length else {}
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None


class TornResponse:
    """A response whose body tears mid-read (#1462 review): the
    stream's read raises ``IncompleteRead``, an HTTPException
    neither OSError nor ValueError — the arm the model
    download's own catch carries."""

    headers: dict = {}

    def read(self, size=-1):
        raise http.client.IncompleteRead(b"torn")

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        return None


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch):
    """Every urlopen the leaf makes, recorded with its URL and
    timeout — the check sends one request and nothing else."""
    made: list[tuple[str, float]] = []

    def fake_urlopen(url: str, timeout: float):
        made.append((url, timeout))
        return FakeResponse(json.dumps(API_BODY).encode())

    monkeypatch.setattr(appupdate.urllib.request, "urlopen", fake_urlopen)
    return made


def test_latest_reads_the_tag_and_the_app_zip(calls) -> None:
    """The read (#1462): one GET on the releases API's latest
    document under the read's own timeout, the tag and the
    ``.app.zip`` asset out of the answer — the wheel asset
    beside it never reads as the app zip."""
    record = appupdate.latest()
    assert calls == [(appupdate.LATEST_URL, appupdate.TIMEOUT_S)]
    assert record is not None
    assert record.tag == "v0.16.0"
    assert record.asset == "https://x/msks-0.16.0-macos-arm64.app.zip"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        json.dumps({"html_url": "https://x"}).encode(),
        json.dumps({"tag_name": 16}).encode(),
    ],
)
def test_latest_answers_none_for_a_document_that_is_not_the_release(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    """The read's silence (#1462): an answer that is not the
    release document — bytes that are not JSON, a list, a
    document without a tag, a tag that is not a word — answers
    None, the row's unavailable word the only surface that
    names it."""

    def fake_urlopen(url: str, timeout: float):
        return FakeResponse(body)

    monkeypatch.setattr(appupdate.urllib.request, "urlopen", fake_urlopen)
    assert appupdate.latest() is None


@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.URLError("no route to host"),
        urllib.error.HTTPError(
            appupdate.LATEST_URL,
            404,
            "no releases",
            email.message.Message(),
            None,
        ),
        TimeoutError("the read timed out"),
    ],
)
def test_latest_answers_none_when_the_read_refuses(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """The read's silence (#1462): offline, rate-limited (the
    API's own HTTP refusals), a read that times out — every
    transport failure answers None, the window landing
    normally."""

    def fake_urlopen(url: str, timeout: float):
        raise failure

    monkeypatch.setattr(appupdate.urllib.request, "urlopen", fake_urlopen)
    assert appupdate.latest() is None


def test_a_release_without_an_app_zip_stands_without_an_asset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record without the asset (#1462): a release cut
    before the bundle shipped carries no ``.app.zip`` — the
    tag stands, the asset reads None, and the surfaces carry
    the fact without the download button."""
    body = dict(API_BODY, assets=API_BODY["assets"][:1])

    def fake_urlopen(url: str, timeout: float):
        return FakeResponse(json.dumps(body).encode())

    monkeypatch.setattr(appupdate.urllib.request, "urlopen", fake_urlopen)
    record = appupdate.latest()
    assert record is not None
    assert record.tag == "v0.16.0"
    assert record.asset is None


def test_release_word_strips_the_leading_v() -> None:
    """The release's display word (#1462): the tag's own ``v``
    drops, a bare word stands as it is — the word the banner
    and the row carry."""
    assert appupdate.release_word("v0.16.0") == "0.16.0"
    assert appupdate.release_word("0.15.2") == "0.15.2"


def test_newer_orders_the_release_against_the_app() -> None:
    """The ordering (#1462): ``ordering``'s own rule — a release
    above the app's word answers True, an equal or lower one
    False, and a dev marker names the release it is becoming,
    so a release of that number answers False against a dev
    tree of the same."""
    assert appupdate.newer("v0.16.0", "0.15.2")
    assert not appupdate.newer("v0.15.2", "0.15.2")
    assert not appupdate.newer("v0.15.1", "0.15.2")
    assert not appupdate.newer("v0.16.0", "0.16.0.dev0")


def test_the_words_the_surfaces_carry() -> None:
    """The surfaces' words (#1462): the banner's line and the
    row's available word name the release, the current word
    names both words, and the row's own states — the checking
    word and the unavailable word — stand as the constants the
    surfaces import."""
    assert appupdate.available_line("v0.16.0") == "msks 0.16.0 is available"
    assert appupdate.CHECKING == "checking for a newer release…"
    assert appupdate.UNAVAILABLE == "the check was unavailable"
    assert appupdate.current_line("v0.15.1", "0.15.2") == (
        "no newer release: the latest is 0.15.1, this app runs 0.15.2"
    )


def test_download_asset_streams_into_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch (#1462): the zip streams 1 MiB at a time into
    the folder under its URL's own name, the progress told per
    chunk with the server's total, the ``.part`` name gone when
    the finished download renames into place, and the folder
    made when it does not stand."""
    body = b"z" * (DOWNLOAD_CHUNK + 7)
    seen: list[tuple[int, int]] = []
    opened: list[str] = []

    def fake_urlopen(url: str, timeout: float):
        opened.append(url)
        return FakeResponse(body)

    monkeypatch.setattr(appupdate.urllib.request, "urlopen", fake_urlopen)
    folder = tmp_path / "Downloads"
    path = appupdate.download_asset(
        "https://x/msks-0.16.0-macos-arm64.app.zip",
        folder,
        progress=lambda done, total: seen.append((done, total)),
        cancel=lambda: False,
    )
    assert opened == ["https://x/msks-0.16.0-macos-arm64.app.zip"]
    assert path == folder / "msks-0.16.0-macos-arm64.app.zip"
    assert path.read_bytes() == body
    assert not (folder / "msks-0.16.0-macos-arm64.app.zip.part").exists()
    assert seen == [
        (DOWNLOAD_CHUNK, len(body)),
        (len(body), len(body)),
    ]


def test_a_torn_download_is_refused_and_takes_the_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A body that ends short of the length the server named
    (#1462): the fetch refuses by name and takes the partial
    file with it — a torn download never reads as a present
    zip."""

    # The server names more than it sends: the length header
    # lies.
    torn = FakeResponse(b"z" * 10)
    torn.headers = {"Content-Length": "4096"}

    def torn_urlopen(url: str, timeout: float):
        return torn

    monkeypatch.setattr(appupdate.urllib.request, "urlopen", torn_urlopen)
    folder = tmp_path
    with pytest.raises(appupdate.UpdateFailure, match="torn"):
        appupdate.download_asset(
            "https://x/msks.app.zip", folder, cancel=lambda: False
        )
    assert list(folder.iterdir()) == []


def test_a_cancelled_download_raises_and_takes_the_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancel (#1462): a set flag before the first chunk
    raises the named refusal and takes the partial file with
    it."""

    def fake_urlopen(url: str, timeout: float):
        return FakeResponse(b"z" * 10)

    monkeypatch.setattr(appupdate.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(appupdate.UpdateFailure, match="cancelled"):
        appupdate.download_asset(
            "https://x/msks.app.zip", tmp_path, cancel=lambda: True
        )
    assert list(tmp_path.iterdir()) == []


def test_a_transport_failure_names_itself_and_takes_the_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused transport (#1462): the fetch raises the named
    failure with the cause in it and takes the partial file
    with it — the box over the bar shows the message."""

    def fake_urlopen(url: str, timeout: float):
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr(appupdate.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(appupdate.UpdateFailure, match="no route to host"):
        appupdate.download_asset(
            "https://x/msks.app.zip", tmp_path, cancel=lambda: False
        )
    assert list(tmp_path.iterdir()) == []


def test_malformed_asset_entries_read_no_app_zip() -> None:
    """The asset reads' own guards (#1462): a document whose
    assets are not a list, an entry that is not an asset, an
    asset with the right name but no URL word — each reads no
    app zip, the record standing without the route's asset."""
    assert appupdate.app_zip_url({"assets": "no list"}) is None
    assert appupdate.app_zip_url({"assets": ["not an asset"]}) is None
    assert appupdate.one_asset_zip("msks-1.0-macos-arm64.app.zip", 16) is None
    assert appupdate.one_asset_zip("msks-1.0-macos-arm64.app.zip", "") is None
    assert (
        appupdate.one_asset_zip(
            "msks-1.0-macos-arm64.app.zip",
            "https://x/msks-1.0-macos-arm64.app.zip",
        )
        == "https://x/msks-1.0-macos-arm64.app.zip"
    )


def test_a_body_torn_mid_read_answers_the_checks_own_silence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read's silence for a torn body (#1462 review): a
    response that raises ``IncompleteRead`` — an
    ``HTTPException``, neither OSError nor ValueError — answers
    None like every other failure, the arms the model
    download's own catch carries."""

    monkeypatch.setattr(
        appupdate.urllib.request, "urlopen", lambda *a, **k: TornResponse()
    )
    assert appupdate.latest() is None


def test_a_torn_chunked_body_refuses_and_takes_the_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch's refusal for a torn chunked body (#1462
    review): ``IncompleteRead`` out of the stream's read
    answers the named failure — not the raw exception — and
    takes the partial file with it."""

    monkeypatch.setattr(
        appupdate.urllib.request, "urlopen", lambda *a, **k: TornResponse()
    )
    with pytest.raises(appupdate.UpdateFailure, match="IncompleteRead"):
        appupdate.download_asset(
            "https://x/msks.app.zip", tmp_path, cancel=lambda: False
        )
    assert list(tmp_path.iterdir()) == []


def test_a_url_with_no_name_lands_the_fallback_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch's name fallback (#1462 review): a URL whose
    path ends in a slash — no basename to take — lands the
    fixed name, never an empty one."""

    def fake_urlopen(url: str, timeout: float):
        return FakeResponse(b"zip")

    monkeypatch.setattr(appupdate.urllib.request, "urlopen", fake_urlopen)
    path = appupdate.download_asset(
        "https://x/", tmp_path, cancel=lambda: False
    )
    assert path == tmp_path / "msks.app.zip"
    assert path.read_bytes() == b"zip"


def test_the_release_word_drops_control_codes() -> None:
    """The display word's treatment (#1462 review): the tag's
    control codes drop — the API's junk string cannot push
    escape codes into a label, the same rule the version
    pair's word takes."""
    assert appupdate.release_word("v0.16\x1b.0") == "0.16.0"
    assert (
        appupdate.available_line("v0.1\x1b6.0") == "msks 0.16.0 is available"
    )
