"""The workspace Edit tab (#1321): the page's in-place editor
for the workspace's own facts — the name, the VCPUs, the
memory, the root and home volumes — the edit dialog's fields
and ask (:mod:`msks.client.gui.edit`) as a tab beside Mounts,
so the operator edits where they stand instead of returning to
the list for the modal. The form seeds from the row at the
page's open and reseeds on the page's refresh, and a field the
operator changed keeps its own text: the daemon's answer
confirms what the operator sent, never what they typed. The
ask keeps the dialog's own ordering and rules (#986, #1284): a
changed name sends first through the rename route, the changed
sizes follow behind it through the resize route once the rename
lands, and the local rules (the whole numbers, the root's
grow-only floor, the size spellings) refuse before the daemon
sees them. A landed edit reseeds the fields from the answer's
fresh row, the note names the outcome in the CLI's own words,
and the page behind takes the row through ``row_updated``; a
refusal keeps the form standing with the reason on the note
line. The modal dialog on the list page stays (#1321): quick
edits from the list keep their path.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time, and the
workspace page (itself lazily imported) owns the import.
"""

from PySide6 import QtCore, QtWidgets

from ..resize import SIZE_FACTS, resize_message
from .edit import NAME_FIELD, edit_ask, edit_seeds, editor_fields
from .kinds import ERROR
from .tintedlabel import TintedLabel

#: The rename flight's key stem (#1321): each flight its own key
#: off it — ``edit-tab-rename-N``, one counter for the tab — the
#: per-flight rule the tabs share, so a late answer from a
#: cancelled flight reaches nothing and the dialog's own fixed
#: keys never collide with the tab's (both surfaces can hold a
#: flight at once: the operator can leave the page's edit
#: standing and open the list's dialog behind it).
RENAME_STEM = "edit-tab-rename"

#: The resize flight's key stem (#1321), beside the rename's.
RESIZE_STEM = "edit-tab-resize"

#: The rename's in-flight note (#1321), the dialog's own word.
RENAMING = "renaming …"

#: The resize's in-flight note (#1321), the dialog's own word.
RESIZING = "resizing …"

#: The nothing-moved note's tab wording (#1321): the dialog's
#: own note names the cancel button, a button the tab does not
#: carry.
NOTHING_NOTE = "nothing to edit — change the name or a size"

#: The identity facts the landing notes read (#1321): every
#: row the routes answer carries the pair — the rename's note
#: and the resize line's label both read it — and a reply short
#: of it keeps the standing row's pair.
NOTE_IDENTITY = ("id", "name")


def merged_row(reply: dict, standing: dict | None) -> dict:
    """The flight's reply as a whole row (#1321, the TUI page's
    own merge rule): a reply that predates a fact keeps the
    standing row's value for it — the size facts the outcome
    line reads and the identity pair the notes read. A fact
    absent from both sides still raises in the outcome line,
    the TUI's merge carrying the same shape: no route answers a
    row that short."""
    merged = dict(reply)
    for field in (*NOTE_IDENTITY, *SIZE_FACTS):
        if field not in merged and standing and field in standing:
            merged[field] = standing[field]
    return merged


def renamed_note(old: str, row: dict) -> str:
    """The rename's landing note (#1321), the TUI page's own
    words: the old label into the new, the id the rename never
    moves."""
    name = row.get("name") or row.get("id") or ""
    shown = old or row.get("id") or ""
    return f"renamed {shown} into {name} (id {row.get('id', '')})"


class EditTab(QtWidgets.QWidget):
    """The page's in-place editor for the workspace's own facts
    (#1321): the dialog's fields seeded from the row, the note
    line a refusal or an outcome names itself on, and the Apply
    button under the form. Every exchange walks the bridge — the
    rename first when both halves moved (#1284), the resize
    behind it — one flight at a time under the tab's own keys.
    The answer is the fresh daemon row: the fields reseed from
    it (the ones the operator left at their seeds following, the
    ones they changed standing) and the page behind takes it
    through ``row_updated``. A refusal keeps the form standing —
    the operator keeps the edit they made."""

    row_updated = QtCore.Signal(object)

    def __init__(self, bridge) -> None:
        super().__init__()
        self.bridge = bridge
        self.workspace_id = ""
        self.row: dict | None = None
        self.seeds: dict[str, str] = {}
        self.landed = False
        self.flight = None
        self.pending = False
        # The sizes waiting behind the rename's flight (#1284):
        # sent when the rename lands, rebuilt from the fields on
        # any retry.
        self.pending_sizes: dict | None = None
        self.seq = 0
        self.flight_key = ""
        self.note = TintedLabel("", self)
        self.note.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse
        )
        form = QtWidgets.QFormLayout()
        self.fields: dict[str, QtWidgets.QWidget] = {}
        for field, field_label in editor_fields():
            edit = QtWidgets.QLineEdit()
            self.fields[field] = edit
            form.addRow(field_label, edit)
        # No default button (#1321): the page's window is not the
        # form's own dialog, and Enter in another of the page's
        # line edits — a shell tab's rename — must not reach the
        # Apply button from across the page.
        self.apply_button = QtWidgets.QPushButton("Apply")
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(self.submit)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(self.apply_button)
        buttons.addStretch(1)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(buttons)
        layout.addStretch(1)
        layout.addWidget(self.note)
        bridge.succeeded.connect(self.on_succeeded)
        bridge.failed.connect(self.on_failed)

    def host(self, workspace_id: str, row: dict) -> None:
        """The page's open and row landings on the tab (#1321):
        a new workspace, or the open's blank row, resets, and a
        row landing while no flight stands reseeds the fields. A
        flight already out keeps its ground: its answer reseeds,
        and an older refresh's row cannot roll the posted edit
        back out from under it."""
        if workspace_id != self.workspace_id or not row:
            self.reset(workspace_id)
        if not self.pending:
            self.take_row(row)

    def reset(self, workspace_id: str) -> None:
        """The tab's reset (#1321): the flight the old page still
        has out cancels — its answer is not the new page's to
        take — the fields blank, the note clears, and the
        workspace the tab serves takes the new one."""
        if self.flight is not None and not self.flight.done():
            self.flight.cancel()
        self.flight = None
        self.pending = False
        self.pending_sizes = None
        self.flight_key = ""
        self.workspace_id = workspace_id
        self.landed = False
        self.row = None
        self.seeds = {}
        self.blank_fields()
        # A fresh page's note starts blank (#1321): the prior
        # page's refusal must not name itself on a form that
        # never asked.
        self.note.say("")
        self.sync_buttons()

    def blank_fields(self) -> None:
        """The fields cleared (#1321): the reset's own hard blank
        — the reseed never blanks a field, it only follows or
        keeps. The reset runs at the page's open, so the
        operator's unsubmitted edits leave with the open, not
        with the hide: a page the window's strip covers keeps
        them until Back returns through the list."""
        for edit in self.fields.values():
            edit.setText("")

    def take_row(self, row: dict) -> None:
        """The daemon's row into the tab's standing state
        (#1321): the row stands (merged whole, a reply that
        predates a fact keeping the standing value), the seeds
        re-take from it, and the fields reseed — the ones the
        operator left at their seeds following, the ones they
        changed keeping their own text. The Apply gate reads the
        merged row: a broken answer keeps the standing facts the
        form already holds, so a landed save never un-lands it."""
        self.row = merged_row(row, self.row)
        self.landed = bool(self.row)
        self.reseed(edit_seeds(self.row) if row else {})
        self.sync_buttons()

    def reseed(self, seeds: dict[str, str]) -> None:
        """The fields from the fresh seeds (#1321): a field left
        at its seed follows the row — a blank field a page that
        never landed reads as untouched, so the first row fills
        it — and a field the operator changed keeps its own
        text: the unsubmitted edit survives the refresh, and the
        daemon's answer confirms what the operator sent, never
        what they typed."""
        for field, edit in self.fields.items():
            if edit.text() == self.seeds.get(field, ""):
                edit.setText(seeds.get(field, ""))
        self.seeds = seeds

    @QtCore.Slot()
    def sync_buttons(self) -> None:
        """The Apply button's state (#1321): a landed row beside
        the one flight — a blank form cannot edit facts it never
        read, and a flight already out owns the send."""
        self.apply_button.setEnabled(self.landed and not self.pending)

    @QtCore.Slot()
    def submit(self) -> None:
        """The changed fields to the daemon (#1321, the dialog's
        own ask): a local refusal names itself on the note line
        and sends nothing; a changed name posts through the
        bridge's rename route first, the changed sizes waiting
        behind it; a sizes-only edit posts the resize body the
        same way."""
        if self.pending:
            return
        values = {field: self.fields[field].text() for field in self.fields}
        rename, body, error = edit_ask(
            values, self.seeds, nothing_note=NOTHING_NOTE
        )
        if error:
            self.note.say(error, ERROR)
            return
        self.pending = True
        self.pending_sizes = body
        self.sync_buttons()
        if rename is not None:
            self.note.say(RENAMING)
            self.seq += 1
            self.flight_key = f"{RENAME_STEM}-{self.seq}"
            self.flight = self.bridge.call(
                self.flight_key, "rename", self.workspace_id, rename
            )
        else:
            self.send_resize(body)

    def send_resize(self, body: dict) -> None:
        """One resize flight out (#1321, #1284): under the tab's
        own key, the note saying the send — the submit's own
        path and the rename's landing both take it."""
        self.note.say(RESIZING)
        self.seq += 1
        self.flight_key = f"{RESIZE_STEM}-{self.seq}"
        self.flight = self.bridge.call(
            self.flight_key, "resize", self.workspace_id, body
        )

    @QtCore.Slot(str, object)
    def on_succeeded(self, key: str, result: object) -> None:
        """One answered flight (#1321): the rename's landing and
        the resize's each take their own path, the answer's row
        reseeding behind both and the page behind taking it.
        Another key's answer is not this tab's to take."""
        if not self.flight_key or key != self.flight_key:
            # Another surface's answer, or a flight this tab no
            # longer holds — a switch cancelled it, or its
            # delivery raced one — is not this tab's to take.
            return
        fresh = result if isinstance(result, dict) else {}
        if key.startswith(RENAME_STEM):
            self.rename_landed(fresh)
        else:
            self.resize_landed(fresh)

    def rename_landed(self, fresh: dict) -> None:
        """A landed rename (#1321, #1284): the answer's fresh row
        reseeds — the field's new name is the tab's own seed, so
        a retry reads the field as unchanged and reverting it
        renames back — then the sizes waiting behind it send, or
        the name-only edit finishes on the rename's own answer,
        the note naming the label pair."""
        old = self.seeds.get(NAME_FIELD) or ""
        self.take_row(fresh)
        if self.pending_sizes is not None:
            self.send_resize(self.pending_sizes)
            self.row_updated.emit(self.row)
            return
        self.pending = False
        self.flight = None
        self.flight_key = ""
        self.sync_buttons()
        self.note.say(renamed_note(old, self.row))
        self.row_updated.emit(self.row)

    def resize_landed(self, fresh: dict) -> None:
        """A landed resize (#1321): the answer's fresh row
        reseeds, the note naming the outcome in the CLI's own
        words, and the page behind takes the row."""
        body = self.pending_sizes or {}
        self.pending_sizes = None
        self.pending = False
        self.flight = None
        self.flight_key = ""
        self.take_row(fresh)
        self.sync_buttons()
        # The merged row, not the bare reply (#1321): the merge's
        # whole point — an older daemon's answer still names its
        # sizes whole, and a reply short of the identity keeps the
        # pair the standing row holds.
        self.note.say(resize_message(self.row, body))
        self.row_updated.emit(self.row)

    @QtCore.Slot(str, object)
    def on_failed(self, key: str, failure: object) -> None:
        """One refused flight (#1321): the refusal names itself on
        the note line — the error tint the tabs' notes wear — and
        the form stands with the operator's edit in it: the sizes
        that waited behind a refused rename ride nothing until a
        retry sends them whole, and a refused resize leaves the
        fields as the operator left them. Another key's failure
        is not this tab's to show."""
        if not self.flight_key or key != self.flight_key:
            return
        self.pending = False
        self.flight = None
        self.flight_key = ""
        self.pending_sizes = None
        self.sync_buttons()
        self.note.say(f"refused: {failure}", ERROR)
