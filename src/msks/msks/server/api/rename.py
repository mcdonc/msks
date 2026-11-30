"""The rename route (#1284): one workspace's label rewritten.

The name is row state alone — the immutable id owns every path,
key, and cache — so a rename moves no bytes and no artifacts:
the row's ``name`` column rewrites, the old name stops resolving
on the workspace-ref routes, and the new one resolves to the
same row (its id, disks, ssh identity, mounts, and egress
posture untouched). The create grammar and the one-namespace
rule hold exactly as at create: the new name answers the 409
when any workspace's id or the renaming row's owner view
already holds it, and the create lock for the new name holds
the pair against a create of it. A rename to the name the row
already answers is a no-op — the row unchanged, nothing
published.
"""

import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.exc import IntegrityError

from .deps import scoped_caller
from .rows import (
    issue_payloads,
    row_mount_issues,
    serialize_create,
    workspace_or_404,
)
from .schemas import WorkspaceRename


def router(app) -> APIRouter:
    """The rename route."""
    api = APIRouter()

    @api.post("/api/v1/workspaces/{workspace_id}/rename")
    async def rename_workspace(
        workspace_id: str,
        body: WorkspaceRename,
        caller: int = Depends(scoped_caller),
    ) -> Response:
        # The ref resolves through the request's owner scope like
        # every workspace-ref route (#1084): a scoped "rename the
        # build alice holds" addresses her row by the bare name.
        row = await workspace_or_404(app, workspace_id, caller)
        workspace_id = row["id"]
        # A rename to the name the row already answers is a no-op
        # (#1284): the row stands, nothing is published, and a
        # retry by id or by the new name reads the same 200 the
        # first call answered — the old name is gone the moment
        # the first one landed.
        if body.name != row.get("name"):
            # The rename's namespace is the row's owner's (#1284):
            # the label the row will hold must stay free in the
            # owner's view — the same rule a create of that name
            # answers to — whatever the caller's own authority,
            # because the name lands on the row, not the caller.
            # The create lock for the new name (#111, #246) holds
            # the pair against a concurrent create of it, and the
            # unique (owner, name) index is the backstop.
            async with await serialize_create(app, body.name):
                if await app.state.model.create_ref_blocked(
                    body.name, row["owner_uid"]
                ):
                    raise HTTPException(
                        status_code=409, detail="workspace exists"
                    )
                try:
                    moved = await app.state.model.rename_workspace(
                        workspace_id, body.name
                    )
                except IntegrityError:
                    # The update lost the race the pre-check read
                    # before: the honest answer is the 409, the
                    # row untouched — the create route's own
                    # contract.
                    raise HTTPException(
                        status_code=409, detail="workspace exists"
                    ) from None
                if not moved:
                    # A delete won the row between the resolve and
                    # the write: the honest answer for a workspace
                    # that is no longer there.
                    raise HTTPException(
                        status_code=404, detail="no such workspace"
                    )
                # The rename announces itself (#1019): the
                # workspace family the listing and the row page
                # re-read on, carrying the id and the new name.
                # The audience is the row's owner (#1095) — the
                # owner the rename never moves.
                await app.state.hub.publish(
                    "workspace.renamed",
                    {"id": workspace_id, "name": body.name},
                    owner=row["owner_uid"],
                )
        # The reply reads through the caller's own view, the set
        # route's pattern: the fresh row with its derived mount
        # state, whatever path wrote it.
        renamed = await app.state.model.get_workspace(
            workspace_id, viewer=caller
        )
        if renamed is None:
            raise HTTPException(status_code=404, detail="no such workspace")
        renamed["mount_issues"] = issue_payloads(
            await row_mount_issues(app, renamed)
        )
        return Response(
            content=json.dumps(renamed), media_type="application/json"
        )

    return api
