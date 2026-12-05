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
line. A workspace the row reads as running asks the restart
question before its sizes post (#1323, the TUI edit dialog's
#380 ask widened by the start that brings the workspace back):
**Yes** stops the workspace, applies the edit behind the stop,
and starts the workspace again — a stale row that meets the
daemon's running refusal asks the same question. The modal
dialog on the list page stays (#1321): quick edits from the
list keep their path.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time, and the
workspace page (itself lazily imported) owns the import.
"""

from PySide6 import QtCore, QtWidgets

from ..resize import (
    EDIT_FREE_STATUSES,
    SIZE_FACTS,
    display_name,
    resize_message,
)
from .edit import NAME_FIELD, edit_ask, edit_seeds, editor_fields
from .forms import TintedLabel, confirm
from .kinds import ERROR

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

#: The stop flight's key stem (#1323): the restart's first
#: step, its own key beside the edit flights'.
STOP_STEM = "edit-tab-stop"

#: The start flight's key stem (#1323): the restart's last
#: step.
START_STEM = "edit-tab-start"

#: The rename's in-flight note (#1321), the dialog's own word.
RENAMING = "renaming …"

#: The resize's in-flight note (#1321), the dialog's own word.
RESIZING = "resizing …"

#: The stop's in-flight note (#1323).
STOPPING = "stopping …"

#: The start's in-flight note (#1323).
STARTING = "starting …"

#: The restart question's title (#1323), the confirm boxes'
#: own shape: a noun for the action the box asks about.
RESTART_TITLE = "Restart workspace"

#: The running-resize refusal's marker (#1323): the tail every
#: guard the resize route takes answers with — the row-status
#: guard and the live-seam guard both end their refusal with the
#: stop it names (#1319's wording), and the tab matches it
#: against the verbatim text the way the Egress tab matches its
#: own confirm marker, so the spellings cannot drift apart
#: quietly.
RUNNING_MARKER = "stop it before resizing it"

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
    standing row's value for it — the status the restart
    question's gate reads, the size facts the outcome line
    reads, and the identity pair the notes read. A fact absent
    from both sides still raises in the outcome line, the
    TUI's merge carrying the same shape: no route answers a
    row that short."""
    merged = dict(reply)
    for field in ("status", *NOTE_IDENTITY, *SIZE_FACTS):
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


def restart_question(row: dict) -> str:
    """The restart question's words (#1323): the row's label,
    the three steps a yes takes — the TUI's stop-and-resize
    question (#380) widened by the start that brings the
    workspace back."""
    return f"Stop {display_name(row)}, apply the edit, and start it again?"


def skipped_note(row: dict) -> str:
    """The question's no-note (#1323), the TUI's own words: the
    edit did not send, the workspace keeps the sizes it
    holds."""
    return f"edit skipped — {display_name(row)} keeps its sizes"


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
        # The restart arm (#1323): a yes on the question stands
        # it — the resize's landing then owes the start that
        # brings the workspace back.
        self.restarting = False
        self.seq = 0
        self.flight_key = ""
        self.note = TintedLabel("", self)
        self.note.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.TextSelectableByMouse
        )
        form = QtWidgets.QFormLayout()
        self.fields: dict[str, QtWidgets.QLineEdit] = {}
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
        # The action row rides the pane's foot (#1323): the
        # Mounts and Proxies shape — the content above, the
        # buttons and the note line pinned to the bottom — with
        # the stretch between standing in for the table those
        # tabs fill the pane with.
        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(form)
        layout.addStretch(1)
        layout.addLayout(buttons)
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
        self.restarting = False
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

    def standing_row(self) -> dict:
        """The row the notes and questions read (#1321): the
        landed row the tab stands on — Apply stands dark until
        one lands, and every flight the restart arm takes
        follows one that did."""
        # The send and landing gates hold a row landed: a form
        # that never read one can neither ask, land, nor note.
        assert self.row is not None
        return self.row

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
        rename, body, error = edit_ask(
            self.field_values(), self.seeds, nothing_note=NOTHING_NOTE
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
            # A whole ask without a rename half carries its
            # sizes: the nothing-moved refusal answered above.
            assert body is not None
            self.send_sizes(body)

    def field_values(self) -> dict:
        """The form's values by field: every line edit's text,
        the ask's own read."""
        return {field: edit.text() for field, edit in self.fields.items()}

    def send_sizes(self, body: dict) -> None:
        """The sizes' half's turn to send (#1323, the TUI dialog's
        own gate): a workspace the row reads as stopped — or
        otherwise free — takes the resize flight at once; one
        the row reads as running takes the restart question
        instead, a flight the daemon would only refuse. The
        rename's landing and the submit's own path both come
        here."""
        if (self.row or {}).get("status") not in EDIT_FREE_STATUSES:
            self.ask_restart()
            return
        self.send_resize(body)

    def ask_restart(self, refusal: str = "") -> None:
        """The restart question (#1323): the row the tab holds
        reads running — the pre-send check's own arm — or the
        daemon's running refusal landed on a row the tab read as
        stopped (the stale-row arm, *refusal* carrying its
        words). A yes stands the restart arm and stops the
        workspace, the edit applying behind the stop and the
        start closing it; a no ends the ask with nothing sent —
        the refusal's own words on the note line when the daemon
        refused, the skipped note when the check caught it
        first."""
        if confirm(self, RESTART_TITLE, restart_question(self.standing_row())):
            self.restarting = True
            self.send_stop()
            return
        if refusal:
            self.refused(refusal)
            return
        self.skipped()

    def skipped(self) -> None:
        """The question's no (#1323): nothing sends, the pending
        ask ends, and the note says the workspace keeps its
        sizes — the form keeps the operator's edit for a later
        Apply."""
        self.pending = False
        self.restarting = False
        self.pending_sizes = None
        self.flight = None
        self.flight_key = ""
        self.sync_buttons()
        self.note.say(skipped_note(self.standing_row()))

    def send_stop(self) -> None:
        """The restart's first flight out (#1323): the stop route
        the list's own toggle drives, under the tab's own key —
        the graceful shutdown completes inside the request, its
        answer a stopped row the resize follows."""
        self.note.say(STOPPING)
        self.seq += 1
        self.flight_key = f"{STOP_STEM}-{self.seq}"
        self.flight = self.bridge.call(
            self.flight_key, "stop", self.workspace_id
        )

    def send_start(self) -> None:
        """The restart's last flight out (#1323): the start route,
        under the tab's own key beside the stop's."""
        self.note.say(STARTING)
        self.seq += 1
        self.flight_key = f"{START_STEM}-{self.seq}"
        self.flight = self.bridge.call(
            self.flight_key, "start", self.workspace_id
        )

    def send_resize(self, body: dict) -> None:
        """One resize flight out (#1321, #1284): under the tab's
        own key, the note saying the send — the submit's own
        path, the rename's landing, and the restart's stop
        landing all take it."""
        self.note.say(RESIZING)
        self.seq += 1
        self.flight_key = f"{RESIZE_STEM}-{self.seq}"
        self.flight = self.bridge.call(
            self.flight_key, "resize", self.workspace_id, body
        )

    @QtCore.Slot(str, object)
    def on_succeeded(self, key: str, result: object) -> None:
        """One answered flight (#1321, #1323): the stem the key
        carries names the step its answer finishes — the edit's
        rename and resize, the restart's stop and start — the
        answer's row reseeding behind each and the page behind
        taking the ones that answer whole rows. Another key's
        answer is not this tab's to take."""
        if not self.flight_key or key != self.flight_key:
            # Another surface's answer, or a flight this tab no
            # longer holds — a switch cancelled it, or its
            # delivery raced one — is not this tab's to take.
            return
        self.land(key, result)

    def land(self, key: str, result: object) -> None:
        """The flight's landing slot (#1323): the dispatch the
        stems carry, the answer shaped into the row the landing
        takes."""
        fresh = result if isinstance(result, dict) else {}
        if key.startswith(RENAME_STEM):
            self.rename_landed(fresh)
        elif key.startswith(RESIZE_STEM):
            self.resize_landed(fresh)
        elif key.startswith(STOP_STEM):
            self.stop_landed(fresh)
        else:
            # The start arm is the residual, deliberately: every
            # key the tab mints carries one of the four stems, so
            # a fifth stem joins this dispatch with its own arm.
            self.start_landed(fresh)

    def rename_landed(self, fresh: dict) -> None:
        """A landed rename (#1321, #1284): the answer's fresh row
        reseeds — the field's new name is the tab's own seed, so
        a retry reads the field as unchanged and reverting it
        renames back — then the sizes waiting behind it take
        their turn, or the name-only edit finishes on the
        rename's own answer, the note naming the label pair."""
        old = self.seeds.get(NAME_FIELD) or ""
        self.take_row(fresh)
        if self.pending_sizes is not None:
            self.flight = None
            self.flight_key = ""
            self.row_updated.emit(self.row)
            self.send_sizes(self.pending_sizes)
            return
        self.pending = False
        self.flight = None
        self.flight_key = ""
        self.sync_buttons()
        self.note.say(renamed_note(old, self.standing_row()))
        self.row_updated.emit(self.row)

    def stop_landed(self, fresh: dict) -> None:
        """A landed stop (#1323): the answer's stopped row lands
        (a partial row — the stop route answers the pair — the
        merge holding the tab's standing facts beside it), and
        the sizes that waited behind the question send on the
        stopped ground. The page behind reads the stop through
        the frames the route announces, not the partial row."""
        self.take_row(fresh)
        self.send_resize(self.pending_sizes or {})

    def resize_landed(self, fresh: dict) -> None:
        """A landed resize (#1321, #1323): the answer's fresh row
        reseeds. The restart arm sends the start that closes it
        — the note keeps its in-flight word until the start's
        own landing — and the plain arm finishes here, the note
        naming the outcome in the CLI's own words and the page
        behind taking the row."""
        body = self.pending_sizes or {}
        self.take_row(fresh)
        if self.restarting:
            self.restarting = False
            # The sizes' body waits for the start's own landing
            # (#1323): the outcome line the restart ends on
            # reads it there.
            self.row_updated.emit(self.row)
            self.send_start()
            return
        self.pending_sizes = None
        self.pending = False
        self.flight = None
        self.flight_key = ""
        self.sync_buttons()
        # The merged row, not the bare reply (#1321): the merge's
        # whole point — an older daemon's answer still names its
        # sizes whole, and a reply short of the identity keeps the
        # pair the standing row holds.
        self.note.say(resize_message(self.standing_row(), body))
        self.row_updated.emit(self.row)

    def start_landed(self, fresh: dict) -> None:
        """A landed start (#1323): the answer's running row lands
        and the sequence finishes on it — the outcome line over
        the merged row, whose start reply carries no ``changes``,
        so nothing waits for a next boot: the boot the restart
        just made read the new facts. The page behind reads the
        start through the frames the route announces, not the
        partial row."""
        body = self.pending_sizes or {}
        self.pending_sizes = None
        self.pending = False
        self.flight = None
        self.flight_key = ""
        self.take_row(fresh)
        self.sync_buttons()
        self.note.say(resize_message(self.standing_row(), body))

    @QtCore.Slot(str, object)
    def on_failed(self, key: str, failure: object) -> None:
        """One refused flight (#1321, #1323): the running-resize
        refusal asks the restart question when it met a row the
        tab read as free (the stale-row arm), and every other
        refusal names itself on the note line — the error tint
        the tabs' notes wear — with the form standing on the
        operator's edit. Another key's failure is not this
        tab's to show."""
        if not self.flight_key or key != self.flight_key:
            return
        if self.asked_restart(key, str(failure)):
            return
        if key.startswith(START_STEM):
            self.start_refused(str(failure))
            return
        self.refused(str(failure))

    def asked_restart(self, key: str, message: str) -> bool:
        """Whether this refusal asks the restart question
        (#1323): the resize's running refusal — the marker the
        guards' words carry — on a row the tab read as free,
        and never inside a restart the operator already
        answered (a stop that landed, a resize that still
        refused, answers plain: the loop ends here)."""
        if self.restarting or not key.startswith(RESIZE_STEM):
            return False
        if RUNNING_MARKER not in message:
            return False
        self.ask_restart(message)
        return True

    def refused(self, message: str) -> None:
        """The plain refusal's landing (#1321): the note carries
        it, the Apply returns, and the form stands with the
        operator's edit in it — the sizes that waited behind a
        refused rename ride nothing until a retry sends them
        whole, and a refused resize leaves the fields as the
        operator left them."""
        self.pending = False
        self.restarting = False
        self.flight = None
        self.flight_key = ""
        self.pending_sizes = None
        self.sync_buttons()
        self.note.say(f"refused: {message}", ERROR)

    def start_refused(self, message: str) -> None:
        """A refused start inside the restart (#1323): the edit
        landed and the workspace stands stopped — the note says
        both, the outcome line over the row the resize landed
        (its waiting clause honest again: the next boot, wherever
        it comes from, reads the new facts) and the start's own
        refusal behind it, so the operator reads what stands and
        where to take it — the list's start."""
        body = self.pending_sizes or {}
        self.pending_sizes = None
        self.pending = False
        self.restarting = False
        self.flight = None
        self.flight_key = ""
        self.sync_buttons()
        outcome = resize_message(self.standing_row(), body)
        self.note.say(
            f"{outcome}; the start was refused "
            f"and the workspace stays stopped — {message}",
            ERROR,
        )
