"""The workspace tree TUI (#309): Pilot-driven, fake seams.

The data seam is a scripted FakeData (the daemon's REST surface),
the decider link rides the FakeWS/FakeFactory connections the
consent app's tests already script, and the pure helpers (the
consent status line's pieces, the follow-up queue) get direct unit
tests.
"""

import asyncio
import json
import os
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
import websockets
from msks.client import ages as ages_mod
from msks.client import cli
from msks.client import data as clientdata
from msks.client.bridge import ReHolder
from msks.client.data import RestFailure
from msks.client.resize import EDIT_FREE_STATUSES
from msks.client.tui import data as data_mod
from msks.client.tui import detail as detail_mod
from msks.client.tui import follow as follow_mod
from msks.client.tui import forms as forms_mod
from msks.client.tui import link as link_mod
from msks.client.tui import main_app
from msks.client.tui import main_screen as main_screen_mod
from msks.client.tui import rows as rows_mod
from msks.client.tui import workspace as page_mod
from msks.client.tui.consent import ConsentController
from msks.client.tui.consent_ui import (
    ConfirmScreen,
    FailurePanel,
    FlashLine,
    panel_safe,
)
from msks.client.tui.follow import FLOW_SHELL, TuiFollow, run_follow_up
from msks.client.tui.forms import (
    FORM_FIELDS,
    CreateScreen,
    EditScreen,
    WorkspaceForm,
    edit_seeds,
    image_options,
    name_error,
)
from msks.client.tui.help import (
    HelpKeys,
    HelpScreen,
    help_content,
    screen_bindings,
)
from msks.client.tui.link import DeciderLink
from msks.client.tui.main_app import (
    MainScreen,
    MsksTuiApp,
)
from msks.client.tui.workspace import (
    PAGE_ACTIONS,
    CloneNameScreen,
    WorkspaceScreen,
    action_content,
    consent_line,
    granted_line,
)
from msks.server.api.rows import HOME_FREE_STATUSES
from msks.spec.mounts import parse_mounts
from rich.cells import cell_len
from test_consent_page import (
    FakeFactory,
    FakeWS,
    call_until,
    press_until,
    wait_for,
)
from test_consent_tui import frame
from test_consent_tui import (
    request_frame as shared_request_frame,
)
from test_consent_tui import (
    rules_frame as shared_rules_frame,
)
from testkeys import encrypted
from testkeys import mint as MINT
from textual import events
from textual.binding import Binding
from textual.color import Color
from textual.containers import Vertical
from textual.content import Content, Span
from textual.css.query import NoMatches
from textual.geometry import Size
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    Input,
    ListView,
    OptionList,
    Select,
    Static,
)

WS = "ws-a"

#: The daemon's 503 for a VMM exit (#1139), the shape the local
#: driver words it in: the hypervisor's exit before its socket
#: served, the last log line at the end.
VMM_REFUSAL = (
    f"msks: 503: cloud-hypervisor exited with 1 before serving "
    f"/var/lib/msksd/vms/{WS}/api.sock; last log line:"
    "   2: no supported hypervisor"
)


def request_frame(rid: str, host: str = "api.example") -> str:
    """The shared request fixture, scoped to this suite's
    workspace."""
    return shared_request_frame(rid, host, 443, workspace=WS)


def rules_frame(mode: str = "interactive") -> str:
    """The shared rules fixture, scoped to this suite's workspace;
    a mode with no verdicts for the empty-grant case."""
    if mode == "interactive":
        return shared_rules_frame(workspace=WS)
    return frame(
        "egress.rules",
        {
            "workspace_id": WS,
            "mode": mode,
            "allow_list": [],
            "allowed": [],
            "denied": [],
        },
    )


def row(
    id: str = WS,
    name: str | None = "alpha",
    status: str = "stopped",
    mode: str = "interactive",
    host: str = "host-1",
) -> dict:
    """One listing row as the daemon serves it — the sizes and
    topology the edit dialog seeds from included (#331)."""
    return {
        "id": id,
        "name": name,
        "status": status,
        "egress_mode": mode,
        "image_hash": "a" * 64,
        "created_at": "2026-01-02T03:04:05",
        "host": host,
        "cpus": 2,
        "mem_mib": 8192,
        "root_mib": 10240,
        "home_mib": 20480,
        "login_user": "ops",
    }


class HolderClock:
    """The re-hold watch's clock, advanced by hand (#1127): the
    backoff and outcome windows read it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def past_windows(self) -> None:
        """Move past every standing window at once."""
        self.now += 2.0 * (ReHolder.RETRY_AFTER_S + ReHolder.AWAIT_S)


class FakeData:
    """The screens' daemon calls, scripted and recorded."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = [dict(r) for r in rows]
        self.calls: list[tuple] = []
        self.fail: set[str] = set()
        self.fetches = 0
        self.refusal = "daemon away"
        self.images_rows: list[dict] = []
        self.defaults: dict = {"root_mib": 10240, "home_mib": 20480}
        # The import picker's surface (#565): the recorded channel
        # imports and the refusal a test arms.
        self.import_calls: list[str] = []
        self.import_refusal: str | None = None
        self.removed: list[str] = []
        self.remove_refusal: str | None = None
        # The image page's default designation (#571): the recorded
        # refs the ``d`` key POSTs.
        self.default_calls: list[str] = []
        self.default_refusal: str | None = None
        # The secrets page's surface (#390): the placeholder rows,
        # the recorded audit rows, and the calls the page makes.
        self.secret_rows: list[dict] = []
        self.audit_rows: list[dict] = []
        self.secret_calls: list[tuple] = []
        # The unlock flow's surface (#515): the pending reply and
        # the uploads the flow sends.
        self.pending_rows: list[dict] = []
        self.pending_fetches = 0
        self.unlock_calls: list[list[dict]] = []
        # The pending fetch's gate (#920): a test holding a
        # fetch mid-flight — the fire-time decision meets a flow
        # still awaiting its answer.
        self.pending_gate: asyncio.Event | None = None
        # The unlock upload's gate (#515 review): a test holding
        # the upload mid-POST — the passphrase answer's screen
        # resume must not cancel it.
        self.unlock_gate: asyncio.Event | None = None
        # The mint form's surface (#393): the scripted refusal a
        # failed mint raises (the daemon's own one-line shape), and
        # the gate a test holds a mint mid-flight on (the flight
        # guard's seam — None mints straight through).
        self.mint_refusal = (
            "msks: 409: * already has a placeholder named github_api"
        )
        self.mint_gate: asyncio.Event | None = None
        # The resize reply's omitted fields (#331): a daemon older
        # than a field answers without it, and the page keeps its
        # row's own value.
        self.resize_omit: set[str] = set()
        # The mounts editor's refusal (#620, part #624): the
        # scripted one-line error a refused save raises.
        self.mounts_refusal: str | None = None
        # The attached-mounts record (#756, #759): the set each
        # row's last start attached, the fake's model of the
        # daemon's attached_mounts column — empty until a start
        # writes it, and the pair with the row's mounts is the
        # pending story the reply's flag derives from.
        self.attached_mounts: dict[str, list[dict]] = {}
        # The booted-sizes record (#898): the sizes each row's
        # last start booted, the fake's model of the daemon's
        # booted_sizes column — empty until a start writes it,
        # and the pair with the row's own sizes is the pending
        # story the reply's flag derives from.
        self.booted_sizes: dict[str, dict] = {}
        # The published list's arch filter (#717): the scripted
        # /health document — None is a daemon predating the
        # machine field, and the filter steps aside.
        self.health_doc: dict | None = None
        # The proxies page's surface (#809): the daemon-wide rows,
        # the per-workspace rows, the recorded creates, and the
        # refusal a test arms on the add.
        self.proxy_rows: list[dict] = []
        self.proxy_calls: list[tuple] = []
        self.proxy_refusal: str | None = None
        self.proxy_removes: list[tuple] = []
        self.proxy_updates: list[tuple] = []
        # The detail strip's surface (#849): the capacity report's
        # per-workspace rows and the fetches the list's refresh
        # cadence makes against it.
        self.storage_rows: list[dict] = []
        self.storage_fetches = 0
        # The compact proxies line's fetches (#809): the workspace
        # page's backstop read, counted for the tests that arm a
        # refusal against it.
        self.proxies_fetches = 0
        # The bridge re-hold watch's surface (#1127): the session
        # policy the listing's watch reads, over a spawn the
        # tests record — the detached child never runs here.
        self.holder_spawns: list[str] = []

        def record_spawn(ws: str) -> bool:
            self.holder_spawns.append(ws)
            return True

        # The hand-advanced clock (#1127): the re-hold windows
        # read it, and the tests move it past them.
        self.holder_clock = HolderClock()
        self.reholder = ReHolder(spawn=record_spawn, clock=self.holder_clock)

    async def workspaces(self) -> list[dict]:
        self.fetches += 1
        if "workspaces" in self.fail:
            # The daemon-away shape (#904): the seam's reach
            # failure, the kind that drives the down marker.
            raise RestFailure("daemon away", reach=True)
        return [dict(r) for r in self.rows]

    async def storage(self) -> dict:
        """The capacity report (#849) — the detail strip's storage
        cell; recorded, and refused the way the daemon's would be
        when a test arms it."""
        self.storage_fetches += 1
        if "storage" in self.fail:
            raise RestFailure(self.refusal, reach=True)
        return {
            "state": {
                "total": 0,
                "used": 0,
                "free": 0,
                "pressure": "ok",
            },
            "workspaces": [dict(r) for r in self.storage_rows],
            "images": [],
        }

    def proxy_id(self) -> int:
        """The next proxy row's id — the daemon's own sequence,
        mirrored."""
        return 1 + len(self.proxy_rows) + len(self.proxy_removes)

    async def workspace_proxies(self, workspace_id: str) -> list[dict]:
        """One workspace's proxy rows (#809) — the page's scoped
        listing and the workspace page's compact line."""
        self.proxies_fetches += 1
        if "workspace-proxies" in self.fail:
            raise RestFailure(self.refusal, reach=True)
        return [
            dict(r)
            for r in self.proxy_rows
            if r["workspace_id"] == workspace_id
        ]

    async def create_proxy(self, workspace_id: str, body: dict) -> dict:
        """One proxy create (#809) — recorded; a refusal a test
        armed raises the way the daemon's would (the named 409
        among them), and a create that lands answers the row with
        its live status the way the daemon's does."""
        self.proxy_calls.append((workspace_id, dict(body)))
        if self.proxy_refusal is not None:
            raise RestFailure(f"msks: 409: {self.proxy_refusal}", reach=False)
        row = {
            "id": self.proxy_id(),
            "workspace_id": workspace_id,
            "status": "listening",
            "reason": None,
            **body,
        }
        self.proxy_rows.append(dict(row))
        return dict(row)

    async def update_proxy(
        self, workspace_id: str, proxy_id: int, body: dict
    ) -> dict:
        """One proxy update (#890) — recorded; a refusal a test
        armed raises the way the daemon's would, and an update
        that lands rewrites the row in every later listing."""
        self.proxy_updates.append((workspace_id, proxy_id, dict(body)))
        if self.proxy_refusal is not None:
            raise RestFailure(f"msks: 409: {self.proxy_refusal}", reach=False)
        if "proxy-update" in self.fail:
            raise RuntimeError(self.refusal)
        fresh = {
            "id": proxy_id,
            "workspace_id": workspace_id,
            "status": "listening",
            "reason": None,
            **body,
        }
        self.proxy_rows = [
            fresh
            if (r["workspace_id"], r["id"]) == (workspace_id, proxy_id)
            else r
            for r in self.proxy_rows
        ]
        return dict(fresh)

    async def remove_proxy(self, workspace_id: str, proxy_id: int) -> dict:
        """One proxy remove (#809) — recorded, the row gone from
        every later listing."""
        self.proxy_removes.append((workspace_id, proxy_id))
        if "proxy-remove" in self.fail:
            raise RuntimeError(self.refusal)
        self.proxy_rows = [
            r
            for r in self.proxy_rows
            if (r["workspace_id"], r["id"]) != (workspace_id, proxy_id)
        ]
        return {"id": proxy_id, "workspace_id": workspace_id, "removed": True}

    async def images(self) -> list[dict]:
        if "images" in self.fail:
            raise RuntimeError(self.refusal)
        return [dict(r) for r in self.images_rows]

    async def health(self) -> dict | None:
        """The /health document the arch filter keys on (#717) —
        scripted, never dialed, the data layer's own best-effort
        contract in miniature."""
        return self.health_doc

    async def remove_image(self, digest: str) -> dict:
        """The image page's delete (#571): recorded, the row gone
        from the catalog a reread answers; a refusal a test armed
        raises the way the daemon's would."""
        self.removed.append(digest)
        if self.remove_refusal is not None:
            raise RestFailure(self.remove_refusal, reach=False)
        self.images_rows = [
            row for row in self.images_rows if row["hash"] != digest
        ]
        return {"removed": digest}

    async def set_default_image(self, ref: str) -> dict:
        """The image page's default designation: recorded, the
        ``[default]`` flag moves to the named hash the way the
        daemon's pointer file moves it."""
        self.default_calls.append(ref)
        if self.default_refusal is not None:
            raise RestFailure(self.default_refusal, reach=False)
        for image in self.images_rows:
            image["default"] = image["hash"] == ref
        return {"hash": ref}

    async def import_image(self, source: str) -> dict:
        """The channel import (#565): recorded; a refusal a test
        armed raises the way the daemon's would."""
        self.import_calls.append(source)
        if self.import_refusal is not None:
            raise RestFailure(self.import_refusal, reach=False)
        return {
            "ref": "debian:13.6",
            "hash": "a" * 64,
            "name": "debian",
            "version": "13.6",
        }

    async def create_defaults(self) -> dict:
        if "defaults" in self.fail:
            raise RuntimeError(self.refusal)
        return dict(self.defaults)

    async def create(self, body: dict):
        self.calls.append(("create", body))
        if "create" in self.fail:
            raise RuntimeError(self.refusal)
        fresh = dict(row(id="new1", name=body.get("name"), status="created"))
        self.rows.append(fresh)
        return dict(fresh)

    async def clone(self, workspace_id: str, name: str) -> dict:
        """The clone POST (#773) — recorded; the reply is the new
        workspace's row, the row the page's outcome flash reads. A
        refusal a test armed raises the way the daemon's 409
        would."""
        self.calls.append(("clone", workspace_id, name))
        if "clone" in self.fail:
            raise RuntimeError(self.refusal)
        return {
            "id": "9a8b7c6d5e",
            "name": name,
            "status": "created",
        }

    async def rename(self, workspace_id: str, name: str) -> dict:
        """The rename POST (#1284) — recorded; the reply is the
        workspace's own row with its new label, the row the
        page's outcome flash reads. A refusal a test armed raises
        the way the daemon's 409 (a taken name) would."""
        self.calls.append(("rename", workspace_id, name))
        if "rename" in self.fail:
            raise RuntimeError(self.refusal)
        fresh = next(r for r in self.rows if r["id"] == workspace_id)
        fresh["name"] = name
        return dict(fresh)

    async def resize(self, workspace_id: str, body: dict) -> dict:
        """The resize POST (#331) — recorded; the reply carries the
        updated row with a ``changes`` list in the daemon's own
        vocabulary, so the outcome line's boot note reads the
        same as the CLI's."""
        self.calls.append(("resize", workspace_id, body))
        if "resize" in self.fail:
            raise RuntimeError(self.refusal)
        fresh = next(r for r in self.rows if r["id"] == workspace_id)
        changes = []
        for field, moved in (
            ("root_mib", "root grew to {value} MiB"),
            ("home_mib", "home grew to {value} MiB"),
            ("cpus", "cpus set to {value}"),
            ("mem_mib", "mem set to {value} MiB"),
        ):
            if field in self.resize_omit:
                # A daemon that predates the field cannot move it:
                # the stored row keeps its own value too, not only
                # the reply — otherwise the page's per-second
                # refresh lands the moved value mid-edit and the
                # defensive merge reads it as the row's own fact.
                continue
            if body.get(field) is not None and body[field] != fresh[field]:
                fresh[field] = body[field]
                changes.append(moved.format(value=body[field]))
        fresh["sizes_pending"] = self.pending_sizes(fresh)
        reply = {k: v for k, v in fresh.items() if k not in self.resize_omit}
        return {**reply, "changes": changes}

    def pending_sizes(self, row: dict) -> bool:
        """The row's sizes flag (#898), derived the way
        ``workspace_dict`` derives it: the row's deferred half
        (cpus, memory, root) against the sizes its last start
        booted — None until a start writes the record, so a
        never-started row stands pending the way a configured
        mount set does."""
        return {
            "cpus": row.get("cpus"),
            "mem_mib": row.get("mem_mib"),
            "root_mib": row.get("root_mib"),
        } != self.booted_sizes.get(row["id"])

    def pending_mounts(self, row: dict) -> bool:
        """The row's pending flag (#756, #759), derived the way
        ``workspace_dict`` derives it: the configured set against
        the set the row's last start attached, compared as sets
        through the daemon's own parser — order-insensitive, so
        a reorder-only save keeps the flag and a save that
        returns the attached shape clears it."""
        attached = self.attached_mounts.get(row["id"], [])
        return set(parse_mounts(row.get("mounts"))) != set(
            parse_mounts(attached)
        )

    async def set_mounts(self, workspace_id: str, mounts: list) -> dict:
        """The mounts exchange (#620, part #624): recorded, the
        row's mounts replaced; a refusal a test armed raises the
        way the daemon's would. The reply carries the pending
        flag the daemon derives (#756, #759): the configured set
        against the set the last start attached — never the list
        the row walked in with, so a re-add that returns the
        attached shape answers not pending and a reorder-only
        save keeps the flag where it stood."""
        self.calls.append(("set-mounts", workspace_id, mounts))
        if self.mounts_refusal is not None:
            raise RestFailure(self.mounts_refusal, reach=False)
        for row in self.rows:
            if row["id"] == workspace_id:
                row["mounts"] = [dict(m) for m in mounts]
                row["mounts_pending"] = self.pending_mounts(row)
                return dict(row)
        raise KeyError(workspace_id)

    async def start(self, workspace_id: str) -> dict:
        self.calls.append(("start", workspace_id))
        result = self.reply("start", {"id": workspace_id, "status": "running"})
        fresh = next(r for r in self.rows if r["id"] == workspace_id)
        fresh["status"] = "running"  # the daemon's row follows the boot
        # The attached snapshot lands with the running status
        # (#756, #759): the set this launch took — the configured
        # set minus the mounts the row's scripted issues name, the
        # daemon's healthy subset — and the served row carries the
        # flag the pair derives (a skipped mount stays pending
        # until the config and the row agree again).
        issues = fresh.get("mount_issues") or []
        self.attached_mounts[workspace_id] = [
            dict(mount)
            for mount in fresh.get("mounts") or []
            if not any(
                issue.get("host") == mount.get("host")
                and issue.get("guest") == mount.get("guest")
                for issue in issues
            )
        ]
        fresh["mounts_pending"] = self.pending_mounts(fresh)
        # The booted-sizes snapshot lands with the running status
        # (#898): the sizes this launch booted, and the served row
        # carries the flag the pair derives — a resize while
        # stopped stays pending until the next start reconciles
        # it.
        self.booted_sizes[workspace_id] = {
            "cpus": fresh.get("cpus"),
            "mem_mib": fresh.get("mem_mib"),
            "root_mib": fresh.get("root_mib"),
        }
        fresh["sizes_pending"] = self.pending_sizes(fresh)
        return result

    async def stop(self, workspace_id: str) -> dict:
        self.calls.append(("stop", workspace_id))
        result = self.reply("stop", {"id": workspace_id, "status": "stopped"})
        fresh = next(r for r in self.rows if r["id"] == workspace_id)
        fresh["status"] = "stopped"  # the daemon's row follows the shutdown
        return result

    async def remove(self, workspace_id: str) -> dict:
        self.calls.append(("remove", workspace_id))
        self.rows = [r for r in self.rows if r["id"] != workspace_id]
        # The row is gone; its attached snapshot goes with it, the
        # way the daemon's column dies with the row (#759) — a
        # later create of the same id starts unattached.
        self.attached_mounts.pop(workspace_id, None)
        return self.reply("remove", {})

    async def set_egress_mode(
        self, workspace_id: str, mode: str, *, confirm_empty: bool = False
    ) -> dict:
        """The policy PUT (#344) — recorded with its confirmation;
        the reply carries the fresh rules frame the daemon's real
        endpoint returns."""
        self.calls.append(("mode", workspace_id, mode, confirm_empty))
        return self.reply(
            "mode",
            {
                "workspace_id": workspace_id,
                "mode": mode,
                "allow_list": [],
                "allowed": [],
                "denied": [],
                "applied": True,
            },
        )

    async def decide(
        self, workspace_id: str, request_id: str, decision: str, duration: str
    ) -> dict:
        """The egress consent page's decide — recorded, the named
        refusal when it fails."""
        self.calls.append(("decide", workspace_id, request_id, decision))
        return self.reply("decide", {"request_id": request_id})

    async def revoke(self, workspace_id: str, request_id: str) -> dict:
        """The egress consent page's revoke — recorded, the named
        refusal when it fails."""
        self.calls.append(("revoke", workspace_id, request_id))
        return self.reply("revoke", {"request_id": request_id})

    async def secrets(self) -> list[dict]:
        """The placeholder listing (#390) — the same rows the
        daemon serves, no sentinels."""
        if "secrets" in self.fail:
            raise RuntimeError(self.refusal)
        return [dict(r) for r in self.secret_rows]

    async def secret(self, placeholder_id: int) -> dict:
        """The row's on-demand sentinel fetch (#440) — recorded;
        the reply carries the row the listing serves plus its
        sentinel (the daemon's per-row GET), never a value."""
        self.secret_calls.append(("show", placeholder_id))
        if "show-secret" in self.fail:
            raise RuntimeError(self.refusal)
        fresh = next(r for r in self.secret_rows if r["id"] == placeholder_id)
        reply = dict(fresh)
        reply["sentinel"] = (
            "mskssec2_" if not fresh["workspaces"] else "mskssec1_"
        ) + "t" * 43
        return reply

    async def revoke_secret(self, placeholder_id: int) -> dict:
        """The secrets page's revoke (#390) — recorded; the row
        leaves with the listing."""
        self.secret_calls.append(("revoke", placeholder_id))
        if "revoke-secret" in self.fail:
            raise RuntimeError(self.refusal)
        self.secret_rows = [
            r for r in self.secret_rows if r["id"] != placeholder_id
        ]
        return {"revoked": placeholder_id, "store_cleaned": True}

    async def renew_secret(self, placeholder_id: int, ttl_s: int) -> dict:
        """The secrets page's renew (#390) — recorded; the reply
        carries the extended row the daemon returns."""
        self.secret_calls.append(("renew", placeholder_id, ttl_s))
        if "renew-secret" in self.fail:
            raise RuntimeError(self.refusal)
        fresh = next(r for r in self.secret_rows if r["id"] == placeholder_id)
        fresh["expires_at"] = (
            datetime.now(UTC) + timedelta(seconds=ttl_s)
        ).isoformat()
        return dict(fresh)

    async def pending_secrets(self) -> list[dict]:
        """The pending ciphertext rows (#515) — the unlock flow's
        fetch, recorded like every exchange. The armed failure is
        the daemon-away reach shape (#904): the one whose
        recovery re-runs the start unlock (#920)."""
        self.pending_fetches += 1
        if self.pending_gate is not None:
            await self.pending_gate.wait()
        if "pending" in self.fail:
            raise RestFailure(self.refusal, reach=True)
        return [dict(r) for r in self.pending_rows]

    async def unlock_secrets(self, values: list[dict]) -> dict:
        """The unlock upload (#515) — recorded with its raw body;
        the reply names the rows the daemon accepted."""
        if self.unlock_gate is not None:
            await self.unlock_gate.wait()
        self.unlock_calls.append([dict(v) for v in values])
        if "unlock" in self.fail:
            raise RuntimeError(self.refusal)
        return {"unlocked": [v["placeholder_id"] for v in values]}

    async def secret_audit(self) -> list[dict]:
        """The recorded audit rows (#390), newest first — the
        daemon's own order."""
        if "secret-audit" in self.fail:
            raise RuntimeError(self.refusal)
        return [dict(r) for r in self.audit_rows]

    async def mint_secret(self, body: dict) -> dict:
        """The mint form's mint (#393) — recorded with its raw
        body (the value rides the record the way the wire does);
        the reply carries the row with its sentinel, never the
        value, and the row lands on the page's listing without
        it."""
        self.secret_calls.append(("mint", dict(body)))
        if self.mint_gate is not None:
            await self.mint_gate.wait()
        if "mint" in self.fail:
            raise RuntimeError(self.mint_refusal)
        sentinel = (
            "mskssec2_" if not body.get("workspaces") else "mskssec1_"
        ) + "s" * 43
        row = {
            "id": 99,
            "workspaces": sorted(body.get("workspaces") or []),
            "name": body["name"],
            "dests": list(body["dests"]),
            "created_at": "2030-01-02T03:04:05",
            "expires_at": None,
        }
        self.secret_rows.append(dict(row))
        return {**row, "sentinel": sentinel}

    def reply(self, verb: str, value):
        """The scripted reply; the named refusal when the verb fails."""
        if verb in self.fail:
            raise RuntimeError(self.refusal)
        return value


def make_app(
    data: FakeData | data_mod.TuiData, follow: TuiFollow | None = None
):
    """The app over a scripted data seam. A configured launcher
    keeps the shell row's enter on the window path (#562) — the
    tests that press keys beside it survive a queued enter landing
    on that row, and the default path would exit the tree."""
    follow = follow or TuiFollow()
    conf = SimpleNamespace(terminal_open_cmd=["kitty", "-e"])
    return MsksTuiApp(follow, data=data, conf=conf), follow


def stand_in_lookup(screen, factory) -> None:
    """Point a screen's widget lookup at a test stand-in: the
    page reads its widgets through the seam, and the stand-in
    answers the one widget the test shapes."""
    screen.query_one = factory


def scripted_listing(monkeypatch, frames: list[str]) -> FakeFactory:
    """Patch the listing's link to a scripted connection (#1019:
    the first connection carries the frames; later ones stay
    quiet). The suite's quiet default (conftest's
    ``quiet_listing_link``) sits beneath this patch."""
    factory = FakeFactory([FakeWS(frames), FakeWS([])])
    monkeypatch.setattr(
        main_screen_mod.MainScreen,
        "make_link",
        lambda self: main_screen_mod.ListingLink(
            self.refresh_rows, self.bridge_frame, ws_factory=factory
        ),
    )
    return factory


def scripted_link(monkeypatch, frames: list[str]) -> FakeFactory:
    """Patch the page's link to a scripted connection (the first
    connection carries the frames; later ones stay quiet)."""
    factory = FakeFactory([FakeWS(frames), FakeWS([])])
    monkeypatch.setattr(
        page_mod.screen,
        "DeciderLink",
        lambda ws_id: DeciderLink(
            ws_id, ws_factory=factory, reconnect_delays=(0.01, 0.01, 0.01)
        ),
    )
    return factory


def list_children(app) -> int:
    """The workspaces list's row count; -1 in a swap window."""
    try:
        rows = app.query_one("#rows")
    except Exception:
        return -1
    return sum(
        1 for child in rows.children if getattr(child, "workspace_id", None)
    )


def listing_settled(app) -> bool:
    """Whether the screen answers a focused row (#519, #1179):
    past a rebuild's swap window the list answers it, and inside
    the window the stand-in does (``swap_focus``), so this gate
    passes in both. The status line alone cannot gate a read: its
    0.5s timer reads ``len(self.rows)``, which the rebuild sets
    before it mounts the fresh list. A key or a selection message
    fired inside the window lands on the row the swap returns to;
    a real click cannot (no ``#rows`` is registered in the
    window's head). A test that needs the list itself reads
    ``swap_closed`` and ``rows_widget``."""
    return app.screen.focused_row() is not None


def swap_closed(app) -> bool:
    """Whether no rebuild's swap stands open (#1179): the screen
    holds no stand-in row."""
    return app.screen.swap_focus is None


def action_rows(app):
    """The page's action rows — the group caption rows (#752)
    excluded, so an index addresses the actions alone."""
    return [
        child
        for child in app.screen.query_one("#actions").children
        if "caption" not in child.classes
    ]


def action_children(app) -> int:
    """The workspace page's action count; -1 in a swap window."""
    try:
        return len(action_rows(app))
    except Exception:
        return -1


def page_actions(app):
    """The workspace page's action list; None in a swap window."""
    try:
        return app.screen.query_one("#actions")
    except Exception:
        return None


def action_text(app, index: int) -> str:
    """One action row's text; empty while its inner widget is
    still mounting."""
    try:
        return str(action_rows(app)[index].query_one(Static).content)
    except Exception:
        return ""


def status_text(app) -> str:
    return str(app.query_one("#status", Static).content)


def on_failure(app) -> bool:
    """Whether the failure panel stands on top (#426)."""
    return isinstance(app.screen, FailurePanel)


def failure_title(app) -> str:
    """The failure panel's title line; empty while it mounts."""
    try:
        return str(app.screen.query_one("#failure-title", Static).content)
    except Exception:
        return ""


def failure_detail(app) -> str:
    """The failure panel's body — the daemon's refusal; empty
    while it mounts."""
    try:
        return str(app.screen.query_one("#failure-detail", Static).content)
    except Exception:
        return ""


def close_focused(app) -> bool:
    """Whether the failure panel's Close button holds the focus
    (#449): false while the pushed panel is still composing
    (NoMatches on the query) and until its on_mount focus move
    lands on the pump."""
    try:
        return app.focused is app.screen.query_one("#do-close", Button)
    except Exception:
        return False


def row_text(app, index: int) -> str:
    """One listing row's text; empty while its inner widget is
    still mounting (the compose stream lags the row count)."""
    try:
        return str(
            app.query_one("#rows").children[index].query_one(Static).content
        )
    except Exception:
        return ""


def detail_text(app) -> str:
    """The detail strip's text (#849): the focused row's quick
    facts under the rows; empty while the listing still mounts."""
    try:
        return str(app.query_one("#detail", Static).content)
    except Exception:
        return ""


def consent_text(app) -> str:
    """The consent line's text; empty while the page still mounts."""
    try:
        return str(app.screen.query_one("#consent", Static).content)
    except Exception:
        return ""


def header_text(app) -> str:
    """The header's name line; empty while the page still mounts."""
    try:
        return str(app.screen.query_one("#header", Static).content)
    except Exception:
        return ""


def meta_text(app) -> str:
    """The header's muted meta line; empty while the page still
    mounts."""
    try:
        return str(app.screen.query_one("#header-meta", Static).content)
    except Exception:
        return ""


def on_main(app) -> bool:
    return isinstance(app.screen, MainScreen)


def on_page(app) -> bool:
    return isinstance(app.screen, WorkspaceScreen)


def on_consent(app) -> bool:
    from msks.client.tui.consent_ui import ConsentPage

    return isinstance(app.screen, ConsentPage)


async def open_page(pilot, app) -> WorkspaceScreen:
    """Enter on the list's first row opens the workspace page."""
    await wait_for(lambda: list_children(app) >= 1)
    await press_until(pilot, "enter", lambda: on_page(app))
    return app.screen


async def open_quietly(pilot, app) -> None:
    """Open the page with one enter at a time, each press given
    its own window — a tight retry loop can queue a second enter
    that lands on the page (or, after a later close, on the
    emptied list), while a bare press inside a swap window
    no-ops."""
    await wait_for(lambda: list_children(app) >= 1)
    while not on_page(app):
        await pilot.press("enter")
        try:
            await wait_for(lambda: on_page(app), timeout=1.0)
        except AssertionError:
            continue  # the press fell in a swap window


# -- the workspaces list --------------------------------------------------


def test_meta_fields_prefer_the_image_reference() -> None:
    """#523: the image cell reads the catalog reference — the
    ``name:version`` an operator can act on — and falls back to
    the digest only when the catalog cannot resolve it; the
    reference's version tail survives the clip."""
    from msks.client.tui.detail import META_IMAGE_W, meta_fields

    ref = meta_fields({"id": "ws1", "image_ref": "debian:13"})
    assert ref[1] == "debian:13"
    unresolvable = meta_fields({"id": "ws1", "image_hash": "a" * 64})
    assert len(unresolvable[1]) == META_IMAGE_W  # the digest clip
    assert "…" in unresolvable[1]
    long_ref = meta_fields(
        {"id": "ws1", "image_ref": "ghcr.internal.example/debian:13"}
    )
    assert long_ref[1].startswith("ghcr")
    assert long_ref[1].endswith(":13")
    bare = meta_fields({"id": "ws1"})
    assert bare[1] == "-"


async def test_the_list_rows_open_pages_and_return(monkeypatch) -> None:
    scripted_link(monkeypatch, [])
    data = FakeData([row(), row(id="ws-b", name="beta")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))
        assert "beta" in row_text(app, 1)
        await wait_for(lambda: "2 workspaces" in status_text(app))
        page = await open_page(pilot, app)
        assert WS in meta_text(app)
        # The header's meta line carries the absolute created date
        # (#350) — the fact the list's column reads relative.
        assert "created 2026-01-02" in meta_text(app)
        assert page.link is not None
        # Returning to the list refreshes it (the page's actions may
        # have moved the workspace's status).
        fetches = data.fetches
        await pilot.press("escape")
        await wait_for(lambda: on_main(app) and data.fetches > fetches)


async def test_a_refresh_keeps_the_focused_workspace_row() -> None:
    """A refresh keeps the focused row by its key — the consent
    queue's rebuild rule, carried to the listing — and an
    unchanged listing keeps its own list (#470 L2): the standing
    interval refresh repaints nothing while the daemon serves the
    same rows, whatever order it serves them in, so focus never
    blips; a changed listing swaps in a fresh list with the
    focused row restored."""
    data = FakeData(
        [
            {**row(), "created_at": "2026-01-01T00:00:00"},
            {
                **row(id="ws-b", name="beta"),
                "created_at": "2026-01-03T00:00:00",
            },
        ]
    )
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 2)
        before = app.query_one("#rows")

        def focused_key():
            """The standing list's highlighted row key, or None."""
            child = before.highlighted_child
            return getattr(child, "row_key", None) if child else None

        # The walk onto ws-b converges from either startup order
        # (#811). A fast runner captures the list before the
        # startup queue settles: presses swallow while nothing
        # owns the focus (the screen carries no down binding),
        # and the mount itself sets the initial highlight, ws-b.
        # The down-loop's check reads that highlight and fails —
        # its target is ws-a — and the loop presses on until the
        # rebuild's focus call lands and a real press steps to
        # ws-a. A starved runner drains the queue first: the list
        # owns the focus and that same initial highlight stands,
        # so a lone down-press steps PAST ws-b onto ws-a, where
        # the bottom edge sticks and no later down can return.
        # The walk crosses to the second row and back — a path
        # that lands on ws-b from either start.
        await press_until(
            pilot, "down", lambda: focused_key() == ("workspace", "ws-a")
        )
        await press_until(
            pilot, "up", lambda: focused_key() == ("workspace", "ws-b")
        )
        # An unchanged listing keeps its list — the daemon serves
        # oldest-first and the display is newest-first, so the
        # skip reads in the display order or never fires: the
        # refresh takes no swap, and the focus stands where it
        # was.
        await pilot.press("r")
        await wait_for(lambda: data.fetches >= 2)  # the refresh ran
        await pilot.pause()
        assert app.query_one("#rows") is before
        assert focused_key() == ("workspace", "ws-b")

        # A changed listing swaps in a fresh list, the focused row
        # kept by its key.
        data.rows.append(
            {
                **row(id="ws-c", name="gamma"),
                "created_at": "2026-02-01T00:00:00",
            }
        )
        await pilot.press("r")

        def fresh():
            """The rebuilt list, or None before the swap lands."""
            rows = app.screen.query("#rows")
            return rows[0] if rows else None

        await wait_for(lambda: fresh() is not None and fresh() is not before)
        await wait_for(
            lambda: fresh().highlighted_child.row_key == ("workspace", "ws-b")
        )
        await wait_for(lambda: list_children(app) == 3)


async def test_the_detail_strip_pins_the_focused_rows_facts() -> None:
    """The detail strip at the listing's bottom (#849): the
    focused row's quick facts — the identity (the id bare) on the
    first line, the topology, the mounts marker, and the storage
    the capacity report charges on the second — painted from the
    standing rows and the storage cache, so a selection move
    changes the strip with no roundtrip. The strip stands pinned
    at the box's bottom, its lines inside the 80-column frame."""
    data = FakeData([mounted_row(), row(id="ws-b", name="beta")])
    data.storage_rows = [
        {
            "id": WS,
            "name": "alpha",
            "root_mib": 10240,
            "home_mib": 20480,
            "root_bytes": 2 * 1024**3,
            "home_bytes": 1181116006,
        },
        {
            "id": "ws-b",
            "name": "beta",
            "root_mib": 10240,
            "home_mib": 20480,
            "root_bytes": 512 * 1024**2,
            "home_bytes": 0,
        },
    ]
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(lambda: "storage 3.1G" in detail_text(app))
        await pilot.pause()
        text = detail_text(app)
        assert " alpha · id ws-a" in text
        assert f"image {rows_mod.clip('a' * 64, detail_mod.META_IMAGE_W)}" in (
            text
        )
        assert "egress interactive" in text
        assert "cpu 2" in text
        assert "mem 8G" in text
        assert "mounts ✗1" in text
        first, second = text.split("\n")
        assert cell_len(first) <= 78
        assert cell_len(second) <= 78
        # The strip stands pinned at the listing's bottom: the
        # rows fill the box above it, down to the strip's top.
        rows = app.query_one("#rows")
        strip = app.query_one("#detail", Static)
        listing = app.query_one("#listing")
        assert strip.display
        assert strip.region.y == rows.region.y + rows.region.height
        assert (
            strip.region.y + strip.region.height
            == listing.region.y + listing.region.height - 1
        )
        # A selection move repaints from the cache — no roundtrip.
        fetches = data.storage_fetches
        await press_until(
            pilot, "down", lambda: " beta · id ws-b" in detail_text(app)
        )
        text = detail_text(app)
        assert "storage 512M" in text
        assert "✗" not in text
        assert data.storage_fetches == fetches


async def test_a_long_list_keeps_the_strip_on_screen() -> None:
    """A list longer than the screen scrolls inside the rows the
    box holds (#849): the strip stays pinned at the box's bottom
    above its border, and the arrows keep their meaning — up from
    the first row keeps the focus on the list, and the
    display-only strip never traps it."""
    data = FakeData([row(id=f"ws-{i}", name=f"ws{i}") for i in range(30)])
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(lambda: list_children(app) == 30)
        await wait_for(lambda: " id ws-0" in detail_text(app))
        await pilot.pause()
        rows = app.query_one("#rows")
        strip = app.query_one("#detail", Static)
        listing = app.query_one("#listing")
        assert strip.display
        assert strip.region.y == rows.region.y + rows.region.height
        assert (
            strip.region.y + strip.region.height
            == listing.region.y + listing.region.height - 1
        )
        # Up from the first row stays on the list — the header
        # area takes no focus, and neither does the strip.
        await pilot.press("up")
        assert app.focused is rows
        # The walk still scrolls the list, the strip keeps its
        # place at the bottom, and the walk reaches the fleet.
        for _ in range(25):
            await pilot.press("down")
        await pilot.pause()
        assert rows.scroll_offset.y > 0
        assert strip.region.y == rows.region.y + rows.region.height


async def test_the_detail_strip_hides_on_an_empty_list() -> None:
    """The strip hides while no row stands (#849): the empty
    state owns the space under the header."""
    data = FakeData([])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(
            lambda: (
                "No workspaces" in str(app.query_one("#empty", Static).content)
            )
        )
        assert not app.query_one("#detail", Static).display


async def test_the_empty_state_never_stands_over_a_visible_strip() -> None:
    """#1179 (the fourth flake's shape): the strip starts hidden.
    The status line paints the empty state on its own timer and
    on a failing refresh, both before any paint of the strip — a
    strip visible beside ``No workspaces`` was a blank two-line
    box, and the bare assert after the wait read it. The timer's
    paint stands before the first flight lands, and neither the
    landing nor a failing refresh shows the strip: no row stands
    focused on either side."""
    gate = asyncio.Event()

    class GatedData(FakeData):
        async def workspaces(self) -> list[dict]:
            await gate.wait()
            return await super().workspaces()

    data = GatedData([])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: on_main(app))
        screen = app.screen
        strip = app.query_one("#detail", Static)
        assert not strip.display
        screen.sync_status()  # the status timer's paint, before the landing
        assert "No workspaces" in str(app.query_one("#empty", Static).content)
        assert not strip.display
        gate.set()
        await wait_for(lambda: screen.rows_widget() is not None)
        await startup_quiet(pilot, app)
        assert not strip.display
        # A failing refresh paints the status line alone: the strip
        # stays hidden behind the empty state.
        data.fail.add("workspaces")
        screen.action_refresh()
        await wait_for(lambda: "listing failed" in status_text(app))
        await startup_quiet(pilot, app)
        assert not strip.display


async def startup_quiet(pilot, app) -> None:
    """The listing's startup pokes settled (#1019): the mount's
    deferred read and the link's connect poke have both run — a
    pump cycle between two quiet reads surfaces any straggler
    the first read raced (the deferred callback can land after
    the first paint under a traced, loaded runner)."""
    screen = app.screen

    def quiet() -> bool:
        return (
            screen.link is not None
            and screen.link.state == link_mod.CONNECTED
            and not screen.rows_loading
            and not screen.rows_pending
        )

    await wait_for(quiet)
    await pilot.pause()
    await pilot.pause()
    await wait_for(quiet)


async def test_the_listing_counts_open_shells() -> None:
    """The listing lands the host's open shells on the rows (#858
    over #1019): the session records a live `msks ssh` writes —
    under the suite's isolated state root — paint the row's `»N`
    marker and the strip's shells fact on the listing's refresh,
    and a session's clean close takes the marker with it on the
    local watch alone — the client-side records repaint the row
    with no daemon read behind them."""
    from msks.client import sshsessions

    record = sshsessions.record_path(WS, 4242)
    sshsessions.write_record(
        record, WS, 4242, "f8x2n", sshsessions.clock_now()
    )
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "»1" in row_text(app, 0))
        assert "»1 stopped" in row_text(app, 0)
        await wait_for(lambda: "shells »1" in detail_text(app))
        # The startup pokes have settled before the close is
        # watched.
        await startup_quiet(pilot, app)
        # The session closes: the record unlinks at once, and the
        # local watch repaints the row without its marker — an
        # unchanged daemon row, no refresh, no daemon read.
        sshsessions.remove_record(record)
        fetches = data.fetches
        await wait_for(lambda: "»" not in row_text(app, 0))
        await wait_for(lambda: "shells" not in detail_text(app))
        await pilot.pause()
        assert data.fetches == fetches
        assert "stopped" in row_text(app, 0)


async def test_a_refresh_with_standing_rows_updates_the_storage() -> None:
    """An unchanged listing still takes the fresh figures (#849,
    review): the rebuild's skip keeps the rows and the focus, and
    the strip repaints from the new cache — the storage the
    daemon reports moves with the workspace's own writes, not
    only with its row."""
    data = FakeData([row()])
    data.storage_rows = [
        {
            "id": WS,
            "name": "alpha",
            "root_mib": 10240,
            "home_mib": 20480,
            "root_bytes": 0,
            "home_bytes": 0,
        }
    ]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "storage 0K" in detail_text(app))
        data.storage_rows[0]["root_bytes"] = 2 * 1024**3
        data.storage_rows[0]["home_bytes"] = 1181116006
        await pilot.press("r")
        await wait_for(lambda: "storage 3.1G" in detail_text(app))
        # The standing list kept its place: no swap, one row.
        await wait_for(lambda: data.fetches >= 2)
        await pilot.pause()
        assert list_children(app) == 1


async def test_a_storage_report_that_will_not_come_keeps_the_dash() -> None:
    """A refused capacity report keeps the strip standing
    (#849): the storage cell reads its honest dash, the row's own
    facts still paint, and no flash answers for the strip — the
    listing reports its own failures, and the strip is a detail
    beside it."""
    data = FakeData([row()])
    data.fail.add("storage")
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: list_children(app) == 1)
        await wait_for(lambda: data.storage_fetches >= 1)
        await wait_for(lambda: " alpha · id ws-a" in detail_text(app))
        assert "storage -" in detail_text(app)
        assert "listing failed" not in status_text(app)


async def test_a_report_that_answers_another_shape_keeps_the_strip(
    monkeypatch,
) -> None:
    """A capacity report from a daemon predating the per-row
    fields (#849, #908 review): the strip keeps its standing
    figures and its honest dash, and the listing's own refresh
    keeps running beside it — the shape skew is the strip's
    silence, never the listing's stall."""
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    data.storage_rows = [{"id": WS}]  # the row predates the fields
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 1)
        await wait_for(lambda: data.storage_fetches >= 1)
        await wait_for(lambda: " alpha · id ws-a" in detail_text(app))
        assert "storage -" in detail_text(app)
        assert "listing failed" not in status_text(app)
        # The listing's refresh keeps landing after the skew read.
        await pilot.pause()
        assert list_children(app) == 1


async def test_start_stop_and_remove_from_the_list(monkeypatch) -> None:
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 1)
        await press_until(pilot, "s", lambda: data.calls == [("start", WS)])
        await wait_for(lambda: "alpha running" in status_text(app))
        await press_until(pilot, "S", lambda: ("stop", WS) in data.calls)
        await wait_for(lambda: "alpha stopped" in status_text(app))
        # D asks; y answers; the row leaves with the listing.
        await pilot.press("D")
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("y")
        await wait_for(lambda: ("remove", WS) in data.calls)
        await wait_for(lambda: list_children(app) == 0)
        assert "alpha deleted" in status_text(app)
        assert "No workspaces" in str(app.query_one("#empty", Static).content)
        # The empty state replaces the header row (#347).
        assert not app.query_one("#columns", Static).display


async def test_a_listing_failure_flashes() -> None:
    data = FakeData([])
    data.fail.add("workspaces")
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "listing failed" in status_text(app))
        await pilot.pause()


async def test_the_tree_stands_while_the_daemon_is_away(
    monkeypatch,
) -> None:
    """#904: a daemon that answers nothing quits neither the tree
    nor the loop. The REST seam's one-line exits (the reach
    refusal the CLI prints) arrive through the listing's gather
    children, and a SystemExit escaping a task ends the whole
    event loop however the awaiting screen guards — the seam
    carries them as RestFailure, the first failure flashes, and
    the marker stands on the status line until the daemon
    answers again."""
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:9660")
    monkeypatch.setenv("MSKSC_TOKEN", "t" * 32)

    def dead(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("all attempts refused")

    data = data_mod.TuiData(transport=httpx.MockTransport(dead))
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "listing failed" in status_text(app))
        assert "cannot reach" in status_text(app)
        # The standing default line carries the down marker once
        # the flash's window lapses (the 0.5s interval repaints
        # it); the tree is standing, not exiting.
        app.flash_line.until = 0.0
        await pilot.pause(1.0)
        assert "daemon down — retrying" in status_text(app)
        assert app.is_running


async def test_the_daemon_down_marker_recovers(monkeypatch) -> None:
    """#904: the marker leaves and the recovery flashes once when
    a refresh answers again; a failure that finds the marker
    already standing stays quiet — the marker is the state, the
    same line every tick is noise beside it."""
    scripted_link(monkeypatch, [])
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:8660")
    data = FakeData([row()])
    data.fail.add("workspaces")
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "listing failed" in status_text(app))
        # A second failing refresh: no new flash, the marker is
        # the standing state on the default line.
        app.flash_line.until = 0.0
        app.screen.action_refresh()
        await wait_for(lambda: "daemon down — retrying" in status_text(app))
        assert "listing failed" not in status_text(app)
        # The daemon answers again: the marker leaves, the rows
        # return, and the recovery flashes once.
        data.fail.discard("workspaces")
        app.screen.action_refresh()
        await wait_for(
            lambda: "daemon back — listing resumed" in status_text(app)
        )
        app.flash_line.until = 0.0
        await wait_for(lambda: "daemon down" not in status_text(app))
        assert list_children(app) == 1


async def test_a_refusal_owns_no_marker(monkeypatch) -> None:
    """#904: a daemon that answers with a refusal is answering —
    the refusal flashes on every failing tick (the listing's own
    report, no quieter for repeating) and the down marker never
    stands; a refusal that lands while an outage's marker stands
    clears it, the refusal's own flash naming the new state."""
    scripted_link(monkeypatch, [])
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:8660")
    data = FakeData([row()])
    data.fail.add("workspaces")
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(
            lambda: "listing failed: daemon away" in status_text(app)
        )
        app.flash_line.until = 0.0
        app.screen.action_refresh()
        await wait_for(lambda: "daemon down — retrying" in status_text(app))

        # The daemon answers, but with a refusal.
        async def refused() -> list[dict]:
            raise RestFailure("msks: 401: token refused", reach=False)

        data.workspaces = refused
        app.screen.action_refresh()
        await wait_for(
            lambda: (
                "listing failed: msks: 401: token refused" in status_text(app)
            )
        )
        app.flash_line.until = 0.0
        await wait_for(lambda: "daemon down" not in status_text(app))
        assert not app.screen.daemon_down
        # The refusal keeps flashing every failing tick — the
        # listing's standing report, not a state.
        app.screen.action_refresh()
        await wait_for(
            lambda: (
                "listing failed: msks: 401: token refused" in status_text(app)
            )
        )
        assert "daemon down" not in status_text(app)


async def test_the_rest_seam_carries_the_exit_contract_failures(
    monkeypatch,
) -> None:
    """#904: every TuiData call routes through the one door that
    carries the seam's exit-contract failures as RestFailure —
    the unreachable line and the HTTP refusal alike — with the
    message the CLI prints, so a screen's guard flashes it and
    the tree stands. The failure's kind rides with it: an
    unanswered dial is a reach failure, an HTTP refusal is not —
    the daemon is answering — and the listing's down marker
    states only the outage."""
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:9660")
    monkeypatch.setenv("MSKSC_TOKEN", "t" * 32)

    def dead(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("all attempts refused")

    data = data_mod.TuiData(transport=httpx.MockTransport(dead))
    with pytest.raises(RestFailure) as reached:
        await data.workspaces()
    assert "cannot reach https://127.0.0.1:9660" in str(reached.value)
    assert reached.value.reach

    def refused(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": "workspace is running"})

    data = data_mod.TuiData(transport=httpx.MockTransport(refused))
    with pytest.raises(RestFailure) as conflict:
        await data.stop("ws-1")
    assert "409" in str(conflict.value)
    assert "workspace is running" in str(conflict.value)
    assert not conflict.value.reach
    # A healthy call passes the door untouched.
    serving = data_mod.TuiData(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=[])
        )
    )
    assert await serving.workspaces() == []


async def test_keys_without_a_focused_row_flash() -> None:
    data = FakeData([])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 0)
        await pilot.press("s")
        await wait_for(lambda: "no workspace focused" in status_text(app))
        # Enter's own guard: the priority binding reaches the page
        # opener with no row focused, and it answers the same flash
        # (#309) — its lines' one deterministic cover.
        await pilot.press("enter")
        await wait_for(lambda: "no workspace focused" in status_text(app))
        await pilot.press("D")
        await pilot.pause()
        assert "remove" not in [call[0] for call in data.calls]


async def test_ctrl_c_names_the_quit_key_instead_of_exiting(
    monkeypatch,
) -> None:
    # (#442) A bare Ctrl+C keeps the client running: Textual's own
    # binding answers it with a notification naming the quit key,
    # and the tree adds no binding of its own over it.
    notes: list[str] = []
    monkeypatch.setattr(
        main_app.MsksTuiApp,
        "notify",
        lambda self, message, **kw: notes.append(message),
    )
    scripted_link(monkeypatch, [])
    app, _ = make_app(FakeData([row()]))
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 1)
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert app.return_code is None
        assert notes and "quit the app" in notes[0]


async def test_ctrl_c_keeps_the_form_fields_copy_shortcut(
    monkeypatch,
) -> None:
    # (#442) Over a form field the focused Input keeps Ctrl+C as
    # its own copy shortcut — the key reaches no quit path, and
    # the copy itself runs (pinned on the Input's own action).
    copies: list[object] = []
    monkeypatch.setattr(Input, "action_copy", lambda self: copies.append(self))
    data = FakeData([])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 0)
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        assert app.focused is not None
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert len(copies) == 1
        assert app.return_code is None


async def test_ctrl_c_over_the_consent_page_names_the_quit_key(
    monkeypatch,
) -> None:
    # (#442 over #454) The consent page is one of the tree's own
    # screens (the modal panel it replaced cut the App's ctrl+c
    # binding; a full-screen page does not): the key answers with
    # the notification naming the quit key, copies nothing, and
    # exits nothing.
    notes: list[str] = []
    monkeypatch.setattr(
        main_app.MsksTuiApp,
        "notify",
        lambda self, message, **kw: notes.append(message),
    )
    scripted_link(monkeypatch, [rules_frame()])
    app, _ = make_app(FakeData([row()]))
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await press_until(pilot, "e", lambda: on_consent(app))
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert notes and "quit the app" in notes[0]
        assert app.return_code is None


async def test_ctrl_q_quits_the_tree(monkeypatch) -> None:
    # (#442) Textual's own priority binding carries the exit from
    # every screen, the same clean exit q takes at the list.
    scripted_link(monkeypatch, [])
    app, _ = make_app(FakeData([row()]))
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 1)
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert app.return_code == 0


async def test_ctrl_q_quits_from_a_workspace_page(monkeypatch) -> None:
    scripted_link(monkeypatch, [])
    app, _ = make_app(FakeData([row()]))
    async with app.run_test() as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))
        await open_page(pilot, app)
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert app.return_code == 0


async def test_ctrl_q_quits_over_a_form_input() -> None:
    # The exit stands over the create form's focused Input too —
    # Textual's binding is priority, so the field never sees it.
    data = FakeData([])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 0)
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        assert app.focused is not None
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert app.return_code == 0


async def test_ctrl_q_quits_over_the_consent_page(monkeypatch) -> None:
    # The exit stands over a stacked page; the egress consent
    # page over an open workspace page is that page. Open it with
    # e, and Ctrl+Q still takes the whole client down.
    scripted_link(monkeypatch, [rules_frame()])
    app, _ = make_app(FakeData([row()]))
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await press_until(pilot, "e", lambda: on_consent(app))
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert app.return_code == 0


# -- Ctrl+Shift+C: the terminal's own gesture (#437) -----------------------


def test_the_tui_leaves_the_kitty_keyboard_protocol_off(monkeypatch) -> None:
    """(#437) The tree asks the terminal for no kitty keyboard
    protocol: textual's default would deliver every key to the
    app and take the terminal's own Ctrl+Shift+C copy away. The
    package init sets the flag before textual reads it, and an
    operator's explicit choice stays authoritative."""
    import importlib

    import msks.client.tui as tui_pkg

    assert os.environ.get("TEXTUAL_DISABLE_KITTY_KEY") == "1"
    monkeypatch.setenv("TEXTUAL_DISABLE_KITTY_KEY", "0")
    importlib.reload(tui_pkg)
    assert os.environ["TEXTUAL_DISABLE_KITTY_KEY"] == "0"


async def test_ctrl_shift_c_reaches_no_binding_and_the_tree_keeps_running(
    monkeypatch,
) -> None:
    """(#437) The tree handles no Ctrl+Shift+C itself: no binding
    answers the key — the terminal's own shortcut owns the gesture
    — and the tree keeps running when one arrives anyway (a
    terminal that speaks the kitty protocol against the flag
    delivers the key separately)."""
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))
        assert "ctrl+shift+c" not in app.screen.active_bindings
        await pilot.press("ctrl+shift+c")
        await pilot.pause()
        assert app.return_code is None


def test_the_create_form_hint_restates_the_vcpu_default() -> None:
    """The vcpus hint restates the daemon's create default by
    hand (the client cannot import the daemon's schema to derive
    it), so the literal cell is pinned: a default change that
    misses the form's restatement fails here, not on the
    rendered form."""
    hints = {field: hint for field, _label, hint in FORM_FIELDS}
    assert hints["cpus"] == "default 4"


async def test_the_create_form_posts_and_the_list_refreshes() -> None:
    data = FakeData([])
    # A default image the daemon resolves (#1531): the bare
    # create lands on it.
    data.images_rows = [catalog_row()]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 0)
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        screen.query_one("#field-name", Input).value = "brand-new"
        screen.query_one("#field-cpus", Input).value = "4"
        screen.submit()
        await wait_for(lambda: data.calls and data.calls[0][0] == "create")
        body = data.calls[0][1]
        assert body == {"name": "brand-new", "cpus": 4}
        await wait_for(lambda: "created brand-new" in status_text(app))
        await wait_for(lambda: list_children(app) == 1)


async def test_the_create_form_refuses_local_junk() -> None:
    data = FakeData([])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        # A name outside the grammar stays home with the rename
        # path's own note (#1530) — the daemon's 422 never happens.
        screen.query_one("#field-name", Input).value = "Pi"
        screen.submit()
        await pilot.pause()
        note = str(screen.query_one("#form-note", Static).content)
        assert "lowercase letters, digits, and hyphens" in note
        assert data.calls == []
        screen.query_one("#field-name", Input).value = "brand-new"
        screen.query_one("#field-cpus", Input).value = "four"
        screen.submit()
        await pilot.pause()
        note = str(screen.query_one("#form-note", Static).content)
        assert "whole number" in note
        assert data.calls == []
        # A nameless body stays home too.
        screen.query_one("#field-cpus", Input).value = ""
        screen.query_one("#field-name", Input).value = ""
        screen.submit()
        await pilot.pause()
        assert "a workspace name is required" in str(
            screen.query_one("#form-note", Static).content
        )
        assert data.calls == []
        # Escape cancels: no exchange, no create.
        await pilot.press("escape")
        await wait_for(lambda: on_main(app))
        assert data.calls == []


async def test_the_create_form_refuses_a_bare_create_with_no_default() -> None:
    """The bare-create refusal (#1531): a create that picks no
    image needs a default the daemon can resolve. An empty
    catalog keeps the create home with the note naming the
    images page; several images with none designated keep it
    home with the note naming the pick."""
    data = FakeData([])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        await wait_for(lambda: screen.image_rows is not None)
        screen.query_one("#field-name", Input).value = "brand-new"
        screen.submit()
        await pilot.pause()
        note = str(screen.query_one("#form-note", Static).content)
        assert "the catalog holds no image" in note
        assert data.calls == []
        # Several images, none designated: the same bare create,
        # the note naming the pick instead of the import.
        await pilot.press("escape")
        await wait_for(lambda: on_main(app))
        data.images_rows = [
            catalog_row(ref="debian:13.6", digest="a" * 64, default=False),
            catalog_row(ref="fedora:41", digest="b" * 64, default=False),
        ]
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        await wait_for(lambda: screen.image_rows is not None)
        screen.query_one("#field-name", Input).value = "brand-new"
        screen.submit()
        await pilot.pause()
        assert "no image is the default" in str(
            screen.query_one("#form-note", Static).content
        )
        assert data.calls == []
        await pilot.press("escape")
        await wait_for(lambda: on_main(app))


async def test_the_create_form_flashes_an_unconfigured_identity(
    monkeypatch,
) -> None:
    """An unconfigured client refuses the create (#486): the form's
    own identity resolution (the real core, a real TuiData) raises
    before any exchange, and the failure panel carries the refusal
    line — the TUI surface of the one-line error the CLI prints."""
    import httpx
    from msks.client.tui import data as data_mod

    monkeypatch.setenv("MSKSC_URL", "https://api.test")
    monkeypatch.setenv("MSKSC_TOKEN", "tok")
    monkeypatch.delenv("MSKSC_IDENTITY_FILE", raising=False)
    asked: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == (
            "/api/v1/workspaces"
        ):
            return httpx.Response(200, json=[])
        if request.method == "GET" and request.url.path == ("/api/v1/images"):
            # A default image the daemon resolves (#1531): the
            # bare create flies, the identity refusal is what the
            # panel carries.
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "debian-13",
                        "version": "2026.01",
                        "hash": "a" * 64,
                        "default": True,
                        "imported": "2026-10-18T13:00:00",
                    }
                ],
            )
        if request.method == "GET" and request.url.path == (
            "/api/v1/create-defaults"
        ):
            return httpx.Response(
                200, json={"root_mib": 10240, "home_mib": 20480}
            )
        if request.method == "GET":
            return httpx.Response(200, json=[])
        return httpx.Response(201, json={"id": "ws1"})

    data = data_mod.TuiData(transport=httpx.MockTransport(handler))
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        screen.query_one("#field-name", Input).value = "brand-new"
        screen.submit()
        await pilot.pause()
        await wait_for(lambda: type(app.screen).__name__ == "FailurePanel")
        panel = str(app.screen.query_one("#failure-detail", Static).content)
        assert "no identity configured" in panel
        assert "MSKSC_IDENTITY_FILE" in panel
        # The startup reads (the rows and form-default fetches) are
        # the only traffic: the create itself never left the client.
        assert all(method != "POST" for method, _path in asked)
        await pilot.press("escape")
        await wait_for(lambda: on_main(app))


async def test_the_create_form_plants_the_configured_pubkey_file(
    monkeypatch,
    tmp_path,
) -> None:
    """A pubkey_file configured (#495): the form's create — the
    real core, a real TuiData — posts the named public line as the
    identity and reads no private material at all. The encrypted
    private half sits configured beside it (identity_file set):
    pubkey_file outranks it, so its refusal never fires and the
    create lands."""
    import httpx
    from testkeys import encrypted, mint

    pem, public = mint("ed25519")
    pub = tmp_path / "id.pub"
    pub.write_text(f"{public} me@host\n")
    locked = tmp_path / "id"
    locked.write_text(encrypted(pem))
    monkeypatch.setenv("MSKSC_URL", "https://api.test")
    monkeypatch.setenv("MSKSC_TOKEN", "tok")
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(locked))
    monkeypatch.setenv("MSKSC_PUBKEY_FILE", str(pub))
    posted: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == (
            "/api/v1/workspaces"
        ):
            posted.append(json.loads(request.content))
            return httpx.Response(
                201, json={"id": "ws1", "name": "n", "status": "created"}
            )
        if request.method == "GET" and request.url.path == ("/api/v1/images"):
            # A default image the daemon resolves (#1531): the
            # bare create flies to the POST the test reads.
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "debian-13",
                        "version": "2026.01",
                        "hash": "a" * 64,
                        "default": True,
                        "imported": "2026-10-18T13:00:00",
                    }
                ],
            )
        if request.method == "GET" and request.url.path == (
            "/api/v1/create-defaults"
        ):
            return httpx.Response(
                200, json={"root_mib": 10240, "home_mib": 20480}
            )
        if request.method == "GET" and request.url.path == ("/api/v1/storage"):
            # The daemon's capacity report (#849): the detail
            # strip reads workspaces off it, and a reply that is
            # not a report object would be a daemon bug — the
            # handler answers the real shape.
            return httpx.Response(200, json={"workspaces": []})
        return httpx.Response(200, json=[])

    data = data_mod.TuiData(transport=httpx.MockTransport(handler))
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        screen.query_one("#field-name", Input).value = "brand-new"
        screen.submit()
        await pilot.pause()
        await wait_for(lambda: posted)
        # The flash is the created_note the CLI prints too: the
        # daemon's row, its label and id.
        await wait_for(
            lambda: "created" in status_text(app) and "ws1" in status_text(app)
        )
    assert posted[0]["ssh_pubkey"] == f"{public} me@host"


async def test_the_create_form_fits_the_small_terminal() -> None:
    # 80x24 is the smallest terminal the form must fit: the last
    # field and the buttons stay inside the screen, above the
    # footer line.
    data = FakeData([])
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        assert screen.query_one("#form").outer_size.height <= 24
        last = screen.query_one("#field-user", Input)
        buttons = screen.query_one("#form-buttons")
        assert last.region.bottom < 24
        assert buttons.region.bottom < 24
        assert screen.query_one("Footer").region.y == 23


def test_image_options_sort_by_distro_and_date_and_pin_duplicate_refs():
    # The zone is pinned — a UTC stamp's calendar day depends on
    # the host's local zone, and the runner's zone is whatever the
    # CI host carries.
    old = os.environ.get("TZ")
    os.environ["TZ"] = "UTC0"
    time.tzset()
    try:
        assert_image_options_sort()
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def assert_image_options_sort():
    # The select offers one row per catalog entry: the reference,
    # the hash, and the import date as clipped or fixed columns
    # (two refs sharing a clipped column stay apart in the hash
    # column, two builds of one release in the date column), the
    # designated default marked. The rows sort by distro name
    # ascending, import date descending — the delivered order
    # (fedora first, the older debian build first) must not leak
    # through.
    rows = [
        {
            "name": "fedora-44",
            "version": "2026.02",
            "hash": "e" * 64,
            "default": False,
            "imported": "2026-02-02T10:00:00+00:00",
        },
        {
            "name": "debian-13",
            "version": "2026.01",
            "hash": "a" * 64,
            "default": True,
            "imported": "2026-01-01T09:00:00+00:00",
        },
        {
            "name": "debian-13",
            "version": "2025.12",
            "hash": "b" * 64,
            "default": False,
            "imported": "2026-01-03T09:00:00+00:00",
        },
        {
            "name": "alpine",
            "version": "3.22",
            "hash": "d" * 64,
            "default": False,
        },
    ]
    assert image_options(rows) == [
        # Distro names sort ascending; a row without a stamp
        # renders a dash and sorts below every dated build of its
        # distro.
        ("alpine:3.22 ddddd…dddddd -         ", "alpine:3.22"),
        # The newer debian build leads its group whatever version
        # it carries; the date column rides the label.
        (
            "debia…025.12 bbbbb…bbbbbb 2026-01-03",
            "debian-13:2025.12",
        ),
        (
            "debia…026.01 aaaaa…aaaaaa 2026-01-01 *",
            "debian-13:2026.01",
        ),
        ("fedor…026.02 eeeee…eeeeee 2026-02-02", "fedora-44:2026.02"),
    ]
    # Two entries sharing a reference: the daemon resolves a plain
    # name:version to the oldest import, so that row keeps the
    # plain value and the newer build rides its hash (name@hash
    # resolves to exactly that entry) — even though the newer
    # build sorts above it.
    rows.append(
        {
            "name": "debian-13",
            "version": "2025.12",
            "hash": "c" * 64,
            "default": False,
            "imported": "2026-01-05T09:00:00+00:00",
        },
    )
    assert image_options(rows)[1] == (
        "debia…025.12 ccccc…cccccc 2026-01-05",
        f"debian-13@{'c' * 64}",
    )
    # The plain reference stays with the oldest import of the two.
    assert image_options(rows)[2][1] == "debian-13:2025.12"
    # A stamp the clock cannot parse renders as "-" — the column
    # keeps its width — and an unparseable stamp sorts last within
    # its distro group.
    rows[-1]["imported"] = "not-a-stamp"
    assert image_options(rows)[3][0].endswith("cccccc -         ")
    assert image_options(rows)[1][0].endswith("bbbbbb 2026-01-03")


async def test_the_create_form_picks_the_image_from_the_catalog() -> None:
    data = FakeData([])
    data.images_rows = [
        {
            "name": "debian-13",
            "version": "2026.01",
            "hash": "a" * 64,
            "default": True,
        },
        {
            "name": "debian-13",
            "version": "2025.12",
            "hash": "b" * 64,
            "default": False,
        },
    ]
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        select = screen.query_one("#field-image", Select)
        overlay = select.query_one("SelectOverlay", OptionList)
        # The blank prompt rides the list as its first row.
        await wait_for(lambda: overlay.option_count == 3)
        # The walk itself: the arrows walk from a plain input (down
        # reaches the select without opening it), Enter opens the
        # list, down moves to the first catalog entry (the prompt
        # holds the highlight), Enter picks it.
        await pilot.press("down")
        assert screen.focused is select
        await pilot.press("enter")
        await pilot.press("down")
        await pilot.press("enter")
        assert str(select.value) == "debian-13:2026.01"
        # A closed select walks on down — it does not reopen —
        # and up walks back through it the same way.
        await pilot.press("down")
        assert screen.focused is screen.query_one("#field-cpus", Input)
        await pilot.press("up")
        assert screen.focused is select
        await pilot.press("up")
        assert screen.focused is screen.query_one("#field-name", Input)
        screen.query_one("#field-name", Input).value = "brand-new"
        screen.submit()
        await wait_for(lambda: data.calls and data.calls[0][0] == "create")
        assert data.calls[0][1]["image"] == "debian-13:2026.01"


async def test_an_image_listing_refusal_keeps_the_form_standing() -> None:
    data = FakeData([])
    data.fail.add("images")
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        await wait_for(
            lambda: (
                "image list failed"
                in str(screen.query_one("#form-note", Static).content)
            )
        )
        # The refused select stays blank — blank means the default
        # image, so a create still goes out whole.
        assert screen.query_one("#field-image", Select).is_blank()
        screen.query_one("#field-name", Input).value = "brand-new"
        screen.submit()
        await wait_for(lambda: data.calls and data.calls[0][0] == "create")
        assert "image" not in data.calls[0][1]


async def test_the_size_and_user_placeholders_carry_the_defaults(
    monkeypatch,
) -> None:
    """The root/home placeholders name the daemon's MiB defaults,
    and the user placeholder names the invoking account — a
    blank field's landing spot reads off the form itself."""
    monkeypatch.setattr(forms_mod, "invoking_user", lambda: "ops")
    data = FakeData([])
    data.defaults = {"root_mib": 5120, "home_mib": 1024}
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        root = screen.query_one("#field-root_mib", Input)
        home = screen.query_one("#field-home_mib", Input)
        await wait_for(lambda: "5120" in root.placeholder)
        assert root.placeholder == "MiB — 5120"
        assert home.placeholder == "MiB — 1024"
        assert screen.query_one("#field-user", Input).placeholder == "ops"


async def test_a_defaults_refusal_keeps_the_form_standing() -> None:
    """A refused defaults listing keeps the unit-only placeholders
    and the form standing — blank fields still create against the
    daemon's defaults."""
    data = FakeData([])
    data.fail.add("defaults")
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        await wait_for(
            lambda: (
                "defaults failed"
                in str(screen.query_one("#form-note", Static).content)
            )
        )
        root = screen.query_one("#field-root_mib", Input)
        assert root.placeholder == "MiB"
        assert screen.query_one("#field-home_mib", Input).placeholder == "MiB"


async def test_a_create_failure_opens_the_panel_and_waits() -> None:
    """A refused create lands on the failure panel (#426): the
    daemon's detail verbatim beside the name the form submitted,
    the panel holding the screen until the operator closes it —
    the flash path no longer carries create failures."""
    data = FakeData([])
    # A default image the daemon resolves (#1531): the bare
    # create reaches the daemon and its scripted refusal.
    data.images_rows = [catalog_row()]
    data.fail.add("create")
    data.refusal = "msks: 409: a workspace named brand-new exists"
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        screen.query_one("#field-name", Input).value = "brand-new"
        screen.submit()
        await wait_for(lambda: on_failure(app))
        assert "create failed" in failure_title(app)
        assert "brand-new" in failure_title(app)
        assert "409" in failure_detail(app)
        # The panel owns the refusal; the status line carries no
        # create flash, and the keys behind it answer nothing.
        assert "create failed" not in status_text(app)
        exchanges = len(data.calls)
        await pilot.press("e", "x", "down")
        await pilot.pause()
        assert on_failure(app)
        assert data.calls[exchanges:] == []
        await pilot.press("escape")
        await wait_for(lambda: on_main(app))


# -- the workspace page ---------------------------------------------------


async def test_the_page_shows_the_consent_state(monkeypatch) -> None:
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: "api.example:443" in consent_text(app))
        assert "mode interactive" in consent_text(app)
        # The granted scope, with its expiry.
        assert "no active consent" not in consent_text(app)


async def test_the_page_names_an_empty_grant_set(monkeypatch) -> None:
    scripted_link(monkeypatch, [rules_frame(mode="allow")])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: "mode allow" in consent_text(app))
        assert "no active consent" in consent_text(app)


async def test_the_header_splits_the_name_from_the_metadata(
    monkeypatch,
) -> None:
    """#351: the name and its status own the header's first line —
    the status in its state's color, as the list colors it — and
    the id, image hash, host, and created date read muted on the
    second."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([dict(row(), image_ref="debian:13")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: "stopped" in header_text(app))
        assert "alpha" in header_text(app)
        assert WS in meta_text(app)
        assert "image debian:13" in meta_text(app)  # #523: the name
        assert "host-1" in meta_text(app)
        assert "2026-01-02" in meta_text(app)
        header = app.screen.query_one("#header", Static)
        (span,) = header.content.spans
        assert header.content.plain[span.start : span.end] == "● stopped"
        assert span.style == rows_mod.muted_style(app.theme_variables)
        # The meta line renders dimmer than the name line's default
        # foreground — muted beside prominent, both on the panel —
        # with its `·` separators carrying the muted span treatment
        # (#366), the same ride the name line gives the status, so
        # a theme tones both lines uniformly.
        name = next(s for s in header.render_line(0) if "alpha" in s.text)
        meta = app.screen.query_one("#header-meta", Static)
        segs = [s for s in meta.render_line(0) if s.text.strip()]
        marks = [seg for seg in segs if seg.text == "·"]
        assert len(marks) == 3
        for seg in segs:
            assert sum(seg.style.color.triplet) < sum(name.style.color.triplet)


async def test_the_header_truncates_gracefully_at_eighty_columns(
    monkeypatch,
) -> None:
    """#351, #470 S2, #523: at 80 columns — a full id, a long
    image reference, a full host name — the meta line clips each
    field to its own budget: the whole line fits the terminal
    with the created date whole, the reference and the host clip
    at their middles (an ellipsis keeps both ends — the
    reference's version tail included), and it never wraps. The
    name still reads in full on its own line."""
    scripted_link(monkeypatch, [])
    data = FakeData(
        [
            dict(
                row(
                    id="a1b2c3d4e5",
                    name="a-very-long-workspace-name",
                    host="workstation-3.lab.example.internal.company.net",
                ),
                image_ref="ghcr.internal.example/debian:13",
            )
        ]
    )
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: "a-very-long" in header_text(app))
        header = app.screen.query_one("#header", Static)
        meta = app.screen.query_one("#header-meta", Static)
        assert header.region.height == 1
        assert meta.region.height == 1  # fits the width, never wraps
        name_line = "".join(s.text for s in header.render_line(0))
        assert "a-very-long-workspace-name" in name_line  # reads in full
        meta_line = "".join(s.text for s in meta.render_line(0))
        # Every field fits its budget: the date lands whole, the
        # image reference and the host clip at their middles —
        # each keeps its head and tail (the reference's tail is
        # its version, #523) — and nothing runs to the edge.
        assert "created 2026-01-02" in meta_line
        assert "…" in meta_line
        assert ":13" in meta_line
        assert "ghcr" in meta_line
        assert "wor….net" in meta_line
        assert (
            "workstation-3.lab.example.internal.company.net" not in meta_line
        )
        assert cell_len(meta_line.rstrip()) < 80


async def test_the_page_centers_its_action_block(monkeypatch) -> None:
    """#366: the page's action block rides centered under the
    header lines — its width capped at 64 (the form's and the
    consent panel's own width), the block set in the middle of
    the pane the header lines and the footer leave — so a tall
    terminal reads as a page, not content packed at the top edge
    with an empty lower half."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test(size=(80, 40)) as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.pause()  # lay the centered block out
        page = app.screen.query_one("#page")
        body = app.screen.query_one("#page-body")
        actions = app.screen.query_one("#actions")
        # At the 80-column frame the data lines fill the width
        # (#902): the small window keeps its full-width layout.
        assert body.region.width == 80
        assert body.region.x == 0
        assert actions.region.width == 64
        assert actions.region.x == 8  # centered at 80 columns
        # The block sits in the middle of the pane, not packed at
        # its top edge, and it never overflows the pane.
        assert actions.region.y > page.region.y
        above = actions.region.y - page.region.y
        below = page.region.bottom - actions.region.bottom
        assert abs(above - below) <= 1
        assert actions.region.bottom <= page.region.bottom
        # The framed panel (#752): the list's own background and
        # border ride the same width, and the caption rows sit
        # inside the frame.
        assert actions.styles.background.a == 1.0
        assert str(actions.styles.border) != "none"
        assert "caption" in actions.children[0].classes


async def test_a_wider_terminal_grants_the_data_lines_its_width(
    monkeypatch,
) -> None:
    """#902: the page's data lines fill the width the terminal
    grants — the header lines and the meta, mounts, and proxies
    lines edge to edge, the action panel centered in its own
    64-cell block beneath (#366). The meta line's budget grows
    past the 80-column frame (#752), and every field reads
    whole; at and under the frame the fixed clip stands."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData(
        [
            {
                **row(),
                "id": "a1b2c3d4e5f6g7h8",
                "image_ref": "debian-testing:13.6",
                "host": "workstation-3.lab",
            }
        ]
    )
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        body = app.screen.query_one("#page-body")
        header = app.screen.query_one("#header")
        meta = app.screen.query_one("#header-meta", Static)
        assert body.region.width == 80
        assert body.region.x == 0  # the small window fills the width
        assert "…" in str(meta.content)  # the fixed clip at the frame
        await pilot.resize_terminal(120, 24)
        await pilot.pause()
        # The data lines fill the granted width edge to edge, and
        # the meta line's budget follows it: every meta field
        # reads whole past the frame (#752's widening, #902's
        # grant).
        assert body.region.width == 120
        assert body.region.x == 0
        assert header.region.x == 0
        assert app.screen.meta_width() == 118
        await wait_for(lambda: "…" not in str(meta.content))
        text = str(meta.content)
        assert "a1b2c3d4e5f6g7h8" in text
        assert "debian-testing:13.6" in text
        assert "workstation-3.lab" in text
        actions = app.screen.query_one("#actions")
        assert actions.region.width == 64
        assert actions.region.x == 28  # centered on the terminal
        # Back at the frame the fixed clip returns: the budget
        # reads the screen's own width again.
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert body.region.width == 80
        await wait_for(lambda: "…" in str(meta.content))


async def test_wide_terminals_read_the_mounts_and_proxies_lines(
    monkeypatch,
) -> None:
    """#902: the mounts and proxies lines use the width the
    terminal grants before any ellipsis — mounts and port pairs
    that clip at the 80-column frame read whole on a wider
    one."""
    scripted_link(monkeypatch, [])
    mounts = [
        {
            "host": f"/srv/long-path-{n}",
            "guest": f"/mnt/where-{n}",
            "mode": "rw",
        }
        for n in range(3)
    ]
    data = FakeData(
        [
            {
                **row(),
                "mounts": [dict(m) for m in mounts],
                "mounts_pending": True,
            }
        ]
    )
    data.proxy_rows = [
        {
            "id": index,
            "workspace_id": WS,
            "direction": "forward",
            "listen_port": port,
            "target_port": port + 1,
            "status": "listening",
            "reason": None,
        }
        for index, port in enumerate(range(8880, 8887), start=1)
    ]
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_page(pilot, app)
        mounts_line = app.screen.query_one("#mounts", Static)
        proxies_line = app.screen.query_one("#proxy-line", Static)

        def painted(widget: Static) -> str:
            return "".join(seg.text for seg in widget.render_line(0))

        await wait_for(lambda: "8880" in painted(proxies_line))
        await wait_for(lambda: "long-path-0" in painted(mounts_line))
        # At the frame both lines cut with an ellipsis: the third
        # mount and the last pairs stand beyond it.
        clipped_mounts = painted(mounts_line)
        clipped_proxies = painted(proxies_line)
        assert "…" in clipped_mounts
        assert "long-path-2" not in clipped_mounts
        assert "…" in clipped_proxies
        assert "8886 -> 8887" not in clipped_proxies
        await pilot.resize_terminal(140, 24)
        await pilot.pause()
        # The granted width holds every mount, the pending note,
        # and every pair whole.
        wide_mounts = painted(mounts_line)
        wide_proxies = painted(proxies_line)
        assert "…" not in wide_mounts
        assert "/srv/long-path-2:/mnt/where-2:rw" in wide_mounts
        assert "applies at next start" in wide_mounts
        assert "…" not in wide_proxies
        assert "8886 -> 8887" in wide_proxies


def test_the_meta_budgets_fill_clipped_fields_in_order() -> None:
    """#752: the spare cells beyond the fixed line fill each
    clipped field to its whole value — the id first, then the
    image, then the host — and a budget that cannot hold the
    fixed line keeps the fixed minimums."""
    wide_row = {
        **row(),
        "id": "a1b2c3d4e5f6g7h8",
        "image_ref": "debian-testing:13.6",
        "host": "workstation-3.lab.example.internal",
    }
    fixed = cell_len(detail_mod.meta_text(detail_mod.meta_fields(wide_row)))
    # Two spare cells land on the id alone; the image and the
    # host keep the fixed minimums.
    assert detail_mod.meta_budgets(wide_row, fixed + 2) == (10, 14, 8)
    # A budget at the fixed span holds the fixed layout; one
    # under it keeps the minimums too (the frame clips beyond).
    assert detail_mod.meta_budgets(wide_row, fixed) == (8, 14, 8)
    assert detail_mod.meta_budgets(wide_row, fixed - 10) == (8, 14, 8)
    # Enough spare reads every field whole.
    assert detail_mod.meta_budgets(wide_row, fixed + 60) == (16, 19, 34)
    # A row with slack at the 80-column frame keeps the fixed
    # minimums (#752's acceptance: the fixed layout belongs to
    # the frame, not to the row) — the growth starts only past
    # the frame.
    short_row = {
        **row(),
        "id": "03c9d241ab",
        "image_ref": "debian:13",
        "host": "",
    }
    assert detail_mod.meta_budgets(short_row, 78) == (8, 14, 8)
    assert "…" in detail_mod.header_meta(short_row, {}, 78).plain
    assert "03c9d241ab" in detail_mod.header_meta(short_row, {}, 82).plain


async def test_a_hold_arriving_pushes_nothing(monkeypatch) -> None:
    """#454: the page's list carries only the fixed actions; a
    waiting hold counts itself in the header's indicator and
    flashes its destination on the consent line — nothing is
    pushed over the page."""
    scripted_link(monkeypatch, [rules_frame(), request_frame("r9")])
    data = FakeData([row()])
    app, follow = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await wait_for(lambda: "egress to decide: 1" in header_text(app))
        rows = app.screen.query_one("#actions")
        assert "pending" not in rows.children[0].classes
        await asyncio.sleep(1.2)  # a tick (or two) lands with the hold
        assert on_page(app)  # the hold pushed nothing
        assert "press e" in consent_text(app)
        assert page.pending_count() == 1


async def test_the_consent_pages_header_widens_with_the_terminal(
    monkeypatch,
) -> None:
    """#752: the consent page paints the same two-line header, and
    its meta line follows the terminal's width like the page
    beneath it — the whole id on a wider frame, the fixed clip
    back at 80 columns."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([{**row(), "id": "a1b2c3d4e5f6g7h8"}])
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await press_until(pilot, "e", lambda: on_consent(app))
        meta = app.screen.query_one("#header-meta", Static)
        assert "…" in str(meta.content)
        await pilot.resize_terminal(120, 24)
        await wait_for(lambda: "a1b2c3d4e5f6g7h8" in str(meta.content))
        await pilot.resize_terminal(80, 24)
        await wait_for(lambda: "…" in str(meta.content))


async def test_the_consent_action_opens_the_page_by_hand(
    monkeypatch,
) -> None:
    """#454: the page's consent action row and its ``e`` key both
    push the egress consent page; ``q`` returns to the page."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down")  # the consent action
        await press_until(pilot, "enter", lambda: on_consent(app))
        await press_until(pilot, "q", lambda: on_page(app))  # the return
        await press_until(pilot, "e", lambda: on_consent(app))  # the key
        await press_until(pilot, "escape", lambda: on_page(app))


async def test_the_page_runs_start_and_stop(monkeypatch) -> None:
    """The fixed actions in walk order (#309, re-pinned #343,
    #331): a shell (the TUI's own terminal, #562), consent,
    the edit dialog,
    start, stop — the LLM token's remint stays on the CLI, and
    the egress-mode switch lives on the consent page's ``m``
    (#460)."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        # Down six times lands on start (the mounts row, the
        # proxies row, and the clone row joined the configure
        # group, #620, #809, and #773).
        await pilot.press("down", "down", "down", "down", "down", "down")
        await pilot.press("enter")
        await wait_for(lambda: ("start", WS) in data.calls)
        await wait_for(lambda: "running" in header_text(app))
        await pilot.press("down", "enter")
        await wait_for(lambda: ("stop", WS) in data.calls)
        await wait_for(lambda: "stopped" in header_text(app))


# -- the edit dialog (#331) ---------------------------------------------


async def open_edit(pilot, app) -> EditScreen:
    """Down two times lands on the edit action; Enter opens the
    prefilled dialog over the page."""
    await pilot.press("down", "down")
    await pilot.press("enter")
    await wait_for(lambda: type(app.screen).__name__ == "EditScreen")
    return app.screen


def test_the_edit_names_constraints() -> None:
    """The name's constraints (#1284, the daemon's create rule
    mirrored): the DNS-label charset and the 64-character bound,
    checked where the operator can still edit. A blank value
    keeps the workspace's current name, so it carries no
    error."""
    assert name_error("") is None
    assert name_error("alpha") is None
    assert name_error("a-1") is None
    assert name_error("2fast") is None
    assert name_error("a" * 64) is None
    assert name_error("Alpha") is not None
    assert name_error("-lead") is not None
    assert name_error("under_score") is not None
    assert name_error("a" * 65) is not None


def test_the_asks_status_mirror_matches_the_daemons_allow_list() -> None:
    """The statuses whose edit takes the stop-and-resize question
    (#380) mirror the resize route's own allow-list exactly: the
    page asks exactly where the daemon refuses, whatever either
    side names next."""
    assert EDIT_FREE_STATUSES == frozenset(HOME_FREE_STATUSES)


def test_edit_seeds_read_every_field_off_the_row() -> None:
    """The prefill (#331): every form field seeded from the row —
    sizes and topology as their numbers, the image as its hash,
    the user as the login user. A row that predates a field seeds
    its fallback: a dash for an image (the workspace boots
    explicit kernel/rootfs paths), the image's own account for a
    login user, blank for the rest."""
    seeded = edit_seeds(row())
    assert seeded == {
        "name": "alpha",
        "image": "a" * 64,
        "cpus": "2",
        "mem_mib": "8192",
        "root_mib": "10240",
        "home_mib": "20480",
        "user": "ops",
    }
    bare = edit_seeds({"id": WS})
    blank = {field: "" for field in seeded}
    assert bare == {**blank, "image": "-", "user": "-"}


async def test_the_page_opens_the_prefilled_edit_dialog(
    monkeypatch,
) -> None:
    """The edit action opens the create form's own implementation
    seeded from the workspace's row: the name and the sizes
    editable (the name focused first, #1284), the create-time
    fields (image, user) read-only and marked * — one form, not a
    forked copy (#331)."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        assert "Edit" in action_text(app, 2)
        screen = await open_edit(pilot, app)
        assert isinstance(screen, WorkspaceForm)
        assert isinstance(screen, EditScreen)
        # The editable fields carry the row's values, the name
        # focused first among them (#1284).
        for field, value in (
            ("name", "alpha"),
            ("cpus", "2"),
            ("mem_mib", "8192"),
            ("root_mib", "10240"),
            ("home_mib", "20480"),
        ):
            assert screen.query_one(f"#field-{field}", Input).value == value
            assert not screen.query_one(f"#field-{field}", Input).disabled
        assert app.focused is screen.query_one("#field-name", Input)
        # The create-time fields show their values, read-only and
        # marked — the note carries the * legend and the resize
        # rule (stop first for sizes, home live, root and topology
        # at boot, the name at once).
        for field, value in (("image", "a" * 64), ("user", "ops")):
            assert screen.query_one(f"#field-{field}", Input).value == value
            assert screen.query_one(f"#field-{field}", Input).disabled
        note = str(screen.query_one("#form-note", Static).content)
        assert "edit alpha" in note
        assert "a sizes edit asks before stopping a running VM" in note
        assert "the name and home size move now" in note
        assert "* = create-time" in note
        labels = [
            str(item.query_one(Static).content)
            for item in screen.query(".form-row")
        ]
        assert labels[0] == "name"
        assert labels[1] == "image ref *"
        assert labels[6] == "user *"
        assert labels[2] == "vcpus"
        # Escape closes the dialog and decides nothing.
        await pilot.press("escape")
        await wait_for(lambda: on_page(app))
        assert data.calls == []


async def test_the_edit_dialog_resizes_the_changed_sizes(
    monkeypatch,
) -> None:
    """A submit sends the changed sizes alone through the resize
    exchange — the same route ``msks resize`` speaks — and the
    page's consent line carries the CLI's own outcome line,
    boot note included."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        screen.query_one("#field-cpus", Input).value = "4"
        screen.query_one("#field-root_mib", Input).value = "20480"
        screen.submit()
        await wait_for(
            lambda: any(call[:2] == ("resize", WS) for call in data.calls)
        )
        body = next(call for call in data.calls if call[0] == "resize")[2]
        assert body == {"cpus": 4, "root_mib": 20480}
        await wait_for(lambda: "resized alpha" in consent_text(app))
        assert "root 20480 MiB" in consent_text(app)
        assert "cpus 4" in consent_text(app)
        assert "next boot" in consent_text(app)
        # The page's row keeps the reply's facts: a reopened dialog
        # seeds the moved sizes.
        assert page.row["cpus"] == 4
        assert page.row["root_mib"] == 20480


async def test_the_edit_dialog_renames_the_changed_name(
    monkeypatch,
) -> None:
    """A changed name submits through the rename exchange (#1284)
    — the same route ``msks rename`` speaks — with no resize call
    when the sizes stand, and the page's consent line carries the
    CLI's own outcome line: the old label into the new, the id
    the rename never moves. The page's row keeps the new name
    and the header repaints with it."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        screen.query_one("#field-name", Input).value = "beta"
        screen.submit()
        await wait_for(
            lambda: any(call[:2] == ("rename", WS) for call in data.calls)
        )
        assert [call for call in data.calls if call[0] == "rename"] == [
            ("rename", WS, "beta")
        ]
        assert not any(call[0] == "resize" for call in data.calls)
        await wait_for(lambda: "renamed alpha into beta" in consent_text(app))
        assert f"(id {WS})" in consent_text(app)
        assert page.row["name"] == "beta"


async def test_a_rename_and_sizes_both_changed_send_both(
    monkeypatch,
) -> None:
    """The composition (#1284): a name and the sizes both changed
    send the rename first — it serves any status — then the
    resize through its own route, and the page's consent line
    carries both outcome lines in order."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        screen.query_one("#field-name", Input).value = "beta"
        screen.query_one("#field-cpus", Input).value = "4"
        screen.submit()
        await wait_for(
            lambda: [call[0] for call in data.calls] == ["rename", "resize"]
        )
        assert data.calls[1] == ("resize", WS, {"cpus": 4})
        await wait_for(lambda: "resized beta" in consent_text(app))


async def test_a_refused_rename_keeps_the_sizes_waiting(
    monkeypatch,
) -> None:
    """A refused rename (the daemon's taken-name 409 among them)
    stops the edit flow (#1284): the refusal's own line lands on
    the page's consent line and the sizes wait with it — nothing
    half-applies."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    data.fail.add("rename")
    data.refusal = "409: workspace exists"
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        screen.query_one("#field-name", Input).value = "beta"
        screen.query_one("#field-cpus", Input).value = "4"
        screen.submit()
        await wait_for(lambda: "rename failed" in consent_text(app))
        assert "workspace exists" in consent_text(app)
        assert not any(call[0] == "resize" for call in data.calls)


async def test_a_running_workspace_renames_without_the_stop_question(
    monkeypatch,
) -> None:
    """The name moves whatever the status (#1284): a running
    workspace takes a name-only edit with no stop question — the
    question belongs to the sizes alone — and the rename lands
    on the running row."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row(status="running")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        screen.query_one("#field-name", Input).value = "beta"
        screen.submit()
        await wait_for(
            lambda: any(call[:2] == ("rename", WS) for call in data.calls)
        )
        await wait_for(lambda: "renamed alpha into beta" in consent_text(app))
        # No confirm screen pushed: the flow never asked.
        assert type(app.screen).__name__ != "ConfirmScreen"


async def test_the_edit_dialog_refuses_create_time_and_empty(
    monkeypatch,
) -> None:
    """A create-time value that moved stays home with the note
    naming it — refused, never silently dropped — a name the
    grammar refuses stays home with the daemon's own rule, and a
    body with nothing changed stays home too, so the daemon never
    sees an empty edit."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        # A programmatic move on a read-only field: the submit
        # refuses it by name.
        screen.query_one("#field-image", Input).value = "other-image"
        screen.submit()
        await pilot.pause()
        note = str(screen.query_one("#form-note", Static).content)
        assert "image is create-time" in note
        assert data.calls == []
        # Restored, with nothing else changed: the empty body
        # stays home with the local nothing-to-edit line.
        screen.query_one("#field-image", Input).value = "a" * 64
        screen.submit()
        await pilot.pause()
        assert "nothing to edit" in str(
            screen.query_one("#form-note", Static).content
        )
        assert data.calls == []
        # A name the grammar refuses stays home with the daemon's
        # own rule, said where the operator can still edit (#1284).
        screen.query_one("#field-name", Input).value = "Not_Valid"
        screen.submit()
        await pilot.pause()
        assert "name: lowercase letters" in str(
            screen.query_one("#form-note", Static).content
        )
        assert data.calls == []
        # Junk in a size still refuses like the create form does.
        screen.query_one("#field-name", Input).value = "alpha"
        screen.query_one("#field-mem_mib", Input).value = "lots"
        screen.submit()
        await pilot.pause()
        assert "whole number" in str(
            screen.query_one("#form-note", Static).content
        )
        assert data.calls == []


async def test_an_older_daemons_resize_reply_keeps_the_rows_facts(
    monkeypatch,
) -> None:
    """A resize reply that predates a field (#331's defensive
    merge): the page keeps its row's own value for the missing
    field — the merge fills the outcome line from the row, so a
    partial reply never crashes the flash, even for the field the
    body itself moved."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    data.resize_omit = {"cpus", "mem_mib"}
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        screen.query_one("#field-cpus", Input).value = "4"
        screen.query_one("#field-root_mib", Input).value = "20480"
        screen.submit()
        # The row's fact first (durable), then the outcome line's
        # content from the flash's own message: the line shows it
        # for FLASH_TTL seconds, and a multi-second stall under the
        # parallel suite can eat that window before a poll sees it
        # (#322's class — the message is what the line carries).
        await wait_for(lambda: page.row["root_mib"] == 20480)
        assert page.row["cpus"] == 2  # the row's own, kept
        assert page.row["mem_mib"] == 8192
        assert "resized alpha" in page.flash_line.msg
        assert "cpus 2" in page.flash_line.msg  # the row's fact, printed


async def test_an_edit_refusal_flashes_on_the_page(monkeypatch) -> None:
    """A refused resize — a stopped workspace the daemon will not
    move, a refused root shrink among them — names itself on the
    page's consent line (#343's surface rule), the dialog's own
    refusal carried by the page that owns the exchange."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row(status="stopped")])
    data.fail.add("resize")
    data.refusal = "the root overlay only grows"
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        screen.query_one("#field-cpus", Input).value = "4"
        screen.submit()
        await wait_for(lambda: "edit failed" in consent_text(app))
        assert "the root overlay only grows" in consent_text(app)
        assert on_page(app)


async def test_the_clone_action_prompts_and_clones(monkeypatch) -> None:
    """The page's Clone row (#773): the name prompt takes the
    new workspace's name — a name the create grammar refuses
    shows its note on the prompt itself and the prompt keeps
    standing (#1533) — the daemon call carries the source's id
    and that name alone, and the outcome flash names the label
    and the id the daemon minted."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row(status="stopped")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        kinds = [spec.kind for spec in PAGE_ACTIONS]
        assert "clone" in kinds
        await page.run_page_action("clone")
        await pilot.pause()
        assert isinstance(app.screen, CloneNameScreen)
        # A cancel decides nothing: the page keeps the terminal
        # and no daemon call goes out.
        app.screen.action_cancel()
        await wait_for(lambda: on_page(app))
        assert ("clone", WS) not in data.calls
        # The real walk: the prompt again, a blank submit stays
        # standing, a refused name shows its note on the prompt
        # itself and keeps it standing (#1533), a named one
        # clones.
        await page.run_page_action("clone")
        await pilot.pause()
        blank = app.screen.query_one("#clone-input", Input)
        blank.value = ""
        await blank.action_submit()
        await pilot.pause()
        assert isinstance(app.screen, CloneNameScreen)  # nothing sent
        box = app.screen.query_one("#clone-input", Input)
        box.value = "Pi"
        await box.action_submit()
        await pilot.pause()
        assert isinstance(app.screen, CloneNameScreen)  # still nothing sent
        assert "lowercase letters, digits" in str(
            app.screen.query_one("#clone-note", Static).content
        )
        assert ("clone", WS, "Pi") not in data.calls
        box = app.screen.query_one("#clone-input", Input)
        box.value = "task-42"
        await box.action_submit()
        await wait_for(lambda: on_page(app))
        await wait_for(lambda: ("clone", WS, "task-42") in data.calls)
        assert "cloned into task-42" in page.flash_line.msg
        assert "9a8b7c6d5e" in page.flash_line.msg


async def test_a_clone_refusal_flashes_on_the_page(monkeypatch) -> None:
    """A refused clone — a running source above all — names
    itself on the page's consent line, the guarded flash every
    page exchange shares."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row(status="running")])
    data.fail.add("clone")
    data.refusal = "workspace is running; stop it before cloning it"
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await page.cloned("task-42")
        await wait_for(lambda: "clone failed" in consent_text(app))
        assert "stop it before cloning" in consent_text(app)


async def test_tui_data_clone_posts_through_the_real_api(
    tmp_path, monkeypatch
) -> None:
    """The data layer's clone exchange against the daemon's own
    surface (#773): the POST lands on the clone route with the
    name alone, and the reply is the new row."""
    from msks.app import build_app
    from msks.client.tui.data import TuiData
    from msks.server.api import build_api
    from msks.settings import (
        NetSettings,
        ServerSettings,
        Settings,
        VmmSettings,
    )
    from test_api import TOKEN, StubMicrovm

    from msks import persist

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "api.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    api_app = build_app(settings)
    api_app.state.microvm = StubMicrovm()
    api = build_api(api_app)
    transport = httpx.ASGITransport(app=api)
    async with api.router.lifespan_context(api):
        async with httpx.AsyncClient(
            transport=transport, base_url="https://test"
        ) as http:
            created = await http.post(
                "/api/v1/workspaces",
                json={"id": "ws-773", "kernel": "/k", "rootfs": "/r"},
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            assert created.status_code == 201
            source_id = created.json()["id"]
            state_dir = settings.vmm.state_dir
            overlay = persist.overlay_path(state_dir, source_id)
            overlay.parent.mkdir(parents=True, exist_ok=True)
            overlay.write_bytes(b"overlay")
            home = persist.home_volume_path(state_dir, source_id)
            home.parent.mkdir(parents=True, exist_ok=True)
            home.write_bytes(b"volume")
        data = TuiData(transport=transport)
        monkeypatch.setenv("MSKSC_URL", "https://test")
        monkeypatch.setenv("MSKSC_TOKEN", TOKEN)
        row = await data.clone(source_id, "fork")
        assert row["name"] == "fork"
        assert row["id"] != source_id


async def test_tui_data_rename_posts_through_the_real_api(
    tmp_path, monkeypatch
) -> None:
    """The data layer's rename exchange against the daemon's own
    surface (#1284): the POST lands on the rename route with the
    name alone, and the reply is the same row under its new
    label."""
    from msks.app import build_app
    from msks.client.tui.data import TuiData
    from msks.server.api import build_api
    from msks.settings import (
        NetSettings,
        ServerSettings,
        Settings,
        VmmSettings,
    )
    from test_api import TOKEN, StubMicrovm

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "api.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    api_app = build_app(settings)
    api_app.state.microvm = StubMicrovm()
    api = build_api(api_app)
    transport = httpx.ASGITransport(app=api)
    async with api.router.lifespan_context(api):
        async with httpx.AsyncClient(
            transport=transport, base_url="https://test"
        ) as http:
            created = await http.post(
                "/api/v1/workspaces",
                json={"name": "seed", "kernel": "/k", "rootfs": "/r"},
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            assert created.status_code == 201
            source_id = created.json()["id"]
        data = TuiData(transport=transport)
        monkeypatch.setenv("MSKSC_URL", "https://test")
        monkeypatch.setenv("MSKSC_TOKEN", TOKEN)
        row = await data.rename(source_id, "task-42")
        assert row["name"] == "task-42"
        assert row["id"] == source_id


async def test_the_confirm_dialog_names_its_answer_keys() -> None:
    """Every confirm question stands with ``y / n`` beside it
    (#913): the hint comes from the shared screen itself, so no
    caller bakes the keys into its question string."""
    app, _ = make_app(FakeData([]))
    seen: list[bool] = []

    async def answered(value: bool) -> None:
        seen.append(value)

    async with app.run_test() as pilot:
        await wait_for(lambda: on_main(app))
        app.push_screen(
            ConfirmScreen(
                "remove flug (0fb2ccb833) and all its persistent data?",
                answered,
            )
        )
        await pilot.pause()
        assert (
            str(app.screen.query_one("#question", Static).content)
            == "remove flug (0fb2ccb833) and all "
            "its persistent data?  y / n"
        )
        await pilot.press("n")
        await wait_for(lambda: seen == [False])


async def test_an_edit_on_a_running_workspace_asks_and_stops_first(
    monkeypatch,
) -> None:
    """Apply on a running workspace asks to stop it (#380): a yes
    runs the page's stop exchange and then the resize — the
    operator's edit cannot die as a refused flash the stop was
    meant to answer — and the row follows the stopped status."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row(status="running")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        screen.query_one("#field-home_mib", Input).value = "40960"
        screen.submit()
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        assert "stop alpha and resize?" in str(
            app.screen.query_one("#question", Static).content
        )
        await pilot.press("y")
        await wait_for(
            lambda: any(call[:2] == ("resize", WS) for call in data.calls)
        )
        # The property, not the pair: the stop precedes the resize.
        assert data.calls.index(("stop", WS)) < next(
            i for i, call in enumerate(data.calls) if call[0] == "resize"
        )
        body = next(call for call in data.calls if call[0] == "resize")[2]
        assert body == {"home_mib": 40960}
        await wait_for(lambda: "resized alpha" in consent_text(app))
        assert "home 40960 MiB" in consent_text(app)
        assert page.row["status"] == "stopped"
        assert on_page(app)


async def test_a_failed_stop_names_itself_and_skips_the_resize(
    monkeypatch,
) -> None:
    """A stop that fails mid stop-and-resize (#380): the stop's
    refusal names itself on the consent line and the resize never
    runs — the workspace keeps its sizes and the operator can
    stop it by hand and edit again."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row(status="running")])
    data.fail.add("stop")
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        screen.query_one("#field-cpus", Input).value = "4"
        screen.submit()
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("y")
        await wait_for(lambda: "stop failed" in consent_text(app))
        assert not any(call[0] == "resize" for call in data.calls)
        assert page.row["status"] == "running"
        assert on_page(app)


async def test_a_refused_resize_after_the_stop_names_itself(
    monkeypatch,
) -> None:
    """The stop-and-resize leg the daemon still refuses (#380): a
    stop that lands and a resize that answers a named refusal — a
    root shrink among them — leaves the workspace stopped, its
    sizes as they were, and the reason on the consent line."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row(status="running")])
    data.fail.add("resize")
    data.refusal = "the root overlay only grows"
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        screen.query_one("#field-cpus", Input).value = "4"
        screen.submit()
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("y")
        await wait_for(lambda: "edit failed" in consent_text(app))
        assert "the root overlay only grows" in consent_text(app)
        assert page.row["status"] == "stopped"
        assert page.row["cpus"] == 2  # the row keeps its fact
        assert page.pending_edit is None  # the parked body is spent
        assert on_page(app)


async def test_a_declined_stop_keeps_the_workspace_running(
    monkeypatch,
) -> None:
    """The stop-and-resize question declined (#380): no stop, no
    resize — the consent line names the skipped edit and the
    workspace keeps running with its sizes as they were."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row(status="running")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        screen.query_one("#field-cpus", Input).value = "4"
        screen.submit()
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("n")
        await wait_for(lambda: "edit skipped" in consent_text(app))
        assert "alpha keeps its sizes" in consent_text(app)
        assert page.pending_edit is None  # the parked body is spent
        assert data.calls == []
        assert page.row["status"] == "running"
        assert on_page(app)


async def test_the_edit_dialog_fits_the_small_terminal(
    monkeypatch,
) -> None:
    """The edit dialog keeps the create form's 80x24 rule (#325,
    #331): every control, the buttons included, stays on screen
    above the footer line — the three-line rule note included."""
    scripted_link(monkeypatch, [])
    data = FakeData([row(name="a-very-long-workspace-name-here")])
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        screen = await open_edit(pilot, app)
        form = screen.query_one("#form")
        assert form.outer_size.height <= 23  # the footer keeps its row
        assert screen.query_one("#form-note").region.height == 3
        last = screen.query_one("#field-home_mib", Input)
        buttons = screen.query_one("#form-buttons")
        assert last.region.bottom < 24
        assert buttons.region.bottom < 24
        assert screen.query_one("Footer").region.y == 23


# -- the new-terminal shell action (#341) ----------------------------------


def test_the_ssh_child_argv_spawns_this_client() -> None:
    """The spawned ssh invocation: this client's own interpreter
    and module (an editable checkout spawns itself; an installed
    client its own environment), then the ssh command and the
    workspace — ssh over the console because a fresh window gets
    resized, and the console sizes its guest pty once, at connect.
    The child reaches the same daemon through the environment the
    tree's bootstrap materialized."""
    argv = follow_mod.ssh_child_argv("w1")
    from msks.client.reinvoke import import_path

    assert argv[:2] == ["env", f"PYTHONPATH={import_path()}"]
    assert argv[2:] == [
        sys.executable,
        "-m",
        "msks.client.cli",
        "ssh",
        "w1",
    ]


async def test_spawn_window_detaches_quietly() -> None:
    """The spawn runs detached with its stdio on devnull: the
    window borrows no terminal the tree holds."""
    proc = await follow_mod.spawn_window([sys.executable, "-c", "pass"])
    assert await asyncio.wait_for(proc.wait(), 10) == 0


async def test_spawn_window_marks_the_opened_window(monkeypatch) -> None:
    """The child's environment carries the new-window marker
    (#445): the window msks opened takes the msks title — the
    appended ``msks ssh`` reads the marker to tell a spawned
    window from the operator's own terminal. A copy of the
    environment, so the marker never leaks into the tree's own
    process."""
    seen = {}

    async def fake_exec(*argv, **kwargs):
        seen.update(argv=argv, kwargs=kwargs)
        return SimpleNamespace(pid=1)

    monkeypatch.setattr(
        follow_mod,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=fake_exec,
            subprocess=asyncio.subprocess,
        ),
    )
    await follow_mod.spawn_window(["xterm", "-e"])
    env = seen["kwargs"]["env"]
    assert env[follow_mod.TITLE_MARKER] == "1"
    assert "PATH" in env  # a copy of the environment, marker added
    assert follow_mod.TITLE_MARKER not in os.environ  # tree unmarked


async def test_the_new_terminal_action_spawns_an_ssh_child(
    monkeypatch,
) -> None:
    """Enter on the page's second action (#341): the configured
    launcher runs an ssh invocation — ssh carries a live window's
    resizes; the console sizes its pty once — appended, and the
    tree keeps running beside the window."""
    scripted_link(monkeypatch, [])
    spawned: list[list[str]] = []

    async def record(argv):
        spawned.append(argv)

        async def closed():
            return 0

        return SimpleNamespace(wait=closed)

    monkeypatch.setattr(follow_mod, "spawn_window", record)
    data = FakeData([row(status="running")])
    conf = SimpleNamespace(terminal_open_cmd=["kitty", "-e"])
    app = MsksTuiApp(TuiFollow(), data=data, conf=conf)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        assert "ssh to this workspace" in action_text(app, 0)
        await press_until(pilot, "enter", lambda: len(spawned) == 1)
        assert spawned[0] == [
            "kitty",
            "-e",
            *follow_mod.module_argv("msks.client.cli", "ssh", WS),
        ]
        await wait_for(lambda: "opened a shell window" in consent_text(app))
        assert on_page(app)  # the tree kept running
        # The hold keeps a running window's task referenced; the
        # done-callback drops it once the window has closed.

        async def closed():
            return 0

        app.hold_child(SimpleNamespace(wait=closed))
        assert len(app.reapers) == 1  # held while the window runs
        await wait_for(lambda: not app.reapers)  # dropped at close


async def test_the_shell_opens_a_stopped_workspace(monkeypatch) -> None:
    """#479: Enter on the shell row while the workspace sits
    stopped opens the window — the ssh child boots the workspace
    itself, so the row stays live in every state and no skip
    flash names a dimmed reason."""
    scripted_link(monkeypatch, [])
    spawned: list[list[str]] = []

    async def record(argv):
        spawned.append(argv)

        async def closed():
            return 0

        return SimpleNamespace(wait=closed)

    monkeypatch.setattr(follow_mod, "spawn_window", record)
    data = FakeData([row(status="stopped")])
    conf = SimpleNamespace(terminal_open_cmd=["kitty", "-e"])
    app = MsksTuiApp(TuiFollow(), data=data, conf=conf)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await press_until(pilot, "enter", lambda: len(spawned) == 1)
        assert spawned[0] == [
            "kitty",
            "-e",
            *follow_mod.module_argv("msks.client.cli", "ssh", WS),
        ]
        await wait_for(lambda: "opened a shell window" in consent_text(app))
        assert "skipped" not in consent_text(app)
        assert on_page(app)  # the tree kept running beside the window


async def test_the_default_shell_action_runs_ssh_in_this_terminal(
    monkeypatch,
) -> None:
    """#562: with no terminal launcher configured the shell action
    takes the same-terminal ssh flow — the tree exits for it, no
    launcher is exec'd, and the flow boots a stopped workspace
    itself (#479)."""
    scripted_link(monkeypatch, [])
    spawned: list[list[str]] = []

    async def record(argv):
        spawned.append(argv)
        return SimpleNamespace(wait=lambda: None)

    monkeypatch.setattr(follow_mod, "spawn_window", record)
    data = FakeData([row(status="running")])
    follow = TuiFollow()
    conf = SimpleNamespace(terminal_open_cmd=None)
    app = MsksTuiApp(follow, data=data, conf=conf)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("enter")
        await pilot.pause()
    assert follow.take() == (follow_mod.FLOW_SSH, WS)
    assert spawned == []  # no launcher on the default path
    assert follow.seed is None


async def test_a_dead_launcher_falls_back_to_this_terminal(
    monkeypatch,
) -> None:
    """A launcher that cannot start (a missing binary) seeds the
    restarted tree's flash with its reason — the exiting tree's
    own status line dies with it — and takes the same-terminal
    shell flow instead, the documented fallback (#341)."""
    scripted_link(monkeypatch, [])

    async def refused(argv):
        raise FileNotFoundError("xterm")

    monkeypatch.setattr(follow_mod, "spawn_window", refused)
    data = FakeData([row(status="running")])
    follow = TuiFollow()
    conf = SimpleNamespace(terminal_open_cmd=["kitty", "-e"])
    app = MsksTuiApp(follow, data=data, conf=conf)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("enter")
        await pilot.pause()
    assert follow.take() == (FLOW_SHELL, WS)
    assert "shell window failed" in (follow.seed or "")


async def test_the_page_stops_deciding_when_it_closes(monkeypatch) -> None:
    factory = scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: "api.example:443" in consent_text(app))
        assert page.link is not None and page.link._task is not None
        await pilot.press("escape")
        await wait_for(lambda: on_main(app))
        assert page.link._task is None  # unmount stopped the link
        await asyncio.sleep(0.05)
        assert len(factory.made) == 1  # and nothing reconnected


# -- the follow-up queue and the runner ------------------------------------


def test_the_follow_queue_takes_once() -> None:
    follow = TuiFollow()
    assert follow.take() is None
    follow.request(FLOW_SHELL, "ws")
    assert follow.take() == (FLOW_SHELL, "ws")
    assert follow.take() is None


def test_run_main_tui_chains_the_flows(monkeypatch) -> None:
    runs: list[int] = []
    flows: list[tuple] = []

    class FakeApp:
        def __init__(self, follow, data=None, conf=None):
            self.follow = follow

        def run(self):
            runs.append(1)
            # The operator opens a shell window whose launcher is
            # dead (the fallback chains), then quits.
            if len(runs) == 1:
                self.follow.request(FLOW_SHELL, "ws-9")

    monkeypatch.setattr(main_app, "MsksTuiApp", FakeApp)
    monkeypatch.setattr(
        follow_mod,
        "FLOWS",
        {
            FLOW_SHELL: lambda ws: flows.append(("shell", ws)),
        },
    )
    assert main_app.run_main_tui(data=object()) == 0
    assert len(runs) == 2
    assert flows == [("shell", "ws-9")]


def test_run_main_tui_fails_cleanly_without_a_token(
    monkeypatch, capsys
) -> None:
    monkeypatch.setattr(main_app, "require_terminal", lambda: None)
    monkeypatch.delenv("MSKSC_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="MSKSC_TOKEN"):
        main_app.run_main_tui()


def test_the_tui_subcommand_dispatches(monkeypatch) -> None:
    launched: list = []

    def fake_run(open_ref=None, data=None, conf=None):
        launched.append(open_ref)
        return 0

    monkeypatch.setattr(cli.wscommands, "run_main_tui", fake_run)
    assert cli.main(["tui"]) == 0
    assert cli.main(["tui", "my-workspace"]) == 0
    assert launched == [None, "my-workspace"]


def test_a_bare_msks_leaves_the_tui_to_its_command(monkeypatch) -> None:
    """`msks` with no arguments at all opens the GUI (#1221), not
    the TUI and not a usage error: the tree is `msks tui`'s own,
    and the bare launch never reaches it."""
    launched: list = []

    def fake_run(open_ref=None, data=None, conf=None):
        launched.append(open_ref)
        return 0

    monkeypatch.setattr(cli.wscommands, "run_main_tui", fake_run)
    monkeypatch.setattr(cli.wscommands, "run_gui", lambda conf=None: 4)
    assert cli.main([]) == 4
    assert launched == []


async def test_the_tree_reopens_the_page_it_left(monkeypatch) -> None:
    scripted_link(monkeypatch, [rules_frame()])
    follow = TuiFollow()
    follow.reopen = "alpha"
    data = FakeData([row()])
    app = MsksTuiApp(follow, data=data)
    async with app.run_test() as pilot:
        await wait_for(lambda: on_page(app))
        assert follow.reopen == WS
        await pilot.press("escape")
        await wait_for(lambda: on_main(app) and follow.reopen is None)


# -- the decider link ------------------------------------------------------


async def test_the_link_lands_frames_and_stops() -> None:
    factory = FakeFactory(
        [FakeWS([rules_frame(), request_frame("r1")]), FakeWS([])]
    )
    link = DeciderLink(WS, ws_factory=factory, reconnect_delays=(0.01, 0.01))
    link.start()
    await wait_for(lambda: link.controller.rules is not None)
    await wait_for(lambda: len(link.controller.pending) == 1)
    assert link.state == "connected"
    link.stop()
    await asyncio.sleep(0.05)
    assert len(factory.made) == 1  # no reconnect after a clean stop


async def test_the_link_ends_on_a_rejected_registration() -> None:
    frames = [
        frame("egress.decider_rejected", {"reason": "unknown workspace"})
    ]
    factory = FakeFactory([FakeWS(frames), FakeWS([])])
    link = DeciderLink(WS, ws_factory=factory, reconnect_delays=(0.01,))
    link.start()
    await wait_for(lambda: link.state == link_mod.REJECTED)
    assert "unknown workspace" in link.reject_reason
    await asyncio.sleep(0.05)
    assert len(factory.made) == 1  # a rejection is terminal
    link.stop()


async def test_the_link_reconnects_after_a_drop() -> None:
    factory = FakeFactory(
        [
            FakeWS([], close_code=1011),
            FakeWS([rules_frame()]),
        ]
    )
    link = DeciderLink(WS, ws_factory=factory, reconnect_delays=(0.01,))
    link.start()
    await wait_for(lambda: link.controller.rules is not None)
    assert len(factory.made) == 2
    link.stop()


async def test_a_healthy_drop_restarts_the_ladder_at_its_first_rung(
    monkeypatch,
) -> None:
    """#319: the reset after a healthy connection used to fall
    through to the ladder's cap (a negative index into the delay
    tuple), so a drop after minutes of quiet waited the slowest
    delay. The restart lands on the first rung."""
    delays = (0.01, 0.02, 0.3)
    seen: list[float] = []
    real_backoff = link_mod.backoff

    def spying_backoff(ds, attempt):
        delay = real_backoff(ds, attempt)
        seen.append(delay)
        return delay

    monkeypatch.setattr(link_mod, "backoff", spying_backoff)
    factory = FakeFactory(
        [FakeWS([], close_code=1011), FakeWS([], close_code=1011)]
    )
    link = DeciderLink(WS, ws_factory=factory, reconnect_delays=delays)
    link.start()
    # >=, not ==: both scripted sockets close instantly, so the
    # ladder's 0.01s first rung can raise a third connection
    # between two 0.02s polls — an equality poll then waits on a
    # count that never comes back (#322 leftover).
    await wait_for(lambda: len(factory.made) >= 2)
    link.stop()
    assert seen and seen[0] == delays[0]  # the first rung, not the cap


# -- the data seam ---------------------------------------------------------


async def test_tui_data_speaks_the_rest_surface(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("MSKSC_URL", "https://api.test")
    monkeypatch.setenv("MSKSC_TOKEN", "tok")
    from testkeys import mint

    pem, _public = mint("ed25519")
    identity = tmp_path / "my-key"
    identity.write_text(pem)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(identity))
    monkeypatch.setattr(clientdata, "invoking_user", lambda: "ops")
    seen: list[tuple] = []
    seen_pub: list[str] = []
    bodies: list[dict] = []
    minted: list[dict] = []
    resized: list[dict] = []
    posted_mounts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if (
            request.method == "GET"
            and request.url.path == "/api/v1/workspaces"
        ):
            return httpx.Response(200, json=[{"id": "ws1", "name": "n"}])
        if request.method == "GET" and request.url.path == "/api/v1/images":
            return httpx.Response(
                200, json=[{"name": "debian-13", "version": "2026.01"}]
            )
        if request.method == "GET" and request.url.path == ("/api/v1/storage"):
            return httpx.Response(
                200,
                json={
                    "state": {
                        "total": 1,
                        "used": 0,
                        "free": 1,
                        "pressure": "ok",
                    },
                    "workspaces": [
                        {
                            "id": "ws1",
                            "name": "n",
                            "root_mib": 10240,
                            "home_mib": 20480,
                            "root_bytes": 0,
                            "home_bytes": 0,
                        }
                    ],
                    "images": [],
                },
            )
        if request.method == "GET" and request.url.path == ("/api/v1/health"):
            return httpx.Response(
                200, json={"status": "ok", "machine": "x86_64"}
            )
        if (
            request.method == "GET"
            and request.url.path == "/api/v1/create-defaults"
        ):
            return httpx.Response(
                200, json={"root_mib": 10240, "home_mib": 20480}
            )
        if request.method == "GET" and request.url.path == "/api/v1/secrets":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 7,
                        "workspaces": [],
                        "name": "github_api",
                        "dests": ["api.github.com"],
                        "created_at": "2030-01-02T03:04:05",
                        "expires_at": None,
                    }
                ],
            )
        if request.method == "POST" and request.url.path == (
            "/api/v1/secrets"
        ):
            minted.append(json.loads(request.content))
            return httpx.Response(
                201,
                json={
                    "id": 8,
                    "workspaces": ["ws1"],
                    "name": "github_api",
                    "dests": ["api.github.com"],
                    "created_at": "2030-01-02T03:04:05",
                    "expires_at": None,
                    "sentinel": "mskssec1_row",
                },
            )
        if request.method == "GET" and request.url.path == (
            "/api/v1/secrets/7"
        ):
            return httpx.Response(
                200,
                json={
                    "id": 7,
                    "workspaces": [],
                    "name": "github_api",
                    "dests": ["api.github.com"],
                    "created_at": "2030-01-02T03:04:05",
                    "expires_at": None,
                    "sentinel": "mskssec2_row",
                },
            )
        if request.method == "DELETE" and request.url.path == (
            "/api/v1/secrets/7"
        ):
            return httpx.Response(
                200, json={"revoked": 7, "store_cleaned": True}
            )
        if request.method == "POST" and request.url.path == (
            "/api/v1/secrets/7/renew"
        ):
            return httpx.Response(
                200,
                json={
                    "id": 7,
                    "workspaces": [],
                    "name": "github_api",
                    "dests": ["api.github.com"],
                    "created_at": "2030-01-02T03:04:05",
                    "expires_at": "2030-02-02T03:04:05",
                },
            )
        if (
            request.method == "GET"
            and request.url.path == "/api/v1/secrets/audit"
        ):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "kind": "mint",
                        "workspaces": [],
                        "name": "github_api",
                        "dests": ["api.github.com"],
                        "created_at": "2030-01-02T03:04:05",
                    }
                ],
            )
        if request.url.path.endswith("/ssh-key"):
            return httpx.Response(
                200,
                json={
                    "public_key": f"{seen_pub[0]} minted",
                },
            )
        if request.url.path == "/api/v1/workspaces":
            body = json.loads(request.content)
            seen_pub.append(body["ssh_pubkey"])
            return httpx.Response(
                201,
                json={"id": "ws1", "name": "n", "status": "created"},
            )
        if request.method == "PUT" and request.url.path.endswith(
            "/egress/policy"
        ):
            bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "workspace_id": "ws1",
                    "mode": "static",
                    "allow_list": [],
                    "allowed": [],
                    "denied": [],
                    "applied": True,
                },
            )
        if (
            request.method == "POST"
            and request.url.path == "/api/v1/workspaces/ws1/mounts"
        ):
            posted_mounts.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "id": "ws1",
                    "name": "n",
                    "mounts": json.loads(request.content)["mounts"],
                    "mount_issues": [],
                },
            )
        if (
            request.method == "POST"
            and request.url.path == "/api/v1/workspaces/ws1/resize"
        ):
            resized.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "id": "ws1",
                    "name": "n",
                    "root_mib": 20480,
                    "home_mib": 20480,
                    "cpus": 4,
                    "mem_mib": 8192,
                    "changes": ["root grew to 20480 MiB"],
                },
            )
        return httpx.Response(200, json={"id": "ws1", "status": "running"})

    data = data_mod.TuiData(transport=httpx.MockTransport(handler))
    assert await data.workspaces() == [{"id": "ws1", "name": "n"}]
    assert await data.health() == {"status": "ok", "machine": "x86_64"}

    def dead(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    silent = data_mod.TuiData(transport=httpx.MockTransport(dead))
    assert await silent.health() is None
    assert await data.images() == [{"name": "debian-13", "version": "2026.01"}]
    assert await data.create_defaults() == {
        "root_mib": 10240,
        "home_mib": 20480,
    }
    # The detail strip's seam (#849): the same capacity report
    # ``msks storage`` renders.
    report = await data.storage()
    assert report["workspaces"][0]["id"] == "ws1"
    assert ("GET", "/api/v1/storage") in seen
    created = await data.create({"name": "n"})
    assert created["id"] == "ws1"
    # The create sends the configured key's public half (#486): the
    # POST carries it, nothing is fetched or written after.
    assert seen_pub[0].startswith("ssh-ed25519 ")
    assert ("GET", "/api/v1/workspaces/ws1/ssh-key") not in seen
    assert await data.start("ws1") == {"id": "ws1", "status": "running"}
    assert await data.stop("ws1") == {"id": "ws1", "status": "running"}
    assert await data.remove("ws1") == {"id": "ws1", "status": "running"}
    # The policy PUT (#344): confirm_empty rides only when set —
    # the daemon's refusal names it.
    reply = await data.set_egress_mode("ws1", "interactive")
    assert reply["mode"] == "static" and reply["applied"] is True
    await data.set_egress_mode("ws1", "static", confirm_empty=True)
    assert bodies == [
        {"mode": "interactive"},
        {"mode": "static", "confirm_empty": True},
    ]
    assert (
        "PUT",
        "/api/v1/workspaces/ws1/egress/policy",
    ) in seen
    # The verdict seams (#358, #454): the consent page's decide
    # POST and its revoke DELETE — the same exchanges the egress
    # subcommands make.
    assert await data.decide("ws1", "r9", "allow", "5m")
    assert await data.revoke("ws1", "r9")
    assert (
        "POST",
        "/api/v1/workspaces/ws1/egress/requests/r9",
    ) in seen
    assert (
        "DELETE",
        "/api/v1/workspaces/ws1/egress/requests/r9",
    ) in seen
    # The resize seam (#331): the edit dialog's changed sizes POST
    # the same route ``msks resize`` speaks, the reply carrying
    # the updated row and its ``changes`` list.
    reply = await data.resize("ws1", {"root_mib": 20480, "cpus": 4})
    assert reply["root_mib"] == 20480
    assert resized == [{"root_mib": 20480, "cpus": 4}]
    assert ("POST", "/api/v1/workspaces/ws1/resize") in seen
    # The mounts seam (#620, part #624): the editor's save POSTs
    # the whole list — the same route ``msks mount`` speaks.
    reply = await data.set_mounts(
        "ws1", [{"host": "/srv/proj", "guest": "/mnt/proj"}]
    )
    assert reply["mounts"] == [{"host": "/srv/proj", "guest": "/mnt/proj"}]
    assert (
        "POST",
        "/api/v1/workspaces/ws1/mounts",
    ) in seen
    # The secrets seams (#390): the listing, the revoke, the renew
    # with its ttl body, and the audit listing — the same
    # exchanges the secret subcommands make.
    assert (await data.secrets())[0]["name"] == "github_api"
    assert await data.revoke_secret(7) == {
        "revoked": 7,
        "store_cleaned": True,
    }
    reply = await data.renew_secret(7, 2592000)
    assert reply["expires_at"] == "2030-02-02T03:04:05"
    assert (await data.secret_audit())[0]["kind"] == "mint"
    assert ("GET", "/api/v1/secrets") in seen
    assert ("DELETE", "/api/v1/secrets/7") in seen
    assert ("POST", "/api/v1/secrets/7/renew") in seen
    assert ("GET", "/api/v1/secrets/audit") in seen
    # The on-demand row fetch (#440): the per-row GET the page's
    # Enter-on-a-row panel makes — the reply carrying the row's
    # sentinel where the listing omits it.
    shown = await data.secret(7)
    assert shown["sentinel"] == "mskssec2_row"
    assert ("GET", "/api/v1/secrets/7") in seen
    # The mint seam (#393) — the same exchange the secret
    # subcommand makes, the reply carrying the row and its
    # sentinel, never the value.
    row = await data.mint_secret(
        {
            "name": "github_api",
            "dests": ["api.github.com"],
            "workspaces": ["ws1"],
            "value": "hunter2",
        }
    )
    assert row["sentinel"] == "mskssec1_row"
    assert "value" not in row  # the operator's value never echoes
    assert minted == [
        {
            "name": "github_api",
            "dests": ["api.github.com"],
            "workspaces": ["ws1"],
            "value": "hunter2",
        }
    ]
    assert ("POST", "/api/v1/secrets") in seen


# -- the pure helpers ------------------------------------------------------


def pinned_clock(monkeypatch, when: str = "2026-01-04T12:00:00") -> None:
    """Pin the relative labels' clock (#350): the fixture row's
    stamp (Jan 2) reads ``2d ago`` under the pinned date. The
    seam moved to the shared leaf with the ladder (#939): both
    clients' labels read this one clock."""
    monkeypatch.setattr(
        ages_mod, "clock_now", lambda: datetime.fromisoformat(when)
    )


def test_the_line_helpers() -> None:
    assert rows_mod.workspace_label(row()) == "alpha"
    assert rows_mod.workspace_label(row(name=None)) == WS
    listing = rows_mod.row_content(row())
    assert "alpha" in listing.plain
    assert "● stopped" in listing.plain
    assert WS in listing.plain  # the ID column's cell (#849)
    # A whole daemon id fills the ID column (#849, #1436's
    # budget): ten hex cells, no clip — the id stays the address
    # of a nameless workspace.
    hexed = rows_mod.row_content(row(id="1a2b3c4d5e")).plain
    assert "1a2b3c4d5e" in hexed
    # The IMAGE cell prefers the catalog reference and keeps the
    # digest as its fallback (#470 L3); the digest itself reads
    # in its own column's head (#1436) whatever the cell made of
    # the reference.
    with_ref = rows_mod.row_content({**row(), "image_ref": "deb13:1"})
    assert "deb13:1" in with_ref.plain
    assert "a" * 12 in with_ref.plain  # the HASH column's head (#1436)
    # The header's name line (#351, #470 S1): the name in the
    # default foreground, the status behind its cue dot beside it
    # carrying the status color.
    name = rows_mod.header_name(row())
    assert "alpha" in name.plain
    (span,) = name.spans
    assert name.plain[span.start : span.end] == "● stopped"
    assert span.style == rows_mod.muted_style({})
    # The running state keeps the success color behind its dot —
    # the dotted word and the raw word answer the same map
    # (the review round on #470: the dotted text fed to the map
    # painted running in the warning color).
    running = rows_mod.header_name(row(status="running"))
    (running_span,) = running.spans
    assert running.plain[running_span.start : running_span.end] == "● running"
    assert running_span.style == "$success"
    # The pending-changes marker leads the status the way the
    # list's cell does (#912): both waiting halves count, the
    # marker keeps the muted accent, and the status behind it
    # keeps its own color with its span moved past the marker.
    resized = {**row(), "sizes_pending": True}
    headed = rows_mod.header_name(resized)
    assert "↻1 ● stopped" in headed.plain
    headed_spans = {
        headed.plain[span.start : span.end]: span.style
        for span in headed.spans
    }
    assert headed_spans["↻1"] == rows_mod.muted_style({})
    assert headed_spans["● stopped"] == rows_mod.muted_style({})
    running_pending = rows_mod.header_name(
        {
            **row(status="running"),
            "mounts_pending": True,
            "sizes_pending": True,
        }
    )
    assert "↻2 ● running" in running_pending.plain
    pending_spans = {
        running_pending.plain[span.start : span.end]: span.style
        for span in running_pending.spans
    }
    assert pending_spans["↻2"] == rows_mod.muted_style({})
    assert pending_spans["● running"] == "$success"
    assert "↻" not in name.plain
    assert "egress to decide" not in name.plain
    assert "egress to decide: 2" in rows_mod.header_name(row(), 2).plain
    # The open-shells segment (#858): the count rides the same
    # line while any shell is live on this host, with its honest
    # singular, and a row without the count prints no segment.
    assert "shells open" not in name.plain
    shelled = rows_mod.header_name({**row(), "shells": 2})
    assert "2 shells open" in shelled.plain
    assert "1 shell open" in rows_mod.header_name({**row(), "shells": 1}).plain
    # The whole first line composed (#912): the marker leads the
    # status, both trailing segments follow it, and the plain
    # text holds the exact line the page paints.
    composed = rows_mod.header_name(
        {**row(status="running"), "sizes_pending": True, "shells": 2}, 3
    )
    assert (
        "↻1 ● running  ·  egress to decide: 3  ·  2 shells open"
        in composed.plain
    )
    # A wide-character name keeps the span on the status: the
    # offsets are codepoints, like the listing's span.
    wide = rows_mod.header_name(row(name="北" * 16))
    (wide_span,) = wide.spans
    assert wide.plain[wide_span.start : wide_span.end] == "● stopped"
    # The meta line: the id, the image (the digest fallback here
    # — the reference cell has its own test below, #523), the
    # host, the date — each clipped to its own budget (#470 S2) —
    # with its separators carrying the muted span treatment
    # (#366) — the same ride the name line gives the status.
    meta = detail_mod.header_meta(row())
    plain = meta.plain
    assert WS in plain and "host-1" in plain and "2026-01-02" in plain
    assert f"image {detail_mod.image_cell(row())}" in plain
    assert "…" in detail_mod.image_cell(row())  # the digest clips
    assert [plain[s.start : s.end] for s in meta.spans] == ["·", "·", "·"]
    assert all(span.style == rows_mod.muted_style({}) for span in meta.spans)
    long_meta = detail_mod.header_meta(
        row(id="a1b2c3d4e5", host="workstation-3.lab.example.internal")
    ).plain
    assert "a1b…" in long_meta and "d4e5" in long_meta  # the id clips
    assert "wor…rnal" in long_meta  # the host clips (#523 budget)
    # The whole line fits an 80-column terminal's padding with
    # the date whole (#470 S2).
    assert cell_len(long_meta.rstrip()) <= 78
    # A wider terminal spends its spare cells on the clipped
    # fields (#752): the id, the image, and the host read whole —
    # and a budget that cannot hold the fixed line keeps the
    # fixed minimums, the exact layout an 80-column terminal
    # renders.
    wide_row = {
        **row(),
        "id": "a1b2c3d4e5f6g7h8",
        "image_ref": "debian-testing:13.6",
        "host": "workstation-3.lab.example.internal",
    }
    wide = detail_mod.header_meta(wide_row, {}, available=120).plain
    assert "a1b2c3d4e5f6g7h8" in wide
    assert "debian-testing:13.6" in wide
    assert "workstation-3.lab.example.internal" in wide
    assert "…" not in wide
    assert (
        detail_mod.header_meta(wide_row, {}, available=78).plain
        == detail_mod.header_meta(wide_row).plain
    )

    # The listing's display order (#470 L1, #854): newest creation
    # first, a stamp that does not parse sinks to the end, by id.
    def stamped(id_: str, when: str) -> dict:
        return {**row(id=id_), "created_at": when}

    assert [
        r["id"]
        for r in rows_mod.sort_rows(
            [
                stamped("old", "2026-01-01T00:00:00"),
                stamped("new", "2026-01-03T00:00:00"),
                stamped("mid", "2026-01-02T00:00:00"),
            ]
        )
    ] == ["new", "mid", "old"]
    broken = {**row(id="broken"), "created_at": "not a stamp"}
    assert [
        r["id"]
        for r in rows_mod.sort_rows(
            [
                stamped("old", "2026-01-01T00:00:00"),
                broken,
                stamped("mid", "2026-01-02T00:00:00"),
            ]
        )
    ] == ["mid", "old", "broken"]
    assert main_screen_mod.created_note(row(id="x")) == "created alpha (id x)"


def test_the_listing_columns_line_up(monkeypatch) -> None:
    """#347: every field pads to its column's width, so the status,
    id, image, digest, and date start at the same offset in every
    row — and the header's labels ride the same offsets. A name
    longer than its column clips at its middle instead of pushing
    the rest of the row sideways, and the offsets are display
    cells: a wide-character name cannot shift the columns either.
    The status cell clips to its column too, so a vocabulary the
    daemon grows cannot misalign a row."""
    pinned_clock(monkeypatch)  # the created cell reads "2d ago"
    short = rows_mod.row_content(row(name="ab")).plain
    long_name = rows_mod.row_content(row(name="n" * 40)).plain
    wide = rows_mod.row_content(row(name="北" * 16)).plain
    long_status = rows_mod.row_content(
        row(name="ab", status="provisioning")
    ).plain
    header = rows_mod.list_header()
    for label, cell in (
        ("STATUS", "● stopped"),
        ("ID", WS),
        ("IMAGE", "aaaa…aaaa"),
        ("HASH", "a" * 12),
        ("CREATED", "2d ago"),
    ):
        offsets = {
            cell_len(text[: text.index(cell)]) for text in (short, wide)
        }
        assert len(offsets) == 1
        assert cell_len(header[: header.index(label)]) == offsets.pop()
    # A clipped name keeps the columns; a wide name pads to the
    # same display width (32 cells of CJK land at 14 by clipping).
    assert "…" in long_name
    assert cell_len(wide[: wide.index("● stopped")]) == cell_len(
        short[: short.index("● stopped")]
    )
    # An over-wide status clips inside its column, not past it:
    # the id column still starts where the short row's does.
    assert "…" in long_status
    assert cell_len(long_status[: long_status.index(WS)]) == cell_len(
        short[: short.index(WS)]
    )
    # The head helper keeps a text that already fits its budget
    # whole (a clip's head call can never exhaust it — the guard
    # saw the full text wider than the column — so it is pinned
    # here directly).
    assert rows_mod.cell_prefix("北a", 3) == "北a"


def test_the_columns_widen_with_the_terminal() -> None:
    """#347: the fixed widths are the 80-column minimums, and a
    wider terminal's spare cells split evenly between the name
    and image columns — the two whose content runs long — an odd
    cell to the earlier one; the digest holds its twelve-cell
    prefix fixed whatever the width, and the status, id, and
    created columns hold their fixed shape, and a budget at or
    under the fixed span (a narrower terminal) keeps the fixed
    columns, the cells beyond clipping as they always did."""
    base = rows_mod.LIST_COLUMNS
    assert rows_mod.expanded_columns(74) == base
    assert rows_mod.expanded_columns(0) == base
    assert rows_mod.expanded_columns(78) == (
        ("NAME", 16),
        ("STATUS", 10),
        ("ID", 10),
        ("IMAGE", 11),
        ("HASH", 12),
        ("CREATED", 9),
    )
    # An odd spare cell goes to the earlier growing column.
    odd = rows_mod.expanded_columns(79)
    assert odd[0] == ("NAME", 17)
    assert odd[3] == ("IMAGE", 11)
    assert odd[4] == ("HASH", 12)
    # Another listing's own columns grow through the same helper.
    assert rows_mod.expanded_columns(
        79, base=(("COVERAGE", 13),), grow={"COVERAGE"}
    ) == (("COVERAGE", 79),)


def test_widened_rows_keep_the_columns_and_fit_long_content(
    monkeypatch,
) -> None:
    """#347: a row rendered at the widened widths keeps the
    columns — every cell pads to its column's width, the header's
    labels ride the same offsets — and the content the fixed
    widths clipped (a long name, a long image reference) reads
    whole."""
    pinned_clock(monkeypatch)
    columns = rows_mod.expanded_columns(152)  # 78 spare: NAME 53, IMAGE 48
    wide = rows_mod.row_content(
        {**row(name="n" * 40), "image_ref": "ghcr.internal.example/debian:13"},
        columns=columns,
    ).plain
    header = rows_mod.list_header(columns)
    assert "n" * 40 in wide
    assert "ghcr.internal.example/debian:13" in wide
    assert cell_len(header[: header.index("STATUS")]) == cell_len(
        wide[: wide.index("● stopped")]
    )
    assert cell_len(header[: header.index("CREATED")]) == cell_len(
        wide[: wide.index("2d ago")]
    )


def test_a_resize_before_the_listing_builds_keeps_its_widths() -> None:
    """#347: a resize event that lands while the screen still
    composes (before its widgets mount) sets the columns and
    paints nothing — the first rows build at the widths when they
    land."""
    screen = main_screen_mod.MainScreen()
    screen.on_resize(events.Resize(Size(200, 24), Size(200, 24)))
    assert screen.columns[0] == ("NAME", 74)  # 120 spare, halved
    assert screen.columns[3] == ("IMAGE", 69)


def test_the_created_column_buckets_by_the_pinned_rule() -> None:
    """#350: the CREATED column reads a relative label, bucketed
    by one pinned rule over whole calendar days between the
    creation and the clock — today and yesterday for the first
    two days, ``Nd ago`` under a week, ``Nw ago`` under a month
    (13 days reads ``1w ago``), ``Nmo ago`` under a year, ``Ny
    ago`` past it. The rule reads calendar days, not 24-hour
    spans: a stamp 20 hours old that crossed midnight reads
    yesterday. A clock that trails its stamp (skew) stays at
    today, and a stamp that is missing or unparseable reads
    ``-``."""
    label = rows_mod.created_label
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    assert label(None) == "-"
    assert label("") == "-"
    assert label("not a stamp") == "-"
    assert label(now.isoformat(), now) == "today"
    # Skew: the stamp sits after the clock.
    assert label("2026-06-16T00:00:00Z", now) == "today"
    # Calendar days: 20 hours that crossed midnight read
    # yesterday.
    assert label("2026-06-14T16:00:00Z", now) == "yesterday"
    # The stamp reads in the clock's own calendar day: the same
    # stamp, 16:00 UTC on the 14th, is already the 15th at UTC+13
    # — the operator's day reads it today (a dropped conversion
    # would read yesterday).
    late = datetime(2026, 6, 15, 8, 0, 0, tzinfo=timezone(timedelta(hours=13)))
    assert label("2026-06-14T16:00:00Z", late) == "today"
    for days, expected in (
        (2, "2d ago"),
        (6, "6d ago"),
        (7, "1w ago"),
        (13, "1w ago"),
        (29, "4w ago"),
        (30, "1mo ago"),
        (364, "12mo ago"),
        (365, "1y ago"),
        (400, "1y ago"),
        (730, "2y ago"),
    ):
        stamp = (now - timedelta(days=days)).isoformat()
        assert label(stamp, now) == expected, days


async def test_the_listing_header_row_shows_with_rows() -> None:
    """#347: the column labels ride above the rows; the empty
    state takes the header's place when the last row leaves."""
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        columns = app.query_one("#columns", Static)
        await wait_for(lambda: columns.display)
        await wait_for(lambda: "alpha" in row_text(app, 0))
        # The header's labels line up with the row's cells on the
        # rendered screen — content_region, not region: padding
        # shifts the content box, and region stays 0 under either.
        # The first row needs its layout settled first — the
        # frame's layout lands one refresh after its content.
        first = app.query_one("#rows").children[0]
        await wait_for(lambda: first.content_region.width > 0)
        assert columns.content_region.x == first.content_region.x
        data.rows = []
        await pilot.press("r")
        await wait_for(lambda: list_children(app) == 0)
        assert not columns.display


async def test_the_listing_widens_with_the_terminal(monkeypatch) -> None:
    """#347: a wider terminal widens the listing — the name and
    image columns share the spare cells, a name the fixed widths
    clipped reads whole, and the header's labels line up with the
    repainted rows' cells. A move that changes no widths (a
    height-only resize) repaints nothing."""
    scripted_link(monkeypatch, [])
    data = FakeData([row(name="n" * 40)])
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(lambda: "…" in row_text(app, 0))  # clipped at 80
        await pilot.resize_terminal(156, 24)
        await wait_for(lambda: "n" * 40 in row_text(app, 0))
        header = str(app.query_one("#columns", Static).content)
        plain = row_text(app, 0)
        assert cell_len(header[: header.index("STATUS")]) == cell_len(
            plain[: plain.index("● stopped")]
        )
        # A height-only move leaves the widths where they were —
        # the header stands as the widening pass painted it.
        await pilot.resize_terminal(156, 40)
        await pilot.pause()
        assert str(app.query_one("#columns", Static).content) == header


async def test_the_listing_renders_inside_a_frame(monkeypatch) -> None:
    """#349: the listing — header row and rows together — renders
    inside a rounded border, the same framing the create form
    carries, so the rows read as one framed table between the
    status bar and the footer; the status bar above stays a
    borderless line, and the create form keeps its framing."""
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 1)
        listing = app.query_one("#listing")
        primary = Color.parse(app.theme_variables["primary"])
        assert listing.styles.border_top == ("round", primary)
        assert {edge for edge, _color in listing.styles.border} == {"round"}
        # The rows sit inside the frame: the content starts past
        # the border's column — waited, not assumed, because the
        # border's inset applies on a layout pass a slow host can
        # run after the rows land (CI saw x=1 with the frame
        # still pending).
        await wait_for(lambda: app.query_one("#columns").content_region.x >= 2)
        # The status bar above stays a borderless line.
        assert app.query_one("#status").styles.border_top != (
            "round",
            primary,
        )
        # The create form keeps its own framing.
        await press_until(
            pilot, "c", lambda: type(app.screen).__name__ == "CreateScreen"
        )
        form = app.screen.query_one("#form")
        assert form.styles.border_top == ("round", primary)


async def test_the_status_bar_weights_the_count_over_the_url(
    monkeypatch,
) -> None:
    """#349: the workspace count reads in the bold default
    foreground — the fact that moves while the operator works —
    and the daemon's URL rides after it in muted text; at 80
    columns the status bar stays one line."""
    scripted_link(monkeypatch, [])
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:8660")
    data = FakeData([row(), row(id="ws-b", name="beta")])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "2 workspaces" in status_text(app))
        status = app.query_one("#status", Static)

        def segments():
            return [s for s in status.render_line(0) if s.text.strip()]

        await wait_for(lambda: len(segments()) >= 2)
        count = next(s for s in segments() if "2 workspaces" in s.text)
        url = next(s for s in segments() if "127.0.0.1:8660" in s.text)
        assert count.style.bold
        assert not url.style.bold
        # Muted: dimmer than the count's default foreground.
        assert sum(url.style.color.triplet) < sum(count.style.color.triplet)
        # One line at the 80-column terminal.
        assert status.size.height == 1


async def test_a_long_daemon_url_keeps_the_status_bar_one_line(
    monkeypatch,
) -> None:
    """#349: a long MSKSC_URL clips to its budget (the middle
    ellipsis keeping the port half) so the standing line stays one
    row at 80 columns — the URL is a hint, not data."""
    long_url = "https://msks-daemon.really-long-hostname.example.internal:8660"
    monkeypatch.setenv("MSKSC_URL", long_url)
    content = detail_mod.status_content(2, long_url)
    assert "…" in content.plain and "8660" in content.plain
    assert cell_len(content.plain) <= 78
    scripted_link(monkeypatch, [])
    data = FakeData([row(), row(id="ws-b", name="beta")])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "2 workspaces" in status_text(app))
        status = app.query_one("#status", Static)
        assert status.size.height == 1


def test_the_state_summary_reads_each_shape() -> None:
    """#853: the summary's shapes — no rows read no summary, one
    state reads ``all <state>``, mixed states read each state's
    count in the lifecycle order the STATUS column sorts in, and
    a status the vocabulary does not know reads after the known
    ones."""
    assert detail_mod.state_summary([]) is None
    same = [row(), row(id="ws-b"), row(id="ws-c")]
    assert detail_mod.state_summary(same) == "all stopped"
    # One workspace reads the same all-form.
    assert detail_mod.state_summary([row()]) == "all stopped"
    # Two unknown statuses tiebreak by name.
    unknown = [row(status="exploded"), row(id="ws-b", status="altered")]
    assert detail_mod.state_summary(unknown) == "1 altered 1 exploded"
    mixed = [
        row(),
        row(id="ws-b"),
        row(id="ws-c", status="running"),
        row(id="ws-d", status="created"),
        row(id="ws-e", status="exploded"),
    ]
    assert (
        detail_mod.state_summary(mixed)
        == "1 created 1 running 2 stopped 1 exploded"
    )


def test_the_state_summary_wins_cells_before_the_url() -> None:
    """#853: the summary takes its cells whole and the URL crops
    first — the clip budget is the line's remainder, so the
    standing line stays inside its one-row span at 80 columns
    with the URL present."""
    long_url = "https://msks-daemon.really-long-hostname.example.internal:8660"
    content = detail_mod.status_content(4, long_url, "1 running 3 stopped")
    assert "1 running 3 stopped" in content.plain
    assert "8660" in content.plain
    assert cell_len(content.plain) <= 78


def test_the_skew_marker_reads_each_shape() -> None:
    """#852: the marker names both words when the daemon's
    /health version and the client's differ, and every unknown
    or equal side reads None — the same silence the CLI's notice
    keeps (#706). A word longer than a release's clips both ends
    rather than push the marker past the line's span."""
    mine = detail_mod.__version__
    assert detail_mod.skew_marker(None) is None
    assert detail_mod.skew_marker({"status": "ok"}) is None
    assert detail_mod.skew_marker({"version": ""}) is None
    assert detail_mod.skew_marker({"version": 7}) is None
    assert detail_mod.skew_marker({"version": mine}) is None
    assert (
        detail_mod.skew_marker({"version": "9.9.9"})
        == f"msksd 9.9.9 ≠ client {mine}"
    )
    long_word = "1.0.0.dev0+git-abcdef1234567"
    theirs = detail_mod.skew_marker({"version": long_word})
    assert theirs is not None  # a long word still marks
    assert theirs.startswith("msksd 1.0.0")
    assert "…" in theirs
    bound = 6 + detail_mod.SKEW_WORD_W + 3 + 7 + detail_mod.SKEW_WORD_W
    assert cell_len(theirs) <= bound
    # A junk word's control codes drop (a BEL would desync the
    # warning span; a newline would split the one-row line), and
    # a word that is only control codes reads as an unknown side.
    scrubbed = detail_mod.skew_marker({"version": "9.9.9\n\x07x"})
    assert scrubbed is not None  # the junk word still marks
    assert "\n" not in scrubbed and "\x07" not in scrubbed
    assert scrubbed.startswith("msksd 9.9.9x")
    assert detail_mod.skew_marker({"version": "\x07\n"}) is None
    # A junk wrapper around an exactly-matching word is equality
    # once printed, not a standing self-contradictory marker
    # (review round: the raw compare ran before the scrub).
    assert (
        detail_mod.skew_marker({"version": detail_mod.__version__ + "\n"})
        is None
    )
    assert detail_mod.skew_marker({"version": " \x7f "}) is None


def test_mem_value_reads_the_honest_dash() -> None:
    """#849: a row whose daemon predates the mem field renders
    the honest dash, and a row carrying the field renders its
    binary unit."""
    assert detail_mod.mem_value(None) == "-"
    assert "8" in detail_mod.mem_value(8192)


def test_the_skew_marker_wins_cells_before_the_url() -> None:
    """#852: the marker rides last in the warning color and gives
    no cell up: the URL crops to its floor first, then the
    summary clips, so the line keeps its one-row span at 80
    columns with the count, the URL, and the marker all
    present."""
    long_url = "https://msks-daemon.really-long-hostname.example.internal:8660"
    marker = detail_mod.skew_marker({"version": "9.9.9"})
    assert marker is not None  # the skewing version marks
    content = detail_mod.status_content(
        4, long_url, "1 running 3 stopped", skew=marker
    )
    assert marker in content.plain
    assert "8660" in content.plain
    assert cell_len(content.plain) <= 78
    warn = [
        s for s in content.spans if s.style == detail_mod.SKEW_MARKER_COLOR
    ]
    assert len(warn) == 1
    assert content.plain[warn[0].start : warn[0].end] == marker
    # A summary the overrun would eat past recognition leaves the
    # line before the marker does.
    dropped = detail_mod.status_content(
        4, long_url, "1 running 3 stopped 1 created", skew="m" * 40
    )
    assert "m" * 40 in dropped.plain
    assert cell_len(dropped.plain) <= 78
    # The invariant holds at the marker's own worst width — both
    # words at the cell ceiling — with and without a summary:
    # the URL's floor yields to the marker down to one cell, so
    # the crop never eats the marker's last cell (review round:
    # the floor held and a 48-cell marker overran by one).
    fat = f"msksd {'1' * 16} ≠ client {'2' * 16}"
    assert cell_len(fat) == 48
    bare = detail_mod.status_content(4, long_url, None, skew=fat)
    assert fat in bare.plain
    assert cell_len(bare.plain) <= 78
    mixed = detail_mod.status_content(
        4, long_url, "1 running 3 stopped", skew=fat
    )
    assert fat in mixed.plain
    assert cell_len(mixed.plain) <= 78


def test_the_down_marker_shares_the_tail_with_the_skew() -> None:
    """#904: the daemon-down marker rides last beside a standing
    skew marker, both keep the warning color and their cells, and
    the line keeps its one-row span at 80 columns."""
    long_url = "https://msks-daemon.really-long-hostname.example.internal:8660"
    marker = detail_mod.skew_marker({"version": "9.9.9"})
    assert marker is not None  # the skewing version marks
    content = detail_mod.status_content(
        4,
        long_url,
        "1 running 3 stopped",
        skew=marker,
        down=detail_mod.DAEMON_DOWN_MARKER,
    )
    assert marker in content.plain
    assert detail_mod.DAEMON_DOWN_MARKER in content.plain
    assert content.plain.index(marker) < content.plain.index(
        detail_mod.DAEMON_DOWN_MARKER
    )
    assert cell_len(content.plain) <= 78
    warn = [
        s for s in content.spans if s.style == detail_mod.SKEW_MARKER_COLOR
    ]
    assert len(warn) == 2
    covered = {content.plain[s.start : s.end] for s in warn}
    assert covered == {marker, detail_mod.DAEMON_DOWN_MARKER}
    # Alone, the down marker takes the same tail.
    solo = detail_mod.status_content(
        2, long_url, None, down=detail_mod.DAEMON_DOWN_MARKER
    )
    assert detail_mod.DAEMON_DOWN_MARKER in solo.plain
    assert cell_len(solo.plain) <= 78


async def test_the_version_skew_marker_appears_and_leaves(
    monkeypatch,
) -> None:
    """#852: the standing line carries the both-words marker in
    the warning color while the daemon's /health version and the
    client's differ, refreshes with the listing, and the marker
    leaves when the versions agree again."""
    scripted_link(monkeypatch, [])
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:8660")
    data = FakeData([row()])
    data.health_doc = {"version": "9.9.9"}
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "msksd 9.9.9" in status_text(app))
        assert "≠" in status_text(app)
        assert detail_mod.__version__ in status_text(app)
        # A dial that fails keeps the standing marker — a probe
        # timeout is not an all-clear (the storage cache keeps its
        # figures the same way). The row count's move proves the
        # refresh landed and repainted.
        data.rows = [row(), row(id="ws-b")]
        data.health_doc = None
        app.screen.action_refresh()
        await wait_for(lambda: "2 workspaces" in status_text(app))
        assert "msksd 9.9.9" in status_text(app)
        data.health_doc = {"version": detail_mod.__version__}
        app.screen.action_refresh()
        await wait_for(lambda: "msksd" not in status_text(app))
        assert "≠" not in status_text(app)


async def test_the_status_bar_reads_all_for_one_state(
    monkeypatch,
) -> None:
    """#853: a fleet in one state reads ``all <state>`` beside
    the count; an empty fleet reads the count alone."""
    scripted_link(monkeypatch, [])
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:8660")
    data = FakeData([row(), row(id="ws-b"), row(id="ws-c")])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "3 workspaces" in status_text(app))
        assert " 3 workspaces  ·  all stopped  ·  " in status_text(app)
        data.rows = []
        app.screen.action_refresh()
        await wait_for(lambda: "0 workspaces" in status_text(app))
        assert "all " not in status_text(app)
        data.rows = [row(status="running")]
        app.screen.action_refresh()
        await wait_for(lambda: "1 workspace" in status_text(app))
        assert " 1 workspace  ·  all running  ·  " in status_text(app)


async def test_the_status_bar_counts_mixed_states(
    monkeypatch,
) -> None:
    """#853: mixed states read each state's count in the
    lifecycle order, every state distinct included, and the line
    keeps its one row at 80 columns with the URL present."""
    scripted_link(monkeypatch, [])
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:8660")
    data = FakeData(
        [
            row(),
            row(id="ws-b"),
            row(id="ws-c"),
            row(id="ws-d", status="running"),
        ]
    )
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "4 workspaces" in status_text(app))
        assert "4 workspaces  ·  1 running 3 stopped" in status_text(app)
        data.rows = [
            row(status="created"),
            row(id="ws-b", status="running"),
            row(id="ws-c", status="stopped"),
        ]
        app.screen.action_refresh()
        await wait_for(
            lambda: "1 created 1 running 1 stopped" in status_text(app)
        )
        status = app.query_one("#status", Static)
        assert status.size.height == 1


async def test_the_status_summary_follows_the_pushed_frames(
    monkeypatch,
) -> None:
    """#853 over #1019: the summary derives from the rows the
    listing refresh holds, and the refresh a listing-affecting
    frame pokes serves it — a fleet another surface moved reads
    its new standing on the pushed frame, without a keypress and
    without a timer."""
    factory = scripted_listing(monkeypatch, [])
    data = FakeData([row(), row(id="ws-b")])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "all stopped" in status_text(app))
        data.rows = [row(status="running"), row(id="ws-b", status="running")]
        # The hub's frame through the scripted socket: a status
        # transition pokes the listing's refresh.
        factory.made[0].push(
            '{"event": "workspace.status", '
            '"data": {"id": "ws-a", "status": "running"}}'
        )
        await wait_for(lambda: "all running" in status_text(app))


def test_listing_frame_classifies() -> None:
    """#1019: the listing's classifier — the frames that move the
    listing (the workspace lifecycle family, the volume moves,
    a mode switch) against the families that paint through their
    own surfaces."""
    assert main_screen_mod.listing_frame(
        {"event": "workspace.created", "data": {"id": "ws-a"}}
    )
    assert main_screen_mod.listing_frame(
        {"event": "home.exported", "data": {"id": "ws-a"}}
    )
    assert main_screen_mod.listing_frame(
        {"event": "image.changed", "data": {"ref": "debian-13:2026.09"}}
    )
    assert main_screen_mod.listing_frame(
        {"event": "egress.rules", "data": {"workspace_id": "ws-a"}}
    )
    assert not main_screen_mod.listing_frame(
        {"event": "proxy.listening", "data": {"id": "ws-a"}}
    )
    assert not main_screen_mod.listing_frame(
        {"event": "secret.sighting", "data": {}}
    )
    assert not main_screen_mod.listing_frame({})


async def test_a_frame_that_moves_nothing_pokes_nothing(
    monkeypatch,
) -> None:
    """#1019: a frame outside the listing's families lands on the
    socket and decides nothing — no refresh, no daemon read."""
    factory = scripted_listing(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "1 workspace" in status_text(app))
        # The startup pokes have settled before the frame is
        # pushed.
        await startup_quiet(pilot, app)
        fetches = data.fetches
        factory.made[0].push(
            '{"event": "proxy.listening", '
            '"data": {"id": "ws-a", "port": 2201}}'
        )
        await asyncio.sleep(0.2)
        await pilot.pause()
        assert data.fetches == fetches


async def test_a_dropped_socket_pokes_one_refresh(monkeypatch) -> None:
    """#904 over #1019: the socket's drop is the outage's earliest
    signal — the local watch pokes one refresh on the transition,
    and the probe's own reach outcome owns the down marker (the
    same land the refresh answers always took)."""
    scripted_listing(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "1 workspace" in status_text(app))
        screen = app.screen
        assert screen.link is not None
        # The scripted connection serves: the startup pokes settle
        # and the watch records the connected state without a
        # further poke.
        await startup_quiet(pilot, app)
        await wait_for(lambda: screen.link_state == link_mod.CONNECTED)
        fetches = data.fetches
        screen.link.state = link_mod.RECONNECTING
        await wait_for(lambda: data.fetches > fetches)
        # The state standing quiet: no further probes while the
        # marker is the report.
        fetches = data.fetches
        await asyncio.sleep(1.3)
        assert data.fetches == fetches


def test_the_default_listing_link_wires_the_poke() -> None:
    """The unpatched link factory wires the listing's refresh as
    both the frame poke and the reconnect poke (#1019) — the
    suite's quiet seam (conftest) replaces this one connection,
    so the real factory is read beside the patch. A screen
    without its link watches quietly, and a screen with it
    unmounts it closed."""
    screen = main_screen_mod.MainScreen()
    screen.on_unmount()  # no link stands: the quiet no-op
    screen.local_tick()  # the watch without its link decides nothing
    # conftest's quiet seam binds the unpatched factory beside its
    # patch (#1019); the class attribute is runtime-added there.
    link = screen.make_real_link()  # ty: ignore[unresolved-attribute]
    assert isinstance(link, main_screen_mod.ListingLink)
    assert link.on_event == screen.refresh_rows
    assert link.on_connect == screen.refresh_rows
    screen.link = link
    screen.on_unmount()  # the subscriber closes with the screen
    screen.on_unmount()  # a second close is the quiet no-op


async def test_a_unix_daemon_url_shows_its_path_decoded(
    monkeypatch,
) -> None:
    """#779: the transport address quotes the socket path into the
    URL's authority; the status line shows the app's display URL,
    which decodes it — the operator reads
    `/run/user/1001/msks/msksd.sock`, not `%2Frun%2Fus…`, on one
    row within the budget."""
    monkeypatch.delenv("MSKSC_URL", raising=False)
    monkeypatch.setenv("MSKSC_SOCKET", "/run/user/1001/msks/msksd.sock")
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "1 workspace" in status_text(app))
        assert "%2F" not in status_text(app)
        assert "http+unix:///run/user/1001/msks/msksd.sock" in status_text(app)
        status = app.query_one("#status", Static)
        assert status.size.height == 1


async def test_a_long_flash_keeps_the_status_bar_one_line(
    monkeypatch,
) -> None:
    """#359: a flash longer than the terminal's width — a refusal
    that echoes operator-typed references back — renders on the
    bar's one row, the head of the message readable and an
    ellipsis marking the cut, so the listing below holds its
    place through the flash's TTL instead of reflowing on every
    tick."""
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    refusal = "remove failed: " + "daemon refused: " * 10 + "no room"
    assert len(refusal) > 150  # wider than the 80-column terminal
    async with app.run_test(size=(80, 24)) as pilot:
        await wait_for(lambda: list_children(app) == 1)
        listing_y = app.query_one("#listing").region.y
        app.flash(refusal)
        await wait_for(lambda: "remove failed" in status_text(app))
        # Lay the flashed bar out before measuring — the wait sees
        # the content land, not the reflow it causes.
        await pilot.pause()
        status = app.query_one("#status", Static)
        # One row at 80 columns, the listing unmoved below it.
        assert status.region.height == 1
        assert app.query_one("#listing").region.y == listing_y
        line = "".join(s.text for s in status.render_line(0))
        assert cell_len(line) <= 80
        assert line.lstrip().startswith("remove failed: daemon refused")
        assert line.rstrip().endswith("…")  # the cut, marked
        # A refusal that spans lines crops the same way: flash_safe
        # collapses it to one line, so the cut stays marked.
        assert "\n" not in main_app.flash_safe("one\ntwo[/x")
        app.flash(
            main_app.flash_safe("remove failed: " + "daemon refused:\n" * 10)
        )
        await wait_for(lambda: "remove failed" in status_text(app))
        await pilot.pause()  # lay the flashed bar out
        assert status.region.height == 1
        line = "".join(s.text for s in status.render_line(0))
        assert line.lstrip().startswith("remove failed: daemon refused")
        assert line.rstrip().endswith("…")  # the cut, marked


async def test_the_pages_consent_line_keeps_one_row(
    monkeypatch,
) -> None:
    """#359/#366: the page's consent line — the surface the page's
    own flashes own — keeps its one row. A stack of five grants
    collapses to the count with the nearest expiry (#366), so the
    standing line reads whole at 80 columns — no hostname run to
    the terminal's edge — and a long refusal flash still crops at
    the edge with an ellipsis marking the cut, so the page's
    layout holds and the action list keeps its place."""
    long_grants = frame(
        "egress.rules",
        {
            "workspace_id": WS,
            "mode": "interactive",
            "allow_list": [],
            "allowed": [
                {
                    "id": f"a{i}",
                    "dest_host": f"service-{i}.internal.example.corp",
                    "dest_port": 443,
                    "decision": "allowed",
                    "duration": "5m",
                    "decided_at": time.time() + 90,  # nearest expiry: 6m
                    "decided_by": "token",
                }
                for i in range(5)
            ],
            "denied": [],
        },
    )
    scripted_link(monkeypatch, [long_grants])
    data = FakeData([row()])
    app, _ = make_app(data)
    refusal = "remove failed: " + "daemon refused: " * 10 + "no room"
    async with app.run_test(size=(80, 24)) as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: "5 grants" in consent_text(app))
        await pilot.pause()  # lay the standing line out
        consent = app.screen.query_one("#consent", Static)
        assert consent.region.height == 1
        line = "".join(s.text for s in consent.render_line(0))
        # The summary reads whole: no grant run to the edge, no cut.
        assert "5 grants · next expires 6m" in line
        assert "service-0.internal.example.corp" not in line
        assert not line.rstrip().endswith("…")
        assert cell_len(line) <= 80
        actions_y = app.screen.query_one("#page").region.y
        page.flash(refusal)
        await wait_for(lambda: "remove failed" in consent_text(app))
        await pilot.pause()  # lay the flashed line out
        assert consent.region.height == 1
        assert app.screen.query_one("#page").region.y == actions_y
        line = "".join(s.text for s in consent.render_line(0))
        assert line.lstrip().startswith("remove failed: daemon refused")
        assert line.rstrip().endswith("…")  # the cut, marked


async def test_a_scrolling_list_keeps_the_created_label(
    monkeypatch,
) -> None:
    """#349/#350: the frame's border and the scrollbar both spend
    cells of the 80-column row — the widest label the created
    column reads (``yesterday``) still renders whole on the first
    row of a list long enough to scroll."""
    # The pinned clock sits one day past the fixture stamp (Jan
    # 2), so the created cell reads "yesterday" — the widest
    # label the pinned rule renders.
    monkeypatch.setattr(
        ages_mod,
        "clock_now",
        lambda: datetime.fromisoformat("2026-01-03T12:00:00"),
    )
    rows = [
        dict(row(), name=f"ws-{i:02d}", id=f"ws-{i:02d}") for i in range(30)
    ]
    data = FakeData(rows)
    app, _ = make_app(data)
    async with app.run_test(size=(80, 24)):
        await wait_for(lambda: list_children(app) == 30)
        first = app.query_one("#rows").children[0]

        def first_static():
            """The row's inner Static, or None while the compose
            stream lags the row count (the suite's known rule)."""
            try:
                return first.query_one(Static)
            except NoMatches:
                return None

        await wait_for(lambda: first_static() is not None)
        await wait_for(
            lambda: (s := first_static()) is not None and s.region.width > 0
        )
        rendered = "".join(seg.text for seg in first_static().render_line(0))
        assert "yesterday" in rendered
        assert cell_len(rendered) <= 74


async def test_the_status_column_carries_its_states_color(
    monkeypatch,
) -> None:
    """#348, #470 S1, #850: the status cell alone carries a
    color — the cue dot rides with the word — graded by state
    class: running in the theme's success color, the resting
    states in the muted text color, the transitional and lost
    states in the warning and error colors — while the name,
    egress, image, and date keep the default foreground. The
    colors are theme variables the render resolves against
    the active theme, and each row carries its status as a
    class."""
    pinned_clock(monkeypatch)  # the created cell reads "2d ago"
    data = FakeData(
        [
            row(status="stopped"),
            row(id="ws-b", name="beta", status="created"),
            row(id="ws-c", name="gamma", status="starting"),
            row(id="ws-d", name="delta", status="unknown"),
            row(id="ws-e", name="epsilon", status="running"),
        ]
    )
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 5)
        rows = app.query_one("#rows")
        # The listing's rows are the workspaces alone (#431: the
        # branch row is gone; `e` opens the secrets page).
        workspace_rows = [
            child
            for child in rows.children
            if getattr(child, "workspace_id", None)
        ]

        def row_static(item):
            """The row's inner Static, or None while it is still
            mounting (the compose stream lags the row count)."""
            try:
                return item.query_one(Static)
            except NoMatches:
                return None

        def row_segments(item):
            """The row's rendered segments, or None before the
            first render."""
            static = row_static(item)
            if static is None:
                return None
            segs = [s for s in static.render_line(0) if s.text.strip()]
            return segs or None

        await wait_for(
            lambda: all(row_segments(item) for item in workspace_rows)
        )
        # The highlight composes its own color over the row it
        # sits on, so the exact theme-color checks ride the four
        # unfocused rows: walk the highlight to the last one.
        await pilot.press("down", "down", "down", "down")
        await wait_for(
            lambda: (
                "-highlight" in workspace_rows[4].classes
                and "-highlight" not in workspace_rows[0].classes
            )
        )
        muted = rows_mod.muted_style(app.theme_variables)
        for item, name, style, status in zip(
            workspace_rows,
            ("alpha", "beta", "gamma", "delta", "epsilon"),
            (muted, muted, "$warning", "$error", "$success"),
            ("stopped", "created", "starting", "unknown", "running"),
            strict=True,
        ):
            static = row_static(item)
            content = static.content
            # The status span covers the cue cell (dot and word),
            # the row's class is the status itself — and a
            # focused row adds the bold name cue beside it (#470
            # S3).
            (status_span,) = [
                span
                for span in content.spans
                if content.plain[span.start : span.end] == f"● {status}"
            ]
            assert status_span.style == style
            assert status in item.classes
            # The rendered segments carry the acceptance colors:
            # the status takes its state's theme color while the
            # name and the date share the row's default
            # foreground — the same color both plain columns
            # share, whatever the highlight does to the row.
            segs = row_segments(item)

            def segment(text):
                return next(s for s in segs if text in s.text)

            rendered = tuple(segment(status).style.color.triplet)
            name_color = tuple(segment(name).style.color.triplet)
            date_color = tuple(segment("2d ago").style.color.triplet)
            if status == "running":
                # The focused row composes the highlight over the
                # span, so its status stands out from its own
                # name without matching the raw theme color — and
                # its name carries the bold cue (#470 S3) while
                # the date keeps the row's plain foreground.
                assert rendered != name_color
                assert segment(name).style.bold
            elif status in ("stopped", "created"):
                # The resting states render muted (#850): dimmer
                # than the row's plain foreground, and not the
                # warning color the abnormal states carry — the
                # cue dot alone keeps the state visible.
                assert (
                    rendered != Color.parse(app.theme_variables["warning"]).rgb
                )
                assert sum(rendered) < sum(name_color)
                assert date_color == name_color
            elif status == "starting":
                assert (
                    rendered == Color.parse(app.theme_variables["warning"]).rgb
                )
                assert date_color == name_color
            else:  # unknown: the lost states take the error color
                assert (
                    rendered == Color.parse(app.theme_variables["error"]).rgb
                )
                assert date_color == name_color

        # The focused row's name carries the bold cue (#470 S3):
        # a span a weak theme's bar cannot lose.
        focused = rows.highlighted_child
        focused_content = focused.query_one(Static).content
        assert any(
            span.style == "$text bold" for span in focused_content.spans
        )


def test_the_status_colors_grade_by_state() -> None:
    """#850: the status colors grade by state class — every one
    of the vocabulary's eight statuses lands in its class's
    color (running the success color, the resting states the
    muted text color, the lost states the error color, and
    every other state — starting, stopping, paused among them —
    the warning color), and a status the map does not know
    still takes the warning color, so a vocabulary the daemon
    grows stands out. A status that does not read as one ASCII
    CSS word names the row ``other`` (Textual's class names are
    ASCII — a wider word would raise, so the guard hands it the
    bucket class instead)."""
    from msks.model.workspaces import WORKSPACE_STATUSES

    muted = rows_mod.muted_style({})
    graded = {
        "running": "$success",
        "stopped": muted,
        "created": muted,
        "starting": "$warning",
        "stopping": "$warning",
        "paused": "$warning",
        "absent": "$error",
        "unknown": "$error",
    }
    assert set(WORKSPACE_STATUSES) == set(graded)
    for status in WORKSPACE_STATUSES:
        assert rows_mod.status_color(status) == graded[status]
    assert rows_mod.status_color("migrating") == "$warning"
    assert rows_mod.status_text("paused") == "● paused"
    assert rows_mod.status_class("paused") == "paused"
    assert rows_mod.status_class("not running") == "other"
    assert rows_mod.status_class("") == "other"
    assert rows_mod.status_class("статус") == "other"
    assert rows_mod.status_class("状態") == "other"


def test_the_muted_style_rides_the_theme_ratio() -> None:
    """#348: the muted color rides the theme's text variable at
    the theme's own muted ratio, and falls back to the 60%
    Textual's own themes use when a theme spells its muted color
    without a ratio."""
    assert rows_mod.muted_style({"text-muted": "auto 60%"}) == "$text 60%"
    assert rows_mod.muted_style({"text-muted": "auto 40%"}) == "$text 40%"
    assert rows_mod.muted_style({"text-muted": "#888888"}) == "$text 60%"
    assert rows_mod.muted_style({}) == "$text 60%"


def test_the_flash_line_expires() -> None:
    flash = FlashLine()
    assert flash.text("default") == "default"
    flash.set("held")
    assert flash.text("default") == "held"
    flash.until = 0.0
    assert flash.text("default") == "default"


# -- the ? overlay (#851) --------------------------------------------------


async def test_the_help_overlay_lists_the_screens_bindings() -> None:
    """#851: ``?`` opens the overlay over the list — every
    binding the screen carries, hidden ones included (the escape
    leave, the ``?`` itself), each with its action label and the
    footer's own key glyphs. The list derives from the screen's
    BINDINGS, so a new binding reaches the overlay without a
    second edit."""
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 1)
        await pilot.press("?")
        await wait_for(lambda: isinstance(app.screen, HelpScreen))
        overlay = app.screen
        assert str(overlay.query_one("#help-title", Static).content) == (
            "keys — workspaces list"
        )
        keys = overlay.query_one("#help-keys", Static).content
        # The overlay's list is the screen beneath's BINDINGS —
        # the same derivation the push runs — through the
        # footer's key glyphs.
        assert (
            keys.plain
            == help_content(
                screen_bindings(app.screen_stack[-2]), app.get_key_display
            ).plain
        )
        # Hidden bindings stand in the list beside the shown ones:
        # the escape the footer never paints, and the ? that
        # opened the overlay.
        lines = keys.plain.splitlines()
        assert "/    Jmp" in lines
        assert any(
            line.startswith("?") and line.endswith("Help") for line in lines
        )
        assert any(
            line.startswith("esc") and line.endswith("Quit") for line in lines
        )


async def test_any_key_closes_the_help_overlay() -> None:
    """#851: any key closes the overlay — the arrows (the
    spatial-navigation rule), escape, ``?`` again — and the
    dismiss key stops at the overlay: a ``c`` closes it without
    opening the create form beneath it."""
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 1)
        for key in ("down", "escape", "?", "c"):
            await pilot.press("?")
            await wait_for(lambda: isinstance(app.screen, HelpScreen))
            await pilot.press(key)
            await wait_for(lambda: on_main(app))
            assert not isinstance(app.screen, CreateScreen)


def test_every_screen_carries_the_help_key() -> None:
    """#851: every full screen of the tree — every ``Screen`` the
    tui package declares that is not a modal — carries the ``?``
    binding, the mixin that pushes the overlay, and its own
    overlay title. The enumeration walks the package, so a new
    page ships wired or this test names it."""
    import importlib
    import pkgutil

    import msks.client.tui as tui_pkg
    from msks.client.tui.consent_ui import ConsentPage
    from msks.client.tui.importer import ImagesScreen
    from msks.client.tui.proxies import ProxiesScreen
    from msks.client.tui.secrets import SecretAuditScreen, SecretsScreen

    pages = set()
    for module_info in pkgutil.walk_packages(
        tui_pkg.__path__, "msks.client.tui."
    ):
        module = importlib.import_module(module_info.name)
        for obj in vars(module).values():
            if (
                isinstance(obj, type)
                and issubclass(obj, Screen)
                and not issubclass(obj, ModalScreen)
                and obj.__module__ == module.__name__
            ):
                pages.add(obj)
    # The seven full screens the tree holds — the enumeration's
    # own pin, so a page the walk finds unplanned shows here.
    assert pages == {
        MainScreen,
        WorkspaceScreen,
        SecretsScreen,
        SecretAuditScreen,
        ConsentPage,
        ImagesScreen,
        ProxiesScreen,
    }
    titles = {
        MainScreen: "workspaces list",
        WorkspaceScreen: "workspace page",
        SecretsScreen: "secrets page",
        SecretAuditScreen: "secrets audit",
        ConsentPage: "egress consent page",
        ImagesScreen: "images page",
        ProxiesScreen: "proxies page",
    }
    for screen in pages:
        assert issubclass(screen, HelpKeys)
        assert screen.help_title == titles[screen]
        assert any(
            binding.key == "question_mark"
            for binding in screen_bindings(screen)
        )


def test_the_help_content_lines() -> None:
    """#851: the overlay's content arithmetic — keys padded to
    the widest and bold, a binding with no description reads its
    action's name, and the footer's glyphs render the keys
    (``slash`` renders ``/``); the bare key stands in when no
    formatter came."""
    content = help_content(
        [
            Binding("enter", "open", "Open"),
            Binding("slash", "search", "Jmp"),
            Binding("escape", "quit", show=False),
        ],
        lambda binding: {"enter": "enter", "slash": "/", "escape": "esc"}[
            binding.key
        ],
    )
    assert content.plain == "enter  Open\n/      Jmp\nesc    quit"
    assert [
        (span.start, span.end, content.plain[span.start : span.end])
        for span in content.spans
    ] == [(0, 5, "enter"), (12, 13, "/"), (23, 26, "esc")]
    assert all(span.style == "$text bold" for span in content.spans)
    # No formatter: the binding's key stands in, its own key
    # display ahead of it (the unit caller's shape).
    bare = help_content(
        [
            Binding("slash", "search", "Jmp"),
            Binding("f1", "help", "Help", key_display="??"),
        ]
    )
    assert bare.plain == "slash  Jmp\n??     Help"


def test_screen_bindings_skip_the_frameworks_own() -> None:
    """#851: the overlay's derivation — the screen's own classes'
    BINDINGS, hidden ones included, the framework's own bases
    (the Tab walk, the copy keys) excepted, a subclass's key
    overriding its base's."""

    class Base(Screen):
        BINDINGS = [Binding("q", "quit", "Quit")]

    class Leaf(Base):
        BINDINGS = [
            Binding("q", "back", "Back"),
            Binding("x", "revoke", "Revoke", show=False),
        ]

    bindings = screen_bindings(Leaf)
    assert [binding.key for binding in bindings] == ["q", "x"]
    assert bindings[0].action == "back"  # the subclass's key wins
    assert "tab" not in {binding.key for binding in bindings}
    assert "ctrl+c" not in {binding.key for binding in bindings}


# -- the coverage corners ---------------------------------------------------


async def test_the_refused_close_retries_slowly(monkeypatch) -> None:
    """A 4401 close labels itself and keeps retrying — the interval
    is the module's, patched here so the retry lands in test time."""
    monkeypatch.setattr(link_mod, "REFUSED_RETRY_INTERVAL", 0.3)
    factory = FakeFactory(
        [FakeWS([], close_code=4401), FakeWS([rules_frame()])]
    )
    link = DeciderLink(WS, ws_factory=factory, reconnect_delays=(0.01,))
    link.start()
    await wait_for(lambda: link.state == link_mod.REFUSED)
    await wait_for(lambda: len(factory.made) == 2)  # the retry dialed
    await wait_for(lambda: link.controller.rules is not None)
    link.stop()


async def test_the_link_survives_a_dial_failure() -> None:
    dials = []

    class Broken:
        def __init__(self):
            dials.append(1)

        def __aenter__(self):
            raise RuntimeError("dial failed")

        def __aexit__(self, *exc):
            return None

    link = DeciderLink(WS, ws_factory=Broken, reconnect_delays=(0.01,))
    link.start()
    # The initial state is already "reconnecting" — the second dial
    # is the proof the except path ran and the loop climbed its
    # ladder.
    await wait_for(lambda: len(dials) >= 2)
    link.stop()


async def test_the_link_reconnects_past_a_serving_error() -> None:
    class Exploding(FakeWS):
        async def __anext__(self) -> str:
            raise RuntimeError("view bug")

    factory = FakeFactory([Exploding([]), FakeWS([rules_frame()])])
    link = DeciderLink(WS, ws_factory=factory, reconnect_delays=(0.01,))
    link.start()
    await wait_for(lambda: link.controller.rules is not None)
    assert len(factory.made) == 2
    link.stop()


async def test_start_and_stop_are_idempotent() -> None:
    link = DeciderLink(WS, ws_factory=FakeFactory([]))
    link.stop()  # nothing started: a no-op
    link.start()
    link.start()  # already running: a no-op
    link.stop()
    await asyncio.sleep(0)
    assert link._task is None


def test_the_consent_line_names_a_rejection() -> None:
    link = DeciderLink(WS)
    link.state = link_mod.REJECTED
    link.reject_reason = "unknown workspace"
    assert "unknown workspace" in consent_line(link, row()).plain


def test_the_consent_line_parses_a_truncated_tag_in_the_reason() -> None:
    """A rejection reason carrying a truncated closing tag lands
    clean where the line goes — the workspace page's #consent
    Static renders the line as a Content whose plain text never
    parses markup (#752 carried #318's rule from the markup era:
    a bare [/ would raise there and kill the app mid-tick)."""
    link = DeciderLink(WS)
    link.state = link_mod.REJECTED
    link.reject_reason = "unknown workspace [/dev"
    line = consent_line(link, row())
    assert "unknown workspace [/dev" in line.plain  # plain, no parse


def test_the_consent_line_names_an_unusable_token() -> None:
    # The unusable-token state carries its reason to the screen
    # (#116 review): the operator sees where to look, not just a
    # label.
    link = DeciderLink(WS)
    link.state = link_mod.UNUSABLE_TOKEN
    link.reject_reason = "the token cannot ride the websocket handshake"
    assert "cannot ride" in consent_line(link, row()).plain


def grant_row(
    host: str, duration: str = "5m", decided_at: float | None = 900.0
) -> dict:
    """One allowed rule row for a scripted stack."""
    return {
        "id": host,
        "dest_host": host,
        "dest_port": 443,
        "decision": "allowed",
        "duration": duration,
        "decided_at": decided_at,
        "decided_by": "token",
    }


def grant_stack(allowed: list[dict]) -> str:
    """One rules frame carrying the given allowed rows."""
    return frame(
        "egress.rules",
        {
            "workspace_id": WS,
            "mode": "interactive",
            "allow_list": [],
            "allowed": allowed,
            "denied": [],
        },
    )


def pinned_controller(frames: list[str]):
    """A controller under a pinned clock — the countdown labels
    read the same on every run."""
    controller = ConsentController(clock=lambda: 1000.0, workspace_id=WS)
    for raw in frames:
        controller.apply_frame(raw)
    return controller


def test_the_consent_line_counts_a_stack_of_grants() -> None:
    """#366: one grant names itself — host, port, expiry; two or
    more collapse to the count with the nearest expiry (the
    open-ended verdicts out of the countdown), so a stack of
    grants keeps the line readable at 80 columns — every grant
    stays spelled out on the egress consent page. A
    stack with no countdown at all carries the count alone, and
    nothing in effect stays the honest absence."""
    controller = pinned_controller([])
    assert granted_line(controller) == "no active consent"
    controller = pinned_controller([grant_stack([grant_row("api.example")])])
    assert granted_line(controller) == "api.example:443 (3m left)"
    controller = pinned_controller(
        [
            grant_stack(
                [
                    grant_row("one.example", "15m", 800.0),
                    grant_row("two.example"),
                    grant_row("three.example", "forever", None),
                ]
            )
        ]
    )
    assert (
        granted_line(controller) == "3 grants · next expires 3m · e to review"
    )
    controller = pinned_controller(
        [
            grant_stack(
                [
                    grant_row("one.example", "forever", None),
                    grant_row("two.example", "tilrestart", None),
                ]
            )
        ]
    )
    assert granted_line(controller) == "2 grants · e to review"


def test_the_default_flow_runners(monkeypatch) -> None:
    ran: list[tuple] = []

    monkeypatch.setattr(
        follow_mod, "run_workspace_shell", lambda ws: ran.append(("shell", ws))
    )
    run_follow_up((FLOW_SHELL, "w2"))
    assert ran == [("shell", "w2")]


def test_run_main_tui_pre_flights_the_env(monkeypatch) -> None:
    """The env and TLS context are read before the first screen
    draws; with them patched, one no-op app run returns success."""

    class QuietApp:
        def __init__(self, follow, data=None, conf=None):
            pass

        def run(self):
            return None

    monkeypatch.setattr(main_app, "require_terminal", lambda: None)
    monkeypatch.setenv("MSKSC_URL", "https://api.test")
    monkeypatch.setenv("MSKSC_TOKEN", "tok")
    monkeypatch.setattr(main_app, "shared_ssl", lambda: None)
    monkeypatch.setattr(main_app, "MsksTuiApp", QuietApp)
    assert main_app.run_main_tui() == 0


async def test_the_r_key_refreshes_and_q_quits(monkeypatch) -> None:
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))
        fetches = data.fetches
        await pilot.press("r")
        await wait_for(lambda: data.fetches > fetches)
        # q quits the tree: the app exits, the context returns.
        await pilot.press("q")


async def test_a_refused_remove_decides_nothing(monkeypatch) -> None:
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))
        # press_until, not one press: a key landing in the list
        # rebuild's swap window reads as nothing focused and no-ops
        # — no poll window survives a swallowed press (#322).
        await press_until(
            pilot, "D", lambda: type(app.screen).__name__ == "ConfirmScreen"
        )
        await pilot.press("n")
        await wait_for(lambda: on_main(app))
        assert "remove" not in [call[0] for call in data.calls]


async def test_a_reopen_that_finds_nothing_stays_on_the_list(
    monkeypatch,
) -> None:
    scripted_link(monkeypatch, [])
    follow = TuiFollow()
    follow.reopen = "ghost"
    app = MsksTuiApp(follow, data=FakeData([row()]))
    async with app.run_test() as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))
        await pilot.pause()


async def test_a_reopen_that_cannot_list_stays_quiet(monkeypatch) -> None:
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    data.fail.add("workspaces")
    follow = TuiFollow()
    follow.reopen = "alpha"
    app = MsksTuiApp(follow, data=data)
    async with app.run_test() as pilot:
        await wait_for(lambda: on_main(app))
        await pilot.pause()


async def test_a_page_that_cannot_refresh_keeps_its_row(monkeypatch) -> None:
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    data.fail.add("workspaces")
    app, _ = make_app(data)
    async with app.run_test():
        app.push_screen(WorkspaceScreen(data.rows[0]))
        await wait_for(lambda: on_page(app))
        await wait_for(lambda: "api.example:443" in consent_text(app))
        assert WS in meta_text(app)  # the stale row still paints


async def test_a_proxy_read_that_will_not_come_keeps_the_line(
    monkeypatch,
) -> None:
    """A refused proxies listing keeps the page's compact line as
    it was (#809): the seam's RestFailure answers nothing, and the
    painted ports stand beside a standing page."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    data.proxy_rows = [
        {
            "id": 1,
            "workspace_id": WS,
            "direction": "forward",
            "listen_port": 9990,
            "target_port": 9991,
            "status": "listening",
            "reason": None,
        }
    ]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        line = page.query_one("#proxy-line", Static)

        def painted() -> str:
            return "".join(seg.text for seg in line.render_line(0))

        await wait_for(lambda: "9990" in painted())
        data.fail.add("workspace-proxies")
        page.refresh_proxies()
        await wait_for(lambda: data.proxies_fetches >= 2)
        await pilot.pause()
        assert "9990" in painted()  # the refusal keeps the painted ports


async def test_the_headers_count_follows_the_shells(monkeypatch) -> None:
    """#858 on the workspace page, over #1019: the host's open
    shells ride the header beside the status (the page's local
    tick lands them — the records are client-side state), and the
    segment leaves with the last shell's close."""
    scripted_link(monkeypatch, [rules_frame()])
    from msks.client import sshsessions

    record = sshsessions.record_path(WS, 4242)
    sshsessions.write_record(
        record, WS, 4242, "f8x2n", sshsessions.clock_now()
    )
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: "1 shell open" in header_text(app))
        # The shell closes: the record unlinks at once, and the
        # page's per-second refresh drops the segment.
        sshsessions.remove_record(record)
        await wait_for(lambda: "shell open" not in header_text(app))
        assert "● stopped" in header_text(app)


async def test_the_headers_marker_follows_the_pending_changes(
    monkeypatch,
) -> None:
    """#912 on the workspace page: the header leads the status
    with the pending-changes marker while changes wait for the
    next start — the same count the list's status cell carries —
    and the marker leaves when the next start applies them."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData(
        [
            {
                **row(),
                "mounts_pending": True,
                "sizes_pending": True,
            }
        ]
    )
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: "↻2 ● stopped" in header_text(app))
        # The page's own start applies both halves: the reply
        # paints the running status, the row refresh it triggers
        # lands the cleared flags, and the marker leaves while
        # the status word stays whole.
        await pilot.press("s")
        await wait_for(lambda: "↻" not in header_text(app))
        assert "● running" in header_text(app)
        assert ("start", WS) in data.calls


async def test_the_headers_count_follows_the_queue(monkeypatch) -> None:
    """#354: a hold that lands after the page opened raises the
    header's count within the tick, a resolution lowers it, and
    the segment leaves with the last hold — the list keeps only
    its fixed actions throughout."""
    ws = FakeWS([rules_frame()])
    factory = FakeFactory([ws, FakeWS([])])
    monkeypatch.setattr(
        page_mod.screen,
        "DeciderLink",
        lambda ws_id: DeciderLink(
            ws_id, ws_factory=factory, reconnect_delays=(0.01, 0.01)
        ),
    )
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        assert "egress to decide" not in header_text(app)
        ws.push(request_frame("late1"))
        # Nothing is pushed (#454): the hold counts on the header
        # and flashes on the consent line, and the page keeps the
        # terminal — exactly the state the count is about.
        await wait_for(lambda: on_page(app))
        await wait_for(lambda: "egress to decide: 1" in header_text(app))
        ws.push(request_frame("late2"))
        await wait_for(lambda: "egress to decide: 2" in header_text(app))
        ws.push(
            frame(
                "egress.resolved",
                {"request_id": "late1", "decision": "allowed"},
            )
        )
        await wait_for(lambda: "egress to decide: 1" in header_text(app))
        assert action_children(app) == 8
        ws.push(
            frame(
                "egress.resolved",
                {"request_id": "late2", "decision": "denied"},
            )
        )
        await wait_for(lambda: "egress to decide" not in header_text(app))
        # A dropped link stops counting: the dead socket's snapshot
        # may hold holds the server already resolved, and the
        # re-registration clears it anyway. A live link counts
        # again the moment it stands.
        ws.push(request_frame("late3"))
        await wait_for(lambda: "egress to decide: 1" in header_text(app))
        assert page.link is not None
        page.link.state = link_mod.RECONNECTING
        page.paint_header()
        assert "egress to decide" not in header_text(app)
        page.link.state = link_mod.CONNECTED
        page.paint_header()
        assert "egress to decide: 1" in header_text(app)
        await pilot.pause()


async def test_the_swap_windows_self_heal(monkeypatch) -> None:
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        # Tear the action list away: the next sync rebuilds it, and
        # the paint paths swallow the missing widgets. The torn row
        # is an action row (the caption rows stand outside the
        # paint walk).
        actions = page.query_one("#actions")
        await action_rows(app)[0].query_one(Static).remove()
        page.paint_actions()  # swallowed: a row lost its Static
        await actions.remove()
        await page.query_one("#header").remove()
        await page.query_one("#header-meta").remove()
        await page.query_one("#consent").remove()
        page.paint_header()  # swallowed: the worker self-heals
        page.paint_consent()
        page.paint_actions()
        page.sync_actions()
        await wait_for(lambda: action_children(app) == 8)


async def test_a_rebuild_over_a_standing_list_keeps_focus(
    monkeypatch,
) -> None:
    """A rebuild that lands while the list stands (a re-armed
    flight over the mount window) swaps the list for a fresh one
    and keeps the focused row by its key."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down")  # the edit row
        before = page.actions_widget()
        page.rebuilds.request()
        await wait_for(
            lambda: not page.rebuilds.scheduled and not page.rebuilds.pending
        )
        await pilot.pause()
        rows = page.actions_widget()
        assert rows is not None and rows is not before  # a fresh list
        assert rows.index == 4  # the edit row kept by its key
        assert "Edit" in action_text(app, 2)
        assert not rows.children[rows.index].disabled  # never a caption


async def test_a_bare_listing_read_in_a_swap_window(monkeypatch) -> None:
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        screen = app.screen
        await wait_for(lambda: "alpha" in row_text(app, 0))
        await startup_quiet(pilot, app)
        await screen.query_one("#rows").remove()
        assert screen.rows_widget() is None
        assert screen.focused_row() is None
        await screen.query_one("#status").remove()
        screen.sync_status()  # swallowed: the timer self-heals
        await pilot.pause()


async def test_a_page_without_rows_runs_nothing() -> None:
    """Enter on a page whose rows are gone (a swap window) decides
    nothing — and does not crash."""
    page = WorkspaceScreen(row())
    assert page.focused_action() is None
    assert await page.action_run() is None


async def test_the_form_walks_with_enter_and_the_buttons_finish(
    monkeypatch,
) -> None:
    scripted_link(monkeypatch, [])
    data = FakeData([])
    # A default image the daemon resolves (#1531): the create
    # button's submit reaches the daemon.
    data.images_rows = [catalog_row()]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        screen.query_one("#field-name", Input).value = "walk-test"
        # Enter in a field moves the walk to the next one (the
        # image select among them — Enter opens it, not walks).
        await pilot.press("enter")
        await pilot.pause()
        assert app.focused is screen.query_one("#field-image", Select)
        # The create button submits; the cancel button dismisses
        # with nothing.
        screen.query_one("#do-create", Button).press()
        await wait_for(lambda: data.calls and data.calls[0][0] == "create")
        await press_until(
            pilot, "c", lambda: type(app.screen).__name__ == "CreateScreen"
        )
        app.screen.query_one("#do-cancel", Button).press()
        await wait_for(lambda: on_main(app))
        assert len(data.calls) == 1


async def test_a_refused_start_opens_the_panel_a_refused_remove_flashes(
    monkeypatch,
) -> None:
    """#1139: a refused start lands on the failure panel with the
    daemon's detail verbatim, held until dismissed — a flash
    cleared after five seconds and the row read ``created``
    again with no trace of the cause. A refusal that is no VMM
    exit adds no doctor hint. A refused remove keeps the flash:
    its one line is the outcome."""
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    data.fail.update({"start", "remove"})
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))
        await press_until(pilot, "s", lambda: ("start", WS) in data.calls)
        await wait_for(lambda: on_failure(app))
        assert failure_title(app) == "start failed: alpha"
        assert failure_detail(app) == "daemon away"
        assert "start failed" not in status_text(app)
        await pilot.press("escape")
        await wait_for(lambda: on_main(app))
        await press_until(
            pilot, "D", lambda: type(app.screen).__name__ == "ConfirmScreen"
        )
        await press_until(pilot, "y", lambda: ("remove", WS) in data.calls)
        await wait_for(lambda: "remove failed" in status_text(app))
        # A refused answer (n on the same question) decides nothing:
        # the task that would run the delete is given time to land.
        await pilot.press("D")
        await press_until(
            pilot, "n", lambda: type(app.screen).__name__ == "MainScreen"
        )
        await asyncio.sleep(0.1)
        await pilot.pause()
        assert data.calls.count(("remove", WS)) == 1


async def test_a_refused_start_naming_a_vmm_exit_adds_the_doctor_hint(
    monkeypatch,
) -> None:
    """#1139: the daemon's 503 for a VMM exit carries the
    hypervisor's last log line at its end — the first part a
    one-row flash cut. The panel keeps the detail whole and adds
    the ``msksd doctor`` paragraph after it, and Enter dismisses
    the panel back onto the list."""
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    data.fail.add("start")
    data.refusal = VMM_REFUSAL
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))
        await press_until(pilot, "s", lambda: ("start", WS) in data.calls)
        await wait_for(lambda: on_failure(app))
        assert failure_title(app) == "start failed: alpha"
        detail = failure_detail(app)
        assert detail.startswith(VMM_REFUSAL)
        assert "msksd doctor" in detail
        assert "no supported hypervisor" in detail
        await pilot.press("enter")
        await wait_for(lambda: on_main(app))
        # The refused start left the row as it was.
        assert "stopped" in row_text(app, 0)


async def test_a_refused_stop_on_the_list_flashes(monkeypatch) -> None:
    """#1139 scopes the failure panel to the start: a refused stop
    on the list keeps its one-row flash and opens no panel."""
    scripted_link(monkeypatch, [])
    data = FakeData([row(status="running")])
    data.fail.add("stop")
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))
        await press_until(pilot, "S", lambda: ("stop", WS) in data.calls)
        await wait_for(lambda: "stop failed" in status_text(app))
        assert not on_failure(app)


async def test_page_refusals_flash_and_a_refused_start_opens_the_panel(
    monkeypatch,
) -> None:
    """A refused page action names itself on the page's consent
    line — the app-level flash paints the list's status line,
    which the pushed page hides (#343), so the page's own actions
    flash on the page. A refused start is the one that opens the
    failure panel over the page instead (#1139), the list's own
    refused start on its own surface."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    data.fail.update({"start", "stop"})
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down", "down", "down", "down")
        await press_until(pilot, "enter", lambda: ("start", WS) in data.calls)
        await wait_for(lambda: on_failure(app))
        assert failure_detail(app) == "daemon away"
        await pilot.press("escape")
        await wait_for(lambda: on_page(app))
        # A start that lands (the daemon's own answer) flips the
        # row and the power pair's dimming; the stop half then runs
        # against a running workspace and names its own refusal.
        data.fail.remove("start")
        await press_until(
            pilot, "s", lambda: data.calls.count(("start", WS)) == 2
        )
        await wait_for(lambda: "workspace is running" in action_text(app, 6))
        await pilot.press("down")
        await press_until(pilot, "enter", lambda: ("stop", WS) in data.calls)
        await wait_for(lambda: "stop failed" in consent_text(app))
        assert "running" in header_text(app)  # the row kept its status


async def test_power_rows_dim_with_the_status(monkeypatch) -> None:
    """#367: the power pair carries the reason its verb cannot run
    — Stop dimmed beside a stopped workspace, Start beside a
    running one — and a successful start flips the dimming in
    place."""
    scripted_link(monkeypatch, [])
    data = FakeData([row(status="stopped")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        page = await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await wait_for(lambda: "workspace is stopped" in action_text(app, 7))
        assert "workspace is stopped" not in action_text(app, 6)
        await pilot.press("down", "down", "down", "down", "down", "down")
        await press_until(pilot, "enter", lambda: ("start", WS) in data.calls)
        await wait_for(lambda: "workspace is running" in action_text(app, 6))
        assert "workspace is running" not in action_text(app, 7)
        assert page.row["status"] == "running"


async def test_the_stop_row_dims_through_the_stop_window(monkeypatch) -> None:
    """#789: a row reading ``stopping`` — a stop request's graceful
    window — dims the stop row with its reason, and the quick
    letter names the skip instead of calling the daemon."""
    scripted_link(monkeypatch, [])
    data = FakeData([row(status="stopping")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await wait_for(lambda: "workspace is stopping" in action_text(app, 7))
        await pilot.press("S")
        await wait_for(
            lambda: "Stop skipped: workspace is stopping" in consent_text(app)
        )
        await pilot.pause()
        assert ("stop", WS) not in data.calls


async def test_the_page_follows_a_status_moved_elsewhere(
    monkeypatch,
) -> None:
    """The review round on #367, over #1019: the page re-reads
    the workspace when a lifecycle frame names it, so a start
    made away from the page — the CLI in another terminal —
    un-dims the stop row without a rebuild."""
    factory = scripted_link(monkeypatch, [])
    data = FakeData([row(status="stopped")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await wait_for(lambda: "workspace is stopped" in action_text(app, 7))
        # Another surface boots it: a fresh row object and the
        # frame the daemon publishes for the move — only the
        # page's row re-read can learn the pair.
        data.rows[0] = {**data.rows[0], "status": "running"}
        factory.made[0].push(
            '{"event": "workspace.status", '
            '"data": {"id": "ws-a", "status": "running"}}'
        )
        await wait_for(lambda: "workspace is running" in action_text(app, 6))
        assert action_text(app, 7).strip() == "Stop    power it off"
        assert "running" in header_text(app)


def test_the_pages_default_link_wires_the_reconnect_poke() -> None:
    """The unpatched link factory wires the page's row re-read as
    the reconnect poke (#1019) — the tests' scripted seam replaces
    the whole link. A bare page's poke is the quiet no-op (no
    mount stands), and a bare page unmounts without its link."""
    bare = WorkspaceScreen(row())
    link = bare.make_link()
    assert isinstance(link, DeciderLink)
    assert link.on_connect == bare.link_reconnected
    bare.link_reconnected()  # unmounted: decides nothing, raises nothing
    bare.on_unmount()  # no link was started: nothing to stop


async def test_a_deferred_close_without_its_link_decides_nothing(
    monkeypatch,
) -> None:
    """The teardown race in the deferred close (#1019): the page
    already lost its link (unmount stopped it) while a screen
    stands above — the re-arm lands nothing, the close decides
    nothing, and nothing raises."""
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        page = app.screen
        await press_until(pilot, "e", lambda: on_consent(app))
        page.link = None
        data.rows.clear()
        page.close_removed()  # deferred, linkless: the quiet path
        assert on_consent(app)


async def test_the_pages_reconnect_poke_rereads_the_row(
    monkeypatch,
) -> None:
    """#1019: a reconnected decider socket re-reads the row and
    the compact proxies line — the frames published while no
    connection stood never landed (lifecycle frames and proxy
    transitions alike), so the poke serves them both."""
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    data.proxy_rows = [
        {
            "id": 1,
            "workspace_id": WS,
            "direction": "forward",
            "listen_port": 2201,
            "target_port": 2202,
            "status": "listening",
        }
    ]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        page = app.screen
        proxies_line = page.query_one("#proxy-line", Static)

        def painted() -> str:
            return "".join(seg.text for seg in proxies_line.render_line(0))

        await wait_for(lambda: "2201" in painted())
        # Another surface drops the proxy after the page's own
        # start fetch: only the reconnect poke's fetch can
        # repaint the line — its flight is the half of the fix
        # under test, the row's fetch beside it.
        data.proxy_rows = []
        fetches = data.fetches
        page.link_reconnected()
        await wait_for(lambda: data.fetches > fetches)
        await wait_for(lambda: "2201" not in painted())


async def test_a_catalog_move_rereads_the_pages_row(
    monkeypatch,
) -> None:
    """#1019: an ``image.changed`` frame names no workspace and
    moves every row's image cell — the page re-reads its row on
    it, so a rename made from another terminal repaints the meta
    line."""
    factory = scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        fetches = data.fetches
        factory.made[0].push(
            '{"event": "image.changed", "data": {"ref": "debian-13:2026.09"}}'
        )
        await wait_for(lambda: data.fetches > fetches)


async def test_a_sort_click_dropped_mid_flight_is_served(
    monkeypatch,
) -> None:
    """#1019: a sort click landing while a refresh stands arms the
    landing flight — the interval that once served a dropped
    click is gone, so the armed read serves the order."""
    import asyncio as _asyncio

    gate = _asyncio.Event()
    hold = [0]
    fetches = 0

    class GatedData(FakeData):
        async def workspaces(self) -> list[dict]:
            nonlocal fetches
            fetches += 1
            if fetches == hold[0]:
                await gate.wait()
            return self.rows

    # NAME asc differs from the CREATED opening order: the armed
    # read's repaint is the observable.
    data = GatedData(
        [
            stamp(row(name="zeta"), "2026-02-01T00:00:00"),
            stamp(row(id="ws-b", name="beta"), "2026-01-01T00:00:00"),
        ]
    )
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 2)
        # The CREATED order paints the newest row first; the
        # startup pokes settle before the gated flight opens.
        await startup_quiet(pilot, app)
        await wait_for(lambda: "zeta" in row_text(app, 0))
        screen = app.screen
        # The gated flight opens by hand — no startup straggler
        # can arm beside the click.
        hold[0] = fetches + 1
        screen.refresh_rows()
        await wait_for(lambda: fetches == hold[0])  # inside the fetch
        # The click lands inside the gated flight: the sort state
        # stands, the header carries it, and the armed poke serves
        # the order once the flight lands.
        screen.pick_column(0)  # NAME — its first pick ascends
        assert screen.sort == ("NAME", False)
        gate.set()
        armed = fetches + 1
        await wait_for(lambda: fetches >= armed)  # the armed read ran
        await wait_for(lambda: "beta" in row_text(app, 0))
        assert "zeta" in row_text(app, 1)


async def test_enter_on_a_dimmed_row_flashes_and_runs_nothing(
    monkeypatch,
) -> None:
    """#367: Enter on a dimmed power row names the reason on the
    page's consent line and calls nothing."""
    scripted_link(monkeypatch, [])
    data = FakeData([row(status="stopped")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await wait_for(lambda: "workspace is stopped" in action_text(app, 7))
        await pilot.press(
            "down", "down", "down", "down", "down", "down", "down"
        )
        await pilot.press("enter")
        await wait_for(
            lambda: "Stop skipped: workspace is stopped" in consent_text(app)
        )
        await pilot.pause()
        assert ("stop", WS) not in data.calls


async def test_the_focused_row_carries_the_marker(monkeypatch) -> None:
    """#367: the focused action row reads a marker beside the
    highlight bar, and the marker follows focus without a list
    rebuild."""
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await wait_for(lambda: action_text(app, 0).startswith("▸"))
        before = page_actions(app)
        await pilot.press("down")
        await wait_for(lambda: action_text(app, 1).startswith("▸"))
        assert not action_text(app, 0).startswith("▸")
        assert page_actions(app) is before  # repainted, not rebuilt


def test_the_groups_captions_paint_above_each_tier() -> None:
    """#752: the three groups — use, configure, power — each carry
    a muted caption row above their actions, and the captions
    stand disabled so the list's cursor walks through them
    without ever taking the highlight."""
    page = WorkspaceScreen(row())
    items = page.fixed_items()
    assert [getattr(i, "page_action", None) for i in items] == [
        None,
        "shell-window",
        None,
        "egress-consent",
        "edit",
        "mounts",
        "proxies",
        "clone",
        None,
        "start",
        "stop",
    ]
    captions = [i for i in items if "caption" in i.classes]
    assert [getattr(i, "page_caption", None) for i in captions] == [
        "use",
        "configure",
        "power",
    ]
    assert all(i.disabled for i in captions)
    # The first caption sits at the panel's top; the later ones
    # carry the blank line that separates the tiers.
    assert "spaced" not in captions[0].classes
    assert all("spaced" in i.classes for i in captions[1:])


def test_action_rows_paint_two_tones() -> None:
    """#367, #470 W1/W2/S3, #752, #882: the name stands in the
    default foreground — bold on the rows the status permits
    alone (the shell in every state, #479 — its child boots a
    stopped workspace — Start beside one that sits stopped) —
    the description rides muted in its own column, one offset
    left-aligned on every row, and a power row the status dims
    mutes the whole row behind its reason, the reason in the
    description's column. Focus answers to the bar and the
    marker alone: a focused row that is not primary carries no
    bold."""
    muted = rows_mod.muted_style({})
    # #882: the name column takes the widest name the page
    # paints, so every description starts at one offset — the
    # marker cell (2) and the column's single space beside it.
    column = max(len(spec.name) for spec in PAGE_ACTIONS)
    start = 2 + column + 1
    shell = action_content(PAGE_ACTIONS[0], "running", {}, focused=True)
    assert str(shell) == "▸ Shell   ssh to this workspace"
    assert str(shell).index("ssh to this workspace") == start
    assert Span(2, 7, "$text bold") in shell.spans
    assert Span(start, start + 21, muted) in shell.spans
    # Stopped, the shell stays live (#479 — the session boots the
    # workspace itself) and both power rows carry their
    # descriptions (#470 W2); Start keeps its bold beside it.
    shell_off = action_content(PAGE_ACTIONS[0], "stopped", {}, False)
    assert str(shell_off) == "  Shell   ssh to this workspace"
    assert Span(2, 7, "$text bold") in shell_off.spans
    assert Span(start, start + 21, muted) in shell_off.spans
    start_row = action_content(PAGE_ACTIONS[6], "stopped", {}, focused=False)
    assert str(start_row) == "  Start   boot the workspace"
    assert str(start_row).index("boot the workspace") == start
    assert Span(2, 7, "$text bold") in start_row.spans
    assert Span(start, start + 18, muted) in start_row.spans
    # A focused live row carries the marker alone (#752: the bold
    # cue answers to the primary rows, wherever the status's
    # emphasis sits).
    edit = action_content(PAGE_ACTIONS[2], "stopped", {}, focused=True)
    mounts = action_content(PAGE_ACTIONS[3], "stopped", {}, focused=False)
    assert str(mounts) == "  Mounts  host shares at guest paths"
    assert str(mounts).index("host shares at guest paths") == start
    # The widest name (Proxies, after the Settings row's rename
    # to Edit) takes the column whole — its description follows
    # the column's single space alone.
    assert str(edit) == "▸ Edit    sizes and topology"
    assert str(edit).index("sizes and topology") == start
    assert not any(span.style == "$text bold" for span in edit.spans)
    stop = action_content(PAGE_ACTIONS[7], "stopped", {}, False)
    assert str(stop) == "  Stop    workspace is stopped"
    assert str(stop).index("workspace is stopped") == start
    assert Span(2, 6, muted) in stop.spans
    assert Span(start, start + 20, muted) in stop.spans


async def test_a_row_that_leaves_the_listing_closes_the_page(
    monkeypatch,
) -> None:
    """The review round on #367, over #1019: a successful listing
    that cannot see the workspace names its removal — deleted
    from another terminal, the frame the daemon publishes for it
    on the page's link — and the page closes behind a notice on
    the list's status line, so no ghost page offers actions the
    daemon would only refuse."""
    factory = scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        # Enter with a window after each press — not open_page's
        # tight retry loop (a queued second enter lands on the
        # emptied list after the close and stamps its own flash
        # over the removal's) and not one bare press (a press in
        # the list's swap window no-ops).
        await open_quietly(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        data.rows.clear()  # removed from another terminal
        factory.made[0].push(
            '{"event": "workspace.removed", '
            '"data": {"id": "ws-a", "name": "alpha"}}'
        )
        await wait_for(lambda: "removed" in status_text(app), timeout=15.0)
        assert on_main(app)
        assert app.follow.reopen is None  # no ghost page on restart


async def test_a_removal_under_an_open_consent_page_waits_for_it(
    monkeypatch,
) -> None:
    """The consent page holds the close: a removal that lands while
    the egress consent page is up keeps the workspace page (and
    the consent page) standing until the operator returns — the
    page's own tick then retries the close behind the same
    notice."""
    ws = FakeWS([rules_frame()])
    factory = FakeFactory([ws, FakeWS([])])
    monkeypatch.setattr(
        page_mod.screen,
        "DeciderLink",
        lambda ws_id: DeciderLink(
            ws_id, ws_factory=factory, reconnect_delays=(0.01, 0.01, 0.01)
        ),
    )
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_quietly(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await press_until(pilot, "e", lambda: on_consent(app))
        data.rows.clear()  # removed while the consent page is up
        ws.push(
            '{"event": "workspace.removed", '
            '"data": {"id": "ws-a", "name": "alpha"}}'
        )
        await asyncio.sleep(1.2)  # a tick (or two) lands under it
        assert on_consent(app)  # the close waits
        # Return: one q at a time, each press given its own window
        # — the pop chain runs on (the page closes behind the same
        # notice the moment it surfaces), so the wait watches for
        # the consent page leaving, not for any one screen beneath
        # it: the intermediate workspace page may stand for less
        # than a poll cycle before its own close lands. The outer
        # guard is wall clock with room to spare: each inner wait
        # already budgets pump progress, not wall clock (#468), so
        # a starved runner stretches this deadline, not the test.
        deadline = time.monotonic() + 30.0
        while on_consent(app):
            if time.monotonic() > deadline:
                raise AssertionError("the consent page never left")
            await pilot.press("q")
            try:
                await wait_for(lambda: not on_consent(app), timeout=2.0)
            except AssertionError:
                continue  # the press fell in a swap window
        await wait_for(lambda: "removed" in status_text(app), timeout=15.0)
        assert on_main(app)


async def test_a_bare_page_paints_and_unmounts_quietly(monkeypatch) -> None:
    """A bare, never-mounted page (its link is None) decides
    nothing and crashes nothing in the paint and mode paths — the
    unmount's no-link path included, and a tick under a vanished
    tree stays quiet."""

    def boom():
        raise NoMatches("gone")

    page = WorkspaceScreen(row())
    assert page.pending_count() == 0  # no link: nothing waiting
    page.paint_consent()
    page.paint_header()  # no link: zero holds, the swallow holds
    page.paint_mounts()  # no line mounted: the quiet return
    page.mounts_edited(None)  # a close that carried nothing
    page.paint_actions()  # no list mounted: the quiet return
    assert page.page_rules() is None  # no link: nothing to read
    page.land_rules_reply({"mode": "allow"})  # no link: keeps quiet
    monkeypatch.setattr(page, "paint_consent", boom)
    page.tick()  # swallowed: teardown noise, not a crash
    page.on_unmount()


# -- the review fixes -------------------------------------------------------


async def test_a_close_at_the_registration_send_reconnects() -> None:
    """A connection the daemon closes at the registration send (a
    restart, a revoked token) takes the backoff ladder, not a dead
    link — the send lives inside the serve loop's guarded span."""

    class ClosedAtSend(FakeWS):
        async def send(self, text: str) -> None:
            raise websockets.ConnectionClosed(
                websockets.frames.Close(1006, "gone"), None
            )

    factory = FakeFactory([ClosedAtSend([]), FakeWS([rules_frame()])])
    link = DeciderLink(WS, ws_factory=factory, reconnect_delays=(0.01,))
    link.start()
    await wait_for(lambda: link.controller.rules is not None)
    assert len(factory.made) == 2  # the drop reconnected
    assert link.state == link_mod.CONNECTED
    link.stop()


async def test_the_consent_line_names_a_drop_after_rules() -> None:
    """Once the rules have landed, a dropped connection still shows
    beside the stale snapshot — silence never reads as data."""
    link = DeciderLink(WS)
    link.controller.apply_frame(rules_frame())
    link.state = link_mod.RECONNECTING
    line = consent_line(link, row()).plain
    assert "mode interactive" in line
    assert "api.example:443" in line
    assert "reconnecting" in line
    link.state = link_mod.CONNECTED
    assert "connected" not in consent_line(link, row()).plain


def test_whole_number_refuses_unicode_digits() -> None:
    """A pasted ④ passes isdigit but crashes int — the local check
    refuses what the conversion cannot take."""
    assert forms_mod.whole_number("4096")
    assert not forms_mod.whole_number("④")
    assert not forms_mod.whole_number("-1")


def test_a_refused_flow_returns_to_the_tree(monkeypatch) -> None:
    """A flow that refuses with the CLI's one-line SystemExit (a
    console shell that cannot reach the daemon) hands the terminal
    back to the tree instead of ending the session."""
    runs: list[int] = []

    class FakeApp:
        def __init__(self, follow, data=None, conf=None):
            self.follow = follow

        def run(self):
            runs.append(1)
            if len(runs) == 1:
                self.follow.request(FLOW_SHELL, "ws-9")

    def refused(workspace_id: str) -> None:
        raise SystemExit("msks: cannot reach the daemon")

    monkeypatch.setattr(main_app, "MsksTuiApp", FakeApp)
    monkeypatch.setattr(follow_mod, "FLOWS", {FLOW_SHELL: refused})
    assert main_app.run_main_tui(data=object()) == 0
    assert len(runs) == 2  # the tree restarted after the refusal


# -- the second review's fixes ----------------------------------------------


async def test_a_clean_close_names_itself_and_reconnects() -> None:
    """websockets exits the async-for normally on an OK close (a
    restarting daemon): the link takes the ladder, and the state
    names the window instead of reading connected on a dead
    socket."""

    class CleanClose(FakeWS):
        async def __anext__(self) -> str:
            if self.frames:
                return self.frames.pop(0)
            raise StopAsyncIteration

    factory = FakeFactory([CleanClose([rules_frame()]), FakeWS([])])
    link = DeciderLink(WS, ws_factory=factory, reconnect_delays=(0.3,))
    link.start()
    await wait_for(lambda: link.state == link_mod.RECONNECTING)
    await wait_for(lambda: len(factory.made) == 2)
    link.stop()


def test_a_refused_flow_seeds_the_restarted_tree(monkeypatch) -> None:
    """The refusal line rides the follow queue: the restarted tree
    flashes it (a SystemExit prints nowhere until the interpreter's
    top level, which the restart would eat)."""
    runs: list[str | None] = []

    class FakeApp:
        def __init__(self, follow, data=None, conf=None):
            self.follow = follow

        def run(self):
            runs.append(self.follow.seed)
            if len(runs) == 1:
                self.follow.request(FLOW_SHELL, "ws-9")

    def refused(workspace_id: str) -> None:
        raise SystemExit("msks: cannot reach the daemon")

    monkeypatch.setattr(main_app, "MsksTuiApp", FakeApp)
    monkeypatch.setattr(follow_mod, "FLOWS", {FLOW_SHELL: refused})
    assert main_app.run_main_tui(data=object()) == 0
    assert runs == [None, "msks: cannot reach the daemon"]


async def test_the_tree_flashes_a_seeded_refusal(monkeypatch) -> None:
    follow = TuiFollow()
    follow.seed = "msks: cannot reach the daemon"
    app = MsksTuiApp(follow, data=FakeData([]))
    async with app.run_test() as pilot:
        await wait_for(lambda: "cannot reach" in status_text(app))
        assert follow.seed is None  # shown once, then spent
        await pilot.pause()


async def test_a_markup_refusal_renders_literally_on_the_panel(
    monkeypatch,
) -> None:
    """The daemon echoes operator-typed text back in its refusals
    — a stray rich markup bracket in one must render literally on
    the failure panel, not crash the tree. The title's identity
    is the same threat: the create form's grammar check keeps a
    bracketed name home (#1530), so a valid create carries the
    panel under test and the unit pin below carries the
    bracketed identity."""
    scripted_link(monkeypatch, [])
    data = FakeData([])
    # A default image the daemon resolves (#1531): the bare
    # create flies, the scripted refusal is what the panel
    # carries.
    data.images_rows = [catalog_row()]
    data.fail.add("create")
    data.refusal = "no such image: debian-12[/][/]"
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        screen.query_one("#field-name", Input).value = "ws-x"
        screen.submit()
        await wait_for(lambda: on_failure(app))
        # Rendered literally (rich's escape form in the raw
        # content, the brackets on screen) — no MarkupError, no
        # dead tree.
        assert "no such image: debian-12" in failure_detail(app)
        await pilot.pause()  # lay the title out before reading it
        title = app.screen.query_one("#failure-title", Static)
        line = "".join(seg.text for seg in title.render_line(0))
        assert "create failed: ws-x" in line
        await pilot.pause()
    # The panel's body keeps a refusal's own line breaks (a panel
    # wraps them); the one-row status line collapses them.
    assert "\n" in panel_safe("one\ntwo[/x")
    assert "\n" not in main_app.flash_safe("one\ntwo[/x")
    # The panel's escape renders a truncated tag literally — the
    # parse keeps the brackets, with no stray backslash.
    assert Content.from_markup(panel_safe("ws[/x")).plain == "ws[/x"
    # The title's identity escapes the same way — the import
    # panel's ref is manifest-authored text, so a bracketed
    # identity still reaches a real title.
    panel = FailurePanel("import", "debian[/x", "no such image")
    assert Content.from_markup(panel.heading()).plain == (
        "import failed: debian[/x"
    )


async def test_the_form_sets_the_login_user(monkeypatch) -> None:
    """The user field rides the body; blank keeps the invoking
    default (the host whose own name cannot seed a guest account
    can still create from the TUI)."""
    scripted_link(monkeypatch, [])
    data = FakeData([])
    # A default image the daemon resolves (#1531): the bare
    # create flies with the user field beside the name.
    data.images_rows = [catalog_row()]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("c")
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        screen = app.screen
        screen.query_one("#field-name", Input).value = "brand-new"
        screen.query_one("#field-user", Input).value = "ops"
        screen.submit()
        await wait_for(lambda: data.calls and data.calls[0][0] == "create")
        assert data.calls[0][1]["user"] == "ops"


def test_the_tui_needs_a_terminal(monkeypatch) -> None:
    """A pipe on either side cannot host the tree — the one-line
    refusal, before any screen draws; a tty on both sides passes
    quietly."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit, match="interactive tty"):
        main_app.run_main_tui()
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    main_app.require_terminal()


async def test_a_reopen_never_stacks_a_second_page(monkeypatch) -> None:
    """The operator opening a page by hand while the reopen worker
    fetches wins: the worker's answer arrives to a page already
    open, and it stacks nothing."""
    scripted_link(monkeypatch, [])

    class GatedData(FakeData):
        def __init__(self, rows):
            super().__init__(rows)
            self.gate = asyncio.Event()

        async def workspaces(self):
            await self.gate.wait()
            return await super().workspaces()

    data = GatedData([row()])
    follow = TuiFollow()
    follow.reopen = "alpha"
    app = MsksTuiApp(follow, data=data)
    async with app.run_test() as pilot:
        app.push_screen(WorkspaceScreen(data.rows[0]))
        await wait_for(lambda: on_page(app))
        data.gate.set()  # the reopen answer lands on an open page
        await pilot.pause()
        await pilot.pause()
        pages = [
            screen
            for screen in app.screen_stack
            if isinstance(screen, WorkspaceScreen)
        ]
        assert len(pages) == 1


# -- the design pass (#470): the list -----------------------------------


def stamp(row_dict: dict, when: str) -> dict:
    """One listing row restamped — distinct creation dates for the
    sort's sake."""
    return {**row_dict, "created_at": when}


async def test_the_listing_sorts_newest_first(monkeypatch) -> None:
    """#470 L1: the listing renders newest-first whatever order the
    daemon serves, and the CREATED column's header carries the
    sort's arrow beside its label."""
    scripted_link(monkeypatch, [])
    data = FakeData(
        [
            stamp(row(id="old", name="old"), "2026-01-01T00:00:00"),
            stamp(row(id="new", name="new"), "2026-01-03T00:00:00"),
            stamp(row(id="mid", name="mid"), "2026-01-02T00:00:00"),
        ]
    )
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "new" in row_text(app, 0))
        assert "mid" in row_text(app, 1)
        assert "old" in row_text(app, 2)
        assert "CREATED ↓" in str(app.query_one("#columns", Static).content)


async def test_the_settled_listing_opens_on_the_newest_row(
    monkeypatch,
) -> None:
    """#811: once the startup queue settles, the listing's
    highlight stands on the first row — the newest workspace —
    and the list owns the focus. The mount sets the initial
    highlight; the rebuild's focus call lands the focus on the
    list. A fast lane reads the list before the queue settles —
    its presses swallow while nothing owns the focus, and the
    highlight arrives by the mount alone — but a starved lane
    drains the whole queue before the test's first read, and
    every later walk starts from this state: a key walk must
    converge onto its row from either order, because a lone
    down-press from here steps past the newest row onto the one
    below."""
    scripted_link(monkeypatch, [])
    data = FakeData(
        [
            stamp(row(id="old", name="old"), "2026-01-01T00:00:00"),
            stamp(row(id="new", name="new"), "2026-01-03T00:00:00"),
        ]
    )
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        # The starved lane's shape: the whole startup queue
        # drains before the test's first read. The gate waits for
        # the highlight and the focus together: the mount sets
        # the highlight before the rebuild's focus call lands on
        # the list, and a read gated on the highlight alone can
        # catch the focus still unset (#519's single-shot
        # lesson).
        await pilot.pause()
        await wait_for(
            lambda: listing_settled(app) and isinstance(app.focused, ListView)
        )
        rows = app.query_one("#rows", ListView)
        assert rows.index == 0
        assert getattr(rows.highlighted_child, "row_key", None) == (
            "workspace",
            "new",
        )
        assert app.focused is rows


def test_every_column_sorts() -> None:
    """#854: sort_rows carries a key per column — the label
    case-folded for NAME, the lifecycle rank for STATUS, the bare
    id for ID, the bare text for IMAGE, the parsed stamp (never the
    relative label) for CREATED — each with the id behind it, so
    ties break deterministically and a broken stamp sinks in
    either direction."""
    base = [
        stamp(
            row(id="c", name="Bravo", status="stopped"), "2026-01-02T00:00:00"
        ),
        stamp(
            row(id="a", name="alpha", status="running"), "2026-01-03T00:00:00"
        ),
        stamp(
            row(id="b", name="Alpha", status="starting"), "2026-01-01T00:00:00"
        ),
    ]

    def order(rows: list[dict]) -> list[str]:
        return [r["id"] for r in rows]

    assert order(rows_mod.sort_rows(base, ("NAME", False))) == ["a", "b", "c"]
    # Alpha and alpha tie case-folded: the id ascends in either
    # direction (#854 review — one tiebreak rule for every column).
    assert order(rows_mod.sort_rows(base, ("NAME", True))) == ["c", "a", "b"]
    assert order(rows_mod.sort_rows(base, ("STATUS", False))) == [
        "b",
        "a",
        "c",
    ]
    assert order(rows_mod.sort_rows(base, ("CREATED", False))) == [
        "b",
        "c",
        "a",
    ]
    assert order(rows_mod.sort_rows(base)) == ["a", "c", "b"]
    assert order(rows_mod.sort_rows(base, ("ID", False))) == ["a", "b", "c"]
    assert order(rows_mod.sort_rows(base, ("ID", True))) == ["c", "b", "a"]
    images = [
        {**r, "image_hash": h}
        for r, h in zip(base, ("b" * 64, "a" * 64, "c" * 64), strict=True)
    ]
    assert order(rows_mod.sort_rows(images, ("IMAGE", False))) == [
        "a",
        "c",
        "b",
    ]
    # The HASH column's own key (#1436): the digest alone, never
    # the reference the IMAGE column reads — a row with a ref
    # still sorts by its digest here, and a row without one
    # sorts first.
    digests = [
        {**r, "image_ref": "z" * 30, "image_hash": h}
        for r, h in zip(base, ("b" * 64, "a" * 64, None), strict=True)
    ]
    assert order(rows_mod.sort_rows(digests, ("HASH", False))) == [
        "b",
        "a",
        "c",
    ]
    assert order(rows_mod.sort_rows(digests, ("HASH", True))) == [
        "c",
        "a",
        "b",
    ]
    # The IMAGE column over the same rows ties on the reference
    # and breaks by id — the two columns read different keys.
    assert order(rows_mod.sort_rows(digests, ("IMAGE", False))) == [
        "a",
        "b",
        "c",
    ]
    # A tie on the column's own value breaks by id; a broken stamp
    # sinks in either direction.
    tied = [
        stamp(row(id="second", name="same"), "2026-01-01T00:00:00"),
        stamp(row(id="first", name="same"), "2026-01-01T00:00:00"),
    ]
    assert order(rows_mod.sort_rows(tied, ("NAME", False))) == [
        "first",
        "second",
    ]
    broken = [
        {**r, "created_at": "not a stamp"} if r["id"] == "a" else r
        for r in base
    ]
    assert order(rows_mod.sort_rows(broken, ("CREATED", True)))[-1] == "a"
    assert order(rows_mod.sort_rows(broken, ("CREATED", False)))[-1] == "a"
    # The default is #470 L1's newest-first, the tiebreak holds
    # under descending too, and the lifecycle order is the whole
    # vocabulary's own sequence with an off-vocabulary status
    # after it.
    assert rows_mod.sort_rows(base) == rows_mod.sort_rows(base)
    assert order(rows_mod.sort_rows(tied, ("NAME", True))) == [
        "first",
        "second",
    ]
    assert order(rows_mod.sort_rows(images, ("IMAGE", True))) == [
        "b",
        "c",
        "a",
    ]
    cycle = [
        stamp(
            row(id=chr(ord("z") - rank), status=status), "2026-01-01T00:00:00"
        )
        for rank, status in enumerate(rows_mod.STATUS_SORT_ORDER)
    ]
    cycle.append(
        stamp(row(id="zz", status="provisioning"), "2026-01-01T00:00:00")
    )
    assert order(rows_mod.sort_rows(cycle, ("STATUS", False))) == [
        "z",
        "y",
        "x",
        "w",
        "v",
        "u",
        "t",
        "s",
        "zz",
    ]


def test_the_header_carries_only_the_active_sorts_arrow() -> None:
    """#854: the active column's header label carries its direction
    arrow and no other column's does; the default arrow is
    CREATED's descending one."""
    header = rows_mod.list_header()
    assert "CREATED" in header  # bare: the sort is opt-in
    assert "↓" not in header
    assert "↑" not in header
    header = rows_mod.list_header(sort=rows_mod.DEFAULT_SORT)
    assert "CREATED ↓" in header
    assert "NAME ↓" not in header
    assert rows_mod.list_header(sort=("STATUS", False)).count("↑") == 1
    assert "STATUS ↑" in rows_mod.list_header(sort=("STATUS", False))
    assert "NAME ↓" in rows_mod.list_header(sort=("NAME", True))
    wide = rows_mod.expanded_columns(120)
    assert "IMAGE ↑" in rows_mod.list_header(wide, ("IMAGE", False))
    assert "HASH ↓" in rows_mod.list_header(sort=("HASH", True))


def test_the_column_under_a_header_click() -> None:
    """#854: a header click's cell offset maps to the column under
    it through the live widths — a column owns its width plus the
    gap behind it, an offset past the end reads as the last
    column, and the widened layout a wider terminal shows maps by
    its own widths."""
    columns = rows_mod.LIST_COLUMNS
    assert rows_mod.column_at(columns, 0) == "NAME"
    assert rows_mod.column_at(columns, 15) == "NAME"  # the gap behind NAME
    assert rows_mod.column_at(columns, 16) == "STATUS"
    assert rows_mod.column_at(columns, 10_000) == "CREATED"
    wide = rows_mod.expanded_columns(120)
    assert rows_mod.column_at(wide, wide[0][1] + len(rows_mod.COLUMN_GAP)) == (
        "STATUS"
    )


async def click_until(pilot, header, offset, landed) -> None:
    """Click the header until its sort lands — a click issued
    while the layout settles can miss the header on a starved
    runner (the macOS CI dropped one twice, #880's runs), so the
    test retries: call_until's loop and budget, the same shape
    press_until gives the keys."""
    await call_until(lambda: pilot.click(header, offset=offset), landed)


async def test_a_header_click_sorts_the_listing(monkeypatch) -> None:
    """#854: a click on a header column takes that column's sort at
    its natural direction, a click on the active column flips the
    direction, the arrow follows, and the standing refresh holds
    the sort whatever order the daemon serves."""
    scripted_link(monkeypatch, [])
    data = FakeData(
        [
            stamp(row(id="bravo", name="bravo"), "2026-01-01T00:00:00"),
            stamp(row(id="alpha", name="alpha"), "2026-01-03T00:00:00"),
        ]
    )
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))  # created desc
        header = app.query_one("#columns")
        await click_until(  # NAME, natural ascending
            pilot, header, (0, 0), lambda: "NAME ↑" in str(header.content)
        )
        assert "bravo" in row_text(app, 1)
        await click_until(  # the active column flips
            pilot, header, (0, 0), lambda: "NAME ↓" in str(header.content)
        )
        await wait_for(lambda: "bravo" in row_text(app, 0))
        # The standing refresh holds the sort: the daemon serves
        # the rows the other way round, the listing stays
        # name-descending.
        data.rows = list(reversed(data.rows))
        app.screen.refresh_rows()
        await pilot.pause()
        await wait_for(lambda: "bravo" in row_text(app, 0))
        assert "NAME ↓" in str(header.content)


async def test_a_header_click_maps_by_the_drawn_columns(
    monkeypatch,
) -> None:
    """#854 review: the click's offset is content cells — the
    header's one-cell CSS gutter sits before the NAME column, so
    a click on a column's first drawn character picks that column
    and a click on the last gap cell before it picks the column
    behind the gap. The widened layout maps by its own widths."""
    scripted_link(monkeypatch, [])
    data = FakeData(
        [
            stamp(
                row(id="bravo", name="bravo", status="stopped"),
                "2026-01-01T00:00:00",
            ),
            stamp(
                row(id="alpha", name="alpha", status="running"),
                "2026-01-03T00:00:00",
            ),
        ]
    )
    app, _ = make_app(data)
    async with app.run_test(size=(120, 30)) as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))
        screen = app.screen
        await wait_for(lambda: screen.columns != rows_mod.LIST_COLUMNS)
        header = app.query_one("#columns")
        gutter = header.content_region.x - header.region.x
        name_width = screen.columns[0][1]
        status_start = gutter + name_width + len(rows_mod.COLUMN_GAP)
        await click_until(  # the gap's last cell picks the column behind
            pilot,
            header,
            (status_start - 1, 0),
            lambda: screen.sort == ("NAME", False),
        )
        await click_until(  # the column's first drawn character picks it
            pilot,
            header,
            (status_start, 0),
            lambda: (
                screen.sort == ("STATUS", False)
                and "STATUS ↑" in str(header.content)
            ),
        )
        # The lifecycle order: running ranks before stopped.
        await wait_for(lambda: "alpha" in row_text(app, 0))
        assert "bravo" in row_text(app, 1)


async def test_a_click_during_a_rebuild_flight_is_dropped(
    monkeypatch,
) -> None:
    """#854: a click landing while the listing's rebuild flight is
    in flight is dropped — its sort state stands and the header
    carries it, and the standing refresh serves the order; and a
    click after the header left the tree (a teardown window)
    re-sorts quietly, the missing header a skip and not a
    crash."""
    scripted_link(monkeypatch, [])
    data = FakeData(
        [
            stamp(row(id="bravo", name="bravo"), "2026-01-01T00:00:00"),
            stamp(row(id="alpha", name="alpha"), "2026-01-03T00:00:00"),
        ]
    )
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "alpha" in row_text(app, 0))
        screen = app.screen
        screen.rows_loading = True  # a refresh holds the flight
        screen.pick_column(0)  # the NAME click drops
        await pilot.pause()
        assert "alpha" in row_text(app, 0)  # the display never moved
        assert screen.sort == ("NAME", False)  # the state stands
        assert "NAME ↑" in str(app.query_one("#columns", Static).content)
        screen.rows_loading = False
        await app.query_one("#columns").remove()  # the teardown window
        screen.pick_column(0)  # the active column flips, quietly
        assert screen.sort == ("NAME", True)
        await pilot.pause()


async def test_the_listing_refreshes_while_it_stands(monkeypatch) -> None:
    """#470 L2 over #1019: the list reloads on the frames the
    daemon publishes — a workspace another surface created
    appears without a keypress, newest-first on top."""
    factory = scripted_listing(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: list_children(app) == 1)
        data.rows.append(
            stamp(row(id="ws-b", name="beta"), "2026-02-01T00:00:00")
        )
        factory.made[0].push(
            '{"event": "workspace.created", '
            '"data": {"id": "ws-b", "name": "beta"}}'
        )
        await wait_for(lambda: list_children(app) == 2, timeout=30.0)
        # The fresh row lands on top once its paint lands (the
        # compose stream lags the row count under load).
        await wait_for(lambda: "beta" in row_text(app, 0))


async def test_the_typeahead_jumps_the_focus(monkeypatch) -> None:
    """#470 L4: ``/`` opens the typeahead — typing moves the list's
    focus to the first row whose name starts with the term, a term
    nothing starts with names itself on the status line, and Enter
    closes the modal with the match standing."""
    scripted_link(monkeypatch, [])
    data = FakeData(
        [
            row(),
            row(id="ws-b", name="beta"),
            row(id="ws-c", name="nix"),
        ]
    )
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "3 workspaces" in status_text(app))
        rows = app.query_one("#rows")
        await pilot.press("/")
        await wait_for(
            lambda: isinstance(app.screen, main_screen_mod.SearchScreen)
        )
        for key in "ni":
            await pilot.press(key)

        def highlighted_is(ws_id: str) -> bool:
            child = rows.highlighted_child
            return child is not None and child.workspace_id == ws_id

        await wait_for(lambda: highlighted_is("ws-c"))
        # A term nothing starts with ("niz") names itself; the
        # focus keeps its place. Escape closes the modal through
        # its own binding; a reopened search takes an emptied term
        # (backspace) and Enter closes it with the match standing.
        await pilot.press("z")
        await wait_for(lambda: "no workspace starts with" in status_text(app))
        await pilot.press("escape")
        await wait_for(
            lambda: not isinstance(app.screen, main_screen_mod.SearchScreen)
        )
        assert rows.highlighted_child is not None
        assert rows.highlighted_child.workspace_id == "ws-c"
        await pilot.press("/")
        await wait_for(
            lambda: isinstance(app.screen, main_screen_mod.SearchScreen)
        )
        await pilot.press("n", "backspace")
        await pilot.press("enter")
        await wait_for(
            lambda: not isinstance(app.screen, main_screen_mod.SearchScreen)
        )
        assert rows.highlighted_child is not None
        assert rows.highlighted_child.workspace_id == "ws-c"


async def test_a_mismatched_power_key_skips_client_side(monkeypatch) -> None:
    """#470 L5: a power verb the focused row's own status makes
    pointless names the page's skip note client-side — the same
    words both screens read — and the daemon takes no call."""
    scripted_link(monkeypatch, [])
    data = FakeData([row(status="running")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: "1 workspace" in status_text(app))
        await pilot.press("s")
        await wait_for(
            lambda: "Start skipped: workspace is running" in status_text(app)
        )
        await pilot.pause()
        assert ("start", WS) not in data.calls


async def test_a_row_selection_opens_the_page(monkeypatch) -> None:
    """#470: a row's selection — the message a mouse click fires —
    opens its workspace's page, the ListView's own path beside
    the Enter binding."""
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "1 workspace" in status_text(app))
        # The settle gate, not the status line: the count can
        # stand on the line while the first rebuild's swap window
        # is still open (#519). Since #1179 the message fired
        # there opens the stand-in row's page all the same — the
        # gated and the ungated press read the same row.
        await wait_for(lambda: listing_settled(app))
        app.screen.on_list_view_selected(None)  # the click's message
        await wait_for(lambda: on_page(app))


async def test_a_row_selection_inside_the_swap_window_opens_the_row(
    monkeypatch,
) -> None:
    """#1179, over #519: the selection message fired inside the
    first rebuild's swap window opens the page of the row the
    swap returns to. #519 gated the message past the window
    because one fired there no-oped into the no-focus flash (the
    #518 lane's shape); the window answers now, so the gate is a
    read's gate, not the message's. The mount seam holds the
    window open the way a descheduled runner does."""
    original = Vertical.mount
    window = asyncio.Event()

    async def stalled_mount(self, *widgets, **kwargs):
        if any(getattr(widget, "id", None) == "rows" for widget in widgets):
            window.set()
            await asyncio.sleep(0.7)  # the deschedule the CI lane rides
        return await original(self, *widgets, **kwargs)

    monkeypatch.setattr(Vertical, "mount", stalled_mount)
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(window.is_set)
        assert list_children(app) == -1  # inside the window: no list answers
        listing = app.screen
        listing.on_list_view_selected(None)  # the click's message
        await wait_for(lambda: on_page(app))
        # The swap runs on under the page and lands its list.
        await wait_for(lambda: listing.swap_focus is None)
        assert listing.rows_widget() is not None


async def test_a_press_inside_the_swap_window_reaches_the_row(
    monkeypatch,
) -> None:
    """#1179: a key pressed inside a rebuild's swap window reaches
    the row the swap returns to. Between the old list's removal and
    the fresh one's focus no widget holds the focus — a bare press
    there lands on the screen's binding, and the screen used to
    answer ``no workspace focused`` with the row on its way. The
    mount seam holds the window open the way a descheduled runner
    does; the press starts the focused row — not the top one —
    and the fresh list lands on that same row."""
    original = Vertical.mount
    window = asyncio.Event()

    async def stalled_mount(self, *widgets, **kwargs):
        if any(getattr(widget, "id", None) == "rows" for widget in widgets):
            window.set()
            await asyncio.sleep(0.7)  # the deschedule the CI lane rides
        return await original(self, *widgets, **kwargs)

    monkeypatch.setattr(Vertical, "mount", stalled_mount)
    scripted_listing(monkeypatch, [])
    data = FakeData(
        [row(status="running"), row(id="ws-b", name="beta", status="stopped")]
    )
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 2)
        await startup_quiet(pilot, app)
        screen = app.screen
        screen.rows_widget().index = 1  # beta, the row the swap keeps
        await pilot.pause()
        window.clear()  # the first build's mount set it
        # A poke with a row changed: the listing swaps.
        data.rows[0]["status"] = "stopped"
        screen.action_refresh()
        await wait_for(window.is_set)
        # The window stands: no list answers, nothing holds the
        # focus, and the screen still knows its row.
        assert list_children(app) == -1
        assert app.focused is None
        assert screen.focused_row()["id"] == "ws-b"
        await pilot.press("s")
        await wait_for(lambda: data.calls == [("start", "ws-b")])
        await wait_for(lambda: swap_closed(app))
        await wait_for(lambda: screen.rows_widget() is not None)
        assert screen.rows_widget().highlighted_child.workspace_id == "ws-b"
        assert "beta running" in status_text(app)


async def test_a_first_builds_window_answers_its_top_row(monkeypatch) -> None:
    """#1179: the first build's window answers too — the status
    line can read the count while the first list still mounts, and
    the press there takes the row the fresh list is about to
    highlight."""
    original = Vertical.mount
    window = asyncio.Event()

    async def stalled_mount(self, *widgets, **kwargs):
        if any(getattr(widget, "id", None) == "rows" for widget in widgets):
            window.set()
            await asyncio.sleep(0.7)
        return await original(self, *widgets, **kwargs)

    monkeypatch.setattr(Vertical, "mount", stalled_mount)
    scripted_listing(monkeypatch, [])
    data = FakeData([row(status="running")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(window.is_set)
        assert app.focused is None
        # The status timer's paint, by hand: the count stands on
        # the line while the first list still mounts.
        app.screen.sync_status()
        assert "1 workspace" in status_text(app)
        assert app.screen.focused_row()["id"] == WS
        await pilot.press("s")
        await wait_for(
            lambda: "Start skipped: workspace is running" in status_text(app)
        )
        await wait_for(lambda: swap_closed(app))
        await wait_for(lambda: app.screen.rows_widget() is not None)
        assert app.screen.rows_widget().highlighted_child.workspace_id == WS
        assert data.calls == []


async def test_the_swap_windows_tail_answers_the_kept_row(
    monkeypatch,
) -> None:
    """#1179: the window's tail, where the fresh list stands
    registered and its mount event has already highlighted the top
    row while the kept row is still a call away. The list's own
    answer there is the top row; the stand-in answers the kept one,
    so a press in that slice reaches the row the operator highlighted
    and not the listing's first. The probe reads both at the moment
    the kept row is applied."""
    seen: dict = {}
    original = main_screen_mod.focus_attr

    def probing_focus_attr(rows, attr, target) -> None:
        seen["row"] = app.screen.focused_row()["id"]
        seen["highlighted"] = rows.highlighted_child.workspace_id
        original(rows, attr, target)

    monkeypatch.setattr(main_screen_mod, "focus_attr", probing_focus_attr)
    scripted_listing(monkeypatch, [])
    data = FakeData(
        [row(), row(id="ws-b", name="beta"), row(id="ws-c", name="gamma")]
    )
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: list_children(app) == 3)
        await startup_quiet(pilot, app)
        screen = app.screen
        screen.rows_widget().index = 2  # gamma, the row the swap keeps
        await pilot.pause()
        seen.clear()  # the first build's apply is not the probe
        data.rows[0]["status"] = "running"  # a poke that swaps
        screen.action_refresh()
        await wait_for(lambda: "row" in seen)
        assert seen["row"] == "ws-c"  # the stand-in answers first
        assert (
            seen["highlighted"] == "ws-a"
        )  # the list's own answer: the top row
        await wait_for(lambda: swap_closed(app))
        assert screen.focused_row()["id"] == "ws-c"
        assert screen.rows_widget().highlighted_child.workspace_id == "ws-c"


async def test_a_stale_child_skips_in_the_repaint(monkeypatch) -> None:
    """#470 S3: the repaint walk skips a child whose row left the
    data under it before the rebuild lands — the walk stops
    quiet."""
    scripted_link(monkeypatch, [])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "1 workspace" in status_text(app))
        screen = app.screen
        standing = screen.rows
        screen.rows = []  # the row leaves before the rebuild lands
        screen.paint_rows()  # the stale child skips alone, no raise
        screen.rows = standing
        await app.query_one("#rows").children[0].query_one(Static).remove()
        screen.paint_rows()  # the pruned Static skips alone, no raise
        # A swap window (the list gone, the fresh one not yet
        # mounted) takes the same quiet exit.
        await app.query_one("#rows").remove()
        screen.paint_rows()


async def test_every_footer_names_its_enter_binding(monkeypatch) -> None:
    """#470 S4: the list, the workspace page, and the consent page
    all name Enter in their footers — the one key every screen
    answers, shown where the focused list would otherwise swallow
    it."""
    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)

    def enter_shown() -> bool:
        binding = app.screen.active_bindings.get("enter")
        return binding is not None and binding.binding.show

    async with app.run_test() as pilot:
        await wait_for(enter_shown)  # the list: open
        await open_page(pilot, app)
        await wait_for(enter_shown)  # the page: run
        await pilot.press("e")
        await wait_for(lambda: on_consent(app))
        await wait_for(enter_shown)  # the consent page: allow for…


async def test_every_footer_fits_the_smallest_terminal(monkeypatch) -> None:
    """#524: every footer the tree shows fits an 80-column
    terminal. The widest shapes — the list's and the workspace
    page's ten bindings, the consent page's eight with a hold
    waiting — abbreviate or drop what would not fit: the list's
    long words shorten
    (#581's ``Jmp``, ``Del``, and ``Rload``) and the command
    palette stays off
    (the tree registers no commands, and its docked key is twelve
    of the columns); nothing is clipped — a footer whose bindings
    outgrew the line scrolled the last of them out of sight."""
    scripted_link(monkeypatch, [rules_frame(), request_frame("r-1")])
    data = FakeData([row()])
    app, _ = make_app(data)

    def footer_settled(app) -> bool:
        """The top screen's footer has composed its bindings —
        the count the screen shows — and scrolled none of itself
        away; False until the layout settles, so the wait covers a
        screen the walk just pushed."""
        try:
            footer = app.screen.query_one("Footer")
        except NoMatches:
            return False
        shown = sum(
            1
            for _, binding, _, _ in app.screen.active_bindings.values()
            if binding.show
        )
        return len(footer.children) == shown and footer.max_scroll_x == 0

    async with app.run_test(size=(80, 24)) as pilot:
        # ten keys now (#565's Img); the settled footer still
        # scrolls nowhere at 80 columns
        await wait_for(lambda: footer_settled(app))
        assert len(app.screen.query_one("Footer").children) == 10
        # #581's words render, not just fit: the five that
        # shortened are the ones the footer shows.
        labels = {
            binding.description
            for _, binding, _, _ in app.screen.active_bindings.values()
            if binding.show
        }
        assert {"Jmp", "Strt", "Stp", "Scrts", "Rload"} <= labels
        await open_page(pilot, app)
        await wait_for(lambda: footer_settled(app))  # the page
        await pilot.press("e")
        await wait_for(lambda: on_consent(app))
        # A hold waiting widens the consent footer to its full
        # eight bindings — the shape tied with the list as the
        # tree's widest, so the fit claim must cover it (#524
        # review).
        await wait_for(
            lambda: len(app.screen.query_one("Footer").children) == 8
        )
        await wait_for(lambda: footer_settled(app))  # the consent page
        assert "ctrl+p" not in app.screen.active_bindings  # palette off


# -- the design pass (#470): the workspace page --------------------------


async def test_the_page_answers_the_lists_power_letters(monkeypatch) -> None:
    """#470 W5: ``s``/``S`` on the workspace page run the page's
    own power exchange — the letters the list binds — and the
    status pre-flight names the skip the dimmed row carries."""
    scripted_link(monkeypatch, [])

    # Patched before the page opens: open_page's tight enter
    # retry can queue a second enter that lands on the live
    # shell row (#368's hazard), and the row now spawns — a real
    # launcher would open a real terminal.
    async def record(argv):
        async def closed():
            return 0

        return SimpleNamespace(wait=closed)

    monkeypatch.setattr(follow_mod, "spawn_window", record)
    data = FakeData([row(status="stopped")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("S")
        await wait_for(
            lambda: "Stop skipped: workspace is stopped" in consent_text(app)
        )
        await pilot.pause()
        assert ("stop", WS) not in data.calls
        await pilot.press("s")
        await wait_for(lambda: ("start", WS) in data.calls)
        await wait_for(lambda: "running" in header_text(app))
        await pilot.press("S")  # stop again — the quick letter
        await wait_for(lambda: ("stop", WS) in data.calls)
        await wait_for(lambda: "stopped" in header_text(app))
        # The shell row's selection — the message a mouse click
        # fires — opens the window on the stopped workspace too
        # (#479): the ssh child boots it, so the row spawns
        # instead of naming a skip.
        app.screen.on_list_view_selected(None)
        await wait_for(lambda: "opened a shell window" in consent_text(app))
        assert "Shell skipped" not in consent_text(app)


# --- the session-start unlock (#515) ---------------------------------


def plant_session_key(monkeypatch, tmp_path) -> str:
    """The configured identity for the mount-time flow (#515):
    one fresh key named by MSKSC_IDENTITY_FILE — the public
    line."""
    pem, pub = MINT("ed25519")
    mine = tmp_path / "my-key"
    mine.write_text(pem)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    monkeypatch.delenv("MSKSC_PUBKEY_FILE", raising=False)
    return pub


def cold_pending(pub: str) -> list[dict]:
    """One locked pending row (#514): a blob wrapped to *pub*."""
    import base64

    from msks import agecrypto

    return [
        {
            "id": 7,
            "workspaces": [],
            "name": "github_api",
            "dests": [],
            "created_at": "2030-01-02T03:04:05",
            "expires_at": None,
            "blobs": [
                {
                    "recipient": "h",
                    "ciphertext": base64.b64encode(
                        agecrypto.encrypt(b"tok", pub)
                    ).decode(),
                }
            ],
            "staleness": {"missing": [], "stale": []},
            "unlocked": False,
        }
    ]


async def test_the_session_unlock_runs_at_start(tmp_path, monkeypatch) -> None:
    """The tree's mount offer (#515): a cold cache with the
    configured key present unlocks itself — the upload carries
    the decrypted value and the outcome flashes on the list's
    status line."""
    pub = plant_session_key(monkeypatch, tmp_path)
    data = FakeData([row()])
    data.pending_rows = cold_pending(pub)
    app, _follow = make_app(data)
    async with app.run_test() as _pilot:
        await wait_for(lambda: data.unlock_calls)
        (values,) = data.unlock_calls
        assert values == [{"placeholder_id": 7, "value": "tok"}]
        await wait_for(
            lambda: "unlocked 1 placeholder row" in status_text(app)
        )


async def test_a_warm_store_stays_quiet_at_start(
    tmp_path, monkeypatch
) -> None:
    """Nothing to say (#515): the daemon holds every row's
    plaintext, and the mount flow sends nothing and flashes
    nothing."""
    pub = plant_session_key(monkeypatch, tmp_path)
    data = FakeData([row()])
    data.pending_rows = [dict(r, unlocked=True) for r in cold_pending(pub)]
    app, _follow = make_app(data)
    async with app.run_test() as _pilot:
        await wait_for(lambda: "workspace" in status_text(app))
        assert data.unlock_calls == []


async def test_no_identity_configured_stays_quiet_at_start(
    monkeypatch,
) -> None:
    """An operator without a configured key (#515): the mount
    flow has nothing to offer and says nothing — the secrets
    page's explicit action is where the named line lives."""
    monkeypatch.delenv("MSKSC_IDENTITY_FILE", raising=False)
    data = FakeData([row()])
    data.pending_rows = [
        {
            "unlocked": False,
            "blobs": [{"recipient": "h", "ciphertext": "eA=="}],
        }
    ]
    app, _follow = make_app(data)
    async with app.run_test() as _pilot:
        await wait_for(lambda: "workspace" in status_text(app))
        assert data.unlock_calls == []


async def test_an_encrypted_key_prompts_once_at_start(
    tmp_path, monkeypatch
) -> None:
    """The acceptance bar (#510): the session's one passphrase
    prompt — the modal at start, answered once, the row unlocked
    through it."""
    from textual.widgets import Input

    pem, pub = MINT("ed25519")
    mine = tmp_path / "enc-key"
    mine.write_text(encrypted(pem))
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    monkeypatch.delenv("MSKSC_PUBKEY_FILE", raising=False)
    data = FakeData([row()])
    data.pending_rows = cold_pending(pub)
    app, _follow = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(field_up(app))
        app.screen.query_one("#pass-field", Input).value = "pw"
        await pilot.press("enter")
        await wait_for(lambda: data.unlock_calls)
        (values,) = data.unlock_calls
        assert values == [{"placeholder_id": 7, "value": "tok"}]


async def test_the_unlock_note_fits_the_dialog() -> None:
    """The unlock note renders whole (#916): the fixed words
    leave room for a realistic key name inside the form's
    50-column text width (width 56 less the border and the
    padding), so the name-led note — the key file's passphrase
    and its purpose — does not die to the ellipsis the old
    102-column note always hit."""
    from pathlib import Path

    from msks.client.tui.unlock import PassphraseScreen

    app, _ = make_app(FakeData([]))
    async with app.run_test(size=(80, 24)) as pilot:
        app.push_screen(PassphraseScreen(Path("id_ed25519_github")))
        await pilot.pause()
        note = app.screen.query_one("#pass-note", Static)
        assert str(note.content) == (
            "id_ed25519_github passphrase for secrets unlock"
        )
        # The note's own region width is the budget the CSS
        # gives it (the form's text width); the name is the only
        # variable part, and it must fit inside it.
        assert len(str(note.content)) <= note.region.width


async def test_a_refused_unlock_flashes_at_start(
    tmp_path, monkeypatch
) -> None:
    """A daemon that refuses the upload (#515): the one-line
    refusal flashes on the list's status line — the tree's
    guarded shape, never a retry and never a failed tree."""
    pub = plant_session_key(monkeypatch, tmp_path)
    data = FakeData([row()])
    data.pending_rows = cold_pending(pub)
    data.fail.add("unlock")
    app, _follow = make_app(data)
    async with app.run_test() as _pilot:
        await wait_for(lambda: "unlock failed" in status_text(app))


def field_up(app) -> Callable[[], bool]:
    """The passphrase modal's masked field is on the screen."""

    def check() -> bool:
        try:
            app.screen.query_one("#pass-field")
            return True
        except Exception:
            return False

    return check


async def test_the_data_seam_serves_the_unlock_pair(
    monkeypatch,
) -> None:
    """TuiData's unlock exchanges (#515): the pending GET and the
    unlock POST over the real seam — the same shapes the flow
    and the CLI ride."""
    monkeypatch.setenv("MSKSC_URL", "https://api.test")
    monkeypatch.setenv("MSKSC_TOKEN", "tok")
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append((request.method, request.url.path))
        if (request.method, request.url.path) == (
            "GET",
            "/api/v1/secrets/pending",
        ):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"unlocked": [7]})

    data = data_mod.TuiData(transport=httpx.MockTransport(handler))
    assert await data.pending_secrets() == []
    assert await data.unlock_secrets(
        [{"placeholder_id": 7, "value": "tok"}]
    ) == {"unlocked": [7]}
    assert ("GET", "/api/v1/secrets/pending") in asked
    assert ("POST", "/api/v1/secrets/unlock") in asked


def test_the_ssh_flow_reports_a_refusal_without_a_console(
    monkeypatch, caplog
) -> None:
    """The real refusal chain (#562 review, #748): the forward
    probe lands the daemon's named refusal in this process — the
    child ssh spawns never surfaces it — and the flow opens
    nothing in the session's place: the note the restarted tree
    flashes leads with the ``msks console`` suggestion and follows
    with the refusal's first line, and the log keeps the full
    refusal."""

    def refused_forward(workspace_id):
        raise SystemExit("msks: forward unavailable — workspace w1 has no NIC")

    def never(workspace_id, passthrough, transport=None):
        raise AssertionError("ssh must not run past the probe")

    def console(workspace_id):
        raise AssertionError("a refused ssh opens no console (#748)")

    monkeypatch.setattr(follow_mod, "ensure_forward", refused_forward)
    monkeypatch.setattr(follow_mod, "run_workspace_ssh", never)
    monkeypatch.setattr(follow_mod, "run_workspace_shell", console)
    with caplog.at_level("WARNING", logger="msks.client.tui.follow"):
        assert follow_mod.run_ssh_flow("w1") == (
            "ssh refused — try msks console"
            " (msks: forward unavailable — workspace w1 has no NIC)"
        )
    assert "no NIC" in caplog.text


def test_the_ssh_flow_keeps_a_refusal_to_its_first_line(
    monkeypatch, caplog
) -> None:
    """A refusal's recovery paragraph would ellipsize off the
    flash's one row: the note carries the first line, the part
    the operator acts on, and the log keeps every line."""

    def refused_forward(workspace_id):
        raise SystemExit(
            "msks: no identity configured\nssh-add the key\nthen retry"
        )

    def never(workspace_id, passthrough, transport=None):
        raise AssertionError("ssh must not run past the probe")

    ran: list[str] = []

    monkeypatch.setattr(follow_mod, "ensure_forward", refused_forward)
    monkeypatch.setattr(follow_mod, "run_workspace_ssh", never)
    monkeypatch.setattr(follow_mod, "run_workspace_shell", ran.append)
    with caplog.at_level("WARNING", logger="msks.client.tui.follow"):
        assert follow_mod.run_ssh_flow("w1") == (
            "ssh refused — try msks console (msks: no identity configured)"
        )
    assert "then retry" in caplog.text
    assert ran == []


def test_the_flash_note_leads_with_the_console_suggestion(
    monkeypatch, caplog
) -> None:
    """The flash's one row ellipsizes at its end (#748): a
    refusal whose first line is long (the unheld-identity
    recovery line) must not push the suggestion off the row — the
    note puts the suggestion first and lets the reason take the
    ellipsized tail, while the log keeps the refusal whole."""

    long_line = (
        "msks: this client holds no private half for w1 "
        "— the agent lists none (ssh-add the key)"
    )

    def refused_forward(workspace_id):
        raise SystemExit(long_line)

    def never(workspace_id, passthrough, transport=None):
        raise AssertionError("ssh must not run past the probe")

    monkeypatch.setattr(follow_mod, "ensure_forward", refused_forward)
    monkeypatch.setattr(follow_mod, "run_workspace_ssh", never)
    monkeypatch.setattr(follow_mod, "run_workspace_shell", list.append)
    with caplog.at_level("WARNING", logger="msks.client.tui.follow"):
        note = follow_mod.run_ssh_flow("w1")
    assert note is not None  # the refused flow answers one line
    assert note.startswith("ssh refused — try msks console (")
    assert long_line in caplog.text


def test_the_ssh_flow_suggests_the_doctor_after_a_vmm_exit(
    monkeypatch, caplog
) -> None:
    """#1139: a boot the daemon refused on a VMM exit leaves the
    console no closer — it boots the workspace too — so the note's
    suggestion is the host's doctor, the refusal's first line
    still after it, and the log keeps the refusal whole. The real
    seam's message is two lines (the 503, then the row's status):
    the hint keys on the whole text, the note shows the first
    line only."""
    refused = VMM_REFUSAL + "\nmsks: w1 is created"

    def refused_forward(workspace_id):
        raise SystemExit(refused)

    def never(workspace_id, passthrough, transport=None):
        raise AssertionError("ssh must not run past the probe")

    monkeypatch.setattr(follow_mod, "ensure_forward", refused_forward)
    monkeypatch.setattr(follow_mod, "run_workspace_ssh", never)
    with caplog.at_level("WARNING", logger="msks.client.tui.follow"):
        note = follow_mod.run_ssh_flow("w1")
    hint = "run msksd doctor on the daemon's host"
    assert note == f"ssh refused — {hint} ({VMM_REFUSAL})"
    assert refused in caplog.text


def test_a_255_exit_reports_only_the_code(monkeypatch) -> None:
    """255 is ambiguous (ssh's connect failure, or a session whose
    own exit was 255 — ssh hands it through), and the probe
    already names every refusal the daemon can spell: a finished
    session is not followed by a surprise console, code only."""
    monkeypatch.setattr(follow_mod, "ensure_forward", lambda wid: None)
    monkeypatch.setattr(
        follow_mod, "run_workspace_ssh", lambda wid, p, transport=None: 255
    )
    ran: list[str] = []
    monkeypatch.setattr(follow_mod, "run_workspace_shell", ran.append)
    assert follow_mod.run_ssh_flow("w1") == "ssh exited 255"
    assert ran == []


def test_first_line_guards_the_empty_refusal() -> None:
    """An empty refusal reads as the bare word, never an empty
    parenthetical on the flash."""
    assert follow_mod.first_line("") == "refused"
    assert follow_mod.first_line("one\ntwo") == "one"


def test_a_session_that_ran_only_reports_its_code(monkeypatch) -> None:
    """A nonzero code that is not 255 was a session (or the
    guest's own exit): no console, just the code on the flash."""
    monkeypatch.setattr(follow_mod, "ensure_forward", lambda wid: None)
    monkeypatch.setattr(
        follow_mod, "run_workspace_ssh", lambda wid, p, transport=None: 7
    )
    monkeypatch.setattr(follow_mod, "run_workspace_shell", list.append)
    assert follow_mod.run_ssh_flow("w1") == "ssh exited 7"


def test_the_ssh_flow_succeeds_alone(monkeypatch) -> None:
    monkeypatch.setattr(follow_mod, "ensure_forward", lambda wid: None)
    monkeypatch.setattr(
        follow_mod, "run_workspace_ssh", lambda wid, p, transport=None: 0
    )
    ran: list[str] = []

    def console(workspace_id):
        ran.append(workspace_id)

    monkeypatch.setattr(follow_mod, "run_workspace_shell", console)
    assert follow_mod.run_ssh_flow("w1") is None
    assert ran == []


def test_land_flow_carries_notes_and_refusals(monkeypatch) -> None:
    """The flow landing (#562): a flow's note becomes the restarted
    tree's first flash, a refusal's SystemExit reason lands the
    same way, and a flow with nothing to say leaves the seed
    alone."""
    follow = TuiFollow()
    monkeypatch.setattr(main_app, "run_follow_up", lambda a: "a note")
    main_app.land_flow(follow, ("ssh", "w1"))
    assert follow.seed == "a note"
    follow.seed = None
    monkeypatch.setattr(main_app, "run_follow_up", lambda a: None)
    main_app.land_flow(follow, ("ssh", "w1"))
    assert follow.seed is None

    def refused(a):
        raise SystemExit("no daemon")

    monkeypatch.setattr(main_app, "run_follow_up", refused)
    main_app.land_flow(follow, ("ssh", "w1"))
    assert follow.seed == "no daemon"

    def interrupted(a):
        raise KeyboardInterrupt()

    monkeypatch.setattr(main_app, "run_follow_up", interrupted)
    main_app.land_flow(follow, ("ssh", "w1"))
    assert follow.seed == "interrupted — the tree reopened"


def test_the_ssh_flow_reports_a_refusal_the_ssh_run_raises(
    monkeypatch, caplog
) -> None:
    """A SystemExit the ssh run itself raises — ssh missing from
    PATH, an identity this client holds nowhere — reports the
    same way as a probe refusal (#748): the note and the log, no
    console in its place."""

    def refused_ssh(workspace_id, passthrough, transport=None):
        raise SystemExit("msks ssh: ssh not found on PATH")

    ran: list[str] = []
    monkeypatch.setattr(follow_mod, "ensure_forward", lambda wid: None)
    monkeypatch.setattr(follow_mod, "run_workspace_ssh", refused_ssh)
    monkeypatch.setattr(follow_mod, "run_workspace_shell", ran.append)
    with caplog.at_level("WARNING", logger="msks.client.tui.follow"):
        assert follow_mod.run_ssh_flow("w1") == (
            "ssh refused — try msks console (msks ssh: ssh not found on PATH)"
        )
    assert "ssh not found on PATH" in caplog.text
    assert ran == []


async def _record_probe(seen, address, token, ssl_ctx):
    seen["address"] = address
    seen["token"] = token
    seen["ssl"] = ssl_ctx


def test_ensure_forward_boots_then_probes_the_ssh_port(monkeypatch) -> None:
    """The real wiring (#562, round-2 review): a stopped workspace
    boots first — the shell action's session boots it itself
    (#479), and the daemon refuses a stopped forward instantly —
    then the flow dials the forward websocket for the workspace's
    ssh port. A unix-socket daemon dials with no TLS context (the
    spurious not-verified warning would print on every action); a
    TCP daemon builds one."""
    seen: dict[str, object] = {}
    order: list[str] = []

    async def booted(workspace_id, url, token, ssl_ctx=None, transport=None):
        order.append("boot")

    def record_probe(address, token, ssl_ctx):
        order.append("probe")
        seen["address"] = address
        seen["token"] = token
        seen["ssl"] = ssl_ctx

    async def probe(address, token, ssl_ctx):
        record_probe(address, token, ssl_ctx)

    monkeypatch.setattr(follow_mod, "ensure_running", booted)
    monkeypatch.setattr(follow_mod.forward_mod, "probe", probe)
    monkeypatch.setattr(follow_mod, "env_url", lambda: "ws://127.0.0.1:8660")
    monkeypatch.setattr(follow_mod, "env_token", lambda: "tok")
    monkeypatch.setattr(follow_mod, "ssl_context", lambda: "TLS")
    follow_mod.ensure_forward("w1")
    assert order == ["boot", "probe"]
    assert seen["address"] == (
        "ws://127.0.0.1:8660/api/v1/workspaces/w1/forward/22"
    )
    assert seen["token"] == "tok"
    assert seen["ssl"] == "TLS"


def test_ensure_forward_dials_a_unix_daemon_without_tls(monkeypatch) -> None:
    seen: dict[str, object] = {}

    async def booted(workspace_id, url, token, ssl_ctx=None, transport=None):
        pass

    async def probe(address, token, ssl_ctx):
        seen["ssl"] = ssl_ctx

    monkeypatch.setattr(follow_mod, "ensure_running", booted)
    monkeypatch.setattr(follow_mod.forward_mod, "probe", probe)
    monkeypatch.setattr(
        follow_mod, "env_url", lambda: "http+unix://%2Frun%2Fx"
    )
    monkeypatch.setattr(follow_mod, "env_token", lambda: None)
    monkeypatch.setattr(
        follow_mod,
        "ssl_context",
        lambda: (_ for _ in ()).throw(AssertionError),
    )
    follow_mod.ensure_forward("w1")
    assert seen["ssl"] is None


CHANNEL = [
    {
        "ref": "debian:13.6",
        "description": "Debian 13.6 cloud image, kernel 6.12, "
        "cloud-init, the egress module set and consent stack",
        "kernel": "6.12.107+deb13",
        "size": 279_000_000,
        "url": "https://example.com/debian.tar.zst",
        "hash": "a" * 64,
    },
    {
        "ref": "nixos:26.05",
        "description": "NixOS 26.05, kernel 6.18",
        "size": 651_000_000,
        "url": "https://example.com/nixos.tar.zst",
        "hash": "b" * 64,
    },
]


def scripted_manifest(monkeypatch, rows=None, refusal=None):
    """Patch the picker's manifest fetch (#565) with rows or a
    one-line refusal, the way the channel answers."""
    from msks.client.tui import importer as importer_mod

    async def fetch(url, transport=None):
        if refusal is not None:
            raise SystemExit(refusal)
        return rows if rows is not None else CHANNEL

    monkeypatch.setattr(importer_mod, "fetch_manifest", fetch)
    return importer_mod


def test_the_arch_filter_helpers() -> None:
    """#717's pair: the daemon's machine is read from /health —
    an absent, empty, or junk word is None — and a row serves a
    machine when it declares that arch or declares none at all
    (the #638 rule)."""
    from msks.client.tui.importer import daemon_machine, row_serves_arch

    assert daemon_machine(None) is None
    assert daemon_machine({}) is None
    assert daemon_machine({"machine": ""}) is None
    assert daemon_machine({"machine": 7}) is None
    assert daemon_machine({"machine": "x86_64"}) == "x86_64"
    assert row_serves_arch({"arch": "aarch64"}, None)
    assert row_serves_arch({"arch": "aarch64"}, "x86_64") is False
    assert row_serves_arch({"arch": "x86_64"}, "x86_64")
    assert row_serves_arch({}, "x86_64")
    assert row_serves_arch({"arch": ""}, "x86_64")
    # Truthy junk arch hides, the way the #638 guard refuses it
    # (a mistyped arch is a broken channel — manifest_row names
    # it before the page mounts).
    assert row_serves_arch({"arch": 3}, "x86_64") is False


async def test_the_published_list_filters_foreign_arch_rows(
    monkeypatch,
) -> None:
    """#717: the published group carries the rows the daemon's
    own machine can boot — a row declaring the other
    architecture stays off the page, and a row that declares
    none shows everywhere."""
    rows = [
        {
            "ref": "debian:13.6",
            "url": "https://example.com/amd64.tar.zst",
            "size": 104_857_600,
            "arch": "x86_64",
        },
        {
            "ref": "debian-arm:13.6",
            "url": "https://example.com/arm64.tar.zst",
            "size": 52_428_800,
            "arch": "aarch64",
        },
        {
            "ref": "hand-rolled:1",
            "url": "https://example.com/hand.tar.zst",
            "size": 1_048_576,
        },
    ]
    scripted_manifest(monkeypatch, rows=rows)
    data = FakeData([])
    data.health_doc = {"machine": "x86_64"}
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        labels = [
            str(option.prompt)
            for option in app.screen.query_one(OptionList).options
        ]
        assert any("(100 MiB)" in label for label in labels)
        assert any("(1 MiB)" in label for label in labels)
        assert not any("(50 MiB)" in label for label in labels)


async def test_the_import_key_opens_the_channel_picker(monkeypatch) -> None:
    """#565: ``i`` on the list fetches the manifest and offers the
    published images — ref, the baked description (capped), and
    the download size — with no daemon call made yet."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: type(app.screen).__name__ == "ImagesScreen")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        options = app.screen.query_one(OptionList)
        labels = [str(o.prompt) for o in options.options]
        assert any("debian:13.6" in label for label in labels)
        assert any("(266 MiB)" in label for label in labels)
        status = str(app.screen.query_one("#import-picker-status").content)
        assert "in the catalog ·" in status and "published" in status
        assert data.import_calls == []


async def test_picking_a_row_imports_through_the_daemon(monkeypatch) -> None:
    """Enter on a row dismisses into the importing modal, the
    daemon import runs with the row's URL, and the success flash
    names the ref and hash; the create form's catalog carries the
    image from there."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        await pilot.press("enter")
        # The importing modal is transient against an instant fake
        # import — the observable contract is the call and the
        # flash, not the modal's lifetime.
        await wait_for(lambda: data.import_calls == [CHANNEL[0]["url"]])
        await wait_for(
            lambda: "imported debian:13.6 (aaaaaaaaaaaa)" in status_text(app)
        )


async def test_cancelling_the_picker_imports_nothing(monkeypatch) -> None:
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.query(OptionList) != [])
        await pilot.press("q")
        await wait_for(lambda: type(app.screen).__name__ != "ImagesScreen")
        assert data.import_calls == []


async def test_a_refused_import_lands_on_the_failure_panel(
    monkeypatch,
) -> None:
    """A daemon the ceiling or floor refuses (or a fetch that
    fails mid-download) surfaces its reason on the panel — a
    five-second flash would drop the detail."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    data.import_refusal = "download exceeds the import ceiling"
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        await pilot.press("enter")
        await wait_for(lambda: on_failure(app))
        detail = str(app.screen.query_one("#failure-detail").render())
        assert "download exceeds the import ceiling" in detail


async def test_a_failed_manifest_fetch_names_the_cause(monkeypatch) -> None:
    scripted_manifest(
        monkeypatch, refusal="cannot fetch the image manifest: offline"
    )
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: on_failure(app))
        detail = str(app.screen.query_one("#failure-detail").render())
        assert "cannot fetch the image manifest: offline" in detail
        assert data.import_calls == []


async def test_an_empty_manifest_leaves_the_catalog_group(
    monkeypatch,
) -> None:
    """#571: the page is the catalog AND the channel — a channel
    carrying nothing still shows the catalog group (the manifest
    only failed to list, and the operator's images are real)."""
    scripted_manifest(monkeypatch, rows=[])
    data = FakeData([row()])
    data.images_rows = [catalog_row()]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        labels = [
            str(o.prompt) for o in app.screen.query_one(OptionList).options
        ]
        assert "In the catalog" in labels
        assert any("debian:13.6" in label for label in labels)
        assert not on_failure(app)


async def test_q_on_the_importing_modal_closes_it(monkeypatch) -> None:
    """q while the daemon still downloads: the modal closes (the
    import itself cannot be cancelled — the POST runs to
    completion) and the flash still lands when it finishes."""
    import asyncio

    scripted_manifest(monkeypatch)
    release = asyncio.Event()

    class Held(FakeData):
        async def import_image(self, source: str) -> dict:
            self.import_calls.append(source)
            await release.wait()
            return {
                "ref": "debian:13.6",
                "hash": "a" * 64,
                "name": "debian",
                "version": "13.6",
            }

    data = Held([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        await pilot.press("enter")
        await wait_for(lambda: data.import_calls == [CHANNEL[0]["url"]])
        # One elapsed tick paints first (the label carries the
        # ref and the running seconds); then the cancel — the
        # modal's repeating timer holds pilot.press's idle wait,
        # so it drives the action directly, the same one the q
        # binding routes through.
        app.screen.tick()
        assert "importing debian:13.6" in str(
            app.screen.query_one("#importing-status").content
        )
        app.screen.action_cancel()
        await wait_for(lambda: type(app.screen).__name__ != "ImportingScreen")
        # The park the cancel once hid (#888 review): the modal's
        # removal awaited the screen's ``_task`` — the import
        # itself — so the pump froze behind the closed modal for
        # as long as the daemon downloads. With the flight under
        # its own name, a pause completes while it still runs.
        await asyncio.wait_for(pilot.pause(), 5)
        assert not release.is_set()
        release.set()
        await wait_for(
            lambda: "imported debian:13.6 (aaaaaaaaaaaa)" in status_text(app)
        )


def test_a_heading_holds_no_action() -> None:
    """A heading row (or a stale index) selects nothing — the
    page's actions key off the entry kind, so Enter on a heading
    decides nothing."""
    from msks.client.tui.importer import ImagesScreen

    screen = ImagesScreen()
    screen.entries = [("heading", None)]

    class FakeOptions:
        highlighted = 0

    stand_in_lookup(screen, lambda selector, expect=None: FakeOptions())
    assert screen.selected_entry() is None

    class Beyond:
        highlighted = 99  # a stale index past a rebuilt list

    stand_in_lookup(screen, lambda selector, expect=None: Beyond())
    assert screen.selected_entry() is None


async def test_the_data_seam_posts_the_import(monkeypatch) -> None:
    """The TUI's import exchange (#565): the pick's URL POSTs to
    the daemon's import endpoint over the shared TLS context."""
    from msks.client.tui.data import TuiData

    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(
            200, json={"ref": "debian:13.6", "hash": "a" * 64}
        )

    monkeypatch.setenv("MSKSC_URL", "https://daemon")
    monkeypatch.setenv("MSKSC_TOKEN", "tok")
    data = TuiData(transport=httpx.MockTransport(handler))
    record = await data.import_image("https://example.com/x.tar.zst")
    assert record["ref"] == "debian:13.6"
    assert posted[0].url.path == "/api/v1/images"
    assert json.loads(posted[0].content) == {
        "source": "https://example.com/x.tar.zst"
    }


async def test_a_cancelled_fetch_pops_nothing_later(monkeypatch) -> None:
    """Round-1 review's live repro, pinned: q while the fetch
    hangs cancels it — the later failure (or success) of that
    fetch touches no screen that stood on top in the meantime;
    a create form opened right after survives."""
    import asyncio

    release = asyncio.Event()

    async def hanging(url, transport=None):
        await release.wait()
        raise SystemExit("cannot fetch the image manifest: offline")

    from msks.client.tui import importer as importer_mod

    monkeypatch.setattr(importer_mod, "fetch_manifest", hanging)
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: type(app.screen).__name__ == "ImagesScreen")
        await pilot.press("q")
        await pilot.press("c")  # an innocent screen takes the top
        await wait_for(lambda: type(app.screen).__name__ == "CreateScreen")
        release.set()  # the cancelled fetch's failure lands now
        await asyncio.sleep(0.3)
        assert type(app.screen).__name__ == "CreateScreen"
        assert data.import_calls == []


async def test_a_mistyped_manifest_field_refuses_by_name() -> None:
    """A hand-written channel row with a string size (the
    fork/self-hosted case the setting exists for) names the row
    on the failure panel — the picker never strands on its
    fetching line."""
    from msks.client.tui import importer as importer_mod

    with pytest.raises(ValueError, match="size must be a number"):
        importer_mod.manifest_row(
            {"ref": "x:1", "url": "u", "size": "279000000"}
        )
    with pytest.raises(ValueError, match="description must be a string"):
        importer_mod.manifest_row({"ref": "x:1", "url": "u", "description": 7})
    with pytest.raises(ValueError, match="url must be a string"):
        importer_mod.manifest_row({"ref": "x:1", "url": 5})
    # The hash the deduped label slices validates like its
    # siblings — the round-2 Enter crash: an int hash on one row
    # detonated the pick of the NEXT row.
    with pytest.raises(ValueError, match="hash must be a string"):
        importer_mod.manifest_row({"ref": "x:1", "url": "u", "hash": 123})
    # The arch the #717 filter reads validates like its siblings
    # — a mistyped arch is a broken channel, and the page must
    # not offer a row the #638 guard would refuse on junk.
    with pytest.raises(ValueError, match="arch must be a string"):
        importer_mod.manifest_row({"ref": "x:1", "url": "u", "arch": 3})
    # An explicit null reads as absent (a generator's idiom), and
    # a negative size is no size.
    assert importer_mod.manifest_row(
        {"ref": "x:1", "url": "u", "description": None, "size": None}
    ) == {"ref": "x:1", "url": "u", "description": None, "size": None}
    assert importer_mod.size_label(-5) == "-"


def test_a_duplicated_ref_keeps_both_rows_selectable() -> None:
    """Two rows sharing a ref (a rebuilt archive) stay separate
    picks: the page selects by index, so identical labels cannot
    shadow one another."""
    from msks.client.tui.importer import ImagesScreen

    screen = ImagesScreen()
    screen.entries = [
        ("heading", None),
        ("published", {"ref": "x:1", "url": "a"}),
        ("published", {"ref": "x:1", "url": "b"}),
    ]

    class FakeOptions:
        highlighted = 2

    stand_in_lookup(screen, lambda selector, expect=None: FakeOptions())
    assert screen.selected_entry() == (
        "published",
        {"ref": "x:1", "url": "b"},
    )


def test_the_importing_modal_binds_q() -> None:
    """The modal's q binding is registered to its cancel action —
    a typo'd binding string would otherwise never be caught (the
    suite drives the action directly; the timer holds
    pilot.press)."""
    from msks.client.tui.importer import ImportingScreen

    keys = {
        (b.key, getattr(b, "action", None))
        for b in ImportingScreen.BINDINGS
        if isinstance(b, Binding)
    }
    assert ("q", "cancel") in keys


def test_the_picker_binds_its_cancel_keys() -> None:
    """The picker's escape binding too — the same typo class."""
    from msks.client.tui.importer import ImagesScreen

    keys = {
        (b.key, getattr(b, "action", None))
        for b in ImagesScreen.BINDINGS
        if isinstance(b, Binding)
    }
    assert ("escape", "back") in keys
    assert ("q", "back") in keys


def test_a_bool_size_refuses(monkeypatch) -> None:
    """A hand-written manifest's ``size: true`` (bools are ints
    in Python) is not a size — the row refuses by name."""
    from msks.client.tui.importer import manifest_row

    with pytest.raises(ValueError, match="size must be a number"):
        manifest_row({"ref": "x:1", "url": "u", "size": True})


def test_a_row_missing_its_pair_and_the_left_paths() -> None:
    """The validation's floor (a row without its ref/url pair)
    and the left-guarded exits: a screen already dismissed takes
    no second dismissal and fires no callback."""
    from msks.client.tui.importer import ImagesScreen, manifest_row

    with pytest.raises(ValueError, match="lacks ref/url"):
        manifest_row({"ref": "x:1"})
    with pytest.raises(ValueError, match="lacks ref/url"):
        manifest_row("not even a dict")

    screen = ImagesScreen()
    screen._left = True
    screen.action_back()  # already left: a second close is a no-op
    screen.land(SystemExit("late failure"))  # no pop, no panel


async def test_labels_on_a_left_screen_mount_nothing() -> None:
    """The left-guarded refresh: a re-read that finishes after
    the screen went rebuilds no list."""
    from msks.client.tui.importer import ImagesScreen

    screen = ImagesScreen()
    screen._left = True
    screen.catalog = [
        {
            "name": "x",
            "version": "1",
            "hash": "h",
            "default": True,
            "imported": "2026-10-18T13:00:00",
        }
    ]
    screen.published = []
    screen.entries = []

    async def quiet():
        screen.catalog = []

    screen.refetch_catalog = quiet
    screen.refresh_rows()
    await asyncio.sleep(0)
    assert screen.entries == []  # a left page rebuilt no list

    # And a reread that completes after the page left rebuilds
    # nothing — not even a widget lookup.
    async def late():
        screen.catalog = []

    screen.refetch_catalog = late

    def no_lookup(selector, expect=None):
        raise AssertionError("a left page queried its list")

    stand_in_lookup(screen, no_lookup)
    # The class's own reread (the stub above replaced the bound
    # one): the left check precedes the fetch, so no app, no
    # lookup, no rebuild.
    await type(screen).refetch_catalog(screen)
    assert screen.entries == []


async def test_a_queued_q_cannot_eat_the_failure_panel(monkeypatch) -> None:
    """Round-2's live repro, pinned: a q pressed while the hung
    fetch's failure is landing finds the screen already left —
    the panel survives on top."""
    import asyncio

    release = asyncio.Event()

    async def hanging(url, transport=None):
        await release.wait()
        raise SystemExit("cannot fetch the image manifest: offline")

    from msks.client.tui import importer as importer_mod

    monkeypatch.setattr(importer_mod, "fetch_manifest", hanging)
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: type(app.screen).__name__ == "ImagesScreen")
        picker = app.screen
        release.set()  # the failure lands; its pop is queued
        await wait_for(lambda: on_failure(app))
        # The landed failure marked its screen left, so the q the
        # operator had in flight when it landed is a no-op (its
        # pop would otherwise eat the panel that just landed) —
        # the panel stands, the queue stays empty.
        assert picker._left is True
        picker.action_back()
        await asyncio.sleep(0.2)
        assert on_failure(app)
        assert data.import_calls == []


def catalog_row(
    ref: str = "debian:13.6", digest: str = "a" * 64, default: bool = True
) -> dict:
    name, _, version = ref.partition(":")
    return {
        "hash": digest,
        "name": name,
        "version": version,
        "default": default,
        "imported": "2026-10-18T13:00:00",
        "kernel_version": "6.12",
        "kernel_format": "bzImage",
        "description": "the baked line",
    }


async def test_the_page_shows_both_groups_with_dates(monkeypatch) -> None:
    """#571: the catalog group carries the default marker and the
    import date; the published rows carry the membership marker
    or the build date (a dash when the row predates the field)."""
    scripted_manifest(
        monkeypatch,
        rows=[
            {**CHANNEL[0], "built_at": "2026-10-18T17:00:00Z"},
            {
                **CHANNEL[1],
                "hash": "c" * 64,
                "built_at": "2026-10-18T17:30:00Z",
            },
        ],
    )
    data = FakeData([row()])
    data.images_rows = [catalog_row()]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        labels = [
            str(o.prompt) for o in app.screen.query_one(OptionList).options
        ]
        assert "In the catalog" in labels
        assert any(
            "debian:13.6" in label
            and "[default]" in label
            and "2026-10-18" in label
            for label in labels
        )
        assert "Published" in labels
        # CHANNEL[0]'s hash ("a"*64) matches the catalog row.
        assert any("[imported]" in label for label in labels)
        # CHANNEL[1] shares debian's ref? no — its ref is nixos
        # with a foreign hash: it carries the build date.
        assert any("built 2026-10-18" in label for label in labels)


def test_membership_markers() -> None:
    from msks.client.tui.importer import membership

    same_hash = [catalog_row()]
    other_build = [catalog_row(digest="b" * 64)]
    assert (
        membership({"ref": "debian:13.6", "hash": "a" * 64}, same_hash)
        == "[imported]"
    )
    assert (
        membership({"ref": "debian:13.6", "hash": "z" * 64}, other_build)
        == "[local]"
    )
    assert membership({"ref": "alpine:3", "hash": "z" * 64}, other_build) == ""


async def test_enter_on_a_catalog_row_opens_the_detail(monkeypatch) -> None:
    """#571: Enter on a catalog row shows the full record; the
    page waits under it and closes back to it."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    data.images_rows = [catalog_row()]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        await pilot.press("enter")  # the highlight sits on the catalog row
        await wait_for(
            lambda: type(app.screen).__name__ == "ImageDetailScreen"
        )
        detail = str(app.screen.query_one("#image-detail").content)
        assert "debian:13.6" in detail
        assert "the baked line" in detail
        await pilot.press("q")
        await wait_for(lambda: type(app.screen).__name__ == "ImagesScreen")
        assert data.import_calls == []


async def test_D_deletes_a_catalog_row_through_confirm(monkeypatch) -> None:
    """#571: D on a catalog row confirms, deletes by hash, and
    the page refreshes (the row's markers move with the catalog)."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    data.images_rows = [catalog_row()]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        await pilot.press("D")
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("y")
        await wait_for(lambda: data.removed == ["a" * 64])
        await wait_for(lambda: "deleted debian:13.6" in status_text(app))
        assert data.import_calls == []


async def test_D_on_a_published_row_names_its_scope(monkeypatch) -> None:
    """D is the catalog group's key: on a published row (or a
    heading) it names what it deletes instead of confirming."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        options = app.screen.query_one(OptionList)
        options.highlighted = len(options.options) - 1  # a published row
        await pilot.press("D")
        await pilot.pause()
        assert type(app.screen).__name__ == "ImagesScreen"
        status = str(app.screen.query_one("#import-picker-status").content)
        assert "D deletes a catalog row" in status
        assert data.removed == []


async def test_a_refused_deletion_lands_on_the_panel(monkeypatch) -> None:
    """The daemon's refusal (an image a workspace boots) surfaces
    its reason — a flash would drop it."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    data.images_rows = [catalog_row()]
    data.remove_refusal = "image in use by workspace boofus"
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        await pilot.press("D")
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("y")
        await wait_for(lambda: on_failure(app))
        detail = str(app.screen.query_one("#failure-detail").render())
        assert "image in use by workspace boofus" in detail


async def test_a_failing_catalog_reread_lands_on_the_panel(
    monkeypatch,
) -> None:
    """The refresh after an import re-reads the catalog; a daemon
    that refuses mid-refresh names its cause on the panel (the
    real flow — the import's done-callback drives the reread)."""
    scripted_manifest(monkeypatch)

    class SecondReadFails(FakeData):
        def __init__(self, rows):
            super().__init__(rows)
            self.reads = 0

        async def images(self) -> list[dict]:
            self.reads += 1
            if self.reads > 1:
                raise RuntimeError("daemon away")
            return await super().images()

    data = SecondReadFails([row()])
    data.images_rows = [catalog_row()]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        # Highlight the last published row and import it: the
        # done-callback's reread fails and lands.
        options = app.screen.query_one(OptionList)
        options.highlighted = len(options.options) - 1
        await pilot.press("enter")
        await wait_for(lambda: data.import_calls != [])
        await wait_for(lambda: on_failure(app))
        await wait_for(lambda: app.screen.query("#failure-detail") != [])
        detail = str(app.screen.query_one("#failure-detail").render())
        assert "daemon away" in detail


async def test_a_none_selection_and_a_declined_confirm_decide_nothing() -> (
    None
):
    """The two early returns: Enter with nothing actionable
    selected does nothing, and a declined confirm deletes
    nothing."""
    from types import SimpleNamespace

    from msks.client.tui.importer import ImagesScreen

    screen = ImagesScreen()

    class FakeOptions:
        highlighted = None

    stand_in_lookup(screen, lambda selector, expect=None: FakeOptions())
    assert (
        screen.selected_entry() is None
    )  # nothing actionable stands selected
    # The handler reads the event's option alone; the stand-in
    # answers that member without the widget the real event wraps.
    assert (
        screen.on_option_list_option_selected(
            SimpleNamespace(option=None)  # ty: ignore[invalid-argument-type]
        )
        is None
    )
    # The declined confirm: the return comes before any delete or flash.
    assert await screen.delete_answered(False, catalog_row()) is None


async def test_the_data_seam_deletes_by_hash(monkeypatch) -> None:
    """The image page's exchange (#571): D resolves to DELETE by
    hash on the shared TLS context."""
    import httpx
    from msks.client.tui.data import TuiData

    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        deleted.append(request.url.path)
        return httpx.Response(200, json={"deleted": "x"})

    monkeypatch.setenv("MSKSC_URL", "https://daemon")
    monkeypatch.setenv("MSKSC_TOKEN", "tok")
    data = TuiData(transport=httpx.MockTransport(handler))
    await data.remove_image("a" * 64)
    assert deleted == [f"/api/v1/images/{'a' * 64}"]


async def test_the_refresh_keeps_entries_and_labels_aligned(
    monkeypatch,
) -> None:
    """Round-1 review's live repro, pinned: after a delete the
    rebuilt labels and the entries come from one walk — the row
    count matches, no spacer holds the highlight, and Enter on
    the highlighted row acts on a row that exists."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    data.images_rows = [
        catalog_row(),
        catalog_row(ref="alpine:3.20", digest="b" * 64),
    ]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        page = app.screen
        options = page.query_one(OptionList)
        assert len(options.options) == len(page.entries)
        await pilot.press("D")
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("y")
        await wait_for(lambda: data.removed)
        await wait_for(
            lambda: (
                len(page.query_one(OptionList).options) == len(page.entries)
            )
        )
        rebuilt = page.query_one(OptionList)
        assert len(rebuilt.options) == len(page.entries)  # one walk
        # The deleted row's entry is gone: every actionable index
        # maps to a live row.
        for index, (kind, entry) in enumerate(page.entries):
            if kind == "catalog":
                assert entry["hash"] != data.removed[0]


async def test_the_markers_render_not_parse(monkeypatch) -> None:
    """Round-1 review's invisible-marker finding, pinned: the
    list takes its labels as data — the rendered visual carries
    the brackets the markers live in."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    data.images_rows = [catalog_row()]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        options = app.screen.query_one(OptionList)
        assert options._markup is False  # labels are data, not markup
        # And the data survives: the stored prompt carries the
        # markers the rendered row would show (markup parsing
        # would have eaten them at render time — round 1's
        # invisible-marker finding).
        assert "[default]" in str(options.options[1].prompt)
        published = next(
            i
            for i, (kind, _r) in enumerate(app.screen.entries)
            if kind == "published"
        )
        assert "[imported]" in str(options.options[published].prompt)


async def test_free_text_in_the_detail_does_not_crash(monkeypatch) -> None:
    """A description carrying a stray closing tag is data, not a
    markup error — the detail screen opens and shows it."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    data.images_rows = [{**catalog_row(), "description": "kernel [/] test"}]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        await pilot.press("enter")
        await wait_for(
            lambda: type(app.screen).__name__ == "ImageDetailScreen"
        )
        detail = str(app.screen.query_one("#image-detail").content)
        assert "kernel [/] test" in detail


async def test_a_page_with_nothing_names_it(monkeypatch) -> None:
    """Both groups empty: the status line says so — headings alone
    with a silent Enter would read as a broken page."""
    scripted_manifest(monkeypatch, rows=[])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        status = str(app.screen.query_one("#import-picker-status").content)
        assert "both carry nothing" in status


async def test_a_page_closed_mid_reread_rebuilds_nothing(monkeypatch) -> None:
    """The read resolves, the page left under it: the second
    left check returns before any widget work."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        page = app.screen
        entries_before = list(page.entries)

        original = data.images

        async def closing_read():
            rows = await original()
            page._left = True  # closed while the read was in flight
            return rows

        data.images = closing_read

        def no_lookup(selector, expect=None):
            raise AssertionError("a closed page rebuilt its list")

        page.query_one = no_lookup
        await page.refetch_catalog()
        assert page.entries == entries_before


async def test_the_marker_moves_with_the_catalog(monkeypatch) -> None:
    """The refresh's headline behavior (#571): deleting the
    [imported] twin flips the published row to its build date;
    the failed panel names a catalog read, not a manifest fetch."""
    scripted_manifest(
        monkeypatch,
        rows=[
            {**CHANNEL[0], "built_at": "2026-10-18T17:00:00Z"},
        ],
    )
    data = FakeData([row()])
    data.images_rows = [catalog_row()]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        page = app.screen
        published = next(
            i
            for i, (kind, _r) in enumerate(page.entries)
            if kind == "published"
        )
        assert "[imported]" in str(
            page.query_one(OptionList).options[published].prompt
        )
        await pilot.press("D")
        await wait_for(lambda: type(app.screen).__name__ == "ConfirmScreen")
        await pilot.press("y")
        await wait_for(lambda: data.removed)

        def prompts():
            return [str(o.prompt) for o in page.query_one(OptionList).options]

        # The shrunken list moved the row: wait by content, not by
        # the pre-refresh index.
        await wait_for(lambda: all("[imported]" not in p for p in prompts()))
        assert any(
            "debian:13.6" in p and "built 2026-10-18" in p for p in prompts()
        )


async def test_a_failed_catalog_read_names_its_verb(monkeypatch) -> None:
    """The panel's title names the exchange that failed — a
    catalog re-read is not a manifest fetch."""
    scripted_manifest(monkeypatch)

    class SecondReadFails(FakeData):
        def __init__(self, rows):
            super().__init__(rows)
            self.reads = 0

        async def images(self) -> list[dict]:
            self.reads += 1
            if self.reads > 1:
                raise RuntimeError("daemon away")
            return await super().images()

    data = SecondReadFails([row()])
    data.images_rows = [catalog_row()]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        options = app.screen.query_one(OptionList)
        options.highlighted = len(options.options) - 1
        await pilot.press("enter")
        await wait_for(lambda: data.import_calls != [])
        await wait_for(lambda: on_failure(app))
        await wait_for(lambda: app.screen.query("#failure-title") != [])
        title = str(app.screen.query_one("#failure-title").content)
        assert "catalog read failed" in title


# -- the mounts surfaces (#620, part #624) --------------------------------


def mounted_row(status: str = "stopped") -> dict:
    """One row carrying mounts and their derived state: one
    healthy, one skipped, and a pending set (the skipped mount
    never attached, so the configured set and the last start's
    disagree)."""
    return {
        **row(status=status),
        "mounts": [
            {"host": "/srv/proj", "guest": "/mnt/proj", "mode": "rw"},
            {"host": "/srv/gone", "guest": "/mnt/gone", "mode": "rw"},
        ],
        "mounts_pending": True,
        "mount_issues": [
            {
                "kind": "skipped",
                "host": "/srv/gone",
                "guest": "/mnt/gone",
                "mode": "rw",
                "detail": (
                    "host path '/srv/gone' is outside the allowed "
                    "host-share roots"
                ),
            }
        ],
    }


def test_the_list_row_marks_unresolved_mounts() -> None:
    """The listing's status cell carries the count (#620, part
    #624): a row with issues reads its status and ✗N; a healthy
    row reads its status alone. The marker keeps its own
    prominence (#850): the ✗N span rides the warning color
    whatever the status word's class paints the word behind
    it."""
    from msks.client.tui.rows import (
        ISSUE_MARKER_COLOR,
        issue_marker,
        muted_style,
        row_content,
        status_with_issues,
    )

    # status_text prefixes the status's dot; the marker rides the
    # issue count. The row's skipped mount keeps its pair split
    # (mounts_pending), so the pending marker composes with it.
    assert status_with_issues(mounted_row()) == "✗1 ↻1 stopped"
    assert status_with_issues(row()) == "● stopped"
    assert issue_marker(mounted_row()) == "✗1"
    assert issue_marker(row()) is None
    # The marker splits the status cell's span: the count keeps
    # the warning color while the word behind it rides its own
    # class's color — muted for a stopped row, success for a
    # running one. The composed cell (✗, pending, word) clips at
    # the STATUS column: the pending marker's head and the word's
    # tail share the clipped span.
    stopped = row_content(mounted_row())
    assert "✗1 ↻…opped" in stopped.plain
    stopped_spans = {
        stopped.plain[span.start : span.end]: span.style
        for span in stopped.spans
    }
    assert stopped_spans["✗1"] == ISSUE_MARKER_COLOR
    assert stopped_spans[" ↻…opped"] == muted_style({})
    running = row_content(mounted_row(status="running"))
    running_spans = {
        running.plain[span.start : span.end]: span.style
        for span in running.spans
    }
    assert running_spans["✗1"] == ISSUE_MARKER_COLOR
    assert running_spans[" ↻…nning"] == "$success"
    # A healthy row keeps one span across the whole status cell.
    healthy = row_content(row())
    (span,) = healthy.spans
    assert healthy.plain[span.start : span.end] == "● stopped"
    assert span.style == muted_style({})


def test_the_list_row_marks_open_shells() -> None:
    """The listing's status cell carries the open-shells count
    (#858): a row with live shells on this host reads `»N` beside
    its status word, composed behind the mounts-issue marker the
    same way — each marker its own color, the word behind them
    its own class's color. The count is client-side state the
    listing lands on the row; a row without it prints nothing."""
    from msks.client.tui.rows import (
        SHELL_MARKER_COLOR,
        row_content,
        shell_marker,
        status_with_issues,
    )

    shelled = {**row(status="running"), "shells": 2}
    assert shell_marker(shelled) == "»2"
    assert shell_marker(row()) is None
    assert shell_marker({**row(), "shells": 0}) is None
    assert status_with_issues(shelled) == "»2 running"
    # Behind the mounts markers, ahead of the word — the ✗1
    # precedent, composed.
    both = {**mounted_row(), "shells": 2}
    assert status_with_issues(both) == "✗1 ↻1 »2 stopped"
    spanned = row_content(shelled)
    assert "»2 running" in spanned.plain
    spans = {
        spanned.plain[span.start : span.end]: span.style
        for span in spanned.spans
    }
    assert spans["»2"] == SHELL_MARKER_COLOR
    assert spans[" running"] == "$success"
    both_spanned = row_content(both)
    both_spans = {
        both_spanned.plain[span.start : span.end]: span.style
        for span in both_spanned.spans
    }
    assert both_spans["✗1"] == rows_mod.ISSUE_MARKER_COLOR
    # The composed cell clips at the STATUS column's width, and the
    # clip eats the trailing markers (their colors must not ride
    # the characters the clip rearranged): the word's span carries
    # the clipped cell whole, muted for a stopped row.
    assert "✗1 ↻…opped" in both_spanned.plain
    assert "»2" not in both_spans
    assert both_spans[" ↻…opped"] == rows_mod.muted_style({})


def test_the_list_row_marks_pending_changes() -> None:
    """The listing's status cell carries the pending count
    (#898): a row with changes the next start applies reads
    `↻N` beside its status word — one count per waiting change,
    a mounts edit and a sizes edit — composed between the
    mounts-issue marker and the open-shells count, each marker
    its own color (the pending count muted: information, not a
    warning) and the word behind them its own class's color. A
    caught-up row prints nothing, and a remote proxy row never
    counts (#909): its waiting is standing configuration, the
    proxies page's own status word."""
    from msks.client.tui.rows import (
        pending_marker,
        row_content,
        status_with_issues,
    )

    resized = {**row(), "sizes_pending": True}
    assert pending_marker(resized) == "↻1"
    assert pending_marker(row()) is None
    assert status_with_issues(resized) == "↻1 stopped"
    # The dropped proxy half reads as no change at all (#909):
    # remote rows waiting cannot move the count.
    waiting_proxy = {**row(), "proxies_pending": 2}
    assert pending_marker(waiting_proxy) is None
    # Both halves wait: the count reads two, the flags compose.
    both_halves = {**mounted_row(), "sizes_pending": True}
    assert status_with_issues(both_halves) == "✗1 ↻2 stopped"
    spanned = row_content(resized)  # one marker: the cell fits whole
    spans = {
        spanned.plain[span.start : span.end]: span.style
        for span in spanned.spans
    }
    assert spans["↻1"] == rows_mod.muted_style({})
    assert spans[" stopped"] == rows_mod.muted_style({})
    # Every marker composed, the word behind them (a clip would
    # eat the tail markers the same way the ✗1/»2 pair clips).
    all_three = {
        **mounted_row(),
        "sizes_pending": True,
        "shells": 3,
    }
    assert status_with_issues(all_three) == "✗1 ↻2 »3 stopped"
    # The strip carries the same cue beside its costs (#898), the
    # pair labeled the way the mounts count is.
    strip = detail_mod.detail_strip(resized, None)
    assert "next ↻1" in strip.plain


def test_the_detail_strip_lines() -> None:
    """The strip's two lines (#849), pinned without the UI: the
    identity on the first — the name bare (the strip's answer to
    which row it describes), the id, the image — the posture and
    costs on the second — cpu, memory, the egress mode, the
    mounts marker, and the storage figure; memory in the strip's
    own binary unit, the honest dash before the first capacity
    report lands, the labels in the muted accent with the marker
    in the warning color the status cell already carries, and
    every field clipped to a budget that holds the line inside
    an 80-column terminal. The paint itself tolerates a screen
    the compose has not built (or teardown has emptied) —
    teardown noise, not a crash."""
    MainScreen().paint_detail()  # no strip yet: decides nothing
    dash = detail_mod.detail_strip(row(), None)
    first, second = dash.plain.split("\n")
    assert first == (
        f" alpha · id {WS}"
        f" · image {rows_mod.clip('a' * 64, detail_mod.META_IMAGE_W)}"
    )
    assert second == " cpu 2 · mem 8G · egress interactive · storage -"
    muted = rows_mod.muted_style({})
    dash_spans = {
        dash.plain[span.start : span.end]: span.style for span in dash.spans
    }
    assert dash_spans["id"] == muted
    assert dash_spans["image"] == muted
    assert dash_spans["egress"] == muted
    assert dash_spans["cpu"] == muted
    assert dash_spans[" · "] == muted
    # The marker rides the warning color beside its muted label,
    # the storage figure the report's root-plus-home sum as
    # human_bytes renders it.
    marked = detail_mod.detail_strip(mounted_row(), 3328599654)
    assert "mounts ✗1" in marked.plain
    assert "storage 3.1G" in marked.plain
    marked_spans = {
        marked.plain[span.start : span.end]: span.style
        for span in marked.spans
    }
    assert marked_spans["✗1"] == rows_mod.ISSUE_MARKER_COLOR
    assert marked_spans["mounts"] == muted
    # The open-shells count composes with the strip (#858): the
    # same »N marker the status cell carries, behind the mounts
    # marker, ahead of the storage figure.
    shelled = detail_mod.detail_strip({**mounted_row(), "shells": 2}, None)
    assert "shells »2" in shelled.plain
    # Both lines hold the 80-column frame's span whatever the
    # fields carry — a name as wide as the column's budget
    # included.
    long = detail_mod.detail_strip(
        {
            **row(),
            "name": "a-workspace-name-as-wide-as-the-column",
            "id": "very-long-workspace-id",
            "image_hash": "b" * 64,
            "egress_mode": "interactive",
        },
        40 * 1024**3,
    )
    left, right = long.plain.split("\n")
    assert cell_len(left) <= 78
    assert cell_len(right) <= 78


def test_the_mounts_editor_boundary_branches() -> None:
    """The editor's boundary arithmetic, pinned without the UI:
    an empty list holds no focus, and a focus past the list's end
    (the list shrank under it) clamps to the last row. The form's
    own parse path (the CLI parser over the composed fields) is
    pinned by the composed editor's tests — an un-composed form
    cannot paint the note its refusals name."""
    from msks.client.tui.mounts import clamp_index

    assert clamp_index(0, 0) is None
    assert clamp_index(9, 2) == 1


def test_the_mounts_line_names_each_state() -> None:
    """The page's mounts line (#752, #756): every mount's spec,
    the skipped one named with its kind, and — while the
    configured set and the last start's attached set disagree —
    the next-start note, all on the status lines' one grammar,
    the label muted in its column and a `·` between the value's
    parts. The two sets agreeing holds the note back."""
    from msks.client.tui.mounts import mounts_line

    line = mounts_line(mounted_row())
    plain = line.plain
    assert "/srv/proj:/mnt/proj:rw" in plain
    assert "/srv/gone:/mnt/gone:rw · skipped" in plain
    assert "· applies at next start" in plain
    assert plain.startswith(" mounts  ")
    (span,) = line.spans
    assert plain[span.start : span.end] == "mounts  "
    assert span.style == rows_mod.muted_style({})
    assert mounts_line(row()).plain == ""
    settled = {**mounted_row(), "mounts_pending": False}
    settled_plain = mounts_line(settled).plain
    assert "/srv/proj:/mnt/proj:rw" in settled_plain
    assert "applies at next start" not in settled_plain


async def test_the_fake_derives_mounts_pending_like_the_daemon() -> None:
    """The fake's mounts scripting (#759): the reply's flag comes
    from the configured set against the attached set — the same
    derivation ``workspace_dict`` serves — never from a
    list-inequality check against the row's previous list. A
    reorder-only save keeps the flag, a save that drops a mount
    sets it, and a re-add that returns the attached shape clears
    it."""
    mounts = [
        {"host": "/srv/proj", "guest": "/mnt/proj", "mode": "rw"},
        {"host": "/srv/refs", "guest": "/srv/refs", "mode": "ro"},
    ]
    data = FakeData([{**row(), "mounts": [dict(m) for m in mounts]}])
    # A never-started row has nothing attached: any configured
    # set is pending, and the mountless save is not.
    emptied = await data.set_mounts(WS, [])
    assert emptied["mounts_pending"] is False
    filled = await data.set_mounts(WS, mounts)
    assert filled["mounts_pending"] is True
    # A start attaches the configured set (no issues scripted),
    # and the saves read the pair: the reorder keeps the flag,
    # the remove splits it, the re-add returns it.
    await data.start(WS)
    assert data.rows[0]["mounts_pending"] is False
    reordered = await data.set_mounts(WS, [mounts[1], mounts[0]])
    assert reordered["mounts_pending"] is False
    trimmed = await data.set_mounts(WS, [mounts[0]])
    assert trimmed["mounts_pending"] is True
    readded = await data.set_mounts(WS, mounts)
    assert readded["mounts_pending"] is False


async def test_the_fake_derives_sizes_pending_like_the_daemon() -> None:
    """The fake's sizes scripting (#898): the reply's flag comes
    from the row's sizes against the sizes its last start
    booted — the same derivation ``workspace_dict`` serves. A
    never-started row stands pending, a start reconciles the
    pair, a resize while stopped splits it, and the next start
    takes it back."""
    data = FakeData([row()])
    assert data.rows[0].get("sizes_pending") is None  # unserved yet
    await data.start(WS)
    assert data.rows[0]["sizes_pending"] is False
    resized = await data.resize(WS, {"cpus": 4})
    assert resized["sizes_pending"] is True
    assert resized["changes"] == ["cpus set to 4"]
    await data.start(WS)
    assert data.rows[0]["sizes_pending"] is False
    # The home volume moves at once: a home-only resize is no
    # boot's business, and the flag keeps its place.
    await data.resize(WS, {"home_mib": 40960})
    assert data.rows[0]["sizes_pending"] is False


async def test_the_fake_never_serves_a_proxy_pending_half() -> None:
    """The fake's proxy scripting against the dropped proxy half
    (#909): a workspace row carries no ``proxies_pending`` field
    anywhere in its lifecycle — the remote rows a stop leaves
    unserved never read as a pending change."""
    data = FakeData([row()])
    assert data.rows[0].get("proxies_pending") is None  # unserved yet
    await data.create_proxy(
        WS,
        {"direction": "remote", "listen_port": 9200, "target_port": 9200},
    )
    # The sharpest case (#909): a stopped row holding a remote
    # proxy, the state that used to read as one pending change.
    assert data.rows[0].get("proxies_pending") is None
    await data.start(WS)
    assert data.rows[0].get("proxies_pending") is None
    await data.stop(WS)
    assert data.rows[0].get("proxies_pending") is None
    await data.remove_proxy(WS, 1)
    assert data.rows[0].get("proxies_pending") is None


async def test_the_fakes_start_snapshot_skips_issued_mounts() -> None:
    """The fake's start (#759) writes the attached set the
    daemon's launch writes — the configured set minus the mounts
    the row's issues name — so a skipped mount keeps its row
    pending past the start, and dropping the skipped mount from
    the config settles it."""
    data = FakeData([mounted_row()])
    await data.start(WS)
    assert data.attached_mounts[WS] == [
        {"host": "/srv/proj", "guest": "/mnt/proj", "mode": "rw"}
    ]
    assert data.rows[0]["mounts_pending"] is True
    settled = await data.set_mounts(
        WS, [{"host": "/srv/proj", "guest": "/mnt/proj", "mode": "rw"}]
    )
    assert settled["mounts_pending"] is False


def mounts_text(app) -> str:
    """The page's mounts line; empty while the page mounts."""
    try:
        return str(app.screen.query_one("#mounts", Static).content)
    except Exception:
        return ""


def fill_mount_form(form, host: str, guest: str, mode: str = "rw") -> None:
    """Seed the mount form's fields (#886) — the values a hand
    would type, the mode picked as the select's value."""
    form.query_one("#field-host", Input).value = host
    form.query_one("#field-guest", Input).value = guest
    form.query_one("#field-mode", Select).value = mode


class GatedMounts(FakeData):
    """set_mounts with a manual gate on the first exchange alone:
    it stalls until the test releases it, later exchanges run at
    once — the in-flight window the serialization tests pin."""

    def __init__(self, rows, gate):
        super().__init__(rows)
        self.gate = gate
        self.first = True

    async def set_mounts(self, workspace_id, mounts):
        self.calls.append(("set-mounts", workspace_id, list(mounts)))
        if self.first:
            self.first = False
            await self.gate.wait()
        return await super().set_mounts(workspace_id, mounts)


def mount_form_ready(app) -> bool:
    """The editor's form stands with its fields composed — the
    wait every form test shares (the screen instance exists the
    moment it is pushed; its widgets a tick later)."""
    from msks.client.tui.mounts import MountFormScreen

    return isinstance(app.screen, MountFormScreen) and bool(
        app.screen.query("#field-host")
    )


def submit_mount_form(form) -> None:
    """Press the form's Add (or Save) button — the submit path
    every editor test shares."""
    form.query_one("#do-add", Button).press()


async def test_the_mounts_key_opens_the_mounts_editor(
    monkeypatch,
) -> None:
    """#880: ``m`` on the workspace page opens the mounts editor —
    the action row's own destination, one of the page's quick
    keys; the page's own bindings list the key, so the footer
    and the ``?`` overlay carry it."""
    from msks.client.tui.mounts import MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    app, _ = make_app(FakeData([mounted_row()]))
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await press_until(
            pilot, "m", lambda: isinstance(app.screen, MountsScreen)
        )
        # The editor's close returns to the page.
        await pilot.press("escape")
        await wait_for(lambda: not isinstance(app.screen, MountsScreen))

    bindings = {
        binding.key: binding.description
        for binding in screen_bindings(WorkspaceScreen)
    }
    assert bindings["m"] == "Mnts"


async def test_the_quick_keys_open_their_rows_destinations(
    monkeypatch,
) -> None:
    """#880: every action row has a quick key — ``h`` the shell
    (the same window the use row opens), ``t`` the edit dialog,
    ``c`` the clone prompt — each the row's own destination, so
    the row and the key read one vocabulary."""
    scripted_link(monkeypatch, [rules_frame()])
    spawned: list[list[str]] = []

    async def record(argv):
        spawned.append(argv)

        async def closed():
            return 0

        return SimpleNamespace(wait=closed)

    monkeypatch.setattr(follow_mod, "spawn_window", record)
    app, _ = make_app(FakeData([row(status="running")]))
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        # t: the edit dialog, the Edit row's destination.
        await press_until(
            pilot, "t", lambda: isinstance(app.screen, EditScreen)
        )
        await pilot.press("escape")
        await wait_for(lambda: not isinstance(app.screen, EditScreen))
        # c: the clone prompt, the Clone row's destination.
        await press_until(
            pilot, "c", lambda: isinstance(app.screen, CloneNameScreen)
        )
        await pilot.press("escape")
        await wait_for(lambda: not isinstance(app.screen, CloneNameScreen))
        # h: the shell window, the use row's destination.
        await press_until(pilot, "h", lambda: len(spawned) == 1)
        await wait_for(lambda: "opened a shell window" in consent_text(app))
        assert on_page(app)  # the tree kept running


def test_the_footer_carries_every_quick_key_within_eighty(
    monkeypatch,
) -> None:
    """#880: the footer's own budget — every visible binding's
    key, description, and two-space gap sums inside one
    80-column line, with the footer's side padding spare. The
    descriptions abbreviate in the #581 style (``Go``, ``Egr``,
    ``Mnts``, ``Prx``), and Enter keeps its
    hint (#470 S4: the one key every screen answers)."""
    visible = [
        binding for binding in screen_bindings(WorkspaceScreen) if binding.show
    ]
    assert {binding.key: binding.description for binding in visible} == {
        "enter": "Go",
        "e": "Egr",
        "h": "Shell",
        "m": "Mnts",
        "p": "Prx",
        "t": "Edit",
        "c": "Clone",
        "s": "Start",
        "S": "Stop",
        "q": "Back",
    }
    width = sum(
        # The footer paints enter as the one-cell ``⏎`` glyph
        # (the app's key formatter), not the five-letter word.
        len("⏎" if binding.key == "enter" else binding.key)
        + 1
        + len(binding.description)
        for binding in visible
    )
    width += 2 * (len(visible) - 1)  # the gaps between entries
    assert width <= 78  # 80 minus the footer's side padding


def test_the_mounts_form_note_fits_the_forms_text_width() -> None:
    """The mounts form's standing note renders whole (#894): the
    shared form box is 64 columns, its border and padding leave
    58 for text, and the note's nowrap-with-ellipsis clips
    anything longer. Both verbs' every line stays inside."""
    from msks.client.tui.mounts import form_note

    for verb in ("add", "edit"):
        for line in form_note(verb).splitlines():
            assert len(line) <= 58


async def test_the_mounts_editor_adds_edits_and_removes(
    monkeypatch,
) -> None:
    """The editor (#620, part #624): the action row pushes the
    list editor; add fills the form's fields (#886) — the proxy
    add form's shape — the save posts the whole list and repaints
    the rows' derived state, remove drops the focused row, and
    the page's mounts line follows the reply."""
    from msks.client.tui.mounts import MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([mounted_row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        assert "proj:/mnt/proj:rw" in mounts_text(app)
        # Down three lands on the mounts action (use, egress,
        # edit, mounts).
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        rows = app.screen.query_one("#mount-rows")
        assert "healthy" in str(rows.children[0].query_one(Static).content)
        assert "skipped" in str(rows.children[1].query_one(Static).content)
        # Add one: the form's fields compose the CLI's grammar.
        await pilot.press("a")
        await wait_for(lambda: mount_form_ready(app))
        form = app.screen
        assert (
            str(form.query_one("#field-workspace", Static).content) == "alpha"
        )
        fill_mount_form(form, "/srv/refs", "/srv/refs", "ro")
        submit_mount_form(form)
        await wait_for(
            lambda: (
                (
                    "set-mounts",
                    WS,
                    [
                        {
                            "host": "/srv/proj",
                            "guest": "/mnt/proj",
                            "mode": "rw",
                        },
                        {
                            "host": "/srv/gone",
                            "guest": "/mnt/gone",
                            "mode": "rw",
                        },
                        {
                            "host": "/srv/refs",
                            "guest": "/srv/refs",
                            "mode": "ro",
                        },
                    ],
                )
                in data.calls
            )
        )
        await wait_for(
            lambda: (
                "saved — applies at the next start"
                in str(app.screen.query_one("#mount-note", Static).content)
            )
        )
        # Remove the skipped one: focus the second row, remove.
        await pilot.press("down")
        await pilot.press("D")
        await wait_for(
            lambda: (
                (
                    "set-mounts",
                    WS,
                    [
                        {
                            "host": "/srv/proj",
                            "guest": "/mnt/proj",
                            "mode": "rw",
                        },
                        {
                            "host": "/srv/refs",
                            "guest": "/srv/refs",
                            "mode": "ro",
                        },
                    ],
                )
                in data.calls
            )
        )
        # Close: the page's line carries the reply's row.
        await press_until(pilot, "escape", lambda: on_page(app))
        assert "/srv/refs:/srv/refs:ro" in mounts_text(app)
        assert "gone" not in mounts_text(app)


async def test_the_mounts_editor_names_a_refusal(monkeypatch) -> None:
    """A refused save keeps the editor's row and names the
    daemon's reason on the note line — the local list never
    stands in for a refused set."""
    from msks.client.tui.mounts import MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([mounted_row()])
    data.mounts_refusal = (
        "msks: 400: host path '/srv/x' is outside the allowed host-share roots"
    )
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        await pilot.press("a")
        await wait_for(lambda: mount_form_ready(app))
        fill_mount_form(app.screen, "/srv/x", "/mnt/x")
        submit_mount_form(app.screen)
        await wait_for(
            lambda: (
                "outside the allowed"
                in str(app.screen.query_one("#mount-note", Static).content)
            )
        )
        # The refusal rolls the working list back: the refused
        # mount rides no later save — remove posts the original
        # set — and the page's line never shows it.
        await wait_for(
            lambda: len(app.screen.query_one("#mount-rows").children) == 2
        )
        await pilot.press("D")
        calls = [c for c in data.calls if c[0] == "set-mounts"]
        # The later save carries the original set minus the row
        # remove dropped — the refused mount rides nothing.
        posted = calls[-1][2]
        assert len(posted) == 1
        assert posted[0]["host"] in ("/srv/proj", "/srv/gone")
        await press_until(pilot, "escape", lambda: on_page(app))
        assert "/srv/x:" not in mounts_text(app)


async def test_a_mounts_dialog_cancel_decides_nothing(monkeypatch) -> None:
    """Escape in the form decides nothing: the editor keeps its
    list and posts nothing."""
    from msks.client.tui.mounts import MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([mounted_row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        calls_before = list(data.calls)
        await pilot.press("a")
        await wait_for(lambda: mount_form_ready(app))
        await pilot.press("escape")
        await pilot.pause()
        assert data.calls == calls_before  # no exchange ran
        assert isinstance(app.screen, MountsScreen)


async def test_the_mounts_editor_edits_in_place(monkeypatch) -> None:
    """The edit path (#620, part #624): Enter on a row opens the
    form seeded with the row's mount, and the filled fields
    replace that mount — the post carries the edited list."""
    from msks.client.tui.mounts import MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([mounted_row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        await pilot.press("enter")  # edit the focused row (proj)
        await wait_for(lambda: mount_form_ready(app))
        form = app.screen
        assert form.query_one("#field-host", Input).value == "/srv/proj"
        assert form.query_one("#field-guest", Input).value == "/mnt/proj"
        assert form.query_one("#field-mode", Select).value == "rw"
        fill_mount_form(form, "/srv/proj", "/data", "ro")
        submit_mount_form(form)
        await wait_for(
            lambda: (
                (
                    "set-mounts",
                    WS,
                    [
                        {"host": "/srv/proj", "guest": "/data", "mode": "ro"},
                        {
                            "host": "/srv/gone",
                            "guest": "/mnt/gone",
                            "mode": "rw",
                        },
                    ],
                )
                in data.calls
            )
        )


async def test_the_mounts_editor_edit_cancel_and_refusal(
    monkeypatch,
) -> None:
    """The edit form's cancel decides nothing, and a host path
    the local shape rules refuse names itself on the form's note
    without a post."""
    from msks.client.tui.mounts import MountFormScreen, MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([mounted_row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        calls_before = list(data.calls)
        # Cancel: the form's escape decides nothing.
        await pilot.press("enter")
        await wait_for(lambda: mount_form_ready(app))
        await pilot.press("escape")
        await pilot.pause()
        assert data.calls == calls_before
        # A refused host path in the edit path keeps the form
        # standing with the rule on its note.
        await pilot.press("enter")
        await wait_for(lambda: mount_form_ready(app))
        form = app.screen
        fill_mount_form(form, "bad", "/mnt/b")
        submit_mount_form(form)
        await pilot.pause()
        assert data.calls == calls_before
        assert isinstance(app.screen, MountFormScreen)  # still standing
        assert "takes a host path" in str(
            form.query_one("#form-note", Static).content
        )


async def test_the_mounts_editor_refuses_a_bad_spec_locally(
    monkeypatch,
) -> None:
    """Fields the CLI's shape rules refuse name themselves on the
    form's note and post nothing — the daemon owns only the gate
    and rule checks."""
    from msks.client.tui.mounts import MountFormScreen, MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([mounted_row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        calls_before = list(data.calls)
        await pilot.press("a")
        await wait_for(lambda: mount_form_ready(app))
        form = app.screen
        fill_mount_form(form, "not-a-spec", "/mnt/x")
        submit_mount_form(form)
        await pilot.pause()
        assert data.calls == calls_before
        assert isinstance(app.screen, MountFormScreen)  # still standing
        assert "takes a host path" in str(
            form.query_one("#form-note", Static).content
        )
        # A guest path that is not absolute names itself too.
        fill_mount_form(form, "/srv/x", "relative")
        submit_mount_form(form)
        await pilot.pause()
        assert data.calls == calls_before
        assert "must be absolute" in str(
            form.query_one("#form-note", Static).content
        )


async def test_the_mount_form_names_its_required_fields(
    monkeypatch,
) -> None:
    """A blank host or guest keeps the form standing with the
    rule on its note (#886) — the proxy add form's own note shape
    — and the Cancel button decides nothing."""
    from msks.client.tui.mounts import MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([mounted_row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        calls_before = list(data.calls)
        await pilot.press("a")
        await wait_for(lambda: mount_form_ready(app))
        form = app.screen
        fill_mount_form(form, "", "/mnt/x")
        submit_mount_form(form)
        await pilot.pause()
        assert "host path is the form's one required field" in str(
            form.query_one("#form-note", Static).content
        )
        fill_mount_form(form, "/srv/x", "")
        submit_mount_form(form)
        await pilot.pause()
        assert "guest path is the form's one required field" in str(
            form.query_one("#form-note", Static).content
        )
        assert data.calls == calls_before
        form.query_one("#do-cancel", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, MountsScreen)
        assert data.calls == calls_before


async def test_the_mount_form_walks_and_submits_by_key(
    monkeypatch,
) -> None:
    """The form's arrows walk its controls in reading order — the
    tree's spatial rule — and the whole add lands by key alone:
    Enter walks the two inputs, Down crosses the mode select to
    the Add button, Enter presses it."""
    from msks.client.tui.mounts import MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([mounted_row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        await pilot.press("a")
        await wait_for(lambda: mount_form_ready(app))
        form = app.screen
        await pilot.press("down")
        await pilot.pause()
        assert app.focused is form.query_one("#field-guest", Input)
        await pilot.press("down")
        await pilot.pause()
        assert app.focused is form.query_one("#field-mode", Select)
        await pilot.press("down")
        await pilot.pause()
        assert app.focused is form.query_one("#do-add", Button)
        await pilot.press("up", "up", "up")
        await pilot.pause()
        assert app.focused is form.query_one("#field-host", Input)
        # The whole add by key: the fields typed, the walk to the
        # Add button, Enter pressed.
        await pilot.press(*"/srv/keys")
        await pilot.press("enter")  # host -> guest
        await pilot.press(*"/mnt/keys")
        await pilot.press("enter")  # guest -> mode
        await pilot.press("down")  # mode -> Add
        await pilot.press("enter")  # Add pressed
        await wait_for(
            lambda: (
                (
                    "set-mounts",
                    WS,
                    [
                        *[
                            {"host": h, "guest": g, "mode": "rw"}
                            for h, g in (
                                ("/srv/proj", "/mnt/proj"),
                                ("/srv/gone", "/mnt/gone"),
                            )
                        ],
                        {
                            "host": "/srv/keys",
                            "guest": "/mnt/keys",
                            "mode": "rw",
                        },
                    ],
                )
                in data.calls
            )
        )


async def test_a_markup_carrying_host_refusal_crashes_nothing(
    monkeypatch,
) -> None:
    """The parser's refusal embeds the raw host path; one
    carrying a closing markup tag lands on the note escaped —
    the form stands, the TUI with it."""
    from msks.client.tui.mounts import MountFormScreen, MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([mounted_row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        await pilot.press("a")
        await wait_for(lambda: mount_form_ready(app))
        form = app.screen
        fill_mount_form(form, "x[/y]", "/mnt/x")
        submit_mount_form(form)
        await pilot.pause()
        assert isinstance(app.screen, MountFormScreen)  # still standing
        note = str(form.query_one("#form-note", Static).content)
        assert "takes a host path" in note and r"x\[/y]" in note


async def test_the_mounts_editor_serializes_rapid_changes(
    monkeypatch,
) -> None:
    """Two changes inside one exchange's flight window (#886):
    the second waits the first out — the late-landing first
    reply cannot roll the second change back out of the working
    list, and the daemon ends holding both."""
    import asyncio

    from msks.client.tui.mounts import MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    gate = asyncio.Event()
    data = GatedMounts([mounted_row()], gate)
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        editor = app.screen
        # The first add's exchange stalls on the gate: the call is
        # in, the reply is in the air.
        await pilot.press("a")
        await wait_for(lambda: mount_form_ready(app))
        fill_mount_form(app.screen, "/srv/x", "/mnt/x")
        submit_mount_form(app.screen)
        await wait_for(
            lambda: [call[0] for call in data.calls] == ["set-mounts"]
        )
        # The second add arrives while the first is in the air —
        # the press rides the pump the parked exchange no longer
        # holds (the form's dismiss task once landed on the DOM's
        # prune hook, and a gated reply parked the pump with it).
        await pilot.press("a")
        await wait_for(lambda: mount_form_ready(app))
        fill_mount_form(app.screen, "/srv/y", "/mnt/y")
        submit_mount_form(app.screen)
        # The second exchange parks at the editor's turnstile —
        # no condition to wait for (its call lands only after the
        # gate opens), so a brief settle, then the release.
        await asyncio.sleep(0.2)
        # Release the stalled first exchange: its reply lands, the
        # waiting second exchange takes its turn and the daemon
        # ends holding both adds.
        gate.set()
        # Four calls name both exchanges complete (the wrapper's
        # and the fake's append apiece): the first reply landed,
        # the waiting second exchange took its turn.
        await wait_for(lambda: len(data.calls) == 4)
        posted = data.calls[-1][2]
        assert {m["host"] for m in posted} == {
            "/srv/proj",
            "/srv/gone",
            "/srv/x",
            "/srv/y",
        }
        await wait_for(
            lambda: len(editor.query_one("#mount-rows").children) == 4
        )
        await wait_for(
            lambda: (
                "saved" in str(editor.query_one("#mount-note", Static).content)
            ),
            timeout=10,
        )


async def test_a_remove_beside_an_in_flight_add_lands(
    monkeypatch,
) -> None:
    """A ``D`` pressed while an add's reply is in the air (#888
    review): the remove waits the add out, then re-resolves its
    row by the (host, guest) pair — the add's reply re-created
    every mount dict — so the posted set keeps the add and drops
    the pressed row."""
    import asyncio

    from msks.client.tui.mounts import MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    gate = asyncio.Event()
    data = GatedMounts([mounted_row()], gate)
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        editor = app.screen
        # The add's exchange stalls on the gate (focus on row 0,
        # the healthy /srv/proj mount).
        await pilot.press("a")
        await wait_for(lambda: mount_form_ready(app))
        fill_mount_form(app.screen, "/srv/x", "/mnt/x")
        submit_mount_form(app.screen)
        await wait_for(
            lambda: [call[0] for call in data.calls] == ["set-mounts"]
        )
        # The remove arrives while the add is in the air.
        await pilot.press("D")
        await asyncio.sleep(0.2)
        gate.set()
        await wait_for(lambda: len(data.calls) == 4)
        posted = data.calls[-1][2]
        assert {m["host"] for m in posted} == {"/srv/gone", "/srv/x"}
        await wait_for(
            lambda: len(editor.query_one("#mount-rows").children) == 2
        )


async def test_the_mounts_editor_empty_list_names_the_add_key(
    monkeypatch,
) -> None:
    """The mountless workspace's editor carries the proxies
    page's own empty frame (#886): the count's status line, the
    columns standing down, the empty state that names the add
    key — and remove on it decides nothing."""
    from msks.client.tui.mounts import MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        editor = app.screen
        status = str(editor.query_one("#mount-status", Static).content)
        assert "0 mounts" in status and "alpha" in status
        assert "next start" in status
        assert editor.query_one("#mount-columns", Static).display is False
        empty = editor.query_one("#mount-empty", Static)
        assert empty.display is True
        assert "No mounts" in str(empty.content)
        assert "a adds one" in str(empty.content)
        calls_before = list(data.calls)
        await pilot.press("D")  # nothing to remove
        await pilot.press("enter")  # nothing to edit (the empty
        # list holds the key)
        await pilot.press("e")  # the visible key: no row, no form
        await pilot.pause()
        assert data.calls == calls_before
        assert isinstance(app.screen, MountsScreen)
        # The swap-window branches: a removed list reads None,
        # and the rebuild's guard decides quietly — the standing
        # editor's own paint-heal rule carries the rest.
        await editor.query_one("#mount-rows").remove()
        assert editor.rows_widget() is None
        await editor.rebuild_rows()
        assert editor.rows_widget() is None
        # A remove whose pair left the list decides quietly —
        # no post, no crash.
        await editor.removed({"host": "/gone/already", "guest": "/x"})
        assert data.calls == calls_before


async def test_the_mounts_editor_close_hands_back_the_row(monkeypatch) -> None:
    """A save followed by the close hands the page the reply's
    row — the line behind follows the editor's last exchange."""
    from msks.client.tui.mounts import MountsScreen

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([mounted_row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        await pilot.press("D")  # remove the focused healthy mount
        await wait_for(lambda: len(data.calls) >= 1)
        await press_until(pilot, "escape", lambda: on_page(app))
        assert "gone:/mnt/gone:rw · skipped" in mounts_text(app)
        assert "proj" not in mounts_text(app)


async def test_the_mounts_editor_names_its_keys(monkeypatch) -> None:
    """The editor's footer (#631): the page carries one, and its
    binding set — add, remove, close — stays visible, so the
    keys that edit the list are discoverable instead of
    hidden."""
    from msks.client.tui.mounts import MountsScreen
    from textual.widgets import Footer

    scripted_link(monkeypatch, [rules_frame()])
    data = FakeData([mounted_row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await open_page(pilot, app)
        await wait_for(lambda: action_children(app) == 8)
        await pilot.press("down", "down", "down")
        await press_until(
            pilot, "enter", lambda: isinstance(app.screen, MountsScreen)
        )
        footer = app.screen.query_one(Footer)
        # The footer's keys come from the screen's bindings: the
        # four visible ones name the editor's actions — add,
        # edit, remove, close.
        shown = {
            binding.key for binding in app.screen.BINDINGS if binding.show
        }
        assert shown == {"a", "e", "D", "q"}
        assert footer in app.screen.children


async def test_the_mounts_editor_deletes_through_the_real_api(
    tmp_path, monkeypatch
) -> None:
    """The editor against the daemon's own surface (#631): the
    real TuiData over the real API app — the remove posts the
    whole list through the actual mounts route and the daemon
    holds the emptied row once the editor closes."""
    from msks.app import build_app
    from msks.client.tui.data import TuiData
    from msks.client.tui.mounts import MountsScreen
    from msks.server.api import build_api
    from msks.settings import (
        MountSettings,
        NetSettings,
        ServerSettings,
        Settings,
        VmmSettings,
    )
    from test_api import TOKEN, StubMicrovm

    share = tmp_path / "projects"
    share.mkdir()
    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "api.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    settings.mounts = MountSettings(host_roots=(str(tmp_path),))
    api_app = build_app(settings)
    api_app.state.microvm = StubMicrovm()
    api = build_api(api_app)
    transport = httpx.ASGITransport(app=api)
    async with api.router.lifespan_context(api):
        async with httpx.AsyncClient(
            transport=transport, base_url="https://test"
        ) as http:
            created = await http.post(
                "/api/v1/workspaces",
                json={
                    "id": "ws-631",
                    "kernel": "/k",
                    "rootfs": "/r",
                    "mounts": [{"host": str(share), "guest": "/mnt/p"}],
                },
                headers={"Authorization": f"Bearer {TOKEN}"},
            )
            assert created.status_code == 201
        monkeypatch.setenv("MSKSC_URL", "https://test")
        monkeypatch.setenv("MSKSC_TOKEN", TOKEN)
        scripted_link(monkeypatch, [rules_frame()])
        tui, _ = make_app(TuiData(transport=transport))
        async with tui.run_test() as pilot:
            await open_page(pilot, tui)
            await wait_for(lambda: action_children(tui) == 8)
            await pilot.press("down", "down", "down")
            await press_until(
                pilot, "enter", lambda: isinstance(tui.screen, MountsScreen)
            )
            await pilot.press("D")
            # The removal leaves nothing pending — the workspace
            # never started, so the mountless reply agrees with
            # the empty attached set: the note names the save
            # alone (#756).
            await wait_for(
                lambda: (
                    str(tui.screen.query_one("#mount-note", Static).content)
                    == "saved"
                )
            )
            await press_until(pilot, "escape", lambda: on_page(tui))
            assert str(share) not in mounts_text(tui)
        fresh = await TuiData(transport=transport).workspaces()
        assert fresh[0]["mounts"] == []


async def test_the_picker_rows_align_as_columns(monkeypatch) -> None:
    """Both groups lay their values in columns: rows of differing
    ref lengths put the next column at the same offset, and a
    resize re-lays the columns (the description column absorbs
    the width the terminal gives or takes)."""
    scripted_manifest(monkeypatch)
    data = FakeData([])
    data.images_rows = [
        {
            "name": "debian",
            "version": "13.6",
            "hash": "a" * 64,
            "default": True,
            "imported": "2026-10-27T12:26:00",
        },
        {
            "name": "nixos",
            "version": "26.05",
            "hash": "b" * 64,
            "imported": "2026-10-27T12:26:00",
        },
    ]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        options = app.screen.query_one(OptionList)
        labels = [str(o.prompt) for o in options.options]

        def column_at(label: str, marker: str) -> int:
            return label.index(marker)

        # The catalog rows: the date column shares its offset
        # across rows whose refs differ (the published group's
        # ``[imported]`` marker is not a date cell).
        cat = [label for label in labels if "2026-10-27" in label]
        assert cat, labels
        offsets = {column_at(label, "2026-10-27") for label in cat}
        assert len(offsets) == 1

        # The published rows: the size column shares its offset
        # across rows whose refs differ in length.
        pub = [label for label in labels if "(266" in label or "(621" in label]
        assert len(pub) == 2
        assert column_at(pub[0], "(") == column_at(pub[1], "(")

        # The hash-prefix column: the catalog row and the
        # published row that match carry the same prefix in both
        # groups (the join the markers compare).
        prefix = "a" * 12
        assert any(
            label.startswith("debian:13.6") and prefix in label
            for label in cat
        )
        assert any(prefix in label for label in pub)
        before = pub[0]

        # A narrower terminal re-lays the columns: the identity
        # columns hold, the description column contracts.
        await pilot.resize_terminal(58, 24)
        await pilot.pause()
        labels_after = [str(o.prompt) for o in options.options]
        after = next(label for label in labels_after if "(266" in label)
        assert len(after) < len(before)
        assert "(266" in after  # the identity columns never truncate


async def test_enter_on_an_imported_row_skips_the_import(monkeypatch) -> None:
    """Enter on a published ``[imported]`` row runs no import: the
    exact build is already in the catalog, and the daemon would
    download the archive again just to verify bytes it holds. The
    flash names the ref so the skip reads as intentional."""
    scripted_manifest(monkeypatch)
    data = FakeData([row()])
    data.images_rows = [
        {
            "name": "debian",
            "version": "13.6",
            "hash": "a" * 64,
            "default": True,
            "imported": "2026-10-27T12:26:00",
        }
    ]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        options = app.screen.query_one(OptionList)
        labels = [str(o.prompt) for o in options.options]
        assert any("[imported]" in label for label in labels)
        # Highlight the published row the marker sits on (the
        # catalog group holds the first actionable row).
        options.highlighted = labels.index(
            next(label for label in labels if "[imported]" in label)
        )
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert data.import_calls == []
        page_status = str(
            app.screen.query_one("#import-picker-status", Static).content
        )
        assert "already in the catalog" in page_status


async def test_the_catalog_rows_sort_by_ref_then_newest_import() -> None:
    """The catalog group reads in ref order, and one ref's rows
    show the newest import first; a missing stamp keeps its row
    at the bottom of its ref's block."""
    from msks.client.tui.importer import sorted_catalog

    rows = [
        {
            "name": "nixos",
            "version": "26.05",
            "hash": "b" * 64,
            "imported": "2026-10-27T12:26:00",
        },
        {
            "name": "debian",
            "version": "13.6",
            "hash": "c" * 64,
            "imported": "2026-10-20T09:00:00",
        },
        {
            "name": "debian",
            "version": "13.6",
            "hash": "d" * 64,
            # an aware stamp sorts beside the naive ones
            "imported": "2026-11-06T05:56:00+00:00",
        },
        {"name": "debian", "version": "13.6", "hash": "e" * 64},
    ]
    order = [
        f"{row['name']}:{row['hash'][:1]}" for row in sorted_catalog(rows)
    ]
    assert order == ["debian:d", "debian:c", "debian:e", "nixos:b"]


async def test_d_designates_the_highlighted_catalog_row_default(
    monkeypatch,
) -> None:
    """``d`` on a catalog row POSTs the designation keyed by the
    row's full hash and the refreshed page moves the ``[default]``
    tag to it; the row that already holds it flashes so without a
    call."""
    scripted_manifest(monkeypatch)
    data = FakeData([])
    data.images_rows = [
        {
            "name": "debian",
            "version": "13.6",
            "hash": "a" * 64,
            "default": True,
            "imported": "2026-11-06T05:13:00",
        },
        {
            "name": "fedora",
            "version": "44",
            "hash": "b" * 64,
            "imported": "2026-11-06T05:14:00",
        },
    ]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        options = app.screen.query_one(OptionList)
        # The fedora row: second catalog row, no tag yet.
        options.highlighted = next(
            i
            for i, o in enumerate(options.options)
            if str(o.prompt).startswith("fedora:44")
        )
        await pilot.pause()
        await pilot.press("d")
        await wait_for(lambda: data.default_calls == ["b" * 64])
        await wait_for(
            lambda: any(
                str(o.prompt).startswith("fedora:44")
                and "[default]" in str(o.prompt)
                for o in options.options
            )
        )
        # d on the row that already holds the designation: no call.
        await pilot.press("d")
        await pilot.pause()
        assert data.default_calls == ["b" * 64]
        page_status = str(
            app.screen.query_one("#import-picker-status", Static).content
        )
        assert "already the default" in page_status


async def test_the_data_seam_posts_the_default(monkeypatch) -> None:
    """The TUI's default exchange: the row's full hash POSTs to
    the daemon's default endpoint over the shared TLS context."""
    from msks.client.tui.data import TuiData

    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(200, json={"hash": "b" * 64})

    monkeypatch.setenv("MSKSC_URL", "https://daemon")
    monkeypatch.setenv("MSKSC_TOKEN", "tok")
    data = TuiData(transport=httpx.MockTransport(handler))
    record = await data.set_default_image("b" * 64)
    assert record["hash"] == "b" * 64
    assert posted[0].url.path == "/api/v1/images/default"
    assert json.loads(posted[0].content) == {"ref": "b" * 64}


async def test_d_off_a_catalog_row_and_a_refused_default(
    monkeypatch,
) -> None:
    """``d`` names its subject when the highlight is not a
    catalog row, and a daemon refusal lands on the failure panel
    with no designation."""
    scripted_manifest(monkeypatch)
    data = FakeData([])
    data.images_rows = [
        {
            "name": "debian",
            "version": "13.6",
            "hash": "a" * 64,
            "imported": "2026-11-06T05:13:00",
        }
    ]
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await pilot.press("i")
        await wait_for(lambda: app.screen.query(OptionList) != [])
        options = app.screen.query_one(OptionList)
        # A published row holds the highlight: d names its subject.
        options.highlighted = next(
            i
            for i, o in enumerate(options.options)
            if str(o.prompt).startswith("debian:13.6")
            and "(2" in str(o.prompt)
        )
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()
        assert data.default_calls == []
        page_status = str(
            app.screen.query_one("#import-picker-status", Static).content
        )
        assert "highlight a catalog row" in page_status

        # The catalog row holds it: an armed refusal lands on the
        # failure panel.
        data.default_refusal = "msks: 409: no"
        options.highlighted = 1
        await pilot.pause()
        await pilot.press("d")
        await wait_for(lambda: on_failure(app))
        assert data.default_calls == ["a" * 64]


async def test_a_refresh_in_flight_skips_instead_of_cancelling(
    monkeypatch,
) -> None:
    """#776's mac-lane diagnosis, over #1019: an exclusive refresh
    worker cancelled inside the swap strands the tree — the old
    list removed, the fresh one never mounted — and the recorded
    rows then skip every later refresh against a listing that
    never painted. The in-flight mark skips a second refresh
    while one runs, and the landing flight serves the armed poke
    — the skip never loses a frame."""
    import asyncio as _asyncio

    gate = _asyncio.Event()
    fetches = 0

    class GatedData(FakeData):
        async def workspaces(self) -> list[dict]:
            nonlocal fetches
            fetches += 1
            if fetches == 1:
                await gate.wait()
            return self.rows

    data = GatedData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: on_main(app))
        screen = app.screen
        # The first refresh still awaits its gate: a second
        # refresh arrives (a frame's poke, a resume) and is
        # skipped, not queued, not cancelling the first.
        while not screen.rows_loading:
            await pilot.pause()
        # The gated flight is inside its fetch before the second
        # refresh arrives — the skip answers the in-flight mark,
        # and a slow host schedules the worker after the mark
        # flips (the first macOS verify run since the #897 filter
        # fix caught the race).
        await wait_for(lambda: fetches == 1)
        screen.refresh_rows()
        assert fetches == 1  # the gated flight alone
        assert screen.rows_pending  # the skip armed the landing flight
        gate.set()
        await wait_for(lambda: list_children(app) == 1)
        # The armed poke served: the landing flight re-reads — the
        # skip never lost the frame, and the tree never stranded.
        # At least the one read: the mount's deferred startup poke
        # runs on the screen's idle callback and can land during
        # the landing flight under a loaded runner, arming a third
        # read (#1179's mac-lane flake: an exact count skipped from
        # one to three between two polls, with both marks clear).
        await wait_for(lambda: fetches >= 2)
        await startup_quiet(pilot, app)
        assert screen.rows_widget() is not None


async def test_a_startup_poke_landing_on_the_landing_flight_is_served(
    monkeypatch,
) -> None:
    """#1179's mechanism B, settled from its own diagnostics line
    (``loading=False pending=False``): the mount's deferred startup
    poke runs on the screen's idle callback, and under a loaded
    runner it can land during the flight that serves an earlier
    arm. It arms a third read there, and a test polling an exact
    count misses it — one to three between two polls. The listing
    is consistent throughout: every arm served, both marks clear.
    Here the startup poke is held by hand and released while the
    landing flight stands parked on its own gate."""
    import asyncio as _asyncio

    gate = _asyncio.Event()
    landing = _asyncio.Event()
    fetches = 0

    class GatedData(FakeData):
        async def workspaces(self) -> list[dict]:
            nonlocal fetches
            fetches += 1
            if fetches == 1:
                await gate.wait()
            elif fetches == 2:
                await landing.wait()
            return self.rows

    held: list = []

    def hold_refresh(self, callback, *args, **kwargs) -> None:
        held.append(callback)  # the mount's deferred startup poke

    monkeypatch.setattr(MainScreen, "call_after_refresh", hold_refresh)
    data = GatedData([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: on_main(app))
        screen = app.screen
        # The link's connect poke opened the gated flight alone.
        while not screen.rows_loading:
            await pilot.pause()
        await wait_for(lambda: fetches == 1)
        assert held and held[0] == screen.refresh_rows
        screen.refresh_rows()  # the arm the landing flight serves
        gate.set()
        await wait_for(lambda: fetches == 2)  # the landing flight, parked
        assert screen.rows_loading  # inside its read, the first list standing
        held[0]()  # the startup poke lands mid-flight: armed, not lost
        assert screen.rows_pending
        landing.set()
        await wait_for(lambda: fetches >= 3)  # served as the third read
        await startup_quiet(pilot, app)
        assert not screen.rows_loading
        assert not screen.rows_pending
        assert screen.rows_widget() is not None


async def test_a_power_key_does_not_cancel_the_refresh_in_flight(
    monkeypatch,
) -> None:
    """#1179: the power keys' exclusive workers used to share the
    screen's default group with the listing's flights, and an
    exclusive worker cancels every worker its node started in its
    group — so ``s`` pressed while the first refresh stood in its
    fetch cancelled the flight: no rows landed, the armed poke had
    no flight left to serve it, and a cancel inside a swap would
    have stranded the tree (#776's shape by another door). The
    flights run in their own group: the press answers with the
    empty listing's own note, the gated flight still lands, and
    the armed poke is served."""
    import asyncio as _asyncio

    gate = _asyncio.Event()
    fetches = 0

    class GatedData(FakeData):
        async def workspaces(self) -> list[dict]:
            nonlocal fetches
            fetches += 1
            if fetches == 1:
                await gate.wait()
            return self.rows

    data = GatedData([row(status="running")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: on_main(app))
        screen = app.screen
        while not screen.rows_loading:
            await pilot.pause()
        await wait_for(lambda: fetches == 1)
        screen.refresh_rows()  # a poke armed behind the gated flight
        assert screen.rows_pending
        # The key lands with the listing still empty and the first
        # flight in its fetch: the screen's binding answers (no
        # row stands yet), and the flight keeps standing — the
        # exclusive worker cancelled nothing.
        await pilot.press("s")
        await wait_for(lambda: "no workspace focused" in status_text(app))
        assert screen.rows_loading
        assert screen.rows_pending
        gate.set()
        await wait_for(lambda: list_children(app) == 1)
        await wait_for(lambda: fetches >= 2)  # the armed poke served
        await startup_quiet(pilot, app)
        assert screen.rows_widget() is not None
        assert data.calls == []


async def test_a_listing_wait_timeout_names_its_in_flight_marks(
    capfd,
) -> None:
    """#1179: a wait that gives up on the listing prints the
    in-flight marks and the worker count beside the screen — the
    triage key for a wait that ran its whole budget with an empty
    queue (a flight that holds the mark and lands nothing, an
    armed poke no flight will serve)."""
    data = FakeData([])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await startup_quiet(pilot, app)  # no real flight stands
        screen = app.screen
        screen.rows_loading = True
        screen.rows_pending = True
        with pytest.raises(AssertionError, match="never landed"):
            await wait_for(lambda: False, timeout=0.1)
        line = capfd.readouterr().err
    assert "screen=MainScreen" in line
    assert "focused=" in line
    assert "queue=" in line
    assert "loading=True pending=True" in line
    assert "screen_workers=" in line


async def test_a_power_key_keeps_the_earlier_keys_refresh_alive(
    monkeypatch,
) -> None:
    """#1179 (the third flake, reproduced under load) over #1187:
    ``s`` lands its start and refreshes the listing; ``S``
    pressed while that re-read stands used to cancel it (#1179),
    and once the flight survived, the standing row still read
    ``stopped`` until it landed, so the key skipped client-side
    against the stale row and the stop never reached the daemon
    (#1187). The reply's status lands on the standing row before
    the refresh flies: the row paints ``running`` while the flight
    stands, and ``S`` reads it and reaches the daemon."""
    gate = asyncio.Event()
    hold = [0]
    fetches = 0

    class GatedData(FakeData):
        async def workspaces(self) -> list[dict]:
            nonlocal fetches
            fetches += 1
            if hold[0] and fetches == hold[0]:
                await gate.wait()
            return await super().workspaces()

    data = GatedData([row(status="stopped")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: listing_settled(app))
        await startup_quiet(pilot, app)
        screen = app.screen
        # The start's own refresh is the gated flight.
        hold[0] = fetches + 1
        await pilot.press("s")
        await wait_for(lambda: data.calls == [("start", WS)])
        await wait_for(lambda: fetches == hold[0])  # inside its fetch
        assert screen.rows_loading
        # The reply's status stands on the row while the re-read
        # is still in flight: the painted cell reads it, the
        # item's status class follows it, and the standing row
        # answers it.
        await wait_for(lambda: "running" in row_text(app, 0))
        assert screen.focused_row()["status"] == "running"
        item = screen.rows_widget().children[0]
        assert "running" in item.classes and "stopped" not in item.classes
        # S lands while the re-read stands: the row reads the
        # reply's running, so the verb reaches the daemon — and
        # the flight keeps standing, the stop's own poke armed
        # behind it.
        await pilot.press("S")
        await wait_for(lambda: ("stop", WS) in data.calls)
        await wait_for(lambda: "alpha stopped" in status_text(app))
        assert "skipped" not in status_text(app)
        assert screen.rows_loading
        assert screen.rows_pending
        assert "stopped" in item.classes and "running" not in item.classes
        # The gated flight lands the daemon's row behind the
        # reply's write, the armed poke flies after it, and the
        # listing settles quiet.
        gate.set()
        await startup_quiet(pilot, app)
        assert fetches >= hold[0] + 1  # the armed poke served
        assert list_children(app) == 1
        assert data.calls == [("start", WS), ("stop", WS)]


async def test_the_opposite_power_key_reads_the_stops_reply(
    monkeypatch,
) -> None:
    """#1187, the other direction: ``S`` lands its stop on a
    running row and refreshes; ``s`` pressed while that re-read
    stands reads the reply's ``stopped`` and reaches the daemon,
    where it used to skip against the row's stale ``running``."""
    gate = asyncio.Event()
    hold = [0]
    fetches = 0

    class GatedData(FakeData):
        async def workspaces(self) -> list[dict]:
            nonlocal fetches
            fetches += 1
            if hold[0] and fetches == hold[0]:
                await gate.wait()
            return await super().workspaces()

    data = GatedData([row(status="running")])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: listing_settled(app))
        await startup_quiet(pilot, app)
        screen = app.screen
        hold[0] = fetches + 1  # the stop's own refresh
        await pilot.press("S")
        await wait_for(lambda: data.calls == [("stop", WS)])
        await wait_for(lambda: fetches == hold[0])
        assert screen.rows_loading
        await wait_for(lambda: "stopped" in row_text(app, 0))
        await pilot.press("s")
        await wait_for(lambda: data.calls == [("stop", WS), ("start", WS)])
        await wait_for(lambda: "alpha running" in status_text(app))
        assert "skipped" not in status_text(app)
        gate.set()
        await startup_quiet(pilot, app)


async def test_a_power_reply_whose_row_left_decides_nothing() -> None:
    """#1187: the reply's status lands on the row found by id at
    reply time, and a row another surface removed while the boot
    flew is not there to take it — the flash names the outcome,
    the refresh follows, and the empty listing stays as it is."""
    entered = asyncio.Event()
    gate = asyncio.Event()
    gone = [False]

    class GatedStart(FakeData):
        async def start(self, workspace_id: str) -> dict:
            entered.set()
            await gate.wait()
            return await super().start(workspace_id)

        async def workspaces(self) -> list[dict]:
            rows = await super().workspaces()
            return [] if gone[0] else rows

    data = GatedStart([row()])
    app, _ = make_app(data)
    async with app.run_test() as pilot:
        await wait_for(lambda: listing_settled(app))
        await startup_quiet(pilot, app)
        screen = app.screen
        await pilot.press("s")
        await wait_for(entered.is_set)  # the boot flies
        # Another surface removes the workspace meanwhile: the
        # listing's next read finds no row.
        gone[0] = True
        screen.action_refresh()
        await wait_for(lambda: list_children(app) == 0)
        await wait_for(lambda: screen.focused_row() is None)
        gate.set()  # the boot's reply lands on a row that left
        await wait_for(lambda: "alpha running" in status_text(app))
        await startup_quiet(pilot, app)
        assert list_children(app) == 0
        assert data.calls == [("start", WS)]


def bridge_cause_rows(ws: str = WS) -> list[dict]:
    """One workspace's forward rows as a failing read serves them
    (#1127): failed, the missing-holder cause riding the reason."""
    return [
        {
            "id": 7,
            "workspace_id": ws,
            "direction": "forward",
            "listen_port": 8080,
            "target_port": 80,
            "status": "failed",
            "reason": (
                "no client holds the bridge — start the workspace "
                "from a client (the holder it leaves serves after "
                "the command exits), or run 'msks proxy hold "
                "<workspace>'"
            ),
        }
    ]


def pushed(factory, frame: dict) -> None:
    """One decoded frame onto the scripted listing's socket."""
    factory.made[0].push(json.dumps(frame))


def lost_frame(ws: str = WS) -> dict:
    """The failure the daemon publishes when the last holder
    went (#1127): one frame per forward row."""
    return {
        "event": "proxy.failed",
        "data": {
            "id": ws,
            "proxy": 7,
            "reason": bridge_cause_rows()[0]["reason"],
        },
    }


def running_frame() -> dict:
    """The watcher's running transition (#1127, #1198)."""
    return {
        "event": "workspace.status",
        "data": {"id": WS, "status": "running"},
    }


async def test_the_listing_reholds_a_lost_bridge(monkeypatch) -> None:
    """#1127: a holder's death publishes its rows' failure; the
    listing's watch reads the rows, spawns the detached holder,
    and the listener that follows says the recovery once."""
    data = FakeData([row(status="running")])
    data.proxy_rows = bridge_cause_rows()
    factory = scripted_listing(monkeypatch, [])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "1 workspace" in status_text(app))
        pushed(factory, lost_frame())
        await wait_for(lambda: data.holder_spawns == [WS])
        # The burst one failure publishes per row lands as one.
        pushed(factory, lost_frame())
        await asyncio.sleep(0.2)
        assert data.holder_spawns == [WS]
        # The listener the re-held bridge brings says so once.
        pushed(factory, {"event": "proxy.listening", "data": {"id": WS}})
        await wait_for(lambda: "bridge re-held" in status_text(app))
        assert "alpha" in status_text(app)
        pushed(factory, {"event": "proxy.listening", "data": {"id": WS}})
        await asyncio.sleep(0.2)
        assert status_text(app).count("bridge re-held") == 1


async def test_the_listing_reholds_a_start_that_left_no_holder(
    monkeypatch,
) -> None:
    """#1127, #1198: a start over the raw API leaves no holder;
    the running transition it publishes opens the watch's
    window, the tick's drain weighs the rows once it closes, and
    the read takes the holder the start itself would have left."""
    data = FakeData([row(status="stopped")])
    data.proxy_rows = bridge_cause_rows()
    factory = scripted_listing(monkeypatch, [])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "1 workspace" in status_text(app))
        pushed(factory, running_frame())
        # The boot's window stands (#1198): no read, no spawn.
        await asyncio.sleep(0.3)
        assert data.proxies_fetches == 0
        assert data.holder_spawns == []
        data.holder_clock.past_windows()
        await wait_for(lambda: data.holder_spawns == [WS])
        assert "bridge" not in status_text(app)


async def test_the_listing_stacks_no_holder_on_a_boot_another_client_makes(
    monkeypatch,
) -> None:
    """#1198: a boot another client makes — `msks ssh` in a
    terminal, a start from the CLI — announces itself with its
    binds and the running word, and the booting client's start
    path leaves the holder. The running word opens the watch's
    window and reads nothing on its own; the holder's own
    listener ends the wait, so the watch reads no rows, spawns
    nothing, and spends nothing."""
    data = FakeData([row(status="stopped")])
    data.proxy_rows = bridge_cause_rows()
    factory = scripted_listing(monkeypatch, [])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "1 workspace" in status_text(app))
        # The boot's binds publish their listeners before the
        # running word: they answer no spawn of this session.
        pushed(
            factory,
            {"event": "proxy.listening", "data": {"id": WS, "proxy": 7}},
        )
        pushed(factory, running_frame())
        await wait_for(lambda: data.reholder.pending == {WS})
        assert data.proxies_fetches == 0
        # The booting client's holder registers: the hub's
        # listener resolves the deferred running signal.
        pushed(
            factory,
            {"event": "proxy.listening", "data": {"id": WS, "proxy": 7}},
        )
        await wait_for(lambda: data.reholder.pending == set())
        # The window closes with nothing pending: a forced drain
        # reads nothing.
        data.holder_clock.past_windows()
        app.screen.watch_rehold()
        await asyncio.sleep(0.3)
        assert data.proxies_fetches == 0
        assert data.holder_spawns == []
        assert data.reholder.spent == {}
        assert "bridge" not in status_text(app)


async def test_the_listing_reads_once_when_the_boots_listener_is_missed(
    monkeypatch,
) -> None:
    """#1198: a running word whose holder's listener never
    reached this client is read when the window closes, and rows
    that then read listening spawn nothing and spend nothing."""
    data = FakeData([row(status="stopped")])
    data.proxy_rows = bridge_cause_rows()
    factory = scripted_listing(monkeypatch, [])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "1 workspace" in status_text(app))
        pushed(factory, running_frame())
        await asyncio.sleep(0.3)
        assert data.proxies_fetches == 0
        assert data.holder_spawns == []
        # The window closes with the booting client's holder
        # standing: the read finds the rows listening.
        data.proxy_rows = [
            {**bridge_cause_rows()[0], "status": "listening", "reason": None}
        ]
        data.holder_clock.past_windows()
        await wait_for(lambda: data.proxies_fetches == 1)
        await asyncio.sleep(0.3)
        assert data.holder_spawns == []
        assert data.reholder.spent == {}
        assert "bridge" not in status_text(app)


async def test_the_listing_spawns_no_standby_beside_a_holder(
    monkeypatch,
) -> None:
    """#1127: rows that already read listening mean a holder
    stands — the refreshed read spawns nothing, and a listener
    that lands without this session's spawn says nothing."""
    data = FakeData([row(status="running")])
    data.proxy_rows = [
        {**bridge_cause_rows()[0], "status": "listening", "reason": None}
    ]
    factory = scripted_listing(monkeypatch, [])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "1 workspace" in status_text(app))
        pushed(factory, lost_frame())
        pushed(factory, {"event": "proxy.listening", "data": {"id": WS}})
        await asyncio.sleep(0.4)
        assert data.holder_spawns == []
        assert "bridge" not in status_text(app)


async def test_the_listing_names_the_watchs_give_up(monkeypatch) -> None:
    """#1127: the failure that lands after the session's last
    spawn meets the give-up line once — the row's cause stands,
    and the flashes after it stay quiet."""
    data = FakeData([row(status="running")])
    data.proxy_rows = bridge_cause_rows()
    factory = scripted_listing(monkeypatch, [])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "1 workspace" in status_text(app))
        # The session's budget, spent without the frames — the
        # clock moves before each spend, so the last spawn's
        # outcome window stands after the loop.
        for _ in range(ReHolder.MAX_TRIES):
            data.holder_clock.past_windows()
            assert data.reholder.rehold(WS, data.proxy_rows) is True
        assert data.holder_spawns == [WS] * ReHolder.MAX_TRIES
        pushed(factory, lost_frame())
        await asyncio.sleep(0.3)
        # The last spawn's outcome window stands: the failure
        # defers, and the line waits for it.
        assert "bridge not re-held" not in status_text(app)
        data.holder_clock.past_windows()
        await wait_for(lambda: "bridge not re-held" in status_text(app))
        assert "msks proxy hold" in status_text(app)


async def test_a_crash_looping_holder_retries_at_the_windows_pace(
    monkeypatch,
) -> None:
    """#1127: a holder that dies as fast as it connects retries
    at the backoff pace, not the frame rate — the in-window
    failure defers as a mark, and the tick's drain re-rules it
    once the window closes, because nothing re-delivers the
    frames."""
    data = FakeData([row(status="running")])
    data.proxy_rows = bridge_cause_rows()
    factory = scripted_listing(monkeypatch, [])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "1 workspace" in status_text(app))
        pushed(factory, lost_frame())
        await wait_for(lambda: data.holder_spawns == [WS])
        # The re-held holder dies again inside the window: the
        # burst defers, no second spawn lands.
        pushed(factory, lost_frame())
        await asyncio.sleep(0.3)
        assert data.holder_spawns == [WS]
        # The window closes: the tick's drain weighs again.
        data.holder_clock.past_windows()
        await wait_for(lambda: data.holder_spawns == [WS, WS])


async def test_the_rehold_watch_survives_junk_and_refusals(
    monkeypatch,
) -> None:
    """#1127: a frame that does not decode crosses the watch
    quietly, and a rows read the seam refuses decides nothing —
    the window stands, no spawn runs, and the next signal
    weighs again."""
    data = FakeData([row(status="running")])
    data.proxy_rows = bridge_cause_rows()
    factory = scripted_listing(monkeypatch, [])
    app, _ = make_app(data)
    async with app.run_test():
        await wait_for(lambda: "1 workspace" in status_text(app))
        factory.made[0].push("not json")
        await asyncio.sleep(0.2)
        assert data.proxies_fetches == 0
        data.fail.add("workspace-proxies")
        pushed(factory, lost_frame())
        await wait_for(lambda: data.proxies_fetches == 1)
        await asyncio.sleep(0.3)
        assert data.holder_spawns == []
        assert "bridge" not in status_text(app)


def test_a_listing_link_without_the_watch_callback_stands() -> None:
    """#1127: the re-hold callback is optional — a link built
    without one (a host that watches no bridge) lands its frames
    on the refresh poke alone, and a frame that does not decode
    crosses quietly."""
    pokes: list[bool] = []
    link = main_screen_mod.ListingLink(lambda: pokes.append(True))
    assert (
        link.land_frame('{"event": "workspace.status", "data": {}}') is False
    )
    assert pokes == [True]
    assert link.land_frame("not json") is False
    assert pokes == [True]
