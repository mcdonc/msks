"""The websocket surface's credential seams (#1284's split of
:mod:`msks.server.api.deps`): the peer-credential policy check,
the uid a request acts as, and the handshake's bearer gate.

The REST dependency seams (``require_token``,
``authed_caller``, ``scoped_caller``) stayed in
:mod:`msks.server.api.deps`, which imports the two shared
resolvers from here; the websocket routes (forward, console,
events, bridge) take their auth from this module alone. The
split keeps the fan-in ceiling honest: the one deps module
every route reached was one import over it."""

import asyncio
from collections.abc import Mapping, MutableMapping
from typing import Any, Protocol

from fastapi import WebSocket

from ...model.workspaces import daemon_uid
from .. import localsocket


async def local_peer_ok(scope: MutableMapping[str, Any], app) -> bool:
    """True when *scope* carries a peer credential the local
    listener's policy accepts (#555). The policy's group walk
    runs in a worker thread: it is a libc NSS call, and a
    directory backend that stalls would stall both listeners'
    event loop with it."""
    uid = localsocket.is_unix_scope(scope)
    if uid is None:
        return False
    gid = getattr(app.state, "unix_socket_gid", None)
    return await asyncio.to_thread(localsocket.peer_allowed, uid, gid)


def caller_uid(scope: MutableMapping[str, Any]) -> int:
    """The uid a request acts as (#1082): the local listener's peer
    credential when the kernel vouched for one, else the daemon's
    own uid — the mapping the TCP/token surface takes, which the
    peer policy already treats as owner. Works for websocket
    scopes too (the handshake's credential rides the same client
    pair, #555)."""
    uid = localsocket.is_unix_scope(scope)
    return daemon_uid() if uid is None else uid


class HandshakeSocket(Protocol):
    """The handshake's header seam: the authorization header the
    bearer gate splits. A starlette ``WebSocket`` in the routes;
    the suite's plain-dict fakes in the tests."""

    @property
    def headers(self) -> Mapping[str, str]: ...


def bearer_token(socket: HandshakeSocket) -> str | None:
    """The Authorization header's Bearer token, or None (#216).

    Every websocket surface takes its token from the same header
    the REST surface reads (:func:`msks.server.api.deps.require_token`
    splits it the same way), so the credential never lands in a URL
    recorder — access log, proxy log, shell history. A future
    browser client cannot set the header on its native
    ``WebSocket`` API; when one appears it takes a short-lived
    ticket over the authenticated REST surface, not a long-lived
    token in a query string.
    """
    authorization = socket.headers.get("authorization", "")
    scheme, _, plaintext = authorization.partition(" ")
    if scheme.lower() != "bearer" or not plaintext:
        return None
    return plaintext


async def authed_accept(app, socket: WebSocket) -> bool:
    """Authenticate the websocket handshake and accept it.

    A local peer credential (#555) or a valid Bearer token accepts
    the socket; anything else accepts bare and closes 4401: the
    close-code contract the clients name for a token the daemon
    does not hold.
    """
    if not await local_peer_ok(socket.scope, app):
        token = bearer_token(socket)
        if token is None or not await app.state.model.token_valid(token):
            await socket.accept()
            await socket.close(code=4401)
            return False
    await socket.accept()
    return True
