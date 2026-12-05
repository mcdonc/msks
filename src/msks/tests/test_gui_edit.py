"""The edit-workspace dialog (#986): the create dialog's shape
seeded from the row — the ask's arithmetic (the changed fields
alone, the root's grow-only rule, the name's constraints, the
rename-then-resize composition #1284), the submit and refusal
paths — driven over a stub bridge, the dialog tests' own
fixture shape. The widgets run under the offscreen platform on
every host.
"""

import importlib.util
import os
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

if importlib.util.find_spec("PySide6") is None:
    pytest.skip(
        "PySide6 is not installed on this host",
        allow_module_level=True,
    )

from msks.client.gui.edit import (  # noqa: E402
    EDIT_FIELDS,
    EDIT_KEY,
    RENAME_KEY,
    EditDialog,
    edit_ask,
    edit_seeds,
    editor_fields,
    name_error,
)


class FakeSignal:
    """A Qt signal's connect/emit surface for the stub bridge:
    an emit calls the connected slots at once, in the GUI thread
    the real signal's queued delivery would land them in."""

    def __init__(self) -> None:
        self.slots: list = []

    def connect(self, slot) -> None:
        self.slots.append(slot)

    def disconnect(self, slot) -> None:
        self.slots.remove(slot)

    def emit(self, *args) -> None:
        for slot in self.slots:
            slot(*args)


class StubBridge:
    """The bridge's surface for the dialog's tests: the signals
    it reads and the one verb it calls, every call recorded."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.flights: list[Future] = []
        self.succeeded = FakeSignal()
        self.failed = FakeSignal()

    def call(self, key: str, method: str, *args: object) -> Future:
        self.calls.append((key, method, args))
        self.flights.append(Future())
        return self.flights[-1]


@pytest.fixture()
def qt(tmp_path):
    """The offscreen ``QApplication`` the dialog needs, the
    dialog tests' own fixture shape (#962)."""
    fonts = tmp_path / "fonts.conf"
    fonts.write_text("<fontconfig/>\n")
    os.environ["FONTCONFIG_FILE"] = str(fonts)
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6 import QtWidgets

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(
        ["msks-test"]
    )
    # instance() answers the base class; the app is the
    # QApplication the widgets need.
    assert isinstance(app, QtWidgets.QApplication)
    ns = SimpleNamespace(app=app, QtWidgets=QtWidgets, keep=[])
    yield ns
    del ns.keep[:]
    for widget in app.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    from PySide6 import QtCore

    QtCore.QCoreApplication.sendPostedEvents(
        None, QtCore.QEvent.Type.DeferredDelete
    )
    app.processEvents()


def daemon_row() -> dict:
    """One workspace's row, every field the editor seeds from."""
    return {
        "id": "ws-1",
        "name": "alpha",
        "status": "stopped",
        "cpus": 2,
        "mem_mib": 8192,
        "root_mib": 8192,
        "home_mib": 16384,
    }


def failure(message: str, *, reach: bool = True) -> object:
    """A refused call's shape: the failure class the bridge
    carries, built the suite's stub way."""
    from msks.client.data import RestFailure

    return RestFailure(message, reach=reach)


def make_dialog(qt) -> tuple:
    """The dialog over the stub bridge, shown — the suite's own
    window-less shape: a dialog is a top-level of its own."""
    bridge = StubBridge()
    dialog = EditDialog(bridge, daemon_row())
    dialog.show()
    qt.keep.append(dialog)
    return dialog, bridge


def fill(dialog, values: dict) -> None:
    """The fields' text set."""
    for field, value in values.items():
        dialog.fields[field].setText(value)


def test_the_seeds_read_the_row() -> None:
    """The seeded values (#986, #1164, the TUI edit's own
    arithmetic): every field's current value as its own text —
    the sizes in the human unit the field reads (`8G`), a size
    that spelling rounds in plain MiB (`8193M`, never a `8G`
    that would hide a MiB) — and a row that predates a fact
    seeding its blank."""
    seeds = edit_seeds(daemon_row())
    assert seeds == {
        "name": "alpha",
        "cpus": "2",
        "mem_mib": "8G",
        "root_mib": "8G",
        "home_mib": "16G",
    }
    odd = edit_seeds(
        {**daemon_row(), "mem_mib": 8193, "root_mib": 1536, "home_mib": 1000}
    )
    assert (odd["mem_mib"], odd["root_mib"], odd["home_mib"]) == (
        "8193M",
        "1.5G",
        "1000M",
    )
    bare = daemon_row()
    bare.update(name=None, cpus=None, mem_mib=None, root_mib=None)
    assert edit_seeds(bare)["name"] == ""
    assert edit_seeds(bare)["root_mib"] == ""


def test_the_editor_fields_carry_the_name() -> None:
    """The editor's fields (#986, #1284): the name ahead of the
    sizes and topology — the daemon's rename route landed with
    #1284, so the field edits from day one."""
    assert editor_fields() == (("name", "Name"), *EDIT_FIELDS)
    assert editor_fields(rename_supported=False) == EDIT_FIELDS


def test_the_ask_moves_only_changed_fields() -> None:
    """The edit ask's arithmetic (#986, #1284, the TUI edit's
    own): a field left at its seed rides nothing — the resize
    moves what the operator changed, a re-spelled seed the same
    number (`8192` against a seed of `8G`) rides nothing either,
    so the daemon sees no no-op — sizes land as their MiB counts
    in every form the fields read (#1164), the name lands when
    it moved and rides nothing when it did not (a blank keeps
    the workspace's current name), and an ask with nothing
    moved refuses locally, the nothing-to-edit note said where
    the operator can still edit."""
    seeds = edit_seeds(daemon_row())
    assert edit_ask({"cpus": " 4 ", "mem_mib": "8192"}, seeds) == (
        None,
        {"cpus": 4},
        "",
    )
    assert edit_ask({"name": " beta ", "home_mib": "8192"}, seeds) == (
        "beta",
        {"home_mib": 8192},
        "",
    )
    assert edit_ask({"name": "beta"}, seeds) == ("beta", None, "")
    assert edit_ask({"name": ""}, seeds) == (
        None,
        None,
        "nothing to edit — change the name or a size, or cancel",
    )
    assert edit_ask({"root_mib": "08192"}, seeds) == (
        None,
        None,
        "nothing to edit — change the name or a size, or cancel",
    )
    assert edit_ask({"root_mib": "8GiB"}, seeds) == (
        None,
        None,
        "nothing to edit — change the name or a size, or cancel",
    )
    assert edit_ask({}, seeds) == (
        None,
        None,
        "nothing to edit — change the name or a size, or cancel",
    )
    assert edit_ask({"cpus": "many"}, seeds) == (
        None,
        None,
        "cpus: a whole number",
    )
    for refused in ("8GB", "eight", "-1", "1.5", "0.3G"):
        assert edit_ask({"mem_mib": refused}, seeds) == (
            None,
            None,
            "mem_mib: sizes read as MiB, or with a G or M suffix: 8G, 512M",
        ), refused


def test_the_root_only_grows() -> None:
    """The root's grow-only rule (#986, the daemon's own #187
    said locally): a smaller root is refused with the current
    size named in the unit the field reads (#1164), a larger
    one lands in any of the field's forms, and a row without a
    root fact has no local floor — the daemon owns that one. A
    blank field keeps the current value, whatever the operator
    meant by clearing it."""
    seeds = edit_seeds(daemon_row())
    assert edit_ask({"root_mib": "4096"}, seeds) == (
        None,
        None,
        "the root only grows — it is 8G",
    )
    assert edit_ask({"root_mib": "4G"}, seeds) == (
        None,
        None,
        "the root only grows — it is 8G",
    )
    assert edit_ask({"root_mib": "16384"}, seeds) == (
        None,
        {"root_mib": 16384},
        "",
    )
    assert edit_ask({"root_mib": "16G"}, seeds) == (
        None,
        {"root_mib": 16384},
        "",
    )
    assert edit_ask({"root_mib": ""}, seeds)[1] is None
    bare = edit_seeds({**daemon_row(), "root_mib": None})
    assert edit_ask({"root_mib": "1024"}, bare) == (
        None,
        {"root_mib": 1024},
        "",
    )
    plain = edit_seeds({**daemon_row(), "root_mib": 8193})
    assert edit_ask({"root_mib": "8G"}, plain) == (
        None,
        None,
        "the root only grows — it is 8193M",
    )


def test_the_names_constraints() -> None:
    """The name's constraints (#986, #1284, the daemon's create
    rule mirrored): the DNS-label charset and the 64-character
    bound, checked wherever a value reaches the ask builder. A
    blank value keeps the workspace's current name, so it
    carries no error."""
    assert name_error("alpha") is None
    assert name_error("a-1") is None
    assert name_error("2fast") is None
    assert name_error("") is None
    assert name_error("Alpha") is not None
    assert name_error("-lead") is not None
    assert name_error("under_score") is not None
    assert name_error("a" * 65) is not None
    assert name_error("a" * 64) is None
    # The builder takes the constraints wherever the value came
    # from: an invalid name refuses the whole ask before any
    # size is read.
    seeds = edit_seeds(daemon_row())
    assert edit_ask({"name": "Bad!", "cpus": "4"}, seeds) == (
        None,
        None,
        "name: lowercase letters, digits, and hyphens — an ASCII "
        "letter or digit first, at most 64 characters",
    )


def test_the_dialog_opens_seeded_and_submits_a_resize(qt) -> None:
    """The dialog over the row (#986, #1164): the fields open
    carrying the row's current values in the human units, under
    the names people think in, the changed ones send as one body
    of MiB counts through the resize route with the apply button
    held, and the daemon's answer closes the dialog."""
    dialog, bridge = make_dialog(qt)
    assert dialog.note.text() == "Edit alpha"
    assert [label for _field, label in editor_fields()] == [
        "Name",
        "VCPUs",
        "Memory",
        "Root disk",
        "Home disk",
    ]
    assert dialog.fields["name"].text() == "alpha"
    assert dialog.fields["cpus"].text() == "2"
    assert dialog.fields["root_mib"].text() == "8G"
    fill(dialog, {"cpus": "4", "root_mib": "16G", "mem_mib": "1.5G"})
    dialog.submit()
    assert bridge.calls == [
        (
            EDIT_KEY,
            "resize",
            ("ws-1", {"cpus": 4, "mem_mib": 1536, "root_mib": 16384}),
        )
    ]
    assert not dialog.apply_button.isEnabled()
    closed: list[bool] = []
    dialog.accepted.connect(lambda: closed.append(True))
    bridge.succeeded.emit(EDIT_KEY, {"status": "stopped"})
    assert closed == [True]


def test_a_local_refusal_sends_nothing(qt) -> None:
    """A local refusal (#986): the note carries it and the
    bridge hears no call — a shrink of the root never leaves the
    dialog, and an untouched form names the nothing it would
    send."""
    dialog, bridge = make_dialog(qt)
    fill(dialog, {"root_mib": "1024"})
    dialog.submit()
    assert dialog.note.text() == "the root only grows — it is 8G"
    assert bridge.calls == []
    fill(dialog, {"root_mib": "8G"})
    dialog.submit()
    assert dialog.note.text() == (
        "nothing to edit — change the name or a size, or cancel"
    )
    assert bridge.calls == []
    fill(dialog, {"root_mib": "8GB"})
    dialog.submit()
    assert dialog.note.text() == (
        "root_mib: sizes read as MiB, or with a G or M suffix: 8G, 512M"
    )
    assert bridge.calls == []


def test_a_name_only_edit_renames_and_closes(qt) -> None:
    """A changed name alone (#1284): the rename flight is the
    dialog's one call — no resize follows — and its answer
    closes the dialog like the resize's does."""
    dialog, bridge = make_dialog(qt)
    fill(dialog, {"name": "beta"})
    dialog.submit()
    assert bridge.calls == [(RENAME_KEY, "rename", ("ws-1", "beta"))]
    assert not dialog.apply_button.isEnabled()
    assert dialog.note.text() == "renaming …"
    closed: list[bool] = []
    dialog.accepted.connect(lambda: closed.append(True))
    bridge.succeeded.emit(RENAME_KEY, {"id": "ws-1", "name": "beta"})
    assert closed == [True]


def test_a_name_and_sizes_rename_first_then_resize(qt) -> None:
    """The composition (#1284): a name and the sizes both changed
    send the rename first — it serves any status — and the
    resize only after the rename lands, so the pair never
    half-applies the other way around. The dialog closes on the
    resize's answer, the listing behind it refreshing once."""
    dialog, bridge = make_dialog(qt)
    fill(dialog, {"name": "beta", "cpus": "4"})
    dialog.submit()
    assert bridge.calls == [(RENAME_KEY, "rename", ("ws-1", "beta"))]
    assert dialog.pending_sizes == {"cpus": 4}
    bridge.succeeded.emit(RENAME_KEY, {"id": "ws-1", "name": "beta"})
    assert bridge.calls == [
        (RENAME_KEY, "rename", ("ws-1", "beta")),
        (EDIT_KEY, "resize", ("ws-1", {"cpus": 4})),
    ]
    assert dialog.note.text() == "resizing …"
    closed: list[bool] = []
    dialog.accepted.connect(lambda: closed.append(True))
    bridge.succeeded.emit(EDIT_KEY, {"id": "ws-1", "cpus": 4})
    assert closed == [True]


def test_a_landed_rename_reseeds_the_standing_dialog(qt) -> None:
    """The standing dialog after a landed rename and a refused
    resize (#1284): the field's new name is the dialog's own
    seed, so a retry reads the field as unchanged and reverting
    it renames back — the operator is never stuck unable to
    undo the label from the dialog they still hold."""
    dialog, bridge = make_dialog(qt)
    fill(dialog, {"name": "beta", "cpus": "4"})
    dialog.submit()
    bridge.succeeded.emit(RENAME_KEY, {"id": "ws-1", "name": "beta"})
    bridge.failed.emit(
        EDIT_KEY, failure("workspace ws-1's VMM reports running")
    )
    assert dialog.seeds["name"] == "beta"
    # Reverting the field renames back: the seed no longer masks
    # the old name as "unchanged".
    bridge.calls.clear()
    fill(dialog, {"name": "alpha"})
    dialog.submit()
    assert bridge.calls == [(RENAME_KEY, "rename", ("ws-1", "alpha"))]


def test_a_refused_rename_keeps_the_dialog_and_the_sizes(qt) -> None:
    """A refused rename (#1284) — the daemon's taken-name 409
    among them — keeps the dialog standing with the failure on
    the note line and the sizes waiting with it: nothing
    half-applies, and the operator keeps the edit they made."""
    dialog, bridge = make_dialog(qt)
    fill(dialog, {"name": "beta", "cpus": "4"})
    dialog.submit()
    bridge.failed.emit(RENAME_KEY, failure("409: workspace exists"))
    assert "workspace exists" in dialog.note.text()
    assert dialog.apply_button.isEnabled()
    assert [call[:2] for call in bridge.calls] == [(RENAME_KEY, "rename")]
    # A retry rebuilds the ask from the fields: both halves send
    # again, the rename first.
    bridge.calls.clear()
    dialog.submit()
    assert [call[:2] for call in bridge.calls] == [(RENAME_KEY, "rename")]


def test_a_refused_resize_keeps_the_dialog_standing(qt) -> None:
    """A refused resize (#986): the failure lands on the note
    line, the apply button returns, and the dialog stands — the
    operator keeps the edit they made."""
    dialog, bridge = make_dialog(qt)
    fill(dialog, {"cpus": "4"})
    dialog.submit()
    bridge.failed.emit(
        EDIT_KEY, failure("workspace ws-1's VMM reports running")
    )
    assert "VMM reports running" in dialog.note.text()
    assert dialog.apply_button.isEnabled()
    # The edit stands: a retry sends the same body.
    bridge.calls.clear()
    dialog.submit()
    assert bridge.calls == [(EDIT_KEY, "resize", ("ws-1", {"cpus": 4}))]


def test_another_keys_answer_is_not_the_dialogs_to_take(qt) -> None:
    """The bridge is shared (#986): a foreign key's answer and a
    foreign key's failure change nothing — the screens that own
    those keys take them."""
    dialog, bridge = make_dialog(qt)
    note = dialog.note.text()
    bridge.succeeded.emit("workspaces-list", [])
    bridge.failed.emit("detail-health", failure("not this dialog's"))
    assert dialog.note.text() == note
    assert dialog.apply_button.isEnabled()


def test_a_dialog_closed_mid_flight_cancels_its_own_call(qt) -> None:
    """The closed dialog hears nothing (#986): a cancel while
    the resize is in flight cancels the call through its handle,
    and a late answer reaches no dialog — the bridge's hands are
    off, and the next dialog opened takes only its own
    answers."""
    dialog, bridge = make_dialog(qt)
    fill(dialog, {"cpus": "4"})
    dialog.submit()
    flight = dialog.flight
    assert flight is not None
    dialog.reject()
    assert flight.cancelled()
    second, _bridge2 = make_dialog(qt)
    landed: list[object] = []
    second.accepted.connect(lambda: landed.append(True))
    bridge.succeeded.emit(EDIT_KEY, {"status": "stopped"})
    assert landed == []  # the closed dialog's answer is no one's


def test_a_close_qt_re_enters_unhooks_nothing_twice(qt) -> None:
    """The close path's once-only hands (#986): Qt can re-enter
    ``done`` — a close delivered beside the accept that already
    closed the dialog — and the second pass finds nothing left
    to unhook instead of failing to recognize its own
    hookup."""
    dialog, _bridge = make_dialog(qt)
    fill(dialog, {"cpus": "4"})
    dialog.submit()
    dialog.done(1)  # the accept path's own close
    dialog.done(0)  # a re-entered close: no raise, no residue
    assert dialog.hooks is None
