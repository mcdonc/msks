"""The workspace-transfer CLI (#1333): the bundle the export
writes and the import reads.

The export composes three exchanges (the row, the root stream,
the home stream) into one tar whose manifest pins each member's
sha256; the import verifies the digests, creates the row through
the create route with the image pinned by its digest, and streams
both disks back in. The suite pins the bundle's shape, the create
body the manifest builds (the allowlist rule above all), and the
one-line refusals a bad bundle takes.
"""

import hashlib
import io
import json
import tarfile
from pathlib import Path

import httpx
import pytest
from msks.client import cli
from test_client_cli import client_env, mock

#: The row the export resolves: a catalog-bound workspace with a
#: full create-time config, addressed by its name (the disk
#: streams use its id — the resolution flow the export follows).
ROW = {
    "id": "ws1",
    "name": "seed",
    "kernel": "/k",
    "initrd": None,
    "rootfs": "/r",
    "cmdline": "console=ttyS0",
    "cpus": 4,
    "mem_mib": 8192,
    "root_mib": 20480,
    "home_mib": 20480,
    "egress": True,
    "egress_mode": "static",
    "secret_coverage": "all",
    "egress_allowlist": [".debian.org"],
    "mounts": [{"guest": "/src", "mode": "rw", "host": "/srv/src"}],
    "user_data": "#!/bin/sh\necho seeded",
    "ssh_pubkey": "ssh-ed25519 AAAA msks-client:seed",
    "login_user": "alice",
    "timezone": "Europe/Berlin",
    "image_hash": "a" * 64,
    "status": "stopped",
    "owner_uid": 1000,
    "host": "here",
}

ROOT_BYTES = b"QFI\xfb-root-overlay".ljust(4096, b"r")
HOME_BYTES = b"\x1f\x83-home-volume".ljust(4096, b"h")


def serve_export(req: httpx.Request) -> httpx.Response:
    """The daemon behind an export: the row, then both disks."""
    if req.url.path == "/api/v1/workspaces/seed":
        return httpx.Response(200, json=ROW)
    if req.url.path == "/api/v1/workspaces/ws1/root":
        return httpx.Response(200, content=ROOT_BYTES)
    if req.url.path == "/api/v1/workspaces/ws1/home":
        return httpx.Response(200, content=HOME_BYTES)
    raise AssertionError(f"unexpected request {req.method} {req.url.path}")


def write_bundle(
    path: Path,
    manifest: dict,
    root: bytes = ROOT_BYTES,
    home: bytes = HOME_BYTES,
) -> Path:
    """A bundle built by hand: the manifest given, both disks
    beside it. The digests must already live in the manifest — a
    tampered pair is the point of several tests below."""
    with tarfile.open(path, "w") as tar:
        for name, data in (
            ("manifest.json", json.dumps(manifest).encode()),
            ("root.qcow2", root),
            ("home.ext4", home),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def export_doc() -> dict:
    """The manifest a bundle of ROW's disks carries: the row's
    create-time config plus the two members' digests."""
    from msks.client import volumes as transfer

    doc = {"bundle": transfer.BUNDLE_VERSION}
    for field in transfer.MANIFEST_FIELDS:
        doc[field] = ROW.get(field)
    doc["root_sha256"] = hashlib.sha256(ROOT_BYTES).hexdigest()
    doc["home_sha256"] = hashlib.sha256(HOME_BYTES).hexdigest()
    return doc


def scratched(tmp_path: Path) -> list[Path]:
    """The transfer scratch files left under the bundle's parent —
    the sweep every path must leave empty."""
    return [p for p in tmp_path.iterdir() if p.name.startswith(".msks-")]


def member_bytes(tar: tarfile.TarFile, name: str) -> bytes:
    """One bundle member's bytes: the members the bundle pins
    exist."""
    stream = tar.extractfile(name)
    assert stream is not None  # the bundle carries the member
    return stream.read()


def exported_bundle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A real export product: the mock daemon's workspace written
    to a bundle file the import tests read."""
    client_env(monkeypatch)
    out = tmp_path / "seed.tar"
    rc = cli.main(
        ["workspace", "export", "seed", "-o", str(out)],
        transport=mock(serve_export),
    )
    assert rc == 0
    return out


def test_export_writes_the_bundle(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The bundle: the manifest, the root overlay, and the home
    volume, the manifest pinning the config and each member's
    digest; the scratch pair is swept."""
    out = exported_bundle(monkeypatch, tmp_path)
    with tarfile.open(out) as tar:
        assert tar.getnames() == [
            "manifest.json",
            "root.qcow2",
            "home.ext4",
        ]
        manifest = json.loads(member_bytes(tar, "manifest.json"))
        assert manifest == export_doc()
        assert member_bytes(tar, "root.qcow2") == ROOT_BYTES
        assert member_bytes(tar, "home.ext4") == HOME_BYTES
    assert not scratched(tmp_path)
    assert f"exported seed (root 4K, home 4K) to {out}" in (
        capsys.readouterr().out
    )


def test_export_json_emits_the_document(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    client_env(monkeypatch)
    out = tmp_path / "seed.tar"
    rc = cli.main(
        ["workspace", "export", "seed", "-o", str(out), "--json"],
        transport=mock(serve_export),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {
        "id": "ws1",
        "name": "seed",
        "file": str(out),
        "root_bytes": len(ROOT_BYTES),
        "home_bytes": len(HOME_BYTES),
    }


def test_export_stdout_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bundle is a file: the home export's ``-`` spelling
    answers one line instead."""
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="writes a file"):
        cli.main(
            ["workspace", "export", "seed", "-o", "-"],
            transport=mock(serve_export),
        )


def test_export_into_a_missing_directory_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="no such directory"):
        cli.main(
            [
                "workspace",
                "export",
                "seed",
                "-o",
                "/no/such/dir/seed.tar",
            ],
            transport=mock(serve_export),
        )


def test_export_refusal_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running workspace's refusal propagates as the daemon's
    one line, the stream that never started."""
    client_env(monkeypatch)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/workspaces/seed":
            return httpx.Response(200, json=ROW)
        return httpx.Response(
            409,
            json={
                "detail": (
                    "workspace ws1 is running; stop it before moving "
                    "its root overlay"
                )
            },
        )

    with pytest.raises(
        SystemExit, match="stop it before moving its root overlay"
    ):
        cli.main(
            ["workspace", "export", "seed", "-o", "b.tar"],
            transport=mock(handler),
        )


def test_import_creates_the_workspace_and_uploads_disks(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The import: the create body the manifest builds (the image
    by its digest, the config verbatim, no allowlist by default),
    both disks uploaded to the new row's id, and the outcome
    line."""
    bundle = exported_bundle(monkeypatch, tmp_path)
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen[f"{req.method} {req.url.path}"] = req
        if req.method == "POST" and req.url.path == "/api/v1/workspaces":
            return httpx.Response(201, json={"id": "new7", "name": "seed"})
        return httpx.Response(
            200,
            json={
                "id": "new7",
                "bytes": len(ROOT_BYTES)
                if req.url.path.endswith("/root")
                else len(HOME_BYTES),
            },
        )

    rc = cli.main(
        ["workspace", "import", str(bundle)],
        transport=mock(handler),
    )
    assert rc == 0
    body = json.loads(seen["POST /api/v1/workspaces"].read())
    assert body == {
        "name": "seed",
        "cpus": 4,
        "mem_mib": 8192,
        "root_mib": 20480,
        "home_mib": 20480,
        "egress": True,
        "egress_mode": "static",
        "secret_coverage": "all",
        "image": "a" * 64,
        "user_data": "#!/bin/sh\necho seeded",
        "user": "alice",
        "ssh_pubkey": "ssh-ed25519 AAAA msks-client:seed",
        "mounts": [{"guest": "/src", "mode": "rw", "host": "/srv/src"}],
    }
    assert seen["PUT /api/v1/workspaces/new7/root"].read() == ROOT_BYTES
    assert seen["PUT /api/v1/workspaces/new7/home"].read() == HOME_BYTES
    assert not scratched(tmp_path)
    assert f"imported {bundle} as seed (id new7, root 4K, home 4K)" in (
        capsys.readouterr().out
    )


def test_import_copy_allowlist_carries_the_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``--copy-allowlist`` opts the import into the bundle's
    egress allowlist, the flag the clone route takes."""
    bundle = exported_bundle(monkeypatch, tmp_path)
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            seen["body"] = json.loads(req.read())
            return httpx.Response(201, json={"id": "new7", "name": "seed"})
        return httpx.Response(200, json={"id": "new7", "bytes": 1})

    rc = cli.main(
        ["workspace", "import", str(bundle), "--copy-allowlist"],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"]["egress_allowlist"] == [".debian.org"]


def test_import_name_overrides_the_label(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundle = exported_bundle(monkeypatch, tmp_path)
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            seen["body"] = json.loads(req.read())
            return httpx.Response(201, json={"id": "new7", "name": "fork"})
        return httpx.Response(200, json={"id": "new7", "bytes": 1})

    rc = cli.main(
        ["workspace", "import", str(bundle), "--name", "fork"],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"]["name"] == "fork"


def test_import_explicit_artifacts_carry_the_boot_pair(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A digest-less manifest (explicit boot artifacts, the
    pre-catalog shape) posts the kernel/rootfs/cmdline the row
    carried instead of an image reference."""
    client_env(monkeypatch)
    manifest = export_doc()
    manifest["image_hash"] = None
    bundle = write_bundle(tmp_path / "bare.tar", manifest)
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            seen["body"] = json.loads(req.read())
            return httpx.Response(201, json={"id": "new7", "name": "seed"})
        return httpx.Response(200, json={"id": "new7", "bytes": 1})

    rc = cli.main(
        ["workspace", "import", str(bundle)], transport=mock(handler)
    )
    assert rc == 0
    body = seen["body"]
    assert "image" not in body
    assert body["kernel"] == "/k"
    assert body["rootfs"] == "/r"
    assert body["cmdline"] == "console=ttyS0"


def test_import_refuses_a_member_that_disagrees(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A tampered member fails its digest check before anything
    uploads, and the extracted scratch is swept."""
    client_env(monkeypatch)
    bundle = write_bundle(
        tmp_path / "tampered.tar", export_doc(), root=b"QFI\xfb-forged"
    )
    with pytest.raises(SystemExit, match="does not match its recorded"):
        cli.main(
            ["workspace", "import", str(bundle)],
            transport=mock(lambda req: None),
        )
    assert not scratched(tmp_path)


def test_import_refuses_a_bundle_that_is_not_a_tar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client_env(monkeypatch)
    plain = tmp_path / "plain.txt"
    plain.write_text("not a tar")
    with pytest.raises(SystemExit, match="is not a workspace bundle"):
        cli.main(
            ["workspace", "import", str(plain)],
            transport=mock(lambda req: None),
        )


def test_import_refuses_a_missing_member(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client_env(monkeypatch)
    with tarfile.open(tmp_path / "short.tar", "w") as tar:
        info = tarfile.TarInfo("root.qcow2")
        info.size = len(ROOT_BYTES)
        tar.addfile(info, io.BytesIO(ROOT_BYTES))
    with pytest.raises(
        SystemExit, match="carries no manifest.json, home.ext4"
    ):
        cli.main(
            ["workspace", "import", str(tmp_path / "short.tar")],
            transport=mock(lambda req: None),
        )


def test_import_refuses_a_manifest_of_the_wrong_shape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client_env(monkeypatch)
    ahead = {**export_doc(), "bundle": 2}
    with pytest.raises(SystemExit, match="not a workspace bundle manifest"):
        cli.main(
            [
                "workspace",
                "import",
                str(write_bundle(tmp_path / "v2.tar", ahead)),
            ],
            transport=mock(lambda req: None),
        )
    stripped = {
        key: value for key, value in export_doc().items() if key != "cpus"
    }
    with pytest.raises(SystemExit, match="carries no cpus"):
        cli.main(
            [
                "workspace",
                "import",
                str(write_bundle(tmp_path / "norf.tar", stripped)),
            ],
            transport=mock(lambda req: None),
        )
    digests = {
        key: value
        for key, value in export_doc().items()
        if key != "root_sha256"
    }
    with pytest.raises(SystemExit, match="records no root_sha256"):
        cli.main(
            [
                "workspace",
                "import",
                str(write_bundle(tmp_path / "nod.tar", digests)),
            ],
            transport=mock(lambda req: None),
        )


def test_import_wraps_the_image_miss_with_its_remedy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A catalog without the digest answers the daemon's 404 with
    the command that brings the image in — and no disk
    uploads."""
    bundle = exported_bundle(monkeypatch, tmp_path)

    def handler(req: httpx.Request) -> httpx.Request | httpx.Response:
        if req.method == "POST":
            return httpx.Response(
                404, json={"detail": f"no such image: {'a' * 64}"}
            )
        raise AssertionError("no disk may upload when the create refused")

    with pytest.raises(SystemExit) as caught:
        cli.main(["workspace", "import", str(bundle)], transport=mock(handler))
    assert f"no such image: {'a' * 64}" in str(caught.value)
    assert "msks: import the image first (msks image import)" in str(
        caught.value
    )


def test_import_refuses_a_manifest_that_is_not_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client_env(monkeypatch)
    with tarfile.open(tmp_path / "bad.tar", "w") as tar:
        info = tarfile.TarInfo("manifest.json")
        info.size = 8
        tar.addfile(info, io.BytesIO(b"not json"))
        for name, data in (
            ("root.qcow2", ROOT_BYTES),
            ("home.ext4", HOME_BYTES),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with pytest.raises(SystemExit, match="is not JSON"):
        cli.main(
            ["workspace", "import", str(tmp_path / "bad.tar")],
            transport=mock(lambda req: None),
        )


def test_export_into_a_directory_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The tar's own open failure (the target is a directory) is
    one line, and the scratch pair is swept."""
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="cannot write"):
        cli.main(
            ["workspace", "export", "seed", "-o", str(tmp_path)],
            transport=mock(serve_export),
        )
    assert not scratched(tmp_path)


def test_export_sweeps_the_scratch_when_a_stream_dies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A disk stream that fails mid-export leaves no scratch
    behind (the first disk's file is swept with the failure)."""
    client_env(monkeypatch)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/workspaces/seed":
            return httpx.Response(200, json=ROW)
        if req.url.path == "/api/v1/workspaces/ws1/root":
            return httpx.Response(200, content=ROOT_BYTES)
        return httpx.Response(500, json={"detail": "boom"})

    with pytest.raises(SystemExit, match="boom"):
        cli.main(
            ["workspace", "export", "seed", "-o", str(tmp_path / "b.tar")],
            transport=mock(handler),
        )
    assert not scratched(tmp_path)


def test_export_names_a_scratch_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A scratch the bundle's directory cannot take is one line —
    the temp creation's own refusal."""
    client_env(monkeypatch)
    from msks.client import volumes

    def boom(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(volumes.tempfile, "NamedTemporaryFile", boom)
    with pytest.raises(SystemExit, match="read-only file system"):
        cli.main(
            ["workspace", "export", "seed", "-o", str(tmp_path / "b.tar")],
            transport=mock(serve_export),
        )


def test_import_create_failure_without_the_image_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A create refused for its own reason (a taken name) keeps
    the daemon's line alone: the image remedy is not bolted onto
    refusals it does not answer."""
    bundle = exported_bundle(monkeypatch, tmp_path)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(409, json={"detail": "workspace exists"})
        raise AssertionError("no disk may upload when the create refused")

    with pytest.raises(SystemExit, match="workspace exists") as caught:
        cli.main(["workspace", "import", str(bundle)], transport=mock(handler))
    assert "image import" not in str(caught.value)


def test_import_refuses_a_reply_without_a_byte_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An upload reply that carries no byte count is the one-line
    protocol refusal, never a silent zero."""
    bundle = exported_bundle(monkeypatch, tmp_path)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(201, json={"id": "new7", "name": "seed"})
        return httpx.Response(200, json={"id": "new7"})

    with pytest.raises(SystemExit, match="no byte count"):
        cli.main(["workspace", "import", str(bundle)], transport=mock(handler))


def test_import_bare_boot_manifest_skips_the_fields_it_lacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A digest-less manifest with only the kernel/rootfs pair:
    the initrd the row carried rides, and the cmdline, user,
    user_data, and mounts it lacked stay out of the body."""
    client_env(monkeypatch)
    manifest = export_doc()
    manifest.update(
        {
            "image_hash": None,
            "initrd": "/i",
            "cmdline": None,
            "login_user": None,
            "user_data": None,
            "mounts": None,
        }
    )
    bundle = write_bundle(tmp_path / "bare2.tar", manifest)
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            seen["body"] = json.loads(req.read())
            return httpx.Response(201, json={"id": "new7", "name": "seed"})
        return httpx.Response(200, json={"id": "new7", "bytes": 1})

    rc = cli.main(
        ["workspace", "import", str(bundle)], transport=mock(handler)
    )
    assert rc == 0
    body = seen["body"]
    assert body["initrd"] == "/i"
    for absent in ("cmdline", "user", "user_data", "mounts"):
        assert absent not in body


def test_import_sweeps_the_first_disk_when_the_second_disagrees(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A tampered second member fails after the first extracted:
    the first member's scratch is swept with the refusal."""
    client_env(monkeypatch)
    bundle = write_bundle(
        tmp_path / "tampered-home.tar", export_doc(), home=b"QFI\xfb-forged"
    )
    with pytest.raises(SystemExit, match="does not match its recorded"):
        cli.main(
            ["workspace", "import", str(bundle)],
            transport=mock(lambda req: None),
        )
    assert not scratched(tmp_path)


def test_import_refuses_a_manifest_without_a_boot_half(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A manifest that carries neither a digest nor the explicit
    pair is refused before any create: a create with no boot fields
    would resolve the importing daemon's default image, and the
    overlay would rebase onto a base the bundle never pinned."""
    client_env(monkeypatch)
    for absent in ("fields", "none"):
        manifest = export_doc()
        manifest["image_hash"] = None
        if absent == "fields":
            del manifest["kernel"]
            del manifest["rootfs"]
        else:
            manifest["kernel"] = None
            manifest["rootfs"] = None
        bundle = write_bundle(tmp_path / f"bootless-{absent}.tar", manifest)
        with pytest.raises(
            SystemExit, match="neither an image digest nor the kernel"
        ):
            cli.main(
                ["workspace", "import", str(bundle)],
                transport=mock(lambda req: None),
            )


def test_import_removes_the_row_when_an_upload_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The create lands first, and an upload that fails takes it
    with it: the half-imported row is removed and the retry starts
    clean instead of colliding with its own name."""
    bundle = exported_bundle(monkeypatch, tmp_path)
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen[f"{req.method} {req.url.path}"] = req
        if req.method == "POST":
            return httpx.Response(201, json={"id": "new7", "name": "seed"})
        if req.method == "DELETE":
            return httpx.Response(200, json={"deleted": "new7"})
        if req.url.path.endswith("/root"):
            return httpx.Response(200, json={"id": "new7", "bytes": 1})
        return httpx.Response(500, json={"detail": "disk full"})

    with pytest.raises(SystemExit, match="disk full"):
        cli.main(["workspace", "import", str(bundle)], transport=mock(handler))
    assert "DELETE /api/v1/workspaces/new7" in seen
    # The removal landed: no leftover line, the retry starts clean.
    assert capsys.readouterr().err == ""


def test_import_names_the_leftover_when_the_removal_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A cleanup the daemon refuses stays visible: one stderr line
    with the msks rm that finishes it, beside the upload's own
    refusal."""
    bundle = exported_bundle(monkeypatch, tmp_path)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            return httpx.Response(201, json={"id": "new7", "name": "seed"})
        if req.method == "DELETE":
            return httpx.Response(409, json={"detail": "stop it first"})
        if req.url.path.endswith("/root"):
            return httpx.Response(200, json={"id": "new7", "bytes": 1})
        return httpx.Response(500, json={"detail": "disk full"})

    with pytest.raises(SystemExit, match="disk full"):
        cli.main(["workspace", "import", str(bundle)], transport=mock(handler))
    err = capsys.readouterr().err
    assert "the failed import left workspace new7 behind" in err
    assert "msks rm new7" in err
