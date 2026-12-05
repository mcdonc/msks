"""The workspace Edit tab (#1321): the in-place editor for the
workspace's own facts — the ask's arithmetic the dialog's tests
already pin, driven here as a tab: the fields seeded from the
row and reseeded on the page's refresh with the operator's
unsubmitted edits standing, the rename-first composition, the
refusals keeping the form, and the resets the page's open and
switch take. The widgets run under the offscreen platform on
every host.
"""

import importlib.util
import os
from types import SimpleNamespace

import pytest

if importlib.util.find_spec("PySide6") is None:
    pytest.skip(
        "PySide6 is not installed on this host",
        allow_module_level=True,
    )

from msks.client.gui.edittab import (  # noqa: E402
    NOTHING_NOTE,
    RENAMING,
    RESIZING,
    RESTART_TITLE,
    STARTING,
    STOPPING,
    merged_row,
    renamed_note,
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
    """The bridge's surface for the tab's tests: the two signals
    it reads and the one verb it calls, every call recorded,
    every flight a real future — the tab holds it for the cancel
    the page's open takes."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.succeeded = FakeSignal()
        self.failed = FakeSignal()

    def call(self, key: str, method: str, *args: object):
        from concurrent.futures import Future

        self.calls.append((key, method, args))
        return Future()


@pytest.fixture()
def qt(tmp_path):
    """The offscreen ``QApplication`` the tab needs, the dialog
    tests' own fixture shape (#962)."""
    fonts = tmp_path / "fonts.conf"
    fonts.write_text("<fontconfig/>\n")
    os.environ["FONTCONFIG_FILE"] = str(fonts)
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from msks.client.gui import edittab as edittab_mod
    from PySide6 import QtCore, QtWidgets

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(
        ["msks-test"]
    )
    # instance() answers the base class; the app is the
    # QApplication the widgets need.
    assert isinstance(app, QtWidgets.QApplication)
    ns = SimpleNamespace(
        app=app,
        QtWidgets=QtWidgets,
        QtCore=QtCore,
        keep=[],
        tab_mod=edittab_mod,
    )
    yield ns
    del ns.keep[:]
    for widget in app.topLevelWidgets():
        widget.close()
        widget.deleteLater()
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


def make_tab(qt) -> tuple:
    """The tab over the stub bridge, hosted on the row, shown in
    a real window — the screens' own shape."""
    bridge = StubBridge()
    tab = qt.tab_mod.EditTab(bridge)
    window = qt.QtWidgets.QMainWindow()
    window.setCentralWidget(tab)
    window.show()
    qt.keep.append(window)
    tab.host("ws-1", daemon_row())
    return tab, bridge


def fill(tab, values: dict) -> None:
    """The fields' text set."""
    for field, value in values.items():
        tab.fields[field].setText(value)


def texts(tab) -> dict:
    """The fields' texts, by field key."""
    return {field: edit.text() for field, edit in tab.fields.items()}


def running_row() -> dict:
    """The row a running workspace reads (#1323): the edit's
    sizes half cannot post while it stands."""
    return {**daemon_row(), "status": "running"}


def fake_confirm(monkeypatch, qt, answer: bool) -> list:
    """The restart question's stub (#1323): the box never opens
    — the recorded asks say the parent, the title, and the text
    — and the answer handed in decides the arm the tab takes."""
    asks: list[tuple] = []

    def ask(parent, title: str, text: str) -> bool:
        asks.append((parent, title, text))
        return answer

    monkeypatch.setattr(qt.tab_mod, "confirm", ask)
    return asks


def test_the_tab_opens_seeded(qt) -> None:
    """The tab over the row (#1321): the fields open carrying the
    row's current values in the human units the dialog seeds —
    `8G` for 8192 MiB — under the dialog's own labels, and the
    Apply button stands ready on the landed row."""
    tab, _bridge = make_tab(qt)
    assert texts(tab) == {
        "name": "alpha",
        "cpus": "2",
        "mem_mib": "8G",
        "root_mib": "8G",
        "home_mib": "16G",
    }
    assert tab.apply_button.isEnabled()
    form = tab.layout().itemAt(0)  # the form the fields sit in
    labels = [form.labelForField(edit).text() for edit in tab.fields.values()]
    assert labels == ["Name", "VCPUs", "Memory", "Root disk", "Home disk"]


def test_the_apply_gates_until_a_row_lands(qt) -> None:
    """The Apply button's gate (#1321): a tab that has not read a
    row edits nothing — the open's blank host keeps the button
    dark until the row answer seeds the fields."""
    bridge = StubBridge()
    tab = qt.tab_mod.EditTab(bridge)
    qt.keep.append(tab)
    assert not tab.apply_button.isEnabled()
    tab.host("ws-1", {})
    assert not tab.apply_button.isEnabled()
    tab.host("ws-1", daemon_row())
    assert tab.apply_button.isEnabled()


def test_a_sizes_edit_posts_the_resize(qt) -> None:
    """A sizes edit (#1321): the changed fields post as one body
    of MiB counts through the resize route under the tab's own
    key, the Apply held while the flight stands; the answer
    reseeds the fields from the fresh row, the note names the
    CLI's own outcome line, and the page behind takes the row
    through the signal."""
    tab, bridge = make_tab(qt)
    seen: list[dict] = []
    tab.row_updated.connect(seen.append)
    fill(tab, {"cpus": "4", "root_mib": "16G"})
    tab.submit()
    assert bridge.calls == [
        (tab.flight_key, "resize", ("ws-1", {"cpus": 4, "root_mib": 16384}))
    ]
    assert tab.flight_key.startswith("edit-tab-resize-")
    assert tab.note.text() == RESIZING
    assert not tab.apply_button.isEnabled()
    fresh = {
        **daemon_row(),
        "cpus": 4,
        "root_mib": 16384,
        "changes": ["root grew to 16384 MiB", "cpus set to 4"],
    }
    bridge.succeeded.emit(tab.flight_key, fresh)
    assert seen == [fresh]
    assert tab.note.text() == (
        "resized alpha: root 16384 MiB, home 16384 MiB, cpus 4, "
        "mem 8192 MiB (the guest fills the larger root and the "
        "new topology applies on its next boot)"
    )
    assert texts(tab) == {
        "name": "alpha",
        "cpus": "4",
        "mem_mib": "8G",
        "root_mib": "16G",
        "home_mib": "16G",
    }
    assert tab.apply_button.isEnabled()


def test_a_name_only_edit_renames(qt) -> None:
    """A name-only edit (#1321, #1284): the rename flight is the
    tab's one call — no resize follows — and its answer reseeds
    the field to the new name, the note naming the TUI page's
    own words."""
    tab, bridge = make_tab(qt)
    fill(tab, {"name": "beta"})
    tab.submit()
    assert bridge.calls == [(tab.flight_key, "rename", ("ws-1", "beta"))]
    assert tab.flight_key.startswith("edit-tab-rename-")
    assert tab.note.text() == RENAMING
    bridge.succeeded.emit(tab.flight_key, {**daemon_row(), "name": "beta"})
    assert tab.note.text() == "renamed alpha into beta (id ws-1)"
    assert tab.fields["name"].text() == "beta"
    assert tab.apply_button.isEnabled()


def test_a_name_and_sizes_rename_first_then_resize(qt) -> None:
    """The composition (#1321, #1284): a name and the sizes both
    changed send the rename first — it serves any status — and
    the resize only after the rename lands, so the pair never
    half-applies the other way around. The rename's answer
    reseeds the name's field as its own seed, so reverting it
    renames back, and the resize's answer lands the outcome
    line."""
    tab, bridge = make_tab(qt)
    fill(tab, {"name": "beta", "cpus": "4"})
    tab.submit()
    assert bridge.calls == [(tab.flight_key, "rename", ("ws-1", "beta"))]
    assert tab.pending_sizes == {"cpus": 4}
    bridge.succeeded.emit(tab.flight_key, {**daemon_row(), "name": "beta"})
    assert [call[1:] for call in bridge.calls] == [
        ("rename", ("ws-1", "beta")),
        ("resize", ("ws-1", {"cpus": 4})),
    ]
    assert bridge.calls[1][0].startswith("edit-tab-resize-")
    assert tab.note.text() == RESIZING
    assert tab.seeds["name"] == "beta"  # the retry reads it unchanged
    bridge.succeeded.emit(
        tab.flight_key,
        {
            **daemon_row(),
            "name": "beta",
            "cpus": 4,
            "changes": ["cpus set to 4"],
        },
    )
    assert tab.note.text() == (
        "resized beta: root 8192 MiB, home 16384 MiB, cpus 4, "
        "mem 8192 MiB (the new topology applies on its next boot)"
    )
    assert tab.fields["name"].text() == "beta"
    assert tab.apply_button.isEnabled()


def test_a_landed_rename_reseeds_the_revert(qt) -> None:
    """The standing form after a landed rename (#1321, the
    dialog's own rule): the field's new name is the tab's own
    seed, so reverting the field renames back — the operator is
    never stuck unable to undo the label from the form they
    still hold."""
    tab, bridge = make_tab(qt)
    fill(tab, {"name": "beta"})
    tab.submit()
    bridge.succeeded.emit(tab.flight_key, {**daemon_row(), "name": "beta"})
    bridge.calls.clear()
    fill(tab, {"name": "alpha"})
    tab.submit()
    assert bridge.calls == [(tab.flight_key, "rename", ("ws-1", "alpha"))]


def test_a_refused_rename_keeps_the_form(qt) -> None:
    """A refused rename (#1321) — the daemon's taken-name 409
    among them — keeps the form standing with the failure on the
    note line in the error tint, and the operator keeps the edit
    they made: a retry sends the rename whole again."""
    tab, bridge = make_tab(qt)
    fill(tab, {"name": "beta", "cpus": "4"})
    tab.submit()
    bridge.failed.emit(tab.flight_key, "409: workspace exists")
    assert tab.note.text() == "refused: 409: workspace exists"
    assert tab.note.kind == "error"  # the error tint (#1160)
    assert tab.apply_button.isEnabled()
    assert tab.fields["name"].text() == "beta"
    bridge.calls.clear()
    tab.submit()
    assert [call[1:] for call in bridge.calls] == [
        ("rename", ("ws-1", "beta"))
    ]


def test_a_refused_resize_keeps_the_form_standing(qt) -> None:
    """A refused resize (#1321): the failure lands on the note
    line, the Apply returns, and the form stands — the operator
    keeps the edit they made, and a retry sends the same
    body."""
    tab, bridge = make_tab(qt)
    fill(tab, {"cpus": "4"})
    tab.submit()
    bridge.failed.emit(tab.flight_key, "workspace ws-1's VMM reports running")
    assert tab.note.text() == "refused: workspace ws-1's VMM reports running"
    assert tab.fields["cpus"].text() == "4"
    assert tab.apply_button.isEnabled()
    bridge.calls.clear()
    tab.submit()
    assert bridge.calls == [(tab.flight_key, "resize", ("ws-1", {"cpus": 4}))]


def test_a_refused_resize_after_the_rename_lands(qt) -> None:
    """The composed path's refusal (#1321, #1284): the rename
    lands and the resize behind it refuses — the form stands
    with the reason on the note line, the name's seed already
    at the new name, so a retry sends the resize alone instead
    of renaming again."""
    tab, bridge = make_tab(qt)
    fill(tab, {"name": "beta", "cpus": "4"})
    tab.submit()
    bridge.succeeded.emit(tab.flight_key, {**daemon_row(), "name": "beta"})
    assert tab.note.text() == RESIZING
    bridge.failed.emit(
        tab.flight_key, "409: the shrink refused; free data in /home"
    )
    assert tab.note.text() == (
        "refused: 409: the shrink refused; free data in /home"
    )
    assert tab.apply_button.isEnabled()
    assert tab.seeds["name"] == "beta"
    assert tab.fields["name"].text() == "beta"
    bridge.calls.clear()
    tab.submit()
    assert [call[1:] for call in bridge.calls] == [
        ("resize", ("ws-1", {"cpus": 4}))
    ]


def test_a_local_refusal_sends_nothing(qt) -> None:
    """A local refusal (#1321): the note carries it in the error
    tint and the bridge hears no call — a shrink of the root
    never leaves the form, a size spelling the fields refuse
    names itself, and an untouched form names the nothing it
    would send in the tab's own wording, not the dialog's
    cancel-bearing one."""
    tab, bridge = make_tab(qt)
    fill(tab, {"root_mib": "1024"})
    tab.submit()
    assert tab.note.text() == "the root only grows — it is 8G"
    assert tab.note.kind == "error"
    assert bridge.calls == []
    fill(tab, {"root_mib": "8G"})
    tab.submit()
    assert tab.note.text() == NOTHING_NOTE
    assert bridge.calls == []
    fill(tab, {"root_mib": "8GB"})
    tab.submit()
    assert tab.note.text() == (
        "root_mib: sizes read as MiB, or with a G or M suffix: 8G, 512M"
    )
    assert bridge.calls == []


def test_the_tab_reseeds_untouched_fields_and_keeps_edits(qt) -> None:
    """The reseed's rule (#1321): a field the operator left at
    its seed follows the row the page's refresh landed — a name
    changed elsewhere, a size moved by the CLI — and a field the
    operator changed keeps its own text: the unsubmitted edit
    survives the refresh. A field the operator cleared is an
    edit too: the blank stands."""
    tab, bridge = make_tab(qt)
    fill(tab, {"cpus": "4", "home_mib": ""})
    tab.host(
        "ws-1",
        {**daemon_row(), "name": "beta", "mem_mib": 4096},
    )
    assert texts(tab) == {
        "name": "beta",  # untouched: follows the row
        "cpus": "4",  # the operator's edit stands
        "mem_mib": "4G",  # untouched: follows the row
        "root_mib": "8G",
        "home_mib": "",  # the operator's clear stands
    }


def test_a_new_workspace_resets_the_form(qt) -> None:
    """The switch's reset (#1321): a new workspace blanks the
    fields — the prior one's unsubmitted edits are not the new
    page's — clears the note, and the old workspace's late
    answer reaches nothing."""
    tab, bridge = make_tab(qt)
    fill(tab, {"cpus": "4"})
    tab.submit()  # the flight the open is about to cancel
    stale_key = tab.flight_key
    tab.host("ws-2", {})
    assert texts(tab) == {field: "" for field in tab.fields}
    assert tab.note.text() == ""
    assert not tab.apply_button.isEnabled()
    bridge.succeeded.emit(stale_key, daemon_row())
    assert texts(tab) == {field: "" for field in tab.fields}
    tab.host("ws-2", {**daemon_row(), "id": "ws-2", "name": "gamma"})
    assert tab.fields["name"].text() == "gamma"
    assert tab.apply_button.isEnabled()


def test_the_pages_open_blanks_the_form_and_cancels_the_flight(
    qt,
) -> None:
    """The open's blank host (#1321): the page re-opened on the
    same workspace blanks the tab and cancels the flight it still
    had out — the answer is not the new page's to take — and the
    operator's unsubmitted edits leave with the page."""
    tab, bridge = make_tab(qt)
    fill(tab, {"cpus": "4"})
    tab.submit()
    flight = tab.flight
    key = tab.flight_key
    assert flight is not None
    tab.host("ws-1", {})  # the page's open resets the same workspace
    assert flight.cancelled()
    assert texts(tab) == {field: "" for field in tab.fields}
    bridge.succeeded.emit(key, {**daemon_row(), "cpus": 4})
    assert texts(tab) == {field: "" for field in tab.fields}


def test_a_row_landing_under_a_flight_keeps_the_form(qt) -> None:
    """The page's row landing mid-flight (#1321): the older
    refresh's row cannot reseed the posted edit out from under
    the flight — the fields keep the operator's edit, and the
    answer reseeds."""
    tab, bridge = make_tab(qt)
    fill(tab, {"cpus": "4"})
    tab.submit()
    tab.host("ws-1", daemon_row())  # the refresh's older row
    assert tab.fields["cpus"].text() == "4"
    assert tab.note.text() == RESIZING  # the flight's word stands
    bridge.succeeded.emit(
        tab.flight_key,
        {**daemon_row(), "cpus": 4, "changes": ["cpus set to 4"]},
    )
    assert tab.fields["cpus"].text() == "4"
    assert tab.seeds["cpus"] == "4"


def test_a_flight_gates_the_next_submit(qt) -> None:
    """One flight at a time (#1321): a submit already out gates
    the next — the listing's own rule, so a late reply cannot
    answer an ask the form never sent."""
    tab, bridge = make_tab(qt)
    fill(tab, {"cpus": "4"})
    tab.submit()
    fill(tab, {"cpus": "8"})
    tab.submit()
    assert len(bridge.calls) == 1


def test_another_keys_answer_is_not_the_tabs_to_take(qt) -> None:
    """The bridge is shared (#1321): a foreign key's answer and a
    foreign key's failure change nothing — the screens that own
    those keys take them."""
    tab, bridge = make_tab(qt)
    note = tab.note.text()
    bridge.succeeded.emit("workspaces-list", [])
    bridge.failed.emit("detail-storage", "not this tab's")
    assert tab.note.text() == note
    assert tab.apply_button.isEnabled()


def test_the_merge_fills_a_reply_that_predates_a_fact() -> None:
    """The reply's merge (#1321, the TUI page's own rule): a
    reply that predates a size fact keeps the standing row's
    value for it, and one short of the identity pair keeps that
    too — so the outcome lines read whole instead of dying on
    the missing key."""
    standing = daemon_row()
    reply = {"id": "ws-1", "name": "alpha", "root_mib": 16384}
    merged = merged_row(reply, standing)
    assert merged["root_mib"] == 16384
    assert merged["cpus"] == 2  # the standing row's value
    assert merged == merged_row(merged, standing)  # idempotent
    assert merged_row({}, None) == {}
    short = merged_row({"root_mib": 16384}, standing)
    assert short["id"] == "ws-1"  # the identity pair filled too
    assert short["name"] == "alpha"
    assert short["status"] == "stopped"  # the gate's read filled too


def test_the_rename_note_words() -> None:
    """The rename's landing note (#1321), the TUI page's own
    words: the old label into the new, the id the rename never
    moves — a nameless row's id standing in for either."""
    row = daemon_row()
    assert renamed_note("alpha", row) == "renamed alpha into alpha (id ws-1)"
    assert renamed_note("alpha", {**row, "name": "beta"}) == (
        "renamed alpha into beta (id ws-1)"
    )
    bare = {k: v for k, v in row.items() if k != "name"}
    assert renamed_note("", bare) == "renamed ws-1 into ws-1 (id ws-1)"
    assert renamed_note("alpha", bare) == "renamed alpha into ws-1 (id ws-1)"


def test_a_running_row_asks_before_the_sizes_post(qt, monkeypatch) -> None:
    """The pre-send check (#1323): a sizes edit on a workspace
    the row reads as running opens the restart question instead
    of sending a flight the daemon refuses — nothing posts
    while the ask stands."""
    tab, bridge = make_tab(qt)
    asks = fake_confirm(monkeypatch, qt, False)
    tab.host("ws-1", running_row())
    fill(tab, {"cpus": "4"})
    tab.submit()
    assert asks == [
        (tab, RESTART_TITLE, "Stop alpha, apply the edit, and start it again?")
    ]
    assert bridge.calls == []


def test_a_yes_restarts_the_workspace_around_the_edit(qt, monkeypatch) -> None:
    """The restart (#1323): a yes stops the workspace, applies
    the edit behind the stop, and starts the workspace again —
    one flight at a time, each under the tab's own key. The
    partial rows the stop and start answer never reach the page
    behind (the frames the routes announce refresh it); the
    edit's own row does. The last note names the outcome with
    nothing waiting for a next boot: the boot the restart made
    read the new facts."""
    tab, bridge = make_tab(qt)
    fake_confirm(monkeypatch, qt, True)
    seen: list[dict] = []
    tab.row_updated.connect(seen.append)
    tab.host("ws-1", running_row())
    fill(tab, {"cpus": "4"})
    tab.submit()
    assert [call[1:] for call in bridge.calls] == [("stop", ("ws-1",))]
    assert tab.note.text() == STOPPING
    bridge.succeeded.emit(tab.flight_key, {"id": "ws-1", "status": "stopped"})
    assert [call[1:] for call in bridge.calls] == [
        ("stop", ("ws-1",)),
        ("resize", ("ws-1", {"cpus": 4})),
    ]
    assert tab.note.text() == RESIZING
    resized = {**daemon_row(), "cpus": 4, "changes": ["cpus set to 4"]}
    bridge.succeeded.emit(tab.flight_key, resized)
    assert [call[1:] for call in bridge.calls][-1] == ("start", ("ws-1",))
    assert tab.note.text() == STARTING
    assert seen == [resized]
    bridge.succeeded.emit(tab.flight_key, {"id": "ws-1", "status": "running"})
    assert tab.note.text() == (
        "resized alpha: root 8192 MiB, home 16384 MiB, cpus 4, mem 8192 MiB"
    )
    assert tab.apply_button.isEnabled()
    assert tab.fields["cpus"].text() == "4"


def test_a_no_sends_nothing_and_keeps_the_edit(qt, monkeypatch) -> None:
    """The question's no (#1323): nothing sends — the sizes half
    rides nothing until a later Apply — and the note says the
    workspace keeps its sizes, the operator's edit standing in
    the fields."""
    tab, bridge = make_tab(qt)
    fake_confirm(monkeypatch, qt, False)
    tab.host("ws-1", running_row())
    fill(tab, {"cpus": "4"})
    tab.submit()
    assert bridge.calls == []
    assert tab.note.text() == "edit skipped — alpha keeps its sizes"
    assert tab.fields["cpus"].text() == "4"
    assert tab.apply_button.isEnabled()


def test_a_mixed_edit_on_a_running_row_renames_then_asks(
    qt, monkeypatch
) -> None:
    """The mixed edit's order (#1323 over #1284): the rename —
    it serves any status — sends and lands first, the question
    opening behind it before the sizes' flight, and the yes then
    walking stop, resize, start to the same outcome line."""
    tab, bridge = make_tab(qt)
    fake_confirm(monkeypatch, qt, True)
    tab.host("ws-1", running_row())
    fill(tab, {"name": "beta", "cpus": "4"})
    tab.submit()
    assert [call[1:] for call in bridge.calls] == [
        ("rename", ("ws-1", "beta"))
    ]
    bridge.succeeded.emit(tab.flight_key, {**running_row(), "name": "beta"})
    assert [call[1:] for call in bridge.calls] == [
        ("rename", ("ws-1", "beta")),
        ("stop", ("ws-1",)),
    ]
    bridge.succeeded.emit(tab.flight_key, {"id": "ws-1", "status": "stopped"})
    bridge.succeeded.emit(
        tab.flight_key,
        {
            **daemon_row(),
            "name": "beta",
            "cpus": 4,
            "changes": ["cpus set to 4"],
        },
    )
    assert [call[1:] for call in bridge.calls][-1] == ("start", ("ws-1",))
    bridge.succeeded.emit(tab.flight_key, {"id": "ws-1", "status": "running"})
    assert tab.note.text() == (
        "resized beta: root 8192 MiB, home 16384 MiB, cpus 4, mem 8192 MiB"
    )


def test_the_stale_row_refusal_asks_the_same_question(qt, monkeypatch) -> None:
    """The stale-row arm (#1323): the row read stopped, the
    daemon's guard refused — the refusal's own words carrying
    the marker — and the refusal asks the question instead of
    only naming itself, a yes walking the restart behind it."""
    tab, bridge = make_tab(qt)
    fake_confirm(monkeypatch, qt, True)
    fill(tab, {"cpus": "4"})
    tab.submit()
    assert [call[1:] for call in bridge.calls] == [
        ("resize", ("ws-1", {"cpus": 4}))
    ]
    bridge.failed.emit(
        tab.flight_key,
        "409: workspace ws-1 is running; stop it before resizing it",
    )
    assert [call[1:] for call in bridge.calls] == [
        ("resize", ("ws-1", {"cpus": 4})),
        ("stop", ("ws-1",)),
    ]
    assert tab.note.text() == STOPPING
    bridge.succeeded.emit(tab.flight_key, {"id": "ws-1", "status": "stopped"})
    bridge.succeeded.emit(
        tab.flight_key,
        {**daemon_row(), "cpus": 4, "changes": ["cpus set to 4"]},
    )
    bridge.succeeded.emit(tab.flight_key, {"id": "ws-1", "status": "running"})
    assert tab.note.text() == (
        "resized alpha: root 8192 MiB, home 16384 MiB, cpus 4, mem 8192 MiB"
    )
    assert tab.apply_button.isEnabled()


def test_a_no_on_the_stale_refusal_keeps_the_refusals_words(
    qt, monkeypatch
) -> None:
    """The stale-row no (#1323): the daemon refused and the
    operator declined the restart — the note carries the
    refusal's own words, not the skipped note, and the form
    stands for a retry."""
    tab, bridge = make_tab(qt)
    fake_confirm(monkeypatch, qt, False)
    fill(tab, {"cpus": "4"})
    tab.submit()
    refusal = "409: workspace ws-1 is running; stop it before resizing it"
    bridge.failed.emit(tab.flight_key, refusal)
    assert tab.note.text() == f"refused: {refusal}"
    assert tab.note.kind == "error"
    assert tab.apply_button.isEnabled()
    assert [call[1] for call in bridge.calls] == ["resize"]


def test_a_non_running_refusal_never_asks(qt, monkeypatch) -> None:
    """The marker's selectivity (#1323): a resize refusal without
    the running tail — a refused shrink — stays the plain
    refusal, and the rename's taken-name refusal does too: only
    the running guard's own words open the question."""
    tab, bridge = make_tab(qt)
    asks = fake_confirm(monkeypatch, qt, True)
    fill(tab, {"cpus": "4"})
    tab.submit()
    bridge.failed.emit(
        tab.flight_key, "409: the shrink refused; free data in /home"
    )
    assert asks == []
    assert tab.note.text() == (
        "refused: 409: the shrink refused; free data in /home"
    )
    fill(tab, {"name": "beta"})
    tab.submit()
    bridge.failed.emit(tab.flight_key, "409: workspace exists")
    assert asks == []
    assert tab.note.text() == "refused: 409: workspace exists"


def test_a_refused_resize_inside_the_restart_answers_plain(
    qt, monkeypatch
) -> None:
    """The loop's end (#1323): a restart the operator answered
    holds its ground — a resize that still refuses inside it
    answers the plain refusal, never the question again, and the
    form stands for the operator's next move."""
    tab, bridge = make_tab(qt)
    fake_confirm(monkeypatch, qt, True)
    tab.host("ws-1", running_row())
    fill(tab, {"cpus": "4"})
    tab.submit()
    bridge.succeeded.emit(tab.flight_key, {"id": "ws-1", "status": "stopped"})
    refusal = "409: workspace ws-1 is running; stop it before resizing it"
    bridge.failed.emit(tab.flight_key, refusal)
    assert tab.note.text() == f"refused: {refusal}"
    assert tab.apply_button.isEnabled()
    assert [call[1] for call in bridge.calls] == ["stop", "resize"]


def test_a_switch_mid_restart_leaves_no_stale_arm(qt, monkeypatch) -> None:
    """The switch's reset (#1323): a restart left standing — its
    stop still out — leaves nothing behind on the next workspace:
    a plain resize there lands plain, with no start riding a
    stale arm."""
    tab, bridge = make_tab(qt)
    fake_confirm(monkeypatch, qt, True)
    tab.host("ws-1", running_row())
    fill(tab, {"cpus": "4"})
    tab.submit()
    assert [call[1] for call in bridge.calls] == ["stop"]
    tab.host("ws-2", {})  # the switch cancels the stop mid-restart
    tab.host("ws-2", {**daemon_row(), "id": "ws-2", "name": "gamma"})
    fill(tab, {"cpus": "8"})
    tab.submit()
    bridge.succeeded.emit(
        tab.flight_key,
        {
            **daemon_row(),
            "id": "ws-2",
            "name": "gamma",
            "cpus": 8,
            "changes": ["cpus set to 8"],
        },
    )
    assert [call[1] for call in bridge.calls] == ["stop", "resize"]
    assert tab.note.text().startswith("resized gamma")


def test_a_refused_start_names_the_stopped_workspace(qt, monkeypatch) -> None:
    """The restart's failed start (#1323): the edit landed and
    the workspace stands stopped — the note says both, the
    outcome line with its waiting clause honest again (the next
    boot, wherever it comes from, reads the new facts) and the
    start's own refusal behind it, so the operator reads what
    stands and where to take it."""
    tab, bridge = make_tab(qt)
    fake_confirm(monkeypatch, qt, True)
    tab.host("ws-1", running_row())
    fill(tab, {"cpus": "4"})
    tab.submit()
    bridge.succeeded.emit(tab.flight_key, {"id": "ws-1", "status": "stopped"})
    bridge.succeeded.emit(
        tab.flight_key,
        {**daemon_row(), "cpus": 4, "changes": ["cpus set to 4"]},
    )
    bridge.failed.emit(tab.flight_key, "503: the host is at capacity")
    assert tab.note.text() == (
        "resized alpha: root 8192 MiB, home 16384 MiB, cpus 4, "
        "mem 8192 MiB (the new topology applies on its next boot); "
        "the start was refused and the workspace stays stopped "
        "— 503: the host is at capacity"
    )
    assert tab.note.kind == "error"
    assert tab.apply_button.isEnabled()
    assert tab.fields["cpus"].text() == "4"


def test_a_refused_stop_inside_the_restart_keeps_the_edit(
    qt, monkeypatch
) -> None:
    """The restart's failed stop (#1323): the workspace still
    runs, the edit stands in the form, and the refusal names
    itself. A retry takes the question again on the row the
    tab still reads as running, and its yes walks the restart
    from the top."""
    tab, bridge = make_tab(qt)
    asks = fake_confirm(monkeypatch, qt, True)
    tab.host("ws-1", running_row())
    fill(tab, {"cpus": "4"})
    tab.submit()
    bridge.failed.emit(tab.flight_key, "409: the workspace is on another host")
    assert tab.note.text() == "refused: 409: the workspace is on another host"
    assert tab.fields["cpus"].text() == "4"
    assert tab.apply_button.isEnabled()
    assert [call[1] for call in bridge.calls] == ["stop"]
    # The retry: the row still reads running, so the question
    # stands again and its yes stops once more.
    tab.submit()
    assert len(asks) == 2
    assert [call[1] for call in bridge.calls] == ["stop", "stop"]
