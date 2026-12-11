"""The app's own update surfaces (#1462): the controller, the
listing's banner, the Settings row, and the download route.

The controller tests drive the real off-thread check over a
faked read (the suite's seam) and pin the contract the issue
names: the launch check lands its answer, no second flight
leaves while one stands, a manual check clears a dismissal,
and every failure answers the check's own silence. The banner
and row tests build the widgets offscreen and drive their
slots directly, the house GUI-suite way. The route tests run
the flight over a faked fetch — the zip landing, the reveal,
the failure naming itself — and the seat tests pin the
window-path gates: the platform, the bundle, and the wiring
that seats each fresh tree's surfaces.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6", reason="the window needs the binding")

from msks.client import appupdate as leaf  # noqa: E402
from msks.client.appupdate import Release  # noqa: E402
from msks.client.gui import skew, updateapp  # noqa: E402
from PySide6 import QtWidgets  # noqa: E402
from test_gui_dictatepill import controller, launched  # noqa: E402
from test_gui_dictatepill import qt as qt  # noqa: E402

#: The newer release the fakes serve (#1462): one tag above the
#: pinned app word, the app zip among its assets.
RECORD = Release("v0.16.0", "https://x/msks-0.16.0-macos-arm64.app.zip")

#: The release without the app zip (#1462): a release cut
#: before the bundle shipped.
BARE = Release("v0.16.0", None)


@pytest.fixture
def pin_version(monkeypatch: pytest.MonkeyPatch):
    """The app's own version word pinned for a test's span —
    the leaf reads its module global, the suite's seam."""

    def pin(word: str) -> None:
        monkeypatch.setattr(skew, "__version__", word)

    yield pin


def spin(qt, ms: int, until=None) -> None:
    """Turn the event loop for ``ms``, stopping early once
    ``until()`` answers True — the flight's queued signals
    deliver on the turns."""
    deadline = time.monotonic() + ms / 1000
    while time.monotonic() < deadline:
        qt.app.processEvents()
        if until is not None and until():
            return
        time.sleep(0.01)
    qt.app.processEvents()


@pytest.fixture
def boxes(monkeypatch: pytest.MonkeyPatch):
    """Every warning box the route shows, recorded — the box
    never opens in the suite."""
    shown: list[tuple] = []
    monkeypatch.setattr(
        QtWidgets.QMessageBox, "warning", lambda *a: shown.append(a)
    )
    return shown


# --- the controller -----------------------------------------------------


def test_the_launch_check_lands_its_answer(
    qt, monkeypatch: pytest.MonkeyPatch, pin_version
) -> None:
    """The launch check (#1462): the read runs off-thread and
    its answer lands on the controller — the record standing
    for the surfaces a later tree seats, the signal carrying
    it to the surfaces already seated."""
    pin_version("0.15.2")
    monkeypatch.setattr(updateapp, "latest", lambda: RECORD)
    controller = updateapp.AppUpdate()
    answers: list = []
    controller.landed.connect(answers.append)
    assert not controller.out  # nothing leaves until the ask
    controller.check()
    spin(qt, 2000, until=lambda: answers == [RECORD])
    assert controller.release is RECORD
    assert answers == [RECORD]


def test_no_second_flight_while_one_stands(
    qt, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one-flight rule (#1462): a check asked while one
    stands starts nothing — the one answer lands for both
    asks, the read asked once."""
    gate = threading.Event()
    asks: list[int] = []

    def gated() -> Release | None:
        asks.append(1)
        gate.wait(5)
        return RECORD

    monkeypatch.setattr(updateapp, "latest", gated)
    controller = updateapp.AppUpdate()
    controller.check()
    controller.check()
    controller.check(manual=True)
    gate.set()
    spin(qt, 2000, until=lambda: not controller.out)
    assert len(asks) == 1
    assert controller.release is RECORD


def test_every_failure_answers_the_checks_own_silence(
    qt, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The silence (#1462): the leaf's None and a body that
    raises both land None — the row's unavailable word the only
    surface that names it, and the controller never strands the
    row on its checking word."""

    def broken() -> Release | None:
        raise TypeError("the read broke")

    monkeypatch.setattr(updateapp, "latest", broken)
    controller = updateapp.AppUpdate()
    answers: list = []
    controller.landed.connect(answers.append)
    controller.check()
    # the outcome, not the out flag: the worker clears ``out``
    # before its emit, and the queued signal delivers on the
    # loop's turns — a loaded runner can exit the out-wait
    # before the answer crosses (the CI flake this pinned).
    spin(qt, 2000, until=lambda: answers == [None])
    assert controller.release is None
    assert answers == [None]


def test_a_manual_check_clears_the_dismissal(qt, monkeypatch) -> None:
    """The manual ask (#1462): the Settings button's check
    clears a standing dismissal, so its fresh answer stands the
    banner again — the launch check's plain call never
    does."""
    monkeypatch.setattr(updateapp, "latest", lambda: RECORD)
    controller = updateapp.AppUpdate()
    controller.check()
    spin(qt, 2000, until=lambda: not controller.out)
    controller.dismissed = True
    controller.check()  # the launch shape: the dismissal holds
    assert controller.dismissed
    controller.check(manual=True)
    assert not controller.dismissed


def test_a_record_whose_tag_moved_clears_the_fetched_zip(
    qt, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetched zip's state (#1462): a record whose tag moved
    — a newer release landed after a download — clears it, so
    the fresh banner's note never names a zip the new release
    replaced; the same tag's re-answer keeps it."""
    monkeypatch.setattr(updateapp, "latest", lambda: RECORD)
    controller = updateapp.AppUpdate()
    controller.check()
    spin(qt, 2000, until=lambda: not controller.out)
    controller.fetched = Path("/Downloads/msks.zip")
    landed: list = []
    controller.landed.connect(landed.append)
    fresh = Release("v0.17.0", "https://x/msks-0.17.0-macos-arm64.app.zip")
    monkeypatch.setattr(updateapp, "latest", lambda: fresh)
    controller.check()
    spin(qt, 2000, until=lambda: not controller.out)
    assert controller.fetched is None
    # the same tag again: the zip stands
    controller.fetched = Path("/Downloads/msks.zip")
    monkeypatch.setattr(updateapp, "latest", lambda: fresh)
    controller.check()
    spin(qt, 2000, until=lambda: not controller.out)
    assert controller.fetched == Path("/Downloads/msks.zip")


# --- the banner ---------------------------------------------------------


@pytest.fixture
def banner(qt, pin_version) -> updateapp.UpdateBanner:
    """One banner over a controller whose standing record is
    the newer release, the app's word pinned below it."""
    pin_version("0.15.2")
    controller = updateapp.AppUpdate()
    controller.release = RECORD
    return updateapp.UpdateBanner(controller)


def test_the_banner_names_the_release_and_the_route(banner) -> None:
    """The banner (#1462): the line names the release, the note
    says what the download does — the Downloads folder, the
    drag over the old app, the Gatekeeper wall the new bundle
    shows once — and **Download** stands beside the line."""
    assert not banner.isHidden()
    assert banner.line.text() == "msks 0.16.0 is available"
    assert "Downloads folder" in banner.note.text()
    assert "Drag it over the old msks.app" in banner.note.text()
    assert "Gatekeeper" in banner.note.text()
    assert not banner.download.isHidden()
    assert banner.download.text() == "Download"


def test_no_banner_while_the_pair_is_current_or_silent(
    qt, pin_version
) -> None:
    """The banner's gate (#1462): no record, a record at or
    below this app's own word, or the check's silence — the
    banner stands hidden, the row the only surface."""
    pin_version("0.15.2")
    for release in (
        None,
        Release("v0.15.2", "https://x/msks.app.zip"),
        Release("v0.15.1", "https://x/msks.app.zip"),
    ):
        controller = updateapp.AppUpdate()
        controller.release = release
        row = updateapp.UpdateBanner(controller)
        assert row.isHidden(), release


def test_no_download_button_without_an_app_zip(qt, pin_version) -> None:
    """A release without the app zip (#1462): the line stands,
    the route's button does not — a release cut before the
    bundle shipped carries nothing to fetch."""
    pin_version("0.15.2")
    controller = updateapp.AppUpdate()
    controller.release = BARE
    row = updateapp.UpdateBanner(controller)
    assert not row.isHidden()
    assert row.download.isHidden()


def test_the_dismissal_hides_and_holds_through_a_fresh_banner(banner) -> None:
    """The dismiss glyph (#1462): the banner hides and the
    dismissal holds on the controller — a re-dial's fresh
    banner reads it and stays down."""
    banner.dismissed()
    assert banner.isHidden()
    assert banner.controller.dismissed
    fresh = updateapp.UpdateBanner(banner.controller)
    assert fresh.isHidden()


def test_a_fetched_zip_names_itself_in_the_note(qt, pin_version) -> None:
    """The fetched note (#1462): once a download landed, the
    note names the zip in the Downloads folder — the file the
    reveal selected and the drag wants."""
    pin_version("0.15.2")
    controller = updateapp.AppUpdate()
    controller.release = RECORD
    row = updateapp.UpdateBanner(controller)
    controller.fetched = Path("/Downloads/msks-0.16.0-macos-arm64.app.zip")
    controller.downloaded.emit(controller.fetched)
    assert (
        "msks-0.16.0-macos-arm64.app.zip is in your Downloads folder"
        in row.note.text()
    )


def test_a_manual_answer_stands_the_dismissed_banner_again(
    qt, monkeypatch: pytest.MonkeyPatch, pin_version
) -> None:
    """The banner's return (#1462): a dismissed banner stands
    again when a manual check's fresh answer lands — the check
    the operator asked for is the offer's own way back."""
    pin_version("0.15.2")
    monkeypatch.setattr(updateapp, "latest", lambda: RECORD)
    controller = updateapp.AppUpdate()
    controller.check()
    spin(qt, 2000, until=lambda: not controller.out)
    row = updateapp.UpdateBanner(controller)
    row.dismissed()
    assert row.isHidden()
    controller.check(manual=True)
    spin(qt, 2000, until=lambda: not row.isHidden())
    assert not row.isHidden()


def test_the_download_click_guards_the_record(
    qt, pin_version, monkeypatch
) -> None:
    """The banner's Download click (#1462): no standing record
    or a record without the app zip answers nothing — the
    button stands hidden for both, and the slot keeps its own
    guard; a standing record runs the route over this banner's
    window."""
    pin_version("0.15.2")
    runs: list[tuple] = []
    monkeypatch.setattr(updateapp, "run_download", lambda *a: runs.append(a))
    controller = updateapp.AppUpdate()
    banner = updateapp.UpdateBanner(controller)
    controller.release = None
    banner.ask_download()
    controller.release = BARE
    banner.ask_download()
    assert runs == []
    controller.release = RECORD
    banner.ask_download()
    assert len(runs) == 1
    assert runs[0][1] is controller
    assert runs[0][2] is RECORD


# --- the seat and the wiring ---------------------------------------------


class FakeListing(QtWidgets.QWidget):
    """The listing's stand-in for the seat: a widget with the
    layout the banner rides in."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        QtWidgets.QVBoxLayout(self)


def test_the_seat_gates_on_the_platform_and_the_bundle(
    qt, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The window path's gates (#1462): the macOS app bundle
    alone — every other platform and a pip-installed client seat
    nothing, the tree holding no controller and no check."""
    window = QtWidgets.QMainWindow()
    gate = threading.Event()

    def gated() -> Release | None:
        gate.wait(5)
        return RECORD

    monkeypatch.setattr(updateapp, "latest", gated)
    monkeypatch.setattr(sys, "platform", "linux")
    tree: dict = {}
    updateapp.seat_app_update(window, tree)
    assert tree == {}
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(updateapp, "bundle_contents", lambda: None)
    updateapp.seat_app_update(window, tree)
    assert tree == {}
    monkeypatch.setattr(
        updateapp, "bundle_contents", lambda: Path("/Applications/msks.app")
    )
    updateapp.seat_app_update(window, tree)
    assert isinstance(tree["release"], updateapp.AppUpdate)
    assert tree["release"].out  # the launch check left at once
    gate.set()
    spin(qt, 2000, until=lambda: not tree["release"].out)


def test_the_seat_seats_the_banner_and_the_settings_row(
    qt, monkeypatch: pytest.MonkeyPatch, pin_version
) -> None:
    """The landing's seat (#1462): the banner rides the
    listing's layout as its first row, and the Settings page's
    release row and Check button stand painted from the
    controller's standing answer — an answer that landed before
    the tree paints at once."""
    pin_version("0.15.2")
    monkeypatch.setattr(sys, "platform", "darwin")
    conf = launched(qt)
    held, _fake = controller(qt, conf.doc)
    from msks.client.gui import settingspage

    page = settingspage.SettingsPage(held, conf)
    tree = {"settings": page}
    listing = FakeListing()
    shell = SimpleNamespace(listing=listing)
    seat = updateapp.AppUpdate()
    seat.release = RECORD
    seat.seat(shell, tree)
    layout = listing.layout()
    assert layout is not None
    standing = layout.itemAt(0)
    assert standing is not None
    assert standing.widget() is seat.banner
    assert page.release is not None
    assert page.check_button is not None
    assert not page.release.isHidden()
    assert not page.check_button.isHidden()
    assert page.release.text() == "msks 0.16.0 is available"


def test_wire_tree_applies_the_release_seat(monkeypatch) -> None:
    """The landing's wiring (#1462): a tree whose controller
    stands seats it with each fresh shell and the tree; a tree
    without one wires nothing."""
    from msks.client.gui import app as gui_app

    seated: list[tuple] = []

    class StubRelease:
        def seat(self, shell, tree) -> None:
            seated.append((shell, tree))

    listing = SimpleNamespace(
        host_presets=lambda rows: None,
        connection_picked=SimpleNamespace(connect=lambda fn: None),
    )
    shell = SimpleNamespace(
        listing=listing,
        hub=object(),
        detail=SimpleNamespace(
            chrome_hidden=SimpleNamespace(connect=lambda fn: None)
        ),
    )
    tabs = SimpleNamespace(set_bar_hidden=lambda hidden: None)
    unlock = SimpleNamespace(retarget=lambda *a: None)
    bridge = SimpleNamespace(stop=lambda: None)

    class StubConnections:
        def presets(self):
            return []

    stub = StubRelease()
    tree = {"release": stub}
    gui_app.wire_tree(
        shell,
        tabs,
        None,
        bridge,
        StubConnections(),
        lambda *a: None,
        unlock,
        tree,
    )
    assert seated == [(shell, tree)]
    gui_app.wire_tree(
        shell,
        tabs,
        None,
        bridge,
        StubConnections(),
        lambda *a: None,
        unlock,
        {},
    )
    assert seated == [(shell, tree)]


# --- the Settings row ----------------------------------------------------


@pytest.fixture
def page(qt, monkeypatch: pytest.MonkeyPatch, pin_version):
    """The Settings page on a Mac, the app's own version
    pinned below the served release."""
    from msks.client.gui import settingspage

    pin_version("0.15.2")
    monkeypatch.setattr(sys, "platform", "darwin")
    conf = launched(qt)
    held, _fake = controller(qt, conf.doc)
    return settingspage.SettingsPage(held, conf)


class FakeController:
    """The controller's stand-in for the row's states: the
    standing record and flight, and the manual asks
    recorded."""

    def __init__(self, release=None, out: bool = False) -> None:
        self.release = release
        self.out = out
        self.asks: list[bool] = []
        self.landed = SimpleNamespace(connect=lambda slot: None)

    def check(self, *, manual: bool = False) -> None:
        self.asks.append(manual)


def test_the_row_stands_only_where_the_controller_seats_it(page) -> None:
    """The row's gate (#1462): on a Mac the row and its Check
    button build hidden — the bundle's window path seats them —
    and nothing lands before the seat."""
    assert page.release is not None
    assert page.release.isHidden()
    assert page.check_button is not None
    assert page.check_button.isHidden()


def test_no_row_elsewhere(qt, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every other platform's page (#1462): the row and the
    button never seat — the app's own update is the macOS
    app's alone."""
    from msks.client.gui import settingspage

    monkeypatch.setattr(sys, "platform", "linux")
    conf = launched(qt)
    held, _fake = controller(qt, conf.doc)
    other = settingspage.SettingsPage(held, conf)
    assert other.release is None
    assert other.check_button is None


def test_the_row_carries_each_states_word(page) -> None:
    """The row's words (#1462): the checking word while a read
    is out, the unavailable word for the check's silence, the
    current pair when no newer release stands, the available
    line when one does."""
    page.seat_release(FakeController(out=True))
    assert page.release.text() == "checking for a newer release…"
    page.seat_release(FakeController(release=None))
    assert page.release.text() == "the check was unavailable"
    page.seat_release(FakeController(release=RECORD))
    assert page.release.text() == "msks 0.16.0 is available"
    page.seat_release(
        FakeController(release=Release("v0.15.1", "https://x/msks.zip"))
    )
    assert page.release.text() == (
        "no newer release: the latest is 0.15.1, this app runs 0.15.2"
    )


def test_the_check_button_reruns_the_manual_check(page) -> None:
    """The Check button (#1462): the row takes its checking word
    at once and the controller re-runs the read as a manual ask
    — the ask that clears a dismissal."""
    fake = FakeController(release=RECORD)
    page.seat_release(fake)
    page.check_button.click()
    assert page.release.text() == "checking for a newer release…"
    assert fake.asks == [True]


def test_the_real_answers_word_lands_on_the_row(
    qt, monkeypatch: pytest.MonkeyPatch, page
) -> None:
    """The wired row (#1462): the controller's answer crosses
    the signal and paints the row — the launch check's own
    arc, the faked read under it."""
    monkeypatch.setattr(updateapp, "latest", lambda: RECORD)
    seat = updateapp.AppUpdate()
    page.seat_release(seat)
    assert page.release.text() == "the check was unavailable"
    seat.check()
    spin(
        qt,
        2000,
        until=lambda: page.release.text() == "msks 0.16.0 is available",
    )
    assert page.release.text() == "msks 0.16.0 is available"


def test_the_route_lands_in_the_users_own_folder() -> None:
    """The route's destination (#1462): the user's Downloads
    folder, the place a browser would put the zip."""
    assert updateapp.downloads_root() == Path.home() / "Downloads"


def test_the_reveal_is_best_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Finder reveal (#1462): the platform's own ``open -R``
    over the landed zip — and a refusal is the probe's own
    silence, the banner's note already naming the folder."""
    ran: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        ran.append(argv)
        return None

    monkeypatch.setattr(updateapp.subprocess, "run", fake_run)
    updateapp.reveal(Path("/Downloads/msks.app.zip"))
    assert ran == [["open", "-R", "/Downloads/msks.app.zip"]]

    def broken_run(argv, **_kwargs):
        raise OSError("no open on the path")

    monkeypatch.setattr(updateapp.subprocess, "run", broken_run)
    updateapp.reveal(Path("/Downloads/msks.app.zip"))  # no raise


# --- the download route --------------------------------------------------


@pytest.fixture
def route(qt, monkeypatch: pytest.MonkeyPatch, pin_version):
    """The route over the faked seams: the folder, the fetch,
    the reveal, and the boxes — every landing recorded."""
    pin_version("0.15.2")
    folder = qt.tmp / "Downloads"
    fetched: list[Path] = []
    asks: list[tuple[str, Path]] = []

    def fake_download(
        url: str,
        where: Path,
        progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> Path:
        asks.append((url, where))
        where.mkdir(parents=True, exist_ok=True)
        path = where / "msks-0.16.0-macos-arm64.app.zip"
        path.write_bytes(b"zip")
        if progress is not None:
            progress(3, 3)
        return path

    monkeypatch.setattr(updateapp, "downloads_root", lambda: folder)
    monkeypatch.setattr(updateapp, "download_asset", fake_download)
    monkeypatch.setattr(updateapp, "reveal", fetched.append)
    return SimpleNamespace(
        folder=folder, fetched=fetched, asks=asks, parent=QtWidgets.QWidget()
    )


def test_the_route_lands_the_zip_and_reveals_it(qt, route, boxes) -> None:
    """The download route (#1462): the release's app zip into
    the Downloads folder, revealed in Finder, the controller
    remembering it — and no box over the landing."""
    seat = updateapp.AppUpdate()
    updateapp.run_download(route.parent, seat, RECORD)
    spin(qt, 2000, until=lambda: seat.fetched is not None)
    path = route.folder / "msks-0.16.0-macos-arm64.app.zip"
    assert seat.fetched == path
    assert route.fetched == [path]
    assert route.asks == [
        ("https://x/msks-0.16.0-macos-arm64.app.zip", route.folder)
    ]
    assert boxes == []


def test_a_failed_route_names_itself_and_leaves_the_button(
    qt, route, monkeypatch: pytest.MonkeyPatch, boxes
) -> None:
    """The route's refusal (#1462): a fetch that fails names
    itself in the box — the failure's own message — and lands
    no zip, the banner's button standing for another try."""
    from msks.client.appupdate import UpdateFailure

    def broken(url, where, progress=None, cancel=None) -> Path:
        raise UpdateFailure("download failed: no route to host")

    monkeypatch.setattr(updateapp, "download_asset", broken)
    seat = updateapp.AppUpdate()
    updateapp.run_download(route.parent, seat, RECORD)
    spin(qt, 2000, until=lambda: boxes)
    assert boxes[0][1] == updateapp.TITLE
    assert (
        "The download did not finish: download failed: no route to host"
        in boxes[0][2]
    )
    assert seat.fetched is None


def test_the_cancel_flag_crosses_to_the_worker(
    qt, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The flight's cancel (#1462): the bar's Cancel sets the
    flag the worker reads before its next chunk — the named
    refusal lands as the flight's answer, no zip fetched, the
    box over the bar naming the cancel the operator asked
    for."""
    gate = threading.Event()
    monkeypatch.setattr(updateapp, "downloads_root", lambda: qt.tmp)

    def gated(
        url: str,
        where: Path,
        progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> Path:
        gate.wait(5)
        if cancel is not None and cancel():
            from msks.client.appupdate import UpdateFailure

            raise UpdateFailure("download cancelled")
        return where / "msks.zip"

    monkeypatch.setattr(updateapp, "download_asset", gated)
    flight = updateapp.AssetFlight()
    answers: list[tuple[bool, str]] = []
    flight.finished.connect(lambda ok, error: answers.append((ok, error)))
    flight.start("https://x/msks.app.zip")
    flight.abandon()
    gate.set()
    spin(qt, 2000, until=lambda: answers)
    assert answers == [(False, "download cancelled")]
    assert flight.dest is None


def test_a_second_start_while_one_flies_starts_nothing(
    qt, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The flight's own one-flight rule (#1462): a start asked
    while a worker stands changes nothing — the one worker
    finishes, the read asked once."""
    gate = threading.Event()
    asks: list[str] = []
    monkeypatch.setattr(updateapp, "downloads_root", lambda: qt.tmp)

    def gated(
        url: str,
        where: Path,
        progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> Path:
        asks.append(url)
        gate.wait(5)
        return where / "msks.zip"

    monkeypatch.setattr(updateapp, "download_asset", gated)
    flight = updateapp.AssetFlight()
    flight.start("https://x/msks.app.zip")
    first = flight.worker
    flight.start("https://x/msks.app.zip")
    assert flight.worker is first
    gate.set()
    spin(
        qt,
        2000,
        until=lambda: (
            flight.worker is not None and not flight.worker.is_alive()
        ),
    )
    assert asks == ["https://x/msks.app.zip"]
    assert flight.dest == qt.tmp / "msks.zip"


def test_a_raising_fetch_names_itself(
    qt, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker that raises past the named failure (#1462):
    the bare exception is named in the flight's answer — the
    box must not hang on its bar because the thread died."""
    monkeypatch.setattr(updateapp, "downloads_root", lambda: qt.tmp)

    def broken(
        url: str,
        where: Path,
        progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> Path:
        raise TypeError("the fetch broke")

    monkeypatch.setattr(updateapp, "download_asset", broken)
    flight = updateapp.AssetFlight()
    answers: list[tuple[bool, str]] = []
    flight.finished.connect(lambda ok, error: answers.append((ok, error)))
    flight.start("https://x/msks.app.zip")
    spin(qt, 2000, until=lambda: answers)
    assert answers == [(False, "TypeError: the fetch broke")]


def test_a_seat_without_a_settings_page_seats_the_banner_alone(
    qt, pin_version
) -> None:
    """The seat's page arm (#1462): a tree without a Settings
    page — the landing wires one before the settings tab joins
    — seats the banner alone and wires nothing else."""
    pin_version("0.15.2")
    listing = FakeListing()
    shell = SimpleNamespace(listing=listing)
    seat = updateapp.AppUpdate()
    seat.release = RECORD
    seat.seat(shell, {})
    layout = listing.layout()
    assert layout is not None
    standing = layout.itemAt(0)
    assert standing is not None
    banner = standing.widget()
    assert banner is not None
    assert banner is seat.banner
    assert not banner.isHidden()


def test_a_second_click_while_one_flight_flies_starts_nothing(
    qt, monkeypatch: pytest.MonkeyPatch, pin_version
) -> None:
    """The route's one-flight hold (#1462 review): a second
    Download click — the impatient double-click among them —
    starts no second flight over the same ``.part`` file (two
    workers would corrupt the zip and report success). The
    button disarms for the span and re-arms when the flight
    ends, a failure leaving the retry standing; a fresh banner
    over a standing flight reads the hold."""
    pin_version("0.15.2")
    gate = threading.Event()
    asks: list[str] = []
    folder = qt.tmp / "Downloads"
    monkeypatch.setattr(updateapp, "downloads_root", lambda: folder)
    monkeypatch.setattr(updateapp, "reveal", lambda path: None)

    def gated(
        url: str,
        where: Path,
        progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> Path:
        asks.append(url)
        gate.wait(5)
        where.mkdir(parents=True, exist_ok=True)
        path = where / "msks-0.16.0-macos-arm64.app.zip"
        path.write_bytes(b"zip")
        return path

    monkeypatch.setattr(updateapp, "download_asset", gated)
    seat = updateapp.AppUpdate()
    seat.release = RECORD
    banner = updateapp.UpdateBanner(seat)
    assert banner.download.isEnabled()
    banner.ask_download()
    assert not banner.download.isEnabled()  # the click disarmed it
    banner.ask_download()  # the double-click's second half
    assert seat.fetching
    fresh = updateapp.UpdateBanner(seat)  # a re-dial's banner mid-flight
    assert not fresh.download.isEnabled()
    gate.set()
    spin(qt, 2000, until=lambda: seat.fetched is not None)
    assert asks == ["https://x/msks-0.16.0-macos-arm64.app.zip"]
    assert not seat.fetching
    assert banner.download.isEnabled()  # the landing re-armed it
    assert fresh.download.isEnabled()  # the shared signal reached both


def test_a_failed_flight_releases_the_hold(
    qt, monkeypatch: pytest.MonkeyPatch, pin_version, boxes
) -> None:
    """The hold's release on a refusal (#1462 review): a
    flight that fails ends the hold too — the banner's retry
    button re-arms beside the box that names the failure."""
    pin_version("0.15.2")
    monkeypatch.setattr(updateapp, "downloads_root", lambda: qt.tmp)
    from msks.client.appupdate import UpdateFailure

    def broken(
        url: str,
        where: Path,
        progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> Path:
        raise UpdateFailure("download failed: no route")

    monkeypatch.setattr(updateapp, "download_asset", broken)
    seat = updateapp.AppUpdate()
    seat.release = RECORD
    banner = updateapp.UpdateBanner(seat)
    banner.ask_download()
    spin(qt, 2000, until=lambda: boxes)
    assert not seat.fetching
    assert banner.download.isEnabled()


def test_the_fetched_note_drops_the_names_control_codes(
    qt, pin_version
) -> None:
    """The fetched note's name (#1462 delta review): the landed
    zip's own name through the printable word — the URL's
    basename is a remote word, the same treatment the tag
    takes."""
    pin_version("0.15.2")
    controller = updateapp.AppUpdate()
    controller.release = RECORD
    banner = updateapp.UpdateBanner(controller)
    controller.fetched = Path("/Downloads/msks-\x1b.app.zip")
    controller.downloaded.emit(controller.fetched)
    assert "msks-.app.zip is in your Downloads folder" in banner.note.text()
    assert "\x1b" not in banner.note.text()


def test_a_url_the_parser_refuses_answers_the_named_failure(
    tmp_path: Path,
) -> None:
    """The fetch's name read (#1462 delta review): a URL the
    parser refuses — a malformed IPv6 literal — answers the
    check's named failure, never the raw one; no partial file
    stands."""
    with pytest.raises(leaf.UpdateFailure, match="Invalid IPv6"):
        leaf.download_asset("http://[", tmp_path, cancel=lambda: False)
    assert list(tmp_path.iterdir()) == []
