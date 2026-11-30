"""The workspace-lifecycle routes (#1, #111, #121, #246, #248):
create, list, read, the ssh identity row, and
start/stop/reset/delete."""

import asyncio
import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.exc import IntegrityError

from ...identity import normalize_public_key
from ...imagestore import list_images as list_catalog_images
from ...imagestore import resolve_hash
from ...microvm.errors import MicrovmError
from ...model.secrets import SECRET_COVERAGES
from ...spec.egress import EGRESS_MODES, parse_allowlist
from ...storage import create_refusal
from .boot import create_name, mint_workspace_id, resolve_boot
from .deps import authed_caller, scoped_caller
from .rows import (
    checked_mounts,
    host_mismatch,
    issue_payloads,
    list_mount_issues,
    mount_state,
    owner_host,
    row_mount_issues,
    serialize_create,
    spec_for,
    starting_workspaces,
    stopping_workspaces,
    workspace_or_404,
)
from .schemas import MountsSet, WorkspaceCreate
from .volumes import move_lock


async def announce_status(
    app, workspace_id: str, status: str, owner: int | None
) -> None:
    """Write one request-path status and publish it (#1019). The
    watcher publishes the transitions its scan finds between the
    row and the seam, but a status this request itself wrote
    reads steady on the next scan — nothing would ever publish
    it. Attached clients learn the move from the frame and re-read
    the listing on it; the frame's shape is the watcher's own
    (``workspace.status``, the id and the word). The frame's
    audience is the workspace's owner (#1095) — the row the
    route resolved carries it.
    """
    await app.state.model.set_status(workspace_id, status)
    await app.state.hub.publish(
        "workspace.status",
        {"id": workspace_id, "status": status},
        owner=owner,
    )


LOG = logging.getLogger(__name__)


def local_running_rows(app, rows: list[dict]) -> list[dict]:
    """The rows this exit stops: running, and owned here — a
    foreign host's VMM is not this daemon's to reach, and a local
    stop would wedge its row at ``stopped``.

    A row mid-start or mid-stop when the exit lands is left alone:
    its launch or stop lives in a request the shutdown already
    waited out, and the next daemon's scan reconciles the row the
    same way it reconciles a crashed one."""
    return [
        row
        for row in rows
        if row["status"] == "running" and not host_mismatch(app, row)
    ]


def log_exit_outcomes(rows: list[dict], outcomes) -> None:
    """Name every exit stop that did not return cleanly: the
    gather captured the outcome instead of letting it unwind the
    teardown, so the log is where the failure surfaces. Every
    exception shape counts — a cancellation is a stop that never
    finished, not silence."""
    for row, outcome in zip(rows, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            LOG.error("exit stop for %s raised: %s", row["id"], outcome)


async def stop_running_workspaces(app) -> None:
    """Stop every locally-owned running workspace at daemon exit
    (#1278): the same graceful shutdown the stop route runs.

    The exit used to leave the VMs to the unit's cgroup kill — a
    hard stop that drops the guest's unflushed page-cache writes
    (the #14 lesson the boot smoke test names: its power-button
    shutdown exists so a hard stop never happens). A first boot's
    writes — the ssh host keys sshd-keygen generates, the seed's
    mount units, cloud-init's state — sit in the guest's dirty
    cache for tens of seconds, and a unit restart inside that
    window boots a root that predates them: sshd fails its
    ExecStartPre on missing host keys, exhausts its restarts, and
    the workspace's forward stays refused forever. The unit's
    KillMode=mixed keeps the signal phase off the VMMs while this
    stop runs; pressing the guest's power button gives logind the
    clean poweroff that lands those writes, so a started-again
    workspace boots a root that carries them. The contract is
    unchanged — the workspaces still stop at daemon exit, now
    cleanly, and their rows land ``stopped``.

    One workspace's failed stop contains itself: the row returns
    to the status it carried, the rest proceed, and the SIGKILL
    the unit sends after the daemon exits still bounds the exit;
    the next daemon's scan reconciles any row the window left
    behind.
    """
    rows = await app.state.model.list_workspaces()
    local = local_running_rows(app, rows)
    outcomes = await asyncio.gather(
        *(stop_workspace_at_exit(app, row) for row in local),
        return_exceptions=True,
    )
    log_exit_outcomes(local, outcomes)


async def best_effort_announce(
    app, workspace_id: str, status: str, owner
) -> None:
    """One exit-path status write. The row is bookkeeping around
    the shutdown, not the shutdown itself, so a write that cannot
    land is logged and the flow continues: the next daemon's scan
    reconciles whatever the row was left with, the same way it
    reconciles a crashed stop."""
    try:
        await announce_status(app, workspace_id, status, owner)
    except Exception as exc:
        LOG.warning(
            "exit stop could not mark %s %s (%r); the row waits for "
            "the next daemon's scan",
            workspace_id,
            status,
            exc,
        )


async def stop_workspace_at_exit(app, row: dict) -> None:
    """One workspace's exit stop: the stop route's flow without
    the route — announce ``stopping``, shut the guest down, and
    land ``stopped``; a failed shutdown restores the row the
    request-path stop would restore. The in-flight marker the
    watcher honors during the graceful window is taken and
    released the same way the route takes it (#789), so a
    ``stopping`` row under a live VMM reads as the mark it is
    whatever scans it."""
    workspace_id = row["id"]
    owner = row["owner_uid"]
    in_flight = stopping_workspaces(app)
    in_flight.add(workspace_id)
    try:
        await best_effort_announce(app, workspace_id, "stopping", owner)
        try:
            await app.state.microvm.shutdown(workspace_id)
        except MicrovmError as exc:
            LOG.warning(
                "exit stop for %s failed (%s); row stays %s",
                workspace_id,
                exc,
                row["status"],
            )
            await best_effort_announce(app, workspace_id, row["status"], owner)
            return
        await best_effort_announce(app, workspace_id, "stopped", owner)
    finally:
        in_flight.discard(workspace_id)


def image_ref(images, image_hash: str | None) -> str | None:
    """The catalog reference for a workspace's image hash (#470
    L3) — ``name:version``, the words a listing's IMAGE column
    reads — resolved against ONE catalog listing the caller
    holds (the listing endpoint is polled every second by an open
    page and every five by the standing list refresh, so a
    per-row catalog walk would rescan the directory N times a
    request). None when the catalog cannot resolve the digest (a
    pruned image, a row older than the hash, no image at all).
    The digest stays in the row's own field; this is the
    human-facing alias."""
    if not image_hash:
        return None
    record = resolve_hash(image_hash, images)
    if record is None:
        return None
    return f"{record.name}:{record.version}"


def router(app) -> APIRouter:
    """The workspace-lifecycle routes."""
    api = APIRouter()

    @api.post("/api/v1/workspaces")
    async def create_workspace(
        body: WorkspaceCreate, caller: int = Depends(authed_caller)
    ) -> Response:
        name = create_name(body)
        if name is None:
            # A nameless create shares nothing keyable with another
            # create (the id mint and the primary-key index are the
            # whole race story), so it takes no create lock.
            return await create_workspace_locked(body, name, caller)
        async with await serialize_create(app, name):
            return await create_workspace_locked(body, name, caller)

    async def create_workspace_locked(
        body: WorkspaceCreate, name: str | None, caller: int
    ) -> Response:
        # The ref namespace is one namespace (#246): a name another
        # workspace already owns in the caller's view, OR another
        # workspace's id, is refused — ref resolution prefers the
        # id, so a workspace named like a live id would be silently
        # shadowed by it (every command with that name would aim at
        # the other workspace). get_workspace answers for both
        # spellings; since #1082 the view is the caller's own — a
        # name another (non-bypassed) owner holds is free.
        if name is not None and (
            await app.state.model.create_ref_blocked(name, caller)
        ):
            raise HTTPException(status_code=409, detail="workspace exists")
        # The #246 instance id: minted by the daemon, immutable, and
        # never reused while its workspace lives — artifact paths,
        # caches, and every keyed surface derive from it, so a
        # workspace recreated under the same name is a different id
        # and cannot collide with the first instance anywhere.
        workspace_id = await mint_workspace_id(app.state.model)
        # The state-disk floor (#184): a create below it is the #180
        # failure mode in the making, so it answers a named 507 with
        # the reclaim path spelled out instead of wedging later —
        # and, on a VM-hosted daemon, the Mac's grow command beside
        # it (#721).
        mounts = app.state.settings.mounts
        refusal = create_refusal(
            app.state.settings.vmm, grow_hint=mounts.disk_grow_hint
        )
        if refusal is not None:
            raise HTTPException(status_code=507, detail=refusal)
        boot = resolve_boot(app, body, workspace_id)
        # The consent posture (#69), fixed at create with the rest of
        # the egress facts: an unknown mode or an invalid spec is a
        # named 400 here, not a first-boot surprise.
        mode = (
            body.egress_mode
            if body.egress_mode is not None
            else app.state.settings.net.egress_mode
        )
        try:
            if mode not in EGRESS_MODES:
                raise ValueError(
                    f"egress_mode must be one of {list(EGRESS_MODES)}, "
                    f"got {mode!r}"
                )
            specs = parse_allowlist(body.egress_allowlist or [])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        boot["egress_mode"] = mode
        boot["egress_allowlist"] = specs
        # The owner-wide placeholder posture (#339, #1083), fixed
        # at create and changeable later: an unknown value is a named
        # 400 here, like the consent posture above.
        coverage = body.secret_coverage or "all"
        if coverage not in SECRET_COVERAGES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"secret_coverage must be one of "
                    f"{list(SECRET_COVERAGES)}, got {coverage!r}"
                ),
            )
        boot["secret_coverage"] = coverage
        # The workspace's mounts (#620, part #624): validated here
        # against the #667 gates and the row rules — a create
        # with a mount the daemon refuses answers a named 400 with
        # nothing written, like every other create-time fact.
        if body.mounts:
            try:
                boot["mounts"] = [
                    mount.as_dict()
                    for mount in checked_mounts(
                        app, [mount.model_dump() for mount in body.mounts]
                    )
                ]
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
        # The operator's key is the identity (#486): the client sends
        # its public half with the create — from the operator's
        # configured key file (identity_file / MSKSC_IDENTITY_FILE)
        # or a one-off --pubkey — and the daemon validates shape,
        # re-annotates provenance, and stores the public half only;
        # the key endpoint carries no private field at all (#497).
        # msks never mints. A create
        # with no key at all (a deliberate API call, or a payload-
        # only workspace) seeds no key: the guest answers the
        # console alone (#481's root autologin), and rows minted
        # before #486 keep serving the halves they already hold.
        if body.ssh_pubkey is not None:
            try:
                algo, key_body = normalize_public_key(body.ssh_pubkey)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            comment = name or workspace_id
            boot["ssh_pubkey"] = f"{algo} {key_body} msks-client:{comment}"
        # The creation name rides the seed's meta-data as the
        # guest's hostname (#370); a nameless workspace seeds the
        # minted id there instead (seed_metadata's fallback).
        boot["name"] = name
        # The persistent artifacts (#14) come before the row: a refused
        # create (a leftover artifact from a previous workspace of this
        # id) answers 503 with nothing written and nothing removed, and
        # a row in the table always has its artifacts underneath it.
        try:
            await app.state.microvm.prepare(spec_for(boot))
        except MicrovmError:
            # A racer may have won this name between the pre-check and
            # the strict prepare — its artifacts are the "leftover",
            # and the honest answer is the 409, not a removal plea.
            if name is not None and (
                await app.state.model.create_ref_blocked(name, caller)
            ):
                raise HTTPException(
                    status_code=409, detail="workspace exists"
                ) from None
            raise
        try:
            row = await app.state.model.create_workspace(
                spec_for(boot),
                image_hash=boot["image_hash"],
                host=owner_host(app),
                name=name,
                owner_uid=caller,
            )
        except IntegrityError:
            # The insert lost the race. The winner's row owns whatever
            # blank artifacts sit at this id's paths now (ours and its
            # are indistinguishable), so nothing is cleaned up — the
            # row-exists-⇒-artifacts-exist invariant must not break.
            # The collision is the name index in practice; a same-id
            # mint race between two different names (~2⁻²⁰) answers
            # the same 409, and a retried create succeeds.
            raise HTTPException(
                status_code=409, detail="workspace exists"
            ) from None
        # The create's reply carries the derived mount state like
        # every row the daemon serves (#620, part #624) — the set
        # just validated it healthy against the config it read.
        row["mount_issues"] = issue_payloads(await row_mount_issues(app, row))
        # The listing's clients learn the row from the frame
        # (#1019), not from a poll: the create announces itself,
        # to the creating owner (#1095).
        await app.state.hub.publish(
            "workspace.created",
            {"id": workspace_id, "name": name},
            owner=row["owner_uid"],
        )
        return Response(
            status_code=201,
            content=json.dumps(row),
            media_type="application/json",
        )

    @api.get("/api/v1/create-defaults")
    async def create_defaults(
        caller: int = Depends(authed_caller),
    ) -> dict:
        """The sizes a create lands on when its body leaves them
        unset: the settings' root/home defaults, MiB — the TUI
        create form's size placeholders hint them."""
        vmm = app.state.settings.vmm
        return {"root_mib": vmm.root_mib, "home_mib": vmm.home_mib}

    @api.get("/api/v1/workspaces")
    async def list_workspaces(
        caller: int = Depends(authed_caller),
    ) -> list[dict]:
        """The workspace rows with each image's catalog reference
        (#470 L3) — the listing's client prefers the reference and
        keeps the digest as its own fallback. One catalog walk
        serves every row. The rows are the caller's own (#1082):
        root and the daemon's uid see every row, every other peer
        sees the workspaces it created."""
        rows = await app.state.model.list_workspaces(viewer=caller)
        images = list_catalog_images(app.state.settings.vmm.state_dir)
        # The derived mount state rides every row (#620, part
        # #624): one holders walk serves the listing, and the
        # skip/conflict markers the CLI and TUI render read it.
        issues_by_id = await list_mount_issues(app, rows)
        for row in rows:
            row["image_ref"] = image_ref(images, row.get("image_hash"))
            row["mount_issues"] = issue_payloads(issues_by_id[row["id"]])
        return rows

    @api.get("/api/v1/workspaces/{workspace_id}")
    async def get_workspace(
        workspace_id: str, caller: int = Depends(scoped_caller)
    ) -> dict:
        row = await workspace_or_404(app, workspace_id, caller)
        row["mount_issues"] = issue_payloads(await row_mount_issues(app, row))
        return row

    @api.get("/api/v1/workspaces/{workspace_id}/ssh-key")
    async def workspace_ssh_key(
        workspace_id: str, caller: int = Depends(scoped_caller)
    ) -> dict:
        """The workspace's ssh identity row, token-gated (#486).

        The operator's public half alone (#497, #499): the daemon
        stores the public line only — the private half is the
        operator's own key, and it never crosses the API.
        ``created_at`` (#245) stamps the workspace
        *instance*, and ``id``/``name`` (#246) carry its immutable
        identity — the client keys its caches on the id, so a
        workspace recreated under the same name cannot collide with
        the first instance's cached host keys. ``user`` (#248) is
        the workspace's recorded login user — the default
        ``msks ssh`` and ``msks rsync`` dial as. A row created
        before per-workspace users answers ``null``; the guest
        carries the key for root and its own ``msks`` account
        either way, and the client dials root for it (#500).
        ``seed_epoch`` (#803) is a monotonic counter, one bump per
        seed bake or renewal — 0 from create. A renewal
        re-provisions the guest and the stock cloud-init ssh
        module regenerates its host keys (Debian, Fedora; NixOS
        omits the module), so the client rotates its host-key
        cache on a change here.
        """
        # Resolve through the 404/ambiguity seam first (#1082): a
        # foreign row answers 404 like an absent one, and a name
        # more than one owner holds answers the 409 naming them —
        # the id the resolve lands is never ambiguous.
        row = await workspace_or_404(app, workspace_id, caller)
        key = await app.state.model.get_ssh_key(row["id"], viewer=caller)
        if key is None:
            raise HTTPException(status_code=404, detail="no such workspace")
        if key["public_key"] is None:
            raise HTTPException(
                status_code=404,
                detail=f"workspace {workspace_id} has no ssh identity",
            )
        return {
            "id": key["id"],
            "name": key["name"],
            "public_key": key["public_key"],
            "created_at": key["created_at"],
            "user": key["login_user"],
            "disk_epoch": key["disk_epoch"],
            "seed_epoch": key["seed_epoch"],
        }

    # The #41 immutability contract, said out loud: the create-time
    # shape (user_data above all) never changes — a mutation attempt
    # gets a named error instead of a bare 405 from the router's
    # method table. Two facts move through their own narrow verbs:
    # the name (#1284) and the sizes and topology (#184), through
    # the rename and resize routes.
    @api.put("/api/v1/workspaces/{workspace_id}")
    @api.patch("/api/v1/workspaces/{workspace_id}")
    async def mutate_workspace(
        workspace_id: str, caller: int = Depends(scoped_caller)
    ) -> dict:
        await workspace_or_404(app, workspace_id, caller)
        raise HTTPException(
            status_code=405,
            detail=(
                "workspaces cannot be modified after create (user_data is "
                "create-time; the name moves through POST "
                f"/api/v1/workspaces/{workspace_id}/rename and sizes and "
                "topology through POST "
                f"/api/v1/workspaces/{workspace_id}/resize); delete "
                "the workspace and recreate it to change anything else"
            ),
        )

    @api.post("/api/v1/workspaces/{workspace_id}/mounts")
    async def set_mounts(
        workspace_id: str,
        body: MountsSet,
        caller: int = Depends(scoped_caller),
    ) -> dict:
        """Set the workspace's mounts (#620, part #624): the full
        replacement list — an empty list clears them. Next-start
        semantics, like resize: a running VM keeps the devices it
        attached; the next start attaches this set (and the seed
        it bakes carries these units, #623).

        The daemon validates the list against its gates (an
        empty allowed-roots config refuses every mount; a path
        outside them names the config's remedy) and the row rules
        (canonical absolute paths, mutual disjointness, a host
        path once). The reply is the refreshed row with its
        derived mount state."""
        row = await workspace_or_404(app, workspace_id, caller)
        try:
            mounts = checked_mounts(
                app, [mount.model_dump() for mount in body.mounts]
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        await app.state.model.set_mounts(
            row["id"], [mount.as_dict() for mount in mounts]
        )
        fresh = await app.state.model.get_workspace(row["id"], viewer=caller)
        if fresh is None:
            # A delete landed between the set and this read; the
            # set wrote a row nobody owns. The honest answer for
            # a workspace that is no longer there.
            raise HTTPException(status_code=404, detail="no such workspace")
        # The mounts move announces itself (#1019): the row's
        # mounts, its derived issues, and the pending marker all
        # moved, and the clients that paint them re-read on the
        # frame. The audience is the row's owner (#1095).
        await app.state.hub.publish(
            "workspace.mounts",
            {"id": row["id"]},
            owner=row["owner_uid"],
        )
        fresh["mount_issues"] = issue_payloads(
            await row_mount_issues(app, fresh)
        )
        return fresh

    @api.post("/api/v1/workspaces/{workspace_id}/start")
    async def start_workspace(
        workspace_id: str, caller: int = Depends(scoped_caller)
    ) -> dict:
        row = await workspace_or_404(app, workspace_id, caller)
        workspace_id = row["id"]
        mismatch = host_mismatch(app, row)
        if mismatch is not None:
            # Placement is a fact about the artifacts, not a
            # preference: booting elsewhere would present an empty
            # /home and a pristine root as if they were the data.
            raise HTTPException(status_code=409, detail=mismatch)
        # The home-volume move lock (#80): a volume import that
        # renames a new file over the boot's path mid-attach would
        # silently lose every guest write after the rename, so the
        # boot and any in-flight move serialize — the status write
        # stays inside the hold or a waiter would read a stale row.
        async with move_lock(app, workspace_id):
            # Re-read under the lock (#280 review): a mode switch
            # landing between the outer read and this hold must not
            # boot under the posture the outer row named — the
            # permissive direction would leave the row and every
            # rules frame claiming a lockdown the VM does not run.
            # The owner filter rides the re-read (#1082): the mask
            # answers the caller the outer resolve proved.
            row = await app.state.model.get_workspace(
                workspace_id, viewer=caller
            )
            if row is None:
                raise HTTPException(
                    status_code=404, detail="no such workspace"
                )
            # The holding mark writes before the launch (#620,
            # part #621): the exclusivity derivation reads other
            # rows' statuses, and a row still reading
            # ``created``/``stopped`` through its whole launch
            # window would admit a second rw attacher to a
            # ``multi: false`` share. ``starting`` is in the
            # holding set; a failed launch restores the prior
            # status (#158 — the row stays startable), and a
            # daemon crash leaves it for the watcher's scan to
            # reconcile, the same observer that heals any other
            # crashed start.
            prior_status = row["status"]
            in_flight = starting_workspaces(app)
            in_flight.add(workspace_id)
            try:
                await announce_status(
                    app, workspace_id, "starting", row["owner_uid"]
                )
                # The mount skips publish before the launch (#620,
                # part #621): a start proceeds without a mount the
                # #667 gates refuse — every skip is state, an event
                # now, derived again on every later read. The seam
                # (#622) attaches exactly the remainder. The skip
                # frames name the workspace, so their audience is
                # its owner (#1095).
                attachable, issues = await mount_state(app, row)
                for issue in issues:
                    await app.state.hub.publish(
                        issue.event,
                        issue.payload(workspace_id),
                        owner=row["owner_uid"],
                    )
                await app.state.microvm.launch(
                    spec_for(row, mounts=attachable)
                )
            except MicrovmError:
                await announce_status(
                    app, workspace_id, prior_status, row["owner_uid"]
                )
                raise
            finally:
                # The whole marked region sits inside the finally's
                # reach: an unexpected error between the mark and
                # the launch would otherwise leave the marker set
                # forever — a row wedged at starting that holds rw
                # exclusivity and never reconciles (round 3 review).
                in_flight.discard(workspace_id)
            # The attached snapshot lands with the running status
            # (#756): the set this launch took, beside the
            # configured set it read — a failed launch above
            # restores the prior status and keeps the previous
            # snapshot, so the pending story still names the last
            # start that truly attached.
            await app.state.model.set_attached_mounts(
                workspace_id, [mount.as_dict() for mount in attachable]
            )
            # The booted-sizes snapshot lands beside it (#898):
            # the deferred half the launch ran (root growth and
            # the topology; home bytes applied at resize and ride
            # nothing) — the record the row's sizes read against
            # for the pending story, the same launch-read row the
            # spec took.
            await app.state.model.set_booted_sizes(
                workspace_id,
                row["cpus"],
                row["mem_mib"],
                row["root_mib"],
            )
            await announce_status(
                app, workspace_id, "running", row["owner_uid"]
            )
        return {"id": workspace_id, "status": "running"}

    @api.post("/api/v1/workspaces/{workspace_id}/stop")
    async def stop_workspace(
        workspace_id: str, caller: int = Depends(scoped_caller)
    ) -> dict:
        row = await workspace_or_404(app, workspace_id, caller)
        workspace_id = row["id"]
        if mismatch := host_mismatch(app, row):
            # A stop from a non-owning host cannot reach the VMM; a
            # local no-op would mark a running VM stopped.
            raise HTTPException(status_code=409, detail=mismatch)
        # The stopping mark (#789): the graceful shutdown runs
        # power-button presses up to the shutdown timeout inside
        # this request, and a row reading ``running`` through the
        # whole window lies to every observer (the TUI tick,
        # ``msks ls``, a second client). The seam cannot say it —
        # the VMM answers ``Running`` until it exits — so the
        # daemon owns the word as request-scoped state, like the
        # start flow's ``starting``: written before the shutdown,
        # the prior
        # status restored when the shutdown fails (a timeout
        # leaves the guest alive), ``stopped`` when it lands. The
        # watcher leaves the mark alone while the stop lives in
        # this process; a daemon crash leaves no marker, and the
        # next scan reconciles the row per the seam.
        prior_status = row["status"]
        in_flight = stopping_workspaces(app)
        in_flight.add(workspace_id)
        try:
            await announce_status(
                app, workspace_id, "stopping", row["owner_uid"]
            )
            await app.state.microvm.shutdown(workspace_id)
        except MicrovmError:
            await announce_status(
                app, workspace_id, prior_status, row["owner_uid"]
            )
            raise
        finally:
            # The marker dies with the request on every path: a
            # marker left behind would wedge the row at
            # ``stopping`` against every scan forever.
            in_flight.discard(workspace_id)
        await announce_status(app, workspace_id, "stopped", row["owner_uid"])
        return {"id": workspace_id, "status": "stopped"}

    @api.post("/api/v1/workspaces/{workspace_id}/reset")
    async def reset_workspace(
        workspace_id: str, caller: int = Depends(scoped_caller)
    ) -> dict:
        """Factory reset: a pristine root, the same /home (#14)."""
        row = await workspace_or_404(app, workspace_id, caller)
        workspace_id = row["id"]
        if mismatch := host_mismatch(app, row):
            # The overlay lives on its owning host; resetting it from
            # here would no-op on this host's (absent) file and lie
            # about a pristine root.
            raise HTTPException(status_code=409, detail=mismatch)
        # The overlay is the running root device — stop the VM first,
        # with kill as the fallback for a wedged one (same contract
        # as delete).
        try:
            await app.state.microvm.shutdown(workspace_id)
        except MicrovmError:
            await app.state.microvm.kill(workspace_id)
        await app.state.microvm.reset(workspace_id)
        await announce_status(app, workspace_id, "created", row["owner_uid"])
        return {"id": workspace_id, "status": "created"}

    @api.delete("/api/v1/workspaces/{workspace_id}")
    async def delete_workspace(
        workspace_id: str, caller: int = Depends(scoped_caller)
    ) -> dict:
        row = await workspace_or_404(app, workspace_id, caller)
        workspace_id = row["id"]
        if mismatch := host_mismatch(app, row):
            # Deleting the row from a non-owning host would orphan a
            # possibly-running VM: every route 404s without the row.
            raise HTTPException(status_code=409, detail=mismatch)
        # The home-volume move lock (#80 review): a delete that
        # races an import must not leave the row gone with the
        # import's rename landing after it (an orphaned volume the
        # next create would refuse on). Delete holds the same lock
        # the import does, so the pair is ordered either way.
        async with move_lock(app, workspace_id):
            # A wedged VM must still be deletable: a failed graceful
            # shutdown falls back to kill before cleanup.
            try:
                await app.state.microvm.shutdown(workspace_id)
            except MicrovmError:
                await app.state.microvm.kill(workspace_id)
            await app.state.microvm.cleanup(workspace_id)
            await app.state.model.delete_workspace(workspace_id)
        # The removal announces itself (#1019): the clients that
        # hold the row close its page and drop it from their
        # listings on the frame. The audience is the row's owner
        # (#1095) — the frame carries the id and name.
        await app.state.hub.publish(
            "workspace.removed",
            {"id": workspace_id, "name": row.get("name")},
            owner=row["owner_uid"],
        )
        return {"deleted": workspace_id}

    return api
