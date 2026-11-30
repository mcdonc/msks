"""Workspace renaming through the API (#1284).

A rename rewrites the row's label alone: the immutable id, the
disks, the ssh identity, the mounts, and the egress posture stay
exactly as they are, the old name stops resolving, and the new
one resolves to the same row. The suite pins the move contract
(the label, the id-unchanged fact, the event), the refusal
contract (a taken name, a name that spells another row's id, an
absent workspace), and the namespace rules (per-owner
uniqueness, the owner scope, a nameless row gaining a name).
"""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from msks.app import build_app
from msks.server.api import build_api
from msks.settings import NetSettings, ServerSettings, Settings, VmmSettings
from test_api import TOKEN, StubMicrovm, auth
from test_owner_filter import ALICE, BOB, ROOT, PeerTransport


@pytest.fixture
async def rename_api(tmp_path: Path):
    """The real API surface with the seam stubbed, and its parts."""
    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "rename.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    app = build_app(settings)
    stub = StubMicrovm()
    app.state.microvm = stub
    api = build_api(app)
    async with api.router.lifespan_context(api):
        transport = httpx.ASGITransport(app=api)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://test"
        ) as http:
            yield SimpleNamespace(
                http=http, transport=transport, api=api, app=app, stub=stub
            )


async def make_workspace(
    rename_api, name: str | None = "seed", **fields
) -> dict:
    """One workspace row, created through the API."""
    body = {
        "kernel": "/k",
        "rootfs": "/r",
        **({"name": name} if name is not None else {}),
        **fields,
    }
    created = await rename_api.http.post(
        "/api/v1/workspaces", json=body, headers=auth()
    )
    assert created.status_code == 201, created.text
    return created.json()


async def rename(rename_api, ref: str, name: str) -> httpx.Response:
    """One rename POST against the ref."""
    return await rename_api.http.post(
        f"/api/v1/workspaces/{ref}/rename",
        json={"name": name},
        headers=auth(),
    )


@pytest.fixture
async def peers(tmp_path: Path):
    """One app reached through per-peer clients (#1082): each
    peer credential maps to its own owner view, the rename
    route's per-owner namespace tests' own fixture shape (the
    owner-filter suite's own PeerTransport)."""
    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "peers.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    api = build_api(app)
    clients = {}

    def peer(uid: int) -> httpx.AsyncClient:
        if uid not in clients:
            transport = PeerTransport(app=api, uid=uid)
            clients[uid] = httpx.AsyncClient(
                transport=transport, base_url="https://test"
            )
        return clients[uid]

    async with api.router.lifespan_context(api):
        yield peer
    for client in clients.values():
        await client.aclose()


async def peer_create(peer, name: str) -> dict:
    """One workspace created under a peer's own authority."""
    created = await peer.post(
        "/api/v1/workspaces",
        json={"name": name, "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201, created.text
    return created.json()


async def test_a_rename_moves_the_label_alone(rename_api) -> None:
    """The rename contract (#1284): the reply carries the new
    name on the same id, the old name stops resolving (404, the
    mask every unknown ref answers), the new one resolves to the
    same row, and the row's other facts — the sizes, the image,
    the status — stand unchanged."""
    row = await make_workspace(rename_api, "seed", cpus=2)
    reply = await rename(rename_api, "seed", "task-42")
    assert reply.status_code == 200, reply.text
    moved = reply.json()
    assert moved["name"] == "task-42"
    assert moved["id"] == row["id"]
    assert moved["cpus"] == 2
    assert moved["status"] == row["status"]
    old = await rename_api.http.get("/api/v1/workspaces/seed", headers=auth())
    assert old.status_code == 404
    fresh = await rename_api.http.get(
        f"/api/v1/workspaces/{moved['id']}", headers=auth()
    )
    assert fresh.status_code == 200
    assert fresh.json()["name"] == "task-42"
    by_name = await rename_api.http.get(
        "/api/v1/workspaces/task-42", headers=auth()
    )
    assert by_name.status_code == 200
    assert by_name.json()["id"] == row["id"]


async def test_a_rename_answers_the_taken_name_with_the_409(
    rename_api,
) -> None:
    """A name the renaming owner's view already holds — its own
    second row — is the create route's own refusal: the 409
    ``workspace exists``, the row keeping its old name."""
    await make_workspace(rename_api, "seed")
    second = await make_workspace(rename_api, "other")
    reply = await rename(rename_api, second["id"], "seed")
    assert reply.status_code == 409
    assert reply.json()["detail"] == "workspace exists"
    kept = await rename_api.http.get(
        f"/api/v1/workspaces/{second['id']}", headers=auth()
    )
    assert kept.json()["name"] == "other"


async def test_a_rename_refuses_a_name_that_spells_another_rows_id(
    rename_api,
) -> None:
    """The one-namespace rule (#246) holds at rename: a name that
    spells any live workspace's id is refused — ref resolution
    prefers the id, so the row named like another's id would be
    shadowed by it — with the 409 and the label kept."""
    first = await make_workspace(rename_api, "seed")
    second = await make_workspace(rename_api, "other")
    reply = await rename(rename_api, "other", first["id"])
    assert reply.status_code == 409
    kept = await rename_api.http.get(
        f"/api/v1/workspaces/{second['id']}", headers=auth()
    )
    assert kept.json()["name"] == "other"


async def test_a_rename_to_the_rows_own_name_is_a_no_op(rename_api) -> None:
    """A rename to the name the row already answers is the
    idempotent retry (#1284): 200, the row unchanged, and the
    label still resolving."""
    row = await make_workspace(rename_api, "seed")
    reply = await rename(rename_api, "seed", "seed")
    assert reply.status_code == 200
    assert reply.json()["name"] == "seed"
    assert reply.json()["id"] == row["id"]


async def test_a_nameless_row_gains_a_name(rename_api) -> None:
    """A nameless workspace (addressed by its minted id alone)
    takes a name through the rename: the row gains the label,
    the id keeps owning every path and key."""
    row = await make_workspace(rename_api, None)
    reply = await rename(rename_api, row["id"], "named")
    assert reply.status_code == 200, reply.text
    assert reply.json()["name"] == "named"
    assert reply.json()["id"] == row["id"]


async def test_an_unknown_workspace_answers_the_404(rename_api) -> None:
    """A ref no row answers is the mask every unknown ref
    takes."""
    reply = await rename(rename_api, "ghost", "task-42")
    assert reply.status_code == 404
    assert reply.json()["detail"] == "no such workspace"


async def test_the_name_grammar_holds_as_at_create(rename_api) -> None:
    """The new name answers the create grammar: the charset and
    the length bound refuse with the 422 the schema owns."""
    await make_workspace(rename_api, "seed")
    for bad in ("Uppercase", "-lead", "under_score", "a" * 65, ""):
        reply = await rename(rename_api, "seed", bad)
        assert reply.status_code == 422, bad


async def test_a_rename_publishes_the_frame(rename_api) -> None:
    """The rename announces itself (#1019): the workspace family
    frame carrying the id and the new name, to the row's owner —
    the audience the listing and the row page re-read on."""
    row = await make_workspace(rename_api, "seed")
    queue = rename_api.app.state.hub.subscribe()
    try:
        reply = await rename(rename_api, "seed", "task-42")
    finally:
        frames = []
        while not queue.empty():
            frames.append(json.loads(await queue.get()))
    assert reply.status_code == 200, reply.text
    renamed = [
        frame for frame in frames if frame["event"] == "workspace.renamed"
    ]
    assert renamed == [
        {
            "event": "workspace.renamed",
            "data": {"id": row["id"], "name": "task-42"},
        }
    ]


async def test_a_no_op_rename_publishes_nothing(rename_api) -> None:
    """The idempotent retry stays quiet: no frame, the row
    standing as it was."""
    await make_workspace(rename_api, "seed")
    queue = rename_api.app.state.hub.subscribe()
    try:
        reply = await rename(rename_api, "seed", "seed")
    finally:
        frames = []
        while not queue.empty():
            frames.append(json.loads(await queue.get()))
    assert reply.status_code == 200
    assert frames == []


async def test_a_running_workspace_renames(rename_api) -> None:
    """The name is row state alone (#1284): no artifact, key, or
    device reads it, so a running workspace renames the same as
    a stopped one — the row's status stands, the label moves."""
    row = await make_workspace(rename_api, "seed")
    await rename_api.http.post(
        f"/api/v1/workspaces/{row['id']}/start", headers=auth()
    )
    reply = await rename(rename_api, row["id"], "task-42")
    assert reply.status_code == 200, reply.text
    assert reply.json()["status"] == "running"
    assert reply.json()["name"] == "task-42"


async def test_the_owner_scope_resolves_the_ref(rename_api) -> None:
    """The ``?owner`` scope (#1084) rides the rename like every
    workspace-ref route: a bypass caller addressing a bare name
    through a scope naming no account is the 404 the resolve
    answers."""
    await make_workspace(rename_api, "seed")
    reply = await rename_api.http.post(
        "/api/v1/workspaces/seed/rename?owner=ghost-owner",
        json={"name": "task-42"},
        headers=auth(),
    )
    assert reply.status_code == 404
    assert reply.json()["detail"].startswith("no such user")


async def test_a_cross_owner_rename_answers_the_404(peers) -> None:
    """Another owner's row is the mask to a peer caller (#1082):
    bob's rename of alice's workspace — by id, by name — answers
    the 404 exactly like an absent one, and alice's row keeps
    its label."""
    alice_row = await peer_create(peers(ALICE), "build")
    for ref in (alice_row["id"], "build"):
        reply = await peers(BOB).post(
            f"/api/v1/workspaces/{ref}/rename",
            json={"name": "stolen"},
            headers=auth(),
        )
        assert reply.status_code == 404, ref
    kept = await peers(ALICE).get(
        f"/api/v1/workspaces/{alice_row['id']}", headers=auth()
    )
    assert kept.json()["name"] == "build"


async def test_a_row_vanishing_before_the_reply_answers_the_404(
    rename_api, monkeypatch
) -> None:
    """A delete winning the row between the write and the reply's
    re-read answers the 404 (the set route's own story): the
    honest answer for a workspace that is no longer there."""
    await make_workspace(rename_api, "seed")
    model = rename_api.app.state.model
    real = model.get_workspace
    reads: list[str] = []

    async def vanishing(ref, viewer=None):
        reads.append(ref)
        if len(reads) > 1:
            return None
        return await real(ref, viewer=viewer)

    monkeypatch.setattr(model, "get_workspace", vanishing)
    reply = await rename(rename_api, "seed", "task-42")
    assert reply.status_code == 404
    assert reply.json()["detail"] == "no such workspace"


async def test_a_row_deleted_before_the_write_answers_the_404(
    rename_api, monkeypatch
) -> None:
    """A delete winning the row between the resolve and the
    write answers the 404 — the honest answer for a workspace
    that is no longer there — and the model itself names an
    absent row with False, the set route's own contract."""
    row = await make_workspace(rename_api, "seed")
    model = rename_api.app.state.model
    assert await model.rename_workspace("ghost", "x") is False

    async def vanish(workspace_id: str, name: str) -> bool:
        return False

    monkeypatch.setattr(model, "rename_workspace", vanish)
    reply = await rename(rename_api, row["id"], "task-42")
    assert reply.status_code == 404
    assert reply.json()["detail"] == "no such workspace"


async def test_a_lost_name_race_answers_the_409(
    rename_api, monkeypatch
) -> None:
    """A rename whose update loses the unique-index race the
    pre-check read before answers the 409 — the create route's
    own contract — with the row untouched."""
    from sqlalchemy.exc import IntegrityError

    row = await make_workspace(rename_api, "seed")
    model = rename_api.app.state.model

    async def lose(workspace_id: str, name: str) -> bool:
        raise IntegrityError("stmt", {}, Exception("unique name"))

    monkeypatch.setattr(model, "rename_workspace", lose)
    reply = await rename(rename_api, row["id"], "task-42")
    assert reply.status_code == 409
    assert reply.json()["detail"] == "workspace exists"
    kept = await rename_api.http.get(
        f"/api/v1/workspaces/{row['id']}", headers=auth()
    )
    assert kept.json()["name"] == "seed"


async def test_the_405_names_the_rename_route(rename_api) -> None:
    """The immutability contract's named refusal (#41) now points
    the name at the rename route beside the sizes' resize."""
    await make_workspace(rename_api, "seed")
    reply = await rename_api.http.put(
        "/api/v1/workspaces/seed", headers=auth()
    )
    assert reply.status_code == 405
    assert "/rename" in reply.json()["detail"]


async def test_root_renames_another_owners_row_into_a_foreign_name(
    peers,
) -> None:
    """The namespace the rename writes is the row's owner's
    (#1284, #1082): root renaming alice's workspace into a name
    bob holds succeeds — the name lands on alice's row, and
    alice's view holds no other row by it — where a create of
    that name by root answers the 409, root's view spanning
    every owner."""
    alice_row = await peer_create(peers(ALICE), "mine")
    await peer_create(peers(BOB), "build")
    reply = await peers(ROOT).post(
        f"/api/v1/workspaces/{alice_row['id']}/rename",
        json={"name": "build"},
        headers=auth(),
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["name"] == "build"
    # Root's own create of the same name is the 409 the
    # asymmetry names: root's namespace spans every owner.
    created = await peers(ROOT).post(
        "/api/v1/workspaces",
        json={"name": "build", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 409


async def test_two_owners_renaming_into_one_name(peers) -> None:
    """Uniqueness stays per owner (#1284, #1082): a name another
    owner's row holds is free in the renaming row's own view, so
    alice renames into the name bob holds and both hold it
    after — the same pair the create route allows. A bypass
    caller (root) addressing the bare name answers the
    ambiguity's own 409, never a pick."""
    bob_row = await peer_create(peers(BOB), "build")
    alice_row = await peer_create(peers(ALICE), "mine")
    reply = await peers(ALICE).post(
        f"/api/v1/workspaces/{alice_row['id']}/rename",
        json={"name": "build"},
        headers=auth(),
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["name"] == "build"
    both = await peers(BOB).get("/api/v1/workspaces/build", headers=auth())
    assert both.status_code == 200
    assert both.json()["id"] == bob_row["id"]
    ambiguous = await peers(ROOT).get(
        "/api/v1/workspaces/build", headers=auth()
    )
    assert ambiguous.status_code == 409
    detail = ambiguous.json()["detail"]
    assert detail["error"] == "ambiguous_workspace"
    assert [frame["uid"] for frame in detail["owners"]] == [ALICE, BOB]
