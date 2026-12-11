"""The settings page (#1214, #1226): the top-level tab that edits
every setting the client's ``msks.yaml`` accepts, partitioned into
subtabs — Connection (the address keys, the active alias, and the
``daemons:`` editor, :mod:`.connection`), Files (:mod:`.files`),
Identity (the key files, :mod:`.identity`, #1234), Terminal and ssh
(:mod:`.shell`), Screenshot (:mod:`.screenshot`), and Dictation
(:mod:`.dictate`, the model download with it). The
subtabs share one **Apply** / **Revert** pair and one status line;
a subtab with unsaved edits wears a marker on its tab. A launch
with no file to write (``--config=none``) stands the five
file-backed subtabs dark under a note: their keys were read at
launch, and only the dictation settings, which the running window
re-resolves, apply for the session.

On the one platform whose app owns the install, the button row
carries three more controls beside **Revert**, right of the
stretch and apart from the settings edits: the **Check for
updates…** button (#1462), the **Update daemon…** button
(#1461), and the **Remove msks from this Mac…** button
(#1460). Above the row, the version pair's line names the
daemon's version beside the app's own, and carries the
direction's words when they disagree; the app's own release
row under it (#1462, the bundle's window path alone) carries
the update check's answer — the checking word while a read is
out, the unavailable word when the check could not answer,
the current pair or the available line for a record.
**Update daemon…** stands only while the app is the newer side
and a wheel is in hand, and opens the update window
(:mod:`..updatedaemon`). The **Remove** button opens the
removal window (:mod:`..uninstall`) — a machine-level action
that never reads or writes the page's fields.

The page shows the *effective* settings and seeds its fields from
them: a key a shell export pins reads as the variable's value and
its field stands read-only with the variable marked beside it, the way every
client key behaves; the other keys read the merged document (the
user's file over the system's, #1224). The pins read the shell's
exports alone (#1229): the values the launch's own bootstrap
materialized into the environment (the conf's ``env_layer``) are
subtracted from the snapshot, so the mark means the operator
exported something. A launch with no file to write makes no
subtraction: its dark subtabs show the dial the window runs on.
Apply writes the edits — the
fields whose value moved from the seed — into the user's
``msks.yaml`` through :func:`msks.client.config.save_keys`
(:func:`msks.configio.set_scalars` for the scalar keys,
:func:`msks.configio.set_daemon` for the aliases): every other byte
of the file stays as the operator wrote it, and the system file
under it is never written. A cleared field unsets its key, so a
value the system file holds applies again. A result the loader
refuses flashes its message and writes nothing. A launch under
``--config=none`` has no file to write: the five file-backed subtabs
stand dark under a note, and the Dictation subtab's Apply applies
its settings for the session and says so.

The identity pair is the one file-backed save the running window
takes at once (#1235): its readers — the create's identity
resolution, the shells' key rungs — read the environment the
launch materialized on every call, and a save that landed in the
file alone left the launch's pair standing over it (a create after
the save planted the launch's key, or refused with no identity
when the launch had none). After the re-read, Apply writes the
saved pair's values into the environment through
:func:`msks.client.config.rematerialize`, the launch's own layer
following so the page's pins keep reading the pair as the
launch's materialization. The other file-backed keys apply at the
next launch. A re-dial's fresh page seeds from the conf's document,
so the re-read lands there too; **Revert** reads the files again
and hands the pair the same way, a pinned key left to its export.

The subtab strip follows the spatial-navigation rule the main strip
carries (#962): Left and Right move between the subtabs, Down
enters the panel below at its first tab stop, and Up from a
panel's first field returns to the strip.

This module imports PySide6 at module scope, the screens' own
contract: nothing imports it at CLI parse time (#927).
"""

from __future__ import annotations

import copy
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from PySide6 import QtCore, QtWidgets

from ...appupdate import CHECKING, row_word
from ...config import (
    NO_CONFIG,
    REMATERIALIZABLE_KEYS,
    ClientConfig,
    floor_daemons,
    own_doc,
    reload_doc,
    rematerialize,
    save_keys,
)
from ...dictate import download_model, list_sources
from ...hostsetup_macos.update import RUNNING_STATES, UpdateFlow
from ..connection import launchless
from ..dictatekeys import DictateSettings, resolve
from ..dictatepill import DictationPill, seat_pill
from ..focuswalk import first_tab_stop
from ..skew import APP_NEWER, READING, app_version, direction, pair_line
from ..statusflash import StatusFlash
from ..tabstyle import mark_active
from ..tintedlabel import TintedLabel
from ..uninstall import RemoveDialog
from ..updatedaemon import UpdateDialog, start_through, update_ground
from .connection import ConnectionPanel
from .dictate import DictatePanel
from .fields import Panel
from .files import FilesPanel
from .identity import IdentityPanel
from .screenshot import ScreenshotPanel
from .shell import ShellPanel
from .vocabulary import (
    MODIFIED,
    SUBTAB_LABELS,
    VARIABLES,
    pinned_keys,
)
from .vocabulary import (
    effective as resolve_key,
)

__all__ = [
    "LIVE_KEYS",
    "REMOVE_LABEL",
    "SESSION_ONLY",
    "SettingsPage",
    "session_document",
]

#: The keys a save hands to the running window (#1235): the
#: config layer's re-materializable set, the identity pair, whose
#: readers run in the window on every call and read the environment
#: — the create's identity resolution, the shells' key rungs. The
#: other file-backed keys apply at the next launch, or at a re-dial
#: for the connection's.
LIVE_KEYS = tuple(REMATERIALIZABLE_KEYS)

#: What Apply says with no file to write (#1224, #1226): a launch
#: under ``--config=none`` applies the dictation settings for the
#: session alone.
SESSION_ONLY = (
    "the dictation settings are applied for this session "
    "(--config=none reads and writes no file)"
)

#: The note the file-backed subtabs stand under with no file to write
#: (#1226): their keys are read at launch and no file holds an edit,
#: so their fields stand dark and only the Dictation subtab — whose
#: settings the running window re-resolves — applies for the session.
NO_FILE_NOTE = (
    "--config=none reads and writes no file: these settings were read "
    "at launch and stand as they are; the Dictation subtab alone "
    "applies for this session."
)

#: What Apply says over fields that stand as saved (#1226): the dirty
#: flag lit on a change changed back, nothing to write.
NOTHING_TO_SAVE = "nothing to save: the fields stand as saved"

#: The macOS removal button's label (#1460): the Settings
#: page's one machine-level action, its own words.
REMOVE_LABEL = "Remove msks from this Mac…"

#: The Update-daemon button's label (#1461): the app's own
#: action over the VM's daemon, its own words. It stands only
#: while this app is the newer side and a wheel is in hand.
UPDATE_LABEL = "Update daemon…"

#: The Check-for-updates button's label (#1462): the app's own
#: release check, re-run on demand — the launch check already
#: ran when the window opened.
CHECK_LABEL = "Check for updates…"


def session_document(operator: dict, values: dict) -> dict:
    """The document a session-only apply holds (#1224, #1226):
    *values* over the standing document the way a save would land
    them — a blank is the unset form and deletes the key, so
    clearing a field clears it for the session too."""
    doc = {**operator, **values}
    return {key: value for key, value in doc.items() if value}


class SettingsPage(StatusFlash, QtWidgets.QWidget):
    """The settings tab (#1214, #1226). ``settings_saved`` carries the
    freshly resolved dictation settings to whoever wants them; the
    controller takes them back through :meth:`apply` itself. The
    seams: the source lister and the downloader, the suite's
    fakes."""

    settings_saved = QtCore.Signal(object)

    #: The seated dictate pill (#1214) and the footer row it is
    #: pinned into: both stand only after
    #: :func:`..dictatepill.seat_pill` builds the row, the pill
    #: None when the page was built without a controller.
    pill: DictationPill | None
    footer_row: QtWidgets.QWidget

    def __init__(
        self,
        dictation,
        conf: ClientConfig | None = None,
        parent=None,
        *,
        sources: Callable[[], list] = list_sources,
        downloader=download_model,
    ) -> None:
        super().__init__(parent)
        self.dictation = dictation
        #: The launch's resolved config (#1224): the user file Apply
        #: writes (``config_path``) and the files a save re-reads
        #: (``config_paths``); None when the window runs with no
        #: config at all, the suite's form.
        self.conf = conf
        #: The merged document the settings resolve over (#1214,
        #: #1224): the user's keys over the system's, read again
        #: after every save.
        self.operator = {} if conf is None else copy.deepcopy(conf.doc)
        #: The shell's exports alone (#1229), read at every load:
        #: the environment minus the launch's materialized pairs.
        self.exports: dict[str, str] = self.read_exports()
        #: The keys a variable pins (#1226), read at every load.
        self.pinned: frozenset = pinned_keys(self.exports)
        self.status = TintedLabel("", self)
        self.flash_seq = 0
        self.daemon_down = False
        self.outage_text = ""
        self.dirty = False
        # The version pair's row (#1461): the daemon's word as
        # the last health answer landed it, the pair line it
        # paints, and the update ground the tree's wiring seats
        # — the listing whose rows name what runs, the bridge
        # whose start route brings them back.
        self.theirs: str | None = None
        self.pair = QtWidgets.QLabel(READING, self)
        self.pair.setWordWrap(True)
        self.update_listing = None
        self.update_bridge = None
        # The app's own release row (#1462): the update check's
        # answer under the version pair — macOS alone, seated
        # with the controller the bundle's window path lands.
        # The row stays hidden elsewhere: a pip-installed client
        # updates through pip, and a Linux window has no app
        # update to check for.
        self.release: QtWidgets.QLabel | None = None
        self.check_button: QtWidgets.QPushButton | None = None
        self.release_controller = None
        if sys.platform == "darwin":
            self.release = QtWidgets.QLabel("", self)
            self.release.setWordWrap(True)
            self.release.setVisible(False)
        # The subtabs in the strip's order (#1226), each under its
        # own name for the tests and the docs chapter.
        self.connection = ConnectionPanel(self)
        self.files = FilesPanel(self)
        self.identity = IdentityPanel(self)
        self.shell = ShellPanel(self)
        self.screenshot = ScreenshotPanel(self)
        self.dictate = DictatePanel(
            self, sources=sources, downloader=downloader
        )
        self.panels: list[Panel] = [
            self.connection,
            self.files,
            self.identity,
            self.shell,
            self.screenshot,
            self.dictate,
        ]
        self.build_strip()
        self.build_buttons()
        self.layout_page()
        for panel in self.panels:
            panel.touched.connect(self.panel_touched)
        self.load(dictation.settings)

    def darken_without_file(self) -> None:
        """A launch with no file to write (#1226): the file-backed
        subtabs stand dark under a note above them — their keys were
        read at launch and no file holds an edit — and the Dictation
        subtab alone takes the session's apply. Run after every seed,
        which clears the panels' notes."""
        if self.writable():
            return
        for panel in self.panels:
            if panel is self.dictate:
                continue
            # The group boxes go dark and the note above them stays
            # black: every field and button sits in a group box.
            for box in panel.findChildren(QtWidgets.QGroupBox):
                box.setEnabled(False)
            panel.note.setText(NO_FILE_NOTE)
            panel.note.setVisible(True)

    # --- the page -------------------------------------------------------

    def read_exports(self) -> dict[str, str]:
        """The shell's exports alone (#1229): every variable the
        page reads, as the environment holds it now, minus the
        pairs the launch's own bootstrap materialized (the conf's
        ``env_layer``) — the connection picker's own subtraction
        over the page's variables. A stock install's file provides
        the address, the token, the CA, and the two key paths, and
        bootstrap writes them into the environment for the window's
        children; without the subtraction those keys would pin
        their fields on a launch that exported nothing. A launch
        with no file to write keeps the launch's values in the
        snapshot: its file-backed subtabs stand dark under a note
        that the settings stand as they are, and the fields show
        the dial the window runs on."""
        snapshot = {var: os.environ.get(var, "") for var in VARIABLES.values()}
        if not self.writable():
            return snapshot
        return launchless(snapshot, self.conf)

    @property
    def doc(self) -> dict:
        """The merged document the panels seed from (#1226): the
        page's ``operator``."""
        return self.operator

    def effective(self, key: str) -> tuple[str, bool]:
        """One key's value for its field (#1226): the variable's
        text when a shell export pins it, else the merged
        document's."""
        return resolve_key(key, self.exports, self.operator)

    @staticmethod
    def variable_of(key: str) -> str:
        """The variable that overrides *key* (#1226)."""
        return VARIABLES[key]

    def build_strip(self) -> None:
        """The subtab strip (#1226): a bar over a stack, one panel
        per tab, the active tab's mark the main strip carries
        (#1012). Down leaves the bar for the panel below; Up from
        a panel's first field comes back to the bar."""
        self.bar = QtWidgets.QTabBar(self)
        self.bar.setDrawBase(False)
        self.bar.setExpanding(False)  # the tabs hug the left, the
        # detail page's own strip's shape, never spreading over the
        # page's width
        for label in SUBTAB_LABELS:
            self.bar.addTab(label)
        self.bar.setFocusPolicy(QtCore.Qt.FocusPolicy.TabFocus)
        mark_active(self.bar)
        self.stack = QtWidgets.QStackedWidget(self)
        for panel in self.panels:
            # Each panel scrolls (#1226): a form taller than the
            # page scrolls inside the window's default size instead
            # of growing the window's minimum under it.
            scroll = QtWidgets.QScrollArea(self)
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
            scroll.setWidget(panel)
            self.stack.addWidget(scroll)
        self.bar.currentChanged.connect(self.stack.setCurrentIndex)
        self.bar.installEventFilter(self)
        for panel in self.panels:
            UpToBar(panel, self.bar)

    def build_buttons(self) -> None:
        """The page's one Apply and Revert (#1214, #1226) — and,
        on the one platform whose app owns the install, the
        removal button beside them (#1460): right of the
        stretch, apart from the settings edits, so the
        destructive action never reads as one of them. The
        Update-daemon button (#1461) joins it there: hidden
        until a landed pair says this app is the newer side and
        a wheel is in hand, so an agreeing install carries no
        dead button."""
        self.apply_button = QtWidgets.QPushButton("Apply", self)
        self.apply_button.clicked.connect(self.apply)
        self.reload_button = QtWidgets.QPushButton("Revert", self)
        self.reload_button.clicked.connect(self.revert)
        self.remove_button: QtWidgets.QPushButton | None = None
        self.update_button: QtWidgets.QPushButton | None = None
        self.check_button: QtWidgets.QPushButton | None = None
        if sys.platform == "darwin":
            self.check_button = QtWidgets.QPushButton(CHECK_LABEL, self)
            self.check_button.clicked.connect(self.check_release)
            self.check_button.setVisible(False)
            self.remove_button = QtWidgets.QPushButton(REMOVE_LABEL, self)
            self.remove_button.clicked.connect(self.remove_from_mac)
            self.update_button = QtWidgets.QPushButton(UPDATE_LABEL, self)
            self.update_button.clicked.connect(self.update_daemon)
            self.update_button.setVisible(False)

    def layout_page(self) -> None:
        """The page's rows (#1226): the strip, the panel, the
        version pair's row (#1461), the release row under it
        (#1462, macOS alone), the buttons, and the status line
        with the dictate pill."""
        page = QtWidgets.QVBoxLayout(self)
        page.addWidget(self.bar)
        page.addWidget(self.stack, stretch=1)
        page.addWidget(self.pair)
        if self.release is not None:
            page.addWidget(self.release)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(self.apply_button)
        buttons.addWidget(self.reload_button)
        buttons.addStretch(1)
        if self.check_button is not None:
            buttons.addWidget(self.check_button)
        if self.update_button is not None:
            buttons.addWidget(self.update_button)
        if self.remove_button is not None:
            buttons.addWidget(self.remove_button)
        page.addLayout(buttons)
        # The status line shares its row with the dictate pill
        # (#1214), pinned right.
        page.addWidget(seat_pill(self, self.dictation, self.status))

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        """The strip's Down (#962, #1226): the bar hands the focus to
        the panel below. The other keys pass on."""
        if (
            obj is self.bar
            and event.type() == QtCore.QEvent.Type.KeyPress
            and event.key() == QtCore.Qt.Key.Key_Down
        ):
            self.enter_panel()
            return True
        return super().eventFilter(obj, event)

    def show_dictation(self) -> None:
        """Open the strip on the Dictation subtab (#1226): the no-model
        click's answer, the Download button's own page."""
        self.bar.setCurrentIndex(self.panels.index(self.dictate))

    def show_identity(self) -> None:
        """Open the strip on the Identity subtab: the create dialog's
        key notice's answer, where the key files and **Create new
        key…** stand."""
        self.bar.setCurrentIndex(self.panels.index(self.identity))

    @QtCore.Slot(str)
    def land_pair(self, theirs: str) -> None:
        """The version pair landed (#1461): both words on the
        pair row with the direction's own words, and — on the
        one platform whose app owns the update — the
        Update-daemon button standing while this app is the
        newer side and the update's ground holds (a wheel in
        hand, the standing dial the managed VM's own forward).
        A daemon newer than the app never offers the button: the
        pair's words name the app-update direction instead
        (#1462), never a downgrade. The empty word never rides —
        the caller lands a word the daemon answered."""
        self.theirs = theirs
        self.pair.setText(pair_line(theirs, app_version()))
        if self.update_button is None:
            return
        ready = direction(theirs, app_version()) == APP_NEWER and (
            update_ground()
        )
        self.update_button.setVisible(ready)
        self.update_button.setEnabled(ready)

    def seat_update(self, listing, bridge) -> None:
        """The update action's ground (#1461): the listing whose
        last answer names the rows that run, and the bridge
        whose start route brings them back. Seated by the tree's
        wiring at each landing; the page's own fields never ride
        the action."""
        self.update_listing = listing
        self.update_bridge = bridge

    def seat_release(self, controller) -> None:
        """The release check's seat (#1462): the row and its
        Check button stand — the controller's own gate already
        said the bundle owns them — painted from the standing
        state, and every answer the controller lands repaints
        the row. The row's words: the checking word while a read
        is out, the unavailable word when the check could not
        answer (offline, refused, an answer that is not the
        release document), the current pair when no newer
        release stands, the available line when one does."""
        self.release_controller = controller
        assert self.release is not None and self.check_button is not None
        self.release.setVisible(True)
        self.check_button.setVisible(True)
        controller.landed.connect(self.land_release)
        self.land_release(controller.release)

    @QtCore.Slot(object)
    def land_release(self, record) -> None:
        """The check's answer on the row (#1462): the checking
        word while a read is out, the unavailable word for the
        check's silence, the current pair or the available line
        for a record — the row the one surface that names the
        silent sides."""
        assert self.release is not None
        assert self.release_controller is not None
        self.release.setText(
            row_word(record, self.release_controller.out, app_version())
        )

    @QtCore.Slot()
    def check_release(self) -> None:
        """The Check button (#1462): the row takes its checking
        word at once and the controller re-runs the read — a
        manual check clears a dismissal, so a newer answer
        stands the banner again."""
        assert self.release_controller is not None
        assert self.release is not None
        self.release.setText(CHECKING)
        self.release_controller.check(manual=True)

    def refresh_listing(self) -> None:
        """The listing's refresh after a landed update (#1461):
        the rows re-read — the workspaces' restarts and the
        daemon's own version answer land together."""
        if self.update_listing is not None:
            self.update_listing.refresh()

    def build_flow(self) -> UpdateFlow:
        """The update flow over the seated ground: the running
        rows from the listing's last answer, each workspace's
        start through the bridge, and the defaults the flow's
        own construction takes — the bundle's limactl, the
        bundle's wheel, never a PyPI release."""
        listing, bridge = self.update_listing, self.update_bridge

        def running() -> list[str]:
            rows = listing.daemon_rows if listing is not None else {}
            return [
                workspace
                for workspace, row in rows.items()
                if row.get("status") in RUNNING_STATES
            ]

        def restarter(workspace: str) -> str | None:
            return start_through(bridge, workspace)

        return UpdateFlow(running=running, restarter=restarter)

    @QtCore.Slot()
    def update_daemon(self) -> None:
        """The update window (#1461) over the page's window: the
        confirmation names the pair, the running workspaces that
        stop and start again, and the wheel the update installs.
        A successful run repaints the pair as agreeing — the
        bootstrap's own coherence guard proved the installed
        version equals this app's — and re-reads the listing for
        the rows the restore started; the connection bar's
        marker clears when the events feed reconnects to the
        restarted daemon and the pair controller re-reads its
        word."""
        dialog = UpdateDialog(
            self.window(), flow=self.build_flow(), theirs=self.theirs
        )
        try:
            dialog.exec()
            if dialog.succeeded:
                self.land_pair(app_version())
                self.refresh_listing()
        finally:
            # Repeated clicks never accumulate dead dialogs: the
            # modal loop ends here and the dialog leaves with it
            # (the removal window's own rule).
            dialog.deleteLater()

    @QtCore.Slot()
    def remove_from_mac(self) -> None:
        """The removal window (#1460): the modal dialog that names
        every item it will remove, takes the typed-name
        confirmation the VM's row requires, and drives the
        removals on its own worker thread. The dialog owns
        everything it touches; the page's own edits never ride
        it, so nothing here needs the page's state."""
        dialog = RemoveDialog(self.window())
        try:
            dialog.exec()
        finally:
            # Repeated clicks never accumulate dead dialogs: the
            # modal loop ends here and the dialog leaves with it
            # (the onboarding window's own rule).
            dialog.deleteLater()

    def enter_panel(self) -> None:
        """Focus the current panel's first tab stop (#1226): the
        focus chain's next focusable widget under it, the panel
        itself when nothing under it takes the keyboard — explicit
        focus stands even where the panel's own policy would refuse
        a Tab."""
        page = self.stack.currentWidget()
        # The stack holds the page's panels from its own
        # construction; the strip enters one on every focus ask.
        assert page is not None
        target = first_tab_stop(page) or page
        target.setFocus(QtCore.Qt.FocusReason.OtherFocusReason)

    # --- the dirty flag -------------------------------------------------

    @QtCore.Slot()
    def panel_touched(self) -> None:
        """A field changed under the operator (#1214, #1226): Apply
        and Revert light up, and the panel's tab wears the marker."""
        self.dirty = True
        self.apply_button.setEnabled(True)
        self.reload_button.setEnabled(True)
        sender = self.sender()
        # A panel alone connects the signal (the fields the
        # panels build), so the sender is one of the page's own.
        assert isinstance(sender, Panel)
        index = self.panels.index(sender)  # a panel alone connects
        self.bar.setTabText(index, MODIFIED + SUBTAB_LABELS[index])

    def settled(self) -> None:
        """The fields stand as saved (#1214): a seed, a save, or a
        revert just ran; the buttons darken until the next change
        and the markers clear."""
        self.dirty = False
        self.apply_button.setEnabled(False)
        self.reload_button.setEnabled(False)
        for index, label in enumerate(SUBTAB_LABELS):
            self.bar.setTabText(index, label)

    # --- reading and writing the settings -------------------------------

    def load(self, settings: DictateSettings | None = None) -> None:
        """Seed every panel (#1214, #1226): the pins read again from
        the shell's exports, the general panels from the merged
        document, the dictation panel from its record; the seed's
        own signals are not the operator's."""
        self.exports = self.read_exports()
        self.pinned = pinned_keys(self.exports)
        for panel in self.panels:
            panel.load(settings)
        self.settled()
        self.darken_without_file()

    def file_edits(self) -> tuple[dict, dict]:
        """What Apply writes (#1226): the scalar edits from every
        panel, and the ``daemons:`` edits — pinned keys left out,
        cleared fields as the unset form."""
        scalars: dict = {}
        daemons: dict = {}
        for panel in self.panels:
            scalars.update(panel.edits())
            daemons.update(panel.daemon_edits())
        return scalars, daemons

    def own(self) -> dict:
        """The user's own document (#1226): the file Apply writes,
        validated alone, the keys a save may rewrite without touching
        a value the system file holds. Empty with no config."""
        return {} if self.conf is None else own_doc(self.conf)

    def floor(self) -> dict:
        """The system file's ``daemons:`` aliases (#1226): the ones a
        save checks an entry against and the user's file cannot
        remove. Empty with no config and under ``--config``."""
        return {} if self.conf is None else floor_daemons(self.conf)

    def writable(self) -> bool:
        """Whether the launch has a file Apply writes (#1224):
        false under ``--config=none`` and when the window runs
        with no config at all."""
        return self.conf is not None and self.conf.config_path != NO_CONFIG

    def writable_conf(self) -> ClientConfig:
        """The conf the writable arm holds (#1224): every method
        the gate below reads — the file's name, the save, the
        re-read, the re-materialization — runs behind a
        ``writable()`` that answered true."""
        # writable() is the gate every caller reads: a launch
        # with no config answers false and never reaches here.
        assert self.conf is not None
        return self.conf

    def file_name(self) -> str:
        """The file Apply writes, by name, for the flashes (#1224):
        the launch's own file. Called only on the writable path — a
        session-only save flashes its own fixed line."""
        return Path(self.writable_conf().config_path).name

    def save(self, values: dict, daemons: dict | None = None) -> None:
        """Write the edits into the user's file (#1224, #1226) — or,
        with no file to write, hold the dictation values in the
        document for the session alone (the file-backed subtabs stand
        dark then and carry no edit). The re-read is :meth:`reread`'s,
        so a write that refuses and a re-read that refuses are two
        different flashes."""
        if not self.writable():
            self.operator = session_document(self.operator, values)
        else:
            save_keys(self.writable_conf(), values, daemons)

    def reread(self) -> None:
        """The merged document read again (#1224) — after a save, and
        on a revert — onto the page and onto the conf's own document,
        the one a re-dial's fresh page seeds from (#1235); a
        session-only save holds its document already."""
        if self.writable():
            self.operator = reload_doc(self.writable_conf())
            self.writable_conf().doc = self.operator

    def write_and_reread(
        self, values: dict, daemons: dict | None = None
    ) -> DictateSettings | None:
        """Apply's and the download's save (#1224): the write, then
        the re-read, then the identity pair's hand-off to the
        running window (#1235) — the write and the re-read each
        flashing its own refusal: a write that refuses leaves the
        file as it was, a re-read that refuses comes after a write
        that landed, says so, and hands nothing to the window — and
        answering None; else the settings as the layers resolve
        them after all three."""
        try:
            self.save(values, daemons)
        except (OSError, ValueError) as exc:
            self.flash(f"cannot save {self.file_name()}: {exc}", error=True)
            return None
        try:
            self.reread()
            self.hand_live_keys([key for key in LIVE_KEYS if key in values])
            return self.resolve_settings()
        except (OSError, ValueError) as exc:
            self.flash(
                f"saved to {self.file_name()}, but the re-read refused: {exc}",
                error=True,
            )
            return None

    def hand_live_keys(self, keys: Sequence[str]) -> None:
        """The identity pair into the running window's environment
        (#1235): *keys* land off the page's document the way a
        launch materializes them, so the window's next create plants
        the file's key. Apply hands the keys it saved; Revert hands
        the pair once the files are read again, a pinned key left to
        its export. A launch with no file to write hands nothing —
        its file-backed subtabs stand dark — and a download's save
        carries neither key."""
        if keys and self.writable():
            rematerialize(self.writable_conf(), keys, self.operator)

    def resolve_settings(self) -> DictateSettings:
        """The dictation settings as the layers resolve them right
        now (#1214, #1224): the environment and the merged
        document. A file that will not read is the caller's to
        show."""
        return resolve(os.environ, self.operator)

    @QtCore.Slot()
    def apply(self) -> None:
        """Save the edits into the user's file (#1214, #1224, #1226)
        — a pinned key is left out, the variable wins it anyway —
        and hand the freshly resolved settings to the controller. A
        file the tree cannot read or write flashes the reason; a
        launch with no file applies for the session and says so."""
        scalars, daemons = self.file_edits()
        if not scalars and not daemons:
            # Changed and changed back (#1226): nothing differs from
            # the seed, and no write is made.
            self.flash(NOTHING_TO_SAVE)
            self.settled()
            return
        settings = self.write_and_reread(scalars, daemons)
        if settings is None:
            return
        self.dictation.reload(settings)
        # The saved line before the reseed (#1226): a panel's note
        # on the reseed — an alias the system file keeps standing —
        # is the message worth reading, and it lands last.
        self.flash(
            f"saved to {self.file_name()}" if self.writable() else SESSION_ONLY
        )
        self.load(settings)
        self.settings_saved.emit(settings)

    @QtCore.Slot()
    def revert(self) -> None:
        """Back to the effective settings (#1214): the layers read
        again — the environment and the files may have moved
        under the page — and the fields reseed; no file is
        written, and the controller takes the re-resolved
        settings. The identity pair follows the files into the
        running window as after a save (#1235). A file that will
        not read flashes the reason and the fields reseed from the
        standing settings."""
        try:
            self.reread()
            settings = self.resolve_settings()
        except ValueError as exc:
            self.flash(str(exc), error=True)
            self.load(self.dictation.settings)
            return
        self.dictation.reload(settings)
        self.hand_live_keys(
            [key for key in LIVE_KEYS if key not in self.pinned]
        )
        self.load(settings)

    def matches_file(self) -> bool:
        """Whether the fields stand as the file holds them (#1224):
        every panel's fields and aliases equal the merged
        document's values, a blank field matching an absent key."""
        return all(panel.stands_as_file() for panel in self.panels)


class UpToBar(QtCore.QObject):
    """A panel's first field's Up (#1226): the key returns the focus
    to the subtab strip above, the spatial-navigation rule's own
    (#962), where a line edit has no use for the key. The filter
    stands on every field of the panel and answers only the first
    enabled one, read at the key: a pinned field is dark and no tab
    stop, so the row after it is the first. An editable combo is the
    window's focus object even though its inner line edit holds the
    cursor, so the key reaches the combo, and the combo's own Up
    (cycling its items) gives way there."""

    def __init__(self, panel: Panel, bar: QtWidgets.QTabBar) -> None:
        super().__init__(panel)
        self.panel = panel
        self.bar = bar
        for field in panel.fields.values():
            field.installEventFilter(self)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if (
            event.type() == QtCore.QEvent.Type.KeyPress
            and event.key() == QtCore.Qt.Key.Key_Up
            and obj is self.panel.first_field()
        ):
            self.bar.setFocus(QtCore.Qt.FocusReason.OtherFocusReason)
            return True
        return False
