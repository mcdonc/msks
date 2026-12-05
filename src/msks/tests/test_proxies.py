"""The workspace proxy subsystem (#807, #808): the proxy manager's
listeners and bridges, the model's proxy rows, and the nft
admission rendering — against fakes with real sockets."""

import asyncio
import contextlib
import json
from pathlib import Path

import pytest
from msks.app import build_app
from msks.bridge import BridgeHub
from msks.microvm import VmSpec
from msks.net import NetManager
from msks.net.manager import NetAttachment
from msks.proxies import LiveProxy, ProxyManager, with_status
from msks.settings import NetSettings, ServerSettings, Settings


class FakeNet(NetManager):
    """The net seam: an echo listener behind ``forward_stream``
    (the dial the forward websocket rides), with call tracking. A
    :class:`NetManager` subclass whose overrides answer from the
    records — the constructor never builds one, and no seam call
    reaches the real egress plumbing."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.tracked: list[tuple] = []
        self.untracked: list[tuple] = []
        self.refusal: Exception | None = None
        self._server: asyncio.Server | None = None

    async def _echo(self, reader, writer) -> None:
        while True:
            data = await reader.read(4096)
            if not data:
                break
            writer.write(data.upper())
            await writer.drain()
        writer.close()

    async def forward_stream(self, workspace_id: str, port: int):
        self.calls.append((workspace_id, port))
        if self.refusal is not None:
            raise self.refusal
        if self._server is None:
            self._server = await asyncio.start_server(
                self._echo, "127.0.0.1", 0
            )
        address = self._server.sockets[0].getsockname()
        return await asyncio.open_connection(*address)

    def track_forward(self, workspace_id: str, writer) -> None:
        self.tracked.append((workspace_id, writer))

    def untrack_forward(self, workspace_id: str, writer) -> None:
        self.untracked.append((workspace_id, writer))

    def attachment(self, workspace_id: str) -> NetAttachment | None:
        return ATTACHMENT

    async def refresh_proxies(self, workspace_id: str) -> None:
        self.calls.append(("refresh", workspace_id))


def attachment() -> NetAttachment:
    return NetAttachment(
        workspace_id="ws-a",
        tap="msks-tap",
        mac="02:00:00:00:00:01",
        guest_ip="172.31.0.1",
        tap_ip="127.0.0.1",
        slice=0,
    )


ATTACHMENT = attachment()


class FakeBridge(BridgeHub):
    """The bridge seam (#1102): an echo listener behind ``dial``
    (the channel the forward direction rides), with every
    workspace's session up unless a test names it down. A
    :class:`BridgeHub` subclass whose overrides answer from the
    records — the constructor never builds one."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.refusal: Exception | None = None
        self.down: set[str] = set()
        self.causes: dict[str, str] = {}
        self._server: asyncio.Server | None = None

    def up(self, workspace_id: str) -> bool:
        return workspace_id not in self.down

    def cause(self, workspace_id: str) -> str:
        return self.causes.get(workspace_id, "no bridge session (stub)")

    async def _echo(self, reader, writer) -> None:
        while True:
            data = await reader.read(4096)
            if not data:
                break
            writer.write(data.upper())
            await writer.drain()
        writer.close()

    async def open_channel(
        self, workspace_id: str, port: int, host: str | None = None
    ):
        self.calls.append((workspace_id, port))
        if self.refusal is not None:
            raise self.refusal
        if self._server is None:
            self._server = await asyncio.start_server(
                self._echo, "127.0.0.1", 0
            )
        address = self._server.sockets[0].getsockname()
        return await asyncio.open_connection(*address)

    async def stop(self, workspace_id: str) -> None:
        self.calls.append(("stop", workspace_id))

    async def stop_all(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None


async def echo_target() -> tuple[asyncio.AbstractServer, int]:
    """A daemon-side service for the remote direction: answers in
    lower case, so a bridged byte's path reads from the answer."""

    async def serve(reader, writer) -> None:
        while True:
            data = await reader.read(4096)
            if not data:
                break
            writer.write(data.lower())
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def free_port() -> int:
    """A port the kernel confirms free (bound then released)."""
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    return port


@pytest.fixture
async def proxies(tmp_path: Path):
    app = build_app(
        Settings(
            server=ServerSettings(db_path=tmp_path / "p.db"),
            net=NetSettings(enabled=False),
        )
    )
    # build_app wires every subsystem; pin them off their unions.
    model = app.state.model
    manager = app.state.proxies
    hub = app.state.hub
    assert model is not None and manager is not None and hub is not None
    model.migrate()
    await model.create_workspace(
        VmSpec(
            workspace_id="ws-a",
            kernel=Path("/k"),
            rootfs=Path("/r"),
            egress=True,
        )
    )
    net = FakeNet()
    app.state.net = net
    bridge = FakeBridge()
    app.state.bridge = bridge
    queue = hub.subscribe()
    try:
        yield manager, model, net, queue, app, bridge
    finally:
        await bridge.stop_all()
        await model.close()


async def next_event(queue) -> tuple[str, dict]:
    """The next proxy event off the hub, its type and payload."""
    payload = await asyncio.wait_for(queue.get(), timeout=2.0)
    frame = json.loads(payload)
    return frame["event"], frame["data"]


async def create_forward_row(model, listen_port: int) -> dict:
    return await model.create_proxy(
        "ws-a", "forward", "127.0.0.1", listen_port, None, 22, "ssh"
    )


async def exchange(port: int, payload: bytes) -> bytes:
    """One round trip through a listener on loopback."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(payload)
    await writer.drain()
    answer = await asyncio.wait_for(reader.read(4096), timeout=2.0)
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return answer


async def test_forward_proxy_bridges_and_tracks(proxies) -> None:
    manager, model, net, _queue, _app, bridge = proxies
    port = await free_port()
    row = await create_forward_row(model, port)
    live = await manager.start_one(row, ATTACHMENT)
    assert live["status"] == "listening"
    assert await exchange(port, b"hello\n") == b"HELLO\n"
    # The forward direction rides the bridge (#1102), not the
    # forward websocket's tap dial.
    assert bridge.calls == [("ws-a", 22)]
    assert net.calls == []
    await manager.stop_one(row["id"])


async def test_forward_refusal_keeps_listener(proxies, caplog) -> None:
    manager, model, _net, _queue, _app, bridge = proxies
    bridge.refusal = RuntimeError("no bridge session")
    port = await free_port()
    row = await create_forward_row(model, port)
    live = await manager.start_one(row, ATTACHMENT)
    assert live["status"] == "listening"
    # The refused dial ends the connection, not the listener.
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    assert await reader.read(4096) == b""
    writer.close()
    reader2, writer2 = await asyncio.open_connection("127.0.0.1", port)
    writer2.close()
    await manager.stop_one(row["id"])


async def test_remote_proxy_bridges_to_daemon_side(proxies) -> None:
    manager, model, _net, _queue, _app, _bridge = proxies
    target, target_port = await echo_target()
    async with target:
        listen_port = await free_port()
        row = await model.create_proxy(
            "ws-a",
            "remote",
            None,
            listen_port,
            "127.0.0.1",
            target_port,
            None,
        )
        live = await manager.start_one(row, ATTACHMENT)
        assert live["status"] == "listening"
        assert await exchange(listen_port, b"UPPER\n") == b"upper\n"
        await manager.stop_one(row["id"])


async def test_remote_dead_target_ends_connection(proxies) -> None:
    manager, model, _net, _queue, _app, _bridge = proxies
    dead_port = await free_port()
    listen_port = await free_port()
    row = await model.create_proxy(
        "ws-a", "remote", None, listen_port, "127.0.0.1", dead_port, None
    )
    live = await manager.start_one(row, ATTACHMENT)
    assert live["status"] == "listening"
    reader, writer = await asyncio.open_connection("127.0.0.1", listen_port)
    assert await reader.read(4096) == b""
    writer.close()
    await manager.stop_one(row["id"])


async def test_remote_without_attachment_records_stopped(proxies) -> None:
    manager, model, _net, _queue, _app, _bridge = proxies
    row = await model.create_proxy(
        "ws-a", "remote", None, 9200, "127.0.0.1", 9200, None
    )
    live = await manager.start_one(row, None)
    assert live["status"] == "stopped"
    assert manager.status(row) == ("stopped", None)


async def test_failed_bind_records_reason_and_retries(proxies) -> None:
    manager, model, _net, queue, _app, _bridge = proxies
    port = await free_port()
    squatter = await asyncio.start_server(lambda r, w: None, "127.0.0.1", port)
    row = await create_forward_row(model, port)
    live = await manager.start_one(row, ATTACHMENT)
    assert live["status"] == "failed"
    assert live["reason"]
    assert next_event_ok(await next_event(queue), "proxy.failed")
    squatter.close()
    await squatter.wait_closed()
    live = await manager.start_one(row, ATTACHMENT)
    assert live["status"] == "listening"
    await manager.stop_one(row["id"])


def next_event_ok(event: tuple[str, dict], expected: str) -> bool:
    assert event[0] == expected
    assert event[1]["id"] == "ws-a"
    return True


async def test_start_workspace_is_idempotent(proxies) -> None:
    manager, model, _net, _queue, _app, _bridge = proxies
    port = await free_port()
    await create_forward_row(model, port)
    await manager.start_workspace("ws-a", ATTACHMENT)
    await manager.start_workspace("ws-a", ATTACHMENT)
    assert await exchange(port, b"again\n") == b"AGAIN\n"
    await manager.stop_workspace("ws-a")


async def test_stop_workspace_closes_listeners(proxies) -> None:
    manager, model, _net, queue, _app, _bridge = proxies
    port = await free_port()
    row = await create_forward_row(model, port)
    await manager.start_one(row, ATTACHMENT)
    assert next_event_ok(await next_event(queue), "proxy.listening")
    await manager.stop_workspace("ws-a")
    with pytest.raises(OSError):
        await exchange(port, b"late\n")
    assert next_event_ok(await next_event(queue), "proxy.closed")


async def test_status_of_unknown_row_is_stopped(proxies) -> None:
    manager, _model, _net, _queue, _app, _bridge = proxies
    assert manager.status({"id": 999}) == ("stopped", None)


async def test_forward_row_reads_the_bridge_state(proxies) -> None:
    """A bound forward row is listening exactly while the
    workspace's bridge session stands (#1102); down, it records
    the bridge's named cause."""
    manager, model, _net, _queue, _app, bridge = proxies
    port = await free_port()
    row = await create_forward_row(model, port)
    await manager.start_one(row, ATTACHMENT)
    assert manager.status(row) == ("listening", None)
    bridge.down.add("ws-a")
    bridge.causes["ws-a"] = "bridge session ended — retry"
    assert manager.status(row) == ("failed", "bridge session ended — retry")
    bridge.down.clear()
    assert manager.status(row) == ("listening", None)
    await manager.stop_one(row["id"])


async def test_forward_row_without_a_bridge_names_it(proxies) -> None:
    """A daemon state with no bridge at all still reads an honest
    row: failed, with a cause that says so."""
    manager, model, _net, _queue, app, bridge = proxies
    port = await free_port()
    row = await create_forward_row(model, port)
    await manager.start_one(row, ATTACHMENT)
    app.state.bridge = None
    try:
        assert manager.status(row) == (
            "failed",
            "no bridge (the daemon runs no bridge)",
        )
    finally:
        app.state.bridge = bridge
    await manager.stop_one(row["id"])


async def test_bound_remote_ports_tracks_live_binds(proxies) -> None:
    """Rows alone never qualify (#807 review): only a remote
    listener that is up carries an admission, so a failed bind
    admits nothing."""
    manager, model, _net, _queue, _app, _bridge = proxies
    await create_forward_row(model, await free_port())
    remote_port = await free_port()
    await model.create_proxy(
        "ws-a", "remote", None, remote_port, "127.0.0.1", remote_port, None
    )
    assert await manager.bound_remote_ports("ws-a") == []
    await manager.start_workspace("ws-a", ATTACHMENT)
    assert await manager.bound_remote_ports("ws-a") == [remote_port]
    await manager.stop_workspace("ws-a")
    assert await manager.bound_remote_ports("ws-a") == []


async def test_events_publish_on_listener_transitions(proxies) -> None:
    manager, model, _net, queue, _app, _bridge = proxies
    port = await free_port()
    row = await create_forward_row(model, port)
    await manager.start_one(row, ATTACHMENT)
    assert next_event_ok(await next_event(queue), "proxy.listening")
    await manager.stop_one(row["id"])
    assert next_event_ok(await next_event(queue), "proxy.closed")


# --- the model layer -------------------------------------------------


async def test_proxy_rows_crud_and_cascade(tmp_path: Path) -> None:
    app = build_app(
        Settings(
            server=ServerSettings(db_path=tmp_path / "m.db"),
            net=NetSettings(enabled=False),
        )
    )
    model = app.state.model
    assert model is not None  # build_app wires the model subsystem
    model.migrate()
    await model.create_workspace(
        VmSpec(workspace_id="ws-a", kernel=Path("/k"), rootfs=Path("/r"))
    )
    await model.create_workspace(
        VmSpec(workspace_id="ws-b", kernel=Path("/k"), rootfs=Path("/r"))
    )
    row = await model.create_proxy(
        "ws-a", "forward", "127.0.0.1", 2201, None, 22, "ssh"
    )
    assert row["direction"] == "forward"
    assert row["listen_host"] == "127.0.0.1"
    assert row["target_host"] is None
    listed = await model.list_proxies("ws-a")
    assert [r["id"] for r in listed] == [row["id"]]
    assert await model.list_proxies() == listed
    fetched = await model.get_proxy("ws-a", row["id"])
    assert fetched is not None  # the row the create answered
    # created_at's tz suffix differs across the sqlite round-trip;
    # every other field rides unchanged.
    assert {k: v for k, v in fetched.items() if k != "created_at"} == {
        k: v for k, v in row.items() if k != "created_at"
    }
    assert await model.get_proxy("ws-b", row["id"]) is None
    # The update rewrites the row whole (#890); a workspace that
    # does not own the row decides nothing.
    rewritten = await model.update_proxy(
        "ws-a", row["id"], "remote", None, 9200, "localhost", 9200, "db"
    )
    assert rewritten is not None  # the owning workspace's rewrite
    assert rewritten["direction"] == "remote"
    assert rewritten["listen_host"] is None
    assert rewritten["listen_port"] == 9200
    assert rewritten["target_host"] == "localhost"
    assert rewritten["label"] == "db"
    assert (
        await model.update_proxy(
            "ws-b", row["id"], "forward", None, 2202, None, 22, None
        )
        is None
    )
    assert await model.delete_proxy("ws-b", row["id"]) is False
    assert await model.delete_proxy("ws-a", row["id"]) is True
    assert await model.list_proxies("ws-a") == []
    # The workspace delete cascades its rows.
    again = await model.create_proxy(
        "ws-a", "remote", None, 9200, "127.0.0.1", 9200, None
    )
    assert again["id"] != row["id"]
    await model.delete_workspace("ws-a")
    assert await model.list_proxies("ws-a") == []
    await model.close()


def test_with_status_merges_fields() -> None:
    assert with_status({"id": 1}, "listening", None) == {
        "id": 1,
        "status": "listening",
        "reason": None,
    }


def test_manager_constructs_plain() -> None:
    # The manager caches only the app (the ownership rule).
    manager = ProxyManager(object())
    assert manager.status({"id": 1}) == ("stopped", None)


async def test_stop_one_on_a_failed_entry_just_drops_it(proxies) -> None:
    manager, model, _net, queue, _app, _bridge = proxies
    port = await free_port()
    squatter = await asyncio.start_server(lambda r, w: None, "127.0.0.1", port)
    row = await create_forward_row(model, port)
    live = await manager.start_one(row, ATTACHMENT)
    assert live["status"] == "failed"
    assert manager.status(row) == ("failed", live["reason"])
    assert next_event_ok(await next_event(queue), "proxy.failed")
    # The failed entry has no listener: stopping it drops the
    # record without a proxy.closed event.
    await manager.stop_one(row["id"])
    assert manager.status(row) == ("stopped", None)
    assert queue.empty()
    squatter.close()
    await squatter.wait_closed()


async def test_stop_all_ends_every_listener(proxies) -> None:
    manager, model, _net, _queue, _app, _bridge = proxies
    one, two = await free_port(), await free_port()
    await create_forward_row(model, one)
    await create_forward_row(model, two)
    await manager.start_workspace("ws-a", ATTACHMENT)
    await manager.stop_all()
    for port in (one, two):
        with pytest.raises(OSError):
            await exchange(port, b"late\n")


async def test_publish_skips_a_hubless_app() -> None:
    # The shutdown-time shape: a state whose hub is absent
    # publishes nothing and raises nothing.
    from types import SimpleNamespace

    manager = ProxyManager(SimpleNamespace(state=SimpleNamespace(hub=None)))
    assert (
        await manager.publish(
            {"workspace_id": "ws", "id": 1}, "proxy.listening", None, None
        )
        is None
    )


def test_bind_point_shapes() -> None:
    from msks.proxies import bind_point

    forward = {"direction": "forward", "listen_host": None, "listen_port": 1}
    assert bind_point(forward, None) == ("127.0.0.1", 1)
    named = {**forward, "listen_host": "0.0.0.0"}
    assert bind_point(named, None) == ("0.0.0.0", 1)
    remote = {"direction": "remote", "listen_host": None, "listen_port": 2}
    assert bind_point(remote, None) is None
    assert bind_point(remote, ATTACHMENT) == ("127.0.0.1", 2)


async def test_stop_ends_in_flight_connections(proxies) -> None:
    """A stop cancels the sessions still bridging: two idle
    connections close with the listener, and the per-task cleanup
    (the discarded task records) runs for both."""
    manager, model, _net, _queue, _app, _bridge = proxies
    port = await free_port()
    row = await create_forward_row(model, port)
    await manager.start_one(row, ATTACHMENT)
    held = []
    for _ in range(2):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        held.append((reader, writer))
        await asyncio.sleep(0.05)  # the handler task registers itself
    await manager.stop_one(row["id"])
    for reader, _writer in held:
        assert await reader.read(100) == b""


async def test_handler_closes_its_stream_without_a_live_entry(proxies) -> None:
    """A connection the listener accepted after its entry left
    (a stop landing mid-accept) still gets its cleanup: the
    handler bridges and closes with no task record to keep."""
    manager, model, _net, _queue, _app, bridge = proxies
    row = await create_forward_row(model, await free_port())
    handler = manager.connect_handler(row)
    reader = asyncio.StreamReader()
    reader.feed_eof()  # nothing to bridge: the pump ends at once

    # A minimal writer stand-in: records the close.
    class Sink:
        closed = False

        def close(self):
            self.closed = True

        async def wait_closed(self):
            return None

    sink = Sink()
    bridge.refusal = RuntimeError("no bridge session")
    await handler(reader, sink)
    assert sink.closed


async def test_stop_workspace_ends_each_listener(proxies) -> None:
    manager, model, _net, _queue, _app, _bridge = proxies
    one, two = await free_port(), await free_port()
    await create_forward_row(model, one)
    await create_forward_row(model, two)
    await manager.start_workspace("ws-a", ATTACHMENT)
    await manager.stop_workspace("ws-a")
    for port in (one, two):
        with pytest.raises(OSError):
            await exchange(port, b"late\n")


async def test_stop_workspace_spares_other_workspaces(proxies) -> None:
    """The sweep skips another workspace's listener: only the
    named workspace's rows come down."""
    manager, model, _net, _queue, _app, _bridge = proxies
    mine, theirs = await free_port(), await free_port()
    await create_forward_row(model, mine)
    await model.create_proxy(
        "ws-b", "forward", "127.0.0.1", theirs, None, 22, None
    )
    await manager.start_workspace("ws-a", ATTACHMENT)
    await manager.start_workspace("ws-b", ATTACHMENT)
    await manager.stop_workspace("ws-a")
    with pytest.raises(OSError):
        await exchange(mine, b"late\n")
    assert await exchange(theirs, b"still here\n") == b"STILL HERE\n"
    await manager.stop_workspace("ws-b")


async def test_stop_one_is_bounded_by_grace(monkeypatch) -> None:
    """A stalled close cannot hold the stop past STOP_GRACE_S: the
    wait gives up, the handlers take a second cancel, and the
    stop returns (#807 review round 2)."""
    from types import SimpleNamespace

    from msks import proxies as proxies_mod

    monkeypatch.setattr(proxies_mod, "STOP_GRACE_S", 0.1)
    manager = ProxyManager(SimpleNamespace(state=SimpleNamespace(hub=None)))

    class StalledServer:
        def close(self):
            return None

        async def wait_closed(self):
            await asyncio.sleep(60)

    task = asyncio.create_task(asyncio.sleep(60))
    row = {
        "id": 1,
        "workspace_id": "ws-a",
        "direction": "forward",
        "listen_port": 1,
        "target_port": 2,
    }
    # A duck double for the close-wait walk: StalledServer is the
    # test's own class, not an asyncio.Server.
    manager._live[1] = LiveProxy(
        row=row,
        server=StalledServer(),  # ty: ignore[invalid-argument-type]
        tasks={task},
    )
    await asyncio.wait_for(manager.stop_one(1), timeout=3.0)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1.0)


async def test_a_stop_after_the_workspace_row_vanished_stays_scoped(
    proxies,
) -> None:
    """#1095: the owner captured at bind outlives the workspace
    row. A forward proxy on a never-started workspace holds its
    listener past the row's deletion until the shutdown sweep
    closes it — the close frame still reaches the captured
    owner's subscribers alone, and the owner-side subscriber
    queue receives it beside the unscoped one."""
    manager, model, _net, queue, app, _bridge = proxies
    row = await create_forward_row(model, await free_port())
    alice_q = app.state.hub.subscribe(viewer=4242)
    foreign_q = app.state.hub.subscribe(viewer=9999)
    await manager.start_one(row, None, 4242)
    assert (await next_event(queue))[0] == "proxy.listening"
    assert json.loads(alice_q.get_nowait())["event"] == "proxy.listening"
    await model.delete_workspace("ws-a")
    await manager.stop_one(row["id"])
    event, data = await next_event(queue)
    assert event == "proxy.closed"
    assert data["id"] == "ws-a"
    closed = json.loads(alice_q.get_nowait())
    assert closed["event"] == "proxy.closed"
    # The exclusion half: a foreign scoped subscriber receives
    # neither the bind's frame nor the close's — the pair pins
    # "scoped", not just "published" (same-loop broadcasts land
    # synchronously, so the empty read is deterministic).
    with pytest.raises(asyncio.QueueEmpty):
        foreign_q.get_nowait()
