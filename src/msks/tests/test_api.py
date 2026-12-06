"""API-level tests over ASGITransport with a stubbed microvm seam."""

import asyncio
import contextlib
import json
import logging
import os
import secrets as secrets_mod
from datetime import UTC
from pathlib import Path

import httpx
import pytest
from ext4tools import realtools, write_e2fsck_stub
from msks.app import build_app
from msks.microvm import Microvm
from msks.microvm.errors import MicrovmError, MicrovmTimeoutError
from msks.server import api as api_mod
from msks.server.api import build_api
from msks.server.api.schemas import WorkspaceCreate
from msks.server.api.workspaces import stop_running_workspaces
from msks.server.watcher import scan_workspace
from msks.settings import (
    NetSettings,
    SecretStoreSettings,
    ServerSettings,
    Settings,
    VmmSettings,
)
from msks.spec.images import NO_SUCH_IMAGE_DETAIL
from msks.spec.mounts import HOST_MODE_PREFIX
from msks.spec.vm import (
    DEFAULT_CMDLINE,
    VmInfo,
    VmSpec,
    VmStatus,
    guest_console_device,
)
from sqlalchemy.exc import IntegrityError, OperationalError

TOKEN = "test-token"


def auth(token: str = TOKEN) -> dict:
    return {"Authorization": f"Bearer {token}"}


class StubMicrovm(Microvm):
    """Records seam calls; reports a controllable status per workspace.

    A :class:`Microvm` subclass whose overrides answer from the
    records instead of the driver — the constructor never builds
    one (no ``super()``), and no seam call reaches the real
    dispatch."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        # The specs prepare/boot ran with — the #259 token ride and
        # any other create-time fact the tests pin.
        self.prepared: list[VmSpec] = []
        self.statuses: dict[str, VmStatus] = {}
        self.fail_prepare = False
        self.fail_shutdown = False
        self.seen_specs: dict[str, VmSpec] = {}

    async def prepare(self, spec: VmSpec) -> None:
        if self.fail_prepare:
            raise MicrovmError("prepare boom")
        self.calls.append(("prepare", spec.workspace_id))
        self.prepared.append(spec)
        self.seen_specs[spec.workspace_id] = spec

    async def launch(self, spec: VmSpec) -> None:
        self.calls.append(("launch", spec.workspace_id))
        self.seen_specs[spec.workspace_id] = spec
        self.statuses[spec.workspace_id] = VmStatus.RUNNING

    async def info(self, workspace_id: str) -> VmInfo:
        status = self.statuses.get(workspace_id, VmStatus.ABSENT)
        return VmInfo(workspace_id, status)

    async def shutdown(
        self, workspace_id: str, timeout_s: float | None = None
    ) -> None:
        if self.fail_shutdown:
            raise MicrovmError("shutdown timed out")
        self.calls.append(("shutdown", workspace_id))
        self.statuses[workspace_id] = VmStatus.STOPPED

    async def kill(self, workspace_id: str) -> None:
        self.calls.append(("kill", workspace_id))
        self.statuses[workspace_id] = VmStatus.STOPPED

    async def cleanup(self, workspace_id: str) -> None:
        self.calls.append(("cleanup", workspace_id))

    async def reset(self, workspace_id: str) -> None:
        self.calls.append(("reset", workspace_id))


def operator_rows(rows: list[dict]) -> list[dict]:
    """The listing minus the seeded probe placeholder (#424): the
    operator's own rows, for exact-shape assertions."""
    return [row for row in rows if row["name"] != "probe"]


@pytest.fixture
async def client(tmp_path: Path):
    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "api.db",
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
            yield http, app, stub


@contextlib.asynccontextmanager
async def catalog_daemon(
    state_dir: Path, db_path: Path, default_image: str = ""
):
    """One daemon over the given paths — the restart tests build a
    second over the same state dir in sequence (#270)."""
    settings = Settings(
        vmm=VmmSettings(state_dir=state_dir, default_image=default_image),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=db_path, bootstrap_token=TOKEN, event_poll_s=10.0
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    api = build_api(app)
    async with api.router.lifespan_context(api):
        transport = httpx.ASGITransport(app=api)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://test"
        ) as http:
            yield http


async def test_lifespan_startup_failure_closes_engine(tmp_path: Path) -> None:
    # A startup step can raise after the engine exists (locked db,
    # full disk): the lifespan must still dispose it, or the GC emits
    # the unclosed-database warning this suite keeps at zero.
    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "f.db", bootstrap_token=TOKEN
        ),
    )
    app = build_app(settings)
    model = app.state.model
    assert model is not None

    async def bootstrap_boom() -> None:
        model.engine()  # the real bootstrap creates the engine first
        raise OperationalError(
            "statement", {}, Exception("database is locked")
        )

    model.bootstrap_token = bootstrap_boom
    api = build_api(app)
    with pytest.raises(OperationalError, match="locked"):
        async with api.router.lifespan_context(api):
            pass  # pragma: no cover - startup fails before the yield
    assert model._engine is None


async def test_health_is_public(client) -> None:
    http, _app, _stub = client
    response = await http.get("/api/v1/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_health_reports_the_host_machine(client) -> None:
    """#717: the daemon names its host's uname machine — the
    architecture its workspaces boot, the word the published
    list's arch filter keys on."""
    http, _app, _stub = client
    body = (await http.get("/api/v1/health")).json()
    assert body["machine"] == os.uname().machine


async def test_auth_required(client) -> None:
    http, _app, _stub = client
    response = await http.get("/api/v1/tokens")
    assert response.status_code == 401
    response = await http.get("/api/v1/tokens", headers=auth("nope"))
    assert response.status_code == 401
    response = await http.get(
        "/api/v1/tokens", headers={"Authorization": "weird"}
    )
    assert response.status_code == 401


async def test_token_admin(client) -> None:
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/tokens", json={"name": "cli"}, headers=auth()
    )
    assert created.status_code == 201
    plaintext = created.json()["token"]
    listed = await http.get("/api/v1/tokens", headers=auth())
    assert listed.status_code == 200
    revoked = await http.delete(
        f"/api/v1/tokens/{created.json()['id']}", headers=auth()
    )
    assert revoked.status_code == 200
    gone = await http.delete("/api/v1/tokens/999", headers=auth())
    assert gone.status_code == 404
    response = await http.get("/api/v1/workspaces", headers=auth(plaintext))
    assert response.status_code == 401
    response = await http.get("/api/v1/workspaces", headers=auth())
    assert response.status_code == 200


async def test_workspace_lifecycle(client) -> None:
    http, _app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-a", "kernel": "/k", "rootfs": "/r", "mem_mib": 256},
        headers=auth(),
    )
    assert created.status_code == 201
    assert created.json()["status"] == "created"
    # The #246 split: the label becomes the row's name, and the
    # daemon mints the immutable id the artifacts key on.
    wid = created.json()["id"]
    assert wid != "ws-a"
    assert created.json()["name"] == "ws-a"
    # Created with the workspace (#14): the artifacts are prepared at
    # create, and the row records its host and artifact sizes.
    assert ("prepare", wid) in stub.calls
    assert created.json()["host"]
    assert created.json()["root_mib"] == 20480
    assert created.json()["home_mib"] == 20480
    dup = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-a", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert dup.status_code == 409
    started = await http.post("/api/v1/workspaces/ws-a/start", headers=auth())
    assert started.json()["status"] == "running"
    assert started.json()["id"] == wid
    assert ("launch", wid) in stub.calls
    listed = await http.get("/api/v1/workspaces", headers=auth())
    assert [row["id"] for row in listed.json()] == [wid]
    assert [row["name"] for row in listed.json()] == ["ws-a"]
    one = await http.get("/api/v1/workspaces/ws-a", headers=auth())
    assert one.json()["cpus"] == 4  # the create default
    assert one.json()["mem_mib"] == 256  # explicit at create
    # The immutable id addresses the same workspace (#246).
    by_id = await http.get(f"/api/v1/workspaces/{wid}", headers=auth())
    assert by_id.json()["id"] == wid
    stopped = await http.post("/api/v1/workspaces/ws-a/stop", headers=auth())
    assert stopped.json()["status"] == "stopped"
    # Stop keeps the data (#14): no cleanup, no reset.
    assert ("cleanup", wid) not in stub.calls
    deleted = await http.delete("/api/v1/workspaces/ws-a", headers=auth())
    assert deleted.status_code == 200
    missing = await http.get("/api/v1/workspaces/ws-a", headers=auth())
    assert missing.status_code == 404
    start_missing = await http.post(
        "/api/v1/workspaces/ghost/start", headers=auth()
    )
    assert start_missing.status_code == 404


class GatedShutdownStub(StubMicrovm):
    """A stub whose shutdown holds on a gate — the graceful
    window stretched to the test's order (#789)."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def shutdown(
        self, workspace_id: str, timeout_s: float | None = None
    ) -> None:
        await self.gate.wait()
        await super().shutdown(workspace_id, timeout_s)


async def wait_for_status(
    http: httpx.AsyncClient, workspace_id: str, status: str
) -> dict:
    """Poll a row until its status reads the named word — the
    second client's view of an in-flight mark (#789)."""
    for _ in range(200):
        row = await http.get(
            f"/api/v1/workspaces/{workspace_id}", headers=auth()
        )
        if row.json()["status"] == status:
            return row.json()
        await asyncio.sleep(0.01)
    pytest.fail(f"{workspace_id} never read {status}")


async def test_stop_is_stopping_to_a_second_client(client) -> None:
    """A stop in flight owns its row (#789): the row reads
    ``stopping`` through the graceful window — the TUI's tick,
    ``msks ls``, a second client — then ``stopped`` when the
    request lands, and the marker goes with it."""
    http, app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-win", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    wid = created.json()["id"]
    await http.post(f"/api/v1/workspaces/{wid}/start", headers=auth())
    gated = GatedShutdownStub()
    gated.statuses.update(stub.statuses)
    app.state.microvm = gated
    stop_task = asyncio.create_task(
        http.post(f"/api/v1/workspaces/{wid}/stop", headers=auth())
    )
    mid_window = await wait_for_status(http, wid, "stopping")
    assert mid_window["status"] == "stopping"
    assert wid in app.state.stopping_workspaces
    gated.gate.set()
    reply = await stop_task
    assert reply.json() == {"id": wid, "status": "stopped"}
    settled = await wait_for_status(http, wid, "stopped")
    assert settled["status"] == "stopped"
    assert wid not in app.state.stopping_workspaces


async def test_stop_failure_restores_the_prior_status(client) -> None:
    """A shutdown that fails leaves the guest alive, so the row
    returns to the status it carried before the stop (#789) — the
    mark never outlives a failed request."""
    http, app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-sf", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    wid = created.json()["id"]
    await http.post(f"/api/v1/workspaces/{wid}/start", headers=auth())
    stub.fail_shutdown = True
    refused = await http.post(f"/api/v1/workspaces/{wid}/stop", headers=auth())
    assert refused.status_code == 503
    row = await http.get(f"/api/v1/workspaces/{wid}", headers=auth())
    assert row.json()["status"] == "running"
    assert wid not in app.state.stopping_workspaces


class SelectiveShutdownStub(StubMicrovm):
    """A stub whose shutdown fails for named workspaces only —
    the exit stop's failure containment has per-workspace
    shape."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_ids: set[str] = set()
        self.raise_ids: set[str] = set()
        self.cancel_ids: set[str] = set()

    async def shutdown(
        self, workspace_id: str, timeout_s: float | None = None
    ) -> None:
        if workspace_id in self.fail_ids:
            raise MicrovmError("power button ignored")
        if workspace_id in self.raise_ids:
            raise ValueError("seam exploded")
        if workspace_id in self.cancel_ids:
            raise asyncio.CancelledError()
        await super().shutdown(workspace_id, timeout_s)


async def create_and_start(http, name: str) -> str:
    """One workspace created and started, its id returned."""
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": name, "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    wid = created.json()["id"]
    await http.post(f"/api/v1/workspaces/{wid}/start", headers=auth())
    return wid


async def test_daemon_exit_stops_running_workspaces(client) -> None:
    """#1278: the daemon's exit stops every locally-owned running
    workspace the way the stop route does — the graceful
    power-button shutdown that lands the guest's unflushed
    writes, not the cgroup kill that drops them. A workspace
    that never started keeps its row."""
    http, app, stub = client
    wid_a = await create_and_start(http, "ws-exit-a")
    wid_b = await create_and_start(http, "ws-exit-b")
    idle = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-exit-idle", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    idle_id = idle.json()["id"]
    await stop_running_workspaces(app)
    stopped = sorted(
        target for name, target in stub.calls if name == "shutdown"
    )
    assert stopped == sorted([wid_a, wid_b])
    for wid in (wid_a, wid_b):
        row = await app.state.model.get_workspace(wid)
        assert row["status"] == "stopped"
    idle_row = await app.state.model.get_workspace(idle_id)
    assert idle_row["status"] == "created"


async def test_daemon_exit_stop_failure_restores_and_continues(
    client,
) -> None:
    """One workspace's failed exit stop contains itself: its row
    returns to the status it carried, and the other stops still
    land (#1278)."""
    http, app, stub = client
    wid_dead = await create_and_start(http, "ws-exit-dead")
    wid_live = await create_and_start(http, "ws-exit-live")
    selective = SelectiveShutdownStub()
    selective.statuses.update(stub.statuses)
    selective.fail_ids = {wid_dead}
    app.state.microvm = selective
    await stop_running_workspaces(app)
    dead_row = await app.state.model.get_workspace(wid_dead)
    assert dead_row["status"] == "running"
    live_row = await app.state.model.get_workspace(wid_live)
    assert live_row["status"] == "stopped"


async def test_daemon_exit_leaves_foreign_host_rows_alone(client) -> None:
    """A running row whose artifacts live on another host is not
    this exit's to stop: the local seam cannot reach that VMM, and
    a local stop would wedge the row at stopped."""
    http, app, stub = client
    wid_local = await create_and_start(http, "ws-exit-local")
    spec = VmSpec(
        workspace_id="ws-exit-far",
        kernel=Path("/k"),
        rootfs=Path("/r"),
    )
    await app.state.model.create_workspace(
        spec, host="far-host", name="ws-exit-far"
    )
    await app.state.model.set_status("ws-exit-far", "running")
    await stop_running_workspaces(app)
    stopped = [target for name, target in stub.calls if name == "shutdown"]
    assert stopped == [wid_local]
    far_row = await app.state.model.get_workspace("ws-exit-far")
    assert far_row["status"] == "running"


async def test_daemon_exit_stop_presses_on_past_a_failed_mark(
    client, monkeypatch
) -> None:
    """A status write that cannot land at exit does not skip the
    shutdown (#1278 review): the row is bookkeeping, the guest's
    flush is the point, and the row waits for the next daemon's
    scan."""
    from msks.server.api import workspaces as workspaces_mod

    http, app, stub = client
    wid = await create_and_start(http, "ws-exit-mark")
    real_announce = workspaces_mod.announce_status

    async def failing_announce(app, workspace_id, status, owner):
        if status == "stopping":
            raise OperationalError("db gone", {}, Exception("db gone"))
        await real_announce(app, workspace_id, status, owner)

    monkeypatch.setattr(workspaces_mod, "announce_status", failing_announce)
    await stop_running_workspaces(app)
    assert ("shutdown", wid) in stub.calls
    row = await app.state.model.get_workspace(wid)
    assert row["status"] == "stopped"


async def test_daemon_exit_stop_that_is_cancelled_is_named(
    client, caplog
) -> None:
    """A stop cancelled mid-flight is named in the log like a failed
    one: the cancellation is a stop that never finished, not
    silence."""
    http, app, stub = client
    wid_cancelled = await create_and_start(http, "ws-exit-cancelled")
    wid_live = await create_and_start(http, "ws-exit-live")
    cancelling = SelectiveShutdownStub()
    cancelling.statuses.update(stub.statuses)
    cancelling.cancel_ids = {wid_cancelled}
    app.state.microvm = cancelling
    with caplog.at_level(logging.WARNING):
        await stop_running_workspaces(app)
    assert f"exit stop for {wid_cancelled} raised" in caplog.text
    live_row = await app.state.model.get_workspace(wid_live)
    assert live_row["status"] == "stopped"


async def test_daemon_exit_stop_that_raises_contains_itself(client) -> None:
    """An exit stop raising an error the seam never names is
    contained too: the failure is logged, the other stops still
    land, and the raised workspace's row waits for the next
    daemon's scan."""
    http, app, stub = client
    wid_bad = await create_and_start(http, "ws-exit-bad")
    wid_good = await create_and_start(http, "ws-exit-good")
    raising = SelectiveShutdownStub()
    raising.statuses.update(stub.statuses)
    raising.raise_ids = {wid_bad}
    app.state.microvm = raising
    await stop_running_workspaces(app)
    good_row = await app.state.model.get_workspace(wid_good)
    assert good_row["status"] == "stopped"
    bad_row = await app.state.model.get_workspace(wid_bad)
    assert bad_row["status"] == "stopping"


async def test_lifespan_exit_stops_running_workspaces(tmp_path) -> None:
    """The api's own shutdown path runs the exit stop: the
    lifespan closing stops a running workspace's VM before the
    daemon leaves it to the unit's cgroup kill (#1278)."""
    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "exit.db",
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
            wid = await create_and_start(http, "ws-exit-wiring")
    assert ("shutdown", wid) in stub.calls


async def test_request_paths_publish_their_transitions(client) -> None:
    """#1019: every listing-affecting move a request makes is
    published — the create, the start's starting/running pair,
    the stop's stopping/stopped pair, a mounts set, and the
    removal — so attached clients re-read on the frames instead
    of a poll. The frames carry the id (and the name where one
    stands), the watcher's own shape."""
    http, app, _stub = client
    queue = app.state.hub.subscribe()
    try:
        created = await http.post(
            "/api/v1/workspaces",
            json={"kernel": "/k", "rootfs": "/r", "name": "pub"},
            headers=auth(),
        )
        assert created.status_code == 201, created.text
        wid = created.json()["id"]
        await http.post(f"/api/v1/workspaces/{wid}/start", headers=auth())
        await http.post(f"/api/v1/workspaces/{wid}/stop", headers=auth())
        await http.post(
            f"/api/v1/workspaces/{wid}/mounts",
            json={"mounts": []},
            headers=auth(),
        )
        await http.post(f"/api/v1/workspaces/{wid}/reset", headers=auth())
        await http.delete(f"/api/v1/workspaces/{wid}", headers=auth())
    finally:
        frames = []
        while not queue.empty():
            frames.append(json.loads(await queue.get()))
    seen = [
        (frame["event"], frame["data"])
        for frame in frames
        if str(frame["event"]).startswith("workspace.")
    ]
    assert seen == [
        ("workspace.created", {"id": wid, "name": "pub"}),
        ("workspace.status", {"id": wid, "status": "starting"}),
        ("workspace.status", {"id": wid, "status": "running"}),
        ("workspace.status", {"id": wid, "status": "stopping"}),
        ("workspace.status", {"id": wid, "status": "stopped"}),
        ("workspace.mounts", {"id": wid}),
        ("workspace.status", {"id": wid, "status": "created"}),
        ("workspace.removed", {"id": wid, "name": "pub"}),
    ]


async def test_a_failed_stop_publishes_the_restored_status(client) -> None:
    """#1019: a shutdown that fails restores the prior status and
    publishes it — a client that re-read on the stopping frame
    learns the move back from the frame, not from a poll."""
    http, app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-sfp", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    wid = created.json()["id"]
    await http.post(f"/api/v1/workspaces/{wid}/start", headers=auth())
    stub.fail_shutdown = True
    queue = app.state.hub.subscribe()
    try:
        refused = await http.post(
            f"/api/v1/workspaces/{wid}/stop", headers=auth()
        )
    finally:
        frames = []
        while not queue.empty():
            frames.append(json.loads(await queue.get()))
    assert refused.status_code == 503
    statuses = [
        frame["data"]["status"]
        for frame in frames
        if frame["event"] == "workspace.status"
    ]
    assert statuses == ["stopping", "running"]


async def test_overlapping_stops_heal_to_stopped(client) -> None:
    """Two stops in one window share one marker (#789 round 1):
    the second request's ``finally`` discards the id while the
    first shutdown still runs, so the watcher may publish a
    transient word mid-window — and the surviving request still
    lands ``stopped``, the row never wedging at ``stopping``. A
    failed second stop restores the ``stopping`` it read, the
    same restore a failed first stop gets."""
    http, app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-2x", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    wid = created.json()["id"]
    await http.post(f"/api/v1/workspaces/{wid}/start", headers=auth())

    class OverlapShutdownStub(StubMicrovm):
        """The first shutdown holds on a gate; the second raises —
        the overlapping windows, staged to order."""

        def __init__(self) -> None:
            super().__init__()
            self.gate = asyncio.Event()
            self.shutdowns = 0

        async def shutdown(
            self, workspace_id: str, timeout_s: float | None = None
        ) -> None:
            self.shutdowns += 1
            if self.shutdowns == 1:
                await self.gate.wait()
                await super().shutdown(workspace_id, timeout_s)
            else:
                raise MicrovmError("shutdown timed out")

    overlapped = OverlapShutdownStub()
    overlapped.statuses.update(stub.statuses)
    app.state.microvm = overlapped
    stop_a = asyncio.create_task(
        http.post(f"/api/v1/workspaces/{wid}/stop", headers=auth())
    )
    await wait_for_status(http, wid, "stopping")
    stop_b = asyncio.create_task(
        http.post(f"/api/v1/workspaces/{wid}/stop", headers=auth())
    )
    refused = await stop_b
    assert refused.status_code == 503
    # The failed second stop restored the stopping it read, and its
    # finally emptied the marker while the first stop still runs —
    # the window the watcher reconciles on its own (a transient
    # publish the surviving request's final write heals).
    assert (await app.state.model.get_workspace(wid))["status"] == "stopping"
    assert wid not in app.state.stopping_workspaces
    hub = app.state.hub
    assert (
        await scan_workspace(app, hub, {"id": wid, "status": "stopping"})
        is True
    )
    assert (await app.state.model.get_workspace(wid))["status"] == "running"
    overlapped.gate.set()
    reply = await stop_a
    assert reply.json() == {"id": wid, "status": "stopped"}
    settled = await wait_for_status(http, wid, "stopped")
    assert settled["status"] == "stopped"
    assert wid not in app.state.stopping_workspaces


async def test_resize_refuses_a_stopping_workspace(client) -> None:
    """A row mid-stop may keep a live volume attached, so the
    gates that read the status refuse it (#789): ``stopping`` is
    not in the free allow-list."""
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-sg", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    wid = created.json()["id"]
    await app.state.model.set_status(wid, "stopping")
    refused = await http.post(
        "/api/v1/workspaces/ws-sg/resize",
        json={"home_mib": 2048},
        headers=auth(),
    )
    assert refused.status_code == 409
    assert "stop it before resizing it" in refused.json()["detail"]


async def test_create_defaults_to_the_real_use_sizes(client) -> None:
    """A create that names neither memory nor /home size starts
    sized for real use (#276): 8192 MiB of memory and a 20480 MiB
    /home — both cheap at idle (lazily committed guest memory, a
    sparse volume)."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-def", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    assert created.json()["mem_mib"] == 8192
    assert created.json()["home_mib"] == 20480


async def test_create_accepts_the_new_name_field(client) -> None:
    """The #246 create shape: ``name`` is the label; the daemon
    mints the immutable id. The legacy ``id`` spelling means the
    same thing, and the two may be sent together only when they
    agree."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"name": "ws-new", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    assert created.json()["name"] == "ws-new"
    assert created.json()["id"]
    legacy = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-old-spelling", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert legacy.status_code == 201
    assert legacy.json()["name"] == "ws-old-spelling"
    agreeing = await http.post(
        "/api/v1/workspaces",
        json={
            "name": "ws-both",
            "id": "ws-both",
            "kernel": "/k",
            "rootfs": "/r",
        },
        headers=auth(),
    )
    assert agreeing.status_code == 201
    disagreeing = await http.post(
        "/api/v1/workspaces",
        json={
            "name": "ws-a",
            "id": "ws-b",
            "kernel": "/k",
            "rootfs": "/r",
        },
        headers=auth(),
    )
    assert disagreeing.status_code == 400
    assert "disagree" in disagreeing.json()["detail"]


async def test_a_create_captures_the_host_timezone(
    client, monkeypatch
) -> None:
    """The host's timezone rides the create (#633): a non-UTC
    host's zone lands on the row and on the spec the seam
    prepared, and a UTC (or unreadable) host lands None — the row
    a pre-#633 daemon would have written."""
    from msks.server.api import boot as boot_mod

    http, _app, stub = client
    monkeypatch.setattr(boot_mod, "host_timezone", lambda: "Europe/Berlin")
    created = await http.post(
        "/api/v1/workspaces",
        json={"name": "ws-tz", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    assert created.json()["timezone"] == "Europe/Berlin"
    assert stub.seen_specs[created.json()["id"]].timezone == "Europe/Berlin"
    monkeypatch.setattr(boot_mod, "host_timezone", lambda: None)
    utc = await http.post(
        "/api/v1/workspaces",
        json={"name": "ws-utc", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert utc.status_code == 201
    assert utc.json()["timezone"] is None


def test_host_timezone_reads_the_clock(tmp_path) -> None:
    """The capture (#633): the /etc/localtime symlink's resolved
    target under a zoneinfo root is the zone (either root, the
    relative form timedated writes included), a symlink that
    reads as nothing falls back to /etc/timezone's first line —
    except a UTC link, which is authoritative — and UTC spellings
    or anything that is not a zone name read as None, the
    nothing-that-rides value."""
    from msks.server.api.boot import (
        host_timezone,
        linked_zone,
        zone_name,
    )

    assert zone_name("Europe/Berlin") == "Europe/Berlin"
    assert zone_name("Etc/GMT+5") == "Etc/GMT+5"
    assert zone_name("UTC") is None
    assert zone_name("GMT") is None
    assert zone_name("Etc/GMT") is None
    assert zone_name("../etc/passwd") is None
    assert zone_name("'; rm -rf /") is None
    assert zone_name("") is None
    assert zone_name("trailing/") is None

    # The symlink read, either zoneinfo root, relative link
    # included (the localtime(5) form timedated writes).
    linked = tmp_path / "localtime"
    linked.symlink_to("/usr/share/zoneinfo/America/New_York")
    zone_file = tmp_path / "timezone"
    assert host_timezone(str(linked), str(zone_file)) == "America/New_York"
    zi = tmp_path / "zi"
    (zi / "Europe").mkdir(parents=True)
    (zi / "Europe" / "Berlin").touch()
    rel = tmp_path / "relative"
    rel.symlink_to("zi/Europe/Berlin")
    assert linked_zone(str(rel), roots=(f"{zi}/",)) == "Europe/Berlin"
    # A symlinked root — NixOS chains /etc/zoneinfo through
    # /etc/static into the store — reads the same as a real one.
    real = tmp_path / "real-zi"
    (real / "Asia").mkdir(parents=True)
    (real / "Asia" / "Tokyo").touch()
    static = tmp_path / "static-zi"
    static.symlink_to(real)
    chained = tmp_path / "chained-zi"
    chained.symlink_to(static)
    deep = tmp_path / "deep"
    deep.symlink_to(f"{chained}/Asia/Tokyo")
    assert linked_zone(str(deep), roots=(f"{chained}/",)) == "Asia/Tokyo"
    # The second root: a link under it reads the same as one under
    # the first (the loop walks the roots in order).
    zi2 = tmp_path / "zi2"
    (zi2 / "Asia").mkdir(parents=True)
    (zi2 / "Asia" / "Tokyo").touch()
    alt = tmp_path / "alt"
    alt.symlink_to(f"{zi2}/Asia/Tokyo")
    assert linked_zone(str(alt), roots=(f"{zi}/", f"{zi2}/")) == "Asia/Tokyo"

    # A UTC link is authoritative: the file fallback never
    # overrides the clock the link names.
    utc_link = tmp_path / "utc-link"
    utc_link.symlink_to("/usr/share/zoneinfo/Etc/UTC")
    zone_file.write_text("Europe/Berlin\n")
    assert host_timezone(str(utc_link), str(zone_file)) is None

    # A target outside both roots, one under a root that names no
    # valid zone, and a symlink loop: the read falls through to
    # the file fallback.
    zone_file.write_text("America/Detroit\n")
    odd = tmp_path / "odd"
    odd.symlink_to("/var/db/zoneinfo/Europe/Berlin")
    assert host_timezone(str(odd), str(zone_file)) == "America/Detroit"
    bad = tmp_path / "bad"
    bad.symlink_to("/usr/share/zoneinfo/../etc/passwd")
    assert host_timezone(str(bad), str(zone_file)) == "America/Detroit"
    loop = tmp_path / "loop"
    loop.symlink_to("loop")
    assert host_timezone(str(loop), str(zone_file)) == "America/Detroit"

    # A copied (non-symlink) localtime: the /etc/timezone fallback.
    copied = tmp_path / "copied"
    copied.write_text("TZif data")
    zone_file.write_text("Europe/Berlin\n")
    assert host_timezone(str(copied), str(zone_file)) == "Europe/Berlin"

    # Garbage in the fallback, and neither file at all.
    zone_file.write_text("../../etc/passwd\n")
    assert host_timezone(str(copied), str(zone_file)) is None
    assert (
        host_timezone(str(tmp_path / "gone-lt"), str(tmp_path / "gone-tz"))
        is None
    )


async def test_create_without_a_name_mints_an_id_only_workspace(
    client,
) -> None:
    """A nameless create (#246): the API accepts it, the row carries
    no label, and the id is the only reference."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    assert created.json()["name"] is None
    by_id = await http.get(f"/api/v1/workspaces/{wid}", headers=auth())
    assert by_id.status_code == 200
    # The minted id is 10 hex digits (5 random bytes) — path-safe by
    # construction and short enough to copy from a listing.
    assert len(wid) == 10
    assert all(ch in "0123456789abcdef" for ch in wid)


async def test_minted_id_rerolls_past_live_collisions(
    client, monkeypatch
) -> None:
    """The 10-hex mint re-rolls while a candidate already answers on
    the daemon (#246): a live workspace's id AND its name both block
    — ref resolution prefers the id, so a workspace named like
    another's id would be shadowed by it."""

    http, app, _stub = client
    await app.state.model.create_workspace(
        VmSpec(workspace_id="deadbeef01", kernel=Path("/k"), rootfs=Path("/r"))
    )
    await app.state.model.create_workspace(
        VmSpec(workspace_id="other", kernel=Path("/k"), rootfs=Path("/r")),
        name="cafe1234",
    )
    rolled = iter(("deadbeef01", "cafe1234", "0123abcd56"))
    monkeypatch.setattr(secrets_mod, "token_hex", lambda _: next(rolled))
    created = await http.post(
        "/api/v1/workspaces",
        json={"name": "fresh", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201, created.text
    assert created.json()["id"] == "0123abcd56"


async def test_recreated_name_is_a_new_instance(client) -> None:
    """The #246 acceptance: delete a workspace, create another under
    the same name, and nothing from the first instance is
    reachable or collideable — a different id, different artifact
    paths, and a key endpoint that stamps the new instance."""
    http, app, _stub = client
    from testkeys import mint

    _pem, public = mint("ed25519")
    state_dir = app.state.settings.vmm.state_dir
    first = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-again",
            "kernel": "/k",
            "rootfs": "/r",
            "ssh_pubkey": public,
        },
        headers=auth(),
    )
    assert first.status_code == 201
    first_id = first.json()["id"]
    first_key = (
        await http.get("/api/v1/workspaces/ws-again/ssh-key", headers=auth())
    ).json()
    # The disk epoch rides the identity (#697): the client rotates
    # its host-key cache when the daemon recreates the workspace's
    # overlay. A fresh create serves zero.
    assert first_key["disk_epoch"] == 0
    await http.delete("/api/v1/workspaces/ws-again", headers=auth())
    second = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-again",
            "kernel": "/k",
            "rootfs": "/r",
            "ssh_pubkey": public,
        },
        headers=auth(),
    )
    assert second.status_code == 201
    second_id = second.json()["id"]
    assert second_id != first_id
    assert second.json()["name"] == "ws-again"
    # Every keyed surface follows the id: the artifact directories
    # are distinct, and the key endpoint serves the second instance's
    # identity and stamp.
    assert (state_dir / "vms" / first_id) != (state_dir / "vms" / second_id)
    second_key = (
        await http.get("/api/v1/workspaces/ws-again/ssh-key", headers=auth())
    ).json()
    assert second_key["id"] == second_id
    assert second_key["created_at"] != first_key["created_at"]
    # One operator key across workspaces (#486): both instances
    # serve the same public half — the instance identity is the id
    # and the stamp, not the key.
    assert second_key["public_key"] == first_key["public_key"]
    assert second_key["public_key"].startswith("ssh-ed25519 ")


async def test_workspace_ref_resolution_prefers_the_id(client) -> None:
    """A workspace is addressable by id and by its unique name
    (#246); the id is the canonical answer in every response."""
    http, _app, _stub = client
    from testkeys import mint

    _pem, public = mint("ed25519")
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-ref",
            "kernel": "/k",
            "rootfs": "/r",
            "ssh_pubkey": public,
        },
        headers=auth(),
    )
    wid = created.json()["id"]
    by_name = await http.get("/api/v1/workspaces/ws-ref", headers=auth())
    by_id = await http.get(f"/api/v1/workspaces/{wid}", headers=auth())
    assert by_name.json() == by_id.json()
    assert by_name.json()["id"] == wid
    key = await http.get("/api/v1/workspaces/ws-ref/ssh-key", headers=auth())
    assert key.json()["id"] == wid
    assert key.json()["name"] == "ws-ref"


async def test_the_ssh_key_answer_is_exactly_the_seven_fields(client) -> None:
    """#499: the unread fields stay gone — the answer carries the
    id, name, public half, instance stamp, login user, disk
    epoch (#697), and seed epoch (#803) the client reads, and
    nothing else."""
    http, _app, _stub = client
    from testkeys import mint

    _private, public = mint("ed25519")
    await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-five",
            "kernel": "/k",
            "rootfs": "/r",
            "ssh_pubkey": f"{public} operator@laptop",
        },
        headers=auth(),
    )
    key = await http.get("/api/v1/workspaces/ws-five/ssh-key", headers=auth())
    assert key.status_code == 200
    assert set(key.json()) == {
        "id",
        "name",
        "public_key",
        "created_at",
        "user",
        "disk_epoch",
        "seed_epoch",
    }


async def test_a_keyless_create_seeds_no_key(client) -> None:
    """A create with no ssh_pubkey (#486: the client always sends
    one; a keyless create is a deliberate API call) stores no key
    on the row, builds no key into the seed, and the key endpoint
    answers the identity 404 — the workspace answers the console
    alone."""
    http, _app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-id", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    assert created.json()["ssh_pubkey"] is None
    wid = created.json()["id"]
    assert stub.seen_specs[wid].ssh_pubkey is None
    key = await http.get("/api/v1/workspaces/ws-id/ssh-key", headers=auth())
    assert key.status_code == 404
    assert "no ssh identity" in key.json()["detail"]


async def test_ssh_key_endpoint_auth_and_missing(client) -> None:
    """The key fetch is token-gated; a missing workspace and a
    pre-#111 row are different 404s."""
    http, app, _stub = client
    unauthorized = await http.get("/api/v1/workspaces/ws-x/ssh-key")
    assert unauthorized.status_code == 401
    absent = await http.get("/api/v1/workspaces/ghost/ssh-key", headers=auth())
    assert absent.status_code == 404
    assert "no such workspace" in absent.json()["detail"]
    # A row without an identity: identity 404, distinct detail.
    await app.state.model.create_workspace(
        VmSpec(workspace_id="ws-old", kernel=Path("/k"), rootfs=Path("/r"))
    )
    legacy = await http.get(
        "/api/v1/workspaces/ws-old/ssh-key", headers=auth()
    )
    assert legacy.status_code == 404
    assert "no ssh identity" in legacy.json()["detail"]


async def test_create_with_client_supplied_pubkey(client) -> None:
    """The create (#121, #486): the daemon validates the supplied
    public line, seeds and stores it annotated with its own provenance
    comment, and holds no private half — the key endpoint carries
    no private field at all (#497)."""
    from testkeys import mint

    http, _app, stub = client
    _private, public = mint("ed25519")
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-cm",
            "kernel": "/k",
            "rootfs": "/r",
            "ssh_pubkey": f"{public} operator@laptop",
        },
        headers=auth(),
    )
    assert created.status_code == 201
    row = created.json()
    # The caller's comment is replaced by the daemon's provenance
    # marker, exactly as the minted mode annotates its own lines.
    assert row["ssh_pubkey"].startswith("ssh-ed25519 ")
    assert row["ssh_pubkey"].endswith("msks-client:ws-cm")
    assert "operator@laptop" not in row["ssh_pubkey"]
    # The seed carries it (the spec the seam saw) and the row holds
    # no private half.
    assert stub.seen_specs[row["id"]].ssh_pubkey == row["ssh_pubkey"]
    key = await http.get("/api/v1/workspaces/ws-cm/ssh-key", headers=auth())
    assert key.status_code == 200
    body = key.json()
    assert "type" not in body  # gone with #499
    assert body["public_key"] == row["ssh_pubkey"]


async def test_create_accepts_any_supplied_pubkey_type(client) -> None:
    """A supplied line passes at any key type (#132): another ECDSA
    curve and a hardware-key label the daemon cannot mint both
    store, seed, and serve exactly like a mintable type — sshd is
    the authority on what it authenticates."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    http, _app, stub = client
    p384 = (
        ec.generate_private_key(ec.SECP384R1())
        .public_key()
        .public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        .decode()
    )
    sk = "sk-ssh-ed25519@openssh.com"
    sk_line = (
        f"{sk} "
        + base64.b64encode(
            len(sk).to_bytes(4, "big") + sk.encode() + b"rest"
        ).decode()
    )
    for index, line in enumerate((p384, sk_line)):
        wid = f"ws-any-{index}"
        created = await http.post(
            "/api/v1/workspaces",
            json={
                "id": wid,
                "kernel": "/k",
                "rootfs": "/r",
                "ssh_pubkey": f"{line} operator@laptop",
            },
            headers=auth(),
        )
        assert created.status_code == 201, created.json()
        assert created.json()["ssh_pubkey"].startswith(f"{line.split()[0]} ")
        assert created.json()["ssh_pubkey"].endswith(f"msks-client:{wid}")
        assert (
            stub.seen_specs[created.json()["id"]].ssh_pubkey
            == created.json()["ssh_pubkey"]
        )
        key = await http.get(
            f"/api/v1/workspaces/{wid}/ssh-key", headers=auth()
        )
        assert key.status_code == 200
        assert "private_key" not in key.json()


async def test_create_rejects_a_malformed_pubkey(client) -> None:
    """A supplied line that does not validate is a 400 before any
    artifact or row exists — the id stays free for a corrected
    create."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-bad",
            "kernel": "/k",
            "rootfs": "/r",
            "ssh_pubkey": "nonsense",
        },
        headers=auth(),
    )
    assert created.status_code == 400
    assert "public key line" in created.json()["detail"]
    missing = await http.get("/api/v1/workspaces/ws-bad", headers=auth())
    assert missing.status_code == 404


async def test_concurrent_same_id_creates_serialize(
    client, monkeypatch
) -> None:
    """Two concurrent creates of one id (#111): exactly one 201, the
    loser the honest 409 — and the winner's mint never interleaves
    with the loser's prepare, the pair (row, seed) comes from one
    racer. The stub's prepare records entry/exit so the test can pin
    the serialization, not just the outcome."""
    http, app, stub = client
    events: list[tuple[str, str]] = []

    async def traced_prepare(spec: VmSpec) -> None:
        events.append(("enter", spec.workspace_id))
        await asyncio.sleep(0.05)  # widen the window the lock closes
        events.append(("exit", spec.workspace_id))

    monkeypatch.setattr(stub, "prepare", traced_prepare)
    replies = await asyncio.gather(
        http.post(
            "/api/v1/workspaces",
            json={"id": "ws-race", "kernel": "/k", "rootfs": "/r"},
            headers=auth(),
        ),
        http.post(
            "/api/v1/workspaces",
            json={"id": "ws-race", "kernel": "/k", "rootfs": "/r"},
            headers=auth(),
        ),
    )
    codes = sorted(reply.status_code for reply in replies)
    assert codes == [201, 409]
    # Serialized: prepares alternate enter→exit — one racer's
    # mint→prepare→insert sequence never interleaves with the
    # other's (the corruption window the lock closes).
    kinds = [kind for kind, _ in events]
    assert kinds in (
        ["enter", "exit"],  # loser saw the row first: no prepare
        ["enter", "exit", "enter", "exit"],  # loser entered after the winner
    )
    # The winner's row exists and is addressable by the raced name.
    row = await http.get("/api/v1/workspaces/ws-race", headers=auth())
    assert row.status_code == 200


async def test_workspace_validation(client) -> None:
    http, _app, _stub = client
    bad = await http.post(
        "/api/v1/workspaces", json={"id": "x", "kernel": "/k"}, headers=auth()
    )
    # No rootfs and no catalog to resolve from: a semantic 400, not a
    # schema 422 (kernel/rootfs became optional with the image
    # catalog, #40).
    assert bad.status_code == 400
    assert "required" in bad.json()["detail"]


async def test_health_reports_the_booted_image(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon names the image it booted from (#160):
    the msksd.image pair off the kernel cmdline, None without one
    (a bare msksd, or a daemon predating the pair)."""
    http, _app, _stub = client
    cmdline = tmp_path / "cmdline"
    monkeypatch.setattr(api_mod, "CMDLINE", cmdline)

    cmdline.write_text(
        "console=ttyS0 root=/dev/vda ro "
        "msksd.image=/nix/store/x-msks-appliance\n"
    )
    body = (await http.get("/api/v1/health")).json()
    assert body["image"] == "/nix/store/x-msks-appliance"

    cmdline.write_text("console=ttyS0 root=/dev/vda ro\n")
    body = (await http.get("/api/v1/health")).json()
    assert body["image"] is None


async def test_microvm_error_maps_to_503(client) -> None:
    http, _app, stub = client
    await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-e", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )

    async def explode(spec):
        raise MicrovmError("boom")

    stub.launch = explode
    response = await http.post("/api/v1/workspaces/ws-e/start", headers=auth())
    assert response.status_code == 503
    assert response.json()["detail"] == "boom"


async def test_failed_start_leaves_the_row_startable(client) -> None:
    """A 503 start does not corrupt the row (#158): the workspace
    keeps its prior status -- ``stopped`` -- so the next client
    boot retries instead of meeting a status that matches neither
    the disk nor the VM.
    """
    http, _app, stub = client
    await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-f", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    await http.post("/api/v1/workspaces/ws-f/stop", headers=auth())
    row = await http.get("/api/v1/workspaces/ws-f", headers=auth())
    assert row.json()["status"] == "stopped"

    async def explode(spec):
        raise MicrovmError("boom")

    stub.launch = explode
    response = await http.post("/api/v1/workspaces/ws-f/start", headers=auth())
    assert response.status_code == 503
    row = await http.get("/api/v1/workspaces/ws-f", headers=auth())
    assert row.json()["status"] == "stopped"
    # The failed launch wrote no booted-sizes snapshot (#898): a
    # start that never booted reconciles nothing, and the row
    # keeps standing pending the way it did before the attempt.
    assert row.json()["sizes_pending"] is True


async def test_delete_falls_back_to_kill(client) -> None:
    http, _app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-k", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )

    async def wedged(workspace_id, timeout_s=None):
        raise MicrovmTimeoutError("wedged")

    stub.shutdown = wedged
    response = await http.delete("/api/v1/workspaces/ws-k", headers=auth())
    assert response.status_code == 200
    assert ("kill", created.json()["id"]) in stub.calls


async def test_create_race_maps_to_409(client, monkeypatch) -> None:
    http, app, stub = client

    async def lose(spec, **kwargs):
        raise IntegrityError("stmt", {}, Exception("unique"))

    monkeypatch.setattr(app.state.model, "create_workspace", lose)
    response = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-race", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert response.status_code == 409
    # The winner's row now owns whatever blank artifacts sit at the
    # id's paths — the loser cleans nothing (that would break the
    # row-exists-⇒-artifacts-exist invariant).
    assert not any(call[0] == "cleanup" for call in stub.calls)


async def test_create_race_after_prepare_answers_409(
    client, monkeypatch
) -> None:
    """A racer that won between the name pre-check and a
    strict-prepare refusal turns the 503 into the honest 409."""
    http, app, _stub = client
    name_checks = 0

    async def free_then_taken(name, caller):
        nonlocal name_checks
        name_checks += 1
        # The pre-check (free); the racer wins the name before the
        # prepare fails. The mint's candidate probe between them
        # reads get_workspace, kept unpatched-free below.
        return name_checks > 1

    async def always_none(ref, viewer=None):
        return None

    monkeypatch.setattr(app.state.model, "create_ref_blocked", free_then_taken)
    monkeypatch.setattr(app.state.model, "get_workspace", always_none)
    _stub.fail_prepare = True
    response = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-lost", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "workspace exists"


async def test_create_refuses_a_name_equal_to_a_live_id(client) -> None:
    """One ref namespace (#246): a name equal to a live workspace's
    id is refused at create — ref resolution prefers the id, so such
    a workspace would be silently shadowed (every command with its
    name aiming at the other workspace, rm included)."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "real", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    live_id = created.json()["id"]
    shadow = await http.post(
        "/api/v1/workspaces",
        json={"id": live_id, "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert shadow.status_code == 409
    assert shadow.json()["detail"] == "workspace exists"


def test_the_legacy_default_cmdline_follows_the_host_arch() -> None:
    """One console device per arch (#833): an aarch64 daemon's
    legacy default names ttyAMA0 — the PL011 UART its guest
    presents — and every other machine keeps ttyS0, so the
    default's console answers on both."""
    assert guest_console_device("aarch64") == "ttyAMA0"
    assert guest_console_device("x86_64") == "ttyS0"
    assert guest_console_device("riscv64") == "ttyS0"
    assert DEFAULT_CMDLINE == (
        f"console={guest_console_device(os.uname().machine)} root=/dev/vda rw"
    )


def test_the_default_cmdline_bakes_the_machines_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default bakes at import — VmSpec's field and the
    no-record create fallback — so a reload under an aarch64
    uname must carry ttyAMA0 into both. Without the pin, a
    literal console=ttyS0 default passes the suite on every
    x86_64 host: the exact regression #833 retires."""
    import collections
    import importlib

    import msks.server.api.boot as boot_mod
    import msks.spec.vm as vm_mod

    Uname = collections.namedtuple("Uname", "machine")
    monkeypatch.setattr(vm_mod.os, "uname", lambda: Uname("aarch64"))
    try:
        importlib.reload(vm_mod)
        importlib.reload(boot_mod)
        assert "console=ttyAMA0" in vm_mod.DEFAULT_CMDLINE
        assert (
            "ttyAMA0"
            in vm_mod.VmSpec(
                workspace_id="w", kernel=Path("/k"), rootfs=Path("/r")
            ).cmdline
        )
        assert "console=ttyAMA0" in boot_mod.default_cmdline(
            WorkspaceCreate(), None
        )
    finally:
        # restore the real machine's constants for the rest of
        # the suite: the bake is module state, process-wide, and
        # boot's from-import rebinds only on its own reload. The
        # reloads also rebind vm's dataclasses, so the
        # first-generation VmSpec this file from-imports no
        # longer matches reloaded instances by identity — compare
        # strings or fields across that boundary, never
        # instances. sys.modules keeps the third-generation
        # classes after this test — any later attribute-style
        # msks.spec.vm.VmSpec use would hold that generation.
        monkeypatch.undo()
        importlib.reload(vm_mod)
        importlib.reload(boot_mod)


async def test_prepare_failure_leaves_no_trace(client) -> None:
    """A refused create writes no row — and removes nothing (#14):
    a leftover artifact from a previous workspace of the id stays
    for the operator to clear by hand."""
    http, _app, stub = client
    stub.fail_prepare = True
    response = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-f", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert response.status_code == 503
    assert "prepare boom" in response.json()["detail"]
    assert ("cleanup", "ws-f") not in stub.calls
    gone = await http.get("/api/v1/workspaces/ws-f", headers=auth())
    assert gone.status_code == 404


async def test_create_records_requested_sizes(client) -> None:
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-s",
            "kernel": "/k",
            "rootfs": "/r",
            "root_mib": 512,
            "home_mib": 2048,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    row = created.json()
    assert (row["root_mib"], row["home_mib"]) == (512, 2048)


async def test_start_on_foreign_host_is_rejected(client) -> None:
    """Placement is a fact about the artifacts (#14): a start on the
    wrong host names where they live instead of booting empties."""
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-x", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    recorded_host = created.json()["host"]
    wid = created.json()["id"]
    app.state.settings.vmm.host_name = "some-other-host"
    response = await http.post("/api/v1/workspaces/ws-x/start", headers=auth())
    assert response.status_code == 409
    assert (
        f"home volume for workspace {wid} lives on host {recorded_host}"
        in response.json()["detail"]
    )
    # A pre-#14 row without a host is adopted: the artifacts are
    # wherever this daemon finds them.
    await app.state.model.delete_workspace("ws-x")
    await app.state.model.create_workspace(
        VmSpec(workspace_id="ws-x", kernel=Path("/k"), rootfs=Path("/r")),
        image_hash=None,
        host=None,
    )
    response = await http.post("/api/v1/workspaces/ws-x/start", headers=auth())
    assert response.status_code == 200


async def test_reset_stops_then_drops_overlay_only(client) -> None:
    http, _app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-r", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    wid = created.json()["id"]
    await http.post("/api/v1/workspaces/ws-r/start", headers=auth())
    response = await http.post("/api/v1/workspaces/ws-r/reset", headers=auth())
    assert response.status_code == 200
    assert response.json() == {"id": wid, "status": "created"}
    calls = stub.calls
    assert ("reset", wid) in calls
    # Reset stops the VM (the overlay is the running root device) and
    # removes none of the persistent data itself.
    assert calls.index(("shutdown", wid)) < calls.index(("reset", wid))
    assert ("cleanup", wid) not in calls


async def test_reset_falls_back_to_kill(client) -> None:
    http, _app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-w", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )

    async def wedged(workspace_id, timeout_s=None):
        raise MicrovmTimeoutError("wedged")

    stub.shutdown = wedged
    response = await http.post("/api/v1/workspaces/ws-w/reset", headers=auth())
    assert response.status_code == 200
    assert ("kill", created.json()["id"]) in stub.calls


async def test_reset_missing_workspace_is_404(client) -> None:
    http, _app, _stub = client
    response = await http.post(
        "/api/v1/workspaces/ghost/reset", headers=auth()
    )
    assert response.status_code == 404


async def test_reset_on_foreign_host_is_409(client) -> None:
    """The overlay lives on its owning host; resetting from another
    host must refuse instead of no-op'ing on this host's file and
    reporting a pristine root (#14)."""
    http, app, stub = client
    await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-foreign", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    app.state.settings.vmm.host_name = "elsewhere"
    response = await http.post(
        "/api/v1/workspaces/ws-foreign/reset", headers=auth()
    )
    assert response.status_code == 409
    assert "lives on host" in response.json()["detail"]
    assert ("reset", "ws-foreign") not in stub.calls


async def test_stop_on_foreign_host_is_409(client) -> None:
    """A stop that cannot reach the VMM must not mark it stopped."""
    http, app, stub = client
    await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-s", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    app.state.settings.vmm.host_name = "elsewhere"
    response = await http.post("/api/v1/workspaces/ws-s/stop", headers=auth())
    assert response.status_code == 409
    assert ("shutdown", "ws-s") not in stub.calls
    status = await http.get("/api/v1/workspaces/ws-s", headers=auth())
    assert status.json()["status"] != "stopped"


async def test_delete_on_foreign_host_is_409(client) -> None:
    """Deleting the row from a non-owning host would orphan a running
    VM — every route 404s without the row."""
    http, app, stub = client
    await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-d", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    app.state.settings.vmm.host_name = "elsewhere"
    response = await http.delete("/api/v1/workspaces/ws-d", headers=auth())
    assert response.status_code == 409
    assert ("cleanup", "ws-d") not in stub.calls
    still = await http.get("/api/v1/workspaces/ws-d", headers=auth())
    assert still.status_code == 200


async def test_image_pinned_by_workspace_artifacts(client) -> None:
    """An image with live workspaces cannot be removed (#14): the
    overlay backs it; deleting the workspace releases the pin."""
    # allow-deferred-import: module-scope would be circular
    # (test_imagestore imports TOKEN/StubMicrovm/auth from here).
    from test_imagestore import build_containerdisk

    http, app, _stub = client
    state_dir = app.state.settings.vmm.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    archive = state_dir / "ws-image.tar"
    build_containerdisk(archive)
    imported = await http.post(
        "/api/v1/images", json={"source": str(archive)}, headers=auth()
    )
    assert imported.status_code == 201, imported.text
    digest = imported.json()["hash"]
    created = await http.post(
        "/api/v1/workspaces", json={"id": "ws-img"}, headers=auth()
    )
    assert created.status_code == 201, created.text
    assert created.json()["image_hash"] == digest
    blocked = await http.delete(f"/api/v1/images/{digest}", headers=auth())
    assert blocked.status_code == 409
    assert created.json()["id"] in blocked.json()["detail"]
    deleted = await http.delete("/api/v1/workspaces/ws-img", headers=auth())
    assert deleted.status_code == 200
    released = await http.delete(f"/api/v1/images/{digest}", headers=auth())
    assert released.status_code == 200


async def import_named_images(http, state_dir: Path, entries) -> dict:
    """Import one archive per (name, version); ref → hash."""
    from test_imagestore import build_containerdisk

    state_dir.mkdir(parents=True, exist_ok=True)
    hashes = {}
    for name, version in entries:
        archive = state_dir / f"{name}.tar"
        build_containerdisk(archive, name=name, version=version)
        imported = await http.post(
            "/api/v1/images", json={"source": str(archive)}, headers=auth()
        )
        assert imported.status_code == 201, imported.text
        hashes[f"{name}:{version}"] = imported.json()["hash"]
    return hashes


async def test_default_designation_names_the_boot_image(client) -> None:
    """#270: POST /api/v1/images/default resolves the reference
    against the catalog, the next listing marks the designated row,
    and a bare create boots it; a miss and a malformed pin are named
    errors."""
    http, app, _stub = client
    state_dir = app.state.settings.vmm.state_dir
    hashes = await import_named_images(
        http, state_dir, (("one", "1"), ("two", "2"))
    )
    designated = await http.post(
        "/api/v1/images/default", json={"ref": "two:2"}, headers=auth()
    )
    assert designated.status_code == 200, designated.text
    assert designated.json()["ref"] == "two:2"
    assert designated.json()["hash"] == hashes["two:2"]
    listed = await http.get("/api/v1/images", headers=auth())
    flags = {
        f"{row['name']}:{row['version']}": row["default"]
        for row in listed.json()
    }
    assert flags == {"one:1": False, "two:2": True}
    created = await http.post(
        "/api/v1/workspaces", json={"id": "ws-default"}, headers=auth()
    )
    assert created.status_code == 201, created.text
    assert created.json()["image_hash"] == hashes["two:2"]
    missed = await http.post(
        "/api/v1/images/default", json={"ref": "three"}, headers=auth()
    )
    assert missed.status_code == 404
    assert missed.json()["detail"].startswith(f"{NO_SUCH_IMAGE_DETAIL} ")
    # The create route answers the same miss with the same prefix
    # (#1333): the client's workspace import matches it to bolt its
    # remediation hint on, so the daemon's detail is pinned to the
    # shared anchor here.
    refused = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-miss", "image": "three"},
        headers=auth(),
    )
    assert refused.status_code == 404
    assert refused.json()["detail"].startswith(f"{NO_SUCH_IMAGE_DETAIL} ")
    pinned = await http.post(
        "/api/v1/images/default", json={"ref": "two@zz"}, headers=auth()
    )
    assert pinned.status_code == 400
    assert "malformed image hash" in pinned.json()["detail"]


async def test_image_listing_carries_the_import_time(client) -> None:
    """#283: GET /api/v1/images stamps each row with its ``imported``
    moment (ISO 8601, UTC), and a cache whose stamp file is gone
    still reports the directory's mtime — not an empty field."""
    from datetime import datetime, timedelta

    from msks.imagestore import IMPORTED_STAMP

    http, app, _stub = client
    state_dir = app.state.settings.vmm.state_dir
    hashes = await import_named_images(http, state_dir, (("one", "1"),))
    listed = await http.get("/api/v1/images", headers=auth())
    row = listed.json()[0]
    assert row["imported"].endswith("+00:00")  # ISO 8601, UTC
    recent = datetime.now(UTC) - timedelta(hours=1)
    assert datetime.fromisoformat(row["imported"]) > recent
    # An entry that predates stamps answers the cache's mtime.
    (state_dir / "images" / hashes["one:1"] / IMPORTED_STAMP).unlink()
    relisted = await http.get("/api/v1/images", headers=auth())
    fallback = relisted.json()[0]["imported"]
    assert fallback.endswith("+00:00")
    assert datetime.fromisoformat(fallback) > recent


@pytest.mark.parametrize(
    "form", ["name:version", "bare name", "hash", "name@hash"]
)
async def test_default_designation_accepts_every_reference_form(
    client, form: str
) -> None:
    """#270: the endpoint resolves the same forms a create's image
    field takes."""
    http, app, _stub = client
    state_dir = app.state.settings.vmm.state_dir
    hashes = await import_named_images(http, state_dir, (("two", "2"),))
    digest = hashes["two:2"]
    ref = {
        "name:version": "two:2",
        "bare name": "two",
        "hash": digest,
        "name@hash": f"two@{digest}",
    }[form]
    designated = await http.post(
        "/api/v1/images/default", json={"ref": ref}, headers=auth()
    )
    assert designated.status_code == 200, designated.text
    assert designated.json()["hash"] == digest


async def test_default_unset_reports_the_fallback(client) -> None:
    """#270: DELETE /api/v1/images/default clears the designation;
    the answer reports the fallback a bare create now takes — none on
    a multi-image catalog (the create answers the named refusal),
    the sole entry once only one image remains."""
    http, app, _stub = client
    state_dir = app.state.settings.vmm.state_dir
    hashes = await import_named_images(
        http, state_dir, (("one", "1"), ("two", "2"))
    )
    cleared = await http.delete("/api/v1/images/default", headers=auth())
    assert cleared.status_code == 200
    assert cleared.json()["fallback"] is None
    refused = await http.post(
        "/api/v1/workspaces", json={"id": "ws-nodefault"}, headers=auth()
    )
    assert refused.status_code == 400
    assert "a default image" in refused.json()["detail"]
    removed = await http.delete(
        f"/api/v1/images/{hashes['one:1']}", headers=auth()
    )
    assert removed.status_code == 200
    cleared = await http.delete("/api/v1/images/default", headers=auth())
    fallback = cleared.json()["fallback"]
    assert fallback["hash"] == hashes["two:2"]
    assert fallback["ref"] == "two:2"
    created = await http.post(
        "/api/v1/workspaces", json={"id": "ws-sole"}, headers=auth()
    )
    assert created.status_code == 201, created.text
    assert created.json()["image_hash"] == hashes["two:2"]


async def test_default_designation_survives_a_restart(
    tmp_path: Path,
) -> None:
    """#270: the designation is the pointer file — a second daemon
    over the same state dir serves it, and a warm
    MSKSD_DEFAULT_IMAGE hit on another image leaves it alone (the
    fresh-import reclaim is the one startup path that moves it)."""
    state_dir = tmp_path / "vms"
    db_path = tmp_path / "restart.db"
    async with catalog_daemon(state_dir, db_path) as http:
        hashes = await import_named_images(
            http, state_dir, (("one", "1"), ("two", "2"))
        )
        designated = await http.post(
            "/api/v1/images/default", json={"ref": "two:2"}, headers=auth()
        )
        assert designated.status_code == 200, designated.text
    async with catalog_daemon(
        state_dir, db_path, default_image=str(state_dir / "one.tar")
    ) as http:
        listed = await http.get("/api/v1/images", headers=auth())
        flags = {
            f"{row['name']}:{row['version']}": row["default"]
            for row in listed.json()
        }
        assert flags == {"one:1": False, "two:2": True}
        created = await http.post(
            "/api/v1/workspaces", json={"id": "ws-restart"}, headers=auth()
        )
        assert created.status_code == 201, created.text
        assert created.json()["image_hash"] == hashes["two:2"]


async def test_default_designation_requires_a_token(client) -> None:
    """#270: the designation endpoints are token-gated."""
    http, _app, _stub = client
    posted = await http.post("/api/v1/images/default", json={"ref": "x"})
    assert posted.status_code in (401, 403)
    deleted = await http.delete("/api/v1/images/default")
    assert deleted.status_code in (401, 403)


async def test_delete_never_started_workspace(client) -> None:
    http, _app, _stub = client
    await http.post(
        "/api/v1/workspaces",
        json={"id": "never-started", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    response = await http.delete(
        "/api/v1/workspaces/never-started", headers=auth()
    )
    assert response.status_code == 200


async def test_create_records_egress(client) -> None:
    """Workspaces get egress by default (#52); "egress": false opts
    into the no-NIC posture."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-eg", "kernel": "/k", "rootfs": "/r", "egress": True},
        headers=auth(),
    )
    assert created.status_code == 201
    assert created.json()["egress"] is True
    fetched = await http.get("/api/v1/workspaces/ws-eg", headers=auth())
    assert fetched.json()["egress"] is True
    plain = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-plain", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert plain.json()["egress"] is True  # the default
    quiet = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-quiet",
            "kernel": "/k",
            "rootfs": "/r",
            "egress": False,
        },
        headers=auth(),
    )
    assert quiet.json()["egress"] is False


async def test_create_with_user_data_reaches_the_row(client) -> None:
    """user_data (#41) rides the create into the row and the seam's
    spec: the payload is echoed verbatim and prepared for boot."""
    http, _app, stub = client
    payload = "#!/bin/sh\necho seeded > /root/stamp\n"
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-ud",
            "kernel": "/k",
            "rootfs": "/r",
            "user_data": payload,
        },
        headers=auth(),
    )
    assert created.status_code == 201, created.text
    assert created.json()["user_data"] == payload
    assert stub.seen_specs[created.json()["id"]].user_data == payload
    fetched = await http.get("/api/v1/workspaces/ws-ud", headers=auth())
    assert fetched.json()["user_data"] == payload


async def test_create_with_user_reaches_the_row_and_spec(client) -> None:
    """The login user (#248) rides the create into the row and the
    seam's spec — the spec is what the seed builds from, so the
    account reaches the guest's first boot — and the key endpoint
    serves it back as the client's default login."""
    http, _app, stub = client
    from testkeys import mint

    _pem, public = mint("ed25519")
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-u",
            "kernel": "/k",
            "rootfs": "/r",
            "user": "alice",
            "ssh_pubkey": public,
        },
        headers=auth(),
    )
    assert created.status_code == 201, created.text
    assert created.json()["login_user"] == "alice"
    assert stub.seen_specs[created.json()["id"]].login_user == "alice"
    key = await http.get("/api/v1/workspaces/ws-u/ssh-key", headers=auth())
    assert key.status_code == 200
    assert key.json()["user"] == "alice"


async def test_create_rejects_a_login_name_off_the_charset(client) -> None:
    """A user the guest could never carry is a named 422 at create
    — not a first-boot surprise. The crafted shapes pin the guard
    the charset exists for: a quote-bearing name must never reach
    the seed script's quoted assignment."""
    http, _app, _stub = client
    for bad in (
        "Alice",
        "alice'; rm -rf /; '",
        'alice\nprintf "pwned"',
        "alice ",
        "x" * 33,
    ):
        created = await http.post(
            "/api/v1/workspaces",
            json={"id": "ws-bad", "kernel": "/k", "rootfs": "/r", "user": bad},
            headers=auth(),
        )
        assert created.status_code == 422, bad


async def test_ssh_key_serves_null_user_for_old_rows(client) -> None:
    """A pre-#248 row answers null for its login user — the client
    dials root (#500) — and the identity it carries stays the
    public half alone (#497 — no private half is held for any row,
    old or new)."""
    http, app, _stub = client
    await app.state.model.create_workspace(
        VmSpec(
            workspace_id="ws-old",
            kernel=Path("/k"),
            rootfs=Path("/r"),
            ssh_pubkey="ssh-ed25519 AAAA msksd:ws-old",
        ),
    )
    row = await app.state.model.get_workspace("ws-old")
    assert row["login_user"] is None
    key = await http.get("/api/v1/workspaces/ws-old/ssh-key", headers=auth())
    assert key.status_code == 200
    # No shim (#500): a pre-#248 row answers null; the client
    # dials root for it, and the guest's msks account stays
    # reachable by name.
    assert key.json()["user"] is None


async def test_create_rejects_empty_user_data(client) -> None:
    http, _app, _stub = client
    empty = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-ud",
            "kernel": "/k",
            "rootfs": "/r",
            "user_data": "  \n",
        },
        headers=auth(),
    )
    assert empty.status_code == 400
    assert "user_data is empty" in empty.json()["detail"]
    oversized = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-ud",
            "kernel": "/k",
            "rootfs": "/r",
            "user_data": "x" * 65537,
        },
        headers=auth(),
    )
    assert oversized.status_code == 422


async def test_create_accepts_both_payload_forms(client) -> None:
    """cloud-init runs #! scripts and cloud-config documents alike
    (#41); an image declares its provisioner for the operator, and
    create accepts both forms for a declared image and an undeclared
    one alike (explicit-artifact boots have no manifest at all)."""
    # allow-deferred-import: module-scope would be circular
    # (test_imagestore imports TOKEN/StubMicrovm/auth from here).
    import json

    from test_imagestore import build_containerdisk

    http, app, _stub = client
    state_dir = app.state.settings.vmm.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": 2,
        "name": "img-cloud",
        "version": "1.0",
        "cmdline": "console=ttyS0 root=/dev/vda ro",
        "capabilities": {"provisioner": "cloud-init"},
    }
    archive = state_dir / "img-cloud.tar"
    build_containerdisk(
        archive,
        schema=False,
        members={
            "boot/vmlinuz": b"kernel-bytes",
            "boot/initrd.img": b"initrd-bytes",
            "disk/rootfs.ext4": b"rootfs-bytes",
            "disk/image.json": json.dumps(manifest).encode(),
        },
    )
    imported = await http.post(
        "/api/v1/images", json={"source": str(archive)}, headers=auth()
    )
    assert imported.status_code == 201, imported.text
    listed = await http.get("/api/v1/images", headers=auth())
    assert listed.json()[0]["provisioner"] == "cloud-init"

    cloud_config = "#cloud-config\npackages: []\n"
    for wid, body_extra in (
        ("ws-cc", {"image": "img-cloud", "user_data": cloud_config}),
        ("ws-sh", {"image": "img-cloud", "user_data": "#!/bin/sh\n"}),
        # No manifest, no declaration: the same acceptance (msksd
        # cannot police a foreign guest's consumer).
        (
            "ws-bare",
            {"kernel": "/k", "rootfs": "/r", "user_data": cloud_config},
        ),
    ):
        created = await http.post(
            "/api/v1/workspaces",
            json={"id": wid, **body_extra},
            headers=auth(),
        )
        assert created.status_code == 201, created.text
        assert created.json()["user_data"] == body_extra["user_data"]


async def test_workspace_mutation_is_refused_with_a_named_error(
    client,
) -> None:
    """user_data is create-time (#41): PUT/PATCH answer a 405 that
    says what to do instead, and an unknown id still 404s."""
    http, _app, _stub = client
    await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-fix", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    for method in ("put", "patch"):
        response = await getattr(http, method)(
            "/api/v1/workspaces/ws-fix",
            json={"user_data": "#!/bin/sh\ntrue\n"},
            headers=auth(),
        )
        assert response.status_code == 405
        assert "delete the workspace and recreate" in response.json()["detail"]
    missing = await http.patch(
        "/api/v1/workspaces/ghost", json={"cpus": 4}, headers=auth()
    )
    assert missing.status_code == 404


async def test_create_defaults_report_the_settings_sizes(client) -> None:
    """GET /api/v1/create-defaults names the root/home sizes a
    create lands on when its body leaves them unset — the settings'
    values, so a configured daemon hints its own defaults."""
    http, app, _stub = client
    reply = await http.get("/api/v1/create-defaults", headers=auth())
    assert reply.status_code == 200
    assert reply.json() == {
        "root_mib": app.state.settings.vmm.root_mib,
        "home_mib": app.state.settings.vmm.home_mib,
    }


async def test_storage_report_lists_consumers(client) -> None:
    """GET /api/v1/storage names the budget, every workspace's cost
    against its ceilings, and the catalog's (#184) — each image with
    its import time beside its cost (#186)."""
    http, app, _stub = client
    state_dir = app.state.settings.vmm.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-st", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    report = await http.get("/api/v1/storage", headers=auth())
    assert report.status_code == 200
    body = report.json()
    assert body["state"]["pressure"] in ("ok", "warn", "critical", "unknown")
    assert body["state"]["total"] >= 0
    assert (
        body["state"]["floor_mib"] == app.state.settings.vmm.storage_floor_mib
    )
    assert body["state"]["warn_pct"] == app.state.settings.vmm.storage_warn_pct
    ws = next(row for row in body["workspaces"] if row["name"] == "ws-st")
    assert ws["id"] == created.json()["id"]
    assert ws["root_mib"] == app.state.settings.vmm.root_mib
    assert ws["home_mib"] == app.state.settings.vmm.home_mib
    assert isinstance(ws["root_bytes"], int)
    assert isinstance(ws["home_bytes"], int)
    assert body["images"] == []
    # A catalog entry carries its import time (#186): an ISO-8601
    # moment an aware parser reads back.
    from datetime import datetime

    from test_imagestore import build_containerdisk

    archive = state_dir / "ws-storage.tar"
    build_containerdisk(archive)
    imported = await http.post(
        "/api/v1/images", json={"source": str(archive)}, headers=auth()
    )
    assert imported.status_code == 201, imported.text
    report = await http.get("/api/v1/storage", headers=auth())
    entry = report.json()["images"][0]
    when = datetime.fromisoformat(entry["imported"])
    assert when.tzinfo is not None


async def test_storage_report_requires_a_token(client) -> None:
    http, _app, _stub = client
    refused = await http.get("/api/v1/storage")
    assert refused.status_code in (401, 403)


async def test_create_refused_below_the_storage_floor(
    client, monkeypatch
) -> None:
    """A state disk at critical pressure answers a named 507 (#184)
    instead of accepting a create whose artifacts would wedge it."""
    http, app, _stub = client
    app.state.settings.vmm.state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        app.state.settings.vmm,
        "storage_floor_mib",
        (1 << 50) // (1024 * 1024),
    )
    refused = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-full", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert refused.status_code == 507
    detail = refused.json()["detail"]
    assert "MSKSD_STORAGE_FLOOR_MIB" in detail
    assert "state disk" in detail
    # Nothing was created and nothing was left behind.
    listed = await http.get("/api/v1/workspaces", headers=auth())
    assert listed.json() == []


async def test_a_vm_hosted_daemon_names_the_grow_command(
    client, monkeypatch
) -> None:
    """#721: the same 507 on a prefix-mode daemon (the Lima/macOS
    host) carries the Mac's grow command — the daemon knows its
    host shape through the mount settings."""
    http, app, _stub = client
    app.state.settings.vmm.state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        app.state.settings.mounts, "host_mode", HOST_MODE_PREFIX
    )
    monkeypatch.setattr(
        app.state.settings.vmm,
        "storage_floor_mib",
        (1 << 50) // (1024 * 1024),
    )
    refused = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-full", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert refused.status_code == 507
    assert "msks-setup-macos-host --disk" in refused.json()["detail"]


async def test_image_import_refused_below_the_storage_floor(
    client, monkeypatch
) -> None:
    """An image import copies a whole archive and unpacks its cache:
    the floor refuses it with the same named 507 as a create."""
    http, app, _stub = client
    app.state.settings.vmm.state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        app.state.settings.vmm,
        "storage_floor_mib",
        (1 << 50) // (1024 * 1024),
    )
    refused = await http.post(
        "/api/v1/images", json={"source": "/x.tar"}, headers=auth()
    )
    assert refused.status_code == 507
    assert "before importing images" in refused.json()["detail"]


async def test_home_import_refused_below_the_storage_floor(
    client, monkeypatch
) -> None:
    """A home-volume import streams a whole volume at the state disk:
    the floor refuses it before the body installs anything."""
    http, app, _stub = client
    app.state.settings.vmm.state_dir.mkdir(parents=True, exist_ok=True)
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-home-floor", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    monkeypatch.setattr(
        app.state.settings.vmm,
        "storage_floor_mib",
        (1 << 50) // (1024 * 1024),
    )
    refused = await http.put(
        "/api/v1/workspaces/ws-home-floor/home",
        content=b"\x53\xef",
        headers=auth(),
    )
    assert refused.status_code == 507
    assert "before importing a home volume" in refused.json()["detail"]


@realtools
async def test_home_import_refused_below_the_home_floor(client) -> None:
    """The home floor holds at the import path too (#1429): a body
    that lands a volume below the skeleton floor is a named client
    refusal before the atomic install, so the workspace keeps its
    existing volume — an imported home too small for the first
    boot's skeleton copies is the exact failure the create and
    resize gates prevent, and the byte stream is the third door
    the same floor must close."""
    http, app, _stub = client
    app.state.settings.vmm.state_dir.mkdir(parents=True, exist_ok=True)
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-home-small", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_volume(app, wid, 64)
    volume = app.state.settings.vmm.state_dir / "volumes" / f"{wid}.ext4"
    body = volume.read_bytes()
    refused = await http.put(
        f"/api/v1/workspaces/{wid}/home",
        content=body,
        headers=auth(),
    )
    assert refused.status_code == 400
    assert "skeleton copies" in refused.json()["detail"]
    # The refused import installed nothing: the volume it found is
    # the volume that stays.
    assert volume.stat().st_size == 64 * 1024 * 1024


async def test_image_import_refused_by_incoming_size(
    client, monkeypatch, tmp_path
) -> None:
    """Free space above the floor still refuses an import whose
    incoming bytes cannot fit: the archive is counted twice (the
    retained copy plus its unpacked cache)."""

    from msks import storage

    http, app, _stub = client
    app.state.settings.vmm.state_dir.mkdir(parents=True, exist_ok=True)
    archive = tmp_path / "big.tar"
    with archive.open("wb") as handle:
        handle.truncate(100 * 1024 * 1024)  # sparse: only st_size matters
    # floor_refusal reads the probe from its defining module, so
    # the patch lands on storage's own name.
    monkeypatch.setattr(
        storage,
        "state_usage",
        lambda path: {
            "total": 40 * 1024**3,
            "used": int(39.4 * 1024**3),
            "free": 600 * 1024**2,
        },
    )
    # 600 MiB free clears the 512 MiB floor, but the import needs
    # 512 + 2x100 = 712 MiB: the named 507 names the incoming bytes.
    refused = await http.post(
        "/api/v1/images", json={"source": str(archive)}, headers=auth()
    )
    assert refused.status_code == 507
    assert "incoming bytes" in refused.json()["detail"]


async def test_home_import_refused_by_content_length(
    client, monkeypatch
) -> None:
    """A sized upload is admitted only when free space covers the
    floor plus the body's bytes."""

    from msks import storage

    http, app, _stub = client
    app.state.settings.vmm.state_dir.mkdir(parents=True, exist_ok=True)
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-cl", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    # The sized-upload admission runs floor_refusal, which reads
    # the probe from storage's own namespace.
    monkeypatch.setattr(
        storage,
        "state_usage",
        lambda path: {
            "total": 40 * 1024**3,
            "used": int(39.4 * 1024**3),
            "free": 600 * 1024**2,
        },
    )
    # 600 MiB free clears the 512 MiB floor; the 100 MiB body's
    # Content-Length does not fit above it.
    refused = await http.put(
        "/api/v1/workspaces/ws-cl/home",
        content=b"x" * (100 * 1024 * 1024),
        headers=auth(),
    )
    assert refused.status_code == 507
    assert "incoming bytes" in refused.json()["detail"]


async def plant_volume(app, workspace_id: str, mib: int) -> None:
    """A genuinely formatted home volume under the state dir."""
    import subprocess as sp

    home = (
        app.state.settings.vmm.state_dir / "volumes" / f"{workspace_id}.ext4"
    )
    home.parent.mkdir(parents=True, exist_ok=True)
    with home.open("wb") as handle:
        handle.truncate(mib * 1024 * 1024)
    sp.run(["mkfs.ext4", "-q", "-F", "-L", "msks-home", str(home)], check=True)


async def plant_raw_volume(app, workspace_id: str, mib: int) -> None:
    """A home-volume file with no filesystem in it: the resize
    route's stubbed-tool and error-mapping tests need only the
    file at its size, so they plant raw — the mkfs is this host's
    to have or lack (#691), and these tests run everywhere."""
    home = (
        app.state.settings.vmm.state_dir / "volumes" / f"{workspace_id}.ext4"
    )
    home.parent.mkdir(parents=True, exist_ok=True)
    with home.open("wb") as handle:
        handle.truncate(mib * 1024 * 1024)


async def plant_qcow2(app, workspace_id: str, mib: int) -> None:
    """A genuinely formatted qcow2 overlay under the state dir."""
    import subprocess as sp

    overlay = (
        app.state.settings.vmm.state_dir / "vms" / workspace_id / "root.qcow2"
    )
    overlay.parent.mkdir(parents=True, exist_ok=True)
    sp.run(
        ["qemu-img", "create", "-f", "qcow2", str(overlay), f"{mib}M"],
        check=True,
    )


@realtools
async def test_resize_grows_the_home_volume(client) -> None:
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-rs", "kernel": "/k", "rootfs": "/r", "home_mib": 2048},
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_volume(app, wid, 64)
    resized = await http.post(
        "/api/v1/workspaces/ws-rs/resize",
        json={"home_mib": 4096},
        headers=auth(),
    )
    assert resized.status_code == 200
    body = resized.json()
    assert body["home_mib"] == 4096
    volume = app.state.settings.vmm.state_dir / "volumes" / f"{wid}.ext4"
    assert volume.stat().st_size == 4096 * 1024 * 1024


@realtools
async def test_resize_shrinks_the_home_volume(client) -> None:
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-sh", "kernel": "/k", "rootfs": "/r", "home_mib": 4096},
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_volume(app, wid, 4096)
    resized = await http.post(
        "/api/v1/workspaces/ws-sh/resize",
        json={"home_mib": 2048},
        headers=auth(),
    )
    assert resized.status_code == 200
    volume = app.state.settings.vmm.state_dir / "volumes" / f"{wid}.ext4"
    assert volume.stat().st_size == 2048 * 1024 * 1024


async def test_resize_grows_the_overlay(client) -> None:
    import json as json_mod
    import subprocess as sp

    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-ov", "kernel": "/k", "rootfs": "/r", "root_mib": 256},
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_qcow2(app, wid, 256)
    resized = await http.post(
        "/api/v1/workspaces/ws-ov/resize",
        json={"root_mib": 512},
        headers=auth(),
    )
    assert resized.status_code == 200
    assert resized.json()["root_mib"] == 512
    overlay = app.state.settings.vmm.state_dir / "vms" / wid / "root.qcow2"
    info = sp.run(
        ["qemu-img", "info", "--output=json", str(overlay)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json_mod.loads(info.stdout)["virtual-size"] == 512 * 1024 * 1024


async def test_resize_refuses_a_running_workspace(client) -> None:
    http, app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-run", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await app.state.model.set_status(wid, "running")
    refused = await http.post(
        "/api/v1/workspaces/ws-run/resize",
        json={"cpus": 4},
        headers=auth(),
    )
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert "stop it before resizing it" in detail
    # The status refusal's own scope: the placement refusal the
    # host_mismatch guard answers does say "home volume", and it
    # is a fact about the workspace, not a claim about the request.
    assert "home volume" not in detail


async def test_resize_seam_refusal_names_the_resize(client) -> None:
    """The live seam's truth-guard carries the resize's own
    wording (#1319): a row that reads stopped while the VMM still
    holds the VM refuses, and the refusal says "resizing it" — not
    the home-volume move the export/import endpoints name."""
    http, app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-cpu", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await app.state.model.set_status(wid, "stopped")
    stub.statuses[wid] = VmStatus.RUNNING
    seam_refused = await http.post(
        "/api/v1/workspaces/ws-cpu/resize",
        json={"cpus": 4},
        headers=auth(),
    )
    assert seam_refused.status_code == 409
    assert "stop it before resizing it" in seam_refused.json()["detail"]


async def test_resize_refuses_overlay_shrink(client) -> None:
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-nos",
            "kernel": "/k",
            "rootfs": "/r",
            "root_mib": 512,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_qcow2(app, wid, 512)
    refused = await http.post(
        "/api/v1/workspaces/ws-nos/resize",
        json={"root_mib": 256},
        headers=auth(),
    )
    assert refused.status_code == 400
    assert "only grows" in refused.json()["detail"]


async def test_resize_is_idempotent_on_identical_sizes(client) -> None:
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-noop", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    empty = await http.post(
        "/api/v1/workspaces/ws-noop/resize", json={}, headers=auth()
    )
    assert empty.status_code == 400
    assert "nothing to resize" in empty.json()["detail"]
    await plant_raw_volume(app, wid, 2048)
    same = await http.post(
        "/api/v1/workspaces/ws-noop/resize",
        json={"home_mib": 2048},
        headers=auth(),
    )
    assert same.status_code == 200
    assert same.json()["changes"] == []
    assert same.json()["home_mib"] == 2048


async def test_resize_without_a_volume_updates_the_row(client) -> None:
    """The heal contract: a missing volume means the next start
    rebuilds a blank one at the new size — the row is the truth."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-heal",
            "kernel": "/k",
            "rootfs": "/r",
            "home_mib": 2048,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    resized = await http.post(
        "/api/v1/workspaces/ws-heal/resize",
        json={"home_mib": 2048},
        headers=auth(),
    )
    assert resized.status_code == 200
    assert resized.json()["home_mib"] == 2048


async def test_resize_maps_a_refused_shrink_to_409(client, tmp_path) -> None:
    """resize2fs's refusal (an fs too full) reaches the caller as a
    named 409 with the remediation spelled out. The volume plants
    raw and the check's e2fsck is an always-clean stub: the subject
    is the refusal's mapping, not either tool's answer."""
    http, app, _stub = client
    failing = tmp_path / "resize2fs"
    failing.write_text("#!/bin/sh\necho 'new size too small' >&2\nexit 1\n")
    failing.chmod(0o755)
    app.state.settings.vmm.resize2fs = str(failing)
    app.state.settings.vmm.e2fsck = str(write_e2fsck_stub(tmp_path))
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-full",
            "kernel": "/k",
            "rootfs": "/r",
            "home_mib": 4096,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_raw_volume(app, wid, 4096)
    refused = await http.post(
        "/api/v1/workspaces/ws-full/resize",
        json={"home_mib": 2048},
        headers=auth(),
    )
    assert refused.status_code == 409
    assert "the shrink refused" in refused.json()["detail"]
    assert "shrink less" in refused.json()["detail"]


async def test_resize_root_without_an_overlay_updates_the_row(client) -> None:
    """The heal contract for the overlay: a missing file means the
    next start builds it at the new size — the row is the truth."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-nov", "kernel": "/k", "rootfs": "/r", "root_mib": 256},
        headers=auth(),
    )
    assert created.status_code == 201
    resized = await http.post(
        "/api/v1/workspaces/ws-nov/resize",
        json={"root_mib": 512},
        headers=auth(),
    )
    assert resized.status_code == 200
    assert resized.json()["root_mib"] == 512


async def test_resize_names_a_vanished_row(client, monkeypatch) -> None:
    """A row that vanishes under the move-lock answers 404, not a
    None crash."""
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-gone",
            "kernel": "/k",
            "rootfs": "/r",
            "home_mib": 2048,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    real_get = app.state.model.get_workspace
    calls = {"n": 0}

    async def vanishing(workspace_id, viewer=None):
        # The guard calls see the row; the final read answers None —
        # the delete won the race between them.
        calls["n"] += 1
        if calls["n"] > 2:
            return None
        return await real_get(workspace_id, viewer=viewer)

    monkeypatch.setattr(app.state.model, "get_workspace", vanishing)
    resized = await http.post(
        "/api/v1/workspaces/ws-gone/resize",
        json={"home_mib": 2048},
        headers=auth(),
    )
    assert resized.status_code == 404


async def test_resize_refuses_below_the_overlays_virtual_size(client) -> None:
    """The file is the truth, not the row: create clamps the overlay
    to the base image's size, so a request above the row can still be
    below the overlay — answer the grow-only 400, not a qemu-img 503
    (#187 review)."""
    import subprocess as sp

    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-clamp",
            "kernel": "/k",
            "rootfs": "/r",
            "root_mib": 256,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    overlay = app.state.settings.vmm.state_dir / "vms" / wid / "root.qcow2"
    overlay.parent.mkdir(parents=True, exist_ok=True)
    sp.run(
        ["qemu-img", "create", "-f", "qcow2", str(overlay), "512M"],
        check=True,
    )
    refused = await http.post(
        "/api/v1/workspaces/ws-clamp/resize",
        json={"root_mib": 384},
        headers=auth(),
    )
    assert refused.status_code == 400
    assert "512 MiB" in refused.json()["detail"]
    assert "only grows" in refused.json()["detail"]


async def test_resize_combined_failure_leaves_nothing_moved(client) -> None:
    """The overlay grow runs first: its failure strands no half-moved
    home side, and the row keeps its old sizes. The volume plants
    raw — the home tools never run when the overlay side fails
    first."""
    http, app, _stub = client
    failing_qemu = app.state.settings.vmm.state_dir / "qemu-img-fail"
    failing_qemu.parent.mkdir(parents=True, exist_ok=True)
    failing_qemu.write_text("#!/bin/sh\nexit 1\n")
    failing_qemu.chmod(0o755)
    app.state.settings.vmm.qemu_img = str(failing_qemu)
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-combined",
            "kernel": "/k",
            "rootfs": "/r",
            "root_mib": 256,
            "home_mib": 2048,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_raw_volume(app, wid, 64)
    overlay = app.state.settings.vmm.state_dir / "vms" / wid / "root.qcow2"
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_bytes(b"")
    failed = await http.post(
        "/api/v1/workspaces/ws-combined/resize",
        json={"root_mib": 512, "home_mib": 2048},
        headers=auth(),
    )
    assert failed.status_code == 503
    row = await app.state.model.get_workspace(wid)
    assert row["root_mib"] == 256
    assert row["home_mib"] == 2048
    volume = app.state.settings.vmm.state_dir / "volumes" / f"{wid}.ext4"
    assert volume.stat().st_size == 64 * 1024 * 1024


async def test_resize_refuses_a_foreign_host(client, monkeypatch) -> None:
    """The placement refusal every artifact route shares: artifacts
    on another host never move from here."""
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-foreign",
            "kernel": "/k",
            "rootfs": "/r",
            "home_mib": 2048,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    monkeypatch.setattr(app.state.settings.vmm, "host_name", "hv-elsewhere")
    refused = await http.post(
        "/api/v1/workspaces/ws-foreign/resize",
        json={"home_mib": 2048},
        headers=auth(),
    )
    assert refused.status_code == 409
    assert "lives on host" in refused.json()["detail"]


async def test_resize_refuses_a_corrupt_overlay(client) -> None:
    """A zero-length or garbage overlay probes as raw/0 bytes — a
    grow would silently truncate garbage into a false 200. The route
    names the corrupt file as the 503 it is (#187 review round 2)."""
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-corrupt",
            "kernel": "/k",
            "rootfs": "/r",
            "root_mib": 256,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    overlay = app.state.settings.vmm.state_dir / "vms" / wid / "root.qcow2"
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_bytes(b"")
    refused = await http.post(
        "/api/v1/workspaces/ws-corrupt/resize",
        json={"root_mib": 512},
        headers=auth(),
    )
    assert refused.status_code == 503
    assert "not a readable qcow2" in refused.json()["detail"]


async def test_resize_maps_an_e2fsck_operational_failure_to_503(
    client, tmp_path
) -> None:
    """e2fsck exit 8 (operational error) is a daemon fault even on a
    row-classified shrink: it keeps its 503, never the client-fixable
    409 (#187 review round 2). The volume plants raw — the check's
    stub never reads it, and the move never runs."""
    http, app, _stub = client
    e2fsck = tmp_path / "e2fsck8"
    e2fsck.write_text("#!/bin/sh\necho 'I/O error' >&2\nexit 8\n")
    e2fsck.chmod(0o755)
    app.state.settings.vmm.e2fsck = str(e2fsck)
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-op",
            "kernel": "/k",
            "rootfs": "/r",
            "home_mib": 4096,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_raw_volume(app, wid, 4096)
    failed = await http.post(
        "/api/v1/workspaces/ws-op/resize",
        json={"home_mib": 2048},
        headers=auth(),
    )
    assert failed.status_code == 503
    assert "e2fsck" in failed.json()["detail"]
    assert "free data" not in failed.json()["detail"]


async def test_resize_maps_a_grow_failure_to_503(client, tmp_path) -> None:
    """A grow-direction tool failure stays the daemon's 503 (the
    client-fixable 409 belongs to executed shrinks alone). The
    volume plants raw and the check's e2fsck is an always-clean
    stub: only the failing move is under test."""
    http, app, _stub = client
    failing = tmp_path / "resize2fs"
    failing.write_text("#!/bin/sh\necho 'no room' >&2\nexit 1\n")
    failing.chmod(0o755)
    app.state.settings.vmm.resize2fs = str(failing)
    app.state.settings.vmm.e2fsck = str(write_e2fsck_stub(tmp_path))
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-grow",
            "kernel": "/k",
            "rootfs": "/r",
            "home_mib": 2048,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_raw_volume(app, wid, 64)
    failed = await http.post(
        "/api/v1/workspaces/ws-grow/resize",
        json={"home_mib": 4096},
        headers=auth(),
    )
    assert failed.status_code == 503
    assert "free data" not in failed.json()["detail"]


@realtools
async def test_resize_follows_the_file_not_the_row(client) -> None:
    """A home import can swap the volume in above the row's size: the
    move classifies by the file (a shrink here), and a matching
    request reconciles the row to the file's truth (#187 review
    round 2)."""
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-big",
            "kernel": "/k",
            "rootfs": "/r",
            "home_mib": 8192,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    # The imported volume: 4096 MiB under an 8192 MiB row is the
    # pre-resize shape; the target sits below the file (the
    # shrink the move must classify by) and above the #1429
    # floor.
    await plant_volume(app, wid, 4096)
    reconciled = await http.post(
        "/api/v1/workspaces/ws-big/resize",
        json={"home_mib": 3072},
        headers=auth(),
    )
    assert reconciled.status_code == 200
    body = reconciled.json()
    assert body["home_mib"] == 3072
    assert body["changes"] == ["home shrank to 3072 MiB"]
    volume = app.state.settings.vmm.state_dir / "volumes" / f"{wid}.ext4"
    assert volume.stat().st_size == 3072 * 1024 * 1024
    # A second identical resize is a no-op: the row now agrees with
    # the file, and the heal path records nothing.
    again = await http.post(
        "/api/v1/workspaces/ws-big/resize",
        json={"home_mib": 3072},
        headers=auth(),
    )
    assert again.status_code == 200
    assert again.json()["changes"] == []


@realtools
async def test_resize_combined_success_reports_each_side(client) -> None:
    """A combined resize reports what moved, root first."""
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-both",
            "kernel": "/k",
            "rootfs": "/r",
            "root_mib": 256,
            "home_mib": 2048,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_volume(app, wid, 4096)
    await plant_qcow2(app, wid, 256)
    resized = await http.post(
        "/api/v1/workspaces/ws-both/resize",
        json={"root_mib": 512, "home_mib": 2048},
        headers=auth(),
    )
    assert resized.status_code == 200
    body = resized.json()
    assert body["root_mib"] == 512
    assert body["home_mib"] == 2048
    assert body["changes"] == [
        "root grew to 512 MiB",
        "home shrank to 2048 MiB",
    ]


async def test_resize_row_catches_up_to_the_overlay(client) -> None:
    """A request equal to the overlay's virtual size moves nothing —
    only the row catches up (the file was already there, above it)."""
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-catch",
            "kernel": "/k",
            "rootfs": "/r",
            "root_mib": 256,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_qcow2(app, wid, 512)
    caught = await http.post(
        "/api/v1/workspaces/ws-catch/resize",
        json={"root_mib": 512},
        headers=auth(),
    )
    assert caught.status_code == 200
    assert caught.json()["root_mib"] == 512
    assert caught.json()["changes"] == []


async def test_resize_identical_on_both_sides_is_a_noop(client) -> None:
    """Naming both sides at their current values moves nothing and
    records nothing — the honest idempotent 200."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-quiet", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    row = created.json()
    again = await http.post(
        "/api/v1/workspaces/ws-quiet/resize",
        json={"root_mib": row["root_mib"], "home_mib": row["home_mib"]},
        headers=auth(),
    )
    assert again.status_code == 200
    assert again.json()["changes"] == []


async def test_resize_updates_the_topology(client) -> None:
    """cpus and mem_mib move through the resize route (#277): the
    row records them — the create-time bounds, the one-sided
    keeps-column writes, and the named changes."""
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-top", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    resized = await http.post(
        "/api/v1/workspaces/ws-top/resize",
        json={"cpus": 6, "mem_mib": 4096},
        headers=auth(),
    )
    assert resized.status_code == 200
    body = resized.json()
    assert body["cpus"] == 6
    assert body["mem_mib"] == 4096
    assert body["changes"] == ["cpus set to 6", "mem set to 4096 MiB"]
    row = await app.state.model.get_workspace(wid)
    assert row["cpus"] == 6
    assert row["mem_mib"] == 4096
    # One side alone keeps the other.
    one_side = await http.post(
        "/api/v1/workspaces/ws-top/resize",
        json={"cpus": 8},
        headers=auth(),
    )
    assert one_side.status_code == 200
    assert one_side.json()["mem_mib"] == 4096


async def test_resize_topology_is_idempotent(client) -> None:
    """Values equal to the row's record nothing — the honest
    idempotent 200, the disk sides' twin."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-same", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    row = created.json()
    again = await http.post(
        "/api/v1/workspaces/ws-same/resize",
        json={"cpus": row["cpus"], "mem_mib": row["mem_mib"]},
        headers=auth(),
    )
    assert again.status_code == 200
    assert again.json()["changes"] == []


async def test_resize_topology_bounds_mirror_create(client) -> None:
    """The resize body carries create's floors and ceilings: a
    value outside them answers the body-validation 422."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-bounds", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    for body in (
        {"cpus": 0},
        {"cpus": 65},
        {"mem_mib": 63},
        {"mem_mib": 32769},
        # The home floor (#1428, #1429): below it, the login
        # user's skeleton copy cannot fit the per-user pi and
        # Claude Code installs at first boot.
        {"home_mib": 2047},
    ):
        refused = await http.post(
            "/api/v1/workspaces/ws-bounds/resize",
            json=body,
            headers=auth(),
        )
        assert refused.status_code == 422, body
    # The same floor holds at create, not only resize: a home too
    # small for the skeleton is a named refusal, never a
    # first-boot surprise.
    refused_create = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-small",
            "kernel": "/k",
            "rootfs": "/r",
            "home_mib": 2047,
        },
        headers=auth(),
    )
    assert refused_create.status_code == 422


@realtools
async def test_resize_mixes_disks_and_topology(client) -> None:
    """One invocation moves the disks and the topology together
    (#277): each side lands, and the changes report each."""
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-mix",
            "kernel": "/k",
            "rootfs": "/r",
            "home_mib": 2048,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_volume(app, wid, 2048)
    resized = await http.post(
        "/api/v1/workspaces/ws-mix/resize",
        json={"home_mib": 4096, "cpus": 6},
        headers=auth(),
    )
    assert resized.status_code == 200
    body = resized.json()
    assert body["home_mib"] == 4096
    assert body["cpus"] == 6
    assert body["changes"] == ["home grew to 4096 MiB", "cpus set to 6"]


async def test_a_resized_topology_boots(client) -> None:
    """The next start builds its VmSpec from the row: a resized
    topology boots at the new cpus and memory."""
    http, _app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-boot", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    resized = await http.post(
        "/api/v1/workspaces/ws-boot/resize",
        json={"cpus": 6, "mem_mib": 8192},
        headers=auth(),
    )
    assert resized.status_code == 200
    started = await http.post(
        "/api/v1/workspaces/ws-boot/start", headers=auth()
    )
    assert started.status_code == 200
    spec = stub.seen_specs[wid]
    assert spec.cpus == 6
    assert spec.mem_mib == 8192


async def test_resize_names_a_vanished_volume(
    client, tmp_path, monkeypatch
) -> None:
    """A volume that vanishes between the check and the move answers
    a named 503, not a bare 500. The check's e2fsck is an
    always-clean stub and the volume plants raw: only the vanished
    move is under test."""

    http, app, _stub = client
    app.state.settings.vmm.e2fsck = str(write_e2fsck_stub(tmp_path))
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "id": "ws-van",
            "kernel": "/k",
            "rootfs": "/r",
            "home_mib": 2048,
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    await plant_raw_volume(app, wid, 64)

    async def vanish(target, home_mib, settings):
        raise FileNotFoundError(str(target))

    monkeypatch.setattr("msks.server.api.volumes.volume_move", vanish)
    failed = await http.post(
        "/api/v1/workspaces/ws-van/resize",
        json={"home_mib": 4096},
        headers=auth(),
    )
    assert failed.status_code == 503
    assert "unreachable mid-resize" in failed.json()["detail"]


# --- secrets (#198) ------------------------------------------------------


async def seed_workspace(
    app, workspace_id: str = "ws-sec", key_type: str | None = "ed25519"
) -> tuple[str, str] | None:
    """A workspace row for minting against (#514: the default row
    carries an age-capable identity key, because a mint encrypts
    one blob per covering workspace key — the returned pair is the
    keypair, private half first, the tests' blob decrypts use).
    ``key_type=None`` seeds the keyless row the mint's named
    refusals test."""
    pair = None
    if key_type is not None:
        from testkeys import mint as mint_key

        pair = mint_key(key_type)
    await app.state.model.create_workspace(
        VmSpec(
            workspace_id=workspace_id,
            kernel=Path("/k"),
            rootfs=Path("/r"),
            ssh_pubkey=None if pair is None else pair[1],
        )
    )
    return pair


def daemon_ref(workspaces: list[str], name: str) -> str:
    """The ref a mint over the TCP surface lands under (#1083):
    the caller with no peer credential records the daemon's own
    uid, so the ref spells that owner."""
    from msks.model.workspaces import daemon_uid
    from msks.secretstore import backend_ref

    return backend_ref(daemon_uid(), workspaces, name)


def mint_body(**overrides) -> dict:
    body = {
        "workspace_id": "ws-sec",
        "name": "github_api",
        "dests": ["api.github.com"],
        "value": "ghp-real-token",
    }
    body.update(overrides)
    return body


async def test_mint_stores_the_value_and_answers_the_sentinel_once(
    client,
    caplog,
) -> None:
    http, app, _stub = client
    pair = await seed_workspace(app)
    assert pair is not None
    private_pem, _public = pair
    with caplog.at_level(logging.INFO, logger="msks.events"):
        response = await http.post(
            "/api/v1/secrets", json=mint_body(), headers=auth()
        )
    assert response.status_code == 201
    row = response.json()
    assert row["sentinel"].startswith("mskssec1_")
    assert "value" not in row
    assert row["dests"] == ["api.github.com"]
    # #762: the secrets family's publish journals, and the frame
    # carries no secret value — ids, names, and coverage only.
    lines = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "msks.events"
    ]
    minted = next(line for line in lines if line["event"] == "secret.mint")
    assert minted["data"]["placeholder_id"] == row["id"]
    assert "value" not in minted["data"]
    assert "sentinel" not in minted["data"]
    # The operator's value landed as one ciphertext blob per
    # covering workspace key, decryptable by the workspace
    # identity's private half alone — the daemon holds no
    # plaintext at rest (#514). The mint's own plaintext rides
    # the unlock cache until its window ends.
    blobs = await app.state.model.secret_blobs(row["id"])
    assert [b["recipient"] for b in blobs] == ["ws-sec"]
    from msks.agecrypto import decrypt

    assert (
        decrypt(
            blobs[0]["ciphertext"],
            private_pem.encode(),
            lambda: b"",
        )
        == b"ghp-real-token"
    )
    assert (
        app.state.secrets.plain.read(daemon_ref(["ws-sec"], "github_api"))
        == "ghp-real-token"
    )
    # Mint is the only view that ever carries the sentinel.
    listing = await http.get("/api/v1/secrets", headers=auth())
    assert "sentinel" not in listing.json()[0]
    assert "value" not in listing.json()[0]
    audit = await http.get("/api/v1/secrets/audit", headers=auth())
    assert audit.json()[0]["kind"] == "mint"
    assert "value" not in audit.json()[0]


async def test_the_listing_carries_the_lock_state(client) -> None:
    """The listing's ``locked`` flag (#515): a minted row answers
    open while the cache holds its plaintext, and locked once the
    cache forgets it — the state the client's listings surface so
    a cold row is seen, not discovered at the swap's refusal."""
    http, app, _stub = client
    await seed_workspace(app)
    minted = await http.post(
        "/api/v1/secrets", json=mint_body(), headers=auth()
    )
    assert minted.status_code == 201
    row = minted.json()
    listing = await http.get("/api/v1/secrets", headers=auth())
    fresh = next(r for r in listing.json() if r["id"] == row["id"])
    assert fresh["locked"] is False
    stored = await app.state.model.get_placeholder(row["id"])
    app.state.secrets.plain.forget(
        refs=[stored["backend_ref"]], placeholder_ids=[row["id"]]
    )
    cold = await http.get("/api/v1/secrets", headers=auth())
    # The boot-armed probe row answers open beside it; the minted
    # row is the one the forget chilled.
    mine = next(r for r in cold.json() if r["id"] == row["id"])
    assert mine["locked"] is True


async def test_the_row_fetch_serves_the_sentinel_on_demand(
    client,
) -> None:
    """GET one placeholder row (#440): the reply carries the row's
    sentinel — the same string the mint answered — while the
    listing keeps omitting sentinels, the audit route still
    answers beside the parameterized one (and its rows stay
    sentinel-free), and an unknown id answers 404. The value
    appears in no view at all (#423)."""
    http, app, _stub = client
    await seed_workspace(app)
    minted = await http.post(
        "/api/v1/secrets", json=mint_body(), headers=auth()
    )
    assert minted.status_code == 201
    sentinel = minted.json()["sentinel"]
    fetched = await http.get(
        f"/api/v1/secrets/{minted.json()['id']}", headers=auth()
    )
    assert fetched.status_code == 200
    assert fetched.json()["sentinel"] == sentinel
    assert fetched.json()["name"] == "github_api"
    assert "value" not in fetched.json()
    listing = await http.get("/api/v1/secrets", headers=auth())
    assert "sentinel" not in listing.json()[0]
    audit = await http.get("/api/v1/secrets/audit", headers=auth())
    assert audit.status_code == 200
    assert "sentinel" not in audit.json()[0]
    missing = await http.get("/api/v1/secrets/9999", headers=auth())
    assert missing.status_code == 404


async def test_mint_refuses_a_whitespace_value(client) -> None:
    http, app, _stub = client
    await seed_workspace(app)
    response = await http.post(
        "/api/v1/secrets", json=mint_body(value="  \n"), headers=auth()
    )
    assert response.status_code == 422
    assert "value is empty" in response.json()["detail"]


async def test_mint_strips_the_value_at_both_ends(client) -> None:
    """The daemon strips the value itself — both shipped clients
    strip, and secretspec's `set` trims its stdin, so an unstripped
    raw-API value would leave the daemon's cache and the agefile
    holding different bytes after a restart (#423 follow-up
    review). One strip at the door keeps them one."""
    http, app, _stub = client
    await seed_workspace(app)
    response = await http.post(
        "/api/v1/secrets",
        json=mint_body(value="  ghp-padded  \n"),
        headers=auth(),
    )
    assert response.status_code == 201
    assert (
        app.state.secrets.plain.read(daemon_ref(["ws-sec"], "github_api"))
        == "ghp-padded"
    )
    # The BOM drops at the same door, whatever surface sent it —
    # a pasted or piped export with one would otherwise swap an
    # invisible prefix no external service accepts.
    bom = await http.post(
        "/api/v1/secrets",
        json=mint_body(name="bommed", value="\ufeffbom-token"),
        headers=auth(),
    )
    assert bom.status_code == 201
    assert (
        app.state.secrets.plain.read(daemon_ref(["ws-sec"], "bommed"))
        == "bom-token"
    )


async def test_validation_refusals_never_echo_the_input(client) -> None:
    """A refused body names its fields without echoing them: the
    422 detail carries type, loc, and msg alone — pydantic's
    default handler would return the raw ``input``, a whole
    secret long (#423 follow-up review)."""
    http, app, _stub = client
    await seed_workspace(app)
    oversized = await http.post(
        "/api/v1/secrets",
        json=mint_body(value="x" * 65537),
        headers=auth(),
    )
    assert oversized.status_code == 422
    assert "xxxx" not in oversized.text
    stale = await http.post(
        "/api/v1/secrets",
        json={**mint_body(), "secret": "ghp-old-client"},
        headers=auth(),
    )
    assert stale.status_code == 422
    assert "ghp-old-client" not in stale.text
    assert "ghp-real-token" not in stale.text


async def test_mint_validates_name_dests_and_workspace(client) -> None:
    http, app, _stub = client
    await seed_workspace(app)
    bad_name = await http.post(
        "/api/v1/secrets", json=mint_body(name="1abc"), headers=auth()
    )
    assert bad_name.status_code == 422
    bad_dest = await http.post(
        "/api/v1/secrets",
        json=mint_body(dests=["ht!tp://x"]),
        headers=auth(),
    )
    assert bad_dest.status_code == 422
    assert "dest" in bad_dest.json()["detail"]
    no_dests = await http.post(
        "/api/v1/secrets", json=mint_body(dests=[]), headers=auth()
    )
    assert no_dests.status_code == 422
    unknown = await http.post(
        "/api/v1/secrets",
        json=mint_body(workspace_id="nope"),
        headers=auth(),
    )
    assert unknown.status_code == 404


async def test_mint_rejects_a_duplicate_label(client) -> None:
    http, app, _stub = client
    await seed_workspace(app)
    first = await http.post(
        "/api/v1/secrets", json=mint_body(), headers=auth()
    )
    assert first.status_code == 201
    again = await http.post(
        "/api/v1/secrets", json=mint_body(), headers=auth()
    )
    assert again.status_code == 409


async def test_mint_rolls_back_when_the_blob_write_is_refused(
    client, monkeypatch
) -> None:
    """The value leg's own failure: the blob write can raise
    OSError siblings from the database half — the same rollback
    answers it (the manifest sync stood, the value never landed,
    and the rollback's own manifest re-sync is suppressed so the
    ORIGINAL error is the one raised)."""
    http, app, _stub = client
    await seed_workspace(app)

    async def refuse_write(placeholder_id, blobs):
        raise OSError("blob write refused")

    monkeypatch.setattr(app.state.model, "write_secret_blobs", refuse_write)
    failed = await http.post(
        "/api/v1/secrets", json=mint_body(), headers=auth()
    )
    assert failed.status_code == 503
    assert "blob write refused" in failed.json()["detail"]
    listing = await http.get("/api/v1/secrets", headers=auth())
    assert operator_rows(listing.json()) == []
    # The rolled-back row's plaintext left the cache with it.
    from msks.secretcache import SecretLockedError

    with pytest.raises(SecretLockedError):
        app.state.secrets.plain.read(daemon_ref(["ws-sec"], "github_api"))


async def test_a_stale_client_sending_a_secret_is_refused_by_name(
    client,
) -> None:
    """A pre-#423 CLI still sending ``secret`` gets a 422 naming
    the field — the body's misspelling is refused, not silently
    half-stored."""
    http, app, _stub = client
    await seed_workspace(app)
    stale = await http.post(
        "/api/v1/secrets",
        json={**mint_body(), "secret": "ghp-old-client"},
        headers=auth(),
    )
    assert stale.status_code == 422
    detail = stale.json()["detail"]
    assert "secret" in [field for error in detail for field in error["loc"]]
    listing = await http.get("/api/v1/secrets", headers=auth())
    assert operator_rows(listing.json()) == []


async def test_renew_extends_in_place(client) -> None:
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    renewed = await http.post(
        f"/api/v1/secrets/{row['id']}/renew",
        json={"ttl_s": 3600},
        headers=auth(),
    )
    assert renewed.status_code == 200
    assert renewed.json()["expires_at"] is not None
    missing = await http.post(
        "/api/v1/secrets/999/renew", json={"ttl_s": 60}, headers=auth()
    )
    assert missing.status_code == 404


async def test_revoke_cleans_row_store_and_manifest(client) -> None:
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    revoked = await http.delete(f"/api/v1/secrets/{row['id']}", headers=auth())
    assert revoked.status_code == 200
    assert revoked.json() == {"revoked": row["id"]}
    listing = await http.get("/api/v1/secrets", headers=auth())
    assert operator_rows(listing.json()) == []
    audit = await http.get("/api/v1/secrets/audit", headers=auth())
    kinds = [event["kind"] for event in audit.json()]
    # The seeded probe row's startup mint rides the trail (#424).
    assert kinds[:2] == ["revoke", "mint"]
    assert kinds[2:] == ["mint"]


async def test_secret_routes_require_a_token(client) -> None:
    http, _app, _stub = client
    assert (await http.get("/api/v1/secrets")).status_code == 401
    assert (
        await http.post("/api/v1/secrets", json=mint_body())
    ).status_code == 401
    assert (await http.get("/api/v1/secrets/1")).status_code == 401


async def test_revoke_unknown_placeholder_is_a_404(client) -> None:
    http, _app, _stub = client
    response = await http.delete("/api/v1/secrets/999", headers=auth())
    assert response.status_code == 404


async def test_mint_survives_the_insert_race(client, monkeypatch) -> None:
    """Two same-label mints racing past both pre-checks: the
    loser's row insert answers 409 on the unique index, and the
    winner's certified value owns the store entry — the row lands
    before its value, all under the store lock, so a loser that
    slips past the pre-checks still never writes behind a row it
    does not own."""
    http, app, _stub = client
    await seed_workspace(app)
    first = await http.post(
        "/api/v1/secrets", json=mint_body(), headers=auth()
    )
    assert first.status_code == 201
    real = app.state.model.placeholder_for

    async def blind(workspaces, name, owner_uid=None):
        return (
            None
            if name == "github_api"
            else await real(workspaces, name, owner_uid=owner_uid)
        )

    async def blind_by_ref(ref):
        # The race slips past both pre-checks; the unique index on
        # backend_ref is the backstop the loser then hits.
        return None

    monkeypatch.setattr(app.state.model, "placeholder_for", blind)
    monkeypatch.setattr(app.state.model, "placeholder_by_ref", blind_by_ref)
    # The loser carries DIFFERENT bytes: nothing it sends may ever
    # reach the store behind the winner's certified row.
    raced = await http.post(
        "/api/v1/secrets",
        json=mint_body(value="LOSER-UNCERTIFIED"),
        headers=auth(),
    )
    assert raced.status_code == 409
    assert "collision" in raced.json()["detail"]
    assert (
        app.state.secrets.plain.read(daemon_ref(["ws-sec"], "github_api"))
        == "ghp-real-token"
    )
    listing = await http.get("/api/v1/secrets", headers=auth())
    assert len(operator_rows(listing.json())) == 1


async def test_mint_dedupes_repeated_dests(client) -> None:
    http, app, _stub = client
    await seed_workspace(app)
    response = await http.post(
        "/api/v1/secrets",
        json=mint_body(dests=["API.GitHub.com", "api.github.com"]),
        headers=auth(),
    )
    assert response.status_code == 201
    assert response.json()["dests"] == ["api.github.com"]


async def test_mint_answers_409_on_a_ref_collision(client) -> None:
    """Labels that sanitize to one ref (foo vs FOO on one workspace)
    collide on the backend ref: the second mint answers 409 BEFORE
    anything touches the manifest or the shared store entry."""
    http, app, _stub = client
    await seed_workspace(app)
    first = await http.post(
        "/api/v1/secrets",
        json=mint_body(name="foo"),
        headers=auth(),
    )
    assert first.status_code == 201
    second = await http.post(
        "/api/v1/secrets",
        json=mint_body(name="FOO"),
        headers=auth(),
    )
    assert second.status_code == 409
    assert "collides" in second.json()["detail"]
    # The winner's value is intact.
    assert (
        app.state.secrets.plain.read(daemon_ref(["ws-sec"], "FOO"))
        == "ghp-real-token"
    )


async def test_renew_loses_gracefully_to_the_expiry_sweep(
    client, monkeypatch
) -> None:
    """A renew racing the sweep answers 404, not a 500 from a None
    row."""
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    real = app.state.model.get_placeholder
    fetched: list[int] = []

    async def vanishing(placeholder_id):
        fetched.append(placeholder_id)
        if len(fetched) == 2:  # the re-fetch after the renew write
            return None  # the sweep retired the row in between
        return await real(placeholder_id)

    monkeypatch.setattr(app.state.model, "get_placeholder", vanishing)
    response = await http.post(
        f"/api/v1/secrets/{row['id']}/renew",
        json={"ttl_s": 60},
        headers=auth(),
    )
    assert response.status_code == 404


async def test_migrated_schema_keeps_the_unique_indexes(client) -> None:
    """The daemon's real DB comes up through migrate(), not
    create_all(): the uniqueness the collision story relies on must
    exist in the MIGRATED schema, not only the ORM's."""
    import sqlite3

    http, app, _stub = client
    db = str(app.state.settings.server.db_path)
    conn = sqlite3.connect(db)
    try:
        sql = {
            row[0]
            for row in conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index'"
            )
            if row[0] is not None  # auto-indexes carry no SQL text
        }
    finally:
        conn.close()  # `with connect(...)` commits, never closes
    assert any("ix_placeholders_sentinel" in s and "UNIQUE" in s for s in sql)
    assert any(
        "ix_placeholders_backend_ref" in s and "UNIQUE" in s for s in sql
    )


async def test_concurrent_mints_leave_one_intact_manifest(client) -> None:
    """Two different-label mints in flight at once: the store lock
    serializes their refs-snapshot → manifest-write pairs, so the
    manifest ends declaring both — never a stale snapshot's one."""
    http, app, _stub = client
    await seed_workspace(app)
    first = http.post(
        "/api/v1/secrets",
        json=mint_body(name="alpha", dests=["a.example.com"]),
        headers=auth(),
    )
    second = http.post(
        "/api/v1/secrets",
        json=mint_body(name="beta", dests=["b.example.com"]),
        headers=auth(),
    )
    done = await asyncio.gather(first, second)
    assert {response.status_code for response in done} == {201}
    for response in done:
        assert (
            len(await app.state.model.secret_blobs(response.json()["id"])) == 1
        )


class RefreshRecorder:
    """The interceptor surface the secret routes touch, recorded."""

    def __init__(self) -> None:
        self.refreshes: list[str] = []

    async def refresh(self, workspace_id: str) -> None:
        self.refreshes.append(workspace_id)

    async def on_detach(self, workspace_id: str) -> None:  # pragma: no cover
        raise AssertionError("no attachment exists in the api fixture")

    async def stop(self) -> None:  # pragma: no cover
        raise AssertionError("lifespan teardown replaces the recorder")


async def test_mint_publishes_and_refreshes_the_interceptor(client) -> None:
    """The lifecycle events reach the stream (#199): mint announces,
    and the armed state re-evaluates — the workspace is not running
    here, so the refresh is the no-op half."""
    http, app, _stub = client
    await seed_workspace(app)
    recorder = RefreshRecorder()
    real = app.state.interceptor
    app.state.interceptor = recorder
    queue = app.state.hub.subscribe()
    try:
        response = await http.post(
            "/api/v1/secrets", json=mint_body(), headers=auth()
        )
        assert response.status_code == 201
        await http.delete(
            f"/api/v1/secrets/{response.json()['id']}", headers=auth()
        )
    finally:
        app.state.interceptor = real
    events = []
    while not queue.empty():
        events.append(await queue.get())
    kinds = [json.loads(event)["event"] for event in events]
    assert kinds == ["secret.mint", "secret.revoke"]
    # Neither one-time string rides the stream (#423): the value
    # answers its mint reply alone, the sentinel its.
    for event in events:
        frame = json.loads(event)
        assert "value" not in frame["data"]
        assert "sentinel" not in frame["data"]
    # The mint refreshed its covered workspace; the revoke's
    # stand-down iterates attachments (#339), and none are live
    # here, so the recorder sees the mint's refresh alone.
    assert recorder.refreshes == ["ws-sec"]


async def test_daemon_wide_mint_covers_every_workspace(client) -> None:
    """#339: a mint with no target is one daemon-wide row — the
    mskssec2_ sentinel, the MSKSDAEMON_ ref, coverage [] in every
    view — and the same label lives beside a scoped row."""
    http, app, _stub = client
    await seed_workspace(app)
    response = await http.post(
        "/api/v1/secrets",
        json={
            "name": "github_api",
            "dests": ["api.github.com"],
            "value": "ghp-shared",
        },
        headers=auth(),
    )
    assert response.status_code == 201
    row = response.json()
    assert row["workspaces"] == []
    assert row["sentinel"].startswith("mskssec2_")
    assert "value" not in row
    # One blob per accepting workspace key (#514's daemon-wide
    # rule), and the cache stands ready for swaps.
    blobs = await app.state.model.secret_blobs(row["id"])
    assert [b["recipient"] for b in blobs] == ["ws-sec"]
    assert (
        app.state.secrets.plain.read(daemon_ref([], "github_api"))
        == "ghp-shared"
    )
    # The audit row records the daemon-wide coverage.
    audit = await http.get("/api/v1/secrets/audit", headers=auth())
    assert audit.json()[0]["workspaces"] == []
    # The same label beside it on a scoped coverage set is a
    # different row — one row per label per coverage set.
    scoped = await http.post(
        "/api/v1/secrets",
        json=mint_body(),
        headers=auth(),
    )
    assert scoped.status_code == 201
    assert scoped.json()["workspaces"] == ["ws-sec"]
    assert scoped.json()["sentinel"].startswith("mskssec1_")
    again = await http.post(
        "/api/v1/secrets",
        json={
            "name": "github_api",
            "dests": ["api.github.com"],
            "value": "ghp-shared",
        },
        headers=auth(),
    )
    assert again.status_code == 409


async def test_multi_workspace_mint_is_one_row(client) -> None:
    """#339: --workspaces a,b mints one row covering exactly that
    set — one sentinel, one store entry, the mskssec1_ prefix —
    and the coverage resolves name refs to ids."""
    http, app, _stub = client
    await seed_workspace(app, "ws-a")
    await seed_workspace(app, "ws-b")
    response = await http.post(
        "/api/v1/secrets",
        json={
            "workspaces": ["ws-b", "ws-a", "ws-a"],
            "name": "pair_api",
            "dests": ["api.example.com"],
            "value": "pair-token",
        },
        headers=auth(),
    )
    assert response.status_code == 201
    row = response.json()
    assert row["workspaces"] == ["ws-a", "ws-b"]  # sorted, deduped
    assert row["sentinel"].startswith("mskssec1_")
    # One blob per covered workspace key — the row's whole
    # recipient set, in recipient order (#514).
    blobs = await app.state.model.secret_blobs(row["id"])
    assert [b["recipient"] for b in blobs] == ["ws-a", "ws-b"]
    assert (
        app.state.secrets.plain.read(daemon_ref(["ws-a", "ws-b"], "pair_api"))
        == "pair-token"
    )
    # The legacy single-workspace spelling still mints, and the
    # two spellings cannot mix.
    legacy = await http.post(
        "/api/v1/secrets",
        json=mint_body(name="legacy", workspace_id="ws-a"),
        headers=auth(),
    )
    assert legacy.status_code == 201
    assert legacy.json()["workspaces"] == ["ws-a"]
    mixed = await http.post(
        "/api/v1/secrets",
        json=mint_body(name="mixed", workspaces=["ws-a"]),
        headers=auth(),
    )
    assert mixed.status_code == 422
    # An explicitly empty target list is refused: an operator who
    # named a target meant to narrow, and an empty list is the
    # daemon-wide mint (#339 review).
    empty = await http.post(
        "/api/v1/secrets",
        json={
            "workspaces": [],
            "name": "empty",
            "dests": ["api.example.com"],
            "value": "s",
        },
        headers=auth(),
    )
    assert empty.status_code == 422
    unknown = await http.post(
        "/api/v1/secrets",
        json={
            "workspaces": ["nope"],
            "name": "ghost",
            "dests": ["api.example.com"],
            "value": "s",
        },
        headers=auth(),
    )
    assert unknown.status_code == 404


async def test_secret_coverage_flips_record_and_reevaluate(client) -> None:
    """#339: the workspace's posture rides the create body onto the
    row, the flip endpoint changes it, and an unknown value is a
    named 400."""
    http, app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={
            "kernel": "/k",
            "rootfs": "/r",
            "secret_coverage": "scoped",
        },
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    assert created.json()["secret_coverage"] == "scoped"
    flipped = await http.put(
        f"/api/v1/workspaces/{wid}/secret-coverage",
        json={"secret_coverage": "all"},
        headers=auth(),
    )
    assert flipped.status_code == 200
    assert flipped.json()["secret_coverage"] == "all"
    row = await app.state.model.get_workspace(wid)
    assert row["secret_coverage"] == "all"
    bad = await http.put(
        f"/api/v1/workspaces/{wid}/secret-coverage",
        json={"secret_coverage": "sometimes"},
        headers=auth(),
    )
    assert bad.status_code == 400
    assert "secret_coverage" in bad.json()["detail"]
    missing = await http.put(
        "/api/v1/workspaces/ghost/secret-coverage",
        json={"secret_coverage": "all"},
        headers=auth(),
    )
    assert missing.status_code == 404
    invalid_create = await http.post(
        "/api/v1/workspaces",
        json={
            "kernel": "/k",
            "rootfs": "/r",
            "secret_coverage": "sometimes",
        },
        headers=auth(),
    )
    assert invalid_create.status_code == 400


async def test_a_coverage_flip_that_cannot_rearm_restores_the_posture(
    client,
) -> None:
    """A flip that cannot re-evaluate the armed state restores the
    posture it changed (#339): a live daemon-wide row without its
    redirect would leak the raw sentinel toward the wire — the
    outcome the mint rollback exists to prevent."""
    http, app, _stub = client
    await seed_workspace(app)

    class RefusingInterceptor:
        async def refresh(self, workspace_id: str) -> None:
            raise RuntimeError("nft down")

        async def on_detach(self, ws):  # pragma: no cover
            raise AssertionError

        async def stop(self):  # pragma: no cover
            raise AssertionError

    real = app.state.interceptor
    app.state.interceptor = RefusingInterceptor()
    try:
        flipped = await http.put(
            "/api/v1/workspaces/ws-sec/secret-coverage",
            json={"secret_coverage": "scoped"},
            headers=auth(),
        )
    finally:
        app.state.interceptor = real
    assert flipped.status_code == 503
    assert "rolled back" in flipped.json()["detail"]
    row = await app.state.model.get_workspace("ws-sec")
    assert row["secret_coverage"] == "all"


async def test_a_coverage_flip_losing_its_row_answers_404(client) -> None:
    """A flip whose row vanishes between the read and the write is
    a 404, not a silent success (#339)."""
    http, app, _stub = client
    await seed_workspace(app)

    async def unwrite(workspace_id, coverage):
        return False

    real = app.state.model.set_secret_coverage
    app.state.model.set_secret_coverage = unwrite
    try:
        flipped = await http.put(
            "/api/v1/workspaces/ws-sec/secret-coverage",
            json={"secret_coverage": "scoped"},
            headers=auth(),
        )
    finally:
        app.state.model.set_secret_coverage = real
    assert flipped.status_code == 404


async def test_daemon_wide_mint_arms_every_attached_workspace(client) -> None:
    """#339's arming consequence: a daemon-wide mint refreshes
    every attached workspace (the arm half), and a scoped mint
    refreshes its covered set alone; the refresh with no
    attachment is the no-op half."""
    http, app, _stub = client
    await seed_workspace(app)
    await seed_workspace(app, "ws-other")
    recorder = RefreshRecorder()
    real = app.state.interceptor
    app.state.interceptor = recorder
    attached = {"ws-sec": object(), "ws-other": object()}

    class AttachedNet:
        def attached_workspaces(self):
            return list(attached)

    real_net = app.state.net
    app.state.net = AttachedNet()
    try:
        wide = await http.post(
            "/api/v1/secrets",
            json={
                "name": "wide",
                "dests": ["api.github.com"],
                "value": "s",
            },
            headers=auth(),
        )
        assert wide.status_code == 201
        assert recorder.refreshes == ["ws-sec", "ws-other"]
        recorder.refreshes.clear()
        scoped = await http.post(
            "/api/v1/secrets",
            json=mint_body(name="scoped"),
            headers=auth(),
        )
        assert scoped.status_code == 201
        assert recorder.refreshes == ["ws-sec", "ws-other"]
    finally:
        app.state.net = real_net
        app.state.interceptor = real


async def test_a_partial_daemon_wide_arm_disarms_on_rollback(client) -> None:
    """#339 review: a daemon-wide mint whose arm loop arms one
    workspace and fails on the next rolls the row back AND disarms
    the workspace that had armed — the covering set is empty after
    the delete, so the quiet sweep stands the first target down."""
    http, app, _stub = client
    await seed_workspace(app)
    await seed_workspace(app, "ws-other")
    refreshes: list[str] = []

    class HalfRefusingInterceptor:
        async def refresh(self, workspace_id: str) -> None:
            refreshes.append(workspace_id)
            if workspace_id == "ws-other":
                raise RuntimeError("nft down")

        async def on_detach(self, ws):  # pragma: no cover
            raise AssertionError

        async def stop(self):  # pragma: no cover
            raise AssertionError

    real = app.state.interceptor
    app.state.interceptor = HalfRefusingInterceptor()
    attached = {"ws-sec": object(), "ws-other": object()}

    class AttachedNet:
        def attached_workspaces(self):
            return list(attached)

    real_net = app.state.net
    app.state.net = AttachedNet()
    try:
        failed = await http.post(
            "/api/v1/secrets",
            json={
                "name": "wide",
                "dests": ["api.github.com"],
                "value": "s",
            },
            headers=auth(),
        )
    finally:
        app.state.net = real_net
        app.state.interceptor = real
    assert failed.status_code == 503
    assert "rolled back" in failed.json()["detail"]
    # Arm pass (ws-sec ok, ws-other raises), then the quiet sweep
    # over the same targets — ws-sec's disarm included.
    assert refreshes == ["ws-sec", "ws-other", "ws-sec", "ws-other"]
    listing = await http.get("/api/v1/secrets", headers=auth())
    assert operator_rows(listing.json()) == []


async def test_mint_and_revoke_events_carry_the_placeholder_identity(
    client,
) -> None:
    """The lifecycle events name the placeholder's row id and a
    timestamp (#201): the stream's readers tie an event to its
    placeholder even after the row retires."""
    http, app, _stub = client
    await seed_workspace(app)
    queue = app.state.hub.subscribe()
    minted = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    await http.delete(f"/api/v1/secrets/{minted['id']}", headers=auth())
    drained = []
    while not queue.empty():
        drained.append(json.loads(queue.get_nowait()))
    mint, revoke = (event["data"] for event in drained)
    assert mint["placeholder_id"] == minted["id"]
    assert mint["dests"] == ["api.github.com"]
    assert mint["ts"] > 0.0
    assert mint["name"] == revoke["name"] == "github_api"
    assert revoke["placeholder_id"] == minted["id"]
    assert revoke["ts"] > 0.0
    # The audit row's id rides the live frame and the decider
    # replay alike (#305): the same fact lands once on the events
    # screen however it arrives.
    audit = await app.state.model.list_audit()
    assert [row["id"] for row in audit][:2] == [
        revoke["audit_id"],
        mint["audit_id"],
    ]


async def test_renew_refreshes_the_interceptor(client) -> None:
    """A renew can revive a workspace's last live placeholder: the
    armed state re-evaluates (#199)."""
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    recorder = RefreshRecorder()
    real = app.state.interceptor
    app.state.interceptor = recorder
    try:
        renewed = await http.post(
            f"/api/v1/secrets/{row['id']}/renew",
            json={"ttl_s": 600},
            headers=auth(),
        )
    finally:
        app.state.interceptor = real
    assert renewed.status_code == 200
    assert recorder.refreshes == ["ws-sec"]


async def test_a_mint_that_cannot_arm_rolls_back_whole(client) -> None:
    """Arming failure answers 503 with nothing left behind: the row,
    the store value, and the manifest entry all go (#260 review) —
    a live placeholder that cannot redirect would leak its raw
    sentinel toward the wire."""
    http, app, _stub = client
    await seed_workspace(app)

    class RefusingInterceptor:
        async def refresh(self, workspace_id: str) -> None:
            raise RuntimeError("bind failed")

        async def on_detach(self, ws):  # pragma: no cover
            raise AssertionError

        async def stop(self):  # pragma: no cover
            raise AssertionError

    real = app.state.interceptor
    app.state.interceptor = RefusingInterceptor()
    queue = app.state.hub.subscribe()
    try:
        response = await http.post(
            "/api/v1/secrets", json=mint_body(), headers=auth()
        )
    finally:
        app.state.interceptor = real
    assert response.status_code == 503
    assert "could not arm" in response.json()["detail"]
    listing = await http.get("/api/v1/secrets", headers=auth())
    assert operator_rows(listing.json()) == []
    # A rolled-back mint never existed: no audit row, no event of
    # its own (the seeded probe row's startup mint is the trail's
    # whole content, #424).
    audit = await http.get("/api/v1/secrets/audit", headers=auth())
    assert operator_rows(audit.json()) == []
    events = []
    while not queue.empty():
        events.append(json.loads(await queue.get()))
    assert events == []
    assert (
        await app.state.model.placeholder_for(["ws-sec"], "github_api") is None
    )


async def test_revoke_survives_a_failing_refresh(client) -> None:
    """The revoke stands when the armed-state re-evaluation fails:
    the row is already deleted, so nothing swaps either way — the
    stand-down retries on the next placeholder event. (A renew in
    the same position rolls back instead; its own test pins that.)"""
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()

    class RefusingInterceptor:
        async def refresh(self, workspace_id: str) -> None:
            raise RuntimeError("nft down")

        async def on_detach(self, ws):  # pragma: no cover
            raise AssertionError

        async def stop(self):  # pragma: no cover
            raise AssertionError

    real = app.state.interceptor
    app.state.interceptor = RefusingInterceptor()
    attached = {"ws-sec": object()}

    class AttachedNet:
        def attached_workspaces(self):
            return list(attached)

    real_net = app.state.net
    app.state.net = AttachedNet()
    try:
        revoked = await http.delete(
            f"/api/v1/secrets/{row['id']}", headers=auth()
        )
    finally:
        app.state.net = real_net
        app.state.interceptor = real
    assert revoked.status_code == 200
    listing = await http.get("/api/v1/secrets", headers=auth())
    assert operator_rows(listing.json()) == []


async def test_a_renew_that_cannot_arm_restores_the_deadline(client) -> None:
    """The renew rolls back like a mint does (#260 review, round 5):
    the prior deadline returns, so no live placeholder stands
    without its redirect."""
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    prior = row["expires_at"]  # unbounded: the mint sent no ttl
    assert prior is None

    class RefusingInterceptor:
        async def refresh(self, workspace_id: str) -> None:
            raise RuntimeError("bind failed")

        async def on_detach(self, ws):  # pragma: no cover
            raise AssertionError

        async def stop(self):  # pragma: no cover
            raise AssertionError

    real = app.state.interceptor
    app.state.interceptor = RefusingInterceptor()
    try:
        response = await http.post(
            f"/api/v1/secrets/{row['id']}/renew",
            json={"ttl_s": 600},
            headers=auth(),
        )
    finally:
        app.state.interceptor = real
    assert response.status_code == 503
    assert "could not arm" in response.json()["detail"]
    restored = await app.state.model.get_placeholder(row["id"])
    assert restored["expires_at"] is None


async def test_a_renew_rollback_restores_a_real_deadline(client) -> None:
    """The restore path with a datetime deadline, not just the
    unbounded None."""
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post(
            "/api/v1/secrets", json=mint_body(ttl_s=3600), headers=auth()
        )
    ).json()
    assert row["expires_at"] is not None

    class RefusingInterceptor:
        async def refresh(self, workspace_id: str) -> None:
            raise RuntimeError("bind failed")

        async def on_detach(self, ws):  # pragma: no cover
            raise AssertionError

        async def stop(self):  # pragma: no cover
            raise AssertionError

    real = app.state.interceptor
    app.state.interceptor = RefusingInterceptor()
    try:
        response = await http.post(
            f"/api/v1/secrets/{row['id']}/renew",
            json={"ttl_s": 600},
            headers=auth(),
        )
    finally:
        app.state.interceptor = real
    assert response.status_code == 503
    restored = await app.state.model.get_placeholder(row["id"])
    assert restored["expires_at"] is not None
    assert restored["expires_at"] < row["expires_at"]


# --- the workspace LLM proxy (#259, #483) ------------------------------------


async def test_create_seeds_no_llm_credential(client) -> None:
    """A create plants no credential (#483): the reply, the listing,
    and the prepared spec all stay free of one — the proxy
    authenticates by tap, and the routes that served the credential
    are gone (a stale client gets the router's 404/405 table
    answer)."""
    http, _app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-llm", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201, created.text
    assert "llm_token" not in created.json()
    listing = await http.get("/api/v1/workspaces", headers=auth())
    assert "llm_token" not in listing.text
    gone = await http.get(
        "/api/v1/workspaces/ws-llm/llm-token", headers=auth()
    )
    assert gone.status_code == 404
    assert stub.prepared, stub.calls
    assert not hasattr(stub.prepared[-1], "llm_token")


async def test_launch_heals_a_lost_seed(client, tmp_path: Path) -> None:
    """A workspace whose seed.img is gone at boot rebuilds it: the
    healed spec carries the row's facts (the #370 creation name as
    local-hostname) with no credential anywhere in the shape
    (#483)."""
    http, _app, stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-heal", "kernel": "/k", "rootfs": "/r"},
        headers=auth(),
    )
    assert created.status_code == 201, created.text
    wid = created.json()["id"]
    started = await http.post(
        f"/api/v1/workspaces/{wid}/start", headers=auth()
    )
    assert started.status_code == 200, started.text
    # The creation name rides the healed spec (#370): the seed
    # it rebuilds carries it as local-hostname.
    assert stub.seen_specs[wid].name == "ws-heal"


# --- the seeded probe placeholder (#424) -------------------------------------


async def test_first_startup_seeds_the_probe_placeholder(client) -> None:
    """A fresh daemon ships the daemon-wide probe row (#424): the
    store holds the fixed credential blob and the manifest declares
    its ref, so the probe works with zero operator minting."""
    http, app, _stub = client
    listing = await http.get("/api/v1/secrets", headers=auth())
    rows = [row for row in listing.json() if row["name"] == "probe"]
    assert len(rows) == 1
    row = rows[0]
    assert row["workspaces"] == []
    assert row["dests"] == ["secretprobe.msks"]
    from msks.spec.probe import PROBE_SECRET_B64

    # The boot-time arm cached the public credential (#514): the
    # row swaps with zero operator minting, for the window.
    assert (
        app.state.secrets.plain.read(daemon_ref([], "probe"))
        == PROBE_SECRET_B64
    )
    # The read-back surface: the sentinel and the recipe, gated the
    # same as every secret route.
    probe = await http.get("/api/v1/probe", headers=auth())
    assert probe.status_code == 200
    body = probe.json()
    assert body["host"] == "secretprobe.msks"
    assert body["port"] == 443
    assert body["username"] == "msks"
    assert body["secret"] == PROBE_SECRET_B64
    assert body["placeholder_id"] == row["id"]
    assert body["sentinel"].startswith("mskssec2_")
    assert (await http.get("/api/v1/probe")).status_code == 401


async def test_the_seed_leaves_an_occupied_table_alone(
    tmp_path: Path,
) -> None:
    """First-time means empty: a daemon that already holds rows —
    an operator's mints, or a seeded prior boot — seeds nothing
    new, and a revoked probe row stays gone while the operator's
    rows hold the table."""
    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(db_path=tmp_path / "api.db"),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    api = build_api(app)
    model = app.state.model
    assert model is not None
    async with api.router.lifespan_context(api):
        await model.create_placeholder(
            ["ws-sec"],
            "github_api",
            "mskssec1_x",
            ["api.github.com"],
            "MSKSWS_WS_SEC_GITHUB_API",
            None,
        )
        for row in await model.list_placeholders():
            if row["name"] == "probe":
                await model.delete_placeholder(row["id"])
    async with api.router.lifespan_context(api):
        names = [row["name"] for row in await model.list_placeholders()]
        assert names == ["github_api"]


async def test_a_store_that_cannot_serve_skips_the_seed(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """A failing first-boot arm rolls the row back and the daemon
    stays up without the probe row (loud, non-fatal)."""

    async def broken_arm(placeholder_id, blobs):
        raise OSError("blob write refused at seed")

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(db_path=tmp_path / "api.db"),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    api = build_api(app)
    # A keyed workspace stands before the boot, so the seed's arm
    # reaches the blob write it fails on (a keyless daemon's arm
    # is cache-only and cannot fail this way).
    from testkeys import mint as mint_key

    _pem, public = mint_key("ed25519")
    model = app.state.model
    assert model is not None
    model.migrate()
    await model.create_workspace(
        VmSpec(
            workspace_id="ws-seed",
            kernel=Path("/k"),
            rootfs=Path("/r"),
            ssh_pubkey=public,
        )
    )
    monkeypatch.setattr(model, "write_secret_blobs", broken_arm)
    import logging

    with caplog.at_level(logging.ERROR):
        async with api.router.lifespan_context(api):
            assert await model.list_placeholders() == []
    assert "probe placeholder seed failed" in caplog.text


async def test_the_probe_route_404s_once_the_row_is_revoked(
    client,
) -> None:
    http, _app, _stub = client
    row = next(
        row
        for row in (await http.get("/api/v1/secrets", headers=auth())).json()
        if row["name"] == "probe"
    )
    assert (
        await http.delete(f"/api/v1/secrets/{row['id']}", headers=auth())
    ).status_code == 200
    gone = await http.get("/api/v1/probe", headers=auth())
    assert gone.status_code == 404
    assert "mint it by hand" in gone.json()["detail"]


async def test_a_seed_race_lost_on_the_unique_index_stands_down(
    tmp_path: Path, monkeypatch
) -> None:
    """Two first boots racing the empty-table check (#424 review):
    the loser's insert hits the unique index and treats the
    winner's row as the answer — no rollback, no fatal startup."""
    from sqlalchemy.exc import IntegrityError

    async def racing_insert(*args, **kwargs):
        raise IntegrityError("stmt", {}, Exception("unique"))

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(db_path=tmp_path / "api.db"),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    api = build_api(app)
    model = app.state.model
    assert model is not None
    monkeypatch.setattr(model, "create_placeholder", racing_insert)
    async with api.router.lifespan_context(api):
        assert await model.list_placeholders() == []


async def test_the_listing_names_each_images_catalog_reference(client) -> None:
    """#470 L3: the workspace listing joins the image catalog —
    every row carries the human reference (name:version) its
    digest resolves to beside the digest itself, and a row whose
    image the catalog no longer resolves keeps ``None`` for the
    reference (the client falls back to the digest)."""
    from test_imagestore import build_containerdisk

    http, app, _stub = client
    state_dir = app.state.settings.vmm.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    archive = state_dir / "ref-image.tar"
    build_containerdisk(archive, name="debian-13", version="2026.09")
    imported = await http.post(
        "/api/v1/images", json={"source": str(archive)}, headers=auth()
    )
    assert imported.status_code == 201, imported.text
    digest = imported.json()["hash"]
    created = await http.post(
        "/api/v1/workspaces", json={"id": "ws-ref"}, headers=auth()
    )
    assert created.status_code == 201, created.text
    assert created.json()["image_hash"] == digest
    listed = await http.get("/api/v1/workspaces", headers=auth())
    (row,) = listed.json()
    assert row["image_ref"] == "debian-13:2026.09"
    assert row["image_hash"] == digest
    # A row with no image keeps None for the reference — the
    # client falls back to the digest it carries — and a digest
    # the catalog cannot resolve keeps None too (a pruned
    # image).
    from msks.imagestore import list_images
    from msks.server.api.workspaces import image_ref

    catalog = list_images(state_dir)
    assert image_ref(catalog, None) is None
    assert image_ref(catalog, "0" * 64) is None


async def test_catalog_moves_publish_their_frames(client) -> None:
    """#1019: the catalog moves that change the listing's IMAGE
    column — an import (a digest becomes a named reference), a
    rename, and a removal (a reference falls back to the bare
    digest) — announce themselves, so attached clients re-read
    on the frame instead of a poll."""
    from test_imagestore import build_containerdisk

    http, app, _stub = client
    state_dir = app.state.settings.vmm.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    archive = state_dir / "cat-move.tar"
    build_containerdisk(archive, name="fedora-42", version="2026.10")
    queue = app.state.hub.subscribe()
    try:
        imported = await http.post(
            "/api/v1/images", json={"source": str(archive)}, headers=auth()
        )
        assert imported.status_code == 201, imported.text
        digest = imported.json()["hash"]
        renamed = await http.patch(
            f"/api/v1/images/{digest}",
            json={"name": "fedora-43"},
            headers=auth(),
        )
        assert renamed.status_code == 200, renamed.text
        # An image a workspace references refuses the remove; a
        # second, unreferenced archive serves the removal frame.
        build_containerdisk(archive, name="debian-13", version="2026.09")
        spare = await http.post(
            "/api/v1/images", json={"source": str(archive)}, headers=auth()
        )
        assert spare.status_code == 201, spare.text
        removed = await http.delete(
            f"/api/v1/images/{spare.json()['hash']}", headers=auth()
        )
        assert removed.status_code == 200, removed.text
    finally:
        frames = []
        while not queue.empty():
            frames.append(json.loads(await queue.get()))
    changed = [frame for frame in frames if frame["event"] == "image.changed"]
    assert [frame["data"]["ref"] for frame in changed] == [
        "fedora-42:2026.10",
        "fedora-43:2026.10",
        "debian-13:2026.09",
        spare.json()["hash"],
    ]


# --- pending and unlock (#514) --------------------------------------------


def unlock_body(placeholder_id: int, value: str) -> dict:
    return {"values": [{"placeholder_id": placeholder_id, "value": value}]}


async def test_pending_serves_blobs_and_opens_the_window(client) -> None:
    """GET pending (#514): every row's ciphertext blobs — one per
    recipient workspace, base64 on the wire, decryptable by the
    workspace identity's private half — beside the staleness map
    and the cache's lock state. The probe row rides along: its
    credential is public and its boot-time seeding warmed it."""
    http, app, _stub = client
    pair = await seed_workspace(app)
    assert pair is not None
    private_pem, _public = pair
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    pending = await http.get("/api/v1/secrets/pending", headers=auth())
    assert pending.status_code == 200
    rows = {entry["name"]: entry for entry in pending.json()}
    ours = rows["github_api"]
    assert ours["id"] == row["id"]
    assert [b["recipient"] for b in ours["blobs"]] == ["ws-sec"]
    import base64

    from msks.agecrypto import decrypt

    ciphertext = base64.b64decode(ours["blobs"][0]["ciphertext"])
    assert (
        decrypt(ciphertext, private_pem.encode(), lambda: b"")
        == b"ghp-real-token"
    )
    assert ours["staleness"] == {"missing": [], "stale": []}
    assert ours["unlocked"] is True  # the mint warmed its own cache
    # The probe row's plaintext stays warm from its boot-time seed.
    assert rows["probe"]["unlocked"] is True


async def test_unlock_accepts_reencrypts_and_rearms(client) -> None:
    """POST unlock (#514): pending opens the window, the unlock's
    values enter the cache (this POST is the session the timer
    resets on), and the row's blobs re-encrypt to its CURRENT
    recipient set — a workspace key rotated after the mint heals
    here, the fresh blob decrypting under the new key alone."""
    http, app, _stub = client
    from sqlalchemy import update
    from testkeys import mint as mint_key

    _pem_a, public_a = mint_key("ed25519")
    old_pem_b, old_public_b = mint_key("ed25519")
    await app.state.model.create_workspace(
        VmSpec(
            workspace_id="ws-a",
            kernel=Path("/k"),
            rootfs=Path("/r"),
            ssh_pubkey=public_a,
        )
    )
    await app.state.model.create_workspace(
        VmSpec(
            workspace_id="ws-b",
            kernel=Path("/k"),
            rootfs=Path("/r"),
            ssh_pubkey=old_public_b,
        )
    )
    row = (
        await http.post(
            "/api/v1/secrets",
            json={
                "workspaces": ["ws-a", "ws-b"],
                "name": "github_api",
                "dests": ["api.github.com"],
                "value": "ghp-real-token",
            },
            headers=auth(),
        )
    ).json()
    # ws-b's key rotates after the mint: its blob reads stale.
    new_pem_b, new_public_b = mint_key("ed25519")
    engine = app.state.model.engine()
    from msks.model.workspaces import Workspace

    async with engine.begin() as conn:
        await conn.execute(
            update(Workspace)
            .where(Workspace.id == "ws-b")
            .values(ssh_pubkey=new_public_b)
        )
    staleness = await app.state.model.secret_blob_staleness(row["id"])
    assert staleness == {"missing": [], "stale": ["ws-b"]}
    assert await http.get("/api/v1/secrets/pending", headers=auth())
    reply = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row["id"], "ghp-real-token"),
        headers=auth(),
    )
    assert reply.status_code == 200
    assert reply.json()["unlocked"] == [row["id"]]
    assert reply.json()["rows"][0]["staleness"] == {
        "missing": [],
        "stale": [],
    }
    # The cache holds the plaintext: the row fetch reads unlocked.
    fetched = await http.get(f"/api/v1/secrets/{row['id']}", headers=auth())
    assert fetched.json()["locked"] is False
    # The fresh ws-b blob decrypts under the NEW key — and the
    # old key opens nothing anymore.
    from msks.agecrypto import decrypt

    blobs = {
        b["recipient"]: b
        for b in await app.state.model.secret_blobs(row["id"])
    }
    assert set(blobs) == {"ws-a", "ws-b"}
    assert (
        decrypt(blobs["ws-b"]["ciphertext"], new_pem_b.encode(), lambda: b"")
        == b"ghp-real-token"
    )


async def test_unlock_refuses_a_row_never_served(client) -> None:
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    refused = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row["id"], "ghp-real-token"),
        headers=auth(),
    )
    assert refused.status_code == 422
    assert (
        "was not served in the live session window" in refused.json()["detail"]
    )
    assert "pending" in refused.json()["detail"]
    missing = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(9999, "x"),
        headers=auth(),
    )
    assert missing.status_code == 404


async def test_unlock_refuses_after_the_window_expires(client) -> None:
    """The served window is the clock's, not the socket's: once
    the deadline passes, an unlock without a fresh pending read is
    refused by name."""
    http, app, _stub = client
    await seed_workspace(app)
    # The window is pinned short BEFORE the mint: the deadline
    # stamps at store time, whatever the later setting says.
    app.state.settings.secret_store.unlock_timeout_s = 900.0
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    await http.get("/api/v1/secrets/pending", headers=auth())
    from datetime import timedelta

    real_clock = app.state.secrets.plain._clock
    base = real_clock()

    def later():
        return base + timedelta(seconds=901)

    app.state.secrets.plain._clock = later
    refused = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row["id"], "ghp-real-token"),
        headers=auth(),
    )
    app.state.secrets.plain._clock = real_clock
    assert refused.status_code == 422
    assert "live session window" in refused.json()["detail"]


async def test_the_row_fetch_and_pending_read_the_lock(client) -> None:
    """Unlock warms, expiry cools — both observable through the
    row fetch and the pending list (#508's acceptance), and a
    pending read (any read) never resets the value's window: only
    the unlock POST does."""
    http, app, _stub = client
    await seed_workspace(app)
    # The window is pinned short BEFORE the mint: the deadline
    # stamps at store time, whatever the later setting says.
    app.state.settings.secret_store.unlock_timeout_s = 900.0
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    fetched = await http.get(f"/api/v1/secrets/{row['id']}", headers=auth())
    assert fetched.json()["locked"] is False
    from datetime import timedelta

    real_clock = app.state.secrets.plain._clock
    base = real_clock()

    def later():
        return base + timedelta(seconds=901)

    app.state.secrets.plain._clock = later
    # A pending read does not extend the window.
    await http.get("/api/v1/secrets/pending", headers=auth())
    fetched = await http.get(f"/api/v1/secrets/{row['id']}", headers=auth())
    assert fetched.json()["locked"] is True
    pending = await http.get("/api/v1/secrets/pending", headers=auth())
    entry = next(e for e in pending.json() if e["name"] == "github_api")
    assert entry["unlocked"] is False
    app.state.secrets.plain._clock = real_clock


async def test_unlock_strips_and_refuses_empty_values(client) -> None:
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    await http.get("/api/v1/secrets/pending", headers=auth())
    stripped = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row["id"], "  ghp-fresh  \n"),
        headers=auth(),
    )
    assert stripped.status_code == 200
    assert (
        app.state.secrets.plain.read(daemon_ref(["ws-sec"], "github_api"))
        == "ghp-fresh"
    )
    await http.get("/api/v1/secrets/pending", headers=auth())
    empty = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row["id"], "  \n "),
        headers=auth(),
    )
    assert empty.status_code == 422
    assert "value is empty" in empty.json()["detail"]


async def test_mint_refuses_a_keyless_workspace_by_name(client) -> None:
    http, app, _stub = client
    await seed_workspace(app, key_type=None)
    refused = await http.post(
        "/api/v1/secrets", json=mint_body(), headers=auth()
    )
    assert refused.status_code == 422
    assert "ws-sec" in refused.json()["detail"]
    assert "no ssh public key" in refused.json()["detail"]
    listing = await http.get("/api/v1/secrets", headers=auth())
    assert operator_rows(listing.json()) == []


async def test_mint_refuses_an_incapable_key_type_by_name(client) -> None:
    """A workspace keyed outside the crypto leaf's capable set
    (ssh-ed25519, ssh-rsa) takes the named refusal naming the
    workspace and the constraint."""
    http, app, _stub = client
    await seed_workspace(app, key_type="ecdsa")
    refused = await http.post(
        "/api/v1/secrets", json=mint_body(), headers=auth()
    )
    assert refused.status_code == 422
    assert "ws-sec" in refused.json()["detail"]
    assert "ecdsa-sha2-nistp256" in refused.json()["detail"]
    assert "ssh-ed25519 or ssh-rsa" in refused.json()["detail"]


async def test_a_daemon_wide_mint_skips_incapable_acceptors(client) -> None:
    """A daemon-wide row mints one blob per accepting workspace
    whose key can receive it (#514): an incapable acceptor is
    skipped — it reads back from staleness — and a daemon with no
    capable acceptor at all takes the named refusal."""
    http, app, _stub = client
    await seed_workspace(app, "ws-capable", key_type="ed25519")
    await seed_workspace(app, "ws-ecdsa", key_type="ecdsa")
    minted = await http.post(
        "/api/v1/secrets",
        json={"name": "shared", "dests": ["api.github.com"], "value": "v"},
        headers=auth(),
    )
    assert minted.status_code == 201
    blobs = await app.state.model.secret_blobs(minted.json()["id"])
    assert [b["recipient"] for b in blobs] == ["ws-capable"]
    staleness = await app.state.model.secret_blob_staleness(
        minted.json()["id"]
    )
    assert staleness["missing"] == ["ws-ecdsa"]


async def test_a_daemon_wide_mint_with_no_capable_acceptor_is_refused(
    client,
) -> None:
    http, app, _stub = client
    await seed_workspace(app, "ws-ecdsa", key_type="ecdsa")
    refused = await http.post(
        "/api/v1/secrets",
        json={"name": "shared", "dests": ["api.github.com"], "value": "v"},
        headers=auth(),
    )
    assert refused.status_code == 422
    assert "no accepting workspace" in refused.json()["detail"]


async def test_revoke_drops_the_rows_blobs(client) -> None:
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    assert await app.state.model.secret_blobs(row["id"])
    revoked = await http.delete(f"/api/v1/secrets/{row['id']}", headers=auth())
    assert revoked.status_code == 200
    assert await app.state.model.secret_blobs(row["id"]) == []


# --- the zero unlock window's session rule (#514) --------------------------


def test_a_zero_window_drops_plaintext_on_operator_disconnect(
    tmp_path: Path,
) -> None:
    """``MSKSD_SECRET_STORE_UNLOCK_TIMEOUT_S=0``: plaintext lives
    only while an operator websocket stands — an HTTP-only unlock
    holds nothing past its reply, the last socket's disconnect
    drops the session, and the row fetch reads locked again
    (#508's zero rule, #514 review's counter semantics)."""
    from fastapi.testclient import TestClient
    from msks.spec.probe import PROBE_SECRET_B64

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "api.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
        secret_store=SecretStoreSettings(unlock_timeout_s=0.0),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    api = build_api(app)
    with TestClient(api) as client:
        probe_id = client.get("/api/v1/probe", headers=auth()).json()[
            "placeholder_id"
        ]
        # An HTTP-only flow cannot even open the served window: no
        # session stands, so the unlock is refused outright.
        pending = client.get("/api/v1/secrets/pending", headers=auth())
        probe = next(e for e in pending.json() if e["name"] == "probe")
        assert probe["unlocked"] is False
        refused = client.post(
            "/api/v1/secrets/unlock",
            json=unlock_body(probe_id, PROBE_SECRET_B64),
            headers=auth(),
        )
        assert refused.status_code == 422
        assert "live session window" in refused.json()["detail"]
        # The same flow with a socket connected holds: served,
        # unlocked, still unlocked while the socket stands, and
        # dropped by the last disconnect.
        with client.websocket_connect("/api/v1/events", headers=auth()):
            client.get("/api/v1/secrets/pending", headers=auth())
            unlocked = client.post(
                "/api/v1/secrets/unlock",
                json=unlock_body(probe_id, PROBE_SECRET_B64),
                headers=auth(),
            )
            assert unlocked.status_code == 200
            fetched = client.get(f"/api/v1/secrets/{probe_id}", headers=auth())
            assert fetched.json()["locked"] is False  # session stands
        fetched = client.get(f"/api/v1/secrets/{probe_id}", headers=auth())
        assert fetched.json()["locked"] is True  # the last socket left


# --- the #514 review's regression suite ------------------------------------


async def test_an_empty_recipient_set_keeps_the_rows_blobs(client) -> None:
    """The review's blocker: an unlock whose current recipient set
    is empty (every accepting workspace flipped to scoped, say)
    must KEEP the row's existing blobs — they are the only
    ciphertext copies of the value, and a replace-all write with
    no recipients would drop them for good. The unlock still
    succeeds and the cache still warms."""
    http, app, _stub = client
    await seed_workspace(app)
    minted = await http.post(
        "/api/v1/secrets",
        json={"name": "shared", "dests": ["api.github.com"], "value": "v"},
        headers=auth(),
    )
    assert minted.status_code == 201
    row_id = minted.json()["id"]
    blobs = await app.state.model.secret_blobs(row_id)
    assert [b["recipient"] for b in blobs] == ["ws-sec"]
    # The acceptor exempts itself: the daemon-wide row's eligible
    # recipient set becomes empty.
    await app.state.model.set_secret_coverage("ws-sec", "scoped")
    await http.get("/api/v1/secrets/pending", headers=auth())
    reply = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row_id, "v"),
        headers=auth(),
    )
    assert reply.status_code == 200
    after = await app.state.model.secret_blobs(row_id)
    assert [b["recipient"] for b in after] == ["ws-sec"]  # kept whole
    assert app.state.secrets.plain.read(daemon_ref([], "shared")) == "v"


async def test_a_reencryption_failure_answers_503_with_the_cache_warm(
    client, monkeypatch
) -> None:
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    await http.get("/api/v1/secrets/pending", headers=auth())

    async def refuse_write(placeholder_id, blobs):
        raise OSError("blob write refused")

    monkeypatch.setattr(app.state.model, "write_secret_blobs", refuse_write)
    failed = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row["id"], "ghp-fresh"),
        headers=auth(),
    )
    assert failed.status_code == 503
    assert "re-encryption failed" in failed.json()["detail"]
    # The operator's unlock stood: the cache is warm.
    assert (
        app.state.secrets.plain.read(daemon_ref(["ws-sec"], "github_api"))
        == "ghp-fresh"
    )


async def test_an_unlock_leaves_the_audit_and_event_trail(
    client, caplog
) -> None:
    http, app, _stub = client
    caplog.set_level(logging.INFO, logger="msks.events")
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    queue = app.state.hub.subscribe()
    await http.get("/api/v1/secrets/pending", headers=auth())
    reply = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row["id"], "ghp-real-token"),
        headers=auth(),
    )
    assert reply.status_code == 200
    audit = await http.get("/api/v1/secrets/audit", headers=auth())
    kinds = [event["kind"] for event in audit.json()]
    assert kinds.count("unlock") == 1
    import json as json_mod

    frame = json_mod.loads(queue.get_nowait())
    assert frame["event"] == "secret.unlock"
    assert frame["data"]["name"] == "github_api"
    assert frame["data"]["placeholder_id"] == row["id"]
    # #762: the unlock holds the plaintext in hand one refactor
    # away — the journaled frame must carry no value and no
    # sentinel.
    lines = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "msks.events"
    ]
    unlocked = next(line for line in lines if line["event"] == "secret.unlock")
    assert "value" not in unlocked["data"]
    assert "sentinel" not in unlocked["data"]
    assert "ghp-real-token" not in json_mod.dumps(unlocked)


async def test_an_unlock_for_a_revoked_row_answers_404(client) -> None:
    """The unlock's mutate half holds the store lock, so a revoke
    that lands between pending and unlock removes the row before
    any blob write — the unlock answers 404, never writing orphan
    ciphertext behind a deleted row."""
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    await http.get("/api/v1/secrets/pending", headers=auth())
    await http.delete(f"/api/v1/secrets/{row['id']}", headers=auth())
    gone = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row["id"], "ghp-real-token"),
        headers=auth(),
    )
    assert gone.status_code == 404
    assert await app.state.model.secret_blobs(row["id"]) == []


async def test_the_probe_row_rearms_on_every_boot(client) -> None:
    """The seeded probe row's public credential re-enters the
    cache at every startup (the seed's re-arm half): a restart
    leaves the probe swapping, not locked behind a window that
    died with the previous process."""
    http, app, _stub = client
    db_path = app.state.settings.server.db_path
    await seed_workspace(app)
    await http.get("/api/v1/secrets/pending", headers=auth())
    settings = Settings(
        vmm=VmmSettings(state_dir=app.state.settings.vmm.state_dir),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=db_path,
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    second = build_app(settings)
    second.state.microvm = StubMicrovm()
    api2 = build_api(second)
    async with api2.router.lifespan_context(api2):
        # The second boot re-armed the probe row without an
        # operator: the credential is public and the probe needs
        # no session to keep working.
        secrets = second.state.secrets
        assert secrets is not None
        assert secrets.plain.knows(daemon_ref([], "probe"))
        # And the re-arm re-encrypted the row's blobs to the
        # workspace that exists by then.
        model = second.state.model
        assert model is not None
        probe_row = await model.placeholder_for([], "probe")
        assert probe_row is not None
        blobs = await model.secret_blobs(probe_row["id"])
        assert [b["recipient"] for b in blobs] == ["ws-sec"]


# --- the delta round's regression suite (#514 review) ----------------------


async def test_a_failing_re_arm_never_kills_the_boot(
    client, monkeypatch
) -> None:
    """The boot-time re-arm is best-effort: a blob write that
    raises leaves the daemon up and the row exactly as it stood
    (#514 review, delta — the first-boot seed's own posture)."""
    http, app, _stub = client
    db_path = app.state.settings.server.db_path
    state_dir = app.state.settings.vmm.state_dir
    await seed_workspace(app)

    async def refuse_write(placeholder_id, blobs):
        raise OSError("disk full at re-arm")

    settings = Settings(
        vmm=VmmSettings(state_dir=state_dir),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=db_path, bootstrap_token=TOKEN, event_poll_s=10.0
        ),
    )
    monkeypatch.setattr(
        "msks.server.api.secrets.probe.arm_probe_row", refuse_write
    )
    second = build_app(settings)
    second.state.microvm = StubMicrovm()
    api2 = build_api(second)
    async with api2.router.lifespan_context(api2):
        # The daemon stood the boot up: the row lives, simply not
        # re-armed by this pass.
        model = second.state.model
        assert model is not None
        probe = await model.placeholder_for([], "probe")
        assert probe is not None


async def test_the_probe_read_rearms_the_row(client) -> None:
    """GET /api/v1/probe re-arms the row (#514 review, delta): an
    expired window heals on the read, without an operator."""
    http, app, _stub = client
    from datetime import timedelta

    probe = await app.state.model.placeholder_for([], "probe")
    # The window is pinned short and the row re-armed under it (the
    # boot-time arm stamped the live default; a store's deadline
    # stamps at store time).
    app.state.settings.secret_store.unlock_timeout_s = 900.0
    assert (await http.get("/api/v1/probe", headers=auth())).status_code == 200
    real_clock = app.state.secrets.plain._clock
    base = real_clock()

    def later():
        return base + timedelta(seconds=901)

    app.state.secrets.plain._clock = later
    fetched = await http.get(f"/api/v1/secrets/{probe['id']}", headers=auth())
    assert fetched.json()["locked"] is True  # the window died
    read = await http.get("/api/v1/probe", headers=auth())
    app.state.secrets.plain._clock = real_clock
    assert read.status_code == 200
    fetched = await http.get(f"/api/v1/secrets/{probe['id']}", headers=auth())
    assert fetched.json()["locked"] is False  # the read re-armed it


async def test_the_unlock_reply_names_a_skipped_refresh(client) -> None:
    """A row whose eligible set is empty keeps its blobs and the
    reply says so (`refreshed: false`) — the operator can tell the
    write was skipped (#514 review, delta nit)."""
    http, app, _stub = client
    await seed_workspace(app)
    minted = await http.post(
        "/api/v1/secrets",
        json={"name": "shared", "dests": ["api.github.com"], "value": "v"},
        headers=auth(),
    )
    row_id = minted.json()["id"]
    await app.state.model.set_secret_coverage("ws-sec", "scoped")
    await http.get("/api/v1/secrets/pending", headers=auth())
    reply = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row_id, "v"),
        headers=auth(),
    )
    assert reply.status_code == 200
    assert reply.json()["rows"][0]["refreshed"] is False
    # And a healing unlock names its write.
    await app.state.model.set_secret_coverage("ws-sec", "all")
    await http.get("/api/v1/secrets/pending", headers=auth())
    healed = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row_id, "v"),
        headers=auth(),
    )
    assert healed.json()["rows"][0]["refreshed"] is True


async def test_a_503_unlock_still_leaves_the_trail(
    client, monkeypatch
) -> None:
    """The audit row and event precede the re-encryption: a write
    failure 503s with the unlock's trail already recorded
    (#514 review, delta nit)."""
    http, app, _stub = client
    await seed_workspace(app)
    row = (
        await http.post("/api/v1/secrets", json=mint_body(), headers=auth())
    ).json()
    await http.get("/api/v1/secrets/pending", headers=auth())

    async def refuse_write(placeholder_id, blobs):
        raise OSError("blob write refused")

    monkeypatch.setattr(app.state.model, "write_secret_blobs", refuse_write)
    failed = await http.post(
        "/api/v1/secrets/unlock",
        json=unlock_body(row["id"], "ghp-fresh"),
        headers=auth(),
    )
    assert failed.status_code == 503
    audit = await http.get("/api/v1/secrets/audit", headers=auth())
    kinds = [event["kind"] for event in audit.json()]
    assert kinds.count("unlock") == 1


async def test_a_failing_re_arm_at_read_keeps_the_probe_answer(
    client, monkeypatch
) -> None:
    """The read-time re-arm is best-effort too: a blob write that
    raises logs and the endpoint still answers (#514 review,
    delta) — a read endpoint never fails because the arm could
    not."""
    http, app, _stub = client
    await seed_workspace(app)  # a keyed acceptor, so the arm writes

    async def refuse_write(placeholder_id, blobs):
        raise OSError("disk full at the read-time arm")

    monkeypatch.setattr(app.state.model, "write_secret_blobs", refuse_write)
    read = await http.get("/api/v1/probe", headers=auth())
    assert read.status_code == 200
    assert read.json()["sentinel"].startswith("mskssec2_")


async def test_the_probe_read_skips_an_unchanged_blob_rewrite(
    client, monkeypatch
) -> None:
    """The read-time arm rewrites the row's blobs only when the
    recipient set or a key hash changed (#514 review, round 3): a
    read endpoint does not rewrite the database per fetch when
    nothing changed."""
    http, app, _stub = client
    await seed_workspace(app)
    first = await http.get("/api/v1/probe", headers=auth())
    assert first.status_code == 200  # armed, blobs written

    calls = []

    async def spy_write(placeholder_id, blobs):
        calls.append(placeholder_id)
        raise AssertionError("an unchanged arm must not rewrite blobs")

    monkeypatch.setattr(app.state.model, "write_secret_blobs", spy_write)
    again = await http.get("/api/v1/probe", headers=auth())
    assert again.status_code == 200
    assert calls == []
    # A key rotation makes the next read rewrite: the hash moved.
    from sqlalchemy import update
    from testkeys import mint as mint_key

    _pem, new_public = mint_key("ed25519")
    from msks.model.workspaces import Workspace

    engine = app.state.model.engine()

    async def rotated_write(placeholder_id, blobs):
        calls.append(placeholder_id)

    monkeypatch.setattr(app.state.model, "write_secret_blobs", rotated_write)
    async with engine.begin() as conn:
        await conn.execute(
            update(Workspace)
            .where(Workspace.id == "ws-sec")
            .values(ssh_pubkey=new_public)
        )
    third = await http.get("/api/v1/probe", headers=auth())
    assert third.status_code == 200
    assert calls  # the rotation forced the rewrite


async def test_start_reconciles_the_sizes_pending_story(client) -> None:
    """The row's ``sizes_pending`` flag (#898), end to end: a
    create stands pending (no start has booted its sizes), a
    start's snapshot reconciles the pair, a topology resize while
    stopped splits it again, and the next start takes it back —
    the mounts pending story (#756) on sizes."""
    http, _app, _stub = client
    created = await http.post(
        "/api/v1/workspaces",
        json={"id": "ws-sz", "kernel": "/k", "rootfs": "/r", "cpus": 2},
        headers=auth(),
    )
    assert created.status_code == 201
    wid = created.json()["id"]
    assert created.json()["sizes_pending"] is True

    async def fetched() -> dict:
        listed = await http.get("/api/v1/workspaces", headers=auth())
        return next(r for r in listed.json() if r["id"] == wid)

    started = await http.post(
        f"/api/v1/workspaces/{wid}/start", headers=auth()
    )
    assert started.status_code == 200
    assert (await fetched())["sizes_pending"] is False
    # The resize route owns free statuses: stop first, then the
    # topology move that splits the pair.
    stopped = await http.post(f"/api/v1/workspaces/{wid}/stop", headers=auth())
    assert stopped.status_code == 200
    resized = await http.post(
        f"/api/v1/workspaces/{wid}/resize",
        json={"cpus": 4},
        headers=auth(),
    )
    assert resized.status_code == 200
    assert resized.json()["sizes_pending"] is True
    assert (await fetched())["sizes_pending"] is True
    await http.post(f"/api/v1/workspaces/{wid}/start", headers=auth())
    assert (await fetched())["sizes_pending"] is False
