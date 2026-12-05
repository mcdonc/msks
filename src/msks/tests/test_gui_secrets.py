"""The GUI secrets tab (#966, #997, #1060, #1165): the presenter's
models rendered as the placeholder listing with the audit
group beneath, both tables' columns filling the pane's whole
width — the TTL countdown and the deadline's clock repainted
from the deadline epochs, the coverage in the mint form's own
words, the audit table without its marker column, Renew and
Revoke on the bar beside Mint and Unlock, the mint form, the
renew picker, the revoke gate, the pushed secret family's
frames coalesced into one re-read, every daemon exchange
through the stub bridge's signal emits, the bridge's own tests
holding the real worker's contract. The sentinel pane is gone
(#997). The widget runs under the offscreen platform on every
host (#939's fixture shape)."""

import importlib.util
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

if importlib.util.find_spec("PySide6") is None:
    pytest.skip(
        "PySide6 is not installed on this host",
        allow_module_level=True,
    )

from msks.client import ages as ages_mod  # noqa: E402
from msks.client.data import RestFailure  # noqa: E402
from msks.client.frames import secrets_frame  # noqa: E402
from msks.client.gui import secretrows as secretrows_mod  # noqa: E402
from msks.client.gui import statusflash  # noqa: E402
from msks.client.gui.listtable import fill_columns  # noqa: E402
from msks.client.gui.secrets import (  # noqa: E402
    cells as cells,
)
from msks.client.gui.secrets import (
    mint as mint_mod,
)
from msks.client.gui.secrets import (
    tab as secrets_mod,
)

#: The pinned clock the countdown tests read (#966's fakes): an
#: aware local moment, so every label under test is
#: deterministic on every host's timezone.
NOW = datetime(2030, 1, 2, 3, 4, 5).astimezone()

WIDE = "mskssec2_" + "w" * 24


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
    """The bridge's surface for the tab's tests: the signals the
    tab reads — the calls' answers, the pushed frames, the
    feed's state (#1060) — and the one verb it calls, every
    call recorded — no worker, no network."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.succeeded = FakeSignal()
        self.failed = FakeSignal()
        self.landed = FakeSignal()
        self.feed_served = FakeSignal()
        self.feed_dropped = FakeSignal()

    def call(self, key: str, method: str, *args: object) -> None:
        self.calls.append((key, method, args))


@pytest.fixture()
def qt(tmp_path):
    """The offscreen ``QApplication`` the tab needs, the list's
    own fixture shape (#939): the silent fontconfig, the platform
    pin, and the Qt names imported inside the fixture (a
    collection-time controller has no business loading the
    binding)."""
    fonts = tmp_path / "fonts.conf"
    fonts.write_text("<fontconfig/>\n")
    os.environ["FONTCONFIG_FILE"] = str(fonts)
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6 import QtCore, QtGui, QtTest, QtWidgets

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(
        ["msks-test"]
    )
    # instance() answers the base class; the app is the
    # QApplication the widgets need.
    assert isinstance(app, QtWidgets.QApplication)
    yield SimpleNamespace(
        app=app,
        QtCore=QtCore,
        QtGui=QtGui,
        QtWidgets=QtWidgets,
        QtTest=QtTest,
    )
    # The teardown every GUI test owes its worker (#959): close
    # and delete every top-level widget the test left, then
    # flush Qt's deferred deletions and posted events.
    for widget in app.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(
        None, QtCore.QEvent.Type.DeferredDelete
    )
    app.processEvents()


def placeholder(
    id: int = 1,
    name: str = "github_api",
    workspaces: list[str] | None = None,
    dests: list[str] | None = None,
    expires_at: str | None = None,
    created_at: str | None = None,
    locked: bool = False,
) -> dict:
    """One placeholder row as the listing serves it (#966's
    fakes): the fields the tab's gathered read carries, the
    creation a day behind the pinned clock."""
    return {
        "id": id,
        "workspaces": list(workspaces or []),
        "name": name,
        "dests": list(dests) if dests is not None else ["api.github.com"],
        "created_at": created_at or (NOW - timedelta(days=1)).isoformat(),
        "expires_at": expires_at,
        "locked": locked,
    }


def recorded(
    id: int,
    kind: str,
    *,
    workspaces: list[str] | None = None,
    name: str = "github_api",
    created_at: str = "2030-01-02T03:04:05",
) -> dict:
    """One recorded audit row as the listing serves it (#966's
    fakes): newest first is the endpoint's order — the caller
    stacks them newest first, as the daemon does."""
    return {
        "id": id,
        "kind": kind,
        "workspaces": list(workspaces or []),
        "name": name,
        "dests": [],
        "created_at": created_at,
    }


def page_answer(
    secrets: list[dict] | None = None, audit: list[dict] | None = None
) -> dict:
    """The gathered read's answer shape (#966)."""
    if secrets is None:
        secrets = [
            placeholder(),
            placeholder(
                id=2,
                name="deploy_key",
                workspaces=["ws2", "ws1"],
                dests=[],
                expires_at=(NOW + timedelta(hours=2)).isoformat(),
                locked=True,
            ),
        ]
    if audit is None:
        audit = [
            recorded(3, "mint", created_at="2030-01-02T03:06:07"),
            recorded(2, "revoke", created_at="2030-01-02T03:05:07"),
        ]
    return {"secrets": secrets, "audit": audit}


def pin_clock(monkeypatch, when) -> None:
    """The presenter's clock pinned at both modules that read it
    (#966's fakes): the countdown reads the presenter's own
    binding, the created and audit labels the shared leaf's —
    one pin for all of them, so every label under test is
    deterministic."""
    monkeypatch.setattr(secretrows_mod, "clock_now", lambda: when)
    monkeypatch.setattr(ages_mod, "clock_now", lambda: when)


def make_tab(qt, monkeypatch) -> tuple:
    """The tab over the stub bridge, shown in a real window —
    the shape every test reads: open, first refresh issued and
    answered, both groups standing, the clock pinned."""
    pin_clock(monkeypatch, NOW)
    bridge = StubBridge()
    tab = secrets_mod.SecretsTab(bridge)
    window = qt.QtWidgets.QMainWindow()
    window.setCentralWidget(tab)
    window.resize(1600, 1000)
    window.show()
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())
    return tab, window, bridge


def rows_texts(table) -> list[list[str]]:
    """A group table's rows as their cell texts (#966's fakes
    read): every cell of every row, in table order."""
    return [
        [
            table.item(row, column).text()
            for column in range(table.columnCount())
        ]
        for row in range(table.rowCount())
    ]


def clock(expires_ts: float) -> str:
    """A deadline's local clock (#1165's fakes read): the host's
    own spelling of the EXPIRES cell's stamp, computed the way
    the presenter computes it, so the labels land deterministically
    on every host's timezone."""
    return time.strftime("%H:%M", time.localtime(expires_ts))


def row_of_id(tab, secret_id: int) -> int:
    """The listing row an id shows on (#966's fakes read):
    resolved through the row's own id key, wherever the
    standing sort lands it."""
    for row in range(tab.table.rowCount()):
        item = tab.table.item(row, 0)
        if item is not None and item.data(cells.ROW_KEY_ROLE) == secret_id:
            return row
    raise AssertionError(f"id {secret_id!r} shows on no row")


def test_the_open_tab_issues_its_first_refresh(qt) -> None:
    """The tab fetches when it is shown, not when the strip
    builds it (#966): a background tab asks nothing, the show
    issues the one gathered read, and the countdown's tick
    starts with it."""
    bridge = StubBridge()
    tab = secrets_mod.SecretsTab(bridge)
    window = qt.QtWidgets.QMainWindow()
    window.setCentralWidget(tab)
    assert bridge.calls == []  # construction alone asks nothing
    window.show()
    assert bridge.calls == [(secrets_mod.PAGE_KEY, "secrets_page", ())]
    assert tab.tick_timer.isActive()
    window.close()


def test_the_page_answer_renders_both_groups(qt, monkeypatch) -> None:
    """The two groups from the presenter's models (#966, #1165):
    the placeholder rows with their coverage — the mint form's
    own words — name, destinations, the countdown beside the
    deadline's clock, created label, and lock state; the audit
    rows newest first with their time, kind, identity, and
    destination, no marker column — the standing counts on the
    bottom line."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    deadline = (NOW + timedelta(hours=2)).timestamp()
    assert rows_texts(tab.table) == [
        [
            "daemon-wide",
            "github_api",
            "api.github.com",
            "never",
            "yesterday",
            "open",
        ],
        [
            "scoped: ws1,ws2",
            "deploy_key",
            "-",
            f"2h · {clock(deadline)}",
            "yesterday",
            "locked",
        ],
    ]
    assert [row[1:3] for row in rows_texts(tab.audit_table)] == [
        ["mint", "*/github_api"],
        ["revoke", "*/github_api"],
    ]
    assert tab.counts.text() == "2 placeholders · 2 audit rows"
    assert not tab.list_empty.isVisibleTo(tab)
    assert not tab.audit_empty.isVisibleTo(tab)
    window.close()


def test_the_audit_rows_carry_their_dates_and_no_marker_column(
    qt, monkeypatch
) -> None:
    """The audit group's own columns (#1064, #1165): a row from
    the pinned clock's own day keeps the clock alone in its TIME
    cell, a row from an earlier day carries its date beside the
    clock — and the table carries TIME, KIND, PLACEHOLDER, and
    DEST alone. The daemon records the four lifecycle kinds, so
    the sighting marker's column stood blank on every render and
    is gone; nothing in the secrets package names the column or
    its tip, the issue's own criterion."""
    pinned = NOW + timedelta(days=3)
    tab, window, _bridge = make_tab(qt, monkeypatch)
    pin_clock(monkeypatch, pinned)
    tab.on_succeeded(
        secrets_mod.PAGE_KEY,
        page_answer(
            audit=[
                recorded(3, "revoke"),
                recorded(4, "mint", created_at=pinned.isoformat()),
            ]
        ),
    )
    assert cells.AUDIT_COLUMNS == ("TIME", "KIND", "PLACEHOLDER", "DEST")
    assert tab.audit_table.columnCount() == 4
    assert [
        tab.audit_table.horizontalHeaderItem(column).text()
        for column in range(tab.audit_table.columnCount())
    ] == list(cells.AUDIT_COLUMNS)
    cells_by_kind = {row[1]: row[0] for row in rows_texts(tab.audit_table)}
    assert cells_by_kind["mint"] == time.strftime(
        "%H:%M:%S",
        time.localtime(secretrows_mod.audit_stamp_epoch(pinned.isoformat())),
    )
    assert cells_by_kind["revoke"] == time.strftime(
        "%Y-%m-%d %H:%M:%S",
        time.localtime(
            secretrows_mod.audit_stamp_epoch("2030-01-02T03:04:05")
        ),
    )
    assert [row[2:] for row in rows_texts(tab.audit_table)] == [
        ["*/github_api", ""],
        ["*/github_api", ""],
    ]
    # Nothing in the package names the marker column or its tip.
    for module in sorted(Path(cells.__file__).parent.glob("*.py")):
        text = module.read_text()
        assert "MARKER_COLUMN" not in text, module
        assert "MARKER_TIP" not in text, module
    window.close()


def test_the_empty_states_name_their_absence(qt, monkeypatch) -> None:
    """The empty groups (#966): the listing's own advice — the
    Mint action's name — and the audit view's own line, with the
    tables carrying nothing."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    tab.refresh()
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer(secrets=[], audit=[]))
    assert tab.table.rowCount() == 0
    assert tab.audit_table.rowCount() == 0
    assert tab.list_empty.text() == "No placeholders — Mint mints one."
    assert tab.list_empty.isVisibleTo(tab)
    assert tab.audit_empty.isVisibleTo(tab)
    assert tab.counts.text() == "0 placeholders · 0 audit rows"
    window.close()


def table_spare(table) -> int:
    """A table's viewport width beyond its columns' total
    (#997's fakes read): what the fill has left to give."""
    return table.viewport().width() - sum(
        table.columnWidth(column) for column in range(table.columnCount())
    )


def test_both_tables_fill_the_window_width(qt, monkeypatch) -> None:
    """The tables fill their panes (#997): after a window resize
    re-flows the columns, each table's columns take the whole
    viewport width — no dead margin beside either table — on
    the window the test sized and on a wider one alike."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    for width in (1200, 2000):
        window.resize(width, 900)
        qt.app.processEvents()
        for table in (tab.table, tab.audit_table):
            assert 0 <= table_spare(table) <= table.columnCount()
    window.close()


def test_the_tables_never_owe_a_horizontal_bar(qt, monkeypatch) -> None:
    """A vertical scrollbar appearing after a fill (#997): the
    viewport's own resize re-flows the columns against the
    narrower pane — a pane never owes the operator a horizontal
    bar for it, the images tab's own rule (#964)."""
    rows = [placeholder(id=i, name=f"key_{i}") for i in range(1, 60)]
    tab, window, _bridge = make_tab(qt, monkeypatch)
    window.resize(900, 300)
    qt.app.processEvents()
    tab.refresh()
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer(secrets=rows))
    qt.app.processEvents()
    for table in (tab.table, tab.audit_table):
        assert table.horizontalScrollBar().maximum() == 0
        assert 0 <= table_spare(table) <= table.columnCount()
    window.close()


def test_a_window_resized_behind_a_hidden_tab_reflows_on_show(
    qt, monkeypatch
) -> None:
    """A window resized while the tab stands hidden (#997): the
    pane's resize reaches the tables at the tab's next show,
    the columns re-flowing against the window's current width —
    no dead margin beside the tables on the return."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    tab.setVisible(False)
    window.resize(1900, 900)
    qt.app.processEvents()
    tab.setVisible(True)
    qt.app.processEvents()
    for table in (tab.table, tab.audit_table):
        assert 0 <= table_spare(table) <= table.columnCount()
    window.close()


def test_a_wider_window_widens_the_columns(qt, monkeypatch) -> None:
    """The reflow follows the window (#997): a wider window
    widens the columns' total with it, the spare shared out
    again — each table keeps filling all the horizontal space
    the window gives."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    window.resize(1100, 900)
    qt.app.processEvents()
    narrow = sum(
        tab.table.columnWidth(column)
        for column in range(tab.table.columnCount())
    )
    window.resize(2100, 900)
    qt.app.processEvents()
    wide = sum(
        tab.table.columnWidth(column)
        for column in range(tab.table.columnCount())
    )
    assert wide > narrow + 400
    assert 0 <= table_spare(tab.table) <= tab.table.columnCount()
    window.close()


def test_fill_columns_shares_the_spare_exactly(qt) -> None:
    """The shared fill's arithmetic (#997): a table wider than
    its contents lands its columns' total exactly on the
    viewport's width, the odd pixel to the earlier columns."""
    table = qt.QtWidgets.QTableWidget(1, 3)
    for column, text in enumerate(("one", "a-longer-cell", "x")):
        table.setItem(0, column, qt.QtWidgets.QTableWidgetItem(text))
    table.setHorizontalHeaderLabels(("FIRST", "SECOND", "THIRD"))
    # The pane's geometry must be real before the fill reads it
    # (#997): a widget the platform never showed carries a
    # placeholder viewport size that varies by host.
    table.show()
    qt.app.processEvents()
    table.resize(700, 120)
    qt.app.processEvents()
    table.resizeColumnsToContents()
    contents = [
        table.columnWidth(column) for column in range(table.columnCount())
    ]
    fill_columns(table)
    widths = [table.columnWidth(column) for column in range(3)]
    assert sum(widths) == table.viewport().width()
    shares = [width - content for width, content in zip(widths, contents)]
    assert max(shares) - min(shares) <= 1  # the odd pixel to the earlier


def test_fill_columns_keeps_the_contents_on_a_tight_pane(qt) -> None:
    """A pane tighter than the contents (#997): the columns
    keep their contents' widths — nothing crushes below what
    the values ask, and the table scrolls instead."""
    table = qt.QtWidgets.QTableWidget(1, 3)
    for column, text in enumerate(
        (
            "a-very-long-cell-value-here",
            "another-long-one-here",
            "third-long-value-here",
        )
    ):
        table.setItem(0, column, qt.QtWidgets.QTableWidgetItem(text))
    # The pane's geometry must be real before the fill reads it
    # (#997): a widget the platform never showed carries a
    # placeholder viewport size that varies by host.
    table.show()
    qt.app.processEvents()
    table.resize(160, 100)
    qt.app.processEvents()
    table.resizeColumnsToContents()
    contents = [
        table.columnWidth(column) for column in range(table.columnCount())
    ]
    fill_columns(table)
    widths = [table.columnWidth(column) for column in range(3)]
    assert widths == contents
    assert sum(widths) > table.viewport().width()


def test_the_ttl_column_counts_down_without_a_daemon_call(
    qt, monkeypatch
) -> None:
    """The countdown's own read (#966, #1165): the EXPIRES cells
    repaint from the deadline epochs the presenter landed — the
    countdown half alone moves, the deadline's clock beside it
    standing — paint-time math over the cached models, the
    bridge asked nothing per tick, and a row without an epoch
    keeps its frozen cell."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    deadline = (NOW + timedelta(hours=2)).timestamp()
    assert tab.table.item(row_of_id(tab, 2), cells.EXPIRES_COLUMN).text() == (
        f"2h · {clock(deadline)}"
    )
    pin_clock(monkeypatch, NOW + timedelta(minutes=90))
    tab.on_tick()
    assert bridge.calls == []  # no daemon call per tick
    assert tab.table.item(row_of_id(tab, 2), cells.EXPIRES_COLUMN).text() == (
        f"30m · {clock(deadline)}"
    )
    pin_clock(monkeypatch, NOW + timedelta(hours=3))
    tab.on_tick()
    assert tab.table.item(row_of_id(tab, 2), cells.EXPIRES_COLUMN).text() == (
        f"expired · {clock(deadline)}"
    )
    # The unbounded row keeps its frozen cell.
    assert tab.table.item(row_of_id(tab, 1), cells.EXPIRES_COLUMN).text() == (
        "never"
    )
    window.close()


def test_a_refresh_under_a_flight_already_out_is_carried(
    qt, monkeypatch
) -> None:
    """The refresh guard (#966, the listing's own): a refresh
    already in flight is skipped — and the gate carries the
    ask: the landing takes the flight the gate refused, so a
    refresh is never dropped either."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    tab.refresh()
    tab.refresh()
    assert bridge.calls == [(secrets_mod.PAGE_KEY, "secrets_page", ())]
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())
    # The carried ask flew on the landing.
    assert bridge.calls[-1] == (secrets_mod.PAGE_KEY, "secrets_page", ())
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())
    bridge.calls.clear()
    tab.refresh()
    assert len(bridge.calls) == 1
    window.close()


def test_a_pushed_secret_frame_re_reads_behind_the_window(
    qt, monkeypatch
) -> None:
    """#1060: the secret family's frames arm the coalescing
    window — mint, revoke, unlock, expiry, swap, sighting —
    and the window's fire takes one silent re-read (the flash
    line untouched, the action landings' own rule)."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    bridge.landed.emit(
        {"event": "secret.mint", "data": {"workspace_id": "ws-a"}}
    )
    assert bridge.calls == []  # the window holds the read back
    assert tab.frame_timer.isActive()
    tab.frame_due()
    assert bridge.calls == [(secrets_mod.PAGE_KEY, "secrets_page", ())]
    assert tab.status.text() == ""
    window.close()


def test_a_frame_burst_coalesces_into_one_read(qt, monkeypatch) -> None:
    """#1060: an intercepted request burst — one ``secret.swap``
    frame per request — produces one re-read, not one per
    frame: frames landing inside the window absorb into the
    single flight its fire takes."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    for host in ("api.example", "cdn.example", "auth.example"):
        bridge.landed.emit({"event": "secret.swap", "data": {"host": host}})
    tab.frame_due()
    assert bridge.calls == [(secrets_mod.PAGE_KEY, "secrets_page", ())]
    window.close()


def test_a_sustained_burst_re_arms_the_window_flight_by_flight(
    qt, monkeypatch
) -> None:
    """#1060: a burst that outlasts the window never chains
    flights frame by frame: each fire takes one read, and the
    frames that land under it arm the next window — one flight
    per window, whatever the pace."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    bridge.landed.emit({"event": "secret.swap", "data": {}})
    tab.frame_due()  # the window's first fire
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())
    assert len(bridge.calls) == 1
    # The frames that land under the read arm the next window.
    bridge.landed.emit({"event": "secret.swap", "data": {}})
    bridge.landed.emit({"event": "secret.sighting", "data": {}})
    assert len(bridge.calls) == 1
    tab.frame_due()
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())
    assert len(bridge.calls) == 2
    window.close()


def test_the_frame_window_fires_on_the_real_timer(qt, monkeypatch) -> None:
    """#1060's review round: the window is a real single-shot
    timer — a frame arms it, the fire lands on the event loop's
    own clock, and the coalesced read flies without any hand
    calling the slot."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    bridge.landed.emit({"event": "secret.mint", "data": {}})
    qt.QtTest.QTest.qWait(700)
    assert bridge.calls == [(secrets_mod.PAGE_KEY, "secrets_page", ())]
    window.close()


def test_a_pushed_frame_on_a_hidden_tab_reads_nothing(qt, monkeypatch) -> None:
    """#1060: a hidden tab re-reads whole at its next show, not
    at every frame — and the hide stops a window the frames
    armed, so nothing fires on a page the operator cannot
    see."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    bridge.landed.emit({"event": "secret.expiry", "data": {}})
    assert tab.frame_timer.isActive()  # the window armed while shown
    window.hide()
    qt.app.processEvents()
    assert not tab.frame_timer.isActive()
    qt.QtTest.QTest.qWait(700)
    assert bridge.calls == []
    window.close()


def test_a_frame_outside_the_secret_family_reads_nothing(
    qt, monkeypatch
) -> None:
    """#1060: another surface's family is not this page's to
    read — a workspace or image frame lands and decides
    nothing here."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    bridge.landed.emit({"event": "workspace.status", "data": {}})
    bridge.landed.emit({"event": "image.changed", "data": {}})
    assert bridge.calls == []
    assert not tab.frame_timer.isActive()
    window.close()


def test_the_serve_poke_re_reads_whole(qt, monkeypatch) -> None:
    """#1019's rule on the page (#1060): the feed's serve poke
    re-reads whole while the tab owns the window — frames
    published before the connection stood never landed — and a
    hidden tab reads nothing."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    bridge.feed_served.emit()
    assert bridge.calls == [(secrets_mod.PAGE_KEY, "secrets_page", ())]
    bridge.calls.clear()
    window.hide()
    qt.app.processEvents()
    bridge.feed_served.emit()
    assert bridge.calls == []
    window.close()


def test_a_feed_drop_flashes_on_the_page_that_owns_the_window(
    qt, monkeypatch
) -> None:
    """#946's outage tell on the page (#1060): the pushed frames
    are the page's freshness now that no button stands, so the
    drop flashes on the tab the operator sees and stays quiet
    on a hidden one."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.feed_dropped.emit("the socket broke")
    assert tab.status.text() == ("the events feed dropped — the socket broke")
    window.hide()
    qt.app.processEvents()
    tab.status.clear()
    bridge.feed_dropped.emit("the socket broke again")
    assert tab.status.text() == ""
    window.close()


def test_the_secrets_frame_classifier() -> None:
    """#1060: the page's classifier — the whole secret family
    reads (the routes' rare kinds and the interceptor's chatty
    ones), every other family is another surface's own."""
    assert secrets_frame({"event": "secret.mint", "data": {}})
    assert secrets_frame({"event": "secret.revoke", "data": {}})
    assert secrets_frame({"event": "secret.unlock", "data": {}})
    assert secrets_frame({"event": "secret.expiry", "data": {}})
    assert secrets_frame({"event": "secret.swap", "data": {}})
    assert secrets_frame({"event": "secret.sighting", "data": {}})
    assert not secrets_frame({"event": "workspace.status", "data": {}})
    assert not secrets_frame({"event": "image.changed", "data": {}})
    assert not secrets_frame({})


def test_an_answer_for_another_key_answers_nothing(qt, monkeypatch) -> None:
    """A stranger's key answers nothing (#966): the tab took no
    such flight, so its answer belongs to whoever did — the
    groups and the status line stand."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    standing = rows_texts(tab.table)
    tab.on_succeeded("someone-elses", {"secrets": [], "audit": []})
    assert rows_texts(tab.table) == standing
    tab.on_failed("someone-elses", RestFailure("nope", reach=False))
    assert tab.status.text() == ""
    window.close()


def test_a_failed_page_fetch_flashes_and_the_groups_stand(
    qt, monkeypatch
) -> None:
    """A refused gathered read (#966): the failure flashes on
    the status line — an outage stands until an answer resolves
    it — and the groups already on screen stand."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    standing = rows_texts(tab.table)
    tab.refresh()
    tab.on_failed(secrets_mod.PAGE_KEY, RestFailure("daemon gone", reach=True))
    assert not tab.pending
    assert tab.status.text() == "daemon gone"
    assert tab.daemon_down  # the mixin's state, not the flash's (#1132)
    assert rows_texts(tab.table) == standing
    window.close()


def test_an_outage_stands_through_the_heartbeat_and_recovers(
    qt, monkeypatch
) -> None:
    """The mixin's contract on the tab (#1132, #904): an
    outage's text stands under the feed's heartbeat — each flash
    runs its span and the text takes the line back — and the
    first answered read while the daemon is down says the
    recovery once, then clears with its span."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    monkeypatch.setattr(statusflash, "FLASH_MS", 5)
    tab.pending = True
    tab.on_failed(secrets_mod.PAGE_KEY, RestFailure("daemon gone", reach=True))
    assert tab.status.text() == "daemon gone"
    assert tab.daemon_down
    bridge.feed_dropped.emit("the dial failed: connection refused")
    assert "the dial failed" in tab.status.text()
    assert tab.daemon_down  # the heartbeat touches nothing
    tab.clear_stale(tab.flash_seq)  # the heartbeat's span ends
    assert tab.status.text() == "daemon gone"  # the outage stood
    tab.refresh()  # the serve poke's read
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())
    assert tab.status.text() == "daemon back — secrets resumed"
    assert not tab.daemon_down
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and tab.status.text():
        qt.app.processEvents()
        time.sleep(0.01)
    assert tab.status.text() == ""  # the recovery's own span
    window.close()


def test_an_actions_answer_resolves_the_outage_behind_its_outcome(
    qt, monkeypatch
) -> None:
    """The #776 mask on the tab (#1132): a renew's answer is the
    daemon answering — the standing outage resolves behind the
    outcome's own flash, and the read the action triggers lands
    without the recovery's words."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    monkeypatch.setattr(statusflash, "FLASH_MS", 5)
    tab.pending = True
    tab.on_failed(secrets_mod.PAGE_KEY, RestFailure("daemon gone", reach=True))
    assert tab.daemon_down
    tab.action_pending = True
    tab.action_model = tab.secret_models[0]
    outcome = cells.renewed_text(tab.action_model, {})
    tab.on_succeeded(secrets_mod.RENEW_KEY, {})
    assert tab.status.text() == outcome
    assert not tab.daemon_down
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())  # the action's read
    assert tab.status.text() == outcome  # the outcome keeps the line
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and tab.status.text():
        qt.app.processEvents()
        time.sleep(0.01)
    assert tab.status.text() == ""  # its own span, no recovery's words
    window.close()


def test_the_selection_carries_across_a_rebuild(qt, monkeypatch) -> None:
    """A refresh carries the operator's hold by row content
    (#966, the listing's own rule): the held row follows its id
    wherever the rebuild lands it, and a row the new listing
    dropped simply loses its hold."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    tab.table.selectRow(row_of_id(tab, 2))
    tab.refresh()
    tab.on_succeeded(
        secrets_mod.PAGE_KEY,
        page_answer(secrets=[placeholder(id=2, name="deploy_key")]),
    )
    assert tab.table.rowCount() == 1
    assert (
        tab.table.item(tab.table.currentRow(), 0).data(cells.ROW_KEY_ROLE) == 2
    )
    tab.refresh()
    tab.on_succeeded(
        secrets_mod.PAGE_KEY, page_answer(secrets=[placeholder()])
    )
    assert tab.table.selectedItems() == []
    window.close()


def test_the_listing_columns_sort_by_their_ranks(qt, monkeypatch) -> None:
    """The listing's header clicks sort (#966): the countdown by
    its deadline epoch — the unbounded row last — the created
    label by its epoch, the plain cells by their words."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    tab.table.sortByColumn(
        cells.EXPIRES_COLUMN,
        qt.QtCore.Qt.SortOrder.AscendingOrder,
    )
    assert [
        item.data(cells.ROW_KEY_ROLE)
        for item in (tab.table.item(row, 0) for row in range(2))
    ] == [2, 1]
    tab.table.sortByColumn(
        cells.EXPIRES_COLUMN,
        qt.QtCore.Qt.SortOrder.DescendingOrder,
    )
    assert [
        item.data(cells.ROW_KEY_ROLE)
        for item in (tab.table.item(row, 0) for row in range(2))
    ] == [1, 2]
    window.close()


def test_the_page_carries_no_sentinel_pane(qt, monkeypatch) -> None:
    """The sentinel pane is gone (#997): the page's groups are
    the placeholder listing and the audit table alone, and an
    activated row sends nothing — the tab took no sentinel
    flight."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    groups = [box.title() for box in tab.findChildren(qt.QtWidgets.QGroupBox)]
    assert groups == [cells.LIST_GROUP, cells.AUDIT_GROUP]
    assert not hasattr(secrets_mod, "SENTINEL_KEY")
    bridge.calls.clear()
    tab.table.activated.emit(tab.table.model().index(row_of_id(tab, 1), 0))
    tab.on_succeeded("secrets-sentinel", dict(placeholder(), sentinel=WIDE))
    tab.on_failed("secrets-sentinel", RestFailure("nope", reach=False))
    assert bridge.calls == []
    assert tab.status.text() == ""
    window.close()


def test_the_action_buttons_sit_at_the_bottom(qt, monkeypatch) -> None:
    """The page's action row (#1011, #1060, #1147, #1165): Mint,
    Unlock, Renew, and Revoke on the row at the bottom of the
    page in the reading order — no Refresh button stands — below
    the two groups and above the standing counts, the flash line
    taking the row's rest."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    layout = tab.layout()
    assert layout.itemAt(0).widget().title() == cells.LIST_GROUP
    assert layout.itemAt(1).widget().title() == cells.AUDIT_GROUP
    bar = layout.itemAt(2)  # the page's bottom row
    assert bar.itemAt(0).widget() is tab.mint_button
    assert bar.itemAt(1).widget() is tab.unlock_button
    assert bar.itemAt(2).widget() is tab.renew_button
    assert bar.itemAt(3).widget() is tab.revoke_button
    assert tab.renew_button.text() == "Renew…"
    assert tab.revoke_button.text() == "Revoke…"
    assert bar.itemAt(4).widget() is tab.status
    # The counts line shares its row with the dictate pill at the
    # right end (#1214); this tab has no controller, so the line
    # fills the row.
    assert layout.itemAt(3).widget().layout().itemAt(0).widget() is tab.counts
    assert tab.pill is None
    window.close()


def test_the_unlock_button_asks_the_windows_flow(qt, monkeypatch) -> None:
    """The Unlock button (#1147): the tab holds no flow of its
    own — the press emits the ask the window's flow connects
    to, sends nothing over the bridge itself, and the listing
    stands as it was."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    asked: list[tuple] = []
    tab.unlock_asked.connect(lambda: asked.append(()))
    assert tab.unlock_button.text() == "Unlock…"
    calls = list(bridge.calls)
    tab.unlock_button.click()
    assert asked == [()]
    assert bridge.calls == calls
    window.close()


def test_renew_picks_the_ttl_and_posts_it(qt, monkeypatch) -> None:
    """The renew action (#966): the picker opens over the
    presenter's span with its own default — the nearest choice
    to the row's remaining lifetime — and the pick posts the
    renewal with its seconds; the landing flashes the extended
    lifetime in the countdown's own vocabulary and refreshes
    the listing."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    model = next(m for m in tab.secret_models if m.id == 2)
    monkeypatch.setattr(tab, "pick_ttl", lambda model: "6h")
    bridge.calls.clear()
    tab.renew_row(model)
    assert bridge.calls == [
        (secrets_mod.RENEW_KEY, "renew_secret", (2, 21600))
    ]
    tab.on_succeeded(
        secrets_mod.RENEW_KEY,
        {"id": 2, "expires_at": (NOW + timedelta(hours=6)).isoformat()},
    )
    assert tab.status.text() == (
        "renewed ws1,ws2/deploy_key · expires "
        f"6h · {clock((NOW + timedelta(hours=6)).timestamp())}"
    )
    assert bridge.calls[-1] == (secrets_mod.PAGE_KEY, "secrets_page", ())
    window.close()


def test_the_renew_picker_reads_the_default(qt, monkeypatch) -> None:
    """The renew picker's opening choice (#966, #1165): the
    presenter's nearest choice over the row's raw deadline — a
    cancelled picker decides nothing. The question joins the
    row's ids straight onto its name, the cell's ``scoped:``
    prefix left for the listing."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    model = next(m for m in tab.secret_models if m.id == 2)
    picked: dict = {}

    def fake_pick(parent, title, label, choices, current):
        picked["label"] = label
        picked["choices"] = choices
        picked["current"] = current
        return None

    monkeypatch.setattr(secrets_mod, "pick_item", fake_pick)
    assert tab.pick_ttl(model) is None
    assert picked["label"] == "renew ws1,ws2/deploy_key for"
    assert picked["choices"] == list(secretrows_mod.SECRET_TTLS)
    assert picked["current"] == "1h"
    window.close()


def test_revoke_asks_first_and_posts_the_delete(qt, monkeypatch) -> None:
    """The revoke action (#966): a No on the confirmation sends
    nothing to the daemon; a Yes posts the DELETE ``secret
    revoke`` makes, the landing flashing the retired row's label
    and refreshing the listing."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    model = next(m for m in tab.secret_models if m.id == 1)
    bridge.calls.clear()
    monkeypatch.setattr(tab, "confirm_revoke", lambda model: False)
    tab.revoke_row(model)
    assert bridge.calls == []
    monkeypatch.setattr(tab, "confirm_revoke", lambda model: True)
    tab.revoke_row(model)
    assert bridge.calls == [(secrets_mod.REVOKE_KEY, "revoke_secret", (1,))]
    tab.on_succeeded(secrets_mod.REVOKE_KEY, {"revoked": 1})
    assert tab.status.text() == "revoked daemon-wide/github_api"
    assert bridge.calls[-1] == (secrets_mod.PAGE_KEY, "secrets_page", ())
    window.close()


def test_one_action_flight_at_a_time(qt, monkeypatch) -> None:
    """The action gate (#966, the listing's own rule): while a
    renew or revoke flight is out, the next action sends
    nothing; a refusal releases the gate and flashes."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    model = next(m for m in tab.secret_models if m.id == 1)
    bridge.calls.clear()
    monkeypatch.setattr(tab, "pick_ttl", lambda model: "1h")
    monkeypatch.setattr(tab, "confirm_revoke", lambda model: True)
    tab.renew_row(model)
    tab.revoke_row(model)
    assert len(bridge.calls) == 1
    tab.on_failed(secrets_mod.RENEW_KEY, RestFailure("refused", reach=False))
    assert not tab.action_pending
    assert tab.status.text() == "refused"
    tab.revoke_row(model)
    assert len(bridge.calls) == 2
    window.close()


def test_the_row_menu_carries_the_two_actions(qt, monkeypatch) -> None:
    """A right-click on a placeholder row opens its menu
    (#966, #997): the renew and the revoke — each driving its
    own action; a press on no row opens nothing."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    menu = tab.row_menu(row_of_id(tab, 1))
    assert [action.text() for action in menu.actions()] == [
        "Renew…",
        "Revoke…",
    ]
    assert tab.row_menu(99) is None
    monkeypatch.setattr(tab, "pick_ttl", lambda model: "7d")
    menu.actions()[0].trigger()
    assert bridge.calls[-1] == (
        secrets_mod.RENEW_KEY,
        "renew_secret",
        (1, 604800),
    )
    window.close()


def test_the_mint_form_checks_its_fields_locally(qt) -> None:
    """The mint form's local checks (#966, the TUI form's own
    rules): each refusal names itself on the note line and
    sends nothing — the name's shape, the destinations, the
    scoped pick, the value."""
    bridge = StubBridge()
    mint_mod.MintDialog(bridge)
    cases = [
        (
            {},
            "a name is required",
        ),
        (
            {"name": "1bad"},
            "name: letters, numbers, or underscores, no leading digit",
        ),
        (
            {"name": "ok"},
            "at least one destination is required",
        ),
        (
            {"name": "ok", "dests": "bad one, api.github.com"},
            "dest bad one: an exact hostname or a suffix like .example.com",
        ),
        (
            {"name": "ok", "dests": "api.github.com"},
            "a value is required",
        ),
        (
            {
                "name": "ok",
                "dests": "api.github.com",
                "coverage": "scoped",
                "workspaces": [],
                "value": "x",
            },
            "scoped coverage picks at least one workspace",
        ),
    ]
    for values, note in cases:
        body, error = cells.mint_body(values)
        assert body is None
        assert error == note
    assert bridge.calls == []


def test_the_mint_body_carries_the_picked_ttl(qt) -> None:
    """The whole mint body (#966): the scoped pick's sorted
    workspaces, the value, and the picked ``ttl_s`` — the
    unbounded pick sending none, the daemon's own default."""
    body, error = cells.mint_body(
        {
            "name": " github_api ",
            "dests": " api.github.com , .example.com ",
            "coverage": "scoped",
            "workspaces": ["ws2", "ws1"],
            "ttl": "6h",
            "value": " the real secret ",
        }
    )
    assert error == ""
    assert body == {
        "name": "github_api",
        "dests": ["api.github.com", ".example.com"],
        "workspaces": ["ws1", "ws2"],
        "ttl_s": 21600,
        "value": "the real secret",
    }
    body, _error = cells.mint_body(
        {
            "name": "github_api",
            "dests": "api.github.com",
            "coverage": "daemon-wide",
            "workspaces": [],
            "ttl": "unbounded",
            "value": "x",
        }
    )
    assert body is not None  # the unbounded mint carries one
    assert "ttl_s" not in body
    assert "workspaces" not in body


def test_the_mint_dialog_posts_and_lands(qt, monkeypatch) -> None:
    """The mint dialog's flight (#966): the submit posts the
    body through the bridge with the Mint button held; a landed
    mint accepts with its reply — the row carrying the sentinel
    the page no longer displays (#997) — and the tab refreshes
    and flashes the row's label. A cancel decides nothing."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    dialog = mint_mod.MintDialog(bridge)
    dialog.show()
    assert (
        mint_mod.WORKSPACES_KEY,
        "workspaces",
        (),
    ) in bridge.calls
    dialog.on_succeeded(
        mint_mod.WORKSPACES_KEY,
        [{"id": "ws1", "name": "web"}, {"id": "ws2"}],
    )
    assert dialog.workspaces.count() == 2
    dialog.name.setText("github_api")
    dialog.dests.setText("api.github.com")
    dialog.value.setText("the real secret")
    dialog.ttl.setCurrentIndex(3)  # 1d
    bridge.calls.clear()
    dialog.submit()
    assert bridge.calls == [
        (
            mint_mod.MINT_KEY,
            "mint_secret",
            (
                {
                    "name": "github_api",
                    "dests": ["api.github.com"],
                    "ttl_s": 86400,
                    "value": "the real secret",
                },
            ),
        )
    ]
    assert not dialog.mint_button.isEnabled()
    reply = dict(placeholder(id=9), sentinel=WIDE)
    dialog.on_succeeded(mint_mod.MINT_KEY, reply)
    assert dialog.reply == reply
    bridge.calls.clear()
    landed = SimpleNamespace(reply=reply, exec=lambda: 1)
    monkeypatch.setattr(
        secrets_mod, "MintDialog", lambda bridge, parent=None: landed
    )
    tab.open_mint()
    assert bridge.calls == [(secrets_mod.PAGE_KEY, "secrets_page", ())]
    assert tab.status.text() == "minted daemon-wide/github_api"
    window.close()


def test_a_refused_mint_keeps_the_fields(qt) -> None:
    """A refused mint (#966): the failure lands on the note
    line with the fields kept for a retry."""
    bridge = StubBridge()
    dialog = mint_mod.MintDialog(bridge)
    dialog.name.setText("github_api")
    dialog.dests.setText("api.github.com")
    dialog.value.setText("x")
    dialog.submit()
    dialog.on_failed(mint_mod.MINT_KEY, RestFailure("name taken", reach=False))
    assert dialog.mint_button.isEnabled()
    assert dialog.note.text() == "name taken"
    assert dialog.name.text() == "github_api"
    dialog.on_failed(
        mint_mod.WORKSPACES_KEY, RestFailure("no list", reach=False)
    )
    assert dialog.note.text() == "workspace list failed: no list"


def test_the_flash_clears_after_its_span(qt, monkeypatch) -> None:
    """The flash machinery (#939's, the tab's own): a refusal's
    message clears after its span, and a flash in its span keeps
    the line through a landing (#776's mask, #1132) — the
    standing counts clear only the fetch's own text, the
    flash's own timeout clearing it."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    tab.flash("a refusal")
    assert tab.status.text() == "a refusal"
    tab.clear_stale(tab.flash_seq)
    assert tab.status.text() == ""
    tab.flash("another")
    stale = tab.flash_seq
    tab.standing()
    assert tab.status.text() == "another"  # the landing kept it
    tab.clear_stale(stale)
    assert tab.status.text() == ""
    window.close()


def test_the_recovery_stays_visible_through_a_carried_read(
    qt, monkeypatch
) -> None:
    """The carried ask after an outage (#1132, #1060): the
    recovery's flash lands on the first answer and the carried
    read's own landing does not clear it — the line was the
    recovery's, not the fetch's."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    tab.pending = True
    tab.on_failed(secrets_mod.PAGE_KEY, RestFailure("daemon gone", reach=True))
    tab.refresh()  # the flight out
    assert tab.status.text().startswith("fetching")
    tab.refresh()  # carried: the gather's landing takes the read
    assert tab.refresh_due
    bridge.calls.clear()
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())
    assert tab.status.text() == "daemon back — secrets resumed"
    read = ("secrets-page", "secrets_page", ())
    assert tab.pending and bridge.calls == [read]  # the carried read, out
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())  # the carried read
    assert tab.status.text() == "daemon back — secrets resumed"  # still shown
    window.close()


def test_a_half_built_wrapper_fetches_nothing(qt) -> None:
    """A wrapper without its ``bridge`` (#959): Qt can deliver
    events to a widget whose construction never finished — the
    show fetches nothing and starts no tick."""
    bridge = StubBridge()
    tab = secrets_mod.SecretsTab(bridge)
    del tab.bridge
    tab.showEvent(qt.QtGui.QShowEvent())
    assert bridge.calls == []
    assert not tab.pending


def test_a_half_built_wrapper_sizes_nothing_on_resize(qt) -> None:
    """A wrapper without its tables (#959, #997): a resize event
    Qt delivers mid-construction sizes nothing — the guard
    answers for the tables that do not exist yet."""
    bridge = StubBridge()
    tab = secrets_mod.SecretsTab(bridge)
    del tab.audit_table
    size = qt.QtCore.QSize(800, 600)
    tab.resizeEvent(qt.QtGui.QResizeEvent(size, size))
    assert bridge.calls == []


def test_the_package_presents_its_parts_lazily() -> None:
    """The package's lazy presentation (#966, the images
    package's own pattern): importing ``gui.secrets`` alone
    loads no Qt, and a name the package does not carry answers
    its own AttributeError."""
    import sys

    for name in list(sys.modules):
        if name.startswith("msks.client.gui.secrets"):
            del sys.modules[name]
    import msks.client.gui.secrets as package

    assert not any(
        name.startswith("msks.client.gui.secrets.") for name in sys.modules
    )
    assert package.SecretsTab is not None  # the lazy load happens
    import pytest

    with pytest.raises(AttributeError):
        package.no_such_part


def test_the_mint_checks_match_the_tui_form() -> None:
    """The mirrored mint vocabulary keeps parity with the TUI
    form (#966): the name and destination patterns, the
    comma-splitting, and the refusals agree over the same
    corpus — a rule change on one side must fail here rather
    than drift the two forms apart."""
    from msks.client.tui.secrets import cells as tui_cells

    assert cells.MINT_NAME.pattern == tui_cells.MINT_NAME.pattern
    assert cells.DEST_ENTRY.pattern == tui_cells.DEST_ENTRY.pattern
    assert secretrows_mod.COVERAGE_WIDE == tui_cells.COVERAGE_WIDE
    assert secretrows_mod.COVERAGE_SCOPED == tui_cells.COVERAGE_SCOPED
    for field in ("a, b , , c", " x ", ",", "single"):
        assert cells.split_entries(field) == tui_cells.split_entries(field)
    for entry in (
        "api.github.com",
        ".example.com",
        "a.b.example",
        "no space allowed",
        "-leading",
        "trailing-",
        "UPPER",
        "dot.",
    ):
        assert (cells.refused_dest([entry]) is None) == (
            tui_cells.refused_dest([entry]) is None
        )


def test_the_bar_buttons_cross_by_arrows(qt, monkeypatch) -> None:
    """The bar buttons' arrow bridges (#962's rule, the tab's
    own — Unlock beside Mint, #1147, and Renew and Revoke beside
    them, #1165): Up and Down answer themselves — handing the
    keyboard onward from where the operator stands — and leave
    every other event to Qt's own handling."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    key = qt.QtCore.Qt.Key
    press = qt.QtCore.QEvent.Type.KeyPress
    mods = qt.QtCore.Qt.KeyboardModifier.NoModifier
    down = qt.QtGui.QKeyEvent(press, key.Key_Down, mods)
    up = qt.QtGui.QKeyEvent(press, key.Key_Up, mods)
    other = qt.QtGui.QKeyEvent(press, key.Key_Left, mods)
    for button in tab.bar_buttons:
        assert tab.eventFilter(button, down) is True
        assert tab.eventFilter(button, up) is True
        assert tab.eventFilter(button, other) is False
    assert len(tab.bar_buttons) == 4
    assert tab.eventFilter(tab.table, down) is False
    window.close()


def test_the_revoke_confirmation_answers_the_operator(qt, monkeypatch) -> None:
    """The revoke's own gate (#966): the ask over the
    presenter's question — No keeps the row, Yes retires it.
    The ask's No default is the shared question's own rule
    (#1014), pinned beside the seam that builds it."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    model = next(m for m in tab.secret_models if m.id == 1)
    monkeypatch.setattr(cells, "revoke_question", lambda model: "the question")
    answers = iter([False, True])
    monkeypatch.setattr(secrets_mod, "confirm", lambda *args: next(answers))
    assert tab.confirm_revoke(model) is False
    assert tab.confirm_revoke(model) is True
    window.close()


def test_a_press_below_the_rows_opens_no_menu(qt, monkeypatch) -> None:
    """A right-click below the rows (#966): rowAt reads no row,
    the guard opens nothing."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    tab.menu_requested(qt.QtCore.QPoint(0, 10000))
    assert bridge.calls == []
    window.close()


def test_a_cancelled_renew_picker_sends_nothing(qt, monkeypatch) -> None:
    """A cancelled renew picker (#966): no flight, the gate left
    open — and a pick that answers a choice posts it."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    model = next(m for m in tab.secret_models if m.id == 1)
    bridge.calls.clear()
    monkeypatch.setattr(tab, "pick_ttl", lambda model: None)
    tab.renew_row(model)
    assert bridge.calls == []
    assert not tab.action_pending
    monkeypatch.setattr(tab, "pick_ttl", lambda model: "7d")
    tab.renew_row(model)
    assert bridge.calls == [
        (secrets_mod.RENEW_KEY, "renew_secret", (1, 604800))
    ]
    window.close()


def test_the_renew_picker_posts_a_made_choice(qt, monkeypatch) -> None:
    """The picker's made choice (#966): an ok pick answers
    itself, the choice the flight carries."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    model = next(m for m in tab.secret_models if m.id == 1)

    def fake_pick(parent, title, label, choices, current):
        return "30d"

    monkeypatch.setattr(secrets_mod, "pick_item", fake_pick)
    bridge.calls.clear()
    assert tab.pick_ttl(model) == "30d"
    tab.renew_row(model)
    assert bridge.calls == [
        (secrets_mod.RENEW_KEY, "renew_secret", (1, 2592000))
    ]
    window.close()


def test_the_tick_skips_a_half_filled_row(qt, monkeypatch) -> None:
    """The tick's half-filled guard (#966): a row the table
    counts but holds no cells for — a fill the repaint raced —
    answers nothing, and the filled rows still repaint."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    row_of_2 = row_of_id(tab, 2)
    deadline = (NOW + timedelta(hours=2)).timestamp()
    tab.table.setRowCount(tab.table.rowCount() + 1)
    pin_clock(monkeypatch, NOW + timedelta(hours=3))
    tab.on_tick()
    assert tab.table.item(row_of_2, cells.EXPIRES_COLUMN).text() == (
        f"expired · {clock(deadline)}"
    )
    window.close()


def test_a_rebuild_with_no_hold_keeps_the_rows(qt, monkeypatch) -> None:
    """A rebuild with nothing held (#966): the restore answers
    nothing — the rows stand, the first row keeps its hold from
    the group's first fill only."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    tab.table.clearSelection()
    tab.table.selectionModel().clearCurrentIndex()
    tab.refresh()
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())
    assert tab.table.rowCount() == 2
    assert tab.table.selectedItems() == []
    window.close()


def test_the_revoke_question_names_the_row(qt, monkeypatch) -> None:
    """The revoke's question (#966, #1165): the row's coverage in
    the mint form's own words and its name beside what a yes
    does."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    model = next(m for m in tab.secret_models if m.id == 2)
    assert cells.revoke_question(model) == (
        "revoke ws1,ws2/deploy_key? the row retires everywhere at once"
    )
    window.close()


def test_the_mint_dialog_refuses_local_junk(qt) -> None:
    """The dialog's own submit (#966): a local refusal lands on
    the note line and posts nothing — the checks the plain body
    builder owns, driven through the form itself."""
    bridge = StubBridge()
    dialog = mint_mod.MintDialog(bridge)
    dialog.submit()
    assert dialog.note.text() == "a name is required"
    assert bridge.calls == []  # construction alone asks nothing
    dialog.name.setText("github_api")
    dialog.dests.setText("api.github.com")
    dialog.submit()
    assert dialog.note.text() == "a value is required"
    assert bridge.calls == []


def test_the_mint_dialog_cancels_its_own_flight(qt) -> None:
    """The dialog's close (#966): a dialog closed mid-flight
    cancels its own call — the late answer reaches no one — and
    the value field clears with the form."""
    cancelled: list[bool] = []

    class Flight:
        def done(self) -> bool:
            return False

        def cancel(self) -> None:
            cancelled.append(True)

    class FlightBridge(StubBridge):
        def call(self, key, method, *args):
            self.calls.append((key, method, args))
            return Flight()

    bridge = FlightBridge()
    dialog = mint_mod.MintDialog(bridge)
    dialog.name.setText("github_api")
    dialog.dests.setText("api.github.com")
    dialog.value.setText("x")
    dialog.submit()
    assert len(bridge.calls) == 1
    dialog.done(0)
    assert cancelled == [True]
    assert dialog.value.text() == ""


def test_the_mint_dialog_seeds_once_and_ignores_strangers(qt) -> None:
    """The seed's once guard and the stranger keys (#966): a
    second show seeds nothing, and an answer for a key the
    dialog never took changes nothing."""
    bridge = StubBridge()
    dialog = mint_mod.MintDialog(bridge)
    dialog.show()
    dialog.showEvent(qt.QtGui.QShowEvent())
    assert bridge.calls == [(mint_mod.WORKSPACES_KEY, "workspaces", ())]
    standing = dialog.note.text()
    dialog.on_succeeded("someone-else", {})
    dialog.on_failed("someone-else", RestFailure("no", reach=False))
    assert dialog.note.text() == standing


def test_a_second_renew_while_a_flight_is_out_sends_nothing(
    qt, monkeypatch
) -> None:
    """The renew's own gate arm (#966): while a renew flight is
    out, the next renew sends nothing — the revoke's gate beside
    it."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    model = next(m for m in tab.secret_models if m.id == 1)
    monkeypatch.setattr(tab, "pick_ttl", lambda model: "1h")
    bridge.calls.clear()
    tab.renew_row(model)
    tab.renew_row(model)
    assert len(bridge.calls) == 1


def test_a_cancelled_mint_dialog_decides_nothing(qt, monkeypatch) -> None:
    """A cancelled mint dialog (#966): no refresh, no flash —
    the cancel decides nothing."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    monkeypatch.setattr(
        secrets_mod,
        "MintDialog",
        lambda bridge, parent=None: SimpleNamespace(
            reply=None, exec=lambda: 0
        ),
    )
    bridge.calls.clear()
    tab.open_mint()
    assert bridge.calls == []
    assert tab.status.text() == ""


def test_a_dialog_that_accepts_without_a_reply_decides_nothing(
    qt, monkeypatch
) -> None:
    """A mint dialog that accepted without a reply (#966): no
    refresh, no flash — the guard holds the body behind the
    reply."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    monkeypatch.setattr(
        secrets_mod,
        "MintDialog",
        lambda bridge, parent=None: SimpleNamespace(
            reply=None, exec=lambda: 1
        ),
    )
    bridge.calls.clear()
    tab.open_mint()
    assert bridge.calls == []
    assert tab.status.text() == ""


def test_a_press_on_a_row_pops_the_menu(qt, monkeypatch) -> None:
    """A right-click on a row (#966): the menu the row builds
    pops at the press's global place."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    popped: list = []
    monkeypatch.setattr(
        tab, "row_menu", lambda row: SimpleNamespace(popup=popped.append)
    )
    tab.menu_requested(qt.QtCore.QPoint(30, 40))
    assert len(popped) == 1


def test_an_actions_refresh_is_never_dropped(qt, monkeypatch) -> None:
    """The gate carries an action's refresh (#966, review round
    one): a page flight already out when the action lands does
    not swallow the re-read — the stale answer (a read issued
    before the action) lands once, then the carried flight
    replaces it with the fresh rows."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    model = next(m for m in tab.secret_models if m.id == 1)
    monkeypatch.setattr(tab, "confirm_revoke", lambda model: True)
    tab.refresh()  # the stale read goes out
    bridge.calls.clear()
    tab.revoke_row(model)
    assert bridge.calls == [(secrets_mod.REVOKE_KEY, "revoke_secret", (1,))]
    tab.on_succeeded(secrets_mod.REVOKE_KEY, {"revoked": 1})
    assert tab.refresh_due  # the gate carried the ask
    # The stale page answer lands — the revoked row still shows.
    tab.on_succeeded(
        secrets_mod.PAGE_KEY, page_answer(secrets=[placeholder()])
    )
    assert {m.id for m in tab.secret_models} == {1}
    assert not tab.refresh_due  # the carried flight flew
    assert bridge.calls[-1] == (secrets_mod.PAGE_KEY, "secrets_page", ())
    # Its landing shows the fresh rows.
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer(secrets=[]))
    assert tab.secret_models == []
    window.close()


def test_a_queued_mint_answer_after_the_close_reaches_no_one(qt) -> None:
    """The close race (#966, review round one): an answer already
    queued when the dialog closes is ignored — the closed dialog
    accepts nothing, keeps no reply, and the value field stays
    cleared."""
    bridge = StubBridge()
    dialog = mint_mod.MintDialog(bridge)
    dialog.name.setText("github_api")
    dialog.dests.setText("api.github.com")
    dialog.value.setText("x")
    dialog.submit()
    dialog.done(0)
    dialog.on_succeeded(
        mint_mod.MINT_KEY, dict(placeholder(id=9), sentinel=WIDE)
    )
    dialog.on_failed(mint_mod.MINT_KEY, RestFailure("late", reach=False))
    assert dialog.reply is None
    assert dialog.value.text() == ""


def test_the_listing_keeps_the_daemons_order_until_a_click(
    qt, monkeypatch
) -> None:
    """No standing sort (#966, review round one): the listing
    renders the daemon's own order — the insertion order the
    presenter carries — and a header click orders it on
    request."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    assert [
        tab.table.item(row, 0).data(cells.ROW_KEY_ROLE)
        for row in range(tab.table.rowCount())
    ] == [1, 2]
    tab.table.sortByColumn(
        cells.EXPIRES_COLUMN,
        qt.QtCore.Qt.SortOrder.DescendingOrder,
    )
    assert [
        tab.table.item(row, 0).data(cells.ROW_KEY_ROLE)
        for row in range(tab.table.rowCount())
    ] == [1, 2]  # unbounded last on the descending countdown
    window.close()


def test_the_listing_edges_hand_the_page_order(qt, monkeypatch) -> None:
    """The listing's Left/Right edges (#966, #997, #1147, #1165):
    Right on the last column hands the keyboard down to the
    audit group — the page's reading order, measured where the
    focus actually went — Left on the first hands it back up the
    page to the bar's last button (Revoke, the end of the reading
    order: Mint, Unlock, Renew before it), and the interior
    columns still walk cells."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    key = qt.QtCore.Qt.Key
    press = qt.QtCore.QEvent.Type.KeyPress
    mods = qt.QtCore.Qt.KeyboardModifier.NoModifier

    def pressed(table, key_event):
        table.setFocus()
        qt.app.processEvents()
        table.keyPressEvent(key_event)
        qt.app.processEvents()
        return qt.app.focusWidget()

    table = tab.table
    table.setCurrentCell(0, len(cells.LIST_COLUMNS) - 1)
    assert (
        pressed(table, qt.QtGui.QKeyEvent(press, key.Key_Right, mods))
        is tab.audit_table
    )
    table.setCurrentCell(0, 0)
    assert (
        pressed(table, qt.QtGui.QKeyEvent(press, key.Key_Left, mods))
        is tab.revoke_button
    )
    # An interior column's Right still walks the cells — the
    # base table's own move, handed back to Qt.
    table.setCurrentCell(0, 1)
    table.setFocus()
    table.keyPressEvent(qt.QtGui.QKeyEvent(press, key.Key_Right, mods))
    assert table.currentColumn() == 2
    window.close()


def test_the_mint_picker_edges_hand_the_walk_back(qt) -> None:
    """The mint picker's edge bridges (#966, review round one):
    Up from the first option and Down from the last leave the
    list for the form — the interior options still walk."""
    bridge = StubBridge()
    dialog = mint_mod.MintDialog(bridge)
    dialog.on_succeeded(
        mint_mod.WORKSPACES_KEY,
        [{"id": "ws1", "name": "web"}, {"id": "ws2"}],
    )
    picker = dialog.workspaces
    key = qt.QtCore.Qt.Key
    press = qt.QtCore.QEvent.Type.KeyPress
    mods = qt.QtCore.Qt.KeyboardModifier.NoModifier
    picker.setCurrentRow(0)
    assert (
        picker.keyPressEvent(qt.QtGui.QKeyEvent(press, key.Key_Up, mods))
        is None
    )
    picker.setCurrentRow(1)
    assert (
        picker.keyPressEvent(qt.QtGui.QKeyEvent(press, key.Key_Down, mods))
        is None
    )
    picker.setCurrentRow(0)
    picker.keyPressEvent(qt.QtGui.QKeyEvent(press, key.Key_Down, mods))
    assert picker.currentRow() == 1


def test_a_hidden_tab_stops_its_tick(qt, monkeypatch) -> None:
    """The tick's lifetime (#966, review round one): a hidden tab
    repaints nothing — the timer stops with the hide and starts
    again with the show."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    assert tab.tick_timer.isActive()
    tab.hideEvent(qt.QtGui.QHideEvent())
    assert not tab.tick_timer.isActive()
    tab.showEvent(qt.QtGui.QShowEvent())
    assert tab.tick_timer.isActive()
    window.close()


def test_a_failed_page_flight_releases_the_carried_ask(
    qt, monkeypatch
) -> None:
    """The carried ask dies with its flight (#966, review round
    two): a page flight that fails clears the carry — a later
    manual retry lands once, with no refresh nobody asked for
    firing after it."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    tab.refresh_due = True
    tab.on_failed(secrets_mod.PAGE_KEY, RestFailure("outage", reach=True))
    assert not tab.refresh_due
    bridge.calls.clear()
    tab.refresh()
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())
    assert bridge.calls == [(secrets_mod.PAGE_KEY, "secrets_page", ())]
    window.close()


def test_the_rows_carry_their_kinds_under_the_tick(qt, monkeypatch) -> None:
    """The listing's tints (#1160): the open row's state reads ok
    and the locked row's warn; the locked row's expiry cell turns
    warn under the renew floor as the tick counts down, and the
    unbounded row's stays in the chrome's own text."""
    from msks.client.gui.tints import SEMANTIC_ROLE

    tab, _window, _bridge = make_tab(qt, monkeypatch)
    state, expires = cells.STATE_COLUMN, cells.EXPIRES_COLUMN
    assert tab.table.item(row_of_id(tab, 1), state).data(SEMANTIC_ROLE) == "ok"
    assert (
        tab.table.item(row_of_id(tab, 2), state).data(SEMANTIC_ROLE) == "warn"
    )
    assert (
        tab.table.item(row_of_id(tab, 1), expires).data(SEMANTIC_ROLE) is None
    )
    assert (
        tab.table.item(row_of_id(tab, 2), expires).data(SEMANTIC_ROLE) is None
    )
    pin_clock(monkeypatch, NOW + timedelta(hours=1, minutes=50))
    tab.on_tick()
    assert (
        tab.table.item(row_of_id(tab, 2), expires).data(SEMANTIC_ROLE)
        == "warn"
    )
    assert (
        tab.table.item(row_of_id(tab, 1), expires).data(SEMANTIC_ROLE) is None
    )
    # A half-filled row tints nothing: the walk skips its cells.
    model = tab.secret_models[0]
    tab.table.setRowCount(0)
    tab.tint_row(0, model)


def test_a_fetch_line_wears_the_chromes_own_text(qt, monkeypatch) -> None:
    """The status line's tint (#1160): a refusal's error tint does
    not survive into the next refresh's fetch line."""
    tab, _window, _bridge = make_tab(qt, monkeypatch)
    tab.refuse("nope", reach=False)
    assert tab.status.kind == "error"
    tab.refresh()
    assert tab.status.text().startswith("fetching")
    assert tab.status.kind is None


def test_the_coverage_header_carries_the_mint_forms_words(
    qt, monkeypatch
) -> None:
    """The COVERAGE header's tooltip (#1165): the cell's two
    spellings in the mint form's own words on the column's own
    header — the daemon-wide row reads ``daemon-wide`` in its
    cell, a scoped one ``scoped:`` and its ids — so a hover on
    the column reads the words without the docs. A table with no
    header labels yet answers nothing: the tip's own guard."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    header = tab.table.horizontalHeaderItem(cells.COVERAGE_COLUMN)
    assert header.text() == "COVERAGE"
    assert header.toolTip() == cells.COVERAGE_TIP
    assert secretrows_mod.COVERAGE_WIDE in cells.COVERAGE_TIP
    assert secretrows_mod.COVERAGE_SCOPED in cells.COVERAGE_TIP
    assert rows_texts(tab.table)[0][cells.COVERAGE_COLUMN] == "daemon-wide"
    assert rows_texts(tab.table)[1][cells.COVERAGE_COLUMN] == "scoped: ws1,ws2"
    bare = qt.QtWidgets.QTableWidget(0, len(cells.LIST_COLUMNS))
    cells.coverage_tip(bare)
    assert bare.horizontalHeaderItem(cells.COVERAGE_COLUMN) is None
    window.close()


def test_renew_and_revoke_follow_the_held_row(qt, monkeypatch) -> None:
    """The bar's row buttons (#1165): dark on a page that holds
    no rows, lit once the first fill holds its first row, dark
    again when the rebuild drops the held row — through the
    selection model's current-row signal alone, the fill itself
    calling nothing — the menu's entries reading the same state,
    and lit at the next pick. A flight out darkens both until its
    landing, the one-flight gate seen on the bar."""
    pin_clock(monkeypatch, NOW)
    bridge = StubBridge()
    tab = secrets_mod.SecretsTab(bridge)
    window = qt.QtWidgets.QMainWindow()
    window.setCentralWidget(tab)
    window.resize(1600, 1000)
    window.show()
    assert not tab.renew_button.isEnabled()
    assert not tab.revoke_button.isEnabled()
    tab.on_succeeded(secrets_mod.PAGE_KEY, page_answer())
    assert tab.renew_button.isEnabled()  # the first fill holds row 0
    assert tab.revoke_button.isEnabled()
    # The held row vanishes under the rebuild: nothing is held
    # and both darken, the menu with them.
    tab.table.selectRow(row_of_id(tab, 2))
    assert tab.revoke_button.isEnabled()
    tab.on_succeeded(
        secrets_mod.PAGE_KEY, page_answer(secrets=[placeholder()])
    )
    assert not tab.renew_button.isEnabled()
    assert not tab.revoke_button.isEnabled()
    menu = tab.row_menu(row_of_id(tab, 1))
    assert menu is not None  # the row stands
    assert [action.isEnabled() for action in menu.actions()] == [False, False]
    # A pick lights them; the flight darkens both until it lands.
    tab.table.selectRow(0)
    assert tab.renew_button.isEnabled()
    monkeypatch.setattr(tab, "pick_ttl", lambda model: "1h")
    bridge.calls.clear()
    tab.renew_button.click()
    assert bridge.calls == [(secrets_mod.RENEW_KEY, "renew_secret", (1, 3600))]
    assert not tab.renew_button.isEnabled()
    assert not tab.revoke_button.isEnabled()
    menu = tab.row_menu(0)
    assert menu is not None  # the row stands
    assert [action.isEnabled() for action in menu.actions()] == [False, False]
    tab.on_failed(secrets_mod.RENEW_KEY, RestFailure("refused", reach=False))
    assert tab.renew_button.isEnabled()
    assert tab.revoke_button.isEnabled()
    window.close()


def test_the_row_buttons_run_the_held_rows_flight(qt, monkeypatch) -> None:
    """The Revoke and Renew buttons (#1165): with a row held, the
    press runs the held row's action — the menu items' own
    flights, the revoke behind its confirmation — and with
    nothing held the slots themselves send nothing, whatever lit
    the button."""
    tab, window, bridge = make_tab(qt, monkeypatch)
    bridge.calls.clear()
    monkeypatch.setattr(tab, "confirm_revoke", lambda model: True)
    tab.table.selectRow(row_of_id(tab, 2))
    tab.revoke_button.click()
    assert bridge.calls == [(secrets_mod.REVOKE_KEY, "revoke_secret", (2,))]
    tab.on_failed(secrets_mod.REVOKE_KEY, RestFailure("refused", reach=False))
    monkeypatch.setattr(tab, "pick_ttl", lambda model: "1h")
    tab.renew_button.click()
    assert bridge.calls[-1] == (
        secrets_mod.RENEW_KEY,
        "renew_secret",
        (2, 3600),
    )
    tab.on_failed(secrets_mod.RENEW_KEY, RestFailure("refused", reach=False))
    tab.table.clearSelection()
    tab.table.selectionModel().clearCurrentIndex()
    assert not tab.revoke_button.isEnabled()
    assert not tab.renew_button.isEnabled()
    calls = list(bridge.calls)
    tab.revoke_button.click()  # a dark button's click
    tab.renew_button.click()
    tab.revoke_selected()  # and the slots' own guards
    tab.renew_selected()
    assert bridge.calls == calls
    window.close()


def test_a_press_on_a_row_takes_the_hold_and_lights_the_menu(
    qt, monkeypatch
) -> None:
    """The right-click's own hold (#1165, the Mounts tab's rule
    #1098): the clicked row takes the selection before its menu
    is built, so the entries — which read the bar's state — are
    lit for a valid row even from an empty hold, where a menu
    built off the bar's dark state alone would refuse it."""
    tab, window, _bridge = make_tab(qt, monkeypatch)
    tab.table.clearSelection()
    tab.table.selectionModel().clearCurrentIndex()
    assert not tab.renew_button.isEnabled()
    built = []
    real = tab.row_menu

    def spy(row):
        menu = real(row)
        built.append(menu)
        return menu

    monkeypatch.setattr(tab, "row_menu", spy)
    row = row_of_id(tab, 2)
    pos = tab.table.visualRect(tab.table.model().index(row, 1)).center()
    tab.menu_requested(pos)
    qt.app.processEvents()
    assert tab.table.currentRow() == row
    assert tab.renew_button.isEnabled()
    assert tab.revoke_button.isEnabled()
    assert [action.isEnabled() for action in built[0].actions()] == [
        True,
        True,
    ]
    built[0].hide()
    # A press below the rows opens nothing.
    tab.menu_requested(qt.QtCore.QPoint(0, tab.table.viewport().height() - 1))
    assert len(built) == 1
    # A row the table counts but holds no cells for opens nothing
    # either: the menu's own None.
    tab.table.setRowCount(tab.table.rowCount() + 1)
    empty = tab.table.rowCount() - 1
    pos = tab.table.visualRect(tab.table.model().index(empty, 1)).center()
    tab.menu_requested(pos)
    assert built[1:] == [None]
    window.close()


def test_the_expires_cell_carries_the_deadline_clock_and_its_tooltip(
    qt, monkeypatch
) -> None:
    """The EXPIRES cell's stamp (#1165): a bounded row reads its
    countdown then the deadline's clock in the operator's own
    zone — ``2h · 14:20`` for a deadline at 14:20 — with the full
    local date and time as the cell's tooltip; the tick repaints
    the countdown half alone; an unbounded row keeps ``never``
    and carries no tooltip."""
    deadline = datetime(2030, 1, 2, 14, 20).astimezone()
    tab, window, _bridge = make_tab(qt, monkeypatch)
    pin_clock(monkeypatch, deadline - timedelta(hours=2))
    tab.on_succeeded(
        secrets_mod.PAGE_KEY,
        page_answer(
            secrets=[
                placeholder(expires_at=deadline.isoformat()),
                placeholder(id=2, name="deploy_key"),
            ]
        ),
    )
    cell = tab.table.item(row_of_id(tab, 1), cells.EXPIRES_COLUMN)
    assert cell.text() == "2h · 14:20"
    assert cell.toolTip() == "2030-01-02 14:20"
    never = tab.table.item(row_of_id(tab, 2), cells.EXPIRES_COLUMN)
    assert never.text() == "never"
    assert never.toolTip() == ""
    pin_clock(monkeypatch, deadline - timedelta(minutes=30))
    tab.on_tick()
    assert cell.text() == "30m · 14:20"
    assert cell.toolTip() == "2030-01-02 14:20"
    window.close()
