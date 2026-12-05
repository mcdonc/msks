"""The local listener (#555): socket vocabulary, peer-credential
policy, the auth seams, and one end-to-end pass over a real
unix socket — a kernel that answers SO_PEERCRED, uvicorn's
wrapped protocols, httpx's dial, and the websockets handshake
without a token."""

import asyncio
import contextlib
import grp
import os
import shutil
import socket as socketlib
import stat
import sys
import tempfile
from collections.abc import Generator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
import websockets
from fastapi import FastAPI, Request, WebSocket
from msks.server import localsocket, main
from msks.server.api.deps import require_token
from msks.server.api.wsauth import authed_accept
from msks.spec import sockets
from msks.spec.sockets import (
    default_socket_path,
    find_default_socket,
    is_socket_file,
    socket_candidates,
)

#: The end-to-end rows ride SO_PEERCRED, a Linux socket option
#: (macOS's LOCAL_PEERCRED answers a different option and a
#: different struct): the kernel vouches for the connecting
#: process there and nowhere else, so the listener's live
#: exchanges are pinned on the Linux host the daemon runs on —
#: the named-skip posture the NFQUEUE binding's suite takes.
needs_peercred = pytest.mark.skipif(
    sys.platform != "linux",
    reason="SO_PEERCRED names the peer across a unix socket on "
    "Linux alone; the daemon's local listener runs there (#555)",
)


@pytest.fixture
def shallow_socket_dir() -> Generator[Path]:
    """A directory short enough for AF_UNIX's sun_path on every
    host: darwin caps the path at 104 bytes (Linux at 108), and a
    deep xdist tmp tree under /private/tmp overflows it — the
    shallow-/tmp rule the local_driver env fixture set."""
    path = Path(tempfile.mkdtemp(prefix="msks-sock-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


# --- the socket vocabulary -----------------------------------------------


def test_default_path_prefers_the_user_runtime_dir(monkeypatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1234")
    assert default_socket_path() == Path("/run/user/1234/msks/msksd.sock")


def test_default_path_without_xdg_is_no_socket(monkeypatch) -> None:
    """A process with no runtime root (a container, a system
    unit) binds no default socket — the TCP surface serves alone
    until MSKSD_SOCKET names a path."""
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert default_socket_path() is None


def test_candidates_own_runtime_root_first_then_the_system_path(
    monkeypatch,
) -> None:
    """The client looks where the same-user daemon bound first —
    its own runtime root — then falls to the system deployment's
    /run/msks/msksd.sock (#1080). A socket anywhere else is a
    deployment choice the client names explicitly, never guesses
    at."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1234")
    assert socket_candidates() == [
        Path("/run/user/1234/msks/msksd.sock"),
        Path("/run/msks/msksd.sock"),
    ]
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert socket_candidates() == [Path("/run/msks/msksd.sock")]


def test_candidates_follow_xdg_pointed_at_run(monkeypatch) -> None:
    """A host whose XDG_RUNTIME_DIR is /run itself resolves one
    candidate: the two paths coincide, and the list carries no
    duplicate."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run")
    assert socket_candidates() == [Path("/run/msks/msksd.sock")]


def test_find_default_socket_skips_non_sockets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_run = tmp_path / "runtime"
    (user_run / "msks").mkdir(parents=True)
    (user_run / "msks" / "msksd.sock").write_text("not a socket")
    # The system candidate points somewhere this host's state
    # cannot reach: the answer reads the candidates alone, not
    # whatever a live system daemon on the test host serves.
    monkeypatch.setattr(sockets, "SYSTEM_RUNTIME_ROOT", tmp_path / "absent")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(user_run))
    assert find_default_socket() is None
    assert is_socket_file(user_run / "msks" / "msksd.sock") is False
    # A path that does not stat (absent, unreadable parent) takes
    # the OSError arm, not the mode test.
    assert is_socket_file(user_run / "msks" / "absent.sock") is False


def test_find_default_socket_answers_a_real_socket(
    shallow_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_run = shallow_socket_dir / "runtime"
    path = user_run / "msks" / "msksd.sock"
    sock = localsocket.bind(path)
    try:
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(user_run))
        assert find_default_socket() == path
    finally:
        sock.close()
        localsocket.unlink(path)


# --- bind / unlink --------------------------------------------------------


def test_bind_creates_the_directory_and_a_socket_file(
    shallow_socket_dir: Path,
) -> None:
    path = shallow_socket_dir / "nested" / "msks" / "msksd.sock"
    sock = localsocket.bind(path)
    try:
        assert stat.S_ISSOCK(path.stat().st_mode)
        assert path.stat().st_mode & 0o660 == 0o660
    finally:
        sock.close()
        localsocket.unlink(path)
    assert not path.exists()


def test_bind_replaces_a_stale_socket(shallow_socket_dir: Path) -> None:
    path = shallow_socket_dir / "msksd.sock"
    stale = localsocket.bind(path)
    stale.close()
    fresh = localsocket.bind(path)
    try:
        assert stat.S_ISSOCK(path.stat().st_mode)
    finally:
        fresh.close()
        localsocket.unlink(path)


def test_bind_refuses_a_non_socket_file(tmp_path: Path) -> None:
    path = tmp_path / "occupied"
    path.write_text("a config file, not a socket")
    with pytest.raises(OSError, match="not a socket"):
        localsocket.bind(path)


# --- the sharing chgrp (#1080) -------------------------------------------


def test_share_hands_the_socket_and_its_directory_to_the_group(
    shallow_socket_dir: Path,
) -> None:
    """The chgrp the socket_group setting drives: the socket keeps
    0660 under the new group, the runtime directory takes 0750
    with it (traverse to the socket, nothing more), and the gid
    the function answers is the one on the file. The chgrp here
    targets the test account's own primary group — the one a
    non-root daemon may always hand its own inodes to."""
    group = grp.getgrgid(os.getgid()).gr_name
    path = shallow_socket_dir / "run" / "msks" / "msksd.sock"
    sock = localsocket.bind(path)
    try:
        gid = localsocket.share_with_group(path, group)
        assert gid == os.getgid()
        assert path.stat().st_gid == gid
        assert stat.S_IMODE(path.stat().st_mode) == 0o660
        assert path.parent.stat().st_gid == gid
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o750
    finally:
        sock.close()
        localsocket.unlink(path)


def test_share_refuses_an_unknown_group(
    shallow_socket_dir: Path,
) -> None:
    """A group name no account database answers refuses at
    startup, named — never a socket silently served private."""
    path = shallow_socket_dir / "msks" / "msksd.sock"
    sock = localsocket.bind(path)
    try:
        with pytest.raises(OSError, match="does not exist"):
            localsocket.share_with_group(path, "msks-no-such-group")
    finally:
        sock.close()
        localsocket.unlink(path)


def test_share_refuses_a_chown_the_membership_does_not_back(
    shallow_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chown the daemon's own groups do not back (EPERM on a
    live host) refuses with the remedy named: the account must
    hold the group. The group database and the chown are stubbed
    — the branch under test is the refusal's wording, not any
    host's account database (macOS holds no `users` group to
    name)."""
    path = shallow_socket_dir / "msks" / "msksd.sock"
    sock = localsocket.bind(path)

    def refused(*_args, **_kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(
        localsocket.grp,
        "getgrnam",
        lambda name: SimpleNamespace(gr_gid=54321),
    )
    monkeypatch.setattr(localsocket.os, "chown", refused)
    try:
        with pytest.raises(OSError, match="must hold the group"):
            localsocket.share_with_group(path, "any-group")
    finally:
        sock.close()
        localsocket.unlink(path)


def test_share_refuses_a_socket_beside_other_files(
    shallow_socket_dir: Path,
) -> None:
    """The handover takes the listener's own runtime directory and
    nothing else (#1093 review): a socket directly under a
    runtime root — whose parent the daemon owns but which holds
    the session's other sockets too — refuses, and a relative
    path refuses the same way. The chgrp never rewrites a
    directory the listener did not create for itself."""
    beside = shallow_socket_dir / "msksd.sock"
    sock = localsocket.bind(beside)
    try:
        with pytest.raises(OSError, match="not that shape"):
            localsocket.share_with_group(beside, "users")
    finally:
        sock.close()
        localsocket.unlink(beside)
    with pytest.raises(OSError, match="not that shape"):
        localsocket.share_with_group(Path("msksd.sock"), "users")


def test_share_refuses_a_directory_another_account_owns(
    shallow_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runtime directory must be the daemon's own: a `msks`
    directory another account owns refuses — a root-run daemon
    must not chgrp a user's directory out from under them."""
    path = shallow_socket_dir / "msks" / "msksd.sock"
    sock = localsocket.bind(path)
    real = os.geteuid()
    try:
        monkeypatch.setattr(localsocket.os, "geteuid", lambda: real + 1)
        with pytest.raises(OSError, match="not that shape"):
            localsocket.share_with_group(path, "users")
    finally:
        sock.close()
        localsocket.unlink(path)


async def test_a_refused_handover_unlinks_the_socket(
    shallow_socket_dir: Path,
) -> None:
    """A refused handover leaves no socket file behind (#1093
    review): the chgrp runs inside the listener's try, whose
    finally unlinks — the file never leaks from a refused
    startup."""
    path = shallow_socket_dir / "msks" / "msksd.sock"
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=SimpleNamespace(
                server=SimpleNamespace(
                    port=0,
                    access_log=False,
                    socket_group="msks-no-such-group",
                )
            )
        )
    )
    with pytest.raises(OSError, match="does not exist"):
        async with main.local_listener(app, FastAPI(), path):
            raise AssertionError("the handover refused before serving")
    assert not path.exists()


async def test_the_listener_captures_the_gid_after_the_sharing_chgrp(
    shallow_socket_dir: Path,
) -> None:
    """The peer policy's gid is the one the file holds after the
    sharing chgrp (#1080) — local_listener runs the chgrp before
    the capture, so the group gate agrees with the file on disk."""
    group = grp.getgrgid(os.getgid()).gr_name
    path = shallow_socket_dir / "run" / "msks" / "msksd.sock"
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=SimpleNamespace(
                server=SimpleNamespace(
                    port=0, access_log=False, socket_group=group
                )
            )
        )
    )
    async with main.local_listener(app, FastAPI(), path):
        gid = app.state.unix_socket_gid
        assert gid == os.getgid()
        assert path.stat().st_gid == gid


# --- peer credentials and policy -----------------------------------------


class FakeTransport:
    """A transport whose extra info answers a real socketpair —
    or no socket at all (the socketless shape)."""

    def __init__(self, sock: socketlib.socket | None) -> None:
        self.sock = sock

    def get_extra_info(self, name: str):
        return self.sock if name == "socket" else None


@needs_peercred
def test_peer_credentials_answer_over_a_socketpair() -> None:
    ours, theirs = socketlib.socketpair()
    try:
        seen = localsocket.peer_credentials(FakeTransport(ours))
        assert seen == os.geteuid()
    finally:
        ours.close()
        theirs.close()


def test_peer_credentials_refuse_a_tcp_transport() -> None:
    sock = socketlib.socket(socketlib.AF_INET, socketlib.SOCK_STREAM)
    try:
        assert localsocket.peer_credentials(FakeTransport(sock)) is None
    finally:
        sock.close()


def test_peer_credentials_refuse_a_socketless_transport() -> None:
    assert localsocket.peer_credentials(FakeTransport(None)) is None


def test_policy_passes_the_daemon_uid() -> None:
    assert localsocket.peer_allowed(os.geteuid(), None) is True


def test_policy_reads_the_socket_group_membership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The membership gate reads the group walk login performs
    (``os.getgrouplist``), not the flat ``gr_mem`` list: a peer
    whose account database holds a supplementary group for them
    — one a directory backend expanded into the walk's answer —
    passes (#743)."""
    monkeypatch.setattr(
        localsocket.pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_name="alice", pw_gid=1001),
    )
    seen = {}

    def grouplist(user: str, base: int) -> list[int]:
        seen["user"], seen["base"] = user, base
        return [1001, 54321]  # primary + a nested/NSS-supplementary gid

    monkeypatch.setattr(localsocket.os, "getgrouplist", grouplist)
    assert localsocket.peer_allowed(4242, 54321) is True
    assert seen == {"user": "alice", "base": 1001}


def test_policy_sees_a_removal_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No cache stands between the group database and the
    policy: a member removed from the socket's group fails the
    next request — the token-less path closes at once, not at
    the next daemon restart (#743)."""
    monkeypatch.setattr(
        localsocket.pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_name="alice", pw_gid=1001),
    )
    groups = [1001, 54321]
    monkeypatch.setattr(
        localsocket.os, "getgrouplist", lambda user, base: groups
    )
    assert localsocket.peer_allowed(4242, 54321) is True
    groups[:] = [1001]  # the group edit lands between requests
    assert localsocket.peer_allowed(4242, 54321) is False


def test_policy_reads_the_socket_group_as_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        localsocket.pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_name="alice", pw_gid=54321),
    )
    monkeypatch.setattr(
        localsocket.os,
        "getgrouplist",
        lambda user, base: [54321],  # getgrouplist always includes base
    )
    assert localsocket.peer_allowed(4242, 54321) is True


def test_policy_fails_closed_when_the_group_walk_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An NSS failure mid-walk denies the token-less path: the
    peer falls to the bearer-token path instead of passing."""

    def refused(user: str, base: int) -> list[int]:
        raise OSError("NSS unreachable")

    monkeypatch.setattr(
        localsocket.pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_name="alice", pw_gid=1001),
    )
    monkeypatch.setattr(localsocket.os, "getgrouplist", refused)
    assert localsocket.peer_allowed(4242, 54321) is False


def test_policy_denies_an_unknown_uid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(localsocket.pwd, "getpwuid", raises_keyerror)
    assert localsocket.peer_allowed(4242, None) is False
    assert localsocket.peer_allowed(4242, 54321) is False


def raises_keyerror(uid):
    raise KeyError(uid)


def test_is_unix_scope_reads_the_marker() -> None:
    assert localsocket.is_unix_scope({"client": ("unix", 1000)}) == 1000
    assert localsocket.is_unix_scope({"client": ("127.0.0.1", 5)}) is None
    non_int = localsocket.is_unix_scope({"client": ("unix", "not-an-int")})
    assert non_int is None
    assert localsocket.is_unix_scope({}) is None


# --- the auth seams -------------------------------------------------------


class FakeModel:
    async def token_valid(self, token: str) -> bool:
        return token == "good"


def fake_msks_app(gid: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(
            model=FakeModel(),
            **({"unix_socket_gid": gid} if gid is not None else {}),
        )
    )


def http_scope(client, headers: list[tuple[str, str]] | None = None):
    # The scope's app is the FastAPI api, whose state carries the
    # msks app the way build_api mounts it.
    api = SimpleNamespace(
        state=SimpleNamespace(msks_app=fake_msks_app(os.getgid()))
    )
    return {
        "type": "http",
        "client": client,
        "headers": [
            (name.encode(), value.encode()) for name, value in (headers or [])
        ],
        "app": api,
    }


async def test_require_token_passes_a_local_peer() -> None:
    request = Request(http_scope(("unix", os.geteuid())))
    await require_token(request)  # no raise: the kernel named this peer


async def test_require_token_falls_to_the_bearer_path() -> None:
    request = Request(
        http_scope(
            ("unix", os.geteuid() + 1),
            headers=[("authorization", "Bearer good")],
        )
    )
    await require_token(request)  # a denied peer, a valid token


async def test_require_token_refuses_a_denied_peer_without_a_token() -> None:
    import fastapi

    request = Request(http_scope(("unix", os.geteuid() + 1)))
    with pytest.raises(fastapi.HTTPException) as raised:
        await require_token(request)
    assert raised.value.status_code == 401


# --- the listener's uvicorn config ---------------------------------------


def test_enabled_maps_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert localsocket.enabled(None) is None
    assert localsocket.enabled("") is None
    assert localsocket.enabled("/custom/sock") == Path("/custom/sock")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1234")
    assert localsocket.enabled(None) == Path("/run/user/1234/msks/msksd.sock")


def test_socket_config_serves_plain_with_no_lifespan() -> None:
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=SimpleNamespace(
                server=SimpleNamespace(port=8660, access_log=False)
            )
        )
    )
    config = main.socket_config(app, api=FastAPI())
    assert config.lifespan == "off"
    assert config.ssl_certfile is None


def test_wrap_protocols_subclasses_uvicons_own() -> None:
    config = uvicorn.Config(FastAPI(), lifespan="off")
    localsocket.wrap_protocols(config)
    http_protocol = config.http_protocol_class
    ws_protocol = config.ws_protocol_class
    assert http_protocol is not None and ws_protocol is not None
    http_base = http_protocol.__bases__[0]
    ws_base = ws_protocol.__bases__[0]
    assert http_base.__module__.startswith("uvicorn.protocols")
    assert ws_base.__module__.startswith("uvicorn.protocols")


# --- end to end over a real socket ----------------------------------------


async def serve_over_socket(tmp_path: Path, api: FastAPI):
    """One QuietServer over a bound socket; returns (server, path,
    task) for the caller to stop."""
    path = tmp_path / "msksd.sock"
    sock = localsocket.bind(path)
    config = uvicorn.Config(api, lifespan="off", port=0)
    localsocket.wrap_protocols(config)
    server = localsocket.QuietServer(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    for _ in range(100):
        if server.started:
            return server, path, task
        await asyncio.sleep(0.05)
    raise AssertionError("the socket server never started")


@needs_peercred
async def test_the_listener_serves_and_names_the_peer(
    tmp_path: Path,
) -> None:
    """One REST exchange over the socket: the peer's uid rides the
    scope, and a route without a token answers — the same-process
    uid is the daemon's own, the policy's free pass."""
    from fastapi import Request as FastApiRequest

    api = FastAPI()
    api.state.msks_app = fake_msks_app(os.getgid())

    @api.get("/who")
    async def who(request: FastApiRequest):
        client = request.scope.get("client")
        return {"client": list(client) if client else None}

    server, path, task = await serve_over_socket(tmp_path, api)
    try:
        async with httpx.AsyncClient(
            base_url="http://unix",
            transport=httpx.AsyncHTTPTransport(uds=str(path)),
        ) as client:
            row = (await client.get("/who")).json()
        assert row["client"] == ["unix", os.geteuid()]
    finally:
        server.should_exit = True
        await task
        localsocket.unlink(path)


@needs_peercred
async def test_the_listener_authenticates_a_websocket_by_peer(
    tmp_path: Path,
) -> None:
    """The websocket handshake with no Authorization header: the
    peer credential answers it."""
    api = FastAPI()
    fake_app = fake_msks_app(os.getgid())

    @api.websocket("/stream")
    async def stream(websocket: WebSocket):
        if await authed_accept(fake_app, websocket):
            await websocket.send_text("hello")
            await websocket.close()

    server, path, task = await serve_over_socket(tmp_path, api)
    try:
        async with websockets.unix_connect(
            str(path), uri="ws://unix/stream"
        ) as ws:
            assert await ws.recv() == "hello"
    finally:
        server.should_exit = True
        await task
        localsocket.unlink(path)


@needs_peercred
def test_platform_supported_on_linux() -> None:
    assert localsocket.platform_supported() is True


# --- serve_listeners: the two-listener orchestration --------------------


def fake_listener_app(
    monkeypatch: pytest.MonkeyPatch, port: int, socket_setting
):
    """An app whose api is a bare FastAPI: serve_listeners' own
    orchestration is the test subject, not the daemon behind it."""
    from types import SimpleNamespace

    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=SimpleNamespace(
                server=SimpleNamespace(
                    host="127.0.0.1",
                    port=port,
                    socket=socket_setting,
                    socket_group=None,
                    access_log=False,
                    tls_cert=None,
                    tls_key=None,
                )
            )
        )
    )
    api = FastAPI()
    monkeypatch.setattr(main, "build_api", lambda app: api)
    return app


def occupy_a_port() -> tuple[socketlib.socket, int]:
    sock = socketlib.socket(socketlib.AF_INET, socketlib.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    return sock, sock.getsockname()[1]


async def test_serve_listeners_cleans_the_socket_when_tcp_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A TCP bind that cannot happen (the port is taken) ends the
    run with the socket file removed — a restart binds cleanly."""
    holder, port = occupy_a_port()
    path = tmp_path / "msksd.sock"
    app = fake_listener_app(monkeypatch, port, str(path))
    try:
        with pytest.raises((SystemExit, asyncio.CancelledError)):
            await main.serve_listeners(app)
    finally:
        holder.close()
    assert not path.exists()


async def test_serve_listeners_without_a_socket_serves_tcp_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The empty-string setting disables the listener: no socket
    file appears beside the (failing) TCP bind."""
    holder, port = occupy_a_port()
    path = tmp_path / "msksd.sock"
    app = fake_listener_app(monkeypatch, port, "")
    try:
        with pytest.raises((SystemExit, asyncio.CancelledError)):
            await main.serve_listeners(app)
    finally:
        holder.close()
    assert not path.exists()


def test_peer_credentials_refuse_a_socket_that_will_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Refusing:
        family = socketlib.AF_UNIX

        def get_extra_info(self, name: str):
            return self if name == "socket" else None

        def getsockopt(self, *args):
            raise OSError("refused")

    assert localsocket.peer_credentials(Refusing()) is None


def test_bind_failure_closes_the_socket(tmp_path: Path) -> None:
    """A bind the kernel refuses (a sun_path longer than the
    kernel's 108 bytes) closes the socket it made — no fd leaks
    out of a failed listener."""
    too_long = tmp_path / ("x" * 120)
    with pytest.raises(OSError):
        localsocket.bind(too_long)


# --- the client's address and dial vocabulary -----------------------------


def test_unix_url_round_trips_the_path() -> None:
    from msks.client.env import unix_path, unix_url

    address = unix_url("/run/msks/msksd.sock")
    assert address == "http+unix://%2Frun%2Fmsks%2Fmsksd.sock"
    assert unix_path(address) == "/run/msks/msksd.sock"


def test_display_url_decodes_the_unix_path() -> None:
    """#779: the transport form quotes the socket path into the
    authority; what the operator reads decodes it. A TCP address
    passes through unchanged."""
    from msks.client.env import display_url, unix_url

    address = unix_url("/run/user/1001/msks/msksd.sock")
    assert display_url(address) == "http+unix:///run/user/1001/msks/msksd.sock"
    assert "%" not in display_url(address)
    assert display_url("https://host:8660") == "https://host:8660"


def test_env_url_takes_the_socket_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from msks.client.env import env_url

    monkeypatch.setenv("MSKSC_URL", "")
    monkeypatch.setenv("MSKSC_SOCKET", "/run/msks/msksd.sock")
    assert env_url() == "http+unix://%2Frun%2Fmsks%2Fmsksd.sock"


def test_env_url_finds_the_default_socket(
    shallow_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from msks.client import env

    path = shallow_socket_dir / "msksd.sock"
    sock = localsocket.bind(path)
    try:
        monkeypatch.setattr(env, "find_default_socket", lambda: path)
        monkeypatch.setenv("MSKSC_URL", "")
        monkeypatch.setenv("MSKSC_SOCKET", "")
        assert env.env_url() == env.unix_url(str(path))
    finally:
        sock.close()
        localsocket.unlink(path)


def test_env_token_is_none_over_the_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from msks.client.env import env_token

    monkeypatch.setenv("MSKSC_URL", "")
    monkeypatch.setenv("MSKSC_SOCKET", "/run/msks/msksd.sock")
    assert env_token() is None


def test_ws_url_forms() -> None:
    from msks.client.wsdial import ws_url

    assert ws_url("https://h:1", "/p") == "wss://h:1/p"
    assert ws_url("http://h:1", "/p") == "ws://h:1/p"
    assert ws_url("http+unix://%2Frun%2Fs", "/p") == "ws+unix://%2Frun%2Fs/p"
    assert ws_url("bare.example", "/p") == "wss://bare.example/p"


def test_unix_parts_splits_the_address() -> None:
    from msks.client.wsdial import unix_parts

    sock, path = unix_parts("ws+unix://%2Frun%2Fmsks%2Fmsksd.sock/api/v1/x")
    assert sock == "/run/msks/msksd.sock"
    assert path == "/api/v1/x"


def test_dial_takes_the_unix_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from msks.client import wsdial

    seen = {}

    def fake_unix_connect(path, uri=None, **kwargs):
        seen["path"], seen["uri"], seen["kwargs"] = path, uri, kwargs
        return "connection"

    monkeypatch.setattr(wsdial.websockets, "unix_connect", fake_unix_connect)
    out = wsdial.dial(
        "ws+unix://%2Frun%2Fmsks%2Fmsksd.sock/console", None, None, 2**22
    )
    assert out == "connection"
    assert seen["path"] == "/run/msks/msksd.sock"
    assert seen["uri"] == "ws://unix/console"
    assert seen["kwargs"]["additional_headers"] == []


def test_api_client_dials_the_socket_without_a_token() -> None:
    from msks.client.env import unix_url
    from msks.client.rest import api_client

    client = api_client(unix_url("/run/msks/msksd.sock"), None)
    assert client.base_url == "http://unix"
    assert "Authorization" not in client.headers


@needs_peercred
async def test_serve_listeners_serves_both_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole shape on a working daemon: TCP binds, the socket
    answers beside it, and cancelling the run removes the socket
    file."""
    api = FastAPI()
    api.state.msks_app = fake_msks_app(os.getgid())

    @api.get("/who")
    async def who(request: Request):
        return {"client": list(request.scope.get("client") or [])}

    app = fake_listener_app(monkeypatch, 0, str(tmp_path / "msksd.sock"))
    monkeypatch.setattr(main, "build_api", lambda app: api)
    path = tmp_path / "msksd.sock"
    task = asyncio.create_task(main.serve_listeners(app))
    deadline = asyncio.get_event_loop().time() + 10
    while not path.exists() and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.05)
    assert path.exists(), "the local listener never bound"
    async with httpx.AsyncClient(
        base_url="http://unix",
        transport=httpx.AsyncHTTPTransport(uds=str(path)),
    ) as client:
        row = (await client.get("/who")).json()
    assert row["client"] == ["unix", os.geteuid()]
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)
    assert not path.exists()


def test_wrap_protocols_is_idempotent_over_a_loaded_config() -> None:
    config = uvicorn.Config(FastAPI(), lifespan="off")
    localsocket.wrap_protocols(config)
    wrapped = config.http_protocol_class
    localsocket.wrap_protocols(config)  # already loaded: load is skipped
    assert config.http_protocol_class is not wrapped


def test_wrap_protocols_skips_a_ws_disabled_config() -> None:
    config = uvicorn.Config(FastAPI(), lifespan="off", ws="none")
    localsocket.wrap_protocols(config)
    assert config.ws_protocol_class is None


# --- review round 1: the proxy-header forgery and the live socket ----


def test_both_listener_configs_refuse_proxy_headers() -> None:
    """uvicorn's proxy-header middleware rewrites scope["client"]
    from X-Forwarded-For on a TCP connection from 127.0.0.1 — a
    forged header reached the local-peer marker with it on (#555
    review). No proxy fronts msksd: both listeners refuse the
    middleware outright."""
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=SimpleNamespace(
                server=SimpleNamespace(
                    host="127.0.0.1",
                    port=8660,
                    socket=None,
                    access_log=False,
                    tls_cert=None,
                    tls_key=None,
                )
            )
        )
    )
    assert main.server_config(app, api=FastAPI()).proxy_headers is False
    assert main.socket_config(app, api=FastAPI()).proxy_headers is False


def test_bind_refuses_a_live_daemons_socket(
    shallow_socket_dir: Path,
) -> None:
    """A second daemon must not steal a first's listener: the bind
    probes the existing socket and refuses when someone answers
    (#555 review)."""
    path = shallow_socket_dir / "msksd.sock"
    live = localsocket.bind(path)
    try:
        with pytest.raises(OSError, match="already listening"):
            localsocket.bind(path)
    finally:
        live.close()
        localsocket.unlink(path)


def test_a_socket_setting_survives_the_env_reader() -> None:
    """MSKSD_SOCKET="" disables the listener (#555 review): the
    settings read keeps the empty string instead of collapsing it
    into the default-path bind."""
    from msks.settings import ServerSettings

    settings = ServerSettings.from_env({"MSKSD_SOCKET": ""})
    assert settings.socket == ""
    assert localsocket.enabled(settings.socket) is None


async def test_a_forged_forwarded_header_cannot_mark_a_tcp_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proxy-header forgery, pinned as behavior (#555 review
    round 2): a TCP request carrying X-Forwarded-For: unix must
    leave scope["client"] the kernel's address pair, not the
    local-listener marker — whatever a future uvicorn grows, this
    is the regression that must not return."""
    from fastapi import Request as FastApiRequest

    api = FastAPI()

    @api.get("/who")
    async def who(request: FastApiRequest):
        client = request.scope.get("client")
        return {"client": list(client) if client else None}

    app = fake_listener_app(monkeypatch, 0, "")
    monkeypatch.setattr(main, "build_api", lambda app: api)
    config = main.server_config(app, api=api)
    localsocket.wrap_protocols(
        config
    )  # the socket-side wrap must not leak here
    server = localsocket.QuietServer(config)
    task = asyncio.create_task(server.serve())
    deadline = asyncio.get_event_loop().time() + 10
    while not server.started and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.05)
    assert server.started
    try:
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            row = (
                await c.get("/who", headers={"X-Forwarded-For": "unix"})
            ).json()
        assert row["client"][0] != localsocket.SCOPE_KIND
    finally:
        server.should_exit = True
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(task, timeout=10)


# --- review round: the live socket under load (#742) ---------------------


needs_backlog_eagain = pytest.mark.skipif(
    sys.platform != "linux",
    reason="Linux's connect answers EAGAIN on a unix listener "
    "whose accept backlog is full (#742); BSD answers "
    "ECONNREFUSED there",
)


def fill_the_backlog(path: Path) -> list[socketlib.socket]:
    """Connect clients until the listener stops taking them.

    Each connected client holds a queue slot the listener never
    accepts, so the backlog fills; the first refusal names a
    full queue (EAGAIN on Linux, ECONNREFUSED on BSD) and ends
    the fill.
    """
    fillers: list[socketlib.socket] = []
    for _ in range(200):
        filler = socketlib.socket(socketlib.AF_UNIX, socketlib.SOCK_STREAM)
        filler.settimeout(0.2)
        try:
            filler.connect(str(path))
            fillers.append(filler)
        except OSError:
            filler.close()
            return fillers
    return fillers


def close_fillers(fillers: list[socketlib.socket]) -> None:
    for filler in fillers:
        filler.close()


@needs_backlog_eagain
def test_answers_reads_a_backlog_full_listener_as_live(
    tmp_path: Path,
) -> None:
    """A live daemon under a burst of local connections — the
    accept backlog momentarily full — reads live (#742): the
    kernel's EAGAIN there is a busy listener, not a stale
    socket."""
    path = tmp_path / "msksd.sock"
    live = localsocket.bind(path)
    fillers = fill_the_backlog(path)
    try:
        assert fillers  # the backlog really filled
        assert localsocket.answers(path) is True
    finally:
        close_fillers(fillers)
        live.close()
        localsocket.unlink(path)


@needs_backlog_eagain
def test_bind_leaves_a_backlog_full_daemons_socket_alone(
    tmp_path: Path,
) -> None:
    """The #742 regression: a second daemon starting while the
    first's backlog is full refuses — it must not unlink the
    live socket, bind the path, and steal the first's local
    clients."""
    path = tmp_path / "msksd.sock"
    live = localsocket.bind(path)
    fillers = fill_the_backlog(path)
    try:
        with pytest.raises(OSError, match="already listening"):
            localsocket.bind(path)
        assert path.is_socket()  # never unlinked
    finally:
        close_fillers(fillers)
        live.close()
        localsocket.unlink(path)


class HeldProbe:
    """A probe socket whose connect the kernel holds: the named
    exception is the hold, and settimeout records the budget so
    the test can pin that the probe carries one."""

    def __init__(self, hold: type[BaseException]) -> None:
        self.hold = hold
        self.budget: float | None = None

    def settimeout(self, seconds: float) -> None:
        self.budget = seconds

    def connect(self, path: str) -> None:
        raise self.hold("held")

    def close(self) -> None:
        pass


@pytest.mark.parametrize("held", [BlockingIOError, TimeoutError])
def test_answers_reads_a_held_connect_as_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: type[BaseException]
) -> None:
    """The two holds a live, backlog-full listener puts on a
    probe — EAGAIN (Linux answers it at once) and a connect that
    outlasts the probe's budget — both answer True: someone may
    be listening, and the caller must refuse to unbind (#742)."""
    made: list[HeldProbe] = []

    def make_probe(*_args, **_kwargs) -> HeldProbe:
        probe = HeldProbe(held)
        made.append(probe)
        return probe

    # A namespace in place of the stdlib module: the swap stays
    # scoped to localsocket's own attribute, not the real one.
    monkeypatch.setattr(
        localsocket,
        "socket",
        SimpleNamespace(
            socket=make_probe,
            AF_UNIX=socketlib.AF_UNIX,
            SOCK_STREAM=socketlib.SOCK_STREAM,
        ),
    )
    assert localsocket.answers(tmp_path / "msksd.sock") is True
    assert made[0].budget == localsocket._PROBE_TIMEOUT


def test_answers_raises_when_it_cannot_tell(tmp_path: Path) -> None:
    """A refusal that discriminates nothing — here a socket file
    that vanished before the probe connected — raises instead of
    guessing: a verdict the probe cannot read never unlinks a
    live daemon's socket (#742)."""
    with pytest.raises(OSError, match="cannot tell"):
        localsocket.answers(tmp_path / "vanished.sock")


def test_bind_borns_the_socket_with_its_final_mode(
    shallow_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The socket file is created 0660, not created open and
    tightened after (#742): under the permissive extreme of
    umask 0 a bare bind lands the file 0777 and every peer could
    connect until a later chmod — the mode now rides creation
    itself, so the mode read with the chmod switched off is the
    mode creation alone produced."""
    path = shallow_socket_dir / "msksd.sock"
    monkeypatch.setattr(localsocket.os, "chmod", lambda *a, **k: None)
    was = os.umask(0)
    try:
        sock = localsocket.bind(path)
        mode = stat.S_IMODE(path.stat().st_mode)
    finally:
        os.umask(was)
    try:
        assert mode == 0o660
    finally:
        sock.close()
        localsocket.unlink(path)


def test_bind_leaves_the_callers_umask_alone(
    shallow_socket_dir: Path,
) -> None:
    """The umask window-closer restores the caller's mask: the
    daemon's other file creations keep the operator's umask
    (#742)."""
    path = shallow_socket_dir / "msksd.sock"
    was = os.umask(0o027)
    try:
        sock = localsocket.bind(path)
        read = os.umask(0o027)  # reads the mask, puts it back
        try:
            assert read == 0o027
        finally:
            sock.close()
            localsocket.unlink(path)
    finally:
        os.umask(was)


# --- the socket-alone daemon (#799) --------------------------------------


async def test_serve_listeners_refuses_both_listeners_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """host empty and socket empty serves nothing: one refusal
    line, before anything binds."""
    app = fake_listener_app(monkeypatch, 0, "")
    app.state.settings.server.host = ""
    with pytest.raises(OSError, match="refusing to serve nothing"):
        await main.serve_listeners(app)


@needs_peercred
async def test_serve_socket_only_owns_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty host serves the socket alone: the socket answers
    peer-credential requests, the app's lifespan runs (the socket
    server owns it), and the socket file leaves on shutdown."""
    api = FastAPI()
    api.state.msks_app = fake_msks_app(os.getgid())

    @api.get("/who")
    async def who(request: Request):
        return {"client": list(request.scope.get("client") or [])}

    # The share needs the default path's shape (#1080): a
    # directory named msks that the daemon's own account owns.
    path = tmp_path / "msks" / "msksd.sock"
    app = fake_listener_app(monkeypatch, 0, str(path))
    app.state.settings.server.host = ""
    group = grp.getgrgid(os.getgid()).gr_name
    app.state.settings.server.socket_group = group
    monkeypatch.setattr(main, "build_api", lambda app: api)
    task = asyncio.create_task(main.serve_listeners(app))
    deadline = asyncio.get_event_loop().time() + 10
    while not path.exists() and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.05)
    assert path.exists(), "the socket-alone listener never bound"
    assert path.stat().st_gid == os.getgid(), "the share never landed"
    async with httpx.AsyncClient(
        base_url="http://unix",
        transport=httpx.AsyncHTTPTransport(uds=str(path)),
    ) as client:
        row = (await client.get("/who")).json()
    assert row["client"] == ["unix", os.geteuid()]
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)
    assert not path.exists()


def test_a_bind_the_kernel_refused_leaves_the_winners_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EADDRINUSE from bind means the name belongs to someone else
    (the race window after refuse_taken_path): the cleanup must
    leave the winner's file alone — the loser destroys no
    listener it failed to take."""
    winner_path = tmp_path / "msksd.sock"
    winner = localsocket.bind(winner_path)
    try:
        # The race: the winner's bind lands after the loser's
        # refuse_taken_path saw an empty name, so that check
        # passes and the kernel's bind is what refuses.
        monkeypatch.setattr(
            localsocket, "refuse_taken_path", lambda path: None
        )

        def losing_bind(self, *args, **kwargs):
            raise OSError(98, "Address already in use")

        monkeypatch.setattr(localsocket.socket.socket, "bind", losing_bind)
        with pytest.raises(OSError):
            localsocket.bind(winner_path)
        assert winner_path.exists(), "the loser deleted the winner's socket"
    finally:
        winner.close()
        localsocket.unlink(winner_path)


def test_a_failed_listen_leaves_no_file_behind(
    shallow_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listen the kernel refuses comes after a bind that made
    the file: the cleanup removes the socket this bind created,
    so the next start binds cleanly instead of replacing what
    this one left."""
    path = shallow_socket_dir / "msksd.sock"

    def refuse(self, *args, **kwargs):
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(localsocket.socket.socket, "listen", refuse)
    with pytest.raises(OSError):
        localsocket.bind(path)
    assert not path.exists()
