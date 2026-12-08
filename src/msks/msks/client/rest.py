"""The client-side REST transport.

Both the CLI subcommands (:mod:`msks.client.cli`) and the interactive
console (:mod:`msks.client.console`) speak the daemon's REST surface
through this module: the authenticated client, the error contract,
the byte streams, and the workspace calls. The connection settings
(the ``MSKSC_*`` env readers, the default URL, the TLS context)
moved to :mod:`msks.client.env` — a leaf with no transport imports
(#402) — and this module imports them from there.
"""

import asyncio
import contextlib
import ssl
import sys
import time

import httpx

from ..spec.owners import AMBIGUOUS_WORKSPACE, owners_word
from .env import is_unix, ssl_context, unix_path
from .hold import holder_due, pipe_due, spawn_holder
from .jsonio import ApiExit

# Generous read budget: ``POST .../start`` answers only after the
# VMM boot completes (~3s p50, slower on a loaded host), and the
# default 5s would cut a healthy launch off mid-flight.
TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0)

# The import POST's own budget (#1437): the daemon answers only
# after the whole import — a download bounded by its own 600s
# deadline (``MSKSD_IMAGE_IMPORT_TIMEOUT_S``), then an unpack
# whose one streaming pass (#1363) runs minutes on a channel
# image (the 504 MiB debian archive unpacks a 2.9 GiB rootfs at
# roughly 6 MiB/s on one core). The 120s read budget above
# flashed a timeout two minutes into an import the daemon went
# on and finished; the import alone rides this longer budget,
# and a flash past it still names a daemon that may finish the
# request.
IMPORT_TIMEOUT = httpx.Timeout(connect=10.0, read=900.0, write=10.0, pool=10.0)

# The byte window streamed bodies move in (#80): matches the
# daemon's import window, and a megabyte is small enough that flow
# control stays responsive on slow links.
STREAM_WINDOW_B = 1024 * 1024

# Waiting out another client's in-flight boot or stop (#789): the
# same budget the start and stop calls themselves get.
BOOT_WAIT_S = 120.0
BOOT_POLL_S = 1.0

# The best-effort probe's budget (#706): a probe-sized timeout —
# connect and read both 5s, the discipline the setup tool's own
# /health probe keeps — so a blackholed route never doubles a
# command's failure latency by more than the probe's own window.
PROBE_TIMEOUT = httpx.Timeout(connect=5.0, read=5.0, write=5.0, pool=5.0)


def api_client(
    url: str,
    token: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
    ssl_ctx: ssl.SSLContext | None = None,
    timeout: httpx.Timeout = TIMEOUT,
) -> httpx.AsyncClient:
    """The authenticated client for one command.

    ``transport`` is the seam the tests plug an in-process API (or a
    mock) into (an ``ssl_ctx`` is unused alongside one); the real
    client dials ``url`` with the #21 TLS story (``ssl_ctx`` lets a
    caller reuse an already-built context, so the unverified-mode
    warning prints once per invocation). A ``token`` of None rides
    the local listener (#555): peer credentials authenticate, no
    Authorization header exists to send, and the socket path inside
    the ``http+unix://`` address replaces the dial target — TLS
    does not apply (the kernel vouches for both ends).
    """
    headers = (
        {"Authorization": f"Bearer {token}"} if token is not None else None
    )
    if transport is not None:
        return httpx.AsyncClient(
            base_url=url,
            transport=transport,
            headers=headers,
            timeout=timeout,
        )
    if is_unix(url):
        return httpx.AsyncClient(
            base_url="http://unix",
            transport=httpx.AsyncHTTPTransport(uds=unix_path(url)),
            headers=headers,
            timeout=timeout,
        )
    return httpx.AsyncClient(
        base_url=url,
        headers=headers,
        timeout=timeout,
        verify=ssl_ctx if ssl_ctx is not None else ssl_context(),
    )


def timeout_message(client: httpx.AsyncClient, exc: Exception) -> str:
    """The timeout line: the daemon may still finish the request."""
    return (
        f"msks: timed out talking to {client.base_url} "
        f"(the daemon may still finish the request): {exc}"
    )


def reach_message(client: httpx.AsyncClient, exc: Exception) -> str:
    """The dial-failure line."""
    return f"msks: cannot reach {client.base_url}: {exc}"


#: The refusal a daemon without share support answers a host-form
#: mount with (#667's version-skew criterion, #673): the mount
#: grammar's key check names the ``host`` key it does not know.
#: A daemon that knows the key never says this, so the rewrite
#: cannot false-positive.
PREDATES_SHARES_DETAIL = "mounts entry has unknown keys: ['host']"


def scope_params(owner: str | None) -> dict | None:
    """The query pairs a scoped call carries (#1084): the owner a
    root invocation addresses as — the daemon resolves the account
    name (or a decimal-uid spelling) and scopes the ref resolution
    to that owner's rows alone. An explicitly passed empty value
    travels too: the daemon's own 404 names it, rather than the
    client silently running the call unscoped."""
    return {"owner": owner} if owner is not None else None


#: The upgrade line the skew rewrite answers with: names the
#: feature and the fix, not the wire detail.
PREDATES_SHARES_MESSAGE = "msks: this daemon predates shares; upgrade msksd"


def junk_message(client: httpx.AsyncClient, exc: ValueError) -> str:
    """The unparseable-answer line: something answered the dial
    with a 2xx page the API cannot read (a captive portal, an
    intercepting proxy's block page) — an outage in #904's terms,
    not a refusal."""
    return f"msks: {client.base_url} answered a body that is not JSON: {exc}"


def status_message(exc: httpx.HTTPStatusError) -> str:
    """The API-status line: the daemon's detail, verbatim — the
    one deliberate rewrite being the version-skew refusal (#667,
    #673): a daemon without share support answers a ``--share``
    with an unknown-key detail about the wire, and the operator
    needs the upgrade line, not the wire's. The ambiguity's
    structured detail renders to its own line (#1084): the name,
    the owners, and the remedy."""
    detail = error_detail(exc.response)
    if isinstance(detail, dict) and detail.get("error") == (
        AMBIGUOUS_WORKSPACE
    ):
        detail = ambiguity_message(detail)
    if detail == PREDATES_SHARES_DETAIL:
        return PREDATES_SHARES_MESSAGE
    return f"msks: {exc.response.status_code}: {detail}"


async def guarded(client: httpx.AsyncClient, exchange):
    """Await one exchange with :func:`request`'s error contract.

    The JSON calls and the #80 byte streams share this map: a
    timeout names the daemon and the possibility it still finishes,
    a dead dial names the daemon, an HTTP status carries the
    daemon's detail verbatim, and a 2xx body that will not parse
    names the daemon and the junk that answered for it.
    """
    try:
        return await exchange()
    except httpx.TimeoutException as exc:
        raise SystemExit(timeout_message(client, exc)) from exc
    except httpx.TransportError as exc:
        raise SystemExit(reach_message(client, exc)) from exc
    except ValueError as exc:
        raise SystemExit(junk_message(client, exc)) from exc
    except httpx.HTTPStatusError as exc:
        raise ApiExit(
            status_message(exc),
            exc.response.status_code,
            error_detail(exc.response),
            kind=error_kind(exc.response),
        ) from exc


async def request(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    json_body: dict | None = None,
    params: dict | None = None,
):
    """One request on ``client``; failures exit with one readable
    line. *params* is the query string's pairs — the owner scope
    a root call carries (#1084)."""

    async def exchange():
        response = await client.request(
            method, path, json=json_body, params=params
        )
        response.raise_for_status()
        return response.json()

    return await guarded(client, exchange)


async def api_call(
    method: str,
    url: str,
    token: str | None,
    path: str,
    json_body: dict | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    ssl_ctx: ssl.SSLContext | None = None,
    params: dict | None = None,
    timeout: httpx.Timeout = TIMEOUT,
):
    """One authenticated REST call on a fresh client, on the
    caller's budget (the import's own, #1437)."""
    async with api_client(
        url, token, transport, ssl_ctx, timeout=timeout
    ) as client:
        return await request(client, method, path, json_body, params)


async def fetch_health(
    url: str,
    token: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
    ssl_ctx: ssl.SSLContext | None = None,
) -> dict | None:
    """The daemon's ``/health`` document, or None (#706): the
    endpoint is public, and every failure — an unreachable
    daemon, a wrong host, a proxy's junk — is the caller's
    silence, never its refusal. The version-skew notice reads it
    best-effort beside the commands' own calls; a None answer
    prints nothing (the command's own failure, when there is
    one, names the daemon better than a probe could)."""
    with contextlib.suppress(Exception, SystemExit):
        async with api_client(
            url, token, transport, ssl_ctx, timeout=PROBE_TIMEOUT
        ) as client:
            doc = await client.get("/api/v1/health")
            doc.raise_for_status()
            body = doc.json()
        return body if isinstance(body, dict) else None
    return None


async def download(client: httpx.AsyncClient, path: str, sink) -> int:
    """Stream one GET body to ``sink.write``; returns the byte count.

    The body never buffers whole — a home volume runs to gigabytes
    (#80). A sink that provides ``drain`` (the asyncio
    StreamWriter shape, as the stdout export sink does) has it
    awaited after every chunk, so a non-blocking fd waits for
    writability instead of crashing mid-download (#728) — the
    sink holds at most one chunk at a time; a plain file sink
    has no ``drain`` and streams as before.
    """
    total = 0
    drain = getattr(sink, "drain", None)

    async def exchange():
        nonlocal total
        async with client.stream("GET", path) as response:
            if response.is_error:
                # The body holds the error detail; read it before the
                # raise so the one-line message can quote it.
                await response.aread()
                response.raise_for_status()
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                sink.write(chunk)
                if drain is not None:
                    await drain()
        return total

    return await guarded(client, exchange)


async def upload(client: httpx.AsyncClient, path: str, content) -> dict:
    """Stream one request body (an async byte iterator) with the
    octet-stream type; the parsed JSON reply."""

    async def exchange():
        response = await client.request(
            "PUT",
            path,
            content=content,
            headers={"content-type": "application/octet-stream"},
        )
        response.raise_for_status()
        return response.json()

    return await guarded(client, exchange)


def error_detail(response: httpx.Response) -> str | dict:
    """The API's ``detail`` field; validation lists become one line.
    A structured detail keeps its payload (#1084) — the ambiguity
    frames stay machine-readable for the JSON error document, and
    :func:`status_message` renders the line."""
    try:
        detail = response.json()["detail"]
    except ValueError, KeyError, TypeError:
        return response.text.strip() or "no detail"
    if isinstance(detail, list):
        return validation_detail(detail)
    return detail


def error_kind(response: httpx.Response) -> str | None:
    """The structured error's kind word (#1084), or None: the
    ambiguity's 409 answers its own error shape, and the kind is
    the word the exit table branches on — never message text."""
    detail = error_detail(response)
    if isinstance(detail, dict):
        return detail.get("error")
    return None


def ambiguity_message(detail: dict) -> str:
    """The ambiguity's one line (#1084): the name, the owners the
    payload frames name, and the two remedies — the id (the one
    every surface takes) and the ``--user`` scope (the workspace
    verbs' own)."""
    owners = owners_word(detail.get("owners") or [])
    return (
        f"workspace name {detail.get('name')!r} is held by more than "
        f"one owner ({owners}); pass the workspace's id, or "
        "--user <owner> on the workspace verbs"
    )


def validation_detail(items: list) -> str:
    """FastAPI's validation error list joined into one line."""
    return (
        "; ".join(validation_message(item) for item in items)
        or "invalid request"
    )


def validation_message(item) -> str:
    """One FastAPI validation error as ``loc: msg`` text."""
    loc = ".".join(str(part) for part in item.get("loc", []))
    msg = item.get("msg", "invalid")
    return f"{loc}: {msg}" if loc else msg


async def settled_row(
    workspace_id: str,
    url: str,
    token: str | None,
    ssl_ctx: ssl.SSLContext | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[dict, bool]:
    """The row past any in-flight transition (#789), with whether
    a boot was waited out.

    A row mid-shutdown reads ``stopping``, and a boot raced into
    the window would fight the shutdown the daemon is already
    running — the wait stands down for the window and lets the
    settled row speak (a stop that timed out lands running; a
    stop that landed leaves the workspace stopped). A waited-out
    boot counts as this call's own: the caller waits out the
    guest's first-boot provisioning window, so the flag rides
    beside the row."""
    row = await workspace_row(workspace_id, url, token, ssl_ctx, transport)
    if row["status"] == "stopping":
        print(
            f"msks: {workspace_id} is stopping; waiting for the shutdown",
            file=sys.stderr,
        )
        return (
            await wait_shutdown(workspace_id, url, token, ssl_ctx, transport),
            False,
        )
    if row["status"] == "starting":
        print(
            f"msks: {workspace_id} is starting; waiting for the boot",
            file=sys.stderr,
        )
        return (
            await wait_boot(workspace_id, url, token, ssl_ctx, transport),
            True,
        )
    return row, False


async def ensure_running(
    workspace_id: str,
    url: str,
    token: str | None,
    ssl_ctx: ssl.SSLContext | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    """Boot ``workspace_id`` when the daemon reports it not running.

    A concurrent boot is waited out, and a concurrent stop too
    (#789 — a row mid-shutdown reads ``stopping``); a paused
    workspace is refused (the daemon has no resume); a start that
    loses a race to another boot attaches to the winner instead
    of failing. The notices print to stderr before the caller
    enters raw tty mode, where a plain newline would leave the
    cursor mid-column.

    True when this call observed a boot — the workspace was
    ``starting``, or was started here — and False when it was
    already running. A just-booted guest provisions its first-boot
    state (the identity's ``authorized_keys`` seed) for seconds
    after the daemon says ``running``; ``msks ssh`` (#168) waits
    through that window, and its callers that ignore the value see
    no change.
    """
    row, boot_waited = await settled_row(
        workspace_id, url, token, ssl_ctx, transport
    )
    if row["status"] == "running":
        return boot_waited
    if row["status"] == "paused":
        raise SystemExit(paused_advice(workspace_id))
    print(
        f"msks: {workspace_id} is {row['status']}; starting it",
        file=sys.stderr,
    )
    await boot_workspace(workspace_id, url, token, ssl_ctx, transport)
    print(f"msks: {workspace_id} running", file=sys.stderr)
    await hold_if_due(workspace_id, url, token, ssl_ctx, transport)
    return True


async def hold_if_due(
    workspace_id: str,
    url: str,
    token: str | None,
    ssl_ctx: ssl.SSLContext | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Leave a bridge holder behind a boot this client made
    (#1102): the ssh, console, and forward children all boot
    stopped workspaces through :func:`ensure_running`, and the
    holder serves whatever forward rows the workspace owns. A
    best-effort probe by design: any failure it touches is the
    caller's silence — the rows carry the named cause, and the
    next bridge-bearing client visit heals them. A session child
    without the identity spawns a holder that exits with the
    named refusal; one short-lived child, nothing standing."""
    try:
        rows = await api_call(
            "GET",
            url,
            token,
            f"/api/v1/workspaces/{workspace_id}/proxies",
            ssl_ctx=ssl_ctx,
            transport=transport,
        )
        if holder_due(rows) or pipe_due():
            spawn_holder(workspace_id)
    except Exception, SystemExit:
        return


async def workspace_row(
    workspace_id: str,
    url: str,
    token: str | None,
    ssl_ctx: ssl.SSLContext | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    """The workspace row; a missing id exits with the API's 404 line."""
    return await api_call(
        "GET",
        url,
        token,
        f"/api/v1/workspaces/{workspace_id}",
        ssl_ctx=ssl_ctx,
        transport=transport,
    )


async def wait_boot(
    workspace_id: str,
    url: str,
    token: str | None,
    ssl_ctx: ssl.SSLContext | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    """Poll another client's in-flight boot until it settles."""
    deadline = time.monotonic() + BOOT_WAIT_S
    while time.monotonic() < deadline:
        row = await workspace_row(workspace_id, url, token, ssl_ctx, transport)
        if row["status"] != "starting":
            return row
        await asyncio.sleep(BOOT_POLL_S)
    raise SystemExit(
        f"msks: {workspace_id} still starting after {BOOT_WAIT_S}s"
    )


async def wait_shutdown(
    workspace_id: str,
    url: str,
    token: str | None,
    ssl_ctx: ssl.SSLContext | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    """Poll another client's in-flight stop until it settles
    (#789): the graceful window lasts up to the daemon's shutdown
    timeout, and the settled row tells the caller which ladder
    step applies."""
    deadline = time.monotonic() + BOOT_WAIT_S
    while time.monotonic() < deadline:
        row = await workspace_row(workspace_id, url, token, ssl_ctx, transport)
        if row["status"] != "stopping":
            return row
        await asyncio.sleep(BOOT_POLL_S)
    raise SystemExit(
        f"msks: {workspace_id} still stopping after {BOOT_WAIT_S}s"
    )


async def boot_workspace(
    workspace_id: str,
    url: str,
    token: str | None,
    ssl_ctx: ssl.SSLContext | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """POST start; a start that lost a race attaches to the winner.

    A 503 from a double launch can mean another client booted it
    between our GET and our POST — re-check and swallow the error
    only when the workspace is in fact running now.
    """
    try:
        await api_call(
            "POST",
            url,
            token,
            f"/api/v1/workspaces/{workspace_id}/start",
            ssl_ctx=ssl_ctx,
            transport=transport,
        )
    except SystemExit as exc:
        row = await workspace_row(workspace_id, url, token, ssl_ctx, transport)
        if row["status"] != "running":
            raise SystemExit(
                f"{exc}\nmsks: {workspace_id} is {row['status']}"
            ) from exc


def paused_advice(workspace_id: str) -> str:
    """The honest refusal for a paused workspace."""
    return (
        f"msks: {workspace_id} is paused and the daemon has no resume; "
        f"stop it with: msks stop {workspace_id}, "
        "then msks start again"
    )


async def fetch_ssh_key(
    url: str,
    token: str | None,
    workspace_id: str,
    transport=None,
    ssl_ctx=None,
    owner: str | None = None,
) -> dict:
    """GET the workspace's identity: the public half alone (#486,
    #497 — the answer carries no private field at all), with the
    row's id, name, instance stamp, login user, disk epoch
    (#697), and seed epoch (#803) beside it — the seven fields
    the client reads (#499). *owner* is the ``--user`` scope
    (#1084) the resolve carries.

    ``msks key`` prints it; ``msks ssh`` (#112) stages the session
    identity through this same call. An already-built ``ssl_ctx``
    avoids a second unverified-mode warning in one command.
    """
    return await api_call(
        "GET",
        url,
        token,
        f"/api/v1/workspaces/{workspace_id}/ssh-key",
        transport=transport,
        ssl_ctx=ssl_ctx,
        params=scope_params(owner),
    )
