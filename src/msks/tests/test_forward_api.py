"""The forward websocket (#109): auth, lookup, refusal reasons, the
byte bridge, and the forward events — against a seam whose dialer
serves a real listener."""

import asyncio
import contextlib
import json
import logging
import time

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from msks.app import build_app
from msks.events import EventHub
from msks.microvm import MicrovmError
from msks.net import NetManager
from msks.server.api import build_api
from msks.server.api.console import bridge_console
from msks.server.api.forward import forward_allowed, forward_port
from msks.server.api.streams import pump_streams
from msks.server.api.wsauth import bearer_token
from msks.settings import NetSettings, ServerSettings, Settings
from test_api import TOKEN, StubMicrovm, auth
from test_console_api import _SilentWriter, _StallSocket


class ForwardNet(NetManager):
    """The net seam for the forward route: a lazily-started echo
    listener dialed in the app's own loop (one websocket session per
    forward_stream call, recorded). ``close_after_echo`` ends each
    connection after its first answer, so a test can end the session
    from the guest side deterministically. A :class:`NetManager`
    subclass whose overrides answer from the records — the
    constructor never builds one, and no seam call reaches the real
    egress plumbing."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.tracked: list[tuple] = []
        self.untracked: list[tuple] = []
        self.refusal: str | None = None
        self.close_after_echo = False
        self._server: asyncio.Server | None = None

    async def _echo(self, reader, writer) -> None:
        while True:
            data = await reader.read(4096)
            if not data:
                break
            writer.write(data.upper())
            await writer.drain()
            if self.close_after_echo:
                break
        writer.close()

    async def forward_stream(self, workspace_id: str, port: int):
        self.calls.append((workspace_id, port))
        if self.refusal is not None:
            raise MicrovmError(self.refusal)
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

    async def start(self) -> None:
        return None  # the stub arms nothing (the settings say disabled)

    async def stop(self) -> None:
        # The lifespan calls this (app.state.net is this stub); the
        # listener lives in the same loop there, so the close is
        # ordinary server teardown.
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()


@pytest.fixture
def forward_api(tmp_path):
    settings = Settings(
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "ws.db",
            bootstrap_token=TOKEN,
            event_poll_s=0.05,
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    net = ForwardNet()
    app.state.net = net
    api = build_api(app)
    yield api, app, net
    # The TestClient context exit runs the lifespan shutdown, which
    # stops the net seam (and its listener) in the portal's loop.


def offer(token: str = TOKEN) -> dict:
    """The Authorization header a client sends with a token (#216)."""
    return auth(token)


def _make_workspace(client, egress: bool = True) -> str:
    body = {"id": "ws-f", "kernel": "/k", "rootfs": "/r", "egress": egress}
    response = client.post("/api/v1/workspaces", json=body, headers=auth())
    assert response.status_code == 201
    return response.json()["id"]  # the minted id (#246)


def test_forward_rejects_missing_token(forward_api) -> None:
    api, app, net = forward_api
    with TestClient(api) as client:
        _make_workspace(client)
        with client.websocket_connect(
            "/api/v1/workspaces/ws-f/forward/22"
        ) as s:
            with pytest.raises(WebSocketDisconnect) as caught:
                s.receive_text()
        assert caught.value.code == 4401


def test_forward_rejects_bad_token(forward_api) -> None:
    api, app, net = forward_api
    with TestClient(api) as client:
        _make_workspace(client)
        with client.websocket_connect(
            "/api/v1/workspaces/ws-f/forward/22",
            headers=offer("nope"),
        ) as s:
            with pytest.raises(WebSocketDisconnect) as caught:
                s.receive_text()
        assert caught.value.code == 4401


def test_forward_unknown_workspace_closes(forward_api) -> None:
    api, app, net = forward_api
    with TestClient(api) as client:
        with client.websocket_connect(
            "/api/v1/workspaces/nope/forward/22", headers=offer()
        ) as s:
            with pytest.raises(WebSocketDisconnect) as caught:
                s.receive_text()
        assert caught.value.code == 4404


def test_forward_rejects_non_numeric_port(forward_api) -> None:
    api, app, net = forward_api
    with TestClient(api) as client:
        _make_workspace(client)
        with client.websocket_connect(
            "/api/v1/workspaces/ws-f/forward/notaport",
            headers=offer(),
        ) as s:
            with pytest.raises(WebSocketDisconnect) as caught:
                s.receive_text()
        assert caught.value.code == 4400
        assert "port must be an integer" in caught.value.reason


def test_forward_rejects_out_of_range_port(forward_api) -> None:
    api, app, net = forward_api
    with TestClient(api) as client:
        _make_workspace(client)
        with client.websocket_connect(
            "/api/v1/workspaces/ws-f/forward/70000", headers=offer()
        ) as s:
            with pytest.raises(WebSocketDisconnect) as caught:
                s.receive_text()
        assert caught.value.code == 4400
        assert "out of range" in caught.value.reason


def test_forward_names_the_missing_nic(forward_api) -> None:
    api, app, net = forward_api
    with TestClient(api) as client:
        _make_workspace(client, egress=False)
        with client.websocket_connect(
            "/api/v1/workspaces/ws-f/forward/22", headers=offer()
        ) as s:
            with pytest.raises(WebSocketDisconnect) as caught:
                s.receive_text()
        assert caught.value.code == 4501
        assert "no NIC" in caught.value.reason
    assert net.calls == []


def test_forward_seam_error_closes(forward_api) -> None:
    api, app, net = forward_api
    net.refusal = "workspace ws-f has no live network attachment"
    with TestClient(api) as client:
        wid = _make_workspace(client)
        with client.websocket_connect(
            "/api/v1/workspaces/ws-f/forward/22", headers=offer()
        ) as s:
            with pytest.raises(WebSocketDisconnect) as caught:
                s.receive_text()
        assert caught.value.code == 4501
        assert "no live network attachment" in caught.value.reason
    assert net.calls == [(wid, 22)]


def test_forward_ignores_query_string_tokens(forward_api) -> None:
    # The token travels in the handshake's Authorization header only
    # (#216): a query-string token authenticates nothing, so it cannot
    # leak into logs as a habit that works.
    api, app, net = forward_api
    with TestClient(api) as client:
        _make_workspace(client)
        with client.websocket_connect(
            f"/api/v1/workspaces/ws-f/forward/22?token={TOKEN}"
        ) as s:
            with pytest.raises(WebSocketDisconnect) as caught:
                s.receive_text()
        assert caught.value.code == 4401


def test_forward_rejects_a_non_bearer_scheme(forward_api) -> None:
    # The Authorization header must name the Bearer scheme (#216):
    # anything else authenticates nothing.
    api, app, net = forward_api
    with TestClient(api) as client:
        _make_workspace(client)
        with client.websocket_connect(
            "/api/v1/workspaces/ws-f/forward/22",
            headers={"Authorization": "Basic zzz"},
        ) as s:
            with pytest.raises(WebSocketDisconnect) as caught:
                s.receive_text()
        assert caught.value.code == 4401


def test_forward_bridges_bytes_both_ways(forward_api) -> None:
    api, app, net = forward_api
    with TestClient(api) as client:
        wid = _make_workspace(client)
        with client.websocket_connect(
            "/api/v1/workspaces/ws-f/forward/22", headers=offer()
        ) as socket:
            socket.send_text(
                ""
            )  # an empty text frame must not break the bridge
            socket.send_bytes(b"hello ")
            socket.send_bytes(b"world\n")
            got = b""
            while b"WORLD" not in got:
                got += socket.receive_bytes()
            assert got == b"HELLO WORLD\n"
    assert net.calls == [(wid, 22)]


def test_two_forwards_run_concurrently(forward_api) -> None:
    api, app, net = forward_api
    with TestClient(api) as client:
        wid = _make_workspace(client)
        with (
            client.websocket_connect(
                "/api/v1/workspaces/ws-f/forward/22", headers=offer()
            ) as one,
            client.websocket_connect(
                "/api/v1/workspaces/ws-f/forward/8022", headers=offer()
            ) as two,
        ):
            one.send_bytes(b"first\n")
            two.send_bytes(b"second\n")
            assert one.receive_bytes() == b"FIRST\n"
            assert two.receive_bytes() == b"SECOND\n"
    # Each websocket dialed its own guest connection, port as named
    # (the two dials land in completion order, not entry order).
    assert sorted(net.calls) == [(wid, 22), (wid, 8022)]


def test_forward_publishes_open_and_closed_events(
    forward_api, monkeypatch, caplog
) -> None:
    # A publish spy beats draining the events websocket: the route
    # awaits the hub, so the recording is synchronous with the
    # session — no drain loop racing watcher noise.
    api, app, net = forward_api
    published: list[tuple[str, dict]] = []
    original = EventHub.publish

    async def spy(hub, event_type, data, owner=None):
        published.append((event_type, data))
        await original(hub, event_type, data, owner=owner)

    monkeypatch.setattr(EventHub, "publish", spy)
    # The guest service hangs up after its answer: the session ends
    # from the stream side, so the route's close path (and its
    # forward.closed) runs before any client teardown — no race.
    net.close_after_echo = True
    with TestClient(api) as client:
        wid = _make_workspace(client)
        closed = ("forward.closed", {"id": wid, "port": 22})
        with client.websocket_connect(
            "/api/v1/workspaces/ws-f/forward/22", headers=offer()
        ) as socket:
            socket.send_bytes(b"ping\n")
            assert socket.receive_bytes() == b"PING\n"
        assert ("forward.opened", {"id": wid, "port": 22}) in published
        deadline = time.monotonic() + 5
        while closed not in published and time.monotonic() < deadline:
            time.sleep(0.01)
        assert closed in published


def test_forward_publishes_journal_the_frames(
    forward_api, monkeypatch, caplog
) -> None:
    """#762: the forward family's publishes journal — the spy
    path calls the real publish, so the hub's INFO line fires for
    each frame the session publishes."""
    api, app, net = forward_api
    net.close_after_echo = True
    with caplog.at_level(logging.INFO, logger="msks.events"):
        with TestClient(api) as client:
            wid = _make_workspace(client)
            with client.websocket_connect(
                "/api/v1/workspaces/ws-f/forward/22", headers=offer()
            ) as socket:
                socket.send_bytes(b"ping\n")
                assert socket.receive_bytes() == b"PING\n"
    lines = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "msks.events"
    ]
    assert any(
        line["event"] == "forward.opened"
        and line["data"] == {"id": wid, "port": 22}
        for line in lines
    )
    # The closed line comes from a detached publish task: poll
    # for it instead of trusting loop scheduling.
    deadline = time.monotonic() + 5
    while (
        not any(line["event"] == "forward.closed" for line in lines)
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)
        lines = [
            json.loads(record.getMessage())
            for record in caplog.records
            if record.name == "msks.events"
        ]
    assert any(line["event"] == "forward.closed" for line in lines)


def test_forward_closed_publishes_before_a_cancelling_teardown(
    forward_api, monkeypatch
) -> None:
    """#108 review's race pin: a cancellation delivered into the
    route's ``wait_closed`` (CancelledError is a BaseException; the
    finally's Exception suppress misses it) must not skip the
    forward.closed event — the publish goes out before the teardown
    awaits, so a client teardown that wins the race against the
    guest-side EOF still lands the event. This is the CI-runner
    shape the open/closed test flaked on: the slow runner's client
    close reached the route first."""
    api, app, net = forward_api
    published: list[tuple[str, dict]] = []
    original = EventHub.publish

    async def spy(hub, event_type, data, owner=None):
        published.append((event_type, data))
        await original(hub, event_type, data, owner=owner)

    monkeypatch.setattr(EventHub, "publish", spy)

    class CancelledWaitWriter:
        """A writer whose wait_closed raises the teardown
        cancellation the finally's suppress cannot swallow."""

        def __init__(self, inner) -> None:
            self._inner = inner

        def write(self, data):
            return self._inner.write(data)

        async def drain(self):
            return await self._inner.drain()

        def close(self):
            return self._inner.close()

        async def wait_closed(self):
            raise asyncio.CancelledError()

    stream = net.forward_stream

    async def wrapped(workspace_id, port):
        reader, writer = await stream(workspace_id, port)
        return reader, CancelledWaitWriter(writer)

    monkeypatch.setattr(net, "forward_stream", wrapped)
    net.close_after_echo = True
    with TestClient(api) as client:
        wid = _make_workspace(client)
        with contextlib.suppress(Exception):
            with client.websocket_connect(
                "/api/v1/workspaces/ws-f/forward/22", headers=offer()
            ) as socket:
                socket.send_bytes(b"ping\n")
                assert socket.receive_bytes() == b"PING\n"
        closed = ("forward.closed", {"id": wid, "port": 22})
        deadline = time.monotonic() + 5
        while closed not in published and time.monotonic() < deadline:
            time.sleep(0.01)
        assert closed in published


def test_forward_port_parses_and_refuses() -> None:
    assert forward_port("22") == (22, None)
    assert "must be an integer" in must_err(forward_port("ssh"))
    assert "out of range" in must_err(forward_port("0"))
    assert "out of range" in must_err(forward_port("65536"))


def must_err(answer: tuple[int, str | None]) -> str:
    """The refusal reason a rejected port form produced."""
    reason = answer[1]
    assert reason is not None
    return reason


def test_bearer_token_reads_the_header() -> None:
    class Socket:
        def __init__(self, value: str) -> None:
            self.headers = {"authorization": value}

    assert bearer_token(Socket("Bearer tok")) == "tok"
    # A case-different scheme name and padding-insensitive split
    # read the same credential the REST surface would.
    assert bearer_token(Socket("bearer tok")) == "tok"
    # A non-bearer scheme, a bare scheme with no credential, and
    # no header at all authenticate nothing.
    assert bearer_token(Socket("Basic zzz")) is None
    assert bearer_token(Socket("Bearer ")) is None
    assert bearer_token(Socket("")) is None


def test_forward_allowed_passes_every_port_today(forward_api) -> None:
    # The policy seam (#108): open in v1 — a token that reached the
    # dial already owns the root console.
    api, app, net = forward_api
    row = {"id": "ws-f", "egress": True}
    assert forward_allowed(app, row, 22) is None
    assert forward_allowed(app, row, 8022) is None


async def test_pump_streams_ends_on_stream_eof() -> None:
    class Socket:
        async def receive(self):
            await asyncio.sleep(3600)  # a client that never sends

        async def send_bytes(self, data: bytes) -> None:
            return

        async def close(self, code: int = 1000, reason: str = "") -> None:
            return  # never reached: the stream's EOF ends the pump

    reader = asyncio.StreamReader()
    reader.feed_data(b"tail\n")
    reader.feed_eof()

    class Writer:
        closed = False
        buffer = b""

        def write(self, data):
            self.buffer += data

        async def drain(self):
            return

    async def on_input():
        raise AssertionError("a plain forward observes no traffic")

    await asyncio.wait_for(
        pump_streams(Socket(), reader, Writer(), on_input=on_input), 5
    )


def test_forward_refusal_from_the_policy_seam_closes_4403(
    forward_api, monkeypatch
) -> None:
    # The seam is open in v1 (#108); the route's refusal shape is
    # pinned here so port-scoped tokens land on a working branch.
    api, app, net = forward_api

    def scoped(_app, _row, _port):
        return "token does not reach port 22"

    monkeypatch.setattr("msks.server.api.forward.forward_allowed", scoped)
    with TestClient(api) as client:
        _make_workspace(client)
        with client.websocket_connect(
            "/api/v1/workspaces/ws-f/forward/22", headers=offer()
        ) as s:
            with pytest.raises(WebSocketDisconnect) as caught:
                s.receive_text()
        assert caught.value.code == 4403
        assert "does not reach" in caught.value.reason


async def test_bridge_console_stall_cancels_the_pump_tasks() -> None:
    """#103's contract, restated for the refactor: when the watchdog
    closes first, the pump's inner tasks end with it — nothing writes
    into a closed stream and no task outlives the bridge."""
    reader = asyncio.StreamReader()  # a silent guest: no echo, no EOF
    writer = _SilentWriter()
    socket = _StallSocket()
    await asyncio.wait_for(
        bridge_console(socket, reader, writer, stall_timeout_s=0.1), 5
    )
    # Let any surviving task a chance to misbehave, then require a
    # clean slate: no strays, no writes into the closed stream.
    for _ in range(10):
        await asyncio.sleep(0.01)
    assert writer.buffer == b"echo hi\n"
    strays = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task()
    ]
    assert strays == []


def test_forward_tracks_and_releases_its_stream(forward_api) -> None:
    api, app, net = forward_api
    with TestClient(api) as client:
        _make_workspace(client)
        with client.websocket_connect(
            "/api/v1/workspaces/ws-f/forward/22", headers=offer()
        ) as socket:
            socket.send_bytes(b"ping\n")
            assert socket.receive_bytes() == b"PING\n"
        # The live stream was tracked (a stop/kill can end it) and
        # released when the session ended.
        assert len(net.tracked) == 1
        assert net.untracked == net.tracked
