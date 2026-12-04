"""The edit-workspace ask and its dialog (#986): the GUI
counterpart of the TUI's edit dialog (#331) — the create
dialog's shape (:mod:`msks.client.gui.create`) seeded from
the workspace's row, the name, the sizes, and topology
editable, the other create-time fields out. The changed name
sends as its own flight through the route ``msks rename``
drives (#1284) — it touches the row alone and serves any
status — and the changed sizes send as one resize body through
the route ``msks resize`` drives, after the rename lands; a
name-only edit closes on the rename's own answer. A landed
pair closes the dialog and the list behind it refreshes, a
refusal keeps it standing with the failure on its note line —
the edit itself never lost. The size fields read the create
dialog's human forms (#1164) and seed in them: a workspace
created with 8192 MiB of memory opens the field as `8G`.
The module's ask arithmetic — :func:`edit_ask`,
:func:`edit_seeds`, :func:`editor_fields` — serves the
workspace page's Edit tab too (#1321,
:mod:`msks.client.gui.edittab`), the same ordering and the
same local rules on the in-place surface.

This module imports PySide6 at module scope — the same contract
as the create dialog's module: nothing imports it at CLI parse
time, and the screens that own the import (the lazily imported
list screen, the workspace page's tab beside it) load it on
the window path alone.
"""

import re

from PySide6 import QtCore, QtWidgets

from .dialogs import (
    SIZE_FIELDS,
    BridgeClose,
    Centered,
    parse_size,
    read_size,
    seed_size,
    whole_number,
)

#: The rename call's key (#1284): the name's own flight — sent
#: before the sizes' flight when both changed, and alone when
#: only the name did.
RENAME_KEY = "workspace-rename"

#: The resize call's key (#986): the one flight an open editor
#: owns — the dialog unhooks on close, so a late answer
#: reaches no one.
EDIT_KEY = "workspace-edit"

#: The editor's size and topology fields (#986, the create
#: form's own set minus its create-time half): the key the
#: body carries and the label the row shows, in walk order.
EDIT_FIELDS = (
    ("cpus", "VCPUs"),
    ("mem_mib", "Memory"),
    ("root_mib", "Root disk"),
    ("home_mib", "Home disk"),
)

#: The name field's key and label (#986, #1284): the row the
#: rename route edits, first among the fields.
NAME_FIELD = "name"
NAME_LABEL = "Name"

#: Whether the editor's name field rides the form (#986, #1284):
#: the daemon's rename route landed with #1284, so the field
#: edits from day one.
RENAME_SUPPORTED = True

#: The name's charset (#986, the daemon's create rule mirrored,
#: ``WORKSPACE_ID_PATTERN`` in the server's schemas): lowercase
#: letters, digits, and hyphens, an honest letter or digit first.
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")

#: The name's length bound (#986, the daemon's own): at most
#: 64 characters.
NAME_MAX = 64


def editor_fields(
    rename_supported: bool = RENAME_SUPPORTED,
) -> tuple[tuple[str, str], ...]:
    """The editor's fields (#986, #1284): the name ahead of the
    sizes and topology while the daemon's rename route exists
    (it landed with #1284); a false answers the sizes alone —
    exactly what the daemon accepts without the route."""
    if rename_supported:
        return ((NAME_FIELD, NAME_LABEL), *EDIT_FIELDS)
    return EDIT_FIELDS


def edit_seeds(row: dict) -> dict[str, str]:
    """The fields' seeded values (#986, #1164, the TUI edit's
    own arithmetic): every field's current value read off the
    workspace's row as the field's own text — the sizes in the
    human unit the field reads (`8G`, a size the spelling
    rounds in plain MiB), the vcpu count as its number, the
    name as its row fact."""
    seeds: dict[str, str] = {}
    for field, _label in EDIT_FIELDS:
        value = row.get(field)
        if value is None:
            seeds[field] = ""
        elif field in SIZE_FIELDS:
            seeds[field] = seed_size(int(value))
        else:
            seeds[field] = str(value)
    name = row.get("name")
    seeds[NAME_FIELD] = "" if name is None else str(name)
    return seeds


def name_error(value: str) -> str | None:
    """The name's constraints, checked where the operator can
    still edit (#986, #1284, the daemon's create rule mirrored):
    the DNS-label charset and the 64-character bound. A blank value
    keeps the workspace's current name — the rename is a change
    the operator makes, not a field the body requires."""
    if not value:
        return None
    if len(value) > NAME_MAX or not NAME_PATTERN.match(value):
        return (
            "name: lowercase letters, digits, and hyphens — an "
            f"ASCII letter or digit first, at most {NAME_MAX} characters"
        )
    return None


#: The nothing-moved note (#986, #1284): neither the name nor a
#: size moved — the ask the daemon never needs to see.
NOTHING_TO_EDIT = "nothing to edit — change the name or a size, or cancel"


def changed_name(values: dict, seeds: dict) -> str | None:
    """The changed name (#1284): the value that moved off its
    seed, None when it did not — a blank keeps the workspace's
    current name, and a value left at the seed rides nothing."""
    name = (values.get(NAME_FIELD) or "").strip()
    if name and name != (seeds.get(NAME_FIELD) or ""):
        return name
    return None


def asked_name(values: dict, seeds: dict) -> tuple[str | None, str | None]:
    """The name half of the ask (#1284): the changed name with
    its local refusal — the constraints checked where the
    operator can still edit, the change detection the seeds
    own."""
    error = name_error((values.get(NAME_FIELD) or "").strip())
    if error is not None:
        return None, error
    return changed_name(values, seeds), None


def edit_ask(
    values: dict, seeds: dict, nothing_note: str = NOTHING_TO_EDIT
) -> tuple[str | None, dict | None, str]:
    """The editor's whole ask (#986, #1284): the changed name and
    the changed sizes' body — either half None when only the
    other moved — or a local refusal as the note. The name moves
    through the rename route (the dialog sends it first, a flight
    the sizes' own flight waits behind), the sizes through the
    resize route. A blank or untouched name rides nothing — a
    blank keeps the workspace's current name — with the
    whole-number rule and the root's grow-only rule said locally,
    where the operator can still edit. Neither half moved refuses
    locally: the nothing-to-edit note, said on the note line in
    the caller's own wording — the dialog's names its cancel
    button, the page's Edit tab carries none (#1321).
    Answers ``(rename, body, "")`` on a whole ask and
    ``(None, None, note)`` on a local refusal."""
    rename, error = asked_name(values, seeds)
    if error is not None:
        return None, None, error
    body, error = land_sizes(values, seeds)
    if error is not None:
        return None, None, error
    if rename is None and body is None:
        return None, None, nothing_note
    return rename, body, ""


def land_sizes(values: dict, seeds: dict) -> tuple[dict | None, str | None]:
    """The changed sizes into the body (#986): every field the
    resize route moves, landed through its own rule — the note
    on the first local refusal, a None body with no error when
    no size moved (the caller owns the nothing-moved refusal:
    a rename standing beside the sizes is still a whole ask)."""
    body: dict = {}
    for field, _label in EDIT_FIELDS:
        error = land_field(
            field, (values.get(field) or "").strip(), seeds, body
        )
        if error is not None:
            return None, error
    return (body or None), None


def land_field(field: str, value: str, seeds: dict, body: dict) -> str | None:
    """One field into the body (#986): a blank field rides
    nothing, a sound value lands unless it states the seed's
    own number — the same size in a different spelling (`8G`
    for a seed of `8192M`) rides nothing either, so the daemon
    sees no no-op it must catch up. The note on a local
    refusal, ``None`` when the field landed or rode nothing."""
    if not value:
        return None
    number, error = read_field(field, value, seeds)
    if error is not None:
        return error
    if number != seeded_number(seeds, field):
        body[field] = number
    return None


def read_field(
    field: str, value: str, seeds: dict
) -> tuple[int | None, str | None]:
    """One field's value read (#986, #1164): its number when
    sound, or the note that refuses it — the field's own forms
    first, then the root's grow-only rule the root field adds.
    A blank value never reaches here."""
    number, error = read_number(field, value)
    if error is not None or field != "root_mib":
        return number, error
    # A size field that refused nothing always read its number:
    # the refusal arm above carried the None back.
    assert number is not None
    return number, root_error(number, seeds)


def read_number(field: str, value: str) -> tuple[int | None, str | None]:
    """A field value's number (#1164), or its note: the size
    forms a size field reads — the MiB count — and the
    whole-number rule the vcpu count checks."""
    if field in SIZE_FIELDS:
        return read_size(field, value)
    if whole_number(value):
        return int(value), None
    return None, f"{field}: a whole number"


def root_error(asked: int, seeds: dict) -> str | None:
    """The root's grow-only rule (#986, the daemon's own #187
    said locally): the overlay's partition table and filesystem
    belong to the guest, so a smaller root is refused before
    the daemon ever sees it, the current size in the unit the
    field reads (#1164). A row without a root fact — the seed
    reads blank — has no local floor; the daemon owns that
    one."""
    floor = seeded_number(seeds, "root_mib")
    if floor is not None and asked < floor:
        return f"the root only grows — it is {seeds['root_mib']}"
    return None


def seeded_number(seeds: dict, field: str) -> int | None:
    """The seed's own number (#986): the seed text read back
    through its field's forms (#1164 — a size seed spells its
    count exactly, so the read returns the row's number), None
    for a row that predates the fact and seeds blank, so any
    sound value the operator gives it lands."""
    seed = seeds.get(field)
    if not seed:
        return None
    if field in SIZE_FIELDS:
        return parse_size(seed)
    return int(seed)


class EditDialog(BridgeClose, Centered, QtWidgets.QDialog):
    """The edit form as a dialog (#986): the create dialog's
    layout seeded from the workspace's row, its exchanges
    carried the screens' way — each call through the bridge, the
    answer over its signals, failures on the note line. A
    dialog closed mid-flight cancels its own call and hears
    nothing after. The opener's widget lands as the parent
    (#1014): the dialog opens centered on the main window.

    The name and the sizes are two flights (#1284): the rename
    sends first — it touches the row alone and serves any status
    — and the sizes' resize sends after it lands, so the pair
    never half-applies in the other order. A name-only edit
    closes on the rename's own answer."""

    def __init__(self, bridge, row: dict, parent=None) -> None:
        super().__init__(parent)
        self.bridge = bridge
        self.row = row
        self.seeds = edit_seeds(row)
        self.flight = None
        # The sizes waiting behind the rename's flight (#1284):
        # sent when the rename lands, rebuilt from the fields on
        # any retry.
        self.pending_sizes: dict | None = None
        label = row.get("name") or row["id"]
        self.setWindowTitle("Edit workspace")
        self.note = QtWidgets.QLabel(f"Edit {label}")
        form = QtWidgets.QFormLayout()
        self.fields: dict[str, QtWidgets.QLineEdit] = {}
        for field, field_label in editor_fields():
            edit = QtWidgets.QLineEdit()
            edit.setText(self.seeds[field])
            self.fields[field] = edit
            form.addRow(field_label, edit)
        self.apply_button = QtWidgets.QPushButton("Apply")
        self.apply_button.setDefault(True)
        self.apply_button.clicked.connect(self.submit)
        cancel = QtWidgets.QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(self.apply_button)
        buttons.addWidget(cancel)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(self.note)
        layout.addLayout(form)
        layout.addLayout(buttons)
        self.hook_bridge(bridge)

    @QtCore.Slot(str, object)
    def on_succeeded(self, key: str, result: object) -> None:
        """One answered call (#986, #1284): a landed rename seeds
        the field's new name (a resize the operator retries from
        the standing dialog reads the field as its own seed, and
        reverting it renames back) and sends the sizes waiting
        behind it, or closes the dialog when none waited (the
        name-only edit's own close); a landed resize closes the
        dialog — the list behind it refreshes through the
        accepted signal the screen connected. Another key's
        answer is not this dialog's to take."""
        if key == RENAME_KEY:
            # The rename's answer is the workspace's own row; a
            # stranger's shape keeps the seed the operator's
            # edit left.
            answer = result if isinstance(result, dict) else {}
            self.seeds[NAME_FIELD] = str(
                answer.get("name", self.seeds[NAME_FIELD])
            )
            if self.pending_sizes is not None:
                body, self.pending_sizes = self.pending_sizes, None
                self.note.setText("resizing …")
                self.flight = self.bridge.call(
                    EDIT_KEY, "resize", self.row["id"], body
                )
                return
            self.accept()
            return
        if key == EDIT_KEY:
            self.accept()

    @QtCore.Slot(str, object)
    def on_failed(self, key: str, failure: object) -> None:
        """One refused call (#986): the failure — the bridge's
        carried :class:`~msks.client.data.RestFailure` — lands on
        the note line, the apply button returns, and the dialog
        stands: the operator keeps the edit they made. A refused
        rename keeps the sizes waiting with it — nothing
        half-applies."""
        if key not in (RENAME_KEY, EDIT_KEY):
            return
        self.apply_button.setEnabled(True)
        self.note.setText(str(failure))

    @QtCore.Slot()
    def submit(self) -> None:
        """The changed fields to the daemon (#986, #1284): a local
        refusal notes itself and sends nothing; a changed name
        posts through the bridge's rename route with the apply
        button held until the answer, the changed sizes waiting
        behind it; a sizes-only edit posts the resize body the
        same way."""
        values = {field: self.fields[field].text() for field in self.fields}
        rename, body, error = edit_ask(values, self.seeds)
        if error:
            self.note.setText(error)
            return
        self.apply_button.setEnabled(False)
        self.pending_sizes = body
        if rename is not None:
            self.note.setText("renaming …")
            self.flight = self.bridge.call(
                RENAME_KEY, "rename", self.row["id"], rename
            )
        else:
            self.note.setText("resizing …")
            self.flight = self.bridge.call(
                EDIT_KEY, "resize", self.row["id"], body
            )
