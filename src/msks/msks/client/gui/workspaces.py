"""The workspace list screen (phase 3 of #924, #939): the thin
widget that renders the presenter's row models in the main
window — the TUI listing's six fields (NAME, STATUS with the
unresolved-mounts and pending-changes markers, ID, IMAGE,
IMAGE_HASH, CREATED) and the row-actions column. The screen
holds no business logic: daemon rows arrive as row models
(:mod:`msks.client.gui.rows`), the bridge
(:mod:`msks.client.gui.bridge`) carries every call, and a
refresh failure flashes the status line while the rows on
screen stand. The row's menu (#972) opens the editor, and the
bottom button row carries the create, edit, clone, and delete.
The selection seam — what the operator holds on the table, and
its restore across a rebuild — sits in :mod:`.selection`
(#1537). This module imports PySide6 at module scope. That is safe
because nothing imports it at CLI parse time: the package init
pins only the Qt-free ``.app``, ``.data``, and ``.rows``
(#927), and ``.app``'s window path imports this module lazily,
after its guards — the reachability the graph gate counts (the
bridge's own docstring states the same contract). The outage
affordances sit in :mod:`.outage` (#1457).
"""

from PySide6 import QtCore, QtGui, QtWidgets

from ..data import RestFailure
from .arrival import stagger_rows
from .bridge import Bridge
from .connectionbar import ConnectionButton
from .dictatepill import DictationPill, seat_pill
from .edit import EditDialog
from .forms import confirm, confirm_workspace_deletions, prompt_workspace_name
from .listcells import (
    ACTION_COLUMN,
    COLUMNS,
    CREATED_COLUMN,
    ID_COLUMN,
    IMAGE_COLUMN,
    IMAGE_HASH_COLUMN,
    IMAGE_ROLE,
    NAME_COLUMN,
    ROW_ID_ROLE,
    STATUS_COLUMN,
    TOGGLE_ICONS,
    CreatedItem,
    ImageItem,
    StateItem,
    action_reply_text,
    clone_reply_text,
    deletions_reply_text,
    read_only_item,
    state_text,
    text_item,
)
from .listlayout import grouped, size_columns
from .listtable import ListTable
from .outage import OutageOffer
from .rows import (
    WorkspaceRow,
    detail_text,
    workspace_costs,
    workspace_rows,
)
from .selection import SelectionHold
from .statusflash import StatusFlash
from .tintedlabel import TintedLabel

#: The bridge call's key for a listing refresh (#939): the
#: screen answers only its own key, whatever else shares the
#: bridge.
LIST_KEY = "workspaces-list"

#: The listing's group title (#1177): the heading over the
#: table, the Images and Secrets pages' own shape.
LIST_GROUP = "Workspaces"

#: The action calls' keys (#940, #972, #1063): start, stop,
#: remove, and clone on a row, each its own flight.
START_KEY = "workspaces-start"
STOP_KEY = "workspaces-stop"
DELETE_KEY = "workspaces-delete"
DELETE_MANY_KEY = "workspaces-delete-many"
CLONE_KEY = "workspaces-clone"

#: The capacity report's key (#849, the GUI's read): the detail
#: strip's storage figure, fetched beside the rows and cached
#: between listings.
STORAGE_KEY = "workspaces-storage"

#: The recovery's flash (#904, #1129 — the TUI listing's own
#: words): the first answered listing after an outage names the
#: recovery once, and the flash clears with its span.
RECOVERY_TEXT = "daemon back — listing resumed"

#: The state cell's sort data (#939): the lifecycle rank the
#: presenter carries, so a column click sorts by the vocabulary's
#: own sequence rather than the alphabet.


def action_reply(key: str, label: str, reply: object) -> str:
    """The action's flash text (#940, #1063): the clone names the
    new row it made — a different workspace than the one the
    operator clicked — while every other action names its own
    workspace beside the status the daemon's answer carries."""
    if key == CLONE_KEY:
        return clone_reply_text(reply)
    return action_reply_text(label, reply)


class WorkspaceList(
    SelectionHold, StatusFlash, OutageOffer, QtWidgets.QWidget
):
    """The main window's central screen (#939): the table of row
    models, the Add / Edit / Clone / Remove button row at the
    page's bottom (#1011, the Mounts and Proxies pattern), and the
    status line a failed refresh flashes. The status row carries the
    connection picker at its right end (#1009, phase 5): the
    standing daemon's name beside a menu of the client's
    presets, a pick crossing as ``connection_picked`` for the
    window path to re-dial. Every daemon exchange walks the
    bridge — the screen never awaits the network — and the
    answers arrive on the GUI thread through this widget's
    slots, a receiver living in the thread the bridge's queued
    delivery needs.

    ``bridge`` is the window's own
    (:func:`msks.client.gui.app.open_window` builds both): the
    screen reads its two signals and its one verb, nothing
    else.
    """

    opened = QtCore.Signal(str)
    shell_requested = QtCore.Signal(str)
    connection_picked = QtCore.Signal(object)
    create_requested = QtCore.Signal()

    #: The seated dictate pill (#1214) and the footer row it is
    #: pinned into: both stand only after
    #: :func:`.dictatepill.seat_pill` builds the row, the pill
    #: None when the page was built without a controller.
    pill: DictationPill | None
    footer_row: QtWidgets.QWidget

    #: The connection picker the status row carries (#1009).
    connection: ConnectionButton

    def __init__(self, bridge: Bridge, dictation=None) -> None:
        super().__init__()
        self.bridge = bridge
        #: The dictate controller (#1214): with one, the quick-facts
        #: row carries the pill at its right end; without (the
        #: suites' listings) the facts fill the row.
        self.dictation = dictation
        self.pending = False
        self.refresh_due = False
        # The opening settle's one run: the first rows the
        # listing shows arrive in a stagger, later refills in
        # place.
        self.arrived = False
        self.flash_seq = 0
        bridge.succeeded.connect(self.on_succeeded)
        bridge.failed.connect(self.on_failed)
        self.table = ListTable(0, len(COLUMNS) + 1, self)
        self.table.setHorizontalHeaderLabels((*COLUMNS, ""))
        self.table.verticalHeader().setVisible(False)
        # The standing sort (#939): CREATED newest-first, the
        # TUI's own default (#854, #470 L1) — the order the
        # window opens in, the first arrow on the header, and
        # the state a new session starts in. A header click
        # moves it; the fill's re-enable re-applies whatever the
        # indicator holds across refreshes.
        self.table.horizontalHeader().setSortIndicator(
            CREATED_COLUMN, QtCore.Qt.SortOrder.DescendingOrder
        )
        self.table.setSortingEnabled(True)
        # A click takes the whole row (#939): no cell edits, so
        # the unit the operator selects is the workspace — the
        # row highlight a listing of records reads by.
        self.table.setSelectionBehavior(
            QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.table.setSelectionMode(
            QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection
        )
        # No vertical dividers between cells (#939): the columns
        # read by their headers and alignment alone, and the row
        # — the record — reads by its own bottom rule.
        # ``showGrid`` draws both directions, so it goes off and
        # the rule below draws just the horizontal one, in the
        # palette's own mid tone.
        self.table.setShowGrid(False)
        rule = self.palette().color(QtGui.QPalette.ColorRole.Mid).name()
        self.table.setStyleSheet(
            f"QTableView::item {{ border-bottom: 1px solid {rule}; }}"
        )
        # The hold keeps its color when the grid loses the focus
        # (#939): Qt paints a selected row in the palette's
        # inactive highlight while another widget holds the
        # focus — a washed-out row reads as dehighlighted — so
        # the table's inactive colors copy its active ones.
        palette = self.table.palette()
        active = QtGui.QPalette.ColorGroup.Active
        inactive = QtGui.QPalette.ColorGroup.Inactive
        for role in (
            QtGui.QPalette.ColorRole.Highlight,
            QtGui.QPalette.ColorRole.HighlightedText,
        ):
            palette.setColor(inactive, role, palette.color(active, role))
        self.table.setPalette(palette)
        # A press on the grid's blank space keeps the hold too
        # (#939): Qt's own view clears a selection when a press
        # lands on no row, and the blank space below the rows is
        # chrome, not a select-nothing gesture.
        self.table.viewport().installEventFilter(self)
        # The action header sorts nothing (#972): a press on
        # the row-actions column's header never reaches the
        # view, so its click moves no ordering — the sortable
        # columns stand as they are. The filter watches the
        # header's viewport, the surface real clicks land on
        # (the header's own object filter never sees them).
        self.table.horizontalHeader().viewport().installEventFilter(self)
        # The row actions (#972): the actions a row carries in
        # its own cell — the toggle and the shell button, one
        # flight at a time across them. The flight remembers its
        # target — the flash names it whatever the listing does
        # meanwhile.
        self.action_pending = False
        self.action_flight: tuple[str, str] | None = None
        self.row_actions: dict[str, QtWidgets.QToolButton] = {}
        # A right-click on a row reaches the same actions (#972)
        # and Delete behind its own confirmation.
        self.table.setContextMenuPolicy(
            QtCore.Qt.ContextMenuPolicy.CustomContextMenu
        )
        self.table.customContextMenuRequested.connect(self.menu_requested)
        self.table.selectionModel().selectionChanged.connect(self.sync_actions)
        # A row's activation opens the workspace (#945): the
        # keypress or double-click the platform serves lands on
        # the row the index names.
        self.table.activated.connect(self.open_current)
        self.status = TintedLabel("", self)
        # The daemon-down state (#904, #1129 — the TUI listing's own
        # marker): its own flag, not the flash's, so the feed's
        # heartbeat flashing over the outage (#946) leaves it
        # standing, and the first answered read while it stands
        # says the recovery.
        self.daemon_down = False
        self.outage_text = ""
        # The detail strip (#849's shape, #940's GUI read): the
        # held row's quick facts on one line at the listing's
        # bottom. Every fact but storage reads the row models
        # the fill keeps; storage reads the cached capacity
        # report, fetched beside the rows.
        self.rows_by_id: dict[str, WorkspaceRow] = {}
        self.daemon_rows: dict[str, dict] = {}
        self.storage_used: dict[str, int] = {}
        self.storage_pending = False
        self.detail = QtWidgets.QLabel("", self)
        self.detail.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse
        )
        # A long row clips in place: the strip's width follows
        # the window's, never the text's — a wide digest cannot
        # widen the window under the listing.
        self.detail.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Ignored,
            QtWidgets.QSizePolicy.Policy.Preferred,
        )
        # The page's action row (#1011): Add, Edit, Clone, and
        # Remove at the bottom of the page, the detail pages'
        # Mounts and Proxies pattern — the create ask crosses to
        # the shell that owns the dialog, Edit acting on the
        # focused row, Remove on the whole selection (#1537),
        # Clone asking its name first (#1063). Built before the
        # first sync: the sync's slot reads the buttons.
        self.add_button = QtWidgets.QPushButton("Add")
        self.add_button.clicked.connect(self.request_create)
        self.edit_button = QtWidgets.QPushButton("Edit")
        self.edit_button.clicked.connect(self.edit_held)
        self.edit_button.setEnabled(False)
        self.clone_button = QtWidgets.QPushButton("Clone")
        self.clone_button.clicked.connect(self.clone_held)
        self.clone_button.setEnabled(False)
        self.remove_button = QtWidgets.QPushButton("Remove")
        self.remove_button.clicked.connect(self.remove_held)
        self.remove_button.setEnabled(False)
        self.sync_actions()
        # The page's shape (#1177): the table under its group
        # title, so the first table of every top-level page
        # starts at one height and the header line stays put
        # across a tab change. The page's bottom bar carries
        # the actions (#1011) — Add, Edit, Clone, and Remove,
        # the detail pages' Mounts and Proxies pattern — with
        # the status line filling the row's spare (#972, moved
        # down from the top with #1177) and the connection
        # picker at its right end (#1009, phase 5): the
        # standing connection's name beside a menu of the
        # client's presets — the config file's aliases, the
        # environment, the dev daemon's state dir — and a pick
        # crosses as ``connection_picked(preset)`` for the
        # window path to re-dial. The button is the page's own
        # child, its menu opening above it at the bottom edge.
        self.connection = ConnectionButton(self)
        self.connection.picked.connect(self.connection_picked)
        bar = QtWidgets.QHBoxLayout()
        for button in (
            self.add_button,
            self.edit_button,
            self.clone_button,
            self.remove_button,
        ):
            bar.addWidget(button)
        bar.addWidget(self.status, stretch=1)
        bar.addWidget(self.connection)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(grouped(LIST_GROUP, self, self.table))
        layout.addLayout(bar)
        layout.addWidget(self.detail_row())
        self.setLayout(layout)

    def detail_row(self) -> QtWidgets.QWidget:
        """The quick-facts row (#945, #1214): the selected row's
        facts on the left, and the dictate pill at the right end,
        in the column the connection picker above it sits in."""
        return seat_pill(self, self.dictation, self.detail)

    def host_presets(self, presets: list) -> None:
        """The picker's menu, delegated to the button."""
        self.connection.host(presets)

    @QtCore.Slot()
    def refresh(self) -> None:
        """One listing refresh through the bridge (#939, #1019)
        — the screen's own open, a listing-affecting frame the
        events feed pushed, and the feed's serve poke share it.
        A refresh already in flight carries the ask instead of
        stacking a second request (#470's one-flight rule): the
        landing takes the read the guard refused (#1129), so a
        poke that lands mid-flight still gets its read — the
        TUI listing's own arm (#1019). The rows on screen stand
        until the answer replaces them."""
        if self.pending:
            self.refresh_due = True
            return
        self.pending = True
        self.bridge.call(LIST_KEY, "workspaces")

    def set_rows(self, models: list[WorkspaceRow]) -> None:
        """The table as the row models read (#939): one row per
        model in the order the daemon served, the label its own
        column, the marker beside the state word in the status
        one, and the id, image, digest, and created cells beside them.
        An unchanged listing repaints nothing — the TUI
        listing's own rule (#470 L2) — because a rebuild under a
        sort moves the row slots while the selection holds its
        slot, and the highlight would wander off the workspace
        the operator clicked. A rebuild the listing does need
        carries the selection by workspace id, so the highlight
        follows its row wherever the order lands it; the first
        rows a listing ever shows hold the first row. Sorting
        pauses for the fill and resumes after, so the rebuild
        cannot re-order rows mid-swap."""
        # The model map and the strip refresh on every answer
        # (#940): the unchanged-listing skip spares the table's
        # rebuild, not the strip's facts — a change the six
        # displayed cells cannot show (a sizes edit's pending
        # count, a cpu change) still reads on the next line.
        self.rows_by_id = {model.id: model for model in models}
        self.update_detail()
        if self.rows_unchanged(models):
            return
        was_empty = self.table.rowCount() == 0
        held = self.held_rows()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(models))
        self.row_actions.clear()
        for index, model in enumerate(models):
            self.fill_row(index, model)
        self.table.setSortingEnabled(True)
        size_columns(self.table)
        self.settle_hold(was_empty, held)
        self.arrive(was_empty)

    def arrive(self, was_empty: bool) -> None:
        """The first rows a listing ever shows rise into place
        (#1177): once per listing, on the first fill that
        carries rows; the listing's later refills stand in
        place."""
        if was_empty and not self.arrived and self.table.rowCount() > 0:
            self.arrived = True
            stagger_rows(self.table)

    def settle_hold(
        self, was_empty: bool, held: tuple[set[str], tuple | None]
    ) -> None:
        """The hold after a rebuild (#939): the first rows a
        listing ever shows hold the first row — the standing
        sort puts the newest workspace there, the one a create
        just made, so the keyboard and the eye start somewhere.
        Later answers carry the operator's hold by workspace id
        instead, moving nothing already held."""
        if was_empty and self.table.rowCount() > 0:
            name = self.table.item(0, NAME_COLUMN)
        else:
            name = None
        if name is not None:
            first = name.data(ROW_ID_ROLE)
            self.restore_rows(({first}, (first, NAME_COLUMN)))
        else:
            self.restore_rows(held)

    def fill_row(self, index: int, model: WorkspaceRow) -> None:
        """One row's six cells (#939, #940, #1436): read-only
        items, the workspace's id on the name cell for the hold,
        the status and created cells carrying their sort data."""
        name = text_item(model.label)
        name.setData(ROW_ID_ROLE, model.id)
        self.table.setItem(index, NAME_COLUMN, name)
        self.table.setItem(
            index, STATUS_COLUMN, read_only_item(StateItem(model))
        )
        self.table.setItem(index, ID_COLUMN, text_item(model.id))
        self.table.setItem(
            index, IMAGE_COLUMN, read_only_item(ImageItem(model.image))
        )
        digest = text_item(model.image_hash)
        self.table.setItem(index, IMAGE_HASH_COLUMN, digest)
        self.table.setItem(
            index, CREATED_COLUMN, read_only_item(CreatedItem(model))
        )
        self.fill_actions(index, model)

    def fill_actions(self, index: int, model: WorkspaceRow) -> None:
        """One row's action cell (#972): the start/stop toggle
        reading the model's own action — the play gesture while
        the workspace stands stopped or only created, the stop
        sign otherwise — with the shell button beside it. The
        clicks act on this row's workspace, not the selection.
        """
        toggle = QtWidgets.QToolButton(self.table)
        toggle.setIcon(self.style().standardIcon(TOGGLE_ICONS[model.action]))
        toggle.setToolTip(model.action.capitalize())
        # A rebuild under a standing flight keeps the gate (#972):
        # the cells are new, the one-flight rule is not.
        toggle.setEnabled(not self.action_pending)
        toggle.clicked.connect(
            lambda: self.toggle_workspace((model.id, model.label))
        )
        shell = QtWidgets.QToolButton(self.table)
        shell.setIcon(
            self.style().standardIcon(
                QtWidgets.QStyle.StandardPixmap.SP_ComputerIcon
            )
        )
        shell.setToolTip("Open a shell")
        shell.clicked.connect(lambda: self.shell_requested.emit(model.id))
        cell = QtWidgets.QWidget(self.table)
        row = QtWidgets.QHBoxLayout(cell)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(toggle)
        row.addWidget(shell)
        self.table.setCellWidget(index, ACTION_COLUMN, cell)
        self.row_actions[model.id] = toggle

    def rows_unchanged(self, models: list[WorkspaceRow]) -> bool:
        """Whether the table already reads exactly as the models
        do (#939): same rows, whatever order each side sits in —
        the standing sort orders one set of rows the one
        deterministic way, so equal sets need no rebuild — with
        the image read by its whole value, an elided display and
        all. An unchanged answer this way rebuilds nothing."""
        if self.table.rowCount() != len(models):
            return False
        shown = self.displayed_texts()
        return shown is not None and shown == self.model_texts(models)

    def displayed_texts(self) -> list[tuple[str, ...]] | None:
        """The table's rows as comparable tuples (#939) — the
        image by its whole value — sorted, or ``None`` when any
        cell stands missing."""
        texts = []
        for row in range(self.table.rowCount()):
            items = [
                item
                for column in range(len(COLUMNS))
                if (item := self.table.item(row, column)) is not None
            ]
            if len(items) < len(COLUMNS):
                return None
            texts.append(
                (
                    items[NAME_COLUMN].text(),
                    items[STATUS_COLUMN].text(),
                    items[ID_COLUMN].text(),
                    items[IMAGE_COLUMN].data(IMAGE_ROLE),
                    items[IMAGE_HASH_COLUMN].text(),
                    items[CREATED_COLUMN].text(),
                )
            )
        return sorted(texts)

    def model_texts(self, models: list[WorkspaceRow]) -> list:
        """The models as the same comparable tuples (#939),
        sorted the same way."""
        return sorted(
            (
                model.label,
                state_text(model),
                model.id,
                model.image,
                model.image_hash,
                model.created,
            )
            for model in models
        )

    @QtCore.Slot(str, object)
    def on_succeeded(self, key: str, result: object) -> None:
        """One answered call (#939, #940): a listing rebuilds the
        table — the presenter's plain data in — with the status
        line clearing (the flash names a failure the next answer
        resolved); an action's answer lands the flight and
        refreshes the listing, which shows what the action moved,
        and the batch's own answer (#1537) lands the batch whole.
        Another key's answer is not this screen's to take."""
        if key == LIST_KEY:
            self.listing_landed(result)
        elif key == STORAGE_KEY:
            self.storage_landed(result)
        elif key == DELETE_MANY_KEY:
            self.deletions_landed(result)
        elif key in (START_KEY, STOP_KEY, DELETE_KEY, CLONE_KEY):
            self.single_action_landed(key, result)

    def single_action_landed(self, key: str, result: object) -> None:
        """One action's landing (#940): the flight's label beside
        the status the answer carries, then the listing refresh
        that shows what the action moved."""
        label = self.action_flight[1] if self.action_flight else ""
        self.action_landed()
        self.outcome(action_reply(key, label, result))
        self.refresh()

    def listing_landed(self, result: object) -> None:
        """One answered listing (#939, #940): the table rebuilds
        from the answer, and a standing outage resolves — the
        daemon answered, and the recovery flashes once in the
        outage's place (#1129). A refusal or an action's outcome
        flash runs its own span (#776's mask): a listing answer
        landing inside it cannot wipe the outcome the operator
        just read."""
        self.pending = False
        # The daemon's own rows stand beside the models (#986):
        # the editor seeds from the row's whole facts — the
        # sizes the model carries no cell for — so the last
        # answer's rows stay keyed by id beside their models.
        # An answer that is not a listing reads as none.
        rows = result if isinstance(result, list) else []
        self.daemon_rows = {row.get("id"): row for row in rows}
        self.set_rows(workspace_rows(rows))
        self.recover(RECOVERY_TEXT)
        self.resolve_outage()
        self.load_storage()
        self.serve_due()

    def serve_due(self) -> None:
        """The poke a flight skipped (#1129): served the moment
        no flight stands — one more read, the TUI listing's own
        arm (#1019), so a serve poke or a frame landing mid-flight
        still gets its read."""
        if not self.refresh_due:
            return
        self.refresh_due = False
        self.refresh()

    @QtCore.Slot(str, object)
    def on_failed(self, key: str, failure: RestFailure) -> None:
        """One refused call (#939, #940): the failure flashes on
        the status line — an outage (the daemon answered nothing)
        stands until an answer resolves it, and a refusal is an
        answer: a standing outage resolves behind the refusal's
        own flash — and the rows already on screen stand: the
        operator keeps the list the last answer built, and a
        failed action takes nothing away either. The batch's own
        failure (#1537) refreshes behind its flash — the flight
        never ran, so the listing answers with the truth.
        Another key's failure is not this screen's to show."""
        if key in (
            START_KEY,
            STOP_KEY,
            DELETE_KEY,
            DELETE_MANY_KEY,
            CLONE_KEY,
        ):
            self.action_landed()
            self.refuse(str(failure), reach=failure.reach)
            if key == DELETE_MANY_KEY:
                self.refresh()
            return
        if key == STORAGE_KEY:
            # The TUI strip's own silence (#849): the strip is a
            # detail beside a listing that reports its failures —
            # the standing figures stay, an honest dash until one
            # lands.
            self.storage_pending = False
            return
        if key != LIST_KEY:
            return
        self.pending = False
        self.refuse(str(failure), reach=failure.reach)
        self.note_outage(failure.reach)
        self.serve_due()

    @QtCore.Slot(QtCore.QModelIndex)
    def open_current(self, index: QtCore.QModelIndex) -> None:
        """One activated row opened (#945): the workspace the
        index names, by the id its row carries — the page the
        shell swaps to."""
        name = self.table.item(index.row(), NAME_COLUMN)
        if name is not None:
            self.opened.emit(name.data(ROW_ID_ROLE))

    @QtCore.Slot()
    def sync_actions(self) -> None:
        """The row toggles' state (#972): one action flight at a
        time — every row's toggle stands disabled while one is
        out. The strip rides the same signal: the hold moved, the
        detail follows. The page's own row (#1011) rides it too:
        Edit, Clone, and Remove take a held row besides the
        flight's gate."""
        for toggle in self.row_actions.values():
            toggle.setEnabled(not self.action_pending)
        held = self.held_workspace() is not None
        self.edit_button.setEnabled(held and not self.action_pending)
        self.clone_button.setEnabled(held and not self.action_pending)
        self.remove_button.setEnabled(held and not self.action_pending)
        self.update_detail()

    @QtCore.Slot()
    def request_create(self) -> None:
        """The Add action (#1011): the create dialog's ask crosses
        to the shell that owns the bridge — the same dialog the
        tab strip's plus badge once opened (#962), the dialog's
        own landed create refreshing this listing behind it."""
        self.create_requested.emit()

    @QtCore.Slot()
    def edit_held(self) -> None:
        """The page's Edit action (#1011): the held row opens the
        editor — the same path the row's context menu takes —
        with nothing held deciding nothing."""
        held = self.held_workspace()
        if held is not None:
            self.edit_workspace(held)

    @QtCore.Slot()
    def remove_held(self) -> None:
        """The page's Remove action (#1011, #1537): the whole
        selection removes behind the one confirmation that names
        it, with nothing selected deciding nothing."""
        self.delete_workspaces(self.selected_workspaces())

    @QtCore.Slot()
    def clone_held(self) -> None:
        """The page's Clone action (#1063): the held row opens the
        name prompt — the same path the row's context menu takes —
        with nothing held deciding nothing."""
        held = self.held_workspace()
        if held is not None:
            self.clone_workspace(held)

    def update_detail(self) -> None:
        """The detail strip's content (#849, the GUI's read):
        the held row's one line — nothing held, the strip
        blanks."""
        held = self.held_workspace()
        model = self.rows_by_id.get(held[0]) if held else None
        if model is None:
            self.detail.setText("")
            return
        self.detail.setText(
            detail_text(model, self.storage_used.get(model.id))
        )

    def load_storage(self) -> None:
        """The strip's storage cache refresh (#849): one flight
        out beside the rows, cached between listings — the
        listing's repaint never waits on the disk walk behind
        the capacity report."""
        if self.storage_pending:
            return
        self.storage_pending = True
        self.bridge.call(STORAGE_KEY, "storage")

    def storage_landed(self, report: object) -> None:
        """The capacity report into the strip's cache (#849):
        the per-workspace root-plus-home cost, keyed by id. A
        report that predates the per-row fields keeps the
        standing figures."""
        self.storage_pending = False
        self.storage_used = workspace_costs(
            report if isinstance(report, dict) else {}
        )
        self.update_detail()

    def action_landed(self) -> None:
        """An action flight's end (#940): the buttons take clicks
        again and the flight's target clears."""
        self.action_pending = False
        self.action_flight = None
        self.sync_actions()

    def toggle_workspace(self, workspace: tuple[str, str]) -> None:
        """One row's toggle click (#972): the model's own action
        picks the verb — start reads no confirmation, stop asks
        first — and the flight guards the whole table, exactly
        the selection actions' rule (#940)."""
        model = self.rows_by_id.get(workspace[0])
        if model is None or self.action_pending:
            return
        if model.action == "start":
            self.start_workspace(workspace)
        else:
            self.stop_workspace(workspace)

    def start_workspace(self, workspace: tuple[str, str]) -> None:
        """The start action (#940, #972): the workspace starts
        through the bridge, and the list refreshes when the
        daemon answers."""
        if self.action_pending:
            return
        self.action_pending = True
        self.action_flight = workspace
        self.sync_actions()
        self.bridge.call(START_KEY, "start", workspace[0])

    def stop_workspace(self, workspace: tuple[str, str]) -> None:
        """The stop action (#940, #972): the workspace stops
        after the operator confirms — a refusal sends nothing to
        the daemon."""
        if self.action_pending:
            return
        if not self.confirm_stop(workspace[1]):
            return
        self.action_pending = True
        self.action_flight = workspace
        self.sync_actions()
        self.bridge.call(STOP_KEY, "stop", workspace[0])

    def delete_workspace(self, workspace: tuple[str, str]) -> None:
        """The Delete action (#972): the workspace removes after
        the operator confirms, its data with it — a refusal
        sends nothing to the daemon."""
        if self.action_pending:
            return
        if not self.confirm_delete(workspace[1]):
            return
        self.action_pending = True
        self.action_flight = workspace
        self.sync_actions()
        self.bridge.call(DELETE_KEY, "remove", workspace[0])

    def delete_workspaces(self, workspaces: list[tuple[str, str]]) -> None:
        """Route the delete ask (#1537): one workspace behind the
        single question the row's own menu keeps, several behind
        the one confirmation that names them all."""
        if len(workspaces) == 1:
            self.delete_workspace(workspaces[0])
        elif workspaces and not self.action_pending:
            self.delete_many(workspaces)

    def delete_many(self, workspaces: list[tuple[str, str]]) -> None:
        """The batch delete (#1537): one confirmation names every
        workspace, then one flight carries the batch whole. No
        per-workspace flight interleaves — the one
        ``action_pending`` gate, the single actions' own rule
        (#940) — and the flash tells the operator the batch is
        out before its answer names what moved."""
        if not confirm_workspace_deletions(
            self, [name for _, name in workspaces]
        ):
            return
        self.action_pending = True
        self.sync_actions()
        self.flash(f"Deleting {len(workspaces)} workspaces")
        self.bridge.call(DELETE_MANY_KEY, "remove_many", workspaces)

    def deletions_landed(self, result: object) -> None:
        """The batch's answer (#1537): the summary counts the
        removals, names each refusal, and counts the workspaces
        the daemon never reached — an outage stops the batch at
        its first reach failure, the rest unattempted. An
        outage among the failures stands on the line until an
        answer resolves it, the flash contract the single
        actions keep, and the rows stand with it: the refresh
        waits for the daemon's next answer, so the LIST behind
        it cannot wipe the summary the operator is reading. A
        batch without an outage refreshes at once, which shows
        what it moved."""
        if not isinstance(result, tuple):  # pragma: no cover —
            # the bridge delivers remove_many's own tuple or
            # routes the flight to on_failed; an answer of
            # another shape reaches this screen through no arm.
            self.action_landed()
            self.refresh()
            return
        removed, failures, untried = result
        outage = any(failure.reach for _, failure in failures)
        self.action_landed()
        message = deletions_reply_text(removed, failures, untried)
        if failures:
            self.refuse(message, reach=outage)
        else:
            self.outcome(message)
        if not outage:
            self.refresh()

    def clone_workspace(self, workspace: tuple[str, str]) -> None:
        """The Clone action (#1063, the daemon's #773 route): the
        name prompt first — a clone needs a name the daemon's
        grammar takes, and the daemon owns the stopped-source
        rule — and a submitted name clones the workspace through
        the bridge, one action flight out like the others. A
        cancelled, empty, or refused prompt sends nothing (#1533)."""
        if self.action_pending:
            return
        name = prompt_workspace_name(
            self, "Clone workspace", f"Clone {workspace[1]} into:"
        )
        if name is None:
            return
        self.action_pending = True
        self.action_flight = workspace
        self.sync_actions()
        self.bridge.call(CLONE_KEY, "clone", workspace[0], name)

    def edit_workspace(self, workspace: tuple[str, str]) -> None:
        """The Edit action (#986, #1284): the editor opens over the
        list seeded from the row's own facts — the create dialog's
        shape, the name, the sizes and topology editable — and a
        landed edit closes it and refreshes the listing behind
        it, which shows the new name and the pending marker the
        row grows. A row the last answer dropped names itself on
        the status line — the editor seeds from the row's whole
        facts or not at all."""
        row = self.daemon_rows.get(workspace[0])
        if row is None:
            self.flash(
                f"{workspace[1]} left the listing — refresh and retry the edit"
            )
            return
        dialog = EditDialog(self.bridge, row, self)
        dialog.accepted.connect(self.refresh)
        dialog.exec()

    def confirm_stop(self, label: str) -> bool:
        """Stop's confirmation (#940, #1014): the question names
        the workspace — No the default, both centered on the
        main window — a stop is the operator's call, not the
        pointer's."""
        return confirm(self, "Stop workspace", f"Stop {label}?")

    def confirm_delete(self, label: str) -> bool:
        """Delete's confirmation (#972, #1014): the question
        names the workspace and its cost — the data goes with
        it — No the default, both centered on the main window,
        the stop question's own rule."""
        return confirm(
            self, "Delete workspace", f"Delete {label}? Its data goes with it."
        )

    @QtCore.Slot(QtCore.QPoint)
    def menu_requested(self, pos: QtCore.QPoint) -> None:
        """A right-click on a row opens its menu (#972): the same
        actions the row's buttons carry — start or stop per the
        model's own action, a shell — beside Clone behind its
        name prompt (#1063) and Delete behind its own
        confirmation. A press on no row opens nothing."""
        menu = self.row_menu(self.table.rowAt(pos.y()))
        if menu is not None:
            menu.popup(self.table.viewport().mapToGlobal(pos))

    def row_menu(self, row: int) -> QtWidgets.QMenu | None:
        """The row's menu (#972, #986, #1063) — ``None`` for a row
        the table does not hold. Edit joins the row's own verb,
        the shell, and Clone behind its name prompt. Delete
        follows the selection (#1537): the whole set when the
        row is in it, the row's own workspace when it is not."""
        name = self.table.item(row, NAME_COLUMN)
        if name is None:
            return None
        workspace = (name.data(ROW_ID_ROLE), name.text())
        model = self.rows_by_id.get(workspace[0])
        verb = model.action if model is not None else "start"
        menu = QtWidgets.QMenu(self.table)
        menu.addAction("Edit", lambda: self.edit_workspace(workspace))
        menu.addAction(
            verb.capitalize(),
            lambda: self.toggle_workspace(workspace),
        )
        menu.addAction(
            "Open a shell",
            lambda: self.shell_requested.emit(workspace[0]),
        )
        menu.addAction("Clone", lambda: self.clone_workspace(workspace))
        selected = self.selected_workspaces()
        delete_targets = selected if workspace in selected else [workspace]
        menu.addAction(
            "Delete", lambda: self.delete_workspaces(delete_targets)
        )
        return menu

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        """The screen's refresh at open (#939, #1019): the
        standing tick is gone — the listing re-reads on the
        listing-affecting frames the events feed pushes
        (:meth:`refresh` and the feed's serve pokes below) —
        and a re-show refreshes, the screen's own answer for
        the frames that landed while it was hidden. A wrapper
        without its ``status`` (#959) refreshes nothing: Qt
        can deliver events to a screen whose construction
        never finished, and to the empty wrapper PySide6
        raises at teardown for a C++ object that outlived its
        Python one."""
        if getattr(self, "status", None) is not None:
            self.refresh()
        super().showEvent(event)

    def eventFilter(
        self, watched: QtCore.QObject, event: QtCore.QEvent
    ) -> bool:
        """The screen's three filtered surfaces (#939, #972,
        #964): a press on the grid's blank space below the rows,
        a press on the action column's header, and the pane's
        own viewport resize — the columns re-flowing against the
        width the pane actually took. A wrapper without its
        ``table`` (#959) filters nothing: the event goes to
        Qt's own handling."""
        table = getattr(self, "table", None)
        if table is None:
            return super().eventFilter(watched, event)
        self.pane_resized(watched, event)
        if self.header_press(watched, event):
            return True
        if self.blank_press(watched, event):
            return True
        return super().eventFilter(watched, event)

    def pane_resized(self, watched: QtCore.QObject, event) -> None:
        """The pane's own viewport resize (#964): the columns
        re-flow against the width the pane actually took — the
        screen's own resize event reads the viewport one layout
        pass behind, and every widen left its last delta as
        blank space beside the rows, a maximized window most of
        all. The event still reaches Qt: a viewport's resize is
        Qt's to finish."""
        if watched is self.table.viewport() and (
            event.type() == QtCore.QEvent.Type.Resize
        ):
            size_columns(self.table)

    def blank_press(self, watched: QtCore.QObject, event) -> bool:
        """Whether this event is a press on the grid's blank
        space (#939): the hold stands until a row click, a
        refresh's rebuild, or the workspace leaving the listing
        moves it."""
        return (
            watched is self.table.viewport()
            and event.type() == QtCore.QEvent.Type.MouseButtonPress
            and not self.table.indexAt(event.position().toPoint()).isValid()
        )

    def header_press(self, watched: QtCore.QObject, event) -> bool:
        """Whether this event is a press on the action column's
        header (#972): the one header a click must not sort — the
        press never reaches the view, so the standing sort stands.
        """
        header = self.table.horizontalHeader()
        return (
            watched is header.viewport()
            and event.type() == QtCore.QEvent.Type.MouseButtonPress
            and header.logicalIndexAt(event.position().toPoint())
            == ACTION_COLUMN
        )

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
        """A resized pane re-flows the columns (#939): the
        minimums follow the contents whatever the pane's width,
        and the spare fills the pane's new width. A wrapper
        without its ``table`` (#959) sizes nothing."""
        if getattr(self, "table", None) is not None:
            size_columns(self.table)
        super().resizeEvent(event)
