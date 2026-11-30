"""The REST surface's authentication seams.

One bearer-token dependency for every REST route, so the
credential never rides a URL (#8, #216). A request that arrived
through the local unix listener (#555) answers instead by peer
credential: the daemon's own uid or a member of the socket's
group passes without a token, and every other caller — TCP or
socket — takes the bearer path unchanged. Beside them, the
owner scope (#1084): the query parameter a bypass caller —
root, or the daemon's own uid — re-scopes name resolution to
one owner's rows with. The websocket handshake's credential
gates live in :mod:`msks.server.api.wsauth`, which owns the
peer policy and the uid resolution both halves share.
"""

import asyncio
import pwd

from fastapi import HTTPException, Request

from ...model.workspaces import OwnerScope, sees_all_rows
from .wsauth import caller_uid, local_peer_ok


async def require_token(request: Request) -> None:
    """FastAPI dependency: a local peer credential or a valid,
    unrevoked bearer token, else 401 (#8, #555)."""
    if await local_peer_ok(request.scope, request.app.state.msks_app):
        return
    authorization = request.headers.get("authorization", "")
    model = request.app.state.msks_app.state.model
    scheme, _, plaintext = authorization.partition(" ")
    if scheme.lower() != "bearer" or not plaintext:
        raise HTTPException(status_code=401, detail="missing bearer token")
    if not await model.token_valid(plaintext):
        raise HTTPException(status_code=401, detail="invalid or revoked token")


async def authed_caller(request: Request) -> int:
    """FastAPI dependency: :func:`require_token`'s gate, answered
    with the caller's uid (#1082) — the identity every
    owner-filtered workspace read resolves against."""
    await require_token(request)
    return caller_uid(request.scope)


async def resolve_owner(name: str) -> int:
    """The uid *name* addresses (#1084), or the 404.

    The account name is the primary spelling — the word the
    ambiguity payload and the listing's owner column print. A
    decimal-uid spelling is the fallback: a dead owner (an uid no
    account holds) stays addressable by scope, the same way the
    payload names it. The lookup runs in a worker thread: it is a
    libc NSS call, and a directory backend that stalls would
    stall the event loop with it — the same discipline
    :func:`local_peer_ok`'s group walk keeps.
    """

    def lookup() -> int | None:
        try:
            return pwd.getpwnam(name).pw_uid
        except KeyError:
            return int(name) if name.isdecimal() else None

    uid = await asyncio.to_thread(lookup)
    if uid is None:
        raise HTTPException(status_code=404, detail=f"no such user: {name}")
    return uid


async def scoped_caller(request: Request) -> int:
    """FastAPI dependency: :func:`authed_caller`'s gate, answered
    with the request's owner scope (#1084).

    ``?owner=<account>`` re-scopes a bypass caller's ref
    resolution to that one owner's rows: a bare name two owners
    hold resolves to the named owner's, and a foreign id answers
    the 404 — the same view that owner's own calls take, on a
    request whose authority stays the caller's. The answered
    viewer is an :class:`msks.model.workspaces.OwnerScope`, so the
    filter holds even when the named owner is one the bypass rule
    would pass (root's own rows, the daemon account's) — an
    explicit scope always filters. The scope is a bypass caller's
    tool alone (root, or the daemon's own uid — the TCP surface's
    mapping): any other peer passing it is refused with the named
    cause, for the scope would widen the filtered view the owner
    filter holds. A request without the parameter answers the
    caller's uid, exactly :func:`authed_caller`.
    """
    await require_token(request)
    caller = caller_uid(request.scope)
    name = request.query_params.get("owner")
    if name is None:
        return caller
    if not sees_all_rows(caller):
        raise HTTPException(
            status_code=403,
            detail=(
                f"the owner scope is for root; caller uid {caller} "
                "addresses its own workspaces already"
            ),
        )
    return OwnerScope(await resolve_owner(name))
