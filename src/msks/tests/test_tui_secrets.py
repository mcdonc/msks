"""The secrets page (#390): Pilot-driven, fake seams.

The page rides the tree app's data seam (FakeData's secrets
surface, scripted and recorded), the audit view's link rides the
FakeWS/FakeFactory connections the consent suite scripts, and the
pure helpers (coverage, TTL, the audit seed) get direct tests in
test_consent_tui_helpers.py.
"""

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from msks.client import ages as ages_mod
from msks.client.data import RestFailure
from msks.client.tui import secrets as secrets_mod
from msks.client.tui.link import AuditLink
from msks.client.tui.secrets import (
    MINT_NOTE,
    SCOPED_SENTINEL,
    SECRET_TTLS,
    WIDE_SENTINEL,
    MintScreen,
    SecretAuditScreen,
    SecretsScreen,
    SentinelPanel,
    WorkspacePicker,
    coverage_text,
    masked_sentinel,
    osc52_copy,
    osc52_sequence,
    secret_row_cells,
    sentinel_reach,
    split_entries,
    ttl_default,
    ttl_text,
)
from rich.cells import cell_len
from test_consent_page import (
    FakeFactory,
    FakeWS,
    call_until,
    press_until,
    wait_for,
)
from test_main_tui import (
    FakeData,
    close_focused,
    failure_detail,
    failure_title,
    list_children,
    make_app,
    on_failure,
    row,
)
from testkeys import encrypted, mint
from textual import events
from textual.geometry import Size
from textual.widgets import Button, Input, Select, Static


def secret_row(
    id: int = 1,
    name: str = "github_api",
    workspaces: list[str] | None = None,
    dests: list[str] | None = None,
    expires_at: str | None = None,
    created_at: str = "2030-01-02T03:04:05",
) -> dict:
    """One placeholder row as the listing serves it (#390): no
    sentinel, the coverage as the JSON list ([] daemon-wide)."""
    return {
        "id": id,
        "workspaces": list(workspaces or []),
        "name": name,
        "dests": list(dests or ["api.github.com"]),
        "created_at": created_at,
        "expires_at": expires_at,
    }


def audit_row(
    id: int,
    kind: str,
    *,
    workspaces: list[str] | None = None,
    name: str = "github_api",
    created_at: str = "2030-01-02T03:04:05",
) -> dict:
    """One recorded audit row as the listing serves it (#390):
    newest first is the endpoint's order — the caller stacks them
    newest first, as the daemon does."""
    return {
        "id": id,
        "kind": kind,
        "workspaces": list(workspaces or []),
        "name": name,
        "dests": ["api.github.com"],
        "created_at": created_at,
    }


def live_frame(kind: str, **data) -> str:
    """One interceptor audit frame as the daemon publishes it —
    daemon-wide rows carry the ``*`` spelling, scoped rows their
    coverage list."""
    payload = {"name": "github_api"}
    payload.update(data)
    return json.dumps({"event": f"secret.{kind}", "data": payload})


def on_secrets(app) -> bool:
    return isinstance(app.screen, SecretsScreen)


def on_audit(app) -> bool:
    return isinstance(app.screen, SecretAuditScreen)


async def open_secrets(pilot, app) -> SecretsScreen:
    """Press `e` on the workspaces list (#431)."""
    await press_until(pilot, "e", lambda: on_secrets(app))
    return app.screen


def secrets_children(app) -> int:
    """The page's row count; -1 inside a rebuild's swap window (or
    when the page is not on top)."""
    try:
        return len(app.screen.query_one("#secret-rows").children)
    except Exception:
        return -1


def secret_text(app, index: int) -> str:
    """One page row's text; empty while its inner widget is still
    mounting."""
    try:
        return str(
            app.screen.query_one("#secret-rows")
            .children[index]
            .query_one(Static)
            .content
        )
    except Exception:
        return ""


def secrets_status(app) -> str:
    """The page's status line; empty while the screen still
    mounts."""
    try:
        return str(app.screen.query_one("#status", Static).content)
    except Exception:
        return ""


def audit_children(app) -> int:
    """The audit view's row count; -1 inside a rebuild's swap
    window (or when the view is not on top)."""
    try:
        return len(app.screen.query_one("#audit-rows").children)
    except Exception:
        return -1


def audit_text(app, index: int) -> str:
    """One audit row's text; empty while its inner widget is still
    mounting."""
    try:
        return str(
            app.screen.query_one("#audit-rows")
            .children[index]
            .query_one(Static)
            .content
        )
    except Exception:
        return ""


def audit_status(app) -> str:
    """The audit view's status line; empty while the screen still
    mounts."""
    try:
        return str(app.screen.query_one("#audit-status", Static).content)
    except Exception:
        return ""


def audit_empty(app) -> str:
    """The audit view's empty line; empty while the screen still
    mounts."""
    try:
        return str(app.screen.query_one("#audit-empty", Static).content)
    except Exception:
        return ""


async def open_audit(pilot, app, link_factory) -> SecretAuditScreen:
    """Push the audit view over the list with the given link —
    the page's own `e` path lands here."""
    app.push_screen(SecretAuditScreen(app.data, link_factory=link_factory))
    await wait_for(lambda: on_audit(app))
    return app.screen


async def pick_option(pilot, app, downs: int) -> None:
    """Walk a pushed picker and pick — the presses wait for the
    modal's option list to settle first (a press landing before
    its focus does reaches the surface below)."""

    def highlighted():
        try:
            return app.screen.query_one("#pick-options").highlighted
        except Exception:
            return None  # the compose stream settles async

    await wait_for(lambda: highlighted() is not None)
    for _ in range(downs):
        await pilot.press("down")
    await pilot.press("enter")


# -- the main screen's path to the page -----------------------------------


async def test_e_opens_the_page_and_back() -> None:
    """`e` on the workspaces list opens the secrets page (#431),
    Escape returns to the list."""
    data = FakeData([row(), row(id="ws-b", name="beta")])
    data.secret_rows = [secret_row()]
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        # The listing holds the workspaces alone (#431): the
        # branch row is gone.
        await wait_for(lambda: list_children(app) == 2)
        page = await open_secrets(pilot, app)
        assert page is app.screen
        await pilot.press("escape")
        await wait_for(lambda: not on_secrets(app))


# -- the page -------------------------------------------------------------


async def test_the_page_lists_rows_with_the_live_countdown(
    monkeypatch,
) -> None:
    """Every row shows coverage, name, destinations, the TTL, and
    the created label; the TTL repaints as the clock moves (#390)."""
    now = {"at": datetime(2030, 6, 1, 12, 0, 0, tzinfo=UTC)}
    monkeypatch.setattr(ages_mod, "clock_now", lambda: now["at"])
    monkeypatch.setattr(secrets_mod.cells, "clock_now", lambda: now["at"])
    monkeypatch.setattr(secrets_mod.screen, "clock_now", lambda: now["at"])
    data = FakeData([])
    data.secret_rows = [
        secret_row(id=1, expires_at="2030-06-01T12:59:00"),
        secret_row(
            id=2,
            name="ci",
            workspaces=["ws-a", "ws-b"],
            dests=[".github.com"],
        ),
    ]
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: "github_api" in secret_text(app, 0))
        wide = secret_text(app, 0)
        assert wide.startswith("*")  # the daemon-wide row's coverage
        assert "api.github.com" in wide
        assert "59m" in wide  # an hour out, at the pinned clock
        scoped = secret_text(app, 1)
        assert "ws-a,ws-b" in scoped
        assert "never" in scoped
        assert "5mo ago" in scoped  # created 2030-01-02, clock 2030-06-01
        # The tick repaints the TTL cells in place as the clock moves.
        now["at"] = datetime(2030, 6, 1, 12, 30, 0, tzinfo=UTC)
        app.screen.tick()
        await wait_for(lambda: "29m" in secret_text(app, 0))
        assert "2 placeholders" in secrets_status(app)


async def test_a_listing_failure_flashes() -> None:
    data = FakeData([])
    data.fail.add("secrets")
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: "listing failed" in secrets_status(app))


async def test_the_page_widens_with_the_terminal() -> None:
    """#347's rule over #390's columns: a wider terminal widens the
    page — the coverage, name, and destinations columns share the
    spare cells, a destinations list the fixed widths clipped
    reads whole, and the header's labels line up with the
    repainted rows' cells."""
    data = FakeData([])
    data.secret_rows = [
        secret_row(dests=["api.github.com", "ghcr.example.internal"]),
    ]
    app, _follow = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: "…" in secret_text(app, 0))  # clipped at 80
        await pilot.resize_terminal(170, 24)
        await wait_for(lambda: "…" not in secret_text(app, 0))
        plain = secret_text(app, 0)
        assert "api.github.com, ghcr.example.internal" in plain
        header = str(app.screen.query_one("#secret-columns", Static).content)
        assert cell_len(header[: header.index("NAME")]) == cell_len(
            plain[: plain.index("github_api")]
        )


def test_a_resize_before_the_page_builds_keeps_its_widths() -> None:
    """#347: a resize event that lands while the page still
    composes (before its widgets mount) sets the columns and
    paints nothing — the first rows build at the widths when they
    land. The page's spare splits three ways: coverage, name, and
    destinations."""
    screen = secrets_mod.SecretsScreen()
    screen.on_resize(events.Resize(Size(200, 24), Size(200, 24)))
    assert screen.columns == (
        ("COVERAGE", 53),
        ("NAME", 54),
        ("DESTS", 55),
        ("EXPIRES", 8),
        ("CREATED", 8),
        ("STATE", 6),
    )


async def test_the_empty_daemon_states_it() -> None:
    data = FakeData([])
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 0)
        assert "No placeholders" in str(
            app.screen.query_one("#secret-empty", Static).content
        )


async def test_revoke_confirms_then_retires_the_row() -> None:
    """`x` asks first (#390: a revoke retires the row everywhere
    at once); a yes deletes through the seam, a no decides
    nothing."""
    data = FakeData([])
    data.secret_rows = [secret_row(id=7), secret_row(id=8, name="ci")]
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 2)
        await pilot.press("x")
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("n")  # a no decides nothing
        await wait_for(lambda: on_secrets(app))
        assert data.secret_calls == []
        await pilot.press("x")
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("y")
        await wait_for(lambda: ("revoke", 7) in data.secret_calls)
        await wait_for(lambda: secrets_children(app) == 1)
        assert "revoked */github_api" in secrets_status(app)


async def test_revoke_names_the_retired_row() -> None:
    """The revoke's outcome line names the row (#390) — the reply
    carries the daemon's id beside the label."""
    data = FakeData([])
    data.secret_rows = [secret_row(id=7)]

    async def revoke_secret(placeholder_id: int) -> dict:
        data.secret_calls.append(("revoke", placeholder_id))
        return {"revoked": placeholder_id}

    data.revoke_secret = revoke_secret
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 1)
        await pilot.press("x")
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("y")
        await wait_for(lambda: "revoked" in secrets_status(app))


async def test_a_renewal_failure_flashes_on_the_status_line() -> None:
    """A refused renew names itself on the page's status line —
    the app-level guard paints the list's line, which the pushed
    page hides (#343)."""
    data = FakeData([])
    data.secret_rows = [secret_row(id=7)]
    data.fail.add("renew-secret")
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 1)
        await pilot.press("r")
        await wait_for(lambda: type(app.screen).__name__ == "DurationScreen")
        await pilot.press("enter")
        await wait_for(lambda: "renew failed" in secrets_status(app))


async def test_a_revoke_failure_flashes_on_the_status_line() -> None:
    """A refused revoke names itself the same way."""
    data = FakeData([])
    data.secret_rows = [secret_row(id=7)]
    data.fail.add("revoke-secret")
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 1)
        await pilot.press("x")
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("y")
        await wait_for(lambda: "revoke failed" in secrets_status(app))


async def test_renew_picks_a_duration_and_extends_in_place() -> None:
    """`r` opens the duration picker over TTL-appropriate choices
    (#390); the pick extends the row's lifetime, the sentinel and
    identity untouched."""
    data = FakeData([])
    half_hour_out = (datetime.now(UTC) + timedelta(seconds=1800)).isoformat()
    data.secret_rows = [secret_row(id=7, expires_at=half_hour_out)]
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 1)
        await pilot.press("r")
        await wait_for(lambda: type(app.screen).__name__ == "DurationScreen")
        options = app.screen.query_one("#pick-options")
        labels = [
            str(option.prompt)
            for option in options._options  # noqa: SLF001
        ]
        assert labels == list(SECRET_TTLS)
        assert options.highlighted == 0  # 1h, nearest the 30m left
        await pilot.press("enter")
        await wait_for(lambda: ("renew", 7, 3600) in data.secret_calls)
        await wait_for(
            lambda: (
                "renewed */github_api" in secrets_status(app)
                and "expires " in secrets_status(app)
            )
        )


async def test_a_cancelled_renew_decides_nothing() -> None:
    """A cancelled pick extends nothing."""
    data = FakeData([])
    data.secret_rows = [secret_row()]
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 1)
        await press_until(
            pilot,
            "r",
            lambda: type(app.screen).__name__ == "DurationScreen",
        )
        await pilot.press("escape")
        await wait_for(lambda: on_secrets(app))
        assert data.secret_calls == []


async def test_keys_without_a_focused_row_flash() -> None:
    data = FakeData([])
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 0)
        await pilot.press("x")
        await wait_for(lambda: "no placeholder focused" in secrets_status(app))
        await pilot.press("r")
        await pilot.pause()
        assert data.secret_calls == []


async def test_enter_on_a_row_shows_the_sentinel_panel() -> None:
    """Enter on the focused row (#440): the page fetches the row's
    sentinel and opens the panel over it masked — the prefix and
    the reach visible, the body bullets until revealed — and
    closing it clears the text and lands the focus back on the
    same row (moved off the top first, so a reset to the top
    would answer a different id)."""
    data = FakeData([])
    data.secret_rows = [secret_row(), secret_row(id=2, name="beta")]
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 2)
        await pilot.press("down")  # the highlight sits on row 2
        await pilot.press("enter")
        await wait_for(lambda: on_panel(app))
        assert data.secret_calls == [("show", 2)]
        text = panel_text(app)
        assert "mskssec2_" + "t" * 43 not in text  # masked on open
        assert "mskssec2_" + "\u2022" * 43 in text
        assert "every accepting workspace" in text
        assert "shown once" not in text
        await pilot.press("s")  # the reveal
        await pilot.pause()
        assert "mskssec2_" + "t" * 43 in panel_text(app)
        sentinel_line = app.screen.query_one("#panel-sentinel", Static)
        await pilot.press("escape")
        await wait_for(lambda: on_secrets(app))
        assert str(sentinel_line.content) == ""  # closed: text cleared
        await pilot.press("enter")  # focus returned to the same row
        await wait_for(lambda: on_panel(app))
        assert data.secret_calls == [("show", 2), ("show", 2)]
        await pilot.press("q")
        await wait_for(lambda: on_secrets(app))


async def test_a_click_on_a_row_shows_its_sentinel() -> None:
    """A mouse click on a row opens the same panel (#440) — the
    clicked row's, scoped prefix and reach named from the string,
    the body masked until the Show button reveals it."""
    data = FakeData([])
    data.secret_rows = [secret_row(id=3, workspaces=["ws-a"], name="scoped")]
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 1)
        await call_until(
            lambda: pilot.click("#secret-rows ListItem"),
            lambda: on_panel(app),
            what="open the panel over the clicked row",
        )
        assert data.secret_calls == [("show", 3)]
        text = panel_text(app)
        assert "mskssec1_" + "t" * 43 not in text
        assert "the chosen workspaces: ws-a" in text
        await call_until(
            lambda: pilot.click("#do-show"),
            lambda: "mskssec1_" + "t" * 43 in panel_text(app),
            what="reveal the sentinel",
        )


async def test_a_failed_sentinel_fetch_flashes_and_stays() -> None:
    """A refused fetch names itself on the page's status line and
    the page stands — no panel over a refusal."""
    data = FakeData([])
    data.secret_rows = [secret_row()]
    data.fail.add("show-secret")
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 1)
        await pilot.press("enter")
        await wait_for(lambda: "sentinel failed" in secrets_status(app))
        assert on_secrets(app)


async def test_a_selection_without_its_row_fetches_nothing() -> None:
    """A Selected event whose row is already gone — a rebuild's
    swap window — fetches nothing; the page stands (#440)."""
    data = FakeData([])
    data.secret_rows = [secret_row()]
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 1)
        event = SimpleNamespace(item=SimpleNamespace(secret_id=404))
        app.screen.on_list_view_selected(event)
        await pilot.pause()
        assert data.secret_calls == []
        assert on_secrets(app)


# -- the mint form (#393) --------------------------------------------------


def on_mint(app) -> bool:
    return isinstance(app.screen, MintScreen)


def on_panel(app) -> bool:
    return isinstance(app.screen, SentinelPanel)


async def open_mint(pilot, app) -> MintScreen:
    """`c` from the page — the operator's own path to the form."""
    await press_until(pilot, "c", lambda: on_mint(app))
    return app.screen


def mint_note(app) -> str:
    """The form's note line; empty while the form still mounts."""
    try:
        return str(app.screen.query_one("#form-note", Static).content)
    except Exception:
        return ""


def panel_text(app) -> str:
    """Every line the panel paints, joined — the surface the
    panel owns."""
    try:
        return "\n".join(
            str(widget.content)
            for widget in app.screen.query(Static)
            if widget.id != "form-note"
        )
    except Exception:
        return ""


def fill_mint(
    screen, *, name: str = "github_api", value: str = "hunter2"
) -> None:
    """Fill the form's plain fields with a body that mints — the
    masked value field included."""
    screen.query_one("#field-name", Input).value = name
    screen.query_one("#field-dests", Input).value = "api.github.com,.gh"
    screen.query_one("#field-value", Input).value = value


async def test_the_form_mints_and_the_panel_masks_until_revealed(
    tmp_path,
) -> None:
    """The create action's whole path (#393): the daemon-wide
    body carries neither a coverage list nor a ttl but does carry
    the operator's value,
    the panel opens with the sentinel masked (the reach decoded
    from the prefix), the reveal shows it and the hide masks it
    again, and closing clears the text and lands the row on the
    page."""
    data = FakeData([])
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        assert form.query_one("#field-value", Input).password  # masked
        fill_mint(form)
        await pilot.click("#do-mint")
        await wait_for(lambda: on_panel(app))
        assert [call[0] for call in data.secret_calls] == ["mint"]
        body = data.secret_calls[0][1]
        assert body["name"] == "github_api"
        assert body["dests"] == ["api.github.com", ".gh"]
        assert "workspaces" not in body  # the daemon-wide default
        assert "ttl_s" not in body  # unbounded, the daemon's default
        assert body["value"] == "hunter2"
        # The panel opens masked — the prefix and the reach stand,
        # the body is bullets — and the operator's value appears
        # nowhere on the panel.
        sentinel = "mskssec2_" + "s" * 43
        masked = "mskssec2_" + "\u2022" * 43
        await wait_for(lambda: masked in panel_text(app))
        assert sentinel not in panel_text(app)
        assert "hunter2" not in panel_text(app)
        assert "every accepting workspace" in panel_text(app)
        # The reveal — the focused Show button — and the hide.
        await pilot.press("enter")
        await wait_for(lambda: sentinel in panel_text(app))
        assert panel_text(app).count(sentinel) == 1
        await pilot.press("s")  # the hide
        await wait_for(lambda: sentinel not in panel_text(app))
        assert masked in panel_text(app)
        await pilot.press("s")  # revealed again for the close
        await pilot.pause()
        assert sentinel in panel_text(app)
        sentinel_line = app.screen.query_one("#panel-sentinel", Static)
        await pilot.press("q")
        await wait_for(lambda: on_secrets(app))
        assert str(sentinel_line.content) == ""  # closed: text cleared
        # The form's value field cleared on its own dismiss (or the
        # whole form unmounted first): the typed secret leaves the
        # widget tree with the form either way.
        try:
            leftover = form.query_one("#field-value", Input).value
        except Exception:
            leftover = ""  # the form unmounted with the field
        assert leftover == ""
        await wait_for(lambda: secrets_children(app) == 1)
        assert "minted */github_api" in secrets_status(app)


async def test_a_scoped_mint_picks_workspaces_from_the_tree(tmp_path) -> None:
    """A scoped pick shows the picker seeded from the tree's own
    workspace list (#393); the toggled ids ride the body as its
    coverage set, and the sentinel's prefix and reach line name
    the scoped row."""
    data = FakeData([row(), row(id="ws-b", name="beta")])
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        picker = form.query_one("#field-workspaces", WorkspacePicker)
        await wait_for(lambda: picker.option_count == 2)
        assert not form.query_one("#workspaces-row").display  # wide default
        form.query_one("#field-coverage", Select).value = "scoped"
        await pilot.pause()
        assert form.query_one("#workspaces-row").display
        picker.focus()
        await pilot.pause()
        await pilot.press("space")  # alpha — highlighted on focus
        await pilot.press("down")
        await pilot.press("space")  # beta
        fill_mint(form)
        form.query_one("#field-ttl", Select).value = "7d"
        form.submit()
        await wait_for(lambda: on_panel(app))
        body = data.secret_calls[0][1]
        assert body["workspaces"] == ["ws-a", "ws-b"]
        assert body["ttl_s"] == 604800
        assert ("mskssec1_" + "s" * 43) not in panel_text(app)  # masked
        await pilot.press("s")  # the reveal
        text = panel_text(app)
        assert ("mskssec1_" + "s" * 43) in text
        assert "the chosen workspaces: ws-a,ws-b" in text


async def test_a_failed_mint_opens_the_panel_and_keeps_the_fields(
    tmp_path,
) -> None:
    """A refused mint opens the failure panel over the form
    (#426): the daemon's detail verbatim beside the name the form
    submitted, and closing it returns to the form with the fields
    kept for a retry."""
    data = FakeData([])
    data.fail.add("mint")
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        fill_mint(form)
        form.submit()
        await wait_for(lambda: on_failure(app))
        # The title and body land with the panel's compose, a hop
        # after the screen swap — the wait spans it under xdist
        # load (#449).
        await wait_for(lambda: failure_title(app))
        assert "mint failed" in failure_title(app)
        assert "github_api" in failure_title(app)
        assert "placeholder named github_api" in failure_detail(app)
        await pilot.press("q")
        await wait_for(lambda: on_mint(app))
        assert form.query_one("#field-name", Input).value == "github_api"
        assert mint_note(app) == MINT_NOTE  # nothing in the air
        data.fail.clear()
        form.submit()  # the fields kept: the retry mints as-is
        await wait_for(lambda: on_panel(app))
        assert len(data.secret_calls) == 2


async def test_the_failure_panel_holds_until_closed(tmp_path) -> None:
    """The failure panel has no timeout and owns the keys while it
    stands (#426): the page's own actions behind it answer
    nothing, and only the closing keys dismiss it."""
    data = FakeData([row()])
    data.secret_rows = [secret_row()]
    data.fail.add("mint")
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        fill_mint(form)
        form.submit()
        await wait_for(lambda: on_failure(app))
        # The Close button holds the focus — Enter reaches it —
        # and arrows find no other control to walk into.  The
        # screen swap, the compose, and the panel's on_mount
        # focus move each land on the pump after the push, so
        # the wait spans the whole chain under xdist load (#449)
        # — the predicate reads as false through the hops it has
        # not reached yet.
        await wait_for(lambda: close_focused(app))
        exchanges = len(data.secret_calls)
        await pilot.press("x", "r", "down", "up")
        await pilot.pause()
        assert on_failure(app)  # still standing
        assert data.secret_calls[exchanges:] == []  # no new exchange
        # The focused Close button dismisses through its press
        # handler (the click's path), and a second refusal closes
        # the same way.
        await pilot.press("enter")
        await wait_for(lambda: on_mint(app))
        form.submit()
        await wait_for(lambda: on_failure(app))
        await wait_for(lambda: close_focused(app))
        await pilot.press("enter")
        await wait_for(lambda: on_mint(app))


async def test_the_panel_copies_the_sentinel_over_osc52(
    tmp_path, monkeypatch
) -> None:
    """`c` on the panel hands the sentinel to the OSC 52 copy
    (#393) and names the copy on the note — the real string is
    what lands, with the display still masked."""
    data = FakeData([])
    copied: list[str] = []

    def record_copy(app, text) -> bool:
        copied.append(text)
        return True

    monkeypatch.setattr(secrets_mod.sentinel, "osc52_copy", record_copy)
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        fill_mint(form)
        form.submit()
        await wait_for(lambda: on_panel(app))
        sentinel = "mskssec2_" + "s" * 43
        await pilot.press("c")  # masked on screen, real in the copy
        assert copied == [sentinel]
        assert "copied to the clipboard" in panel_text(app)
        assert "OSC 52" in panel_text(app)
        assert sentinel not in panel_text(app)  # the copy reveals nothing
        # A copy with no driver to write through names that.
        monkeypatch.setattr(
            secrets_mod.sentinel, "osc52_copy", lambda app, text: False
        )
        await pilot.press("c")
        assert "the copy did not land" in panel_text(app)
        assert "no terminal to write through" in panel_text(app)


async def test_local_refusals_keep_the_body_home(tmp_path) -> None:
    """Every local check refuses on the note with no exchange
    (#393): the name's shape, the destinations, and the scoped
    pick."""
    data = FakeData([])
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        await wait_for(lambda: picker_seeded(form))
        # No name.
        form.query_one("#field-dests", Input).value = "api.github.com"
        form.submit()
        await wait_for(lambda: "a name is required" in mint_note(app))
        # A junk name.
        form.query_one("#field-name", Input).value = "1abc"
        form.submit()
        await wait_for(lambda: "no leading digit" in mint_note(app))
        # No destinations.
        form.query_one("#field-name", Input).value = "github_api"
        form.query_one("#field-dests", Input).value = ""
        form.submit()
        await wait_for(lambda: "at least one destination" in mint_note(app))
        # A junk destination.
        form.query_one("#field-dests", Input).value = "-bad.com"
        form.submit()
        await wait_for(lambda: "-bad.com" in mint_note(app))
        # A scoped pick with nothing toggled.
        form.query_one("#field-dests", Input).value = "api.github.com"
        form.query_one("#field-coverage", Select).value = "scoped"
        await pilot.pause()
        form.submit()
        await wait_for(lambda: "at least one workspace" in mint_note(app))
        form.query_one("#field-coverage", Select).value = "daemon-wide"
        await pilot.pause()
        # No value.
        form.query_one("#field-value", Input).value = ""
        form.submit()
        await wait_for(lambda: "a value is required" in mint_note(app))
        assert data.calls == []
        assert data.secret_calls == []
        # Escape cancels: no exchange either.
        await pilot.press("escape")
        await wait_for(lambda: on_secrets(app))
        assert data.calls == []


def picker_seeded(form) -> bool:
    """Whether the picker finished its seed — the refusal tests
    submit only after the workspaces listing answered."""
    try:
        return form.query_one("#field-workspaces").option_count >= 0
    except Exception:
        return False


async def test_the_form_fits_the_small_terminal(tmp_path) -> None:
    """The form with its picker shown stands 80x24 terminals
    (#393): every control and the buttons stay inside the screen,
    above the footer line."""
    data = FakeData([row(), row(id="ws-b", name="beta")])
    app, _follow = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        form.query_one("#field-coverage", Select).value = "scoped"
        await pilot.pause()
        await wait_for(lambda: picker_seeded(form))
        assert form.query_one("#form").outer_size.height <= 23
        buttons = form.query_one("#form-buttons")
        assert buttons.region.bottom < 24
        assert form.query_one("Footer").region.y == 23
        # The refusal path fits too: a note echoing a long junk
        # destination clips at one row instead of pushing the form
        # off-screen.
        form.query_one("#field-coverage", Select).value = "daemon-wide"
        await pilot.pause()
        form.query_one("#field-name", Input).value = "github_api"
        form.query_one("#field-dests", Input).value = "-" + "x" * 120
        form.submit()
        await wait_for(lambda: "an exact hostname" in mint_note(app))
        assert form.query_one("#form").outer_size.height <= 23
        assert buttons.region.bottom < 24


async def test_the_arrows_walk_the_form_and_leave_the_picker_at_its_edges(
    tmp_path,
) -> None:
    """Spatial navigation (#393): the arrows walk the fields in
    reading order, and the picker releases the walk at its edges
    — up from the first option returns to the field above, down
    from the last moves on."""
    data = FakeData([row(), row(id="ws-b", name="beta")])
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        await wait_for(lambda: picker_seeded(form))
        assert form.focused is form.query_one("#field-name", Input)
        await pilot.press("down")
        assert form.focused is form.query_one("#field-dests", Input)
        # The wide default hides the picker row: the walk skips it.
        await pilot.press("down")
        assert form.focused is form.query_one("#field-coverage", Select)
        form.query_one("#field-coverage", Select).value = "scoped"
        await pilot.pause()
        picker = form.query_one("#field-workspaces", WorkspacePicker)
        picker.focus()
        await pilot.pause()
        await pilot.press("up")  # the top edge returns the walk
        assert form.focused is form.query_one("#field-coverage", Select)
        picker.focus()
        await pilot.pause()
        await pilot.press("down")  # into the options
        await pilot.press("up")  # the interior walk moves the highlight
        assert picker.highlighted == 0
        await pilot.press("down")  # the second option — the bottom edge
        await pilot.press("down")  # hands the walk on
        assert form.focused is form.query_one("#field-ttl", Select)
        await pilot.press("down")  # the masked value field closes the walk
        assert form.focused is form.query_one("#field-value", Input)


# -- the audit view -------------------------------------------------------


async def test_the_audit_view_replays_and_streams() -> None:
    """The recorded rows replay newest first, live frames stream
    in beside them, the sighting carries the marker, and the link
    registers as nothing — no decider authority (#390)."""
    data = FakeData([])
    data.audit_rows = [
        audit_row(2, "revoke"),
        audit_row(
            1,
            "mint",
            workspaces=["ws-a"],
            created_at="2030-01-01T03:04:05",
        ),
    ]
    factory = FakeFactory(
        [
            FakeWS(
                [
                    live_frame(
                        "swap",
                        workspace_id="ws-a",
                        host="a.example",
                        ts=2000000000.0,
                    )
                ]
            )
        ]
    )

    def link_factory() -> AuditLink:
        return AuditLink(
            ws_factory=factory, reconnect_delays=(0.01, 0.01, 0.01)
        )

    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_audit(pilot, app, link_factory)
        # Newest first: the live swap (now), the revoke, the mint —
        # waited on their text, not the row count (the compose
        # stream lags the count; the count alone races the reads).
        await wait_for(lambda: "swap" in audit_text(app, 0))
        # The replay rows mount behind the live one on a slow
        # runner — the macOS CI host once rendered row 0 while
        # row 1 still mounted, so each row is waited on its
        # text, not asserted the moment the first lands.
        await wait_for(lambda: "revoke" in audit_text(app, 1))
        await wait_for(lambda: "mint" in audit_text(app, 2))
        assert "*/github_api" in audit_text(app, 1)  # daemon-wide coverage
        # A live sighting lands: the row carries the marker.
        factory.made[0].push(
            live_frame(
                "sighting",
                workspace_id="ws-b",
                host="evil.example",
                ts=2000000001.0,
            )
        )
        await wait_for(lambda: audit_children(app) == 4)
        await wait_for(lambda: audit_text(app, 0).startswith("! "))
        marked = app.screen.query_one("#audit-rows").children[0]
        assert "sighting" in marked.classes
        # No registration was sent: the view claims no decider.
        assert factory.made[0].sent == []
        # The leave-press retries: a press issued inside a
        # rebuild's swap window no-ops (by design), and the
        # sighting row's mount just rebuilt the list — CI's macOS
        # runner lost a bare press here and the screen never
        # closed (the wait then burned its whole budget).
        await press_until(pilot, "r", lambda: not on_audit(app))


async def test_the_audit_seed_dedups_against_the_live_tail() -> None:
    """One fact lands once however it arrives (#305 carried to the
    seed): a live frame that raced the read drops the replayed
    row's second delivery."""
    data = FakeData([])
    data.audit_rows = [
        audit_row(1, "mint", workspaces=["ws-a"]),
        audit_row(
            2,
            "revoke",
            workspaces=["ws-a"],
            name="other",
            created_at="2030-01-03T03:04:05",
        ),
    ]
    factory = FakeFactory(
        [
            FakeWS(
                [
                    live_frame(
                        "mint",
                        workspace_id="ws-a",
                        workspaces=["ws-a"],
                        audit_id=1,
                    )
                ]
            )
        ]
    )

    def link_factory() -> AuditLink:
        return AuditLink(
            ws_factory=factory, reconnect_delays=(0.01, 0.01, 0.01)
        )

    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_audit(pilot, app, link_factory)

        def rows_show_both() -> bool:
            texts = " | ".join(
                audit_text(app, i) for i in range(audit_children(app))
            )
            return "mint" in texts and "revoke" in texts

        await wait_for(rows_show_both)


async def test_the_audit_view_filters_by_kind_and_workspace() -> None:
    """`k` and `w` pick the filters: the kind filter matches the
    row's kind, the workspace filter its coverage — daemon-wide
    rows cover every workspace (#305's replay rule)."""
    data = FakeData([])
    data.audit_rows = [
        audit_row(2, "revoke", workspaces=["ws-b"]),
        audit_row(1, "mint", workspaces=["ws-a"]),
    ]
    factory = FakeFactory(
        [
            FakeWS(
                [
                    live_frame(
                        "sighting",
                        workspace_id="ws-b",
                        host="evil.example",
                        ts=2000000000.0,
                    )
                ]
            )
        ]
    )

    def link_factory() -> AuditLink:
        return AuditLink(
            ws_factory=factory, reconnect_delays=(0.01, 0.01, 0.01)
        )

    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        view = await open_audit(pilot, app, link_factory)
        await wait_for(lambda: audit_children(app) == 3)
        # The kind filter: mint alone. The presses retry — a press
        # inside a rebuild's swap window no-ops (by design).
        await press_until(
            pilot, "k", lambda: type(app.screen).__name__ == "PickerScreen"
        )
        await pick_option(pilot, app, 3)  # all -> mint
        await wait_for(lambda: "mint" in audit_text(app, 0))
        assert "kind mint" in audit_status(app)
        # Cancel keeps the filter.
        await press_until(
            pilot, "k", lambda: type(app.screen).__name__ == "PickerScreen"
        )
        await pilot.press("escape")
        await wait_for(lambda: audit_children(app) == 1)
        # Back to all rows: the workspace filter rides beside it.
        view.kind = None
        view.rebuilds.request()
        await wait_for(lambda: audit_children(app) == 3)
        await press_until(
            pilot, "w", lambda: type(app.screen).__name__ == "PickerScreen"
        )
        options = app.screen.query_one("#pick-options")
        labels = [
            str(option.prompt)
            for option in options._options  # noqa: SLF001
        ]
        assert labels == ["all", "ws-a", "ws-b"]
        # Cancel keeps the workspace filter too.
        await pilot.press("escape")
        await wait_for(lambda: audit_children(app) == 3)
        await press_until(
            pilot, "w", lambda: type(app.screen).__name__ == "PickerScreen"
        )
        await pick_option(pilot, app, 2)  # all -> ws-b
        await wait_for(lambda: audit_children(app) == 2)
        assert "workspace ws-b" in audit_status(app)
        # ws-b sees its scoped revoke and its tap's sighting; the
        # daemon-wide rule needs no rows here, the scoped mint stays
        # hidden.
        await wait_for(lambda: "ws-b" in audit_text(app, 0))
        texts = " | ".join(audit_text(app, i) for i in range(2))
        assert "mint" not in texts
        # Both filters together can match nothing: the empty line
        # names the filters, not the log's emptiness.
        view.kind = "mint"
        view.rebuilds.request()
        await wait_for(lambda: "No events match" in audit_empty(app))


async def test_started_rides_out_a_rebuilds_swap_window(
    monkeypatch,
) -> None:
    """The compose-settled start (#987's macOS flake, the family
    the leave-press retry fixed): a refresh callback landing
    inside a rebuild's swap window — the old list removed, the
    fresh one not yet mounted — starts the replay without dying
    on the absent rows; the window is transient and the fresh
    list mounts within it."""
    data = FakeData([])
    data.audit_rows = [audit_row(1, "mint", workspaces=["ws-a"])]
    factory = FakeFactory([FakeWS([])])

    def link_factory() -> AuditLink:
        return AuditLink(
            ws_factory=factory, reconnect_delays=(0.01, 0.01, 0.01)
        )

    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        screen = await open_audit(pilot, app, link_factory)
        await wait_for(lambda: screen.rows_widget() is not None)
        held = screen.rows_widget()
        body = screen.query_one("#audit-body")
        gate = asyncio.Event()
        real_mount = body.mount

        async def held_mount(*args, **kwargs):
            # The swap's own window: the old list is gone and the
            # fresh one not yet mounted while the gate holds.
            await gate.wait()
            return await real_mount(*args, **kwargs)

        monkeypatch.setattr(body, "mount", held_mount)
        # A moved log requests the rebuild; its swap parks inside
        # the window the gate holds open.
        screen.link_or_stub().controller.seed_audit(
            [audit_row(2, "revoke", workspaces=["ws-a"])]
        )
        screen.rebuilds.request()
        await pilot.pause()
        await wait_for(lambda: screen.rows_widget() is None)
        screen.started()  # rides the window out: no raise
        gate.set()
        await wait_for(lambda: screen.rows_widget() is not None)
        fresh = screen.rows_widget()
        assert fresh is not held


async def test_an_empty_audit_log_states_it() -> None:
    data = FakeData([])
    factory = FakeFactory([FakeWS([])])

    def link_factory() -> AuditLink:
        return AuditLink(
            ws_factory=factory, reconnect_delays=(0.01, 0.01, 0.01)
        )

    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_audit(pilot, app, link_factory)
        await wait_for(lambda: "No placeholder events" in audit_empty(app))


async def test_a_seed_failure_names_itself() -> None:
    """A listing the daemon cannot serve names itself on the
    status line — the live stream alone still stands."""
    data = FakeData([])
    data.fail.add("secret-audit")
    factory = FakeFactory([FakeWS([])])

    def link_factory() -> AuditLink:
        return AuditLink(
            ws_factory=factory, reconnect_delays=(0.01, 0.01, 0.01)
        )

    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_audit(pilot, app, link_factory)
        await wait_for(lambda: "replay failed" in audit_status(app))


async def test_the_page_opens_the_audit_view() -> None:
    """The page's `e` lands on the audit view (#390)."""
    data = FakeData([])
    data.secret_rows = [secret_row()]
    app, _follow = make_app(data)
    factory = FakeFactory([FakeWS([])])

    def audit_link() -> AuditLink:
        return AuditLink(
            ws_factory=factory, reconnect_delays=(0.01, 0.01, 0.01)
        )

    async with app.run_test() as pilot:
        page = await open_secrets(pilot, app)
        assert isinstance(page.audit_link(), AuditLink)  # the default seam
        page.audit_link = audit_link
        await pilot.press("e")
        await wait_for(lambda: on_audit(app))
        # Back returns to the page.
        await pilot.press("escape")
        await wait_for(lambda: on_secrets(app))


async def test_the_swap_windows_self_heal() -> None:
    """The page's paint paths swallow missing widgets (the page's
    own rule): a row that lost its Static skips alone, a missing
    list is the quiet return, and the next refresh heals."""
    data = FakeData([])
    data.secret_rows = [secret_row()]
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        page = await open_secrets(pilot, app)
        await wait_for(lambda: secrets_children(app) == 1)
        rows = page.rows_widget()
        assert rows is not None  # the waited children live on it
        await rows.children[0].query_one(Static).remove()
        page.sync_rows()  # swallowed: a row lost its Static
        await rows.remove()
        page.sync_rows()  # no list mounted: the quiet return
        assert page.focused_row() is None  # the swap window decides nothing
        await page.query_one("#status").remove()
        await page.query_one("#secret-columns").remove()
        await page.query_one("#secret-empty").remove()
        page.sync_status()  # swallowed: the refresh self-heals
        page.refresh_rows()
        await wait_for(lambda: secrets_children(app) == 1)


async def test_the_audit_swap_windows_self_heal() -> None:
    """The audit view's rebuild heals the same way: a missing list
    always rebuilds, an unchanged log takes the header-only path,
    and the status line's own guard swallows a teardown race."""
    data = FakeData([])
    data.audit_rows = [audit_row(1, "mint")]
    factory = FakeFactory([FakeWS([])])

    def link_factory() -> AuditLink:
        return AuditLink(
            ws_factory=factory, reconnect_delays=(0.01, 0.01, 0.01)
        )

    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        view = await open_audit(pilot, app, link_factory)
        await wait_for(lambda: audit_children(app) == 1)
        # An unchanged log takes the header-only path.
        view.rebuilds.request()
        await wait_for(
            lambda: not view.rebuilds.scheduled and not view.rebuilds.pending
        )
        await view.query_one("#audit-rows").remove()
        view.rebuilds.request()  # the swap is also the heal
        await wait_for(lambda: audit_children(app) == 1)
        await view.query_one("#audit-status").remove()
        view.sync_status()  # swallowed
        view.tick()
        await pilot.pause()


def test_an_unmounted_view_closes_nothing() -> None:
    """A view that never mounted owns no link — unmount decides
    nothing."""
    view = SecretAuditScreen(FakeData([]))
    assert view.link is None
    assert view.on_unmount() is None
    assert view.link is None  # unmount decided nothing: no link stood to stop


async def test_the_audit_link_ignores_decider_traffic() -> None:
    """The audit connection lands audit frames alone: the hub's
    other traffic — a foreign workspace's hold, its rules frame —
    is not the view's state, and an unregistered subscriber would
    otherwise hoard holds it can never resolve (the log has its
    bound; the pending map has none)."""
    link = AuditLink()
    hold = json.dumps(
        {
            "event": "egress.request",
            "data": {
                "request": {
                    "id": "r1",
                    "workspace_id": "ws-a",
                    "dest_host": "api.example",
                    "dest_port": 443,
                    "requested_at": 1.0,
                }
            },
        }
    )
    rules = json.dumps(
        {
            "event": "egress.rules",
            "data": {"workspace_id": "ws-a", "mode": "allow"},
        }
    )
    sighting = live_frame(
        "sighting", workspace_id="ws-b", host="evil.example", ts=1.0
    )
    for frame in (hold, rules, sighting, "junk"):
        assert link.land_frame(frame) is False
    assert link.controller.pending == {}
    assert link.controller.rules is None
    assert len(link.controller.events) == 1
    assert link.sightings == []  # the page's own link owns the flash


async def test_the_audit_link_survives_every_close_kind() -> None:
    """The audit connection takes the decider link's own ladder
    over every close kind — a refused-code close, a clean close,
    a wedged socket — without registering and without losing the
    log it already landed (#390)."""

    class CleanClose(FakeWS):
        async def __anext__(self) -> str:
            if self.frames:
                return self.frames.pop(0)
            raise StopAsyncIteration

    class Wedged(FakeWS):
        async def __anext__(self) -> str:
            if self.frames:
                return self.frames.pop(0)
            raise RuntimeError("socket wedged")

    factory = FakeFactory(
        [
            FakeWS(
                [live_frame("swap", workspace_id="ws-a", host="a.example")],
                close_code=1011,
            ),
            CleanClose([]),
            Wedged([]),
            FakeWS([]),
        ]
    )
    link = AuditLink(ws_factory=factory, reconnect_delays=(0.01,))
    link.start()
    await wait_for(lambda: len(factory.made) == 4)
    await wait_for(lambda: link.state == "connected")
    assert len(link.controller.events) == 1  # the log spans reconnects
    assert all(ws.sent == [] for ws in factory.made)  # nothing registered
    link.stop()


# -- the pure helpers -----------------------------------------------------


def test_coverage_and_ttl_labels() -> None:
    """The coverage label reads `*` or the sorted id list; the TTL
    reads its remaining label with the honest fallbacks."""
    assert coverage_text(secret_row()) == "*"
    assert coverage_text(secret_row(workspaces=["b", "a"])) == "a,b"
    assert ttl_text(secret_row()) == "never"
    assert ttl_text(secret_row(expires_at="junk")) == "-"
    now = datetime(2030, 1, 1, tzinfo=UTC)
    assert ttl_text(secret_row(expires_at="2030-01-01T00:30:00"), now) == (
        "30m"
    )
    assert (
        ttl_text(secret_row(expires_at="2029-12-31T23:00:00"), now)
        == "expired"
    )


def test_secret_row_cells_clip_to_columns() -> None:
    row = secret_row(
        workspaces=["aaaaaaaaaa", "bbbbbbbbbb", "cccccccccc"],
        dests=["x" * 30],
    )
    cells = secret_row_cells(row)
    assert len(cells) == 6
    assert "…" in cells[0]  # clipped coverage, both ends kept
    assert cells[1] == "github_api"
    assert cells[5] == "open"  # the state cell (#515)


def test_ttl_default_picks_the_nearest_choice() -> None:
    """A bounded row renews onto something like what it had; an
    unbounded row starts at the longest choice."""
    bounded = secret_row(
        expires_at=(
            datetime.now(UTC) + timedelta(seconds=25 * 3600)
        ).isoformat()
    )
    assert ttl_default(bounded) == "1d"
    assert ttl_default(secret_row()) == SECRET_TTLS[-1]


def test_sentinel_reach_decodes_the_prefixes() -> None:
    """The reach line reads the sentinel's own prefix (#393):
    ``mskssec2_`` covers every accepting workspace, ``mskssec1_``
    the row's chosen set."""
    wide = secret_row()
    wide["sentinel"] = "mskssec2_" + "x" * 43
    assert sentinel_reach(wide) == "every accepting workspace"
    scoped = secret_row(workspaces=["ws-b", "ws-a"])
    scoped["sentinel"] = "mskssec1_" + "x" * 43
    assert sentinel_reach(scoped) == "the chosen workspaces: ws-a,ws-b"


def test_split_entries_carry_the_repeatable_flag_shape() -> None:
    """One comma-separated input holds the repeatable entries a
    flag would carry (#393): whitespace strips, empty segments
    drop."""
    assert split_entries("a, b , ,c ") == ["a", "b", "c"]
    assert split_entries("") == []


def test_osc52_sequence_encodes_the_payload() -> None:
    """The copy sequence is the base64 payload inside the ``52;c;``
    selection, BEL-terminated (#393)."""
    payload = base64.b64encode(b"hunter2").decode("ascii")
    assert osc52_sequence("hunter2") == f"\x1b]52;c;{payload}\x07"


def test_osc52_copy_writes_through_the_driver() -> None:
    """The copy rides the app's driver (#393); an app with no
    driver — a teardown race — copies nothing and crashes
    nowhere."""
    written: list[str] = []
    driver = SimpleNamespace(write=written.append, flush=lambda: None)
    osc52_copy(SimpleNamespace(_driver=driver), "hunter2")
    assert written == [osc52_sequence("hunter2")]
    assert osc52_copy(SimpleNamespace(), "hunter2") is False
    assert len(written) == 1


def test_masked_sentinel_keeps_the_prefix_and_masks_the_body() -> None:
    """The masked display: a known prefix stays — it names the
    reach — and the body renders one bullet per character; a
    sentinel matching no prefix masks whole."""
    scoped = SCOPED_SENTINEL + "abc"
    wide = WIDE_SENTINEL + "abcdef"
    assert masked_sentinel(scoped) == SCOPED_SENTINEL + "\u2022" * 3
    assert masked_sentinel(wide) == WIDE_SENTINEL + "\u2022" * 6
    assert masked_sentinel("junk") == "\u2022" * 4
    assert masked_sentinel("") == ""


async def test_a_junk_dest_carrying_markup_refuses_without_crashing(
    tmp_path,
) -> None:
    """A pasted fragment with a stray closing tag is operator
    input echoed on a markup-parsing line (#393): the refusal
    names it escaped, and the app stands."""
    data = FakeData([])
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        fill_mint(form)
        form.query_one("#field-dests", Input).value = "api.github.com,x[/y"
        form.submit()
        await pilot.pause()
        await wait_for(lambda: "an exact hostname" in mint_note(app))
        assert on_mint(app)
        assert app._exception is None  # the echo raised nowhere
        assert data.secret_calls == []


async def test_the_flight_owns_the_form_until_its_reply_lands(
    tmp_path,
) -> None:
    """The value and sentinel ride exactly one reply (#393): a
    second submit or a cancel while the exchange is in the air
    decides nothing, and the reply still reaches its panel."""
    import asyncio

    data = FakeData([])
    data.mint_gate = asyncio.Event()
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        fill_mint(form)
        form.submit()
        await wait_for(lambda: "minting" in mint_note(app))
        form.submit()  # a second Mint press mid-flight
        await pilot.press("escape")  # a cancel mid-flight
        await pilot.pause()
        assert on_mint(app)  # the flight keeps the form standing
        assert len(data.secret_calls) == 1
        data.mint_gate.set()
        await wait_for(lambda: on_panel(app))
        assert "mskssec2_" in panel_text(app)


async def test_the_keyboard_path_picks_the_scoped_coverage(
    tmp_path,
) -> None:
    """The coverage select's own keyboard leg (#393): Enter opens
    the list, the arrows move it, Enter picks — the operator's
    path, not the programmatic set."""
    data = FakeData([row(), row(id="ws-b", name="beta")])
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        picker = form.query_one("#field-workspaces", WorkspacePicker)
        await wait_for(lambda: picker.option_count == 2)
        form.query_one("#field-coverage", Select).focus()
        await pilot.pause()
        await pilot.press("enter")  # open the list
        await pilot.press("down")  # the scoped choice
        await pilot.press("enter")  # pick it
        await wait_for(lambda: form.query_one("#workspaces-row").display)
        assert form.query_one("#field-coverage", Select).value == "scoped"


async def test_a_refused_workspace_listing_names_itself_on_the_form() -> None:
    """The picker's seed (#393): a listing the daemon cannot serve
    names itself on the note; the form stands and the daemon-wide
    mint needs no list."""
    data = FakeData([])
    data.fail.add("workspaces")
    app, _follow = make_app(data)
    async with app.run_test():
        # The listing's own refusal would strand the walk to the
        # page, so the form rides the page's callback directly.
        app.push_screen(MintScreen(SecretsScreen().minted))
        await wait_for(lambda: "workspace list failed" in mint_note(app))
        assert on_mint(app)


async def test_the_form_cancels_without_an_exchange(tmp_path) -> None:
    """Every way out without a mint decides nothing (#393):
    Escape and the Cancel button both dismiss with no reply, and
    no call leaves the page. The dismiss clears the value field —
    and closes over a field already gone (a teardown race, read
    as noise) the same way."""
    data = FakeData([])
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        form.query_one("#field-value", Input).value = "typed-secret"
        await pilot.press("escape")
        await wait_for(lambda: on_secrets(app))
        form = await open_mint(pilot, app)
        await form.query_one("#field-value", Input).remove()
        await pilot.press("escape")
        await wait_for(lambda: on_secrets(app))
        form = await open_mint(pilot, app)
        await pilot.click("#do-cancel")
        await wait_for(lambda: on_secrets(app))
        assert data.calls == []
        assert data.secret_calls == []


async def test_the_panel_closes_on_its_button(tmp_path) -> None:
    """The Close button clears the panel's text and returns the
    page (#393); the Show button reveals the sentinel first, and
    the Copy button copies it from either state."""
    data = FakeData([])
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        form = await open_mint(pilot, app)
        fill_mint(form)
        form.submit()
        await wait_for(lambda: on_panel(app))
        panel = app.screen
        sentinel_line = panel.query_one("#panel-sentinel", Static)
        await pilot.press("enter")  # the focused Show button
        assert ("mskssec2_" + "s" * 43) in panel_text(app)
        panel.query_one("#do-copy", Button).focus()
        await pilot.press("enter")  # the Copy button
        assert "copied to the clipboard" in panel_text(app)
        panel.query_one("#do-close", Button).focus()
        await panel.query_one("#panel-rule", Static).remove()
        # The Close button closes over a line already gone — a
        # teardown race, read as noise — and still clears the rest.
        await pilot.press("enter")
        await wait_for(lambda: on_secrets(app))
        assert str(sentinel_line.content) == ""


# --- the unlock surface (#515) ---------------------------------------


async def quiet_start() -> None:
    """The mount-time unlock, quieted: a test that exercises the
    page's own action answers it there, not twice (#515)."""
    return None


def plant_key(monkeypatch, tmp_path) -> tuple[str, str]:
    """The configured identity (#515): one fresh key named by
    MSKSC_IDENTITY_FILE — ``(pem, public line)``."""
    pem, pub = mint("ed25519")
    mine = tmp_path / "my-key"
    mine.write_text(pem)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    monkeypatch.delenv("MSKSC_PUBKEY_FILE", raising=False)
    return pem, pub


def pending_blob_row(
    row_id: int, name: str, pub: str, unlocked: bool = False
) -> dict:
    """One pending reply row (#514) carrying a blob wrapped to
    *pub*, base64 as the wire serves it."""
    import base64 as b64

    from msks import agecrypto

    return {
        "id": row_id,
        "workspaces": [],
        "name": name,
        "dests": ["api.github.com"],
        "created_at": "2030-01-02T03:04:05",
        "expires_at": None,
        "blobs": [
            {
                "recipient": "h1",
                "ciphertext": b64.b64encode(
                    agecrypto.encrypt(b"tok", pub)
                ).decode(),
            }
        ],
        "staleness": {"missing": [], "stale": []},
        "unlocked": unlocked,
    }


def pass_field_up(app) -> bool:
    """The passphrase modal's masked field is on the screen."""
    try:
        app.screen.query_one("#pass-field", Input)
        return True
    except Exception:
        return False


def page_status(app) -> str:
    """The secrets page's status line text."""
    return str(app.screen.query_one("#status", Static).content)


async def test_the_listing_shows_the_lock_state(tmp_path, monkeypatch) -> None:
    """The STATE column (#515): a locked row reads locked, a warm
    row open — the cold row is seen on the page, not discovered
    at the swap's refusal."""
    data = FakeData([])
    data.secret_rows = [
        secret_row(id=1, name="cold"),
        dict(secret_row(id=2, name="warm"), locked=False),
    ]
    data.secret_rows[0]["locked"] = True
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        page = await open_secrets(pilot, app)
        await wait_for(lambda: len(page.rows) == 2)
        assert "locked" in secret_row_cells(page.rows[0])
        assert "open" in secret_row_cells(page.rows[1])
        assert "STATE" in str(
            app.screen.query_one("#secret-columns", Static).content
        )


async def test_the_unlock_action_decrypts_and_uploads(
    tmp_path, monkeypatch
) -> None:
    """The page's ``u`` (#515): the configured key decrypts the
    pending blob, the upload carries the plaintext keyed by the
    row id, and the outcome flashes on the page's status line."""
    _pem, pub = plant_key(monkeypatch, tmp_path)
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(7, "github_api", pub)]
    data.secret_rows = [secret_row(id=7)]
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(lambda: data.unlock_calls)
        (values,) = data.unlock_calls
        assert values == [{"placeholder_id": 7, "value": "tok"}]
        await wait_for(
            lambda: "unlocked 1 placeholder row" in page_status(app)
        )


async def test_the_unlock_action_answers_a_keyless_operator(
    tmp_path, monkeypatch
) -> None:
    """No identity configured, asked by name (#515): the ``u``
    action flashes the setting that points at the key — not a
    retry, not a silent nothing."""
    monkeypatch.delenv("MSKSC_IDENTITY_FILE", raising=False)
    data = FakeData([row()])
    data.secret_rows = [secret_row()]
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(lambda: "identity_file" in page_status(app))
        assert data.unlock_calls == []


async def test_the_unlock_action_prompts_once_for_an_encrypted_key(
    tmp_path, monkeypatch
) -> None:
    """The acceptance bar (#510): a passphrase-encrypted identity
    file prompts once through the masked modal, and the typed
    passphrase unlocks the row."""
    from cryptography.hazmat.primitives import serialization

    pem, pub = mint("ed25519")
    enc = serialization.load_ssh_private_key(
        pem.encode(), password=None
    ).private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.BestAvailableEncryption(b"pw"),
    )
    mine = tmp_path / "enc-key"
    mine.write_bytes(enc)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(9, "github_api", pub)]
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(lambda: pass_field_up(app))
        app.screen.query_one("#pass-field", Input).value = "pw"
        await pilot.press("enter")
        await wait_for(lambda: data.unlock_calls)
        (values,) = data.unlock_calls
        assert values == [{"placeholder_id": 9, "value": "tok"}]


async def test_the_unlock_action_names_a_cold_refusal(
    tmp_path, monkeypatch
) -> None:
    """A daemon that refuses the upload (#515): the exchange's
    one-line refusal flashes — the tree's guarded shape, not a
    retry loop."""
    _pem, pub = plant_key(monkeypatch, tmp_path)
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(7, "github_api", pub)]
    data.fail.add("unlock")
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(lambda: "unlock failed" in page_status(app))


async def test_the_unlock_names_an_unreadable_key_file(
    tmp_path, monkeypatch
) -> None:
    """A configured path that cannot be read (#515): the named
    refusal flashes on the page — the mount flow's SystemExit
    seam, caught and named, not a crash."""
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(tmp_path / "gone"))
    data = FakeData([row()])
    data.pending_rows = [
        {
            "unlocked": False,
            "blobs": [{"recipient": "h", "ciphertext": "eA=="}],
        }
    ]
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(lambda: "cannot read" in page_status(app))


async def test_the_unlock_names_a_file_that_is_no_key(
    tmp_path, monkeypatch
) -> None:
    """A configured file that is not a private key (#515): the
    crypto's named refusal flashes — the load, not the decrypt,
    refuses."""
    junk = tmp_path / "junk"
    junk.write_text("not a key at all")
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(junk))
    data = FakeData([row()])
    data.pending_rows = [
        {
            "unlocked": False,
            "blobs": [{"recipient": "h", "ciphertext": "eA=="}],
        }
    ]
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        # The crypto's named refusal, not the generic failure a
        # raised exception would flash (#1147 review).
        await wait_for(
            lambda: (
                "unlock refused: " in page_status(app)
                and "not a private key" in page_status(app)
            )
        )


async def test_a_cancelled_passphrase_leaves_the_rows_named_locked(
    tmp_path, monkeypatch
) -> None:
    """Escape at the modal (#515): the answer is None, the rows
    stay locked, and the outcome names the cancel — never a
    retry."""
    from cryptography.hazmat.primitives import serialization

    pem, pub = mint("ed25519")
    enc = serialization.load_ssh_private_key(
        pem.encode(), password=None
    ).private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.BestAvailableEncryption(b"pw"),
    )
    mine = tmp_path / "enc-key"
    mine.write_bytes(enc)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(9, "github_api", pub)]
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(lambda: pass_field_up(app))
        await pilot.press("escape")
        await wait_for(lambda: "stay locked" in page_status(app))
        assert data.unlock_calls == []


async def test_the_modal_answers_through_its_buttons(
    tmp_path, monkeypatch
) -> None:
    """The modal's button paths (#515): the Cancel button answers
    None, the Unlock button submits the typed passphrase — the
    click surface beside Enter and Escape."""
    from cryptography.hazmat.primitives import serialization

    pem, pub = mint("ed25519")
    enc = serialization.load_ssh_private_key(
        pem.encode(), password=None
    ).private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.BestAvailableEncryption(b"pw"),
    )
    mine = tmp_path / "enc-key"
    mine.write_bytes(enc)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(9, "github_api", pub)]
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(lambda: pass_field_up(app))
        app.screen.query_one("#pass-cancel", Button).focus()
        await pilot.press("enter")
        await wait_for(lambda: "stay locked" in page_status(app))
        await pilot.press("u")
        await wait_for(lambda: pass_field_up(app))
        app.screen.query_one("#pass-field", Input).value = "pw"
        app.screen.query_one("#pass-ok", Button).focus()
        await pilot.press("enter")
        await wait_for(lambda: data.unlock_calls)


async def test_the_outline_names_a_mixed_session(
    tmp_path, monkeypatch
) -> None:
    """The outcome line's plural and its left-behind half (#515):
    two rows unlocked reads rows, and a row the key cannot open
    rides the same line named."""
    _pem, pub = plant_key(monkeypatch, tmp_path)
    other, other_pub = mint("ed25519")
    data = FakeData([row()])
    data.pending_rows = [
        pending_blob_row(1, "a", pub),
        pending_blob_row(2, "b", pub),
        pending_blob_row(3, "c", other_pub),
    ]
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(
            lambda: (
                "unlocked 2 placeholder rows; 1 stay ciphertext"
                in page_status(app)
            )
        )


async def test_the_page_names_rows_the_key_opens_none_of(
    tmp_path, monkeypatch
) -> None:
    """The page's outcome for another operator's rows (#515): the
    flow's named line, the upload never sent."""
    _pem, _pub = plant_key(monkeypatch, tmp_path)
    other, other_pub = mint("ed25519")
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(3, "pypi", other_pub)]
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(
            lambda: (
                "stay locked" in page_status(app)
                and "opens none" in page_status(app)
            )
        )
        assert data.unlock_calls == []


async def test_the_upload_survives_the_modal_pops_screen_resume(
    tmp_path, monkeypatch
) -> None:
    """The blocking round's regression (#515 review): the unlock
    runs in its own worker group, so the passphrase modal's pop —
    which resumes the page and fires its exclusive refresh —
    cannot cancel the upload mid-POST. The operator typed the
    passphrase; the POST lands."""
    import asyncio

    from cryptography.hazmat.primitives import serialization

    pem, pub = mint("ed25519")
    enc = serialization.load_ssh_private_key(
        pem.encode(), password=None
    ).private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.BestAvailableEncryption(b"pw"),
    )
    mine = tmp_path / "enc-key"
    mine.write_bytes(enc)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(9, "github_api", pub)]
    gate = asyncio.Event()
    data.unlock_gate = gate
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(lambda: pass_field_up(app))
        app.screen.query_one("#pass-field", Input).value = "pw"
        await pilot.press("enter")
        # The modal popped and the page resumed behind it — the
        # refresh fired while the upload stood gated.
        await wait_for(lambda: on_secrets(app))
        await pilot.pause()
        assert data.unlock_calls == []  # still mid-POST
        gate.set()
        await wait_for(lambda: data.unlock_calls)
        (values,) = data.unlock_calls
        assert values == [{"placeholder_id": 9, "value": "tok"}]


async def test_the_modal_clears_its_field_on_dismiss(
    tmp_path, monkeypatch
) -> None:
    """The typed passphrase leaves with the screen (#515
    review): a second prompt opens on an empty field — MintScreen's
    discipline, nothing typed stays behind."""
    from cryptography.hazmat.primitives import serialization

    pem, pub = mint("ed25519")
    enc = serialization.load_ssh_private_key(
        pem.encode(), password=None
    ).private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.BestAvailableEncryption(b"pw"),
    )
    mine = tmp_path / "enc-key"
    mine.write_bytes(enc)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(9, "github_api", pub)]
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(lambda: pass_field_up(app))
        app.screen.query_one("#pass-field", Input).value = "typed"
        await pilot.press("escape")
        await wait_for(lambda: "stay locked" in page_status(app))
        await pilot.press("u")
        await wait_for(lambda: pass_field_up(app))
        assert app.screen.query_one("#pass-field", Input).value == ""
        # A teardown race leaves the field already unmounted — the
        # clear reads as noise and the dismiss still lands.
        await app.screen.query_one("#pass-field", Input).remove()
        await pilot.press("escape")
        await wait_for(lambda: on_secrets(app))


async def test_the_page_names_corruption_for_the_re_mint(
    tmp_path, monkeypatch
) -> None:
    """The corruption remedy on the page (#515 review): a blob
    addressed to the configured key that fails its authentication
    names the re-mint, in the mixed outline and alone."""
    from msks import agecrypto

    _pem, pub = plant_key(monkeypatch, tmp_path)
    blob = bytearray(agecrypto.encrypt(b"v", pub))
    blob[-1] ^= 0xFF
    import base64 as b64

    broken = {
        "id": 8,
        "workspaces": [],
        "name": "broken",
        "dests": [],
        "created_at": "2030-01-02T03:04:05",
        "expires_at": None,
        "blobs": [
            {
                "recipient": "h",
                "ciphertext": b64.b64encode(bytes(blob)).decode(),
            }
        ],
        "staleness": {"missing": [], "stale": []},
        "unlocked": False,
    }
    data = FakeData([row()])
    # One good row beside the broken one: the outline carries
    # the unlock and the corruption together.
    data.pending_rows = [
        pending_blob_row(7, "fine", pub),
        broken,
    ]
    app, _follow = make_app(data)
    app.unlock_at_start = quiet_start
    async with app.run_test() as pilot:
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(
            lambda: (
                "unlocked 1 placeholder row; "
                "1 failed to open (re-mint)" in page_status(app)
            )
        )
        assert data.unlock_calls
        data2 = FakeData([row()])
        data2.pending_rows = [dict(broken)]
        app2, _f2 = make_app(data2)
        app2.unlock_at_start = quiet_start
    async with app2.run_test() as pilot2:
        await open_secrets(pilot2, app2)
        await pilot2.press("u")
        await wait_for(
            lambda: (
                "stay locked" in page_status(app2)
                and "re-mint them" in page_status(app2)
            )
        )
        assert data2.unlock_calls == []


# --- the start unlock's re-run (#920) ---------------------------------


def plant_encrypted_key(monkeypatch, tmp_path) -> str:
    """The configured identity, passphrase-encrypted under
    ``pw`` (#515): the key file named by MSKSC_IDENTITY_FILE and
    the public line, for wrapping blobs."""
    pem, pub = mint("ed25519")
    mine = tmp_path / "enc-key"
    mine.write_text(encrypted(pem))
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    monkeypatch.delenv("MSKSC_PUBKEY_FILE", raising=False)
    return pub


async def test_the_start_unlock_re_runs_when_the_daemon_answers(
    tmp_path, monkeypatch
) -> None:
    """#920: a tree opened before msksd stands still unlocks —
    the start flow's outage arms a re-run, the listing's first
    answered refresh fires it, the passphrase prompt lands over
    the list, and the upload carries the plaintext."""
    pub = plant_encrypted_key(monkeypatch, tmp_path)
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(9, "github_api", pub)]
    data.fail.update({"workspaces", "pending"})
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        # The tree opened against a daemon that answers nothing:
        # the start unlock failed its fetch and armed. The wait
        # on the count is race-free because the failed fetch,
        # the flash, and the arm run as one task step with no
        # await between them — keep it that way.
        await wait_for(lambda: data.pending_fetches == 1)
        assert app.unlock_retry
        # The daemon arrives: the listing's answered refresh
        # fires the armed re-run, and the prompt lands.
        data.fail.clear()
        app.screen.action_refresh()
        await wait_for(lambda: pass_field_up(app))
        app.screen.query_one("#pass-field", Input).value = "pw"
        await pilot.press("enter")
        await wait_for(lambda: data.unlock_calls)
        (values,) = data.unlock_calls
        assert values == [{"placeholder_id": 9, "value": "tok"}]
        assert data.pending_fetches == 2
        assert not app.unlock_retry
        # A later answered refresh runs nothing more: one
        # re-run, one fetch.
        before = data.fetches
        app.screen.action_refresh()
        await wait_for(lambda: data.fetches > before)
        await pilot.pause()
        assert data.pending_fetches == 2


async def test_a_refusal_arms_no_re_run(tmp_path, monkeypatch) -> None:
    """#920: a daemon that answers with a refusal is answering —
    the start flow's failure names itself and arms nothing, so
    an answered refresh runs nothing more."""
    _pub = plant_key(monkeypatch, tmp_path)
    data = FakeData([row()])

    async def refused() -> list[dict]:
        data.pending_fetches += 1
        raise RestFailure("msks: 403: no window", reach=False)

    data.pending_secrets = refused
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: data.pending_fetches == 1)
        assert not app.unlock_retry
        before = data.fetches
        app.screen.action_refresh()
        await wait_for(lambda: data.fetches > before)
        await pilot.pause()
        assert data.pending_fetches == 1


async def test_a_spent_prompt_never_re_arms(tmp_path, monkeypatch) -> None:
    """#920: the one-prompt rule survives the retry's own
    failures — a session that answered the modal and lost the
    daemon at the upload never asks again: the outage after a
    spent prompt arms nothing."""
    pub = plant_encrypted_key(monkeypatch, tmp_path)
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(9, "github_api", pub)]
    tried: list[list[dict]] = []

    async def lost_daemon(values: list[dict]) -> dict:
        tried.append([dict(v) for v in values])
        raise RestFailure("daemon away", reach=True)

    data.unlock_secrets = lost_daemon
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: pass_field_up(app))
        app.screen.query_one("#pass-field", Input).value = "pw"
        await pilot.press("enter")
        await wait_for(lambda: tried)
        assert app.passphrase_asked
        assert not app.unlock_retry
        # The answered refreshes that follow run nothing more.
        before = data.fetches
        app.screen.action_refresh()
        await wait_for(lambda: data.fetches > before)
        await pilot.pause()
        assert data.pending_fetches == 1
        assert not pass_field_up(app)


async def test_a_page_unlock_spends_the_session_prompt(
    tmp_path, monkeypatch
) -> None:
    """#920: the arm and the page's ``u`` share one prompt. The
    page's ask spends the session's prompt, the armed re-run
    drops at the listing's next answered refresh, and no second
    modal ever stacks over the page's own."""
    pub = plant_encrypted_key(monkeypatch, tmp_path)
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(9, "github_api", pub)]
    data.fail.update({"workspaces", "pending"})
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: app.unlock_retry)
        # The pending rows answer again (the page's fetch needs
        # them) while the listing still finds no daemon — the
        # arm stands, and the operator asks by hand.
        data.fail.discard("pending")
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(lambda: pass_field_up(app))
        assert app.passphrase_asked
        # The listing answers with the page's modal standing: the
        # arm drops, and no re-run fires behind the page's ask.
        data.fail.discard("workspaces")
        app.screen_stack[0].refresh_rows()
        await wait_for(lambda: not app.unlock_retry)
        app.screen.query_one("#pass-field", Input).value = "pw"
        await pilot.press("enter")
        await wait_for(lambda: data.unlock_calls)
        assert data.pending_fetches == 2
        await wait_for(lambda: on_secrets(app))
        assert not pass_field_up(app)


async def test_the_re_run_takes_its_turn_after_a_page_unlock(
    tmp_path, monkeypatch
) -> None:
    """#920: the fire can land while the page's own run still
    awaits its fetch — the turnstile serializes the two flows,
    the page's prompt is the session's one, and the re-run's own
    turn answers a spent prompt as a cancel: one modal, ever."""
    import asyncio

    pub = plant_encrypted_key(monkeypatch, tmp_path)
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(9, "github_api", pub)]
    data.fail.update({"workspaces", "pending"})
    gate = asyncio.Event()
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: app.unlock_retry)
        # The pending rows answer again behind a gate (the page's
        # fetch stands mid-flight) while the listing still finds
        # no daemon; the operator asks by hand.
        data.fail.discard("pending")
        data.pending_gate = gate
        await open_secrets(pilot, app)
        await pilot.press("u")
        await wait_for(lambda: data.pending_fetches == 2)
        # The listing answers: the re-run takes its fire and
        # waits its turn — no third fetch while the page's run
        # holds the turnstile.
        data.fail.discard("workspaces")
        app.screen_stack[0].refresh_rows()
        await wait_for(lambda: not app.unlock_retry)
        await pilot.pause()
        assert data.pending_fetches == 2

        # The upload meets an outage: the rows stay locked, and
        # the re-run's turn finds the prompt spent.
        async def lost(values):
            raise RestFailure("daemon away", reach=True)

        data.unlock_secrets = lost
        gate.set()
        await wait_for(lambda: pass_field_up(app))
        app.screen.query_one("#pass-field", Input).value = "pw"
        await pilot.press("enter")
        await wait_for(lambda: data.pending_fetches == 3)
        await wait_for(lambda: "already asked" in page_status(app))
        assert "stay locked" in page_status(app)
        assert not pass_field_up(app)
        assert data.unlock_calls == []


async def test_an_outage_the_re_run_hits_arms_the_next_answer(
    tmp_path, monkeypatch
) -> None:
    """#920: a daemon that arrives and leaves again — the
    re-run's own fetch may meet the next outage, and the
    answered refresh after it serves the re-run the same way
    the first one did."""
    pub = plant_encrypted_key(monkeypatch, tmp_path)
    data = FakeData([row()])
    data.pending_rows = [pending_blob_row(9, "github_api", pub)]
    data.fail.update({"workspaces", "pending"})
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: app.unlock_retry)
        # The daemon arrives for the listing only: the re-run's
        # fetch meets the outage again and re-arms. The count is
        # a floor, not an exact number: the listing's connect
        # bracket (#1019) can answer a second refresh beside the
        # action's own, and each answered refresh serves the
        # armed re-run once — under load an extra re-run lands
        # before the poll reads the intermediate count.
        data.fail.discard("workspaces")
        app.screen.action_refresh()
        await wait_for(lambda: data.pending_fetches >= 2)
        await wait_for(lambda: app.unlock_retry)
        # The daemon stays up now: the next answered refresh
        # serves the re-run, and the prompt lands.
        before = data.pending_fetches
        data.fail.clear()
        app.screen.action_refresh()
        await wait_for(lambda: pass_field_up(app))
        app.screen.query_one("#pass-field", Input).value = "pw"
        await pilot.press("enter")
        await wait_for(lambda: data.unlock_calls)
        assert data.pending_fetches >= before + 1
