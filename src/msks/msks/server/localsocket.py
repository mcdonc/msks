"""The daemon's local listener: a unix socket with peer-credential
authentication (#555).

Same-host clients reach the daemon through an AF_UNIX socket
instead of the TCP + TLS + token surface: the kernel names the
connecting process (``SO_PEERCRED`` carries its pid, uid, gid
across the connect), so the listener answers a local client with
no token to mint, distribute, or leak. Access is two gates that
agree: the socket file's permission bits gate the ``connect``,
and the peer-credential policy below gates the request — the
daemon's own uid, or a member of the socket file's group.

The plumbing rides uvicorn's own protocol seams: the listener's
HTTP and websocket protocol classes are wrapped so each
connection's peer uid lands in the ASGI scope's ``client`` pair
(``(\"unix\", <uid>)``) — the one fact the auth dependencies
(:mod:`msks.server.api.deps`) read. A TCP connection cannot forge
the marker: only the wrapped protocols set it, and they set it
only when ``getsockopt(SO_PEERCRED)`` answered.
"""

import grp
import os
import pwd
import socket
import struct
import sys
from asyncio import Protocol
from collections.abc import MutableMapping
from contextlib import suppress
from pathlib import Path
from typing import Any

import uvicorn

from ..spec.sockets import SOCKET_DIR, default_socket_path

#: The marker's kind half: ``scope[\"client\"][0]`` on a request
#: that arrived through the local listener. The pid half of the
#: credential pair is not carried — nothing authorizes by it and
#: a recycled pid would mislead a log reader.
SCOPE_KIND = "unix"

#: ``struct ucred`` — pid, uid, gid as three ints. The constant
#: is Linux's; the guard below keeps non-Linux hosts compiling
#: and the feature inert rather than crashing on import.
_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
_UCRED = struct.Struct("3i")


def peer_credentials(transport) -> int | None:
    """The peer's uid for a unix-socket transport, else None.

    ``None`` answers every other transport — TCP, TLS, or a unix
    socket whose credentials the kernel refused — and the caller
    treats it as \"no local proof\": the request falls to the
    bearer-token path.
    """
    sock = transport.get_extra_info("socket")
    if sock is None or sock.family != socket.AF_UNIX:
        return None
    try:
        pid, uid, _gid = _UCRED.unpack(
            sock.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, _UCRED.size)
        )
    except OSError:
        return None
    del pid  # documented above: nothing authorizes by it
    return uid


def wrap_protocols(config: uvicorn.Config) -> None:
    """Give a uvicorn config peer-credential-carrying protocols.

    Both the HTTP protocol and the websocket protocol build the
    ASGI scope's ``client`` pair from the transport's remote
    address, which is empty (``None``) for a unix socket; the
    wrapped classes fill it with the credential pair instead. The
    wrap preserves whichever implementation uvicorn picked
    (httptools or h11, websockets or wsproto) — it subclasses,
    it does not replace.
    """
    if not config.loaded:
        config.load()
    config.http_protocol_class = _peer_creds_http(config.http_protocol_class)
    if config.ws_protocol_class is not None:
        config.ws_protocol_class = _peer_creds_ws(config.ws_protocol_class)


def _peer_creds_http(base: type[Protocol]) -> type[Protocol]:
    # The base is the protocol class uvicorn picked at load time
    # (h11 or httptools); ty cannot type a subclass of a
    # runtime-chosen class, hence the ignore on the class line.
    class PeerCredsHttpProtocol(base):  # ty: ignore[unsupported-base]
        def connection_made(self, transport) -> None:
            super().connection_made(transport)
            uid = peer_credentials(transport)
            # The wrapped classes serve the unix listener alone; a
            # transport without credentials never reaches one.
            if uid is not None:  # pragma: no cover
                self.client = (SCOPE_KIND, uid)

    return PeerCredsHttpProtocol


def _peer_creds_ws(base: type[Protocol]) -> type[Protocol]:
    # As above: the websocket protocol class (websockets or
    # wsproto) resolved at load, subclassed at run time.
    class PeerCredsWebSocketProtocol(base):  # ty: ignore[unsupported-base]
        def connection_made(self, transport) -> None:
            super().connection_made(transport)
            uid = peer_credentials(transport)
            # As above: unix transports answer, and only they serve.
            if uid is not None:  # pragma: no cover
                self.client = (SCOPE_KIND, uid)

    return PeerCredsWebSocketProtocol


def bind(path: Path) -> socket.socket:
    """Bind the listening unix socket at *path* (mode 0660).

    The parent directory is created when missing. A stale socket
    file at the path — a daemon that died without unlinking — is
    replaced; a socket a live daemon still answers is refused (a
    second daemon must not steal the first's listener, #555
    review); anything else that occupies the name is refused (a
    regular file there is an operator mistake to surface, not a
    silent clobber). The mode gives the daemon user and the
    socket's group connect rights and denies the rest, and the
    file is born with it (#742): the umask the bind runs under
    makes creation itself land 0660 — no window sits between the
    file's appearance and its mode — and the chmod pins the mode
    on a platform whose socket creation ignores umask. Sharing
    access with a group is :func:`share_with_group`'s job — the
    ``socket_group`` setting drives it at startup, and the peer
    policy below reads the group the daemon started with.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    refuse_taken_path(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # Set only after a successful bind: a bind the kernel refused
    # (EADDRINUSE — a daemon that took the name in the window
    # after refuse_taken_path) left someone else's file at the
    # path, and the cleanup below must leave it alone.
    bound = False
    try:
        # 0777 & ~0o117 = 0o660: the bind creates the file with
        # its final mode in one step. A bare bind creates it
        # 0777 & ~umask — world-connectible under a permissive
        # umask until the chmod below landed, and a peer through
        # that window took the bearer-token path (#742).
        was = os.umask(0o117)
        try:
            sock.bind(str(path))
        finally:
            os.umask(was)
        bound = True
        os.chmod(path, 0o660)
        sock.listen(128)
    except OSError:
        sock.close()
        # Only our own file leaves: a failed share or listen on a
        # socket we bound, never the name a competitor won — the
        # next start binds cleanly instead of replacing what this
        # one left.
        if bound:
            with suppress(FileNotFoundError):
                path.unlink()
        raise
    return sock


def share_with_group(path: Path, group: str) -> int:
    """Hand the runtime directory and the bound socket to
    *group* (#1080), and answer the group's gid.

    The handover takes the listener's own runtime directory —
    the one shaped like the default's: named ``msks`` and owned
    by the daemon's own account (the unit's
    ``RuntimeDirectory`` and the default bind's ``mkdir`` both
    land exactly that shape). A socket anywhere else — directly
    under a runtime root, beside another daemon's files, at a
    relative path — refuses rather than chmod a directory the
    listener does not own: the guard keeps the chgrp from
    rewriting, say, ``$XDG_RUNTIME_DIR`` or ``/tmp`` itself.

    The directory takes 0750 — the group may traverse to the
    socket, nothing more — and the socket keeps its 0660 with
    the new group. The answer is the gid the peer policy reads:
    the caller captures it after this chgrp, so the group gate
    agrees with the file on disk. A refusal at startup beats a
    socket silently served private.
    """
    parent = path.parent
    if parent.name != SOCKET_DIR or parent.stat().st_uid != os.geteuid():
        raise OSError(
            f"socket_group needs the socket under a directory named "
            f"{SOCKET_DIR!r} the daemon's own account owns; {parent} is "
            "not that shape (point MSKSD_SOCKET at a <...>/msks/msksd.sock "
            "path)"
        )
    try:
        gid = grp.getgrnam(group).gr_gid
    except KeyError:
        raise OSError(f"socket group {group!r} does not exist") from None
    try:
        os.chown(path, -1, gid)
        os.chmod(path, 0o660)
        os.chown(parent, -1, gid)
        os.chmod(parent, 0o750)
    except OSError as exc:
        raise OSError(
            f"handing the socket at {path} to group {group!r} failed: "
            f"{exc} (the daemon's account must hold the group)"
        ) from exc
    return gid


def refuse_taken_path(path: Path) -> None:
    """The one-listener rule on the filesystem: a non-socket file
    at the path is an operator mistake to surface; a socket file
    someone still answers is a live listener to leave alone
    (a second daemon must not steal the first's clients, #555
    review); a socket nobody answers is stale — a daemon that
    died without unlinking — and is replaced. The probe reads
    the kernel's own verdict, Linux's here (#742): a live
    listener whose accept backlog is momentarily full reads
    live, never stale."""
    if path.exists() and not path.is_socket():
        raise OSError(f"{path} exists and is not a socket file")
    if path.is_socket():
        if answers(path):
            raise OSError(
                f"{path}: a daemon is already listening there; a "
                "second listener would steal its clients"
            )
        path.unlink()


#: How long the liveness probe waits before a held connect reads
#: as one. A stale socket answers ``ECONNREFUSED`` at once and a
#: backlog-full listener ``EAGAIN`` at once on Linux, so the
#: budget guards a kernel that holds the connect instead.
_PROBE_TIMEOUT = 1.0


def answers(path: Path) -> bool:
    """True when something accepts connections at *path*.

    Only an outright refusal answers False: on Linux, where the
    listener runs, ``ECONNREFUSED`` — and only that — names a
    socket nobody serves, a daemon that died without unlinking.
    A live listener whose accept backlog is momentarily full
    answers differently — ``EAGAIN`` (the kernel's answer to a
    probe that cannot squeeze into the queue) or a connect held
    past the probe's budget — and both mean someone may be
    listening (#742): the probe answers True, and the caller
    must refuse to unbind. Any other refusal raises, named,
    rather than guess a live listener stale and steal its
    clients.
    """
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(_PROBE_TIMEOUT)
        probe.connect(str(path))
    except ConnectionRefusedError:
        return False
    except BlockingIOError, TimeoutError:
        return True
    except OSError as exc:
        raise OSError(
            f"{path}: cannot tell a live listener from a stale socket ({exc})"
        ) from exc
    finally:
        probe.close()
    return True


def unlink(path: Path) -> None:
    """Remove the socket file at *path* (shutdown's last step)."""
    with suppress(FileNotFoundError):
        path.unlink()


def peer_allowed(uid: int, socket_gid: int | None) -> bool:
    """The local-listener policy: may this peer uid skip the token?

    The daemon's own uid always passes (the same-user deployment
    — ``msksd`` and ``msks`` as one user). Otherwise the peer
    must belong to the socket file's group — the group the
    daemon handed the socket to at startup (:func:`share_with_group`,
    the ``socket_group`` setting) names who else may connect —
    and this resolves membership the way login does —
    ``os.getgrouplist`` answers with every supplementary group
    the account database holds for the user, including the
    nesting a directory backend (SSSD with AD) expands itself,
    where a flat ``gr_mem`` read carries direct by-name members
    alone. The walk runs per request with no cache, so a member
    removed from the group fails the next request, not the next
    daemon restart — the account database's own cache (sssd's
    entry cache) is the only delay left. A peer that passes
    neither gate still reaches the bearer-token path — the
    socket is one way in, not a wall.
    """
    if uid == os.geteuid():
        return True
    if socket_gid is None:
        return False
    # A uid the passwd database cannot name, or a group walk NSS
    # refuses, fails closed: the request falls to the token path.
    with suppress(KeyError, OSError):
        entry = pwd.getpwuid(uid)
        return socket_gid in os.getgrouplist(entry.pw_name, entry.pw_gid)
    return False


def is_unix_scope(scope: MutableMapping[str, Any]) -> int | None:
    """The peer uid a scope carries, or None.

    The one read the auth dependencies make: a scope whose client
    pair carries the local-listener marker answers its uid. Only
    the wrapped protocols above build that pair, and only over a
    socket the kernel vouched for.
    """
    client = scope.get("client")
    if (
        isinstance(client, tuple)
        and len(client) == 2
        and client[0] == SCOPE_KIND
        and isinstance(client[1], int)
    ):
        return client[1]
    return None


def enabled(path_setting: str | None) -> Path | None:
    """Resolve the ``socket`` setting into the path to bind.

    ``None`` (the setting absent) binds the default path — the
    daemon user's own runtime dir — or serves TCP alone when no
    runtime root exists; an empty string disables the listener
    (an operator who wants the TCP surface alone names that); any
    other value is the path itself.
    """
    if path_setting is None:
        return default_socket_path()
    if path_setting == "":
        return None
    return Path(path_setting).expanduser()


class QuietServer(uvicorn.Server):
    """A uvicorn server that leaves signal handling to its caller.

    Two servers share one process when the local listener runs
    (TCP and unix): the TCP server captures the signals and owns
    the shutdown; this class runs the socket server's serve path
    without installing handlers of its own — a second ``capture_signals``
    would replace the first server's handlers and strand it
    running after a SIGTERM. The call into uvicorn's private
    ``_serve`` is the pinned seam: it is everything ``serve`` does
    without the signal capture, and the end-to-end test holds it —
    a uvicorn upgrade that renames it fails that test here, not a
    daemon at runtime.
    """

    async def serve(self, sockets: list | None = None) -> None:  # type: ignore[override]
        await self._serve(sockets=sockets)  # noqa: SLF001 — the point of the class


def platform_supported() -> bool:
    """True on the platforms the credential plumbing runs on.

    ``SO_PEERCRED`` is Linux's; a daemon started elsewhere keeps
    the TCP surface and refuses the socket setting with a named
    error instead of a runtime surprise.
    """
    # The short-circuit False arm needs a non-Linux host.
    return sys.platform.startswith("linux") and hasattr(  # pragma: no cover
        socket, "SO_PEERCRED"
    )
