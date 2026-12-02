"""Root-overlay export/import through the API (#1333).

The root half of the workspace-transfer pair: GET streams the
overlay file out (the workspace export's root member), PUT
replaces it atomically with its backing reference rebased onto
the base image the row resolves. The suite pins the refusal
contract (a live VM, a foreign host, a non-qcow2 body, a body
whose size disagrees with the row, the floor) beside the rebase
call itself, through a recording qemu-img stand-in.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from msks.app import build_app
from msks.server.api import build_api
from msks.server.api.volumes import home_volume_lock
from msks.settings import NetSettings, ServerSettings, Settings, VmmSettings
from test_api import TOKEN, StubMicrovm, auth
from test_persist import STAT_SIZE

from msks import persist

#: The base image every test workspace binds to: 4 MiB, larger
#: than the row's root size, so the size guards read
#: ``max(root, base)`` at the base's own bytes.
BASE_B = 4 * 1024 * 1024

#: One accepted overlay body: the qcow2 magic ahead of zeros to
#: the exact virtual size the guards ask for.
OVERLAY = b"QFI\xfb".ljust(BASE_B, b"\0")

#: The exported overlay's bytes (the export stream never probes).
PLANTED = b"QFI\xfb-planted-overlay".ljust(8192, b"o")


def write_transfer_qemu_stub(directory: Path, record: Path) -> Path:
    """A recording qemu-img stand-in: ``info`` answers the qcow2
    format when the file carries the magic (raw otherwise) with
    the file's size as the virtual size; ``rebase`` records its
    argv and succeeds."""
    stub = directory / "qemu-img"
    stub.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "qemu-img $*" >> {record}\n'
        'case "$1" in\n'
        "  info)\n"
        "    for img do :; done\n"
        '    magic=$(dd if="$img" bs=4 count=1 2>/dev/null)\n'
        '    case "$magic" in\n'
        "      QFI*) format=qcow2 ;;\n"
        "      *) format=raw ;;\n"
        "    esac\n"
        + STAT_SIZE
        + '    printf \'{"format":"%s","virtual-size":%s}\\n\' '
        '"$format" "$size"\n'
        "    ;;\n"
        "esac\n"
    )
    stub.chmod(0o755)
    return stub


def write_raw_qemu_stub(directory: Path) -> Path:
    """A probe that answers raw for everything: the refusal path a
    corrupt overlay takes when the magic check cannot see the
    damage."""
    stub = directory / "qemu-raw"
    stub.write_text(
        '#!/bin/sh\nprintf \'{"format":"raw","virtual-size":0}\\n\'\n'
    )
    stub.chmod(0o755)
    return stub


@pytest.fixture
async def root_api(tmp_path: Path):
    """The real API surface with the seam stubbed and qemu-img
    recorded, and its parts."""
    record = tmp_path / "qemu-record.txt"
    stub = write_transfer_qemu_stub(tmp_path, record)
    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms", qemu_img=str(stub)),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "root.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    app = build_app(settings)
    seam = StubMicrovm()
    app.state.microvm = seam
    api = build_api(app)
    async with api.router.lifespan_context(api):
        transport = httpx.ASGITransport(app=api)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://test"
        ) as http:
            yield SimpleNamespace(
                http=http,
                transport=transport,
                api=api,
                app=app,
                seam=seam,
                qemu_record=record,
                tmp_path=tmp_path,
            )


async def make_workspace(
    root_api, name: str, rootfs: str | None = None, base_bytes: int = BASE_B
) -> dict:
    """One stopped workspace whose row resolves a planted base
    image and a 1 MiB root size: the create route's 256 MiB floor
    is an API bound, not a row rule, so the row follows the small
    disk the tests plant and the guards read ``max(root, base)``
    at the base's own bytes."""
    if rootfs is None:
        base = root_api.tmp_path / f"{name}-base.raw"
        base.write_bytes(b"\0" * base_bytes)
        rootfs = str(base)
    created = await root_api.http.post(
        "/api/v1/workspaces",
        json={"name": name, "kernel": "/k", "rootfs": rootfs},
        headers=auth(),
    )
    assert created.status_code == 201, created.text
    row = created.json()
    await root_api.app.state.model.set_sizes(row["id"], 1, None)
    return row


def planted_overlay(root_api, workspace_id: str) -> Path:
    """The workspace's root overlay, planted (the seam stub creates
    no files)."""
    state_dir = root_api.app.state.settings.vmm.state_dir
    overlay = persist.overlay_path(state_dir, workspace_id)
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_bytes(PLANTED)
    return overlay


async def test_export_unknown_workspace_is_404(root_api) -> None:
    response = await root_api.http.get(
        "/api/v1/workspaces/ghost/root", headers=auth()
    )
    assert response.status_code == 404
    assert "no such workspace" in response.json()["detail"]


async def test_export_streams_the_overlay_bytes(root_api) -> None:
    """The export: the overlay file's bytes verbatim, a content
    length that matches, and the download filename the id
    owns."""
    row = await make_workspace(root_api, "ws-x")
    planted_overlay(root_api, row["id"])
    response = await root_api.http.get(
        "/api/v1/workspaces/ws-x/root", headers=auth()
    )
    assert response.status_code == 200, response.text
    assert response.content == PLANTED
    assert response.headers["content-length"] == str(len(PLANTED))
    assert (
        response.headers["content-disposition"]
        == f'attachment; filename="{row["id"]}.qcow2"'
    )


async def test_export_missing_overlay_file_is_404(root_api) -> None:
    row = await make_workspace(root_api, "ws-miss")
    response = await root_api.http.get(
        "/api/v1/workspaces/ws-miss/root", headers=auth()
    )
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert f"root overlay file for workspace {row['id']}" in detail
    assert "a start would rebuild it blank" in detail


async def test_moves_refused_while_the_vm_is_attached(root_api) -> None:
    """Workspaces whose VM may be live keep their overlay: an
    export under a writing guest is a torn image, an import under
    a mounted device is lost work."""
    row = await make_workspace(root_api, "ws-live")
    planted_overlay(root_api, row["id"])
    model = root_api.app.state.model
    for status in ("starting", "stopping", "running", "paused", "unknown"):
        await model.set_status(row["id"], status)
        for method in ("GET", "PUT"):
            response = await root_api.http.request(
                method,
                "/api/v1/workspaces/ws-live/root",
                content=OVERLAY if method == "PUT" else None,
                headers=auth(),
            )
            assert response.status_code == 409, (status, method)
            detail = response.json()["detail"]
            assert f"workspace {row['id']} is {status}" in detail
            assert "stop it before moving its root overlay" in detail


async def test_moves_on_foreign_host_are_409(root_api) -> None:
    row = await make_workspace(root_api, "ws-far")
    planted_overlay(root_api, row["id"])
    root_api.app.state.settings.vmm.host_name = "elsewhere"
    for method in ("GET", "PUT"):
        response = await root_api.http.request(
            method,
            "/api/v1/workspaces/ws-far/root",
            content=OVERLAY if method == "PUT" else None,
            headers=auth(),
        )
        assert response.status_code == 409
        assert "lives on host" in response.json()["detail"]


async def test_import_replaces_the_overlay_and_rebases(root_api) -> None:
    """The import: the uploaded qcow2 lands atomically, its
    backing reference rebased onto the row's base image — the
    unsafe rebase the digest pinning makes sound — and the
    scratch is swept."""
    row = await make_workspace(root_api, "ws-imp")
    planted_overlay(root_api, row["id"])
    response = await root_api.http.put(
        "/api/v1/workspaces/ws-imp/root", content=OVERLAY, headers=auth()
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"id": row["id"], "bytes": len(OVERLAY)}
    state_dir = root_api.app.state.settings.vmm.state_dir
    assert persist.overlay_path(state_dir, row["id"]).read_bytes() == OVERLAY
    assert not list((state_dir / "vms").glob("*/*.tmp"))
    # The rebase: unsafe mode, the qcow2 overlay format, the
    # base's raw format, and the row's own base path.
    rebases = [
        line
        for line in root_api.qemu_record.read_text().splitlines()
        if line.startswith("qemu-img rebase")
    ]
    assert len(rebases) == 1
    argv = rebases[0].split()
    assert argv[1:5] == ["rebase", "-u", "-f", "qcow2"]
    assert argv[5:7] == ["-F", "raw"]
    assert argv[7] == "-b"
    assert argv[8] == row["rootfs"]
    assert argv[9].endswith(".tmp")


async def test_import_refuses_non_qcow2_and_empty(root_api) -> None:
    row = await make_workspace(root_api, "ws-bad")
    overlay = planted_overlay(root_api, row["id"])
    garbage = await root_api.http.put(
        "/api/v1/workspaces/ws-bad/root",
        content=b"garbage" * 1000,
        headers=auth(),
    )
    assert garbage.status_code == 400
    assert "not a qcow2 overlay" in garbage.json()["detail"]
    empty = await root_api.http.put(
        "/api/v1/workspaces/ws-bad/root", content=b"", headers=auth()
    )
    assert empty.status_code == 400
    assert "body is empty" in empty.json()["detail"]
    # Both refusals left the existing overlay in place.
    assert overlay.read_bytes() == PLANTED


async def test_import_refuses_a_body_the_probe_rejects(
    root_api,
) -> None:
    """A body whose magic passes but whose probe answers raw: the
    corrupt-overlay refusal, named with what qemu-img said."""
    row = await make_workspace(root_api, "ws-probe")
    planted_overlay(root_api, row["id"])
    root_api.app.state.settings.vmm.qemu_img = str(
        write_raw_qemu_stub(root_api.tmp_path)
    )
    response = await root_api.http.put(
        "/api/v1/workspaces/ws-probe/root", content=OVERLAY, headers=auth()
    )
    assert response.status_code == 400
    assert "qemu-img reports raw" in response.json()["detail"]


async def test_import_refuses_sizes_that_disagree(root_api) -> None:
    """The two size guards: an overlay smaller than its base
    would truncate the base filesystem; one that matches neither
    the row's root size nor the base means a hand-edited
    bundle."""
    row = await make_workspace(root_api, "ws-size")
    planted_overlay(root_api, row["id"])
    smaller = await root_api.http.put(
        "/api/v1/workspaces/ws-size/root",
        content=b"QFI\xfb".ljust(BASE_B - 1024 * 1024, b"\0"),
        headers=auth(),
    )
    assert smaller.status_code == 400
    assert "smaller than its base image" in smaller.json()["detail"]
    larger = await root_api.http.put(
        "/api/v1/workspaces/ws-size/root",
        content=b"QFI\xfb".ljust(BASE_B + 1024 * 1024, b"\0"),
        headers=auth(),
    )
    assert larger.status_code == 400
    assert (
        "root is 1 MiB over a 4194304-byte base" in (larger.json()["detail"])
    )
    assert persist.overlay_path(
        root_api.app.state.settings.vmm.state_dir, row["id"]
    ).read_bytes() == (PLANTED)


async def test_import_names_a_missing_base(root_api) -> None:
    """A row whose base image is gone: the named 503 with the
    remediation, never an install over a dangling backing
    reference."""
    row = await make_workspace(root_api, "ws-baseless", rootfs="/no/base")
    planted_overlay(root_api, row["id"])
    response = await root_api.http.put(
        "/api/v1/workspaces/ws-baseless/root", content=OVERLAY, headers=auth()
    )
    assert response.status_code == 503
    assert "base image the root overlay binds to" in response.json()["detail"]
    assert "import the image and retry" in response.json()["detail"]


async def test_import_disk_failure_is_503(root_api, monkeypatch) -> None:
    """An install-side failure answers 503 with the named cause;
    the workspace keeps its row and its overlay."""
    import msks.server.api.volumes as volumes
    from msks.microvm.errors import MicrovmError

    async def boom(scratch, vmm, base, root_mib):
        raise MicrovmError("could not install the overlay: no space")

    monkeypatch.setattr(volumes, "rebased_overlay", boom)
    row = await make_workspace(root_api, "ws-full")
    planted_overlay(root_api, row["id"])
    response = await root_api.http.put(
        "/api/v1/workspaces/ws-full/root", content=OVERLAY, headers=auth()
    )
    assert response.status_code == 503
    assert "no space" in response.json()["detail"]


async def test_import_answers_the_floor(root_api, monkeypatch) -> None:
    """A state disk under the floor refuses before the body
    starts."""
    from msks import storage

    row = await make_workspace(root_api, "ws-floor")
    planted_overlay(root_api, row["id"])
    tight = {"free": 100 << 20, "total": 1 << 40, "used": 0}
    monkeypatch.setattr(storage, "state_usage", lambda d: tight)
    response = await root_api.http.put(
        "/api/v1/workspaces/ws-floor/root", content=OVERLAY, headers=auth()
    )
    assert response.status_code == 507
    assert "floor" in response.json()["detail"]


async def test_moves_publish_events(root_api) -> None:
    hub = root_api.api.state.hub
    queue = hub.subscribe()
    try:
        row = await make_workspace(root_api, "ws-ev")
        planted_overlay(root_api, row["id"])
        await root_api.http.get(
            "/api/v1/workspaces/ws-ev/root", headers=auth()
        )
        await root_api.http.put(
            "/api/v1/workspaces/ws-ev/root", content=OVERLAY, headers=auth()
        )
        events = [json.loads(queue.get_nowait()) for _ in range(3)]
    finally:
        hub.unsubscribe(queue)
    # The create announces its row first (#1019); the overlay
    # moves follow, each with its byte count.
    assert events[0]["event"] == "workspace.created"
    assert events[1] == {
        "event": "root.exported",
        "data": {"id": row["id"], "bytes": len(PLANTED)},
    }
    assert events[2] == {
        "event": "root.imported",
        "data": {"id": row["id"], "bytes": len(OVERLAY)},
    }


async def raw_put(api, path: str, messages: list[dict]) -> list[dict]:
    """Call the app over raw ASGI with a scripted receive sequence;
    the messages it sent. An emptied script answers
    ``http.disconnect`` — a client that vanished mid-upload."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "PUT",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"authorization", f"Bearer {TOKEN}".encode())],
        "server": ("test", 443),
        "client": ("127.0.0.1", 1234),
        "root_path": "",
    }
    sent: list[dict] = []
    messages = list(messages)

    async def receive() -> dict:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    await api(scope, receive, send)
    return sent


async def test_upload_cut_off_mid_body_keeps_the_overlay(root_api) -> None:
    """A client that dies mid-upload answers 400, not a traceback:
    the partial scratch is swept and the old overlay survives."""
    row = await make_workspace(root_api, "ws-cut")
    overlay = planted_overlay(root_api, row["id"])
    sent = await raw_put(
        root_api.api,
        "/api/v1/workspaces/ws-cut/root",
        [{"type": "http.request", "body": OVERLAY[:4096], "more_body": True}],
    )
    assert sent[0]["status"] == 400
    assert "ended before its body completed" in sent[1]["body"].decode()
    assert overlay.read_bytes() == PLANTED
    state_dir = root_api.app.state.settings.vmm.state_dir
    assert not list((state_dir / "vms").glob("*/*.tmp"))


async def test_import_rechecks_the_row_under_the_lock(root_api) -> None:
    """The import's re-read: a row that vanished while the upload
    waited on the lock answers 404 without touching the disks."""
    row = await make_workspace(root_api, "ws-iv")
    planted_overlay(root_api, row["id"])
    model = root_api.app.state.model
    lock = await home_volume_lock(root_api.app, row["id"])
    async with lock:
        task = asyncio.create_task(
            root_api.http.put(
                "/api/v1/workspaces/ws-iv/root",
                content=OVERLAY,
                headers=auth(),
            )
        )
        await asyncio.sleep(0.1)
        await model.delete_workspace(row["id"])
    assert (await task).status_code == 404


async def test_import_refuses_a_body_too_short_for_the_magic(
    root_api,
) -> None:
    """A body shorter than the magic itself: the short-body
    backstop reads the scratch and refuses."""
    row = await make_workspace(root_api, "ws-short")
    planted_overlay(root_api, row["id"])
    response = await root_api.http.put(
        "/api/v1/workspaces/ws-short/root", content=b"QF", headers=auth()
    )
    assert response.status_code == 400
    assert "not a qcow2 overlay" in response.json()["detail"]


async def test_export_rechecks_the_row_under_the_lock(root_api) -> None:
    """The export's re-read under the lock: a workspace that booted
    while the export waited answers the root route's own action
    wording, never the home volume's."""
    row = await make_workspace(root_api, "ws-rx")
    planted_overlay(root_api, row["id"])
    model = root_api.app.state.model
    lock = await home_volume_lock(root_api.app, row["id"])
    async with lock:
        task = asyncio.create_task(
            root_api.http.get("/api/v1/workspaces/ws-rx/root", headers=auth())
        )
        await asyncio.sleep(0.1)
        await model.set_status(row["id"], "running")
    response = await task
    assert response.status_code == 409
    assert (
        "stop it before moving its root overlay" in (response.json()["detail"])
    )


async def test_import_accepts_a_root_larger_than_the_base(
    root_api,
) -> None:
    """The row-dominant clamp: a root size over the base sizes the
    accepted body (the create route's own ``max`` arithmetic, the
    half the base-dominant tests never reach)."""
    row = await make_workspace(root_api, "ws-big")
    await root_api.app.state.model.set_sizes(row["id"], 8, None)
    planted_overlay(root_api, row["id"])
    body = b"QFI\xfb".ljust(8 * 1024 * 1024, b"\0")
    response = await root_api.http.put(
        "/api/v1/workspaces/ws-big/root", content=body, headers=auth()
    )
    assert response.status_code == 200, response.text
    state_dir = root_api.app.state.settings.vmm.state_dir
    assert persist.overlay_path(state_dir, row["id"]).read_bytes() == body


async def test_import_accepts_a_base_that_is_not_mib_aligned(
    root_api,
) -> None:
    """A base image whose size carries a tail past the MiB: the
    accepted body is the base's own bytes, the ``max`` the create
    route clamps to."""
    row = await make_workspace(root_api, "ws-odd", base_bytes=BASE_B + 512)
    planted_overlay(root_api, row["id"])
    body = b"QFI\xfb".ljust(BASE_B + 512, b"\0")
    response = await root_api.http.put(
        "/api/v1/workspaces/ws-odd/root", content=body, headers=auth()
    )
    assert response.status_code == 200, response.text
