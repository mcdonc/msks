"""The ``msks egress`` client: decide, watch, and inspect consent (#69)."""

import asyncio
import json
import sys

import websockets

from . import wsauth, wsdial
from .env import env_token, env_url, is_unix, ssl_context
from .jsonio import ApiExit, emit, json_line, outcome
from .rest import api_client, request
from .tabular import listing_text

DURATIONS = ("once", "5m", "15m", "tilrestart", "forever")

#: The egress modes a switch names (#280); the daemon owns the
#: tokens — the client duplicates them per the CLI-isolation rule.
MODES = ("allow", "static", "interactive")

#: The egress frames a workspace argument scopes the watch to
#: (#1529): the family whose data carries a ``workspace_id``.
EGRESS_EVENTS = ("egress.request", "egress.resolved", "egress.rules")

#: The decide endpoint's lost-race answers (#1529): a 404 whose
#: detail is one of these — the daemon owns the strings, the client
#: duplicates them the same way it duplicates DURATIONS and MODES.
#: A workspace-gone 404 ("no such workspace") is not here: it
#: still raises.
LOST_RACE_DETAILS = (
    "no held request with that id",
    "no consent request with that id for that workspace",
)


def events_url(base_url: str) -> str:
    """The events websocket URL for a daemon base URL. The token
    rides the handshake's Authorization header (#216), never the
    URL."""
    return wsdial.ws_url(base_url.rstrip("/"), "/api/v1/events")


def dest_label(row: dict) -> str:
    """One destination as the operator reads it. A portless
    destination (a non-TCP/UDP flow) reads as all-ports — an allow
    for it opens every port on the host for the duration, and the
    label says so."""
    host = row["dest_host"]
    if row["dest_port"] in (0, None):
        return f"{host} (all ports)"
    return f"{host}:{row['dest_port']}"


def request_cells(row: dict) -> list[str]:
    """One request row's cells. The id prints in full — it is what
    ``msks egress decide`` takes."""
    return [
        row["id"],
        dest_label(row),
        row["decision"],
        row.get("duration") or "-",
        f"{row['requested_at']:.0f}",
    ]


def requests_text(rows: list[dict]) -> str:
    """The consent listing as one aligned table (#271)."""
    return listing_text(
        ["id", "destination", "decision", "duration", "requested at"],
        [request_cells(row) for row in rows],
    )


def request_line(request: dict) -> str:
    """One pending request, one line — the watch stream's shape.
    The id prints in full — it is what ``msks egress decide``
    takes."""
    row = request["request"]
    line = (
        f"{row['id']}  {dest_label(row)}  {row['decision']}  "
        f"{row['requested_at']:.0f}"
    )
    return line


def verdict_rows(rules: dict) -> list[list[str]]:
    """The in-effect verdict rows: verdict, destination, duration."""
    return [
        [verdict, dest_label(row), row.get("duration") or "-"]
        for verdict, section in (
            ("allowed", rules["allowed"]),
            ("denied", rules["denied"]),
        )
        for row in section
    ]


def rules_line(rules: dict) -> str:
    """The rules view, one block: heading, allowlist, then the
    verdict rows as one aligned table (#271)."""
    lines = [f"workspace {rules['workspace_id']} (mode {rules['mode']})"]
    if rules["allow_list"]:
        lines.append("allowlist: " + ", ".join(rules["allow_list"]))
    rows = verdict_rows(rules)
    if rows:
        lines.append(
            listing_text(["verdict", "destination", "duration"], rows)
        )
    return "\n".join(lines)


async def run_rules(
    workspace_id: str, as_json: bool = False, transport=None
) -> int:
    """``msks egress rules``: the in-effect view."""
    async with api_client(env_url(), env_token(), transport) as client:
        rules = await request(
            client, "GET", f"/api/v1/workspaces/{workspace_id}/egress"
        )
    outcome(as_json, rules, lambda: rules_line(rules))
    return 0


async def run_requests(
    workspace_id: str,
    decision: str | None,
    as_json: bool = False,
    transport=None,
) -> int:
    """``msks egress requests``: the consent rows."""
    path = f"/api/v1/workspaces/{workspace_id}/egress/requests"
    if decision is not None:
        path += f"?decision={decision}"
    async with api_client(env_url(), env_token(), transport) as client:
        rows = await request(client, "GET", path)
    if as_json:
        emit(rows)
        return 0
    text = requests_text(rows)
    if text:
        print(text)
    return 0


async def run_decide(
    workspace_id: str,
    request_id: str,
    decision: str,
    duration: str,
    as_json: bool = False,
    transport=None,
) -> int:
    """``msks egress decide``: one verdict on a held request."""
    if decision not in ("allow", "deny"):
        raise SystemExit("msks: decision must be allow or deny")
    if duration not in DURATIONS:
        raise SystemExit(
            f"msks: duration must be one of {', '.join(DURATIONS)}"
        )
    async with api_client(env_url(), env_token(), transport) as client:
        reply = await request(
            client,
            "POST",
            f"/api/v1/workspaces/{workspace_id}/egress/requests/{request_id}",
            {"decision": decision, "duration": duration},
        )
    outcome(
        as_json,
        reply,
        lambda: (
            f"{request_id} {reply['verdict']['decision']} "
            f"({reply['verdict'].get('duration', '')})"
        ),
    )
    return 0


async def run_mode(
    workspace_id: str,
    mode: str,
    allow: list[str] | None,
    offline: bool = False,
    as_json: bool = False,
    transport=None,
) -> int:
    """``msks egress mode`` (#280): switch the workspace's posture.

    A running workspace swaps live (established connections
    survive); a stopped one builds the new posture at its next
    start. ``allow`` replaces the static allowlist when given;
    omitted, the workspace keeps the list it carries.
    """
    if mode not in MODES:
        raise SystemExit(f"msks: mode must be one of {', '.join(MODES)}")
    body = {"mode": mode}
    if allow is not None:
        body["allow_list"] = allow
    if offline:
        body["confirm_empty"] = True
    async with api_client(env_url(), env_token(), transport) as client:
        reply = await request(
            client,
            "PUT",
            f"/api/v1/workspaces/{workspace_id}/egress/policy",
            body,
        )
    effect = (
        "in effect now"
        if reply.get("applied")
        else ("takes effect at next start")
    )
    outcome(
        as_json,
        {"workspace": workspace_id, **reply},
        lambda: f"{workspace_id}: egress mode {reply['mode']} ({effect})",
    )
    return 0


async def run_revoke(
    workspace_id: str,
    request_id: str,
    as_json: bool = False,
    transport=None,
) -> int:
    """``msks egress revoke``: undo an in-effect verdict."""
    async with api_client(env_url(), env_token(), transport) as client:
        await request(
            client,
            "DELETE",
            f"/api/v1/workspaces/{workspace_id}/egress/requests/{request_id}",
        )
    if as_json:
        json_line({"revoked": request_id})
    else:
        print(f"{request_id} revoked")
    return 0


async def run_watch(
    workspace_id: str | None, decide: bool, duration: str
) -> int:
    """``msks egress watch``: stream egress frames as a decider.

    Registers this client as a decider (interactive workspaces hold
    SYNs only while a decider is connected), prints every request,
    and — with ``--decide`` — prompts y/n on the terminal instead of
    only hinting at the decide command. A workspace argument scopes
    the stream to that workspace's frames alone (#1529): the
    argument resolves to the row's id before the dial, so a name
    works, and a decider for one workspace never answers another
    workspace's requests.
    """
    token = env_token()
    url = env_url()
    # The token's shape gate runs before any dial: a token that
    # cannot ride the websocket handshake (#116) cannot ride the
    # REST resolve's header either.
    try:
        dial = dial_events(url, token)
    except wsauth.UnusableToken as exc:
        # One line without the token in it — the websocket library's
        # own refusal embeds the credential whole (#116 review).
        raise SystemExit(f"msks: {exc}") from None
    scope = None
    if workspace_id is not None:
        scope = await watch_scope(url, token, workspace_id)
    async for ws in dial:
        await run_watch_connection(ws, scope, decide, duration, url, token)
    return 0


async def run_watch_connection(
    ws, scope, decide, duration, url, token
) -> None:
    """One connection of the watch loop (#1529): the watch body,
    or — on a refused dial — the one-line auth exit. A plain close
    returns to the loop: the reconnect's snapshot re-sends the
    workspace's pending holds. A stdin EOF from the decide lane
    ends the watch instead: no later prompt can be answered
    either."""
    try:
        await watch_one(ws, scope, decide, duration, url, token)
    except websockets.ConnectionClosed as closed:
        if refused(closed):
            # A token the daemon does not hold cannot become
            # valid by reconnecting — one line, no spin.
            raise SystemExit(f"msks: {wsauth.AUTH_FAILED_MESSAGE}") from None
    except EOFError:
        # stdin closed (no TTY, a redirect, nohup): the lane's
        # prompt can never be answered, and neither can any later
        # one (#1529 review).
        raise SystemExit(
            "msks: --decide cannot prompt: stdin is closed"
        ) from None


async def watch_scope(url: str, token: str | None, ref: str) -> str:
    """The watch's workspace argument as the row's immutable id
    (#1529): the frames the stream filters on name the id, and the
    argument may be a name. A ref that resolves to nothing answers
    the CLI's own not-found exit here — before the dial, not as a
    silent promptless stream."""
    async with api_client(url, token) as client:
        row = await request(client, "GET", f"/api/v1/workspaces/{ref}")
    return row["id"]


def refused(closed: websockets.ConnectionClosed) -> bool:
    """Whether the close is the daemon's 4401 auth refusal."""
    return (
        closed.rcvd is not None
        and closed.rcvd.code == wsauth.CLOSE_AUTH_FAILED
    )


def dial_events(url: str, token: str | None):
    """The events websocket connection (the watch loop's dial)."""
    return wsdial.dial(
        events_url(url), token, None if is_unix(url) else ssl_context(), 2**22
    )


def env_dial_events():
    """The events websocket dial on the environment's own daemon
    (#946): the address and token the environment names, the TLS
    shape the address's own — the watch loop's dial pre-seated,
    the GUI feed's default factory."""
    return dial_events(env_url(), env_token())


class DecideLane:
    """``--decide``'s prompt lane (#1529): the queue of pending
    requests the stream's reader feeds, and the request ids the
    stream has already seen resolved. One prompt runs at a time
    (the terminal is one conversation), and the reader keeps
    reading while it is open — a request that resolves while
    queued is dropped, never asked."""

    def __init__(self) -> None:
        self.prompts: asyncio.Queue[dict | None] = asyncio.Queue()
        self.resolved: set[str] = set()


async def watch_one(ws, scope, decide, duration, url, token) -> None:
    """One connection's lifetime: announce, then print every
    frame. ``--decide`` prompts through the lane, so the reader
    keeps reading while the operator answers; the connection's
    end settles the lane."""
    if scope is not None:
        await ws.send(
            json.dumps({"type": "egress.decider", "workspace": scope})
        )
    lane = DecideLane() if decide else None
    if lane is None:
        async for raw in ws:
            await handle_frame(json.loads(raw), scope, None)
        return
    await watch_deciding(ws, scope, lane, duration, url, token)


async def watch_deciding(
    ws, scope, lane: DecideLane, duration: str, url: str, token: str | None
) -> None:
    """One ``--decide`` connection (#1529): the reader keeps
    reading while the lane prompts, and the connection's end
    settles the lane. The lane's worker task death (a closed
    stdin) surfaces on the next frame: the watch exits instead of
    queueing prompts nobody answers."""
    worker = asyncio.create_task(run_decide_lane(lane, duration, url, token))
    try:
        async for raw in ws:
            await handle_frame(json.loads(raw), scope, lane)
            if worker.done():
                # The lane died (stdin closed, #1529 review): surface
                # its exit on the next frame, not at the next
                # disconnect — a deciderless watch must not look alive.
                await worker
    finally:
        await settle_decide_lane(lane, worker)


async def settle_decide_lane(lane: DecideLane, worker: asyncio.Task) -> None:
    """The connection's end (#1529): the unasked backlog drops —
    the reconnect's snapshot re-sends whatever still pends — and
    the open prompt finishes before the reconnect dials, so two
    prompts never share the terminal. The cost is a window: while
    the operator answers, this connection's registration is gone,
    and new off-allowlist connects fail fast (#1529 review)."""
    while not lane.prompts.empty():
        lane.prompts.get_nowait()
    lane.prompts.put_nowait(None)
    await worker


async def run_decide_lane(
    lane: DecideLane, duration: str, url: str, token: str | None
) -> None:
    """The lane's worker (#1529): one prompt at a time, in arrival
    order. A request another decider (or its own timeout) resolved
    while queued is dropped, never asked. A decide POST that fails
    prints one line and the lane keeps working — the watch stream
    is a separate transport, and one failed verdict must not take
    the decider down with it. A closed stdin ends the watch: no
    later prompt can be answered either."""
    while True:
        row = await lane.prompts.get()
        if row is None:
            return
        if row["id"] in lane.resolved:
            continue
        try:
            await maybe_decide(row, duration, url, token)
        except SystemExit as exc:
            # The decide POST's own one-line exit (a dead dial, an
            # API status): flashed here, and the lane answers the
            # next prompt. EOFError is deliberately not caught: a
            # closed stdin ends the lane, and the reader converts
            # it to the watch's one-line exit (#1529 review) — a
            # SystemExit raised inside a task would crash the
            # loop, not the watch.
            print(
                f"{row['id']} decide failed: {exc}",
                file=sys.stderr,
                flush=True,
            )


async def handle_frame(
    frame: dict, scope: str | None = None, lane: DecideLane | None = None
) -> None:
    """Print one frame; queue the prompts. *scope* (#1529) filters
    the egress family to one workspace's frames — another
    workspace's requests print and prompt nowhere. *lane* carries
    ``--decide``'s prompts; without it the request only prints."""
    event = frame.get("event")
    data = frame.get("data", {})
    if event == "egress.decider_rejected":
        # The registration's refusal (#1529): the daemon names the
        # reason, and a decider that cannot register is an error,
        # not a silent promptless stream.
        raise SystemExit(
            f"msks: decider registration refused: {data['reason']}"
        )
    if out_of_scope(event, data, scope):
        return
    dispatch_egress_event(event, data, lane)


def dispatch_egress_event(
    event: str | None, data: dict, lane: DecideLane | None
) -> None:
    """Route one in-scope egress frame to its print and its lane
    note."""
    if event == "egress.request":
        request_arrived(data, lane)
    elif event == "egress.resolved":
        request_resolved(data, lane)
    elif event == "egress.rules":
        print(rules_line(data), flush=True)


def out_of_scope(event: str | None, data: dict, scope: str | None) -> bool:
    """Whether a scoped watch skips this frame (#1529): the
    egress family's frames name their workspace, and a decider
    for one workspace skips every other's."""
    return (
        scope is not None
        and event in EGRESS_EVENTS
        and data.get("workspace_id") != scope
    )


def request_arrived(data: dict, lane: DecideLane | None) -> None:
    """One pending request: the line prints, and the lane queues
    the prompt (``--decide``)."""
    row = data["request"]
    print(request_line(data), flush=True)
    if lane is not None:
        lane.prompts.put_nowait(row)


def request_resolved(data: dict, lane: DecideLane | None) -> None:
    """One resolution: the line prints, and the lane records the
    id — a request resolved while queued is never asked (#1529)."""
    if lane is not None:
        lane.resolved.add(data["request_id"])
    print(
        f"{data['request_id']}  resolved: {data['decision']}",
        flush=True,
    )


async def maybe_decide(
    row: dict, duration: str, url: str, token: str | None
) -> None:
    """The y/n prompt for a pending request (``--decide``): y
    allows for the duration; anything else denies now — the held
    connection fails fast instead of waiting out the timeout. A
    request resolved elsewhere while the prompt was open (a second
    decider, ``egress decide``, or its timeout) answers the POST
    with a lost-race 404: that prints one line, not a dead watcher
    (#1529). Every other status — a workspace gone, a refused
    verdict — still raises."""
    answer = await asyncio.to_thread(input, f"allow {dest_label(row)}? [y/N] ")
    decision = "allow" if answer.strip().lower() in ("y", "yes") else "deny"
    try:
        async with api_client(url, token) as client:
            await request(
                client,
                "POST",
                f"/api/v1/workspaces/{row['workspace_id']}/egress/requests/"
                f"{row['id']}",
                {"decision": decision, "duration": duration},
            )
    except ApiExit as exc:
        if exc.api_status != 404 or exc.api_detail not in LOST_RACE_DETAILS:
            raise
        print(f"{row['id']} already resolved", flush=True)
        return
    print(f"{row['id']} {decision}d", flush=True)
