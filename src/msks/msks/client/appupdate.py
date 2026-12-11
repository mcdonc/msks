"""The app's own update check (#1462): the latest release this
app's GitHub home serves, read against this app's version word.

The read is one GET on the GitHub releases API: the latest
release's tag and its macOS app zip's download URL, nothing
else asked, nothing else sent — no telemetry crosses, the
request alone. The tag orders against this app's own word
through ``ordering``'s rule (the same rule the version pair's
direction takes, #1461), so a dev marker names the release it
is becoming and the check answers newer only when the release
orders above the app. Every failure the read can meet — no
network, a rate limit, an answer that is not the release
document — is one answer: ``None``, the check's own silence;
the Settings row's word names it, and the window lands
normally.

The download route lands here too, the dictation model
download's own shape: the zip streams into the destination
folder 1 MiB at a time under a ``.part`` name the finished
fetch renames into place, the progress told per chunk, the
cancel asked before each — the same contract
:func:`msks.client.dictate.download_model` carries, the
named failure taking the partial file with it.

Plain data and plain reads, no Qt: the GUI's controller
(:mod:`msks.client.gui.updateapp`) drives the check off-thread
and paints the surfaces; this leaf answers to any caller, the
suite's headless tests among them.
"""

from __future__ import annotations

import http.client
import json
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

from ..spec.version import ordering
from .dictate import DictateFailure, stream_model

#: The latest release's address (#1462): the GitHub API's own
#: document — the tag and the assets the release carries. One
#: GET per launch and one per manual check, nothing else: the
#: check reads no other endpoint.
LATEST_URL = "https://api.github.com/repos/mcdonc/msks/releases/latest"

#: The read's own budget, seconds (#1462): a refused connection
#: answers at once; a slow one holds the check's worker thread
#: alone — the window never waits on the answer.
TIMEOUT_S = 10.0

#: The macOS app asset's own suffix (#1462): the release zip the
#: workflow publishes as ``msks-<version>-macos-arm64.app.zip``
#: (#1453), the one asset the download route fetches.
APP_ZIP_SUFFIX = ".app.zip"


class UpdateFailure(Exception):
    """The download's own refusal; the message is the answer the
    window's box shows."""


class Release:
    """The latest release the API served (#1462): its tag word
    and the macOS app zip's download URL — ``asset`` None while
    the release carries no app zip (a release cut before the
    bundle shipped answers this way today, and the surfaces
    carry the fact without the download button)."""

    def __init__(self, tag: str, asset: str | None) -> None:
        self.tag = tag
        self.asset = asset


def latest() -> Release | None:
    """The latest release, or None for every silent side (#1462):
    the one GET on the API, the answer handed to
    :func:`parse_release`. A transport failure is the check's
    own silence, the Settings row's unavailable word the only
    surface that names it."""
    try:
        with urllib.request.urlopen(LATEST_URL, timeout=TIMEOUT_S) as response:
            body = response.read()
    except OSError, ValueError, http.client.HTTPException:
        # URLError and the socket errors are OSError; the API's
        # own refusals (no releases yet, a rate limit) ride
        # HTTPError, an OSError too; a body torn mid-read raises
        # IncompleteRead, an HTTPException — the model
        # download's own arms.
        return None
    return parse_release(body)


def parse_release(body: bytes) -> Release | None:
    """The release out of the API's answer (#1462): the tag and
    the ``.app.zip`` asset read from the document. An answer
    that is not the release document — bytes that are not JSON,
    a list, a document without a tag, a tag that is not a word
    — answers None, the same silence every failure takes."""
    try:
        document = json.loads(body)
    except ValueError:
        return None
    if not isinstance(document, dict):
        return None
    tag = document.get("tag_name")
    if not isinstance(tag, str) or not tag:
        return None
    return Release(tag, app_zip_url(document))


def app_zip_url(document: dict) -> str | None:
    """The release's macOS app zip, out of the API's answer
    (#1462): the first asset whose name ends in the app zip's
    suffix, its download URL. None when the release carries no
    app zip; a document whose assets are not a list reads the
    same way."""
    assets = document.get("assets")
    if not isinstance(assets, list):
        return None
    for asset in assets:
        url = asset_zip_url(asset)
        if url is not None:
            return url
    return None


def asset_zip_url(asset) -> str | None:
    """One entry's download URL when the entry is the app zip
    (#1462): the name and the URL read together, a non-asset
    entry in the list answering None the same way."""
    if not isinstance(asset, dict):
        return None
    return one_asset_zip(asset.get("name"), asset.get("browser_download_url"))


def one_asset_zip(name, url) -> str | None:
    """One asset's URL when its name is the app zip's own
    (#1462): a name that ends in the suffix beside a URL that
    is a word. Anything else answers None."""
    if not isinstance(name, str) or not name.endswith(APP_ZIP_SUFFIX):
        return None
    if not isinstance(url, str) or not url:
        return None
    return url


def printable_word(word: str) -> str:
    """One remote word with its control codes dropped (#1462) —
    the version pair's own treatment (#852): a junk string from
    the API cannot push escape codes into a label."""
    return "".join(ch for ch in word if ch.isprintable())


def release_word(tag: str) -> str:
    """The release's display word (#1462): the tag with its
    leading ``v`` dropped and its control codes gone — the same
    treatment the version pair's word takes (#852)."""
    word = tag[1:] if tag.startswith("v") else tag
    return printable_word(word)


def url_name(url: str) -> str:
    """The URL's own file name (#1462): the path's last segment,
    the fixed name when the path ends in a slash. A URL the
    parser refuses — a malformed IPv6 literal — answers the
    check's named failure, never a raw one: the fetch's
    failures are its own class, the parser's junk the same."""
    try:
        return urlparse(url).path.rsplit("/", 1)[-1] or "msks.app.zip"
    except ValueError as exc:
        raise UpdateFailure(f"download failed: {exc}") from exc


def newer(tag: str, mine: str) -> bool:
    """Whether the release orders above this app's own word
    (#1462): ``ordering``'s own rule, the one the version pair's
    direction takes — equal words and a release below the app
    both answer False, and a dev marker names the release it is
    becoming."""
    return ordering(tag) > ordering(mine)


def available_line(tag: str) -> str:
    """The banner's line and the Settings row's word while a
    newer release stands (#1462): the release's word in the
    app's own name."""
    return f"msks {release_word(tag)} is available"


def current_line(tag: str, mine: str) -> str:
    """The Settings row's word while no newer release stands
    (#1462): both words named, the app's beside the latest
    release's."""
    return (
        f"no newer release: the latest is {release_word(tag)}, "
        f"this app runs {mine}"
    )


#: The Settings row's word while the check is out (#1462): the
#: read is on its way, nothing to show yet.
CHECKING = "checking for a newer release…"

#: The Settings row's word when the check could not answer
#: (#1462): offline, rate-limited, or an answer that is not the
#: release document — one word for every silent side, the row
#: the only surface that names it.
UNAVAILABLE = "the check was unavailable"


def row_word(record: Release | None, out: bool, mine: str) -> str:
    """The Settings row's word for the check's standing state
    (#1462): the checking word while a read is out, the
    unavailable word for the check's silence, and the pair's
    own word for a record — current when no newer release
    stands, available when one does."""
    if out:
        return CHECKING
    if record is None:
        return UNAVAILABLE
    if newer(record.tag, mine):
        return available_line(record.tag)
    return current_line(record.tag, mine)


def download_asset(
    url: str,
    folder: Path,
    progress: Callable[[int, int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> Path:
    """Fetch the release's app zip into *folder* (#1462), 1 MiB
    at a time under a ``.part`` name the finished download
    renames into place — a torn download never reads as a
    present zip. ``progress(done, total)`` hears each chunk
    (the total is 0 when the server names none); ``cancel``
    answering True abandons the download and raises
    :class:`UpdateFailure`, which every failure path raises,
    the partial file gone with it. The file's name is the
    URL's own (``msks-<version>-macos-arm64.app.zip``, the
    release asset's name)."""
    dest = folder / url_name(url)
    part = dest.with_name(dest.name + ".part")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(url, timeout=60) as response:
            stream_asset(response, part, progress, cancel)
        part.replace(dest)
    except UpdateFailure:
        part.unlink(missing_ok=True)
        raise
    except (OSError, ValueError, http.client.HTTPException) as exc:
        # The transport's own failures — URLError and the socket
        # errors are OSError, a body torn mid-read an
        # HTTPException — and a replace onto a name the URL
        # misnames (a directory) an OSError: each takes the
        # partial file with it and names itself through the
        # check's failure class.
        part.unlink(missing_ok=True)
        raise UpdateFailure(f"download failed: {exc}") from exc
    return dest


def stream_asset(response, part: Path, progress, cancel) -> None:
    """The response's body into *part* (#1462): the model
    download's own stream —
    :func:`msks.client.dictate.stream_model`, one helper over
    both downloads, its chunking, its progress, its cancel, and
    its torn-body rule — with its refusal translated into this
    check's own failure class, so the caller's catch stays one
    class wide."""
    try:
        stream_model(response, part, progress, cancel)
    except DictateFailure as exc:
        raise UpdateFailure(str(exc)) from exc
