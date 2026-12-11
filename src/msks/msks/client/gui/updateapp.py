"""The app's own update surfaces (#1462): the controller the
window path seats, the listing's banner, and the download
route.

The controller (:class:`AppUpdate`) stands over the window's
whole life: the launch check starts with it — off-thread,
before the first tree lands — and the Settings page's
**Check for updates…** button re-runs it. Every answer crosses
as ``landed(record)``: a record whose tag orders above this
app's own word stands the banner, None is the check's own
silence and the Settings row's unavailable word alone names
it. The banner (:class:`UpdateBanner`) is the tree's own
widget, seated at the listing's top by each landing — the
window path's install, the menubar's own shape: the listing
module owns nothing of the check, and a dismissal the operator
made survives a re-dial's fresh banner. The download route is
the engines download's own shape
(:mod:`.dictationsetup`): the progress bar with Cancel, the
zip into the user's Downloads folder, the reveal in Finder,
and a failure that names itself in a box.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time, and the
window path loads it after the guards.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

from PySide6 import QtCore, QtWidgets

from ..appupdate import (
    Release,
    UpdateFailure,
    available_line,
    download_asset,
    latest,
    newer,
    printable_word,
)
from ..hostsetup_macos.appflow import bundle_contents
from .downloadbar import close_bar, seat_bar
from .skew import app_version

#: The banner's note under the line (#1462): what the download
#: does and the Gatekeeper step it repeats — every build
#: carries a fresh ad-hoc signature, so the new bundle shows
#: the wall the first install showed.
NOTE = (
    "The download lands in your Downloads folder. Drag it over the old "
    "msks.app in Applications. Gatekeeper's wall shows once for the new "
    "bundle too: every build carries a fresh ad-hoc signature."
)

#: The banner's note once the zip stands in the Downloads
#: folder (#1462): the file named, the drag and the Gatekeeper
#: step it names.
FETCHED_NOTE = (
    "{name} is in your Downloads folder. Drag it over the old msks.app "
    "in Applications. Gatekeeper's wall shows once for the new bundle "
    "too: every build carries a fresh ad-hoc signature."
)

#: The banner's Download button (#1462).
DOWNLOAD_TEXT = "Download"

#: The banner's dismiss glyph (#1462): the row's own way down,
#: a dismissal that holds until a manual check re-answers.
DISMISS_TEXT = "✕"

#: The dismiss glyph's tooltip (#1462).
DISMISS_TIP = "hide the update banner"

#: The download route's own title (#1462): the progress bar's
#: and the failure box's.
TITLE = "Download the new msks.app"

#: The progress bar's line (#1462).
PROGRESS_LINE = "Downloading the new msks.app…"

#: The failure box's line (#1462): the download's own refusal,
#: the banner's button left standing for another try.
FAILED_LINE = "The download did not finish: {error}"


class AppUpdate(QtCore.QObject):
    """The app's own update state (#1462): one controller over
    the window's whole life. The launch check starts with the
    controller — off-thread, before the first tree lands — and
    the Settings page's **Check for updates…** button re-runs
    it; no second flight leaves while one stands. Every answer
    crosses as ``landed(record)``: None is the check's own
    silence (offline, refused, an answer that is not the
    release document), the Settings row's word alone naming it.
    A record that orders above this app's own word stands the
    listing's banner; a dismissal holds until a manual check
    re-answers. A finished download crosses as
    ``downloaded(path)`` — the banner's note names where the
    zip landed, and the controller remembers it for the next
    tree's banner.
    """

    #: One check's answer landed (#1462): the Release record, or
    #: None for the check's own silence.
    landed = QtCore.Signal(object)

    #: The download landed (#1462): the zip's path.
    downloaded = QtCore.Signal(object)

    #: The download route's state crossed (#1462): True while a
    #: flight stands, False when it ends either way — the banner
    #: disarms its button for the span, so a second click (an
    #: impatient double-click among them) starts no second
    #: flight over the same ``.part`` file.
    downloading = QtCore.Signal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        #: Whether the download route's flight stands (#1462):
        #: one flight over the zip at a time, the hold surviving
        #: a re-dial's fresh banner.
        self.fetching = False
        #: The standing record (#1462): None before the first
        #: answer and for every silent one.
        self.release: Release | None = None
        #: Whether a check is out.
        self.out = False
        #: The dismissal's hold (#1462): a fresh tree's banner
        #: reads it and stays down; a manual check clears it.
        self.dismissed = False
        #: Where a finished download landed (#1462): the banner's
        #: note names it; a record whose tag moved clears it.
        self.fetched: Path | None = None
        #: The seated tree's banner (#1462): each landing builds
        #: a fresh one; the tree's destruction takes it and
        #: severs its connections.
        self.banner: UpdateBanner | None = None

    def check(self, *, manual: bool = False) -> None:
        """Run the read (#1462): the launch check's plain call,
        the Settings button's manual one — a manual check clears
        the dismissal, so its fresh answer stands the banner
        again. A flight already out starts nothing: the one
        answer lands for both asks — and a manual ask clears the
        dismissal even then, its in-flight answer standing the
        banner again."""
        if manual:
            self.dismissed = False
        if self.out:
            return
        self.out = True
        threading.Thread(target=self.read, daemon=True).start()

    def read(self) -> None:
        """The worker's body (#1462): the leaf's read, the answer
        crossing whatever the thread met — the leaf's own silence
        and an internal error both answer None, so a raising body
        never strands the row on its checking word. The state
        lands before the queued signal delivers it, so the
        surfaces read one consistent record."""
        try:
            record = latest()
        except Exception:  # a fire-and-forget flight: the answer
            # must cross whatever the body raised — None is the
            # honest one, the row's unavailable word.
            record = None
        previous = self.release
        self.release = record
        self.out = False
        if previous is None or record is None or record.tag != previous.tag:
            self.fetched = None
        self.landed.emit(record)

    def seat(self, shell, tree: dict) -> None:
        """A landed tree's surfaces (#1462): a fresh banner at
        the listing's top, and the Settings page's release row
        and Check button wired to the controller. The banner is
        the tree's own widget — a re-dial rebuilds it beside the
        listing — and both surfaces re-read the standing state,
        so an answer that landed before the tree paints at once.
        The banner rides the listing's own layout, its row first
        (the window path's install, the menubar's own shape):
        the listing module owns nothing of the check."""
        self.banner = UpdateBanner(self, shell.listing)
        shell.listing.layout().insertWidget(0, self.banner)
        page = tree.get("settings")
        if page is not None:
            page.seat_release(self)


class UpdateBanner(QtWidgets.QWidget):
    """The listing's update banner (#1462): the line naming the
    available release, the note under it saying what the
    download does, **Download** beside the line, and the dismiss
    glyph at the row's end. The banner stands only while a newer
    release landed and no dismissal holds; every answer the
    controller lands repaints it, and a fresh tree's banner
    re-reads the standing state — a dismissal survives the
    re-dial, and a manual check's fresh answer clears it.
    """

    def __init__(self, controller: AppUpdate, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.line = QtWidgets.QLabel("", self)
        self.line.setWordWrap(True)
        self.note = QtWidgets.QLabel("", self)
        self.note.setWordWrap(True)
        self.download = QtWidgets.QPushButton(DOWNLOAD_TEXT, self)
        self.download.clicked.connect(self.ask_download)
        self.dismiss = QtWidgets.QToolButton(self)
        self.dismiss.setText(DISMISS_TEXT)
        self.dismiss.setToolTip(DISMISS_TIP)
        self.dismiss.setAutoRaise(True)
        self.dismiss.clicked.connect(self.dismissed)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.line, stretch=1)
        row.addWidget(self.download)
        row.addWidget(self.dismiss)
        page = QtWidgets.QVBoxLayout(self)
        page.addLayout(row)
        page.addWidget(self.note)
        controller.landed.connect(self.paint)
        controller.downloaded.connect(self.paint)
        controller.downloading.connect(self.flight_state)
        self.paint()

    def paint(self) -> None:
        """The banner's paint (#1462): the controller's standing
        record read — hidden while none stands, none orders
        above this app's own word, or a dismissal holds; the line
        and the note from the record, the Download button
        standing only while the release carries the app zip, and
        the note naming the zip once a download landed."""
        record = self.controller.release
        show = (
            record is not None
            and newer(record.tag, app_version())
            and not self.controller.dismissed
        )
        self.setVisible(show)
        if not show:
            return
        self.line.setText(available_line(record.tag))
        self.download.setVisible(record.asset is not None)
        self.download.setEnabled(not self.controller.fetching)
        fetched = self.controller.fetched
        if fetched is not None:
            self.note.setText(
                FETCHED_NOTE.format(name=printable_word(fetched.name))
            )
        else:
            self.note.setText(NOTE)

    @QtCore.Slot(bool)
    def flight_state(self, active: bool) -> None:
        """The download route's state (#1462): the button disarms
        while a flight stands — two flights over one ``.part``
        file would corrupt the zip — and re-arms when it ends,
        a failure leaving the retry standing."""
        self.download.setEnabled(not active)

    @QtCore.Slot()
    def dismissed(self) -> None:
        """The glyph's click (#1462): the dismissal holds on the
        controller — a re-dial's fresh banner reads it and stays
        down — until a manual check's fresh answer clears it."""
        self.controller.dismissed = True
        self.hide()

    @QtCore.Slot()
    def ask_download(self) -> None:
        """**Download** (#1462): the route over the standing
        record — the progress bar over this banner's window, the
        zip into the Downloads folder, the reveal in Finder. A
        record without an asset never reaches here (the button
        stands hidden); a record that moved under the click
        answers for itself."""
        record = self.controller.release
        if record is None or record.asset is None:
            return
        run_download(self.window(), self.controller, record)


def downloads_root() -> Path:
    """Where the route lands the zip (#1462): the user's own
    Downloads folder, the place a browser would put it."""
    return Path.home() / "Downloads"


def reveal(path: Path) -> None:
    """The landed zip in Finder (#1462): selected in its folder,
    the platform's own ``open -R``. Best-effort by design — the
    banner's note already names the folder, so a refusal (no
    ``open`` on the path, a Finder that will not come forward)
    is the caller's silence, the probe's own contract."""
    try:
        subprocess.run(["open", "-R", str(path)], check=True, timeout=10)
    except OSError, subprocess.SubprocessError:
        # The best-effort probe (#1462): the note names the
        # folder, the reveal is the sugar.
        pass


class AssetFlight(QtCore.QObject):
    """The zip's download worker and its voice (#1462): the
    leaf's blocking fetch on a daemon thread, the progress
    crossing to the GUI thread as a signal, and the outcome the
    same way — the engines download's own shape
    (:mod:`.dictationsetup`)."""

    progressed = QtCore.Signal(int, int)
    finished = QtCore.Signal(bool, str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.cancel = threading.Event()
        #: The live worker thread, or None between flights. The
        #: name avoids QObject's own ``thread``.
        self.worker: threading.Thread | None = None
        #: Where the finished download landed — read on the GUI
        #: thread after ``finished`` crosses.
        self.dest: Path | None = None

    def start(self, url: str) -> None:
        """Begin the flight: one worker, one cancel flag, the
        destination the leaf names from the URL."""
        if self.worker is not None:
            return
        self.cancel.clear()
        self.dest = None
        folder = downloads_root()
        self.worker = threading.Thread(
            target=self.fetch, args=(url, folder), daemon=True
        )
        self.worker.start()

    def fetch(self, url: str, folder: Path) -> None:
        """The worker's body: the leaf's fetch with this flight's
        progress and cancel, the outcome over a signal — the
        named failure and a bare exception both named, and
        nothing the thread raises reaches the loop."""
        try:
            path = download_asset(
                url,
                folder,
                progress=self.progressed.emit,
                cancel=self.cancel.is_set,
            )
        except UpdateFailure as exc:
            self.finished.emit(False, str(exc))
        except Exception as exc:  # a best-effort worker: the box
            # must not hang on its bar because the thread died
            # — the failure is shown.
            self.finished.emit(False, f"{type(exc).__name__}: {exc}")
        else:
            self.dest = path
            self.finished.emit(True, "")

    def abandon(self) -> None:
        """Cancel: the worker sees the flag before its next chunk
        and raises; the box closes over the failure's own
        landing."""
        self.cancel.set()


def run_download(parent, controller: AppUpdate, record: Release) -> None:
    """The download route (#1462): the release's app zip into the
    user's Downloads folder under the progress bar with Cancel,
    the landed zip revealed in Finder, and the banner's note —
    over the controller's ``downloaded`` signal — naming where
    it stands and what the drag over the old app does. A failure
    or a cancel names itself in a box and leaves the banner's
    button standing for another try."""
    asset = record.asset
    assert asset is not None  # the banner's own gate
    if controller.fetching:
        # One flight over the zip at a time (#1462): a second
        # click while one stands (the double-click among them)
        # starts nothing — two workers truncating one ``.part``
        # would land a corrupt zip as a success.
        return
    controller.fetching = True
    controller.downloading.emit(True)
    flight = AssetFlight(parent)
    bar = seat_bar(parent, flight, TITLE, PROGRESS_LINE)

    def landed(ok: bool, error: str) -> None:
        close_bar(flight, bar)
        controller.fetching = False
        controller.downloading.emit(False)
        if ok:
            path = flight.dest
            assert path is not None  # the flight's own landing
            controller.fetched = path
            controller.downloaded.emit(path)
            reveal(path)
            return
        QtWidgets.QMessageBox.warning(
            parent, TITLE, FAILED_LINE.format(error=error)
        )

    flight.finished.connect(landed)
    flight.start(asset)


def seat_app_update(window, tree: dict) -> None:
    """The app-update check's seat (#1462): on the one platform
    whose app owns the install, inside the app bundle alone — a
    pip-installed client updates through pip, its window needs
    no app update — the controller lands in the tree before the
    first tree builds, its launch check already out, and
    :func:`.app.wire_tree` seats each fresh tree's surfaces from
    it. The check runs off-thread: the window never waits on the
    answer, and an offline host answers its silence into the
    Settings row alone."""
    if sys.platform != "darwin":
        return
    if bundle_contents() is None:
        return
    controller = AppUpdate(window)
    tree["release"] = controller
    controller.check()
