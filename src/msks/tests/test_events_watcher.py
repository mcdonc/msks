"""Events hub, WSS channel, and the status watcher."""

import asyncio
import json
import logging
import time
from pathlib import Path

import pytest
from ext4tools import realtools
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from msks.app import build_app
from msks.events import EventHub, close_all, relay
from msks.microvm import MicrovmError, VmSpec
from msks.server import watcher as watcher_mod
from msks.server.api import build_api
from msks.server.api.events import decider_loop
from msks.server.watcher import scan_once, scan_workspace, watch_loop
from msks.settings import NetSettings, ServerSettings, Settings, VmmSettings
from msks.spec.vm import VmInfo, VmStatus
from msks.storage import MIB
from test_api import TOKEN, StubMicrovm, auth

from msks import events


async def test_hub_pubsub() -> None:
    hub = EventHub()
    queue = hub.subscribe()
    await hub.publish("workspace.status", {"id": "a", "status": "running"})
    other = hub.subscribe()
    await hub.publish("x", {})
    assert json.loads(queue.get_nowait())["event"] == "workspace.status"
    assert not other.empty()
    hub.unsubscribe(other)
    await hub.publish("y", {})
    # "x" was delivered while subscribed; "y" must not arrive after.
    assert other.qsize() == 1
    assert not queue.empty()
    hub.unsubscribe(queue)


async def test_publish_journals_the_frame(caplog) -> None:
    """#762: every publish writes one INFO line carrying the
    whole frame — the journal is the record of events, written
    whether or not a subscriber stands."""
    hub = EventHub()
    with caplog.at_level(logging.INFO, logger="msks.events"):
        await hub.publish("workspace.status", {"id": "a", "status": "running"})
    ours = [r for r in caplog.records if r.name == "msks.events"]
    assert json.loads(ours[-1].getMessage()) == {
        "event": "workspace.status",
        "data": {"id": "a", "status": "running"},
    }
    assert ours[-1].levelname == "INFO"


#: Two uids the audience filter keys on (#1090) — the same pair
#: the owner-filter suite uses, imported here for the hub's own
#: mechanics: a viewer-scoped subscriber and an unscoped one.
VIEWER_ONE = 4242
VIEWER_TWO = 4243


async def test_owner_scoped_frames_reach_their_viewer_alone() -> None:
    """#1090: a uid-scoped subscription receives every unscoped
    frame beside its own owner's, and never another owner's; an
    unscoped subscription — the bypass shape the events socket
    registers for root and the daemon's uid — receives every
    frame whatever its audience."""
    hub = EventHub()
    scoped = hub.subscribe(viewer=VIEWER_ONE)
    unscoped = hub.subscribe()
    await hub.publish("workspace.status", {"id": "ws"})
    await hub.publish("secret.mint", {"name": "mine"}, owner=VIEWER_ONE)
    await hub.publish("secret.mint", {"name": "theirs"}, owner=VIEWER_TWO)

    def drained(queue: asyncio.Queue) -> list[dict]:
        frames = []
        while not queue.empty():
            frames.append(json.loads(queue.get_nowait()))
        return frames

    def mints(frames: list[dict]) -> list[str]:
        return [
            frame["data"]["name"]
            for frame in frames
            if frame["event"] == "secret.mint"
        ]

    scoped_frames = drained(scoped)
    unscoped_frames = drained(unscoped)
    # The unscoped frame reaches both; the owner split follows.
    assert mints(scoped_frames) == ["mine"]
    assert mints(unscoped_frames) == ["mine", "theirs"]
    transition = {"event": "workspace.status", "data": {"id": "ws"}}
    assert transition in scoped_frames
    assert transition in unscoped_frames
    hub.unsubscribe(scoped)
    hub.unsubscribe(unscoped)


async def test_a_frame_no_subscriber_receives_still_journals(caplog) -> None:
    """#762 beside #1090: the audience filter is a delivery
    concern — a publish every subscriber filters out still
    journals its frame, so the daemon's record keeps the owners'
    lifecycle whatever the sockets hold."""
    hub = EventHub()
    scoped = hub.subscribe(viewer=VIEWER_ONE)
    with caplog.at_level(logging.INFO, logger="msks.events"):
        await hub.publish("secret.mint", {"name": "x"}, owner=VIEWER_TWO)
    assert scoped.empty()
    ours = [r for r in caplog.records if r.name == "msks.events"]
    assert json.loads(ours[-1].getMessage()) == {
        "event": "secret.mint",
        "data": {"name": "x"},
    }
    hub.unsubscribe(scoped)


async def test_relay_and_close_all() -> None:
    hub = EventHub()
    queue = hub.subscribe()
    sent: list = []

    async def send(message: dict) -> None:
        sent.append(message)

    task = asyncio.create_task(relay(queue, send))
    await hub.publish("e", {"n": 1})
    close_all(hub)
    await asyncio.wait_for(task, 1)
    assert sent[0]["text"] == json.dumps({"event": "e", "data": {"n": 1}})


def api_with_stub(tmp_path: Path, settings: Settings | None = None):
    """An app over a tmp db; a caller may pass its own settings —
    the resize test's state dir belongs under tmp_path too."""
    settings = settings or Settings(
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "ws.db",
            bootstrap_token=TOKEN,
            event_poll_s=0.05,
        ),
    )
    app = build_app(settings)
    stub = StubMicrovm()
    # The stub is a duck-typed stand-in for the facade; the
    # state's annotation names the concrete class the daemon ships.
    app.state.microvm = stub  # ty: ignore[invalid-assignment]
    return build_api(app), app, stub


def test_websocket_receives_transitions(tmp_path: Path) -> None:
    api, app, stub = api_with_stub(tmp_path)
    with TestClient(api) as client:
        with client.websocket_connect(
            "/api/v1/events", headers=auth()
        ) as socket:
            # Create a workspace, then flip the seam underneath it: the
            # watcher must publish the transition within a few polls.
            created = client.post(
                "/api/v1/workspaces",
                json={"id": "ws-w", "kernel": "/k", "rootfs": "/r"},
                headers=auth(),
            )
            wid = created.json()["id"]
            stub.statuses[wid] = VmStatus.RUNNING
            seen = False
            for _ in range(80):
                message = socket.receive_json()
                if message == {
                    "event": "workspace.status",
                    "data": {"id": wid, "status": "running"},
                }:
                    seen = True
                    break
            assert seen


async def test_scan_once_publishes_transition(tmp_path: Path, caplog) -> None:
    api, app, stub = api_with_stub(tmp_path)
    async with api.router.lifespan_context(api):
        await app.state.model.create_workspace(
            VmSpec(workspace_id="ws-s", kernel=Path("/k"), rootfs=Path("/r"))
        )
        await app.state.model.create_workspace(
            VmSpec(workspace_id="ws-t", kernel=Path("/k"), rootfs=Path("/r"))
        )
        # ws-s started and then stopped: the row is at running, so the
        # seam's stopped is a transition (#491).
        await app.state.model.set_status("ws-s", "running")
        stub.statuses["ws-s"] = VmStatus.STOPPED
        stub.statuses["ws-t"] = VmStatus.RUNNING
        hub = api.state.hub
        with caplog.at_level(logging.INFO, logger="msks.events"):
            published = await scan_once(app, hub)
        assert published == 2
        assert (await app.state.model.get_workspace("ws-s"))[
            "status"
        ] == "stopped"
        assert (await app.state.model.get_workspace("ws-t"))[
            "status"
        ] == "running"
        assert await scan_once(app, hub) == 0
        # #762: the watcher's publishes journal, one line per frame.
        lines = [
            json.loads(record.getMessage())
            for record in caplog.records
            if record.name == "msks.events"
        ]
        assert {
            "event": "workspace.status",
            "data": {"id": "ws-s", "status": "stopped"},
        } in lines


async def test_watch_loop_cancellable(tmp_path: Path) -> None:
    api, app, stub = api_with_stub(tmp_path)
    async with api.router.lifespan_context(api):
        task = asyncio.create_task(watch_loop(app, api.state.hub))
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("watch_loop ignored cancellation")


async def test_wait_for_disconnect_returns_on_disconnect() -> None:
    class DisconnectingSocket:
        async def receive(self):
            raise WebSocketDisconnect(code=1000)

        async def receive_text(self):
            raise WebSocketDisconnect(code=1000)

    # The socket is a duck-typed double: the loop reads close
    # and receive alone, and the stub class carries no WebSocket.
    socket = DisconnectingSocket()
    assert (
        await decider_loop(
            None,
            socket,  # ty: ignore[invalid-argument-type]
            1,
        )
        is None
    )


def test_websocket_rejects_bad_token(tmp_path: Path) -> None:
    # The bad-token shape follows the close-code contract: the daemon
    # accepts bare and closes 4401 (the close code the clients'
    # refused handling keys on) instead of rejecting the HTTP upgrade.
    api, _app, _stub = api_with_stub(tmp_path)
    with TestClient(api) as client:
        with client.websocket_connect(
            "/api/v1/events", headers=auth("wrong")
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as caught:
                ws.receive_text()
        assert caught.value.code == 4401


def test_websocket_rejects_a_missing_auth_header(
    tmp_path: Path,
) -> None:
    # The Authorization header carries the credential (#216): a
    # handshake without it authenticates nothing.
    api, _app, _stub = api_with_stub(tmp_path)
    with TestClient(api) as client:
        with client.websocket_connect("/api/v1/events") as ws:
            with pytest.raises(WebSocketDisconnect) as caught:
                ws.receive_text()
        assert caught.value.code == 4401


async def test_watch_loop_survives_scan_errors(tmp_path: Path) -> None:
    api, app, stub = api_with_stub(tmp_path)
    async with api.router.lifespan_context(api):

        class FlakyInfo:
            def __init__(self) -> None:
                self.calls = 0

            async def info(self, workspace_id: str) -> VmInfo:
                self.calls += 1
                if self.calls == 1:
                    raise MicrovmError("transient")
                return VmInfo(workspace_id, VmStatus.ABSENT)

        await app.state.model.create_workspace(
            VmSpec(workspace_id="ws-f", kernel=Path("/k"), rootfs=Path("/r"))
        )
        flaky = FlakyInfo()
        app.state.microvm = flaky
        task = asyncio.create_task(watch_loop(app, api.state.hub))
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert flaky.calls >= 2


def test_deliver_drops_oldest_when_full() -> None:
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    events.deliver(queue, "one")
    events.deliver(queue, "two")
    assert queue.get_nowait() == "two"


async def test_scan_workspace_reports_probe_failure(tmp_path: Path) -> None:
    api, app, _stub = api_with_stub(tmp_path)
    async with api.router.lifespan_context(api):
        row = await app.state.model.create_workspace(
            VmSpec(workspace_id="ws-p", kernel=Path("/k"), rootfs=Path("/r"))
        )

        class Broken:
            async def info(self, workspace_id: str) -> VmInfo:
                raise MicrovmError("probe failed")

        app.state.microvm = Broken()
        assert await scan_workspace(app, api.state.hub, row) is False


async def test_scan_skips_absent_over_created(tmp_path: Path) -> None:
    api, app, stub = api_with_stub(tmp_path)
    async with api.router.lifespan_context(api):
        row = await app.state.model.create_workspace(
            VmSpec(workspace_id="ws-c", kernel=Path("/k"), rootfs=Path("/r"))
        )
        assert await scan_workspace(app, api.state.hub, row) is False
        assert (await app.state.model.get_workspace("ws-c"))[
            "status"
        ] == "created"


async def test_scan_keeps_created_over_stopped(tmp_path: Path) -> None:
    """#491: the seam says stopped for a never-started workspace (the vm
    directory exists from prepare, no socket), so the created row must
    survive the tick."""
    api, app, stub = api_with_stub(tmp_path)
    async with api.router.lifespan_context(api):
        row = await app.state.model.create_workspace(
            VmSpec(workspace_id="ws-n", kernel=Path("/k"), rootfs=Path("/r"))
        )
        stub.statuses["ws-n"] = VmStatus.STOPPED
        assert await scan_workspace(app, api.state.hub, row) is False
        assert (await app.state.model.get_workspace("ws-n"))[
            "status"
        ] == "created"


async def test_scan_publishes_when_row_vanishes(tmp_path: Path) -> None:
    api, app, stub = api_with_stub(tmp_path)
    async with api.router.lifespan_context(api):
        row = await app.state.model.create_workspace(
            VmSpec(workspace_id="ws-v", kernel=Path("/k"), rootfs=Path("/r"))
        )
        await app.state.model.delete_workspace("ws-v")
        stub.statuses["ws-v"] = VmStatus.RUNNING
        assert await scan_workspace(app, api.state.hub, row) is False


async def test_watch_loop_logs_scan_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch
) -> None:
    api, app, _stub = api_with_stub(tmp_path)
    async with api.router.lifespan_context(api):

        async def exploding(app, hub):
            raise RuntimeError("scan exploded")

        monkeypatch.setattr(watcher_mod, "scan_once", exploding)
        task = asyncio.create_task(watch_loop(app, api.state.hub))
        await asyncio.sleep(0.15)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("watch_loop ended before the cancel")
    assert "watcher scan failed; retrying next interval" in caplog.text
    assert "scan exploded" in caplog.text


async def test_scan_storage_publishes_pressure_changes(
    tmp_path: Path, monkeypatch
) -> None:
    """The state-disk probe is edge-triggered (#184): a pressure
    change publishes once, a steady state publishes nothing, and the
    floor can move the pressure back the other way. The probe reads
    a rigged usage — the volume under a test host's tmp carries
    whatever the host mounted, so no share of it is stable from
    host to host."""
    from msks.server.watcher import scan_storage

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "pressure.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    app = build_app(settings)
    hub = EventHub()
    queue = hub.subscribe()
    total, used = 100 * MIB, 50 * MIB
    usage = {"total": total, "used": used, "free": total - used}
    monkeypatch.setattr(watcher_mod, "state_usage", lambda state_dir: usage)
    # Both lines derive from the rigged bytes: the warn line sits
    # under the used half (so the first probe warns) and the floor
    # under the free half (so it stays out of the way).
    app.state.settings.vmm.storage_warn_pct = 100 * used // total // 2
    app.state.settings.vmm.storage_floor_mib = usage["free"] // MIB // 2
    assert await scan_storage(app, hub) is True
    message = json.loads(queue.get_nowait())
    assert message["event"] == "storage.pressure"
    assert message["data"]["pressure"] == "warn"
    assert message["data"]["free"] > 0
    # Steady state: no second publish.
    assert await scan_storage(app, hub) is False
    assert queue.empty()
    # A floor one mebibyte above the free half drags the probe to
    # critical — one more publish.
    app.state.settings.vmm.storage_floor_mib = usage["free"] // MIB + 1
    assert await scan_storage(app, hub) is True
    assert json.loads(queue.get_nowait())["data"]["pressure"] == "critical"


async def test_scan_storage_publishes_a_baseline(tmp_path: Path) -> None:
    """A fresh daemon announces its first known pressure (ok counts):
    an operator watching the event stream sees the daemon's starting
    condition without waiting for a transition."""
    from msks.server.watcher import scan_storage

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "baseline.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    app = build_app(settings)
    hub = EventHub()
    queue = hub.subscribe()
    assert await scan_storage(app, hub) is True
    message = json.loads(queue.get_nowait())
    assert message["event"] == "storage.pressure"
    assert message["data"]["pressure"] in ("ok", "warn")


async def test_pressure_warning_carries_the_grow_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#721: a prefix-mode daemon (the Lima/macOS host) logs the
    pressure line with the Mac's grow command in it — the watcher
    reads the hint from the mount settings, so the log names the
    lever the operator can actually pull."""
    import logging

    from msks.server.watcher import scan_storage
    from msks.settings import MountSettings
    from msks.spec.mounts import HOST_MODE_PREFIX

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "lever.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
        mounts=MountSettings(host_mode=HOST_MODE_PREFIX),
    )
    app = build_app(settings)
    total, used = 100 * MIB, 95 * MIB
    monkeypatch.setattr(
        watcher_mod,
        "state_usage",
        lambda state_dir: {"total": total, "used": used, "free": total - used},
    )
    app.state.settings.vmm.storage_warn_pct = 50
    with caplog.at_level(logging.WARNING):
        assert await scan_storage(app, EventHub()) is True
    assert "msks-setup-macos-host --disk" in caplog.text


@realtools
async def test_resize_publishes_the_event(tmp_path: Path) -> None:
    """A completed resize announces workspace.resized with the new
    sizes and a non-empty change list (#187 review: the payload was
    unpinned). The resize moves a genuinely formatted volume with
    the real tools, so it runs where e2fsprogs lives; the state
    dir sits under the test's tmp tree — the daemon's real state
    dir belongs to a running daemon, not the suite."""
    import httpx

    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "state"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "ws.db",
            bootstrap_token=TOKEN,
            event_poll_s=0.05,
        ),
    )
    api, app, _stub = api_with_stub(tmp_path, settings)
    async with api.router.lifespan_context(api):
        import subprocess as sp

        volume = app.state.settings.vmm.state_dir / "volumes" / "ws-evt.ext4"
        volume.parent.mkdir(parents=True, exist_ok=True)
        with volume.open("wb") as handle:
            handle.truncate(64 * 1024 * 1024)
        sp.run(
            ["mkfs.ext4", "-q", "-F", "-L", "msks-home", str(volume)],
            check=True,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api), base_url="https://t"
        ) as http:
            created = await http.post(
                "/api/v1/workspaces",
                json={
                    "id": "ws-evt",
                    "kernel": "/k",
                    "rootfs": "/r",
                    "home_mib": 64,
                },
                headers=auth(),
            )
            assert created.status_code == 201
            queue = api.state.hub.subscribe()
            try:
                resized = await http.post(
                    "/api/v1/workspaces/ws-evt/resize",
                    json={"home_mib": 128, "cpus": 4},
                    headers=auth(),
                )
                assert resized.status_code == 200
                published = None
                for _ in range(20):
                    message = json.loads(queue.get_nowait())
                    if message["event"] == "workspace.resized":
                        published = message
                        break
            finally:
                api.state.hub.unsubscribe(queue)
    assert published is not None
    assert published["data"]["home_mib"] == 128
    assert published["data"]["cpus"] == 4
    assert published["data"]["changes"]


async def test_watch_loop_sweeps_consent_on_its_deadline(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The retention sweep rides the watch loop on its own wall
    clock (hourly); a deadline already past sweeps on the first
    pass."""
    api, app, _stub = api_with_stub(tmp_path)
    app.state.settings.server.event_poll_s = 0.01
    # The sweep-now value: the deadline is always due.
    monkeypatch.setattr(watcher_mod, "PRUNE_INTERVAL_S", -1.0)
    swept = []

    async def fake_prune(now=None):
        swept.append(True)
        return 2

    app.state.model.egress_consent.prune = fake_prune
    async with api.router.lifespan_context(api):
        # Poll until the sweep lands instead of sleeping out a
        # fixed second: the loop ticks every 10ms, so a healthy
        # run finishes in tens of ms — the 1s bound is only the
        # patience a loaded CI runner needs.
        deadline = time.monotonic() + 1.0
        while not swept and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
    watcher_mod.PRUNE_INTERVAL_S = 3600.0
    assert swept


async def test_sweep_consent_logs_deletions(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="msks.server.watcher")
    api, app, _stub = api_with_stub(tmp_path)

    async def fake_prune(now=None):
        return 3

    app.state.model.egress_consent.prune = fake_prune
    await watcher_mod.sweep_consent(app)  # logged, not raised
    assert "consent: pruned 3 row(s) past retention/cap" in caplog.text


async def test_sweep_consent_quiet_when_nothing_pruned(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="msks.server.watcher")
    api, app, _stub = api_with_stub(tmp_path)

    async def fake_prune(now=None):
        return 0

    app.state.model.egress_consent.prune = fake_prune
    await watcher_mod.sweep_consent(app)
    assert "pruned" not in caplog.text


# --- placeholder expiry sweep (#198) --------------------------------------


from datetime import UTC, datetime, timedelta  # noqa: E402

from msks.model.workspaces import daemon_uid  # noqa: E402
from msks.secretstore import backend_ref, new_sentinel  # noqa: E402
from msks.server.watcher import sweep_expired_placeholders  # noqa: E402


async def seed_placeholder(
    app, workspace_id: str, name: str, expires_at=None
) -> dict:
    """A placeholder row (the sweep's unit — blobs ride the row,
    values nothing)."""
    await app.state.model.create_workspace(
        VmSpec(workspace_id=workspace_id, kernel=Path("/k"), rootfs=Path("/r"))
    )
    row = await app.state.model.create_placeholder(
        [workspace_id],
        name,
        new_sentinel(),
        ["api.example.com"],
        backend_ref(daemon_uid(), [workspace_id], name),
        expires_at,
    )
    return row


def sweep_app(tmp_path: Path):
    """An app over a real database — the sweep's whole state."""
    settings = Settings(
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "sweep.db",
            bootstrap_token=TOKEN,
            # A slow poll keeps the background watch loop out of the
            # manual sweep's way (the api fixture's 10.0, same reason).
            event_poll_s=10.0,
        ),
    )
    app = build_app(settings)
    # A stubbed seam lets the watch loop's first pass finish during
    # lifespan startup (the real seam's socket probes would delay it
    # into the test body, racing the manual sweep).
    # The stub is a duck-typed stand-in for the facade; the
    # state's annotation names the concrete class the daemon ships.
    app.state.microvm = StubMicrovm()  # ty: ignore[invalid-assignment]
    return build_api(app), app


async def test_sweep_retires_expired_and_keeps_live_rows(tmp_path) -> None:
    """An expired row is audited, removed, and its store value and
    manifest declaration cleaned; a live row and an unbounded row
    survive."""
    api, app = sweep_app(tmp_path)
    async with api.router.lifespan_context(api):
        # The watch loop's first pass can interleave with the test
        # body at any await; these tests drive the sweep by hand, so
        # the background task is cancelled up front.
        api.state.watcher.cancel()
        await seed_placeholder(
            app, "ws-a", "expired", datetime.now(UTC) - timedelta(seconds=1)
        )
        await seed_placeholder(
            app, "ws-b", "live", datetime.now(UTC) + timedelta(hours=1)
        )
        await seed_placeholder(app, "ws-c", "forever")
        hub = api.state.hub
        queue = hub.subscribe()
        swept = await sweep_expired_placeholders(app, hub)
        assert swept == 1
        rows = await app.state.model.list_placeholders()
        # The seeded probe placeholder rides along (#424): a fresh
        # daemon's first startup minted it beside the test's rows.
        assert {row["name"] for row in rows} == {
            "live",
            "forever",
            "probe",
        }
        audit = await app.state.model.list_audit()
        # The seeded probe row's startup mint rides the trail (#424).
        assert [event["kind"] for event in audit] == ["expiry", "mint"]
        assert audit[0]["name"] == "expired"
        assert audit[0]["dests"] == ["api.example.com"]
        event = json.loads(queue.get_nowait())
        assert event["event"] == "secret.expiry"
        assert event["data"]["workspace_id"] == "ws-a"
        assert event["data"]["name"] == "expired"


async def test_sweep_drops_blobs_alongside_the_row(tmp_path) -> None:
    """#514: the expiry sweep keeps its row semantics and
    additionally drops the row's ciphertext blobs — a retired
    placeholder leaves no ciphertext behind in the database."""
    api, app = sweep_app(tmp_path)
    async with api.router.lifespan_context(api):
        api.state.watcher.cancel()
        past = await seed_placeholder(
            app, "ws-a", "expired", datetime.now(UTC) - timedelta(seconds=1)
        )
        live = await seed_placeholder(
            app, "ws-b", "live", datetime.now(UTC) + timedelta(hours=1)
        )
        for row in (past, live):
            await app.state.model.write_secret_blobs(
                row["id"], {"ws-x": ("hash", b"cipher")}
            )
        hub = api.state.hub
        await sweep_expired_placeholders(app, hub)
        assert await app.state.model.secret_blobs(past["id"]) == []
        assert len(await app.state.model.secret_blobs(live["id"])) == 1


async def test_sweep_keeps_its_event_shape(tmp_path) -> None:
    """The expiry event's shape survives the #514 blob drop: the
    placeholder id and a wall-clock ts ride the frame."""
    api, app = sweep_app(tmp_path)
    async with api.router.lifespan_context(api):
        api.state.watcher.cancel()
        past = await seed_placeholder(
            app, "ws-a", "expired", datetime.now(UTC) - timedelta(seconds=1)
        )
        queue = api.state.hub.subscribe()
        await sweep_expired_placeholders(app, api.state.hub)
        event = json.loads(queue.get_nowait())
        assert event["event"] == "secret.expiry"
        assert event["data"]["placeholder_id"] == past["id"]
        assert event["data"]["ts"] > 0.0


async def test_placeholder_predicate_honors_expiry(tmp_path) -> None:
    """The per-request predicate: present-and-unexpired swaps; a
    past deadline does not (the naive-UTC round-trip included)."""
    api, app = sweep_app(tmp_path)
    async with api.router.lifespan_context(api):
        # The watch loop's first pass can interleave with the test
        # body at any await; these tests drive the sweep by hand, so
        # the background task is cancelled up front.
        api.state.watcher.cancel()
        past = await seed_placeholder(
            app, "ws-a", "expired", datetime.now(UTC) - timedelta(hours=1)
        )
        live = await seed_placeholder(
            app, "ws-b", "live", datetime.now(UTC) + timedelta(hours=1)
        )
        forever = await seed_placeholder(app, "ws-c", "forever")
        model = app.state.model
        assert await model.placeholder_valid(past["sentinel"]) is False
        assert await model.placeholder_valid(live["sentinel"]) is True
        assert await model.placeholder_valid(forever["sentinel"]) is True
        assert await model.placeholder_valid("mskssec1_unknown") is False


async def test_record_audit_rejects_unknown_kinds(tmp_path) -> None:
    api, app = sweep_app(tmp_path)
    async with api.router.lifespan_context(api):
        # The watch loop's first pass can interleave with the test
        # body at any await; these tests drive the sweep by hand, so
        # the background task is cancelled up front.
        api.state.watcher.cancel()
        row = await seed_placeholder(app, "ws-a", "x")
        with pytest.raises(ValueError, match="unknown audit kind"):
            await app.state.model.record_audit("leak", row)


async def test_list_workspace_audit_scopes_orders_and_bounds(
    tmp_path,
) -> None:
    """One workspace's audit rows, oldest first, bounded to the
    newest (#305) — the source the decider registration replays."""
    api, app = sweep_app(tmp_path)
    async with api.router.lifespan_context(api):
        api.state.watcher.cancel()
        row_a = await seed_placeholder(app, "ws-a", "x")
        row_b = await seed_placeholder(app, "ws-b", "y")
        model = app.state.model
        await model.record_audit("mint", row_a)
        await model.record_audit("mint", row_b)
        await model.record_audit("revoke", row_a)
        await model.record_audit("expiry", row_a)
        scoped = await model.list_workspace_audit("ws-a")
        # The seeded probe row is daemon-wide, so its startup mint
        # rides the workspace's trail too (#424).
        assert [row["kind"] for row in scoped] == [
            "mint",
            "mint",
            "revoke",
            "expiry",
        ]
        assert [row["workspaces"] for row in scoped] == [
            [],
            ["ws-a"],
            ["ws-a"],
            ["ws-a"],
        ]
        newest = await model.list_workspace_audit("ws-a", limit=2)
        assert [row["kind"] for row in newest] == ["revoke", "expiry"]


async def test_delete_unknown_placeholder_is_false(tmp_path) -> None:
    api, app = sweep_app(tmp_path)
    async with api.router.lifespan_context(api):
        api.state.watcher.cancel()
        assert await app.state.model.delete_placeholder(999) is False


async def test_sweep_caps_retirements_per_pass(tmp_path, monkeypatch) -> None:
    """A bulk expiry retires at most SWEEP_CAP rows per pass: the
    watcher's other duties keep their cadence through a slow store."""
    api, app = sweep_app(tmp_path)
    async with api.router.lifespan_context(api):
        api.state.watcher.cancel()
        monkeypatch.setattr(watcher_mod, "SWEEP_CAP", 1)
        past = datetime.now(UTC) - timedelta(seconds=1)
        await seed_placeholder(app, "ws-a", "one", past)
        await seed_placeholder(app, "ws-b", "two", past)
        first = await sweep_expired_placeholders(app, api.state.hub)
        assert first == 1
        assert len(await app.state.model.list_placeholders()) == 2
        second = await sweep_expired_placeholders(app, api.state.hub)
        assert second == 1
        remaining = await app.state.model.list_placeholders()
        assert [row["name"] for row in remaining] == ["probe"]
        kinds = [event["kind"] for event in await app.state.model.list_audit()]
        assert kinds == ["expiry", "expiry", "mint"]


async def test_sweep_stands_down_through_live_attachments(
    tmp_path,
) -> None:
    """The sweep's stand-down (#199/#339) iterates live attachments,
    not the retired rows' own coverage — a daemon-wide row's expiry
    disarms whatever it armed. No attachment is live in this
    fixture, so no refresh runs at all."""
    api, app = sweep_app(tmp_path)

    class Recorder:
        def __init__(self) -> None:
            self.refreshes: list[str] = []

        async def refresh(self, workspace_id: str) -> None:
            self.refreshes.append(workspace_id)

        async def on_detach(
            self, workspace_id: str
        ) -> None:  # pragma: no cover
            raise AssertionError("no attachment exists in the sweep fixture")

        async def stop(self) -> None:  # pragma: no cover
            raise AssertionError("lifespan teardown replaces the recorder")

    recorder = Recorder()
    real = app.state.interceptor
    app.state.interceptor = recorder
    async with api.router.lifespan_context(api):
        api.state.watcher.cancel()
        try:
            await seed_placeholder(
                app,
                "ws-a",
                "expired",
                datetime.now(UTC) - timedelta(seconds=1),
            )
            await app.state.model.create_placeholder(
                ["ws-a"],
                "expired2",
                new_sentinel(),
                ["api.example.com"],
                backend_ref(daemon_uid(), ["ws-a"], "expired2"),
                datetime.now(UTC) - timedelta(seconds=1),
            )
            await sweep_expired_placeholders(app, api.state.hub)
        finally:
            app.state.interceptor = real
    assert recorder.refreshes == []


async def test_refresh_disarmed_defers_one_workspace_not_its_siblings(
    tmp_path,
) -> None:
    """One workspace's failing stand-down defers only itself — the
    next interval retries it — while its sibling still stands down
    in the same pass (#260 review)."""
    api, app = sweep_app(tmp_path)

    class Recorder:
        def __init__(self) -> None:
            self.refreshes: list[str] = []
            self.refuse: set[str] = set()

        async def refresh(self, workspace_id: str) -> None:
            self.refreshes.append(workspace_id)
            if workspace_id in self.refuse:
                raise RuntimeError("nft down")

        async def on_detach(
            self, workspace_id: str
        ) -> None:  # pragma: no cover
            raise AssertionError("no attachment exists in the sweep fixture")

        async def stop(self) -> None:  # pragma: no cover
            raise AssertionError("lifespan teardown replaces the recorder")

    recorder = Recorder()
    recorder.refuse = {"ws-a"}
    real = app.state.interceptor
    app.state.interceptor = recorder
    # The stand-down iterates live attachments (#339): a daemon-wide
    # row's expiry disarms whatever it armed, so the read comes from
    # the net seam, not the expired rows' own coverage.
    real_net = app.state.net
    attached = {"ws-a": object(), "ws-b": object()}

    class AttachedNet:
        def attached_workspaces(self):
            return list(attached)

    from msks.server.watcher import refresh_disarmed

    async with api.router.lifespan_context(api):
        api.state.watcher.cancel()
        app.state.net = AttachedNet()
        try:
            expired = [
                {"workspace_id": "ws-a"},
                {"workspace_id": "ws-b"},
            ]
            await refresh_disarmed(app, expired)
        finally:
            app.state.net = real_net
            app.state.interceptor = real
    assert recorder.refreshes == ["ws-a", "ws-b"]


async def test_scan_leaves_an_in_flight_start_alone(tmp_path: Path) -> None:
    """A start in flight owns its row (#620, part #621): the
    launch's pre-socket window reads as stopped at the seam for
    seconds, and a scan crossing it must not erase the starting
    hold (or publish a spurious stopped transition) while the
    launch lives in this process. A starting row with no marker —
    a daemon died mid-launch — reconciles like any crash."""
    api, app, stub = api_with_stub(tmp_path)
    async with api.router.lifespan_context(api):
        await app.state.model.create_workspace(
            VmSpec(workspace_id="ws-i", kernel=Path("/k"), rootfs=Path("/r"))
        )
        await app.state.model.set_status("ws-i", "starting")
        stub.statuses["ws-i"] = VmStatus.STOPPED  # pre-socket seam read
        hub = api.state.hub
        app.state.starting_workspaces.add("ws-i")
        assert (
            await scan_workspace(
                app, hub, {"id": "ws-i", "status": "starting"}
            )
            is False
        )
        assert (await app.state.model.get_workspace("ws-i"))["status"] == (
            "starting"
        )
        # The crashed-start shape: same row, no in-flight marker.
        app.state.starting_workspaces.discard("ws-i")
        assert (
            await scan_workspace(
                app, hub, {"id": "ws-i", "status": "starting"}
            )
            is True
        )
        assert (await app.state.model.get_workspace("ws-i"))["status"] == (
            "stopped"
        )


async def test_scan_leaves_an_in_flight_stop_alone(tmp_path: Path) -> None:
    """A stop in flight owns its row (#789): the graceful window
    still reads running at the seam, and a scan crossing it must
    not erase the stopping mark (or publish a spurious running
    transition) while the stop lives in this process. A stopping
    row with no marker — a daemon died mid-stop — reconciles per
    the seam: running when the guest never powered off, stopped
    when it did, unknown for a wedged VMM."""
    api, app, stub = api_with_stub(tmp_path)
    async with api.router.lifespan_context(api):
        await app.state.model.create_workspace(
            VmSpec(workspace_id="ws-o", kernel=Path("/k"), rootfs=Path("/r"))
        )
        await app.state.model.set_status("ws-o", "stopping")
        stub.statuses["ws-o"] = VmStatus.RUNNING  # mid-window seam read
        hub = api.state.hub
        app.state.stopping_workspaces.add("ws-o")
        assert (
            await scan_workspace(
                app, hub, {"id": "ws-o", "status": "stopping"}
            )
            is False
        )
        assert (await app.state.model.get_workspace("ws-o"))["status"] == (
            "stopping"
        )
        # The crashed-stop shapes: same row, no in-flight marker —
        # the scan answers whatever the seam says.
        app.state.stopping_workspaces.discard("ws-o")
        assert (
            await scan_workspace(
                app, hub, {"id": "ws-o", "status": "stopping"}
            )
            is True
        )
        assert (await app.state.model.get_workspace("ws-o"))["status"] == (
            "running"
        )
        for seam, row_word in (
            (VmStatus.STOPPED, "stopped"),
            (VmStatus.UNKNOWN, "unknown"),
            (VmStatus.ABSENT, "absent"),
        ):
            await app.state.model.set_status("ws-o", "stopping")
            stub.statuses["ws-o"] = seam
            assert (
                await scan_workspace(
                    app, hub, {"id": "ws-o", "status": "stopping"}
                )
                is True
            )
            assert (await app.state.model.get_workspace("ws-o"))[
                "status"
            ] == row_word
