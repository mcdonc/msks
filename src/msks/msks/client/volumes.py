"""The disk-surface commands: ``msks storage`` (#184), the
``msks home`` volume moves (#80), and the ``msks workspace``
transfer pair (#1333) — the group the CLI's typer layer
(:mod:`msks.client.cli`) dispatches into. The storage report reads
the state-disk budget with its per-workspace cost/ceiling table and
the catalog costs; the home commands stream a workspace's /home
volume out to a file and back in from one, through the daemon; the
transfer commands bundle both disks and the create-time config of
a stopped workspace into one file another install reads back.
"""

import asyncio
import contextlib
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import NamedTuple

from ..spec.images import NO_SUCH_IMAGE_DETAIL
from .context import call, env_token, env_url
from .images import imported_cell
from .jsonio import ApiExit, outcome
from .resize import display_name
from .rest import STREAM_WINDOW_B, api_client, download, upload
from .stdio import DrainSink
from .tabular import framed_text

#: One mebibyte, the unit the API's MiB-denominated sizes render in
#: (the client's local copy of the unit; #397 keeps the client off
#: daemon modules for a constant).
MIB = 1024 * 1024


def human_bytes(count: int) -> str:
    """Bytes in binary units: 512K, 812M, 23.4G — a whole number
    whenever the decimal would add nothing (2G, 40G)."""
    gib = count / 1024**3
    if gib >= 1:
        tenths = round(gib, 1)
        if tenths == int(tenths):
            return f"{int(tenths)}G"
        return f"{tenths:.1f}G"
    if count >= 1024**2:
        return f"{round(count / 1024**2)}M"
    return f"{max(count // 1024, 0)}K"


def cost_pair(cost_bytes: int, ceiling_mib: int) -> str:
    """One cost/ceiling cell: the blocks a workspace pays beside the
    virtual size its guest sees as the quota."""
    return f"{human_bytes(cost_bytes)} / {human_bytes(ceiling_mib * MIB)}"


def state_line(state: dict) -> str:
    """The budget line: what the state disk holds and how close it is
    to the named pressure condition."""
    return (
        f"state disk    used {human_bytes(state['used'])} "
        f"of {human_bytes(state['total'])}    "
        f"free {human_bytes(state['free'])}    pressure {state['pressure']}"
    )


def render_storage(
    report: dict, as_json: bool, workspace_id: str | None = None
) -> str:
    """The whole capacity report: budget line, per-workspace
    cost/ceiling table, catalog costs — or one JSON document."""
    if as_json:
        return json.dumps(report, indent=2)
    parts = [state_line(report["state"])]
    workspaces = workspace_table(narrowed(report["workspaces"], workspace_id))
    if workspaces:
        parts.append(workspaces)
    if images := image_cost_table(report["images"]):
        parts.append(images)
    return "\n\n".join(parts)


def storage_cells(ws: dict) -> list[str]:
    """One workspace row's cells: label, both cost/ceiling cells,
    total cost — the name is the human key (#246), the id rides in
    the ``--json`` document."""
    return [
        display_name(ws),
        cost_pair(ws["root_bytes"], ws["root_mib"]),
        cost_pair(ws["home_bytes"], ws["home_mib"]),
        human_bytes(ws["root_bytes"] + ws["home_bytes"]),
    ]


def narrowed(workspaces: list[dict], ref: str | None) -> list[dict]:
    """The rows one table shows: every row, or the one workspace the
    ref names — its id or its name (#246)."""
    if ref is None:
        return workspaces
    return [ws for ws in workspaces if ref in (ws["id"], ws.get("name"))]


def workspace_table(workspaces: list[dict]) -> str:
    """The framed per-workspace cost/ceiling table — empty
    when none."""
    return framed_text(
        ["workspace", "root cost/ceiling", "home cost/ceiling", "cost"],
        [storage_cells(ws) for ws in workspaces],
    )


def image_cost_table(images: list[dict]) -> str:
    """The catalog cost table.

    Rows that carry their import time (#186) show it, so entries
    sharing a reference read as distinct; a daemon predating
    stamps keeps the two-column table.
    """
    stamped = any(image.get("imported") for image in images)
    headers = ["image", "imported", "cost"] if stamped else ["image", "cost"]
    rows = [
        [
            f"{image['name']}:{image['version']}",
            *([imported_cell(image)] if stamped else []),
            human_bytes(image["bytes"]),
        ]
        for image in images
    ]
    return framed_text(headers, rows)


def cmd_storage(
    workspace_id: str | None = None,
    as_json: bool = False,
    transport=None,
) -> int:
    """``msks storage``: the state-disk budget and its consumers."""
    report = asyncio.run(call("GET", "/api/v1/storage", transport=transport))
    if workspace_id is not None and not narrowed(
        report["workspaces"], workspace_id
    ):
        raise SystemExit(f"msks: no such workspace: {workspace_id}")
    print(render_storage(report, as_json, workspace_id))
    return 0


# --- Home-volume export/import (#80) ---


def home_path(workspace_id: str) -> str:
    """The workspace's home-volume byte-stream endpoint."""
    return f"/api/v1/workspaces/{workspace_id}/home"


async def run_home_export(
    url: str, token: str | None, workspace_id: str, out: str, transport
) -> int:
    """GET the volume stream and write it to ``out``; the bytes."""
    async with api_client(url, token, transport) as client:
        if out == "-":
            return await download(
                client, home_path(workspace_id), DrainSink(sys.stdout.buffer)
            )
        try:
            with open(out, "wb") as sink:
                return await download(client, home_path(workspace_id), sink)
        except OSError as exc:
            raise SystemExit(f"msks: cannot write {out}: {exc}") from None


def volume_source(path: str):
    """The opened upload body: stdin for ``-``, else the file.

    Opening happens here, not inside the stream: an unreadable
    source fails with one line before any network activity.
    """
    if path == "-":
        return sys.stdin.buffer
    try:
        return open(path, "rb")
    except OSError as exc:
        raise SystemExit(
            f"msks: cannot read volume image {path}: {exc}"
        ) from None


async def file_windows(source) -> AsyncIterator[bytes]:
    """Yield an open binary source's bytes in stream windows.

    Reads run off the event loop; stdin keeps its shell-owned
    lifecycle (only the file the command opened is closed).
    """
    try:
        while window := await asyncio.to_thread(source.read, STREAM_WINDOW_B):
            yield window
    finally:
        if source is not sys.stdin.buffer:
            source.close()


async def run_home_import(
    url: str, token: str | None, workspace_id: str, source_path: str, transport
) -> int:
    """PUT the volume stream; the daemon's reported byte count.

    The source opens here and closes in the ``finally`` even when
    the exchange dies before the body is consumed (a dead dial):
    the file never waits for garbage collection.
    """
    source = volume_source(source_path)
    owns = source is not sys.stdin.buffer
    try:
        async with api_client(url, token, transport) as client:
            reply = await upload(
                client, home_path(workspace_id), file_windows(source)
            )
        return imported_bytes(reply)
    finally:
        if owns:
            source.close()


def imported_bytes(reply: dict) -> int:
    """The reply's byte count, or the one-line refusal when a 2xx
    answer carries none (a daemon that is not this protocol)."""
    count = reply.get("bytes")
    if not isinstance(count, int):
        raise SystemExit(
            "msks: the daemon's import reply carried no byte count"
        )
    return count


def cmd_home_export(
    workspace_id: str,
    out: str | None = None,
    as_json: bool = False,
    transport=None,
) -> int:
    """``msks home export``: download a workspace's /home volume."""
    target = out if out is not None else f"{workspace_id}.ext4"
    try:
        total = asyncio.run(
            run_home_export(
                env_url(), env_token(), workspace_id, target, transport
            )
        )
    except BrokenPipeError:
        raise SystemExit(broken_pipe_line(target)) from None
    doc = {"id": workspace_id, "file": target, "bytes": total}
    if target == "-":
        # Bytes own stdout; the confirmation goes to stderr.
        if as_json:
            print(json.dumps(doc), file=sys.stderr)
        else:
            print(
                f"msks: exported {workspace_id} ({total} bytes)",
                file=sys.stderr,
            )
    else:
        outcome(
            as_json,
            doc,
            f"exported {workspace_id} ({total} bytes) to {target}",
        )
    return 0


def broken_pipe_line(target: str) -> str:
    """The one-line report for a reader that went away (#80).

    ``- | head`` or a downstream compressor on a full disk closes
    the pipe mid-stream; stdout is unusable from here on, so its
    buffered remains are pointed at devnull before the interpreter
    flush would traceback on them again at exit.
    """
    with contextlib.suppress(OSError, ValueError, AttributeError):
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
    return f"msks: the export's reader closed early ({target})"


def cmd_home_import(
    workspace_id: str,
    source_path: str,
    as_json: bool = False,
    transport=None,
) -> int:
    """``msks home import``: replace a workspace's /home volume."""
    total = asyncio.run(
        run_home_import(
            env_url(), env_token(), workspace_id, source_path, transport
        )
    )
    outcome(
        as_json,
        {"id": workspace_id, "bytes": total},
        f"imported {total} bytes into {workspace_id}",
    )
    return 0


# --- The workspace transfer pair (#1333) ---


#: The bundle's manifest member: the row's create-time config plus
#: each disk member's sha256.
MANIFEST_MEMBER = "manifest.json"

#: The bundle's disk members: the root overlay and the home
#: volume, the two files the two stream pairs move.
ROOT_MEMBER = "root.qcow2"
HOME_MEMBER = "home.ext4"

#: The manifest's bundle marker: a future incompatibility bumps it
#: and the import refuses what it cannot read.
BUNDLE_VERSION = 1

#: The row fields the manifest carries: the create-time config the
#: import's create body reads, the set the clone route copies.
MANIFEST_FIELDS = (
    "name",
    "image_hash",
    "kernel",
    "initrd",
    "rootfs",
    "cmdline",
    "cpus",
    "mem_mib",
    "root_mib",
    "home_mib",
    "egress",
    "egress_mode",
    "secret_coverage",
    "egress_allowlist",
    "mounts",
    "user_data",
    "ssh_pubkey",
    "login_user",
    "timezone",
)

#: The manifest fields an import cannot work without: the create
#: body reads each unconditionally. Every other manifest field may
#: read as None (a nameless workspace, a keyless create, no
#: user_data), so only these are required.
REQUIRED_FIELDS = (
    "cpus",
    "mem_mib",
    "root_mib",
    "home_mib",
    "egress",
    "egress_mode",
    "secret_coverage",
)


def root_path(workspace_id: str) -> str:
    """The workspace's root-overlay byte-stream endpoint."""
    return f"/api/v1/workspaces/{workspace_id}/root"


class DiskMember(NamedTuple):
    """One disk beside the bundle: its scratch path, its sha256
    over the bytes it holds, and its byte count."""

    path: Path
    sha256: str
    bytes: int


class HashingSink:
    """A file sink that hashes while it writes: the export's digest
    record, computed over the same bytes the bundle holds."""

    def __init__(self, handle) -> None:
        self.handle = handle
        self.digest = hashlib.sha256()

    def write(self, chunk: bytes) -> None:
        self.handle.write(chunk)
        self.digest.update(chunk)


def manifest_document(row: dict) -> dict:
    """The manifest the bundle carries: the row's create-time
    config under the bundle marker. Everything else the row serves
    (status, placement, epochs, stamps) is the source install's
    own story and stays off the wire."""
    doc = {"bundle": BUNDLE_VERSION}
    for field in MANIFEST_FIELDS:
        doc[field] = row.get(field)
    return doc


def scratch_handle(directory: Path, label: str):
    """A private scratch file beside the bundle: the export holds
    the two disk streams while the tar is written, and the import
    holds the verified members while they upload. ``directory`` is
    the bundle's own parent, so the scratch shares the bundle's
    filesystem and never crosses a tmpfs."""
    try:
        return tempfile.NamedTemporaryFile(
            mode="wb",
            dir=directory,
            prefix=f".msks-{label}-",
            delete=False,
        )
    except OSError as exc:
        raise SystemExit(
            f"msks: cannot write beside {directory}: {exc}"
        ) from None


async def fetched_disk(
    client, path: str, directory: Path, label: str
) -> DiskMember:
    """One disk stream downloaded into a scratch file, hashed over
    the bytes that landed. A stream that dies mid-body removes its
    own scratch and propagates the one-line failure."""
    handle = scratch_handle(directory, label)
    scratch = Path(handle.name)
    sink = HashingSink(handle)
    try:
        total = await download(client, path, sink)
    except BaseException:
        handle.close()
        scratch.unlink(missing_ok=True)
        raise
    handle.close()
    return DiskMember(scratch, sink.digest.hexdigest(), total)


def bundle_member(name: str, size: int) -> tarfile.TarInfo:
    """One member's header: the deterministic spelling — no owner,
    no timestamps — so the same workspace state exports the same
    bytes twice."""
    info = tarfile.TarInfo(name)
    info.size = size
    info.mode = 0o600
    info.mtime = 0
    return info


def write_bundle(
    out: Path, manifest: dict, root: DiskMember, home: DiskMember
) -> None:
    """Write the bundle: the manifest (its digests recorded) first,
    then both disks. The members stream through, so the bundle
    never holds a disk in memory."""
    doc = {
        **manifest,
        "root_sha256": root.sha256,
        "home_sha256": home.sha256,
    }
    payload = json.dumps(doc, indent=2).encode()
    try:
        with tarfile.open(out, "w") as tar:
            info = bundle_member(MANIFEST_MEMBER, len(payload))
            tar.addfile(info, io.BytesIO(payload))
            for name, disk in ((ROOT_MEMBER, root), (HOME_MEMBER, home)):
                with disk.path.open("rb") as handle:
                    info = bundle_member(name, disk.bytes)
                    tar.addfile(info, handle)
    except OSError as exc:
        raise SystemExit(f"msks: cannot write {out}: {exc}") from None


def checked_manifest(doc: object) -> dict:
    """The manifest's shape, or the one-line refusal: JSON, the
    bundle marker this client reads, and both member digests."""
    if not isinstance(doc, dict) or doc.get("bundle") != BUNDLE_VERSION:
        raise SystemExit(
            "msks: the bundle's manifest is not a workspace bundle "
            "manifest this client reads"
        )
    for digest in ("root_sha256", "home_sha256"):
        if not isinstance(doc.get(digest), str):
            raise SystemExit(
                f"msks: the bundle's manifest records no {digest}"
            )
    return doc


def checked_fields(doc: dict) -> None:
    """The manifest's create-time fields: each one the create body
    reads unconditionally is present, or the refusal names the
    field that is not."""
    for field in REQUIRED_FIELDS:
        if field not in doc:
            raise SystemExit(f"msks: the bundle's manifest carries no {field}")


def read_manifest(tar: tarfile.TarFile, member) -> dict:
    """The bundle's manifest, checked end to end."""
    stream = tar.extractfile(member)
    # bundle_members hands out file members alone, and a file
    # member always carries a byte stream.
    assert stream is not None
    raw = stream.read()
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise SystemExit(
            f"msks: the bundle's {MANIFEST_MEMBER} is not JSON: {exc}"
        ) from None
    checked_fields(checked_manifest(doc))
    return doc


def extracted_member(
    tar: tarfile.TarFile, member, digest: str, directory: Path, label: str
) -> Path:
    """One disk member extracted to a scratch file, its digest
    verified over the extracted bytes. A member that disagrees is
    one local line — nothing uploads."""
    handle = scratch_handle(directory, label)
    scratch = Path(handle.name)
    hasher = hashlib.sha256()
    source = tar.extractfile(member)
    # File members always carry a byte stream (see read_manifest).
    assert source is not None
    try:
        while window := source.read(STREAM_WINDOW_B):
            handle.write(window)
            hasher.update(window)
    finally:
        handle.close()
    if hasher.hexdigest() != digest:
        scratch.unlink(missing_ok=True)
        raise SystemExit(
            f"msks: the bundle's {member.name} does not match its "
            "recorded digest"
        )
    return scratch


def bundle_members(tar: tarfile.TarFile) -> dict:
    """The bundle's file members by name."""
    return {
        member.name: member for member in tar.getmembers() if member.isfile()
    }


def refuse_missing(members: dict) -> None:
    """The three members the transfer reads, present or the one
    line that names what is missing."""
    missing = [
        name
        for name in (MANIFEST_MEMBER, ROOT_MEMBER, HOME_MEMBER)
        if name not in members
    ]
    if missing:
        raise SystemExit(
            f"msks: the bundle carries no {', '.join(missing)}; "
            "a workspace bundle holds all three members"
        )


def extracted_bundle(
    tar: tarfile.TarFile, members: dict, manifest: dict, directory: Path
) -> tuple[Path, Path]:
    """Both disk members extracted and verified beside the bundle;
    a failure extracts nothing that outlives it."""
    created: list[Path] = []
    try:
        for member, digest, label in (
            (members[ROOT_MEMBER], manifest["root_sha256"], "root"),
            (members[HOME_MEMBER], manifest["home_sha256"], "home"),
        ):
            created.append(
                extracted_member(tar, member, digest, directory, label)
            )
    except BaseException:
        for scratch in created:
            scratch.unlink(missing_ok=True)
        raise
    return created[0], created[1]


def read_bundle(path: str) -> tuple[dict, Path, Path]:
    """The verified bundle: its manifest and both members,
    extracted to scratch files beside it. A file that is not a
    tar, a bundle missing a member, a manifest the wrong shape,
    or a member whose digest disagrees is one local line."""
    try:
        tar = tarfile.open(path, "r")
    except (tarfile.TarError, OSError) as exc:
        raise SystemExit(
            f"msks: {path} is not a workspace bundle: {exc}"
        ) from None
    try:
        members = bundle_members(tar)
        refuse_missing(members)
        manifest = read_manifest(tar, members[MANIFEST_MEMBER])
        root, home = extracted_bundle(
            tar, members, manifest, Path(path).parent
        )
    finally:
        tar.close()
    return manifest, root, home


async def run_workspace_export(
    url: str, token: str | None, workspace_id: str, out: str, transport
) -> dict:
    """The export's three exchanges and the bundle write.

    The row arrives first (the manifest, and the id the disk
    streams address), then both disks stream into scratch files
    beside the bundle, then the tar lands. The scratch pair is
    swept either way; the outcome document carries the workspace's
    id and label beside the bundle's path and the disks' byte
    counts.
    """
    if out == "-":
        raise SystemExit(
            "msks: workspace export writes a file; pass -o <path>"
        )
    row = await call(
        "GET", f"/api/v1/workspaces/{workspace_id}", transport=transport
    )
    manifest = manifest_document(row)
    target = Path(out)
    if not target.parent.is_dir():
        raise SystemExit(f"msks: cannot write {out}: no such directory")
    disks: list[DiskMember] = []
    try:
        async with api_client(url, token, transport) as client:
            disks.append(
                await fetched_disk(
                    client, root_path(row["id"]), target.parent, "root"
                )
            )
            disks.append(
                await fetched_disk(
                    client, home_path(row["id"]), target.parent, "home"
                )
            )
        write_bundle(target, manifest, *disks)
        return {
            "id": row["id"],
            "name": row.get("name"),
            "file": out,
            "root_bytes": disks[0].bytes,
            "home_bytes": disks[1].bytes,
        }
    finally:
        for disk in disks:
            disk.path.unlink(missing_ok=True)


def boot_reference(manifest: dict) -> dict:
    """The create body's boot half: the catalog image by its
    digest, or the explicit boot pair a digest-less row carries —
    refused outright when the manifest holds neither, because a
    create that ships no boot fields resolves the importing
    daemon's default image and the overlay would rebase onto a
    base the bundle never pinned."""
    if manifest.get("image_hash"):
        return {"image": manifest["image_hash"]}
    return checked_boot_pair(manifest)


def checked_boot_pair(manifest: dict) -> dict:
    """The explicit kernel/rootfs pair with its optional fields,
    or the refusal a manifest without a boot half takes."""
    if manifest.get("kernel") is None or manifest.get("rootfs") is None:
        raise SystemExit(
            "msks: the bundle's manifest carries neither an image "
            "digest nor the kernel and rootfs pair; a workspace "
            "needs one of the two"
        )
    return {
        "kernel": manifest["kernel"],
        "rootfs": manifest["rootfs"],
        **optional_boot_fields(manifest),
    }


def optional_boot_fields(manifest: dict) -> dict:
    """The explicit-artifact half's optional fields: the initrd and
    cmdline the row carried, when it carried them."""
    fields = {}
    if manifest.get("initrd") is not None:
        fields["initrd"] = manifest["initrd"]
    if manifest.get("cmdline") is not None:
        fields["cmdline"] = manifest["cmdline"]
    return fields


def carried_config(manifest: dict) -> dict:
    """The create body's config half: the fields the manifest may
    hold as None, sent only when it holds them."""
    fields = {}
    for field, wire in (
        ("user_data", "user_data"),
        ("login_user", "user"),
        ("ssh_pubkey", "ssh_pubkey"),
        ("mounts", "mounts"),
    ):
        if manifest.get(field) is not None:
            fields[wire] = manifest[field]
    return fields


def create_body_from_manifest(
    manifest: dict, name: str | None, copy_allowlist: bool
) -> dict:
    """The create route's body from the manifest: the create-time
    config the row serialized, the image pinned by its digest, and
    the name the import takes — the bundle's own, or the
    operator's override. The static allowlist rides only under
    ``--copy-allowlist`` (the clone route's rule: the mode copies,
    the list re-earns its place). The timezone stays out: the
    create pins the importing host's, the way every create does.
    """
    body = {
        "name": name if name is not None else manifest.get("name"),
        "cpus": manifest["cpus"],
        "mem_mib": manifest["mem_mib"],
        "root_mib": manifest["root_mib"],
        "home_mib": manifest["home_mib"],
        "egress": manifest["egress"],
        "egress_mode": manifest["egress_mode"],
        "secret_coverage": manifest["secret_coverage"],
        **boot_reference(manifest),
        **carried_config(manifest),
    }
    if copy_allowlist and manifest.get("egress_allowlist"):
        body["egress_allowlist"] = manifest["egress_allowlist"]
    return body


async def created_row(body: dict, transport) -> dict:
    """POST the create body, wrapping the image miss with its
    remedy: an import whose catalog lacks the digest answers the
    daemon's 404 with the command that brings the image in, so the
    retry composes instead of guessing. The match is the shared
    detail prefix (``NO_SUCH_IMAGE_DETAIL`` on a 404), never the
    message's prose."""
    try:
        return await call(
            "POST",
            "/api/v1/workspaces",
            json_body=body,
            transport=transport,
        )
    except ApiExit as exc:
        if image_miss(exc):
            raise SystemExit(
                f"{exc}\n"
                "msks: import the image first (msks image import), "
                "then run the workspace import again"
            ) from None
        raise


def image_miss(exc: ApiExit) -> bool:
    """Whether the create's refusal is the image miss: a 404 whose
    detail begins with the shared prefix."""
    detail = str(exc.api_detail or "")
    return exc.api_status == 404 and detail.startswith(NO_SUCH_IMAGE_DETAIL)


async def uploaded_disk(client, path: str, source: Path) -> dict:
    """One disk member uploaded from its scratch file; the reply
    with the daemon's byte count."""
    with source.open("rb") as handle:
        return await upload(client, path, file_windows(handle))


async def removed_half_import(row: dict, transport) -> None:
    """Best-effort removal of the workspace a failed import
    created: the row is this command's own, and its disks are
    blank or half-migrated — a state an operator could boot by
    mistake. A removal that fails says so on stderr (with the
    ``msks rm`` that finishes it) and never masks the upload's
    own refusal."""
    try:
        await call(
            "DELETE",
            f"/api/v1/workspaces/{row['id']}",
            transport=transport,
        )
    except SystemExit as exc:
        print(
            f"msks: the failed import left workspace {row['id']} "
            f"behind (removal refused: {exc}); remove it with: "
            f"msks rm {row['id']}",
            file=sys.stderr,
        )


async def run_workspace_import(
    url: str,
    token: str | None,
    manifest: dict,
    root: Path,
    home: Path,
    name: str | None,
    copy_allowlist: bool,
    transport,
) -> dict:
    """Create the row through the create route, then stream both
    disks into it. The image check rides the create (its 404 lands
    before any disk uploads), the row's id addresses both streams,
    and an upload that fails takes the created row with it — the
    retry starts clean instead of colliding with the half state.
    The outcome document carries the new workspace's id and label
    beside the disks' byte counts."""
    body = create_body_from_manifest(manifest, name, copy_allowlist)
    row = await created_row(body, transport)
    try:
        async with api_client(url, token, transport) as client:
            root_reply = await uploaded_disk(
                client, root_path(row["id"]), root
            )
            home_reply = await uploaded_disk(
                client, home_path(row["id"]), home
            )
    except BaseException:
        await removed_half_import(row, transport)
        raise
    return {
        "id": row["id"],
        "name": row.get("name"),
        "root_bytes": imported_bytes(root_reply),
        "home_bytes": imported_bytes(home_reply),
    }


def cmd_workspace_export(
    workspace_id: str,
    out: str,
    as_json: bool = False,
    transport=None,
) -> int:
    """``msks workspace export``: write a stopped workspace to a
    bundle file — both disks and its create-time config."""
    doc = asyncio.run(
        run_workspace_export(
            env_url(), env_token(), workspace_id, out, transport
        )
    )
    outcome(
        as_json,
        doc,
        lambda: (
            f"exported {doc['name'] or doc['id']} "
            f"(root {human_bytes(doc['root_bytes'])}, "
            f"home {human_bytes(doc['home_bytes'])}) to {doc['file']}"
        ),
    )
    return 0


def cmd_workspace_import(
    bundle: str,
    name: str | None = None,
    copy_allowlist: bool = False,
    as_json: bool = False,
    transport=None,
) -> int:
    """``msks workspace import``: create a workspace on this
    daemon from a bundle file."""
    manifest, root, home = read_bundle(bundle)
    try:
        doc = asyncio.run(
            run_workspace_import(
                env_url(),
                env_token(),
                manifest,
                root,
                home,
                name,
                copy_allowlist,
                transport,
            )
        )
    finally:
        root.unlink(missing_ok=True)
        home.unlink(missing_ok=True)
    outcome(
        as_json,
        doc,
        lambda: (
            f"imported {bundle} as {doc['name'] or doc['id']} "
            f"(id {doc['id']}, "
            f"root {human_bytes(doc['root_bytes'])}, "
            f"home {human_bytes(doc['home_bytes'])})"
        ),
    )
    return 0
