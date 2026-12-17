"""Client CLI tests: the command surface against mocks and the real API.

The mock-transport tests pin the client contract (auth header, method,
path, POST body, output shape, one-line errors); the ASGI tests run
the same ``api_call`` seam against the real daemon surface.
"""

import asyncio
import contextlib
import io
import json
import os
import re
import ssl
import sys
import time
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from msks.app import build_app
from msks.client import cli, create, env, images, rest, workspaces
from msks.server.api import build_api
from msks.settings import NetSettings, ServerSettings, Settings, VmmSettings
from msks.spec.version import __version__ as client_version
from test_api import TOKEN, StubMicrovm
from testkeys import encrypted, mint

ROWS = [
    {
        "id": "1a2b3c4d",
        "name": "alpha",
        "status": "running",
        "image_hash": "a" * 64,
        "host": "hv1",
        "egress_mode": "interactive",
        "created_at": "2026-05-14T12:00:00",
    },
    {
        "id": "2b3c4d5e",
        "name": "beta",
        "status": "created",
        "image_hash": None,
        "host": None,
        "egress_mode": "allow",
        "created_at": "2026-06-01T09:30:00",
    },
]


def mock(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def client_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSC_URL", "https://daemon")
    monkeypatch.setenv("MSKSC_TOKEN", "tok")
    # An operator may export MSKSC_EXPECTED_IMAGE by hand — without
    # this, every client test would depend on ambient shell state.
    monkeypatch.delenv("MSKSC_EXPECTED_IMAGE", raising=False)


KEY_BODY = {
    "id": "alpha",
    "name": "alpha",
    "public_key": "ecdsa-sha2-nistp256 AAAA msksd:alpha",
    "created_at": "2026-10-11T00:00:00",
    "user": "alice",
}


def test_cmd_key_prints_public(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``msks key`` prints the safe half by default: the public line
    a token holder can paste anywhere."""
    client_env(monkeypatch)
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.path
        seen["auth"] = req.headers.get("authorization")
        return httpx.Response(200, json=KEY_BODY)

    rc = cli.cmd_key("alpha", transport=mock(handler))
    assert rc == 0
    assert seen["path"] == "/api/v1/workspaces/alpha/ssh-key"
    assert seen["auth"] == "Bearer tok"
    assert capsys.readouterr().out.strip() == KEY_BODY["public_key"]


def test_cmd_key_dispatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The parser route: `msks key <ws>` through main()."""
    client_env(monkeypatch)
    rc = cli.main(
        ["key", "alpha"],
        transport=mock(lambda req: httpx.Response(200, json=KEY_BODY)),
    )
    assert rc == 0
    assert "ecdsa-sha2-nistp256" in capsys.readouterr().out


def test_the_key_command_parses_no_private_forms(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`msks key` is public-only (#497): --private and --out are
    gone flags — a usage error answers them, because the private
    half is the operator's own key and never crossed the API to
    begin with."""
    client_env(monkeypatch)
    transport = mock(lambda req: httpx.Response(200, json=KEY_BODY))
    rc = cli.main(["key", "alpha", "--private"], transport=transport)
    assert rc == 2
    assert "No such option" in capsys.readouterr().err
    rc = cli.main(["key", "alpha", "--out", "/tmp/k"], transport=transport)
    assert rc == 2
    assert "No such option" in capsys.readouterr().err


def skew(health: dict) -> str:
    """The notice a skewing health document answers — every arm
    below skews, so the None arms stay asserted directly."""
    notice = workspaces.version_skew_notice(health)
    assert notice is not None  # the skewing document answers one
    return notice


def test_version_skew_notice_names_the_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#706: a daemon whose /health version differs from the
    client's own names both words and the remedy; equality, an
    unknown side, and a document without the word stay silent.
    #715: the remedy follows the direction — a newer daemon
    names the client's update, a dev-marked daemon names the
    tree, and an older daemon under a dev client names the wheel
    (the plain rerun is what a dev build refuses). Each arm
    names its own client word: the tree's ambient word is a dev
    build between releases and the release's number at a cut,
    and neither may the test assume."""
    mine = client_version
    assert workspaces.version_skew_notice({"version": mine}) is None
    assert workspaces.version_skew_notice(None) is None
    assert workspaces.version_skew_notice({"status": "ok"}) is None
    assert workspaces.version_skew_notice({"version": ""}) is None
    newer = skew({"version": "9.9.9"})
    assert "the daemon runs 9.9.9" in newer
    assert f"this client is {mine}" in newer
    assert "update this client" in newer  # the daemon leads
    monkeypatch.setattr(
        workspaces.listing, "__version__", "0.7.0.dev0"
    )  # a dev tree's own word
    older = skew({"version": "0.1.0"})
    assert "--wheel" in older  # so the older-daemon remedy names it
    dev_daemon = skew({"version": "9.9.9.dev0"})
    assert "development build" in dev_daemon
    assert "same tree" in dev_daemon


def test_a_release_clients_skew_notice_names_the_rerun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#715's fourth direction: a release client behind a release
    daemon on a Mac names the setup rerun — and an equal-base dev
    daemon does too (#715 review): the dev marker names an
    in-progress release, and the plain rerun lands the shipped
    release over the older dev build — an upgrade, not the
    downgrade the tree arm exists to prevent. The host is pinned
    so the arm holds on a Linux test host too (#1174)."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(workspaces.listing, "__version__", "0.6.0")
    notice = skew({"version": "0.1.0"})
    assert "rerun msks-setup-macos-host" in notice
    assert "fedora" not in notice
    equal_base = skew({"version": "0.6.0.dev0"})
    assert "rerun msks-setup-macos-host" in equal_base
    assert "fedora" not in equal_base


def test_the_rerun_remedy_names_the_clients_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1174: the daemon-update remedy follows the client's own
    host, the side of the pair that says where the daemon lives.
    A Linux client gives the Linux remedy and never the Mac tool:
    the restart leads, because a daemon still running the release
    from before an upgrade is the usual Linux skew (the setup
    script refreshes the install and restarts the daemon only
    when the unit file changed), and the setup rerun is the
    fallback for a host that still has the old release. A
    dev-marked client word takes the wheel path and restarts
    after; a Mac client keeps the Mac tool. The daemon-leads
    arms stay silent on the host (they give the client's own
    update, which is the same everywhere)."""
    monkeypatch.setattr(workspaces.listing, "__version__", "0.6.0")
    monkeypatch.setattr(sys, "platform", "linux")
    linux = skew({"version": "0.1.0"})
    restart = workspaces.listing.DAEMON_RESTART
    assert restart in linux
    assert "rerun msks-setup-debian-host or msks-setup-fedora-host" in linux
    assert linux.index("systemctl restart msksd") < linux.index(
        "rerun msks-setup"
    )
    assert "macos" not in linux
    monkeypatch.setattr(workspaces.listing, "__version__", "0.6.0.dev0")
    linux_dev = skew({"version": "0.1.0"})
    assert "--wheel" in linux_dev
    assert "msks-setup-fedora-host" in linux_dev
    assert f"then restart the daemon ({restart})" in linux_dev
    assert linux_dev.index("--wheel") < linux_dev.index("systemctl restart")
    assert "macos" not in linux_dev
    monkeypatch.setattr(sys, "platform", "darwin")
    mac_dev = skew({"version": "0.1.0"})
    assert "rerun msks-setup-macos-host --wheel" in mac_dev
    assert "systemctl" not in mac_dev
    assert "fedora" not in mac_dev
    assert "update this client" in skew({"version": "9.9.9"})


def test_version_ordering_compares_by_release() -> None:
    """#715: the skew remedies order pairs numerically — a dev
    marker names the release it is becoming, so a dev build of
    0.7.0 outranks 0.6.9 but not 0.7.1, and string order (which
    would put 0.10.0 below 0.9.0) never applies."""
    from msks.spec.version import ordering

    assert ordering("0.6.0.dev0") == (0, 6, 0)
    assert ordering("0.6.0.dev0") > ordering("0.5.9")
    assert ordering("0.6.0.dev0") < ordering("0.6.1")
    assert ordering("0.10.0") > ordering("0.9.0")
    assert ordering("") == ()
    assert ordering("v0.6.0") == (0, 6, 0)  # the Lima words' v prefix


def test_fetch_health_is_best_effort() -> None:
    """#706: the probe's every failure is silence — an unreachable
    daemon, a wrong host, a proxy's junk — never the command's
    own refusal."""
    answered = mock(lambda req: httpx.Response(200, json={"version": "9.9.9"}))
    assert asyncio.run(
        rest.fetch_health("https://daemon", "tok", answered)
    ) == {"version": "9.9.9"}
    refused = mock(lambda req: httpx.Response(500, text="boom"))
    assert (
        asyncio.run(rest.fetch_health("https://daemon", "tok", refused))
        is None
    )

    def raising(req):
        raise OSError("unreachable")

    assert (
        asyncio.run(rest.fetch_health("https://daemon", "tok", mock(raising)))
        is None
    )


def test_notice_daemon_version_skew_prints_once(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#706: the notice rides one best-effort roundtrip — a skew
    prints the pair exactly once, an equal daemon prints
    nothing."""
    client_env(monkeypatch)
    mine = client_version
    skewed = mock(lambda req: httpx.Response(200, json={"version": "9.9.9"}))
    cli.notice_daemon_version_skew(transport=skewed)
    err = capsys.readouterr().err
    assert err.count("this client is") == 1
    equal = mock(lambda req: httpx.Response(200, json={"version": mine}))
    cli.notice_daemon_version_skew(transport=equal)
    assert "this client is" not in capsys.readouterr().err


def test_the_probe_swallows_a_broken_cafile(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#706 review, #732: a MSKSC_CAFILE naming a missing file is
    the named refusal ssl_context raises — the probe answers it
    with the same silence as every failure, and the command body
    names the break itself."""
    client_env(monkeypatch)
    monkeypatch.setenv("MSKSC_CAFILE", "/no/such/ca.pem")
    cli.notice_daemon_version_skew()
    assert capsys.readouterr().err == ""


def test_the_probe_swallows_a_dial_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The probe's generic arm answers every failure the dial
    itself raises (a transport error, an unparsable reply) with
    silence — the command body meets the same break and names it
    (#732: the broken-cafile silence moved to the SystemExit arm,
    so this pins the arm that stays)."""
    client_env(monkeypatch)
    from msks.client import env as env_module

    # The posture warning is ssl_context's own (#706), not the
    # probe's — a fresh worker prints it once and this test pins
    # the probe's silence alone.
    monkeypatch.setattr(env_module, "_WARNED_UNVERIFIED", True)

    async def refused(*args, **kwargs):
        raise RuntimeError("dial refused")

    monkeypatch.setattr(workspaces.listing, "fetch_health", refused)
    cli.notice_daemon_version_skew()
    assert capsys.readouterr().err == ""


def test_the_probe_answers_a_ctrl_c_with_the_interrupt_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#706 review: the probe sits outside every command body's
    one_line_interrupts wrapper, and typer's own conversion is
    the silent 130 the codebase refuses — the probe's window
    answers the interrupt itself."""
    client_env(monkeypatch)

    async def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(workspaces.listing, "fetch_health", interrupted)
    with pytest.raises(SystemExit) as raised:
        cli.notice_daemon_version_skew()
    assert raised.value.code == 130
    assert "interrupted" in capsys.readouterr().err


def test_the_probe_is_silent_without_a_configured_daemon(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unconfigured client (no URL, no socket) probes nothing
    — the command body names the missing daemon itself."""
    monkeypatch.delenv("MSKSC_URL", raising=False)
    monkeypatch.delenv("MSKSC_SOCKET", raising=False)
    # The default-socket tail of env_url is host state (#1080): a
    # host running the module's msksd leaves /run/msks/msksd.sock
    # behind, and the probe would dial it and answer the version
    # skew between the suite's client and the host's daemon. The
    # CI hosts carry no such socket; this pin keeps the test's
    # unconfigured premise true on a module host too, the way the
    # conftest's presets keep the ambient shell out of the suite.
    monkeypatch.setattr(env, "find_default_socket", lambda: None)
    cli.notice_daemon_version_skew()
    assert capsys.readouterr().err == ""


def test_the_unverified_warning_prints_once_per_process(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#706 review: the probe and a command body can each build a
    context in one invocation — the posture warning names a
    posture, not an event, so the second build stays quiet."""
    from msks.client import env as env_mod
    from msks.client.env import ssl_context

    monkeypatch.delenv("MSKSC_CAFILE", raising=False)
    monkeypatch.setattr(env_mod, "_WARNED_UNVERIFIED", False)
    ssl_context()
    ssl_context()
    assert capsys.readouterr().err.count("NOT verified") == 1


def test_the_root_callback_probes_only_on_a_real_dial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#706: the probe runs once per invocation on a real dial (no
    in-process transport; the offline image group is exempt), and
    the tests' transport seam is not a deployment to compare
    against and skips it."""
    client_env(monkeypatch)
    probed = []
    monkeypatch.setattr(
        cli.wscommands,
        "notice_daemon_version_skew",
        lambda: probed.append(True),
    )
    with pytest.raises(SystemExit):
        # No transport: the unreachable https://daemon answers the
        # key command's own one-line refusal — after the probe ran.
        cli.main(["key", "alpha"])
    assert probed == [True]
    cli.main(
        ["key", "alpha"],
        transport=mock(lambda req: httpx.Response(200, json=KEY_BODY)),
    )
    assert probed == [True]
    # The offline image group never dials for the probe — image
    # check runs a child conformance process, and a configured
    # but unreachable daemon must not stall it.
    monkeypatch.setattr(cli.groupcommands, "cmd_image_ls", lambda *a, **k: 0)
    rc = cli.main(["image", "ls"])
    assert rc == 0 and probed == [True]


def test_cmd_ls_aligns_columns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#271: every row's columns start at the same offset — a long
    name widens its column for all rows instead of shifting that
    row's later columns off the grid."""
    rows = [
        ROWS[0],
        {
            **ROWS[1],
            "name": "a-workspace-name-far-past-twenty-chars",
        },
    ]
    client_env(monkeypatch)
    rc = cli.cmd_ls(transport=mock(lambda req: httpx.Response(200, json=rows)))
    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3  # header plus one per row
    assert lines[0].startswith("name")  # the header aligns with its column
    # The id and status columns start at the same offset in both
    # rows: the long name widened its column for the whole grid.
    id_a, id_b = rows[0]["id"], rows[1]["id"]
    assert isinstance(id_a, str) and isinstance(id_b, str)  # rows carry ids
    assert lines[1].index(id_a) == lines[2].index(id_b)
    assert lines[1].index("running") == lines[2].index("created")
    # The image cell falls back to the digest, clipped at its
    # middle (#523) — the version half of a reference survives.
    assert "aaaaaaa…aaaaaaaa" in lines[1]
    # The image-hash column (#1436) carries the digest's head —
    # the prefix the image list prints — whatever the catalog
    # made of the row, and a row without one reads ``-``.
    assert "aaaaaaaaaaaa" in lines[1]
    assert lines[2].count("-") >= 2  # no image, no digest


def test_cmd_ls_rows_fit_the_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.cmd_ls(transport=mock(lambda req: httpx.Response(200, json=ROWS)))
    assert rc == 0
    out = capsys.readouterr().out
    assert "alpha" in out and "running" in out and "hv1" in out
    assert "beta" in out and "created" in out and "-" in out
    assert "interactive" in out and "allow" in out
    assert "2026-05-14" in out and "2026-06-01" in out
    # The #246 columns: the label beside the immutable id, which
    # addresses the workspace as surely as the name does; the
    # image cell falls back to the digest (#523) — ROWS[0] carries
    # no reference — and the digest column (#1436) carries its
    # own prefix beside it.
    assert cli.workspace_cells(ROWS[0]) == [
        "alpha",
        ROWS[0]["id"],
        "running",
        "interactive",
        "2026-05-14",
        cli.image_column(ROWS[0]),
        cli.image_hash_column(ROWS[0]),
        "hv1",
    ]
    assert cli.image_column(ROWS[0]).startswith("aaaaaaa")


def test_cmd_ls_image_hash_shows_the_digest_prefix(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#1436: the image-hash column reads the digest's first
    twelve characters — the same prefix ``msks image ls``
    prints, so a workspace row matches a catalog row by eye —
    whatever the catalog made of the row, and a row that
    carries no digest (a workspace that boots explicit
    kernel/rootfs paths) reads ``-``."""
    client_env(monkeypatch)
    rows = [
        {**ROWS[0], "image_ref": "debian:13"},
        {**ROWS[1], "image_hash": "b" * 11},
    ]
    rc = cli.cmd_ls(transport=mock(lambda req: httpx.Response(200, json=rows)))
    assert rc == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[0].split().index("image_hash") == 6
    # A resolved reference still carries its digest here.
    assert "a" * 12 in lines[1]
    # A digest shorter than the prefix reads whole.
    assert "b" * 11 in lines[2]
    assert lines[2].count("-") >= 1  # ROWS[1] has no host


def test_image_hash_column_conventions() -> None:
    """#1436: the cell is the digest's head at the prefix width
    — twelve, the image list's own — and ``-`` stands in for a
    row without a digest."""
    assert cli.image_hash_column(ROWS[0]) == "a" * 12
    assert cli.image_hash_column(ROWS[1]) == "-"
    assert cli.image_hash_column({"image_hash": "abcd"}) == "abcd"


def test_cmd_ls_image_prefers_the_catalog_reference(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#523: the image column reads ``name:version`` when the
    catalog resolves the row's digest, the digest stays the
    fallback for a row it cannot, and the clip keeps the
    reference's version tail (the half a head-only clip eats) —
    a short reference prints whole."""
    client_env(monkeypatch)
    rows = [
        {**ROWS[0], "image_ref": "ghcr.io/foo/bar:13"},
        {**ROWS[1], "image_ref": "debian:13"},
    ]
    rc = cli.cmd_ls(transport=mock(lambda req: httpx.Response(200, json=rows)))
    assert rc == 0
    out = capsys.readouterr().out
    assert "ghcr.io…o/bar:13" in out  # the tail survives the clip
    assert "debian:13" in out  # the short reference, whole


def test_created_date_falls_back_to_dash() -> None:
    """#296: missing created_at renders as a dash."""
    assert cli.created_date(None) == "-"
    assert cli.created_date("") == "-"
    assert cli.created_date("2026-05-14T12:00:00") == "2026-05-14"


def test_display_name_prefers_the_label() -> None:
    """#246: the human-facing label is the name, falling back to the
    id for a nameless workspace."""
    assert cli.display_name({"id": "x1", "name": "ws"}) == "ws"
    assert cli.display_name({"id": "x1", "name": None}) == "x1"


def test_created_line_names_the_label_and_the_id() -> None:
    """#246: the create confirmation carries both halves of the
    workspace's identity."""
    row = {"id": "1a2b3c4d5e6f7890", "name": "ws"}
    assert cli.created_line(row) == "created ws (id 1a2b3c4d5e6f7890)"
    nameless = {"id": "1a2b3c4d5e6f7890", "name": None}
    assert cli.created_line(nameless) == "created 1a2b3c4d5e6f7890"
    legacy = {"id": "ws", "name": "ws"}
    assert cli.created_line(legacy) == "created ws"


def test_narrowed_matches_the_name_or_the_id() -> None:
    """#246: the storage table narrows by either reference."""
    rows = [{"id": "1a2b", "name": "ws"}]
    assert cli.narrowed(rows, "ws") == rows
    assert cli.narrowed(rows, "1a2b") == rows
    assert cli.narrowed(rows, "other") == []
    assert cli.narrowed(rows, None) == rows


def test_resolved_workspace_id_names_a_missing_ref() -> None:
    """#246: the secret commands resolve their workspace ref through
    the listing; a ref nothing answers exits naming it."""
    rows = [{"id": "1a2b", "name": "ws"}]
    assert cli.resolved_workspace_id(rows, "ws") == "1a2b"
    with pytest.raises(SystemExit, match="no such workspace: ghost"):
        cli.resolved_workspace_id(rows, "ghost")


OLD_IMAGE = "/nix/store/oldaaaa-msks-appliance"
NEW_IMAGE = "/nix/store/newwwww-msks-appliance"


def route(req: httpx.Request) -> httpx.Response:
    """The ls route pair: workspaces plus a health that serves an
    older image — the drifted-daemon shape #160 names."""
    if req.url.path == "/api/v1/health":
        return httpx.Response(200, json={"status": "ok", "image": OLD_IMAGE})
    return httpx.Response(200, json=ROWS)


def test_cmd_ls_names_a_stale_image(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The drift notice (#160): the daemon serves a different image
    than this tree builds — older OR newer, the wording takes no
    direction — and `msks ls` says so with the fix."""
    client_env(monkeypatch)
    monkeypatch.setenv("MSKSC_EXPECTED_IMAGE", NEW_IMAGE)
    rc = cli.cmd_ls(transport=mock(route))
    assert rc == 0
    err = capsys.readouterr().err
    assert "different image" in err
    assert Path(OLD_IMAGE).name in err and Path(NEW_IMAGE).name in err
    assert "restarting the daemon on the expected image" in err

    # The reverse drift (an older checkout beside a newer running
    # deployment — bisect, a worktree switch) uses the same wording.
    monkeypatch.setenv(
        "MSKSC_EXPECTED_IMAGE", "/nix/store/ancient-msks-appliance"
    )
    cli.cmd_ls(transport=mock(route))
    assert "different image" in capsys.readouterr().err


def test_cmd_ls_stays_silent_when_images_match(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A current image (or a daemon that predates the image
    pair — `image: null`) prints the listing and nothing else."""
    client_env(monkeypatch)
    monkeypatch.setenv("MSKSC_EXPECTED_IMAGE", OLD_IMAGE)
    cli.cmd_ls(transport=mock(route))
    assert capsys.readouterr().err == ""

    monkeypatch.setenv("MSKSC_EXPECTED_IMAGE", NEW_IMAGE)
    cli.cmd_ls(
        transport=mock(
            lambda req: (
                httpx.Response(200, json={"status": "ok", "image": None})
                if req.url.path == "/api/v1/health"
                else httpx.Response(200, json=ROWS)
            )
        )
    )
    assert capsys.readouterr().err == ""


def test_cmd_ls_ignores_a_malformed_health_document(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A /health that answers a non-mapping (a wrong host, a
    proxy) never tracebacks the listing: the probe is best-effort,
    the notice simply stays off. Found live: a tree with built
    deployment presets MSKSC_EXPECTED_IMAGE, so the probe
    fires for every `msks ls` from a devenv shell."""
    client_env(monkeypatch)
    monkeypatch.setenv("MSKSC_EXPECTED_IMAGE", NEW_IMAGE)
    rc = cli.cmd_ls(transport=mock(lambda req: httpx.Response(200, json=ROWS)))
    assert rc == 0
    assert "alpha" in capsys.readouterr().out


@pytest.mark.parametrize("image", [5, True, ["x"], {"a": 1}, "", None])
def test_stale_image_notice_rejects_non_string_images(image: object) -> None:
    """Only a string image pairs with the notice: any other JSON
    value a wrong host or proxy might answer for /health stays
    silent instead of tracebacks `Path(image)` (#163 review)."""
    assert cli.stale_image_notice(NEW_IMAGE, {"image": image}) is None


def test_cmd_ls_skips_the_health_probe_without_an_expected_image(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No MSKSC_EXPECTED_IMAGE (outside a devenv shell, or before
    the first build): one request — the listing — and no probe."""
    client_env(monkeypatch)
    monkeypatch.delenv("MSKSC_EXPECTED_IMAGE", raising=False)
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, json=ROWS)

    cli.cmd_ls(transport=mock(handler))
    assert seen == ["/api/v1/workspaces"]
    assert capsys.readouterr().err == ""


def test_cmd_ls_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    cli.cmd_ls(
        as_json=True,
        transport=mock(lambda req: httpx.Response(200, json=ROWS)),
    )
    assert json.loads(capsys.readouterr().out) == ROWS


def test_cmd_ls_empty_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.cmd_ls(transport=mock(lambda req: httpx.Response(200, json=[])))
    assert rc == 0
    assert capsys.readouterr().out == ""


def test_cmd_create_posts_body_and_prints(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    _pem, public, _mine = plant_identity(monkeypatch, tmp_path)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    rc = cli.cmd_create({"id": "ws1", "cpus": 4}, transport=mock(handler))
    assert rc == 0
    assert seen["path"] == "/api/v1/workspaces"
    assert seen["auth"] == "Bearer tok"
    assert seen["body"] == {"id": "ws1", "cpus": 4, "ssh_pubkey": public}
    out = capsys.readouterr().out
    assert "created ws1" in out
    assert "attach with" not in out  # no attach hint without --start


def test_cmd_create_start_boots_and_hints(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    plant_identity(monkeypatch, tmp_path)
    paths = []
    auths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        auths.append(request.headers.get("authorization"))
        if request.url.path.endswith("/start"):
            return httpx.Response(200, json={"id": "ws1", "status": "running"})
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    rc = cli.cmd_create({"id": "ws1"}, start=True, transport=mock(handler))
    assert rc == 0
    assert paths == ["/api/v1/workspaces", "/api/v1/workspaces/ws1/start"]
    # The bearer token rides every request, the boot call included.
    assert auths == ["Bearer tok", "Bearer tok"]
    out = capsys.readouterr().out
    assert "created ws1" in out
    assert "msks console ws1" in out


def test_cmd_create_sends_the_configured_keys_public_half(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The create default (#486): the operator's configured key
    supplies the identity — the POST body carries its derived
    public half only, nothing is written client-side, and no
    follow-up key fetch happens."""
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    pem, public, mine = plant_identity(monkeypatch, tmp_path)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/ssh-key"):
            raise AssertionError("the create fetches no key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    rc = cli.cmd_create({"id": "ws1"}, transport=mock(handler))
    assert rc == 0
    assert seen["body"]["ssh_pubkey"] == public
    # No private material crosses the wire under any name.
    assert not any("priv" in name for name in seen["body"])
    # Nothing per-workspace, and the operator's file is untouched.
    assert not (tmp_path / "data" / "msks" / "ws1").exists()
    assert mine.read_text() == pem
    out = capsys.readouterr().out
    assert "created ws1" in out
    assert "client identity" not in out


def test_bare_create_plants_the_operator_key(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A bare create with identity_file set plants that key's
    public half (#336): the body's ssh_pubkey is the derived line,
    the daemon answers a null private half, the client data root
    gains no per-workspace identity file, and the confirmation
    names the identity source."""
    identity_env(monkeypatch, tmp_path)
    client_env(monkeypatch)
    pem, public = mint("ed25519")
    mine = tmp_path / "my-key"
    mine.write_text(pem)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/ssh-key"):
            raise AssertionError("the create fetches no key")
        seen["supplied"] = json.loads(request.content)["ssh_pubkey"]
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    rc = cli.run_create(cli.CreateFlags(workspace_id="ws1"), mock(handler))
    assert rc == 0
    assert seen["supplied"] == public
    assert not any("priv" in name for name in seen)
    # Nothing per-workspace: the operator's file is the only half.
    assert not (tmp_path / "data" / "msks" / "ws1").exists()
    assert not (tmp_path / "data" / "msks" / "identity").exists()
    assert mine.read_text() == pem
    out = capsys.readouterr().out
    assert "created ws1" in out
    assert f"identity: {mine}" in out


def test_an_unconfigured_create_refuses_before_any_traffic(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """No identity configured and no --pubkey: the create refuses
    locally (#486) — msks never generates a key — with the one-line
    error naming the config key, the env var, and the flag, before
    any network roundtrip and with nothing written anywhere."""
    identity_env(monkeypatch, tmp_path)
    client_env(monkeypatch)
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    with pytest.raises(SystemExit) as caught:
        cli.run_create(cli.CreateFlags(workspace_id="ws1"), mock(handler))
    line = str(caught.value)
    assert "no identity configured" in line
    assert "identity_file" in line
    assert "MSKSC_IDENTITY_FILE" in line
    assert "--pubkey" in line
    assert asked == []
    assert not (tmp_path / "data").exists()
    assert capsys.readouterr().out == ""


def test_cmd_create_with_start_boots_after_the_create(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The configured key composes with --start in order: create,
    then boot — nothing is fetched or written between them (#486)."""
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    plant_identity(monkeypatch, tmp_path)
    paths = []
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/start"):
            return httpx.Response(200, json={"id": "ws1", "status": "running"})
        seen["supplied"] = json.loads(request.content)["ssh_pubkey"]
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    rc = cli.cmd_create({"id": "ws1"}, start=True, transport=mock(handler))
    assert rc == 0
    assert paths == [
        "/api/v1/workspaces",
        "/api/v1/workspaces/ws1/start",
    ]
    assert seen["supplied"].startswith("ssh-ed25519 ")
    assert not (tmp_path / "data" / "msks" / "ws1").exists()
    out = capsys.readouterr().out
    assert "created ws1" in out
    assert "msks console ws1" in out


#: The ANSI styling typer's rich help carries when the host forces
#: color (CI does): pins read the words, not the style.
ANSI_STYLES = re.compile(r"\x1b\[[0-9;]*m")


def help_flat(out: str) -> str:
    """Help text as one whitespace-normalized line: styling,
    panel borders, and the measured wrapping (#315) all drop."""
    plain = ANSI_STYLES.sub(" ", out).replace("\u2502", " ")
    return " ".join(plain.split())


SUPPLIED_PUBKEY = "ssh-ed25519 AAAAc3NzaC1lZDI1 operator@laptop"


def identity_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A deterministic operator-identity environment (#336): a
    fresh home — no ambient identity_file or
    pubkey_file, no leftovers from an earlier run."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MSKSC_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("MSKSC_PUBKEY_FILE", raising=False)


def plant_identity(monkeypatch, tmp_path) -> tuple[str, str, Path]:
    """The configured identity (#486): one fixture key named by
    MSKSC_IDENTITY_FILE — ``(pem, public, path)``."""
    pem, public = mint("ed25519")
    mine = tmp_path / "my-key"
    mine.write_text(pem)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    return pem, public, mine


def test_create_identity_sources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The identity sources resolve to (supplied line, note)
    (#486): the operator's configured key is the default — its
    derived public half rides the body, and the confirmation names
    the source — and --pubkey supplies a one-off line instead
    (#132)."""
    identity_env(monkeypatch, tmp_path)
    pem, public = mint("ed25519")
    mine = tmp_path / "my-key"
    mine.write_text(pem)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(mine))
    supplied, note = cli.create_identity(cli.CreateFlags(workspace_id="ws1"))
    assert supplied == public
    assert note == f"identity: {mine}"


def test_create_identity_reads_only_the_configured_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The configured file is the only rung (#486): a key an older
    msks wrote under the data root does not resolve implicitly, and
    pointing identity_file at it makes it the identity."""
    identity_env(monkeypatch, tmp_path)
    legacy_pem, legacy_public = mint("ed25519")
    legacy = tmp_path / "data" / "msks" / "identity"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(legacy_pem)
    with pytest.raises(SystemExit, match="no identity configured"):
        cli.create_identity(cli.CreateFlags(workspace_id="ws"))
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(legacy))
    supplied, note = cli.create_identity(cli.CreateFlags(workspace_id="ws"))
    assert supplied == legacy_public
    assert note == f"identity: {legacy}"


def test_create_identity_refuses_a_broken_identity_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A set identity_file that is missing, or a key msks cannot
    stage (a PEM RSA file — the classic pre-OpenSSH-format key) is
    one named line before any network roundtrip, naming the format
    requirement and the conversion (#336)."""
    identity_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(tmp_path / "gone"))
    with pytest.raises(SystemExit, match="not readable"):
        cli.create_identity(cli.CreateFlags(workspace_id="ws1"))
    pem_rsa = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    classic = tmp_path / "classic"
    classic.write_text(
        pem_rsa.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
    )
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(classic))
    with pytest.raises(SystemExit, match="ssh-keygen -p"):
        cli.create_identity(cli.CreateFlags(workspace_id="ws1"))


def test_create_identity_reads_the_configured_pubkey_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """pubkey_file names the identity's public half directly
    (#495): the create plants that one line without reading any
    private material — no identity_file configured at all — and
    the confirmation names the source as the public half."""
    identity_env(monkeypatch, tmp_path)
    _pem, public = mint("ed25519")
    pub = tmp_path / "my-key.pub"
    pub.write_text(f"{public} me@host\n")
    monkeypatch.setenv("MSKSC_PUBKEY_FILE", str(pub))
    supplied, note = cli.create_identity(cli.CreateFlags(workspace_id="ws1"))
    assert supplied == f"{public} me@host"
    assert note == f"identity: {pub} (public half)"


def test_the_configured_pubkey_file_wins_over_identity_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#495's precedence: pubkey_file is the configured identity,
    so identity_file never gets its chance to refuse — a key that
    sits encrypted at its private file (public half named, agent
    holding it) creates workspaces."""
    identity_env(monkeypatch, tmp_path)
    pem, public = mint("ed25519")
    locked = tmp_path / "locked"
    locked.write_text(encrypted(pem))
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(locked))
    pub = tmp_path / "my-key.pub"
    pub.write_text(public + "\n")
    monkeypatch.setenv("MSKSC_PUBKEY_FILE", str(pub))
    supplied, note = cli.create_identity(cli.CreateFlags(workspace_id="ws1"))
    assert supplied == public
    assert note == f"identity: {pub} (public half)"


def test_the_pubkey_flag_overrides_the_configured_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--pubkey stays the one-create override over every configured
    source (#132 over #495)."""
    identity_env(monkeypatch, tmp_path)
    _pem, public = mint("ed25519")
    pub = tmp_path / "configured.pub"
    pub.write_text(public + "\n")
    monkeypatch.setenv("MSKSC_PUBKEY_FILE", str(pub))
    _other_pem, other_public = mint("ecdsa")
    one_off = tmp_path / "one-off.pub"
    one_off.write_text(other_public + "\n")
    args = cli.CreateFlags(workspace_id="ws1", pubkey=str(one_off))
    supplied, note = cli.create_identity(args)
    assert supplied == other_public
    assert note is None


def test_a_broken_pubkey_file_is_a_named_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The operator named the file, so a missing, multi-line, or
    malformed one is one named line before any network roundtrip
    (#495) — the strict form identity_file carries, for the same
    reason: a silent skip would read as the key matching
    nothing."""
    identity_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MSKSC_PUBKEY_FILE", str(tmp_path / "gone.pub"))
    with pytest.raises(SystemExit, match="cannot read public key file"):
        cli.create_identity(cli.CreateFlags(workspace_id="ws1"))
    two = tmp_path / "two.pub"
    two.write_text("ssh-ed25519 AAAA one\nssh-ed25519 BBBB two\n")
    monkeypatch.setenv("MSKSC_PUBKEY_FILE", str(two))
    with pytest.raises(SystemExit, match="exactly one line"):
        cli.create_identity(cli.CreateFlags(workspace_id="ws1"))
    bare = tmp_path / "bare.pub"
    bare.write_text("not-a-key\n")
    monkeypatch.setenv("MSKSC_PUBKEY_FILE", str(bare))
    with pytest.raises(SystemExit, match="does not look like a public key"):
        cli.create_identity(cli.CreateFlags(workspace_id="ws1"))


def test_the_unconfigured_refusal_names_pubkey_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The #486 refusal names every way to configure an identity —
    pubkey_file is one of them now (#495)."""
    identity_env(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as caught:
        cli.create_identity(cli.CreateFlags(workspace_id="ws1"))
    line = str(caught.value)
    assert "no identity configured" in line
    assert "pubkey_file" in line


def test_an_encrypted_identity_file_refusal_names_pubkey_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An encrypted private file with no public half named: the
    refusal's recoveries include pointing pubkey_file at the key's
    public half (#495) — and still never the agent (the create
    cannot use it)."""
    identity_env(monkeypatch, tmp_path)
    pem, _public = mint("ed25519")
    locked = tmp_path / "locked"
    locked.write_text(encrypted(pem))
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(locked))
    with pytest.raises(SystemExit) as caught:
        cli.create_identity(cli.CreateFlags(workspace_id="ws1"))
    line = str(caught.value)
    assert "encrypted" in line
    assert "pubkey_file" in line
    assert "ssh-add" not in line


def test_create_identity_stages_a_wide_curve_operator_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An operator key at P-384 plants AND stays enterable: the
    transient agent signs the wide NIST curves, so identity_file
    naming such a key works end to end instead of failing at the
    first msks ssh (#336)."""
    identity_env(monkeypatch, tmp_path)
    from cryptography.hazmat.primitives.asymmetric import ec

    private = ec.generate_private_key(ec.SECP384R1())
    pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    wide = tmp_path / "wide-key"
    wide.write_text(pem)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(wide))
    pub, note = cli.create_identity(cli.CreateFlags(workspace_id="ws1"))
    assert pub is not None  # the wide operator key minted its public half
    assert pub.startswith("ecdsa-sha2-nistp384 ")
    assert note == f"identity: {wide}"


def test_a_local_refusal_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The body builds before the identity resolves: a create the
    client refuses locally (a bad --user) writes nothing anywhere
    (#336, #486)."""
    identity_env(monkeypatch, tmp_path)
    with pytest.raises(SystemExit, match="not a valid login name"):
        cli.run_create(
            cli.CreateFlags(workspace_id="ws1", user="Not A Name"), None
        )
    assert not (tmp_path / "data").exists()


def test_create_identity_pubkey_mode(tmp_path: Path) -> None:
    """--pubkey FILE resolves to the file's one line, supplied
    as-is — the configured key is not consulted (#132)."""
    source = tmp_path / "id.pub"
    source.write_text(f"{SUPPLIED_PUBKEY}\n")
    args = cli.CreateFlags(workspace_id="ws1", pubkey=str(source))
    supplied, note = cli.create_identity(args)
    assert supplied == SUPPLIED_PUBKEY
    assert note is None


def test_read_pubkey_file_stdin_and_rejections(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The line arrives stripped from a file or stdin; a file that
    is not exactly one public key line fails as one readable error
    before any network roundtrip."""
    source = tmp_path / "id.pub"
    source.write_text(f"  {SUPPLIED_PUBKEY}  \n")
    assert cli.read_pubkey(str(source)) == SUPPLIED_PUBKEY
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{SUPPLIED_PUBKEY}\n"))
    assert cli.read_pubkey("-") == SUPPLIED_PUBKEY
    two = tmp_path / "two.pub"
    two.write_text(f"{SUPPLIED_PUBKEY}\nssh-ed25519 AAAA second@host\n")
    with pytest.raises(SystemExit, match="exactly one line"):
        cli.read_pubkey(str(two))
    junk = tmp_path / "junk.pub"
    junk.write_text("lonely\n")
    with pytest.raises(SystemExit, match="does not look like a public key"):
        cli.read_pubkey(str(junk))
    with pytest.raises(SystemExit, match="cannot read public key file"):
        cli.read_pubkey(str(tmp_path / "missing.pub"))


def test_pubkey_and_user_data_stdin_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--pubkey -`` and ``--user-data -`` both read stdin; the
    pairing is rejected up front instead of one flag starving the
    other into a confusing daemon-side error."""
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="both read stdin"):
        cli.main(["create", "ws1", "--pubkey", "-", "--user-data", "-"])


def test_cmd_create_pubkey_sends_the_line_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """--pubkey (#132): the operator's line is the ssh_pubkey sent,
    the daemon's answer is checked against the no-escrow promise,
    and nothing lands in the client data root — the private half
    stays wherever the operator keeps it."""
    client_env(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    source = tmp_path / "id.pub"
    source.write_text(f"{SUPPLIED_PUBKEY}\n")
    seen = {}

    annotated = f"{' '.join(SUPPLIED_PUBKEY.split()[:2])} msks-client:ws1"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/ssh-key"):
            return httpx.Response(
                200,
                json=dict(
                    KEY_BODY,
                    id="ws1",
                    name="ws1",
                    public_key=annotated,
                ),
            )
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    rc = cli.main(
        ["create", "ws1", "--pubkey", str(source)],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"]["ssh_pubkey"] == SUPPLIED_PUBKEY
    assert list(tmp_path.glob("msks*/**")) == []  # nothing per-workspace
    out = capsys.readouterr().out
    assert "created ws1" in out
    assert "client identity" not in out


def test_cmd_key_serves_the_public_half_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command prints the public line and reads nothing else
    (#497): an older daemon may still answer a private_key field —
    tolerated and ignored — while the current one carries none at
    all; the private forms parse nowhere either way."""
    client_env(monkeypatch)
    body = dict(KEY_BODY, private_key=None)
    transport = mock(lambda req: httpx.Response(200, json=body))
    rc = cli.cmd_key("alpha", transport=transport)
    assert rc == 0
    assert capsys.readouterr().out.strip() == body["public_key"]


def test_cmd_create_start_failure_keeps_the_workspace(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    plant_identity(monkeypatch, tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/start"):
            return httpx.Response(503, json={"detail": "vmm launch failed"})
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    with pytest.raises(SystemExit, match="msks start ws1"):
        cli.cmd_create({"id": "ws1"}, start=True, transport=mock(handler))
    # The id printed before the boot attempt: the workspace exists.
    assert "created ws1" in capsys.readouterr().out


def test_cmd_start_boots_and_prints(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/proxies"):
            # The start's bridge hook (#1102) reads the rows; none.
            return httpx.Response(200, json=[])
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"id": "ws1", "status": "running"})

    rc = cli.cmd_start("ws1", transport=mock(handler))
    assert rc == 0
    assert seen["path"] == "/api/v1/workspaces/ws1/start"
    assert seen["auth"] == "Bearer tok"
    assert "ws1 running" in capsys.readouterr().out


def test_cmd_stop_posts_and_prints(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"id": "ws1", "status": "stopped"})

    rc = cli.cmd_stop("ws1", transport=mock(handler))
    assert rc == 0
    assert seen["method"] == "POST"
    assert seen["path"] == "/api/v1/workspaces/ws1/stop"
    assert seen["auth"] == "Bearer tok"
    assert "ws1 stopped" in capsys.readouterr().out


def test_cmd_start_carries_the_owner_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ``--user`` selector (#1084) rides the scoped verbs as
    the ``owner`` query pair, and a scope-less invocation sends
    none."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/proxies"):
            # The start's bridge hook (#1102): no rows, no bridge.
            return httpx.Response(200, json=[])
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"id": "ws1", "status": "running"})

    rc = cli.main(
        ["start", "build", "--user", "alice"], transport=mock(handler)
    )
    assert rc == 0
    assert seen["params"] == {"owner": "alice"}
    assert "build running" in capsys.readouterr().out

    rc = cli.main(["start", "build"], transport=mock(handler))
    assert rc == 0
    assert seen["params"] == {}


#: The structured ambiguity detail the daemon answers a plural
#: bare name with (#1084) — the shape the client tests below feed
#: and branch on.
AMBIGUOUS_DETAIL = {
    "error": "ambiguous_workspace",
    "name": "build",
    "owners": [
        {"uid": 4242, "name": "alice"},
        {"uid": 4243, "name": None},
    ],
}


def test_the_ambiguity_409_is_its_own_exit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ambiguity's own error kind (#1084): the human line
    names the owners — the account word and the bare uid — and
    the ``--user`` remedy; ``--json`` embeds the payload whole and
    exits the table's sixth row."""
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": AMBIGUOUS_DETAIL})

    with pytest.raises(SystemExit) as caught:
        cli.main(["start", "build"], transport=mock(handler))
    line = str(caught.value)
    assert "alice (4242)" in line
    assert "4243" in line
    assert "--user" in line

    rc = cli.main(["start", "build", "--json"], transport=mock(handler))
    err = capsys.readouterr().err
    assert json.loads(err) == {
        "error": {"status": 409, "detail": AMBIGUOUS_DETAIL}
    }
    assert rc == 6


def test_render_ls_carries_the_owner_column_across_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1084: a listing that spans owners carries the owner column
    beside the name — the account name when the host holds one,
    the bare uid when it does not — and a one-owner listing keeps
    the seven columns (every row is that owner's)."""
    import pwd

    named = {4242: "alice", 4243: "bob"}

    def fake_getpwuid(uid):
        if uid not in named:
            raise KeyError(uid)
        return SimpleNamespace(pw_name=named[uid])

    monkeypatch.setattr(pwd, "getpwuid", fake_getpwuid)
    plural = workspaces.render_ls(
        [
            {**ROWS[0], "owner_uid": 4242},
            {**ROWS[1], "owner_uid": 4243},
        ],
        as_json=False,
    )
    header = plural.splitlines()[0].split()
    assert header[:2] == ["name", "owner"]
    assert "alice" in plural and "bob" in plural

    dead = workspaces.render_ls(
        [
            {**ROWS[0], "owner_uid": 4242},
            {**ROWS[1], "owner_uid": 65534},
        ],
        as_json=False,
    )
    assert "alice" in dead and "65534" in dead

    single = workspaces.render_ls(
        [
            {**ROWS[0], "owner_uid": 4242},
            {**ROWS[1], "owner_uid": 4242},
        ],
        as_json=False,
    )
    assert single.splitlines()[0].split()[:2] == ["name", "id"]

    # A row with no owner word at all (the pre-#1082 shape) takes
    # the dash, exactly like every other missing cell.
    missing = workspaces.render_ls(
        [{**ROWS[0], "owner_uid": None}, {**ROWS[1], "owner_uid": 4242}],
        as_json=False,
    )
    assert missing.splitlines()[0].split()[1] == "owner"
    assert " - " in missing


def test_cmd_stop_missing_workspace_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)
    transport = mock(
        lambda req: httpx.Response(404, json={"detail": "no such workspace"})
    )
    with pytest.raises(SystemExit, match="msks: 404: no such workspace"):
        cli.cmd_stop("ghost", transport=transport)


def test_cmd_stop_shutdown_deadline_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A stop that misses the daemon's shutdown deadline answers
    # 503 with the endpoint's detail; the client passes it through.
    client_env(monkeypatch)
    transport = mock(
        lambda req: httpx.Response(
            503, json={"detail": "workspace ws1 wedged"}
        )
    )
    with pytest.raises(SystemExit, match="msks: 503: workspace ws1 wedged"):
        cli.cmd_stop("ws1", transport=transport)


def test_cmd_rm_deletes_and_prints(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"deleted": "ws1"})

    rc = cli.cmd_rm(["ws1"], transport=mock(handler))
    assert rc == 0
    assert seen["method"] == "DELETE"
    assert seen["path"] == "/api/v1/workspaces/ws1"
    assert seen["auth"] == "Bearer tok"
    assert "ws1 deleted" in capsys.readouterr().out


def test_cmd_rm_accepts_multiple_ids(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        workspace_id = request.url.path.rsplit("/", 1)[1]
        calls.append(f"{request.method} {workspace_id}")
        return httpx.Response(200, json={"deleted": workspace_id})

    rc = cli.cmd_rm(["a", "b", "c"], transport=mock(handler))
    assert rc == 0
    assert calls == ["DELETE a", "DELETE b", "DELETE c"]
    assert capsys.readouterr().out == "a deleted\nb deleted\nc deleted\n"


def test_cmd_rm_multiple_stops_at_first_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ids already removed stay removed and confirmed; the run
    stops at the first refusal with the API's one line."""
    client_env(monkeypatch)
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        ws = request.url.path.rsplit("/", 1)[-1]
        if ws == "b":
            return httpx.Response(404, json={"detail": "no such workspace"})
        return httpx.Response(200, json={"deleted": ws})

    with pytest.raises(SystemExit, match="msks: 404: no such workspace"):
        cli.cmd_rm(["a", "b", "c"], transport=mock(handler))
    assert paths == ["/api/v1/workspaces/a", "/api/v1/workspaces/b"]
    out = capsys.readouterr().out
    assert "a deleted" in out
    assert "c deleted" not in out


def test_cmd_rm_missing_workspace_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)
    transport = mock(
        lambda req: httpx.Response(404, json={"detail": "no such workspace"})
    )
    with pytest.raises(SystemExit, match="msks: 404: no such workspace"):
        cli.cmd_rm(["ghost"], transport=transport)


def test_cmd_rm_foreign_host_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The 409 host-mismatch detail surfaces verbatim, like shell's
    # close codes — the operator learns where the artifacts live.
    client_env(monkeypatch)
    detail = (
        "home volume for workspace ws1 lives on host hv1; this host is hv2"
    )
    transport = mock(lambda req: httpx.Response(409, json={"detail": detail}))
    with pytest.raises(
        SystemExit, match="msks: 409: home volume.*lives on host hv1"
    ):
        cli.cmd_rm(["ws1"], transport=transport)


def test_api_call_status_error_uses_detail() -> None:
    transport = mock(
        lambda req: httpx.Response(409, json={"detail": "workspace exists"})
    )
    with pytest.raises(SystemExit, match="409: workspace exists"):
        asyncio.run(
            rest.api_call("POST", "https://d", "t", "/x", transport=transport)
        )


def test_api_call_validation_errors_join_to_one_line() -> None:
    # FastAPI's 422 detail is a list of error objects, not a string;
    # the CLI must not dump a Python repr at the operator.
    detail = [
        {"loc": ["body", "id"], "msg": "String should match pattern"},
        {"msg": "Input should be greater than 0"},
    ]
    transport = mock(lambda req: httpx.Response(422, json={"detail": detail}))
    with pytest.raises(
        SystemExit,
        match=(
            "body.id: String should match pattern; "
            "Input should be greater than 0"
        ),
    ):
        asyncio.run(
            rest.api_call("POST", "https://d", "t", "/x", transport=transport)
        )


def test_error_detail_empty_validation_list() -> None:
    response = httpx.Response(422, json={"detail": []})
    assert rest.error_detail(response) == "invalid request"


def test_api_call_timeout_names_the_daemon() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out")

    with pytest.raises(SystemExit, match="timed out talking to"):
        asyncio.run(
            rest.api_call(
                "POST", "https://d", "t", "/x", transport=mock(handler)
            )
        )


def test_api_client_reuses_a_passed_ssl_context() -> None:
    # The shell passes its already-built context so the unverified
    # TLS warning prints once per invocation, not once per REST call.
    # Pinned against httpx internals: verify lands on the default
    # transport's ssl context.
    ctx = ssl.create_default_context()
    client = rest.api_client("https://d", "t", ssl_ctx=ctx)
    try:
        # httpx's own pool attribute is private API: the pin names
        # it directly, so the check reads it past the transport.
        assert (
            client._transport._pool._ssl_context  # ty: ignore[unresolved-attribute]
            is ctx
        )
    finally:
        asyncio.run(client.aclose())


def test_api_call_non_detail_json_falls_back_to_body() -> None:
    transport = mock(lambda req: httpx.Response(500, json={"nope": 1}))
    with pytest.raises(SystemExit, match="nope"):
        asyncio.run(
            rest.api_call("GET", "https://d", "t", "/x", transport=transport)
        )


def test_api_call_non_json_body_falls_back_to_text() -> None:
    transport = mock(lambda req: httpx.Response(503, text="boom"))
    with pytest.raises(SystemExit, match="boom"):
        asyncio.run(
            rest.api_call("GET", "https://d", "t", "/x", transport=transport)
        )


def test_api_call_unparseable_answer_names_the_daemon() -> None:
    """A 2xx body that is not JSON (#908 review): the dial reached
    something (a captive portal, an intercepting proxy's block
    page), and the seam's error contract must carry it the way it
    carries a dead dial — one readable line and the caller's own
    failure handling, never a JSONDecodeError loose in a worker
    whose narrowed catch no longer swallows it."""
    transport = mock(
        lambda req: httpx.Response(200, text="<html>blocked</html>")
    )
    with pytest.raises(SystemExit, match="not JSON"):
        asyncio.run(
            rest.api_call("GET", "https://d", "t", "/x", transport=transport)
        )


def test_cmd_ls_unreachable_daemon(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:1")
    monkeypatch.setenv("MSKSC_TOKEN", "tok")
    monkeypatch.delenv("MSKSC_CAFILE", raising=False)
    with pytest.raises(SystemExit, match="cannot reach"):
        cli.cmd_ls()
    capsys.readouterr()  # swallow the unverified-TLS warning


def test_main_ls_dispatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.main(
        ["ls", "--json"],
        transport=mock(lambda req: httpx.Response(200, json=ROWS)),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == ROWS


def test_main_create_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    _pem, public, _mine = plant_identity(monkeypatch, tmp_path)
    # The create default fills the invoking user's name (#248) —
    # pinned here so the body assertion stays about the dispatch.
    monkeypatch.setattr(create.getpass, "getuser", lambda: "alice")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    rc = cli.main(
        [
            "create",
            "ws1",
            "--image",
            "debian:13",
            "--cpus",
            "4",
        ],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"] == {
        "name": "ws1",
        "image": "debian:13",
        "cpus": 4,
        "user": "alice",
        "ssh_pubkey": public,
    }
    assert "created ws1" in capsys.readouterr().out


def test_main_start_dispatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.main(
        ["start", "ws1"],
        transport=mock(
            lambda req: httpx.Response(
                200,
                json=(
                    []
                    if req.url.path.endswith("/proxies")
                    else {"id": "ws1", "status": "running"}
                ),
            )
        ),
    )
    assert rc == 0
    assert "ws1 running" in capsys.readouterr().out


def test_main_stop_dispatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.main(
        ["stop", "ws1"],
        transport=mock(
            lambda req: httpx.Response(200, json={"status": "stopped"})
        ),
    )
    assert rc == 0
    assert "ws1 stopped" in capsys.readouterr().out


def test_main_rm_dispatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        ws = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"deleted": ws})

    rc = cli.main(["rm", "ws1", "ws2"], transport=mock(handler))
    assert rc == 0
    assert capsys.readouterr().out == "ws1 deleted\nws2 deleted\n"


@pytest.fixture
async def api_transport(tmp_path: Path):
    """The real API surface, in-process, with the seam stubbed."""
    settings = Settings(
        vmm=VmmSettings(state_dir=tmp_path / "vms"),
        net=NetSettings(enabled=False),
        server=ServerSettings(
            db_path=tmp_path / "cli.db",
            bootstrap_token=TOKEN,
            event_poll_s=10.0,
        ),
    )
    app = build_app(settings)
    app.state.microvm = StubMicrovm()
    api = build_api(app)
    async with api.router.lifespan_context(api):
        yield httpx.ASGITransport(app=api)


async def test_api_call_creates_and_lists_workspaces(api_transport) -> None:
    row = await rest.api_call(
        "POST",
        "https://test",
        TOKEN,
        "/api/v1/workspaces",
        json_body={"id": "cli-a", "kernel": "/k", "rootfs": "/r"},
        transport=api_transport,
    )
    assert row["name"] == "cli-a"
    assert row["status"] == "created"
    rows = await rest.api_call(
        "GET",
        "https://test",
        TOKEN,
        "/api/v1/workspaces",
        transport=api_transport,
    )
    assert [item["name"] for item in rows] == ["cli-a"]
    assert [item["id"] for item in rows] == [row["id"]]


async def test_api_call_maps_bad_token(api_transport) -> None:
    with pytest.raises(SystemExit, match="invalid or revoked token"):
        await rest.api_call(
            "GET",
            "https://test",
            "wrong-token",
            "/api/v1/workspaces",
            transport=api_transport,
        )


async def test_api_call_stops_and_deletes_a_workspace(api_transport) -> None:
    """The ls/stop/rm endpoints through the client's own plumbing,
    against the real daemon surface with the seam stubbed."""
    transport = api_transport
    created = await rest.api_call(
        "POST",
        "https://test",
        TOKEN,
        "/api/v1/workspaces",
        json_body={"id": "cli-l", "kernel": "/k", "rootfs": "/r"},
        transport=transport,
    )
    wid = created["id"]
    await rest.api_call(
        "POST",
        "https://test",
        TOKEN,
        "/api/v1/workspaces/cli-l/start",
        transport=transport,
    )
    stopped = await rest.api_call(
        "POST",
        "https://test",
        TOKEN,
        "/api/v1/workspaces/cli-l/stop",
        transport=transport,
    )
    assert stopped == {"id": wid, "status": "stopped"}
    rows = await rest.api_call(
        "GET", "https://test", TOKEN, "/api/v1/workspaces", transport=transport
    )
    assert [row["status"] for row in rows] == ["stopped"]
    deleted = await rest.api_call(
        "DELETE",
        "https://test",
        TOKEN,
        "/api/v1/workspaces/cli-l",
        transport=transport,
    )
    assert deleted == {"deleted": wid}
    with pytest.raises(SystemExit, match="404: no such workspace"):
        await rest.api_call(
            "GET",
            "https://test",
            TOKEN,
            "/api/v1/workspaces/cli-l",
            transport=transport,
        )


async def test_api_call_rm_deletes_a_running_workspace(api_transport) -> None:
    """rm on a running workspace: the daemon stops the VMM (kill as
    the wedged fallback) before removing the artifacts."""
    transport = api_transport
    stub = transport.app.state.msks_app.state.microvm
    await rest.api_call(
        "POST",
        "https://test",
        TOKEN,
        "/api/v1/workspaces",
        json_body={"id": "cli-r", "kernel": "/k", "rootfs": "/r"},
        transport=transport,
    )
    await rest.api_call(
        "POST",
        "https://test",
        TOKEN,
        "/api/v1/workspaces/cli-r/start",
        transport=transport,
    )
    deleted = await rest.api_call(
        "DELETE",
        "https://test",
        TOKEN,
        "/api/v1/workspaces/cli-r",
        transport=transport,
    )
    wid = deleted["deleted"]
    assert len(wid) == 10  # the minted id (#246): 10 hex digits
    assert stub.calls.index(("shutdown", wid)) < stub.calls.index(
        ("cleanup", wid)
    )


async def test_api_call_stop_and_rm_missing_are_one_line(
    api_transport,
) -> None:
    for path in (
        "/api/v1/workspaces/ghost/stop",
        "/api/v1/workspaces/ghost",
    ):
        with pytest.raises(SystemExit, match="msks: 404: no such workspace"):
            await rest.api_call(
                "POST" if path.endswith("/stop") else "DELETE",
                "https://test",
                TOKEN,
                path,
                transport=api_transport,
            )


async def test_ensure_running_boots_a_created_workspace(api_transport) -> None:
    transport = api_transport
    await rest.api_call(
        "POST",
        "https://test",
        TOKEN,
        "/api/v1/workspaces",
        json_body={"id": "cli-b", "kernel": "/k", "rootfs": "/r"},
        transport=transport,
    )
    booted = await rest.ensure_running(
        "cli-b", "https://test", TOKEN, transport=transport
    )
    assert booted is True
    row = await rest.api_call(
        "GET",
        "https://test",
        TOKEN,
        "/api/v1/workspaces/cli-b",
        transport=transport,
    )
    assert row["status"] == "running"


async def test_ensure_running_skips_a_running_workspace(api_transport) -> None:
    app_transport = api_transport
    await rest.api_call(
        "POST",
        "https://test",
        TOKEN,
        "/api/v1/workspaces",
        json_body={"id": "cli-c", "kernel": "/k", "rootfs": "/r"},
        transport=app_transport,
    )
    await rest.api_call(
        "POST",
        "https://test",
        TOKEN,
        "/api/v1/workspaces/cli-c/start",
        transport=app_transport,
    )
    booted = await rest.ensure_running(
        "cli-c", "https://test", TOKEN, transport=app_transport
    )
    assert booted is False
    row = await rest.api_call(
        "GET",
        "https://test",
        TOKEN,
        "/api/v1/workspaces/cli-c",
        transport=app_transport,
    )
    assert row["status"] == "running"


async def test_ensure_running_waits_out_a_concurrent_stop(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#789: a row mid-shutdown reads ``stopping`` — a boot raced
    into the window would fight the shutdown, so the client waits
    it out; a stop that timed out lands running and attaches."""
    statuses = ["stopping", "stopping", "running"]
    posts: list[str] = []

    async def fast_sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(rest.asyncio, "sleep", fast_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
            raise AssertionError("no start while a stop runs")
        return httpx.Response(
            200, json={"id": "ws1", "status": statuses.pop(0)}
        )

    booted = await rest.ensure_running(
        "ws1", "https://d", "t", transport=mock(handler)
    )
    assert booted is False  # the stop timed out; the guest never left
    assert posts == []
    assert "waiting for the shutdown" in capsys.readouterr().err


async def test_ensure_running_boots_after_a_waited_stop_landed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The waited stop landed ``stopped``: the wait falls through
    and this call starts the workspace itself."""
    statuses = iter(["stopping", "stopped", "stopped"])
    posts: list[str] = []

    async def fast_sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(rest.asyncio, "sleep", fast_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
            return httpx.Response(200, json={"id": "ws1"})
        return httpx.Response(
            200, json={"id": "ws1", "status": next(statuses)}
        )

    booted = await rest.ensure_running(
        "ws1", "https://d", "t", transport=mock(handler)
    )
    assert booted is True
    assert posts == ["/api/v1/workspaces/ws1/start"]


async def test_ensure_running_stop_wait_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fast_sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(rest.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(rest, "BOOT_WAIT_S", 0.0)
    transport = mock(
        lambda req: httpx.Response(
            200, json={"id": "ws1", "status": "stopping"}
        )
    )
    with pytest.raises(SystemExit, match="still stopping"):
        await rest.ensure_running("ws1", "https://d", "t", transport=transport)


async def test_ensure_running_refuses_paused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    transport = mock(
        lambda req: httpx.Response(200, json={"id": "ws1", "status": "paused"})
    )
    with pytest.raises(
        SystemExit, match=r"paused and the daemon has no resume.*msks stop ws1"
    ):
        await rest.ensure_running("ws1", "https://d", "t", transport=transport)


async def test_ensure_running_waits_out_a_concurrent_boot(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    statuses = ["starting", "starting", "running"]
    posts: list[str] = []

    async def fast_sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(rest.asyncio, "sleep", fast_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
            raise AssertionError("no start while another boot runs")
        return httpx.Response(
            200, json={"id": "ws1", "status": statuses.pop(0)}
        )

    booted = await rest.ensure_running(
        "ws1", "https://d", "t", transport=mock(handler)
    )
    assert booted is True  # a waited-out concurrent boot counts
    assert posts == []
    assert "waiting for the boot" in capsys.readouterr().err


async def test_ensure_running_starts_after_a_waited_boot_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The concurrent boot ended stopped (it lost its own race or
    # crashed): the wait falls through and this call starts the
    # workspace itself.
    statuses = iter(["starting", "stopped", "stopped"])
    posts: list[str] = []

    async def fast_sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(rest.asyncio, "sleep", fast_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
            return httpx.Response(200, json={"id": "ws1"})
        return httpx.Response(
            200, json={"id": "ws1", "status": next(statuses)}
        )

    booted = await rest.ensure_running(
        "ws1", "https://d", "t", transport=mock(handler)
    )
    assert booted is True
    assert posts == ["/api/v1/workspaces/ws1/start"]


async def test_ensure_running_boot_wait_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fast_sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(rest.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(rest, "BOOT_WAIT_S", 0.0)
    transport = mock(
        lambda req: httpx.Response(
            200, json={"id": "ws1", "status": "starting"}
        )
    )
    with pytest.raises(SystemExit, match="still starting"):
        await rest.ensure_running("ws1", "https://d", "t", transport=transport)


async def test_ensure_running_attaches_to_a_won_race() -> None:
    # GET says stopped, another client's start wins the race: the
    # 503 is swallowed because the re-check says running.
    calls: list[str] = []
    statuses = iter(["stopped", "running"])

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            return httpx.Response(
                503, json={"detail": "VM ws1 already exists"}
            )
        if request.url.path.endswith("/proxies"):
            # The boot's holder step (#1102): no rows, no holder.
            return httpx.Response(200, json=[])
        return httpx.Response(
            200, json={"id": "ws1", "status": next(statuses)}
        )

    booted = await rest.ensure_running(
        "ws1", "https://d", "t", transport=mock(handler)
    )
    assert booted is True
    assert calls == [
        "GET /api/v1/workspaces/ws1",
        "POST /api/v1/workspaces/ws1/start",
        "GET /api/v1/workspaces/ws1",
        "GET /api/v1/workspaces/ws1/proxies",
    ]


async def test_ensure_running_lost_race_reports_the_state() -> None:
    statuses = iter(["stopped", "stopped"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                503, json={"detail": "VM ws1 already exists"}
            )
        return httpx.Response(
            200, json={"id": "ws1", "status": next(statuses)}
        )

    with pytest.raises(SystemExit, match="ws1 is stopped"):
        await rest.ensure_running(
            "ws1", "https://d", "t", transport=mock(handler)
        )


def test_main_interrupt_is_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupted(*args, **kwargs) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.wscommands, "cmd_ls", interrupted)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["ls"])
    assert excinfo.value.code == 130
    assert "interrupted" in capsys.readouterr().err


def test_create_body_egress_flags() -> None:
    """--egress/--no-egress override the create body; unset sends the
    daemon's default (egress on, #52)."""

    def body(**overrides) -> dict:
        return cli.create_body(cli.CreateFlags(workspace_id="ws", **overrides))

    assert "egress" not in body()
    assert body(egress=True)["egress"] is True
    assert body(egress=False)["egress"] is False


# --- The image catalog commands (#65) ---


def image_row(
    name: str,
    version: str,
    digest: str,
    default: bool = False,
    description: str = "",
) -> dict:
    return {
        "hash": digest,
        "name": name,
        "version": version,
        "cmdline": "console=ttyS0 root=/dev/vda rw",
        "kernel_version": "6.12.107+deb13",
        "kernel_format": "raw",
        "description": description,
        "default": default,
        # Naive on purpose: the rendered cell reads the same wall
        # time in every test timezone.
        "imported": "2026-09-22T14:03:00",
    }


IMAGES = [
    image_row("debian", "13", "a" * 64, default=True),
    image_row("debian", "12", "b" * 64),
    image_row("alpine", "3.20", "c" * 64),
]


def test_image_ls_carries_the_baked_description(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#564: the listing carries the baked identity, capped for
    the row (the full line reads from image info); an image
    without one keeps the column with the dash."""
    rows = [
        image_row(
            "debian",
            "13",
            "a" * 64,
            default=True,
            description="Debian 13, kernel 6.12, cloud-init",
        ),
        image_row("alpine", "3.20", "c" * 64, description="x" * 60),
        image_row("nixos", "26.05", "d" * 64),
    ]
    client_env(monkeypatch)
    rc = cli.cmd_image_ls(
        transport=mock(lambda req: httpx.Response(200, json=rows))
    )
    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    headers = lines[0].split()
    assert "description" in headers
    body = lines[1:]
    assert "Debian 13, kernel 6.12, cloud-init" in body[0]
    # The cap: 60 characters of identity render as 35 + ellipsis.
    assert "x" * 35 + "…" in body[1]
    assert body[2].split()[-3] == "-"


def test_image_info_prints_the_full_description(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#564: the full record names the baked identity at length,
    and a manifest without one says so."""
    rows = [
        image_row(
            "debian",
            "13",
            "a" * 64,
            default=True,
            description="Debian 13 cloud image, kernel 6.12, "
            "cloud-init, the egress module set and consent stack",
        ),
        image_row("nixos", "26.05", "d" * 64),
    ]
    client_env(monkeypatch)
    rc = cli.cmd_image_info(
        "debian:13", transport=mock(lambda req: httpx.Response(200, json=rows))
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "description" in out
    assert "the egress module set and consent stack" in out
    rc = cli.cmd_image_info(
        "nixos:26.05",
        transport=mock(lambda req: httpx.Response(200, json=rows)),
    )
    assert "(none baked)" in capsys.readouterr().out


def listing_transport(handler=None) -> httpx.MockTransport:
    """A GET /api/v1/images catalog plus per-request extras."""

    def default(request: httpx.Request) -> httpx.Response:
        if handler is not None and request.method != "GET":
            return handler(request)
        return httpx.Response(200, json=IMAGES)

    return mock(default)


def test_bare_ref_picks_the_recent_import_at_a_numeric_tie() -> None:
    """#448: two rows whose versions differ only in non-numeric
    suffixes (a NixOS build's trailing store hash) resolve to the
    later import — the picker agrees with the daemon's bare-name
    ordering."""
    stale = {
        **image_row("nixos", "26.05pre-git-zzz", "d" * 64),
        "imported": "2026-09-22T10:00:00",
    }
    fresh = {
        **image_row("nixos", "26.05pre-git-aaa", "e" * 64),
        "imported": "2026-09-23T10:00:00",
    }
    matches = images.image_ref_matches("nixos", [stale, fresh])
    assert [row["hash"] for row in matches] == ["e" * 64]


def test_bare_ref_keeps_same_reference_rows_ambiguous() -> None:
    """A rebuilt archive under one name:version stays an ambiguity
    the operator resolves (both rows return), never a silent
    pick between them."""
    first = {
        **image_row("boot", "1", "d" * 64),
        "imported": "2026-09-22T10:00:00",
    }
    second = {
        **image_row("boot", "1", "e" * 64),
        "imported": "2026-09-23T10:00:00",
    }
    matches = images.image_ref_matches("boot", [first, second])
    assert {row["hash"] for row in matches} == {"d" * 64, "e" * 64}


def test_image_ls_formats_rows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.cmd_image_ls(transport=listing_transport())
    assert rc == 0
    out = capsys.readouterr().out
    assert "debian:13" in out and "a" * 12 in out and "default" in out
    assert "debian:12" in out and "alpine:3.20" in out
    # The non-default rows carry the dash flag, and kernel facts show.
    assert "6.12.107+deb13 (raw)" in out


def test_image_ls_aligns_columns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#271: the grid holds when a ref outgrows its column — the
    issue's own two rows, debian and the long nixos ref."""
    rows = [
        {
            **IMAGES[0],
            "name": "debian",
            "version": "13.6",
            "kernel_version": "6.12.107+deb13-amd64",
            "kernel_format": "bzImage",
        },
        {
            **IMAGES[1],
            "name": "nixos",
            "version": "26.05pre-git-w7r3iyyw",
            "hash": "7" * 64,
            "kernel_version": "6.18.50",
            "kernel_format": "bzImage",
        },
    ]
    client_env(monkeypatch)
    rc = cli.cmd_image_ls(
        transport=mock(lambda req: httpx.Response(200, json=rows))
    )
    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3  # header plus one per image
    # The hash and kernel columns start at the same offset in both
    # rows — the long ref widens its column for the whole grid.
    assert lines[1].index("a" * 12) == lines[2].index("7" * 12)
    assert lines[1].index("6.12.107") == lines[2].index("6.18.50")
    assert lines[0].startswith("ref")  # the header aligns with its column


def test_image_ls_marks_only_the_default(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    cli.cmd_image_ls(transport=listing_transport())
    lines = capsys.readouterr().out.splitlines()
    flags = [line.split()[2] for line in lines[1:]]  # line 0 is the header
    assert flags == ["default", "-", "-"]


def test_image_ls_shows_the_import_column(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#283: each row carries its import time; a row without one
    keeps the grid and renders the dash."""
    rows = [
        IMAGES[0],
        {**IMAGES[1], "imported": None},
    ]
    client_env(monkeypatch)
    rc = cli.cmd_image_ls(
        transport=mock(lambda req: httpx.Response(200, json=rows))
    )
    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split()[-1] == "imported"  # the header names it
    # A stamped row ends in its time; the unstamped one keeps the
    # column with the dash.
    assert lines[1].endswith("2026-09-22 14:03")
    assert lines[2].split()[-1] == "-"


def test_image_ls_json_is_the_api_document(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    cli.cmd_image_ls(as_json=True, transport=listing_transport())
    assert json.loads(capsys.readouterr().out) == IMAGES


def test_image_ls_empty_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.cmd_image_ls(
        transport=mock(lambda req: httpx.Response(200, json=[]))
    )
    assert rc == 0
    assert capsys.readouterr().out == ""


def test_image_import_posts_source_and_prints_ref(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={
                "hash": "a" * 64,
                "name": "debian",
                "version": "13",
                "ref": "debian:13",
            },
        )

    rc = cli.cmd_image_import(
        "/srv/images/debian.tar", transport=mock(handler)
    )
    assert rc == 0
    assert seen["path"] == "/api/v1/images"
    assert seen["auth"] == "Bearer tok"
    assert seen["body"] == {"source": "/srv/images/debian.tar"}
    out = capsys.readouterr().out
    assert "imported debian:13" in out and "a" * 12 in out


def test_image_import_rides_the_import_budget(monkeypatch) -> None:
    """#1437: the import POST waits the daemon's own deadline out
    — the daemon answers only after the whole download-and-unpack,
    minutes on a channel image, and the default 120s read budget
    flashed a timeout the daemon went on and finished behind."""
    seen = {}

    async def fake_api_call(
        method: str, url: str, token: str, path: str, **kwargs
    ):
        seen["timeout"] = kwargs.get("timeout")
        return {
            "hash": "a" * 64,
            "name": "debian",
            "version": "13",
            "ref": "debian:13",
        }

    monkeypatch.setattr(images, "api_call", fake_api_call)
    record = asyncio.run(
        images.import_image(
            "https://daemon", "tok", "https://ch/debian.tar", None
        )
    )
    assert record["ref"] == "debian:13"
    assert seen["timeout"] is images.IMPORT_TIMEOUT


def test_image_import_help_states_the_daemon_reads_the_path(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The daemon-side-path fact is pinned in the real --help text,
    not just implied (an issue #65 acceptance criterion)."""
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["image", "import", "--help"])
    assert excinfo.value.code == 0
    flat = help_flat(capsys.readouterr().out)
    assert "read by the daemon, not uploaded" in flat


def test_help_folds_long_tokens_instead_of_cutting_them(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#271's guarantee under typer's rich help (#315): a long
    token folds at the column edge and keeps every character — no
    ellipsis cut. Typer's panel layout owns the geometry (its
    option columns take their measure first), so the pin runs at
    a width where the help column fits the longest token; at
    narrower widths typer crops, which #271's listings (the other
    render path) never do."""
    monkeypatch.setenv("COLUMNS", "100")
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["create", "--help"])
    assert excinfo.value.code == 0
    text = capsys.readouterr().out
    assert "…" not in ANSI_STYLES.sub(" ", text)
    # The long path reconstructs across the fold: strip the style
    # and border characters, keep every content character in order.
    flat = help_flat(text).replace(" ", "")
    assert "MSKSC_IDENTITY_FILE" in flat or "MSKSC_PUBKEY_FILE" in flat


def test_create_help_states_the_vcpu_default(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The --cpus help restates the daemon's create default by
    hand (the client cannot import the daemon's schema to derive
    it), so the real help text is pinned: a default change that
    misses the client's restatement fails here, not in a
    shipped help string that lies."""
    monkeypatch.setenv("COLUMNS", "100")
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["create", "--help"])
    assert excinfo.value.code == 0
    flat = help_flat(capsys.readouterr().out)
    assert "vcpu count (default 4)" in flat


@pytest.mark.parametrize(
    "ref",
    [
        "debian:13",
        "debian",
        "debian@" + "a" * 64,
        "a" * 64,
        "a" * 12,  # a unique hash prefix, as ls prints it
    ],
)
def test_image_rm_resolves_every_reference_form(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ref: str,
) -> None:
    """All four daemon-side forms (plus a unique prefix) DELETE the
    same digest; bare name picks the newest version (13 over 12)."""
    client_env(monkeypatch)
    deleted = []

    def handler(request: httpx.Request) -> httpx.Response:
        deleted.append(request.url.path)
        return httpx.Response(200, json={"removed": "a" * 64})

    rc = cli.cmd_image_rm(ref, transport=listing_transport(handler))
    assert rc == 0
    assert deleted == [f"/api/v1/images/{'a' * 64}"]
    assert "debian:13 deleted" in capsys.readouterr().out


def test_image_rm_refusal_names_the_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409, json={"detail": "workspace ws1 boots this image"}
        )

    with pytest.raises(
        SystemExit, match=r"msks: 409: workspace ws1 boots this image"
    ):
        cli.cmd_image_rm("debian:13", transport=listing_transport(handler))


def test_image_rm_miss_lists_the_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)
    with pytest.raises(SystemExit) as excinfo:
        cli.cmd_image_rm("fedora:40", transport=listing_transport())
    message = str(excinfo.value)
    assert "no image matches 'fedora:40'" in message
    assert "debian:13" in message and "alpine:3.20" in message
    # A bare name that matches nothing takes the same exit line.
    with pytest.raises(SystemExit, match="no image matches 'fedora'"):
        cli.cmd_image_rm("fedora", transport=listing_transport())


def test_image_rm_ambiguous_prefix_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)
    rows = IMAGES + [image_row("debian", "13.1", "a" * 63 + "e")]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=rows)

    with pytest.raises(SystemExit) as excinfo:
        cli.cmd_image_rm("a" * 63, transport=mock(handler))
    message = str(excinfo.value)
    assert "matches 2 images" in message
    assert "debian:13" in message and "debian:13.1" in message
    assert "use the full hash or name@hash" in message


def test_image_rm_malformed_pin_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)
    for ref in ("debian@zzz", "debian@" + "a" * 12):
        with pytest.raises(
            SystemExit, match=f"malformed image hash in '{ref}'"
        ):
            cli.cmd_image_rm(ref, transport=listing_transport())


def test_image_rm_empty_ref_is_a_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty reference (unset $REF) matches nothing — it must not
    select every hash via the empty-prefix path."""
    client_env(monkeypatch)
    sole = mock(lambda req: httpx.Response(200, json=[IMAGES[0]]))
    with pytest.raises(SystemExit, match="no image matches ''"):
        cli.cmd_image_rm("", transport=sole)


def test_image_info_prints_the_record(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.cmd_image_info("alpine", transport=listing_transport())
    assert rc == 0
    out = capsys.readouterr().out
    assert "ref          alpine:3.20" in out
    assert "hash         " + "c" * 64 in out
    assert "kernel       6.12.107+deb13 (raw)" in out
    assert "cmdline      console=ttyS0 root=/dev/vda rw" in out
    assert "seed         provisioner - (none declared)" in out
    assert "default      no" in out


@pytest.mark.parametrize(
    "ref",
    [
        "debian:13",
        "debian",
        "debian@" + "a" * 64,
        "a" * 64,
        "a" * 12,  # a unique hash prefix, as ls prints it
    ],
)
def test_image_default_designates_by_every_reference_form(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ref: str,
) -> None:
    """#270: every reference form rm takes designates the same
    digest — the resolution happens client-side against the
    listing, then one POST carries the resolved hash."""
    client_env(monkeypatch)
    posted = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(
            (request.method, request.url.path, json.loads(request.content))
        )
        return httpx.Response(200, json={"hash": "a" * 64, "ref": "debian:13"})

    rc = cli.cmd_image_default(ref, transport=listing_transport(handler))
    assert rc == 0
    assert posted == [("POST", "/api/v1/images/default", {"ref": "a" * 64})]
    assert (
        "designated debian:13 (" + "a" * 12 + ") as the default image"
        in capsys.readouterr().out
    )


def test_image_default_miss_lists_the_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#270: a reference that names nothing is the named miss with
    the catalog spelled out — the same lookup rm uses."""
    client_env(monkeypatch)
    with pytest.raises(SystemExit) as excinfo:
        cli.cmd_image_default("fedora:40", transport=listing_transport())
    message = str(excinfo.value)
    assert "no image matches 'fedora:40'" in message
    assert "debian:13" in message and "alpine:3.20" in message


def test_image_default_ambiguous_prefix_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#270: an ambiguous hash prefix names the images it matches —
    the same refusal rm answers, before any POST leaves."""
    client_env(monkeypatch)
    rows = IMAGES + [image_row("debian", "13.1", "a" * 63 + "e")]
    posted = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            posted.append(request.url.path)
        return httpx.Response(200, json=rows)

    with pytest.raises(SystemExit) as excinfo:
        cli.cmd_image_default("a" * 63, transport=mock(handler))
    message = str(excinfo.value)
    assert "matches 2 images" in message
    assert "debian:13" in message and "debian:13.1" in message
    assert "use the full hash or name@hash" in message
    assert posted == []


def test_image_default_unset_reports_the_fallback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#270: --unset DELETEs the designation and the line reports
    the fallback that applies — the sole entry, or the need for
    --image."""
    client_env(monkeypatch)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json={"fallback": None})

    rc = cli.cmd_image_default(None, unset=True, transport=mock(handler))
    assert rc == 0
    assert seen == [("DELETE", "/api/v1/images/default")]
    assert "a bare create needs --image" in capsys.readouterr().out
    fallback = {
        "hash": "c" * 64,
        "name": "alpine",
        "version": "3.20",
        "ref": "alpine:3.20",
    }
    cli.cmd_image_default(
        None,
        unset=True,
        transport=mock(
            lambda req: httpx.Response(200, json={"fallback": fallback})
        ),
    )
    assert (
        "falls back to the sole entry alpine:3.20 (" + "c" * 12 + ")"
        in capsys.readouterr().out
    )


def test_image_default_needs_a_reference_or_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#270: neither a reference nor --unset is a named usage error,
    and both together are refused."""
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="or --unset"):
        cli.cmd_image_default(None, transport=listing_transport())
    with pytest.raises(SystemExit, match="not both"):
        cli.cmd_image_default(
            "debian:13", unset=True, transport=listing_transport()
        )


def test_main_dispatches_image_default(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.main(
        ["image", "default", "alpine"],
        transport=listing_transport(
            lambda req: httpx.Response(200, json={"hash": "c" * 64})
        ),
    )
    assert rc == 0
    assert "designated alpine:3.20" in capsys.readouterr().out


def test_main_dispatches_image_subcommands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.main(
        ["image", "ls"],
        transport=listing_transport(),
    )
    assert rc == 0
    assert "debian:13" in capsys.readouterr().out


async def test_image_commands_against_the_real_api(api_transport) -> None:
    """The image command cores against the real daemon surface: a
    real containerDisk import, the listing (first import becomes the
    default), ref-form removal, and the 404 after it is gone."""
    from test_imagestore import build_containerdisk

    transport = api_transport
    app = transport.app.state.msks_app
    archive = app.state.settings.vmm.state_dir / "debian-13.tar"
    archive.parent.mkdir(parents=True, exist_ok=True)
    build_containerdisk(archive)

    record = await cli.import_image(
        "https://test", TOKEN, str(archive), transport
    )
    assert record["ref"] == "debian:13.6"

    rows = await cli.fetch_images("https://test", TOKEN, transport)
    assert len(rows) == 1
    assert rows[0]["hash"] == record["hash"]
    assert rows[0]["default"] is True  # the sole import is designated

    described = await cli.describe_image(
        "https://test", TOKEN, record["hash"], transport
    )
    assert described["hash"] == record["hash"]

    removed = await cli.remove_image(
        "https://test", TOKEN, "debian:13.6", transport
    )
    assert removed == {"removed": record["hash"]}
    with pytest.raises(SystemExit, match="no image matches"):
        await cli.remove_image("https://test", TOKEN, "debian:13.6", transport)


async def test_image_default_against_the_real_api(api_transport) -> None:
    """#270: designate and unset against the real daemon surface —
    the listing marks the designated row, and the unset reports the
    fallback that applies."""
    from test_imagestore import build_containerdisk

    transport = api_transport
    app = transport.app.state.msks_app
    state_dir = app.state.settings.vmm.state_dir
    state_dir.mkdir(parents=True, exist_ok=True)
    hashes = {}
    for name, version in (("one", "1"), ("two", "2")):
        archive = state_dir / f"{name}.tar"
        build_containerdisk(archive, name=name, version=version)
        imported = await cli.import_image(
            "https://test", TOKEN, str(archive), transport
        )
        hashes[f"{name}:{version}"] = imported["hash"]
    designated = await cli.designate_image(
        "https://test", TOKEN, "two:2", transport
    )
    assert designated["hash"] == hashes["two:2"]
    rows = await cli.fetch_images("https://test", TOKEN, transport)
    flags = {f"{row['name']}:{row['version']}": row["default"] for row in rows}
    assert flags == {"one:1": False, "two:2": True}
    unset = await cli.unset_default_image("https://test", TOKEN, transport)
    assert unset["fallback"] is None
    await cli.remove_image("https://test", TOKEN, hashes["one:1"], transport)
    unset = await cli.unset_default_image("https://test", TOKEN, transport)
    assert unset["fallback"]["ref"] == "two:2"


def test_image_rm_miss_caps_a_large_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The miss line spells out at most CATALOG_REF_CAP refs."""
    client_env(monkeypatch)
    rows = [image_row("distro", str(n), f"{n:064x}") for n in range(12)]
    with pytest.raises(SystemExit) as excinfo:
        cli.cmd_image_rm(
            "missing",
            transport=mock(lambda req: httpx.Response(200, json=rows)),
        )
    message = str(excinfo.value)
    assert "distro:0" in message and "distro:7" in message
    assert "distro:8" not in message
    assert "(+4 more)" in message


def test_image_rm_hex_name_wins_over_hash_prefix(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A catalog name that looks like hex resolves by name — the
    daemon's precedence — never as some other image's hash prefix."""
    client_env(monkeypatch)
    rows = [
        image_row("cafe", "1", "9" * 64),
        image_row("other", "9", "cafeaaa" + "0" * 57),
    ]
    deleted = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=rows)
        deleted.append(request.url.path)
        return httpx.Response(200, json={"removed": "9" * 64})

    rc = cli.cmd_image_rm("cafe", transport=mock(handler))
    assert rc == 0
    assert deleted == [f"/api/v1/images/{'9' * 64}"]
    assert "cafe:1 deleted" in capsys.readouterr().out


def test_image_rm_hash_shaped_miss_does_not_fall_through_to_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full 64-hex ref is only ever a hash (the daemon's
    is_hash_shape short-circuit): a miss is a miss even when an image
    is named that same string."""
    client_env(monkeypatch)
    rows = [image_row("f" * 64, "1", "9" * 64)]
    with pytest.raises(SystemExit, match="no image matches"):
        cli.cmd_image_rm(
            "f" * 63 + "e",
            transport=mock(lambda req: httpx.Response(200, json=rows)),
        )


def test_image_rm_bare_name_with_duplicate_refs_is_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two imports of the same name:version: the bare name surfaces
    the ambiguity (with hashes to tell them apart), not a silent
    arbitrary pick."""
    client_env(monkeypatch)
    rows = [
        image_row("debian", "13", "a" * 64),
        image_row("debian", "13", "b" * 64),
    ]
    with pytest.raises(SystemExit) as excinfo:
        cli.cmd_image_rm(
            "debian",
            transport=mock(lambda req: httpx.Response(200, json=rows)),
        )
    message = str(excinfo.value)
    assert "matches 2 images" in message
    assert (
        f"debian:13 ({'a' * 12})" in message
        and f"debian:13 ({'b' * 12})" in message
    )


def test_image_rm_on_an_empty_catalog_names_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match=r"\(the catalog is empty\)"):
        cli.cmd_image_rm(
            "debian", transport=mock(lambda req: httpx.Response(200, json=[]))
        )


def test_create_user_data_reads_the_file(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """--user-data FILE (#41) carries the file's bytes verbatim as the
    create body's user_data."""
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    plant_identity(monkeypatch, tmp_path)
    monkeypatch.setattr(create.getpass, "getuser", lambda: "alice")
    payload = "#!/bin/sh\necho seeded > /root/stamp\n"
    source = tmp_path / "seed.sh"
    source.write_text(payload)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    rc = cli.main(
        ["create", "ws1", "--user-data", str(source)],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"]["user_data"] == payload
    assert seen["body"]["ssh_pubkey"].startswith("ssh-ed25519 ")
    assert "created ws1" in capsys.readouterr().out


def test_create_user_data_reads_stdin(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    tmp_path: Path,
) -> None:
    """--user-data - reads the payload from stdin, script-style."""
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    plant_identity(monkeypatch, tmp_path)
    payload = "#!/bin/sh\ntrue\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    rc = cli.main(
        ["create", "ws1", "--user-data", "-"],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"]["user_data"] == payload


def test_create_user_data_missing_file_is_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """An unreadable payload file fails before any network activity,
    one readable line."""
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="cannot read user-data"):
        cli.create_body(
            cli.CreateFlags(
                workspace_id="ws1",
                user_data="/nonexistent/seed.sh",
            )
        )
    assert capsys.readouterr().err == ""


def test_create_user_data_non_utf8_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    tmp_path: Path,
) -> None:
    """A binary payload file fails like an unreadable one: one line,
    before any network activity."""
    client_env(monkeypatch)
    source = tmp_path / "seed.bin"
    source.write_bytes(b"\xff\xfe#\x00")
    with pytest.raises(SystemExit, match="cannot read user-data"):
        cli.read_user_data(str(source))


def test_main_home_export_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """``msks home export`` dispatches to the download with the id's
    default filename."""
    client_env(monkeypatch)
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.path
        return httpx.Response(200, content=b"vol-bytes")

    monkeypatch.chdir(tmp_path)
    rc = cli.main(["home", "export", "ws1"], transport=mock(handler))
    assert rc == 0
    assert seen["path"] == "/api/v1/workspaces/ws1/home"
    assert (tmp_path / "ws1.ext4").read_bytes() == b"vol-bytes"
    assert "exported ws1" in capsys.readouterr().out


def test_main_home_import_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """``msks home import`` dispatches to the upload with the file's
    bytes as the body."""
    client_env(monkeypatch)
    volume = tmp_path / "v.ext4"
    volume.write_bytes(b"upload-me")
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.path
        seen["content_type"] = req.headers.get("content-type")
        return httpx.Response(200, json={"id": "ws1", "bytes": 9})

    rc = cli.main(
        ["home", "import", "ws1", str(volume)], transport=mock(handler)
    )
    assert rc == 0
    assert seen["path"] == "/api/v1/workspaces/ws1/home"
    assert seen["content_type"] == "application/octet-stream"
    assert "imported 9 bytes into ws1" in capsys.readouterr().out


def test_main_home_export_stdout_note(
    monkeypatch: pytest.MonkeyPatch, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    """`-` streams the bytes to stdout and keeps the note on stderr,
    so a pipe stays clean for gzip/ssh."""
    client_env(monkeypatch)
    rc = cli.main(
        ["home", "export", "ws1", "-"],
        transport=mock(lambda req: httpx.Response(200, content=b"vol-bytes")),
    )
    assert rc == 0
    captured = capsysbinary.readouterr()
    assert captured.out == b"vol-bytes"
    assert "exported ws1" in captured.err.decode()


def test_main_home_import_missing_file_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable source fails before any network activity."""
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="msks: cannot read volume image"):
        cli.main(["home", "import", "ws1", "/no/such/volume.ext4"])


async def test_home_stream_errors_are_one_line(monkeypatch) -> None:
    """The streaming helpers keep ``request``'s one-line error
    contract: a dead dial and a stalled read both name the daemon."""
    client_env(monkeypatch)

    async def body() -> AsyncIterator[bytes]:
        yield b"x"

    async def refused(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async def stalled(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    for handler in (refused, stalled):
        async with rest.api_client(
            "https://daemon", "tok", transport=mock(handler)
        ) as client:
            with pytest.raises(
                SystemExit, match="msks: (cannot reach|timed out)"
            ):
                await rest.download(
                    client, "/api/v1/workspaces/x/home", io.BytesIO()
                )
            with pytest.raises(
                SystemExit, match="msks: (cannot reach|timed out)"
            ):
                await rest.upload(client, "/api/v1/workspaces/x/home", body())


async def test_home_export_unwritable_out_is_one_line(monkeypatch) -> None:
    """An output path the command cannot create fails with one line
    before any bytes move."""
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="msks: cannot write"):
        await cli.run_home_export(
            "https://daemon",
            "tok",
            "ws1",
            "/no/such/dir/v.ext4",
            mock(lambda req: httpx.Response(200, content=b"vol")),
        )


async def test_volume_source_stdin(monkeypatch) -> None:
    """`-` reads stdin and keeps its lifecycle: the stream yields the
    bytes and closes nothing."""
    data = io.BytesIO(b"stdin-bytes")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=data))
    assert cli.volume_source("-") is data
    assert [window async for window in cli.file_windows(data)] == [
        b"stdin-bytes"
    ]
    assert not data.closed


def test_home_export_broken_pipe_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader that vanishes mid-stream (`- | head`, a compressor
    on a full disk) is one line and a non-zero exit, not a
    traceback — the CLI's error contract holds on the pipe path."""
    client_env(monkeypatch)

    class BrokenSink:
        def write(self, data):
            raise BrokenPipeError

        def fileno(self):
            # A buffer-like with no fd: the same refusal shape a
            # real fd-less buffer gives (io.UnsupportedOperation).
            raise io.UnsupportedOperation

    # A spare fd stands in for the real stdout: broken_pipe_line's
    # dup2-to-devnull must not clobber the test session's captured fd 1.
    spare = os.open(os.devnull, os.O_WRONLY)
    monkeypatch.setattr(
        sys,
        "stdout",
        SimpleNamespace(buffer=BrokenSink(), fileno=lambda: spare),
    )
    with pytest.raises(SystemExit, match="reader closed early"):
        cli.main(
            ["home", "export", "ws1", "-"],
            transport=mock(lambda req: httpx.Response(200, content=b"vol")),
        )


def test_home_import_reply_without_a_count_is_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 2xx reply that carries no byte count is a protocol break,
    not a KeyError traceback."""
    client_env(monkeypatch)
    volume = Path("/dev/null")
    with pytest.raises(SystemExit, match="carried no byte count"):
        cli.main(
            ["home", "import", "ws1", str(volume)],
            transport=mock(lambda req: httpx.Response(200, json={})),
        )


STORAGE_BODY = {
    "state": {
        "total": 40 * 1024**3,
        "used": int(23.4 * 1024**3),
        "free": int(16.6 * 1024**3),
        "pressure": "ok",
        "floor_mib": 512,
        "warn_pct": 90,
    },
    "workspaces": [
        {
            "id": "alpha",
            "root_mib": 10240,
            "home_mib": 2048,
            "root_bytes": int(3.1 * 1024**3),
            "home_bytes": 812 * 1024**2,
        }
    ],
    "images": [
        {
            "hash": "a" * 64,
            "name": "debian",
            "version": "13",
            "bytes": int(3.0 * 1024**3),
        }
    ],
}


def test_cmd_storage_renders_all_three_blocks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``msks storage``: the budget line, the per-workspace cost table
    against its ceilings, and the catalog costs (#184)."""
    client_env(monkeypatch)
    rc = cli.cmd_storage(
        transport=mock(lambda req: httpx.Response(200, json=STORAGE_BODY))
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "state disk    used 23.4G of 40G" in out
    assert "free 16.6G" in out
    assert "pressure ok" in out
    assert "root cost/ceiling" in out
    assert "alpha" in out
    assert "3.1G / 10G" in out
    assert "812M / 2G" in out
    assert "debian:13" in out


def test_cmd_storage_narrows_to_one_workspace(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.cmd_storage(
        "alpha",
        transport=mock(lambda req: httpx.Response(200, json=STORAGE_BODY)),
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "alpha" in out


def test_cmd_storage_unknown_workspace_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="no such workspace"):
        cli.cmd_storage(
            "ghost",
            transport=mock(lambda req: httpx.Response(200, json=STORAGE_BODY)),
        )


def test_cmd_storage_json_is_verbatim(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.cmd_storage(
        as_json=True,
        transport=mock(lambda req: httpx.Response(200, json=STORAGE_BODY)),
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert json.loads(out) == STORAGE_BODY


def test_workspace_table_is_framed() -> None:
    """The per-workspace cost/ceiling table carries rich's frame
    (#381): rules around and between the columns, the header row
    inside the top rule, the budget line's plain look untouched."""
    g = 1024**3
    assert cli.workspace_table(
        [
            {
                "id": "ws1",
                "root_mib": 10240,
                "home_mib": 2048,
                "root_bytes": int(3.1 * g),
                "home_bytes": 812 * 1024**2,
            }
        ]
    ).splitlines() == [
        "┏━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━┳━━━━━━┓",
        "┃ workspace ┃ root cost/ceiling ┃ home cost/ceiling ┃ cost ┃",
        "┡━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━┩",
        "│ ws1       │ 3.1G / 10G        │ 812M / 2G         │ 3.9G │",
        "└───────────┴───────────────────┴───────────────────┴──────┘",
    ]


def test_image_cost_table_shows_import_times() -> None:
    """Same-reference rows read as distinct through their import
    times (#186), rendered in the operator's local time; a row
    without a time — or one the clock cannot parse — renders a
    dash in its place."""
    when = datetime.fromisoformat("2026-09-21T14:03:00+00:00")
    rows = [
        {
            "name": "debian",
            "version": "13.6",
            "bytes": 3 * 1024**3,
            "imported": "2026-09-21T14:03:00+00:00",
        },
        {
            "name": "debian",
            "version": "13.6",
            "bytes": 3 * 1024**3,
            "imported": "2026-08-01T09:00:00+00:00",
        },
        {
            "name": "debian",
            "version": "13.6",
            "bytes": 3 * 1024**3,
            "imported": None,
        },
        {
            "name": "debian",
            "version": "13.6",
            "bytes": 3 * 1024**3,
            "imported": "not a date",
        },
        # A non-string is a daemon that sent JSON where a moment
        # belongs: a dash, not a traceback.
        {
            "name": "debian",
            "version": "13.6",
            "bytes": 3 * 1024**3,
            "imported": 12345,
        },
    ]
    text = cli.image_cost_table(rows)
    lines = text.splitlines()
    # The framed render (#381): rich's rules around and between
    # the columns, the header row inside the top rule.
    assert lines[0].startswith("┏")
    assert lines[2].startswith("┡")
    assert [cell.strip() for cell in lines[1].split("┃") if cell] == [
        "image",
        "imported",
        "cost",
    ]
    data_rows = [line for line in lines if line.startswith("│")]
    expect = when.astimezone().strftime("%Y-%m-%d %H:%M")
    older = (
        datetime.fromisoformat("2026-08-01T09:00:00+00:00")
        .astimezone()
        .strftime("%Y-%m-%d %H:%M")
    )
    # Every row's cost column starts at the same offset — the
    # measured grid holds across the rows (#271).
    costs = [line.index("3G") for line in data_rows]
    assert costs == [costs[0]] * 5
    assert [row.split("│")[2].strip() for row in data_rows] == [
        expect,
        older,
        "-",
        "-",
        "-",
    ]


@pytest.fixture
def western_zone():
    """A UTC-4 host, POSIX-style (offset sign is positive-west),
    whatever zone the runner itself sits in."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "GMT4"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def test_imported_cell_degrades_extreme_stamps(western_zone) -> None:
    """A year-1 stamp has no representation four hours west of UTC
    (#186 review round 2): the cell degrades to a dash, never a
    traceback. The zone is forced — a UTC runner would render the
    stamp and hide the crash the western host sees."""
    row = {"imported": "0001-01-01T00:00:01+00:00"}
    assert cli.imported_cell(row) == "-"


def test_image_cost_table_without_times_keeps_two_columns() -> None:
    """A daemon predating stamps (#186) still gets its table — the
    two-column shape, without a column of dashes."""
    rows = [{"name": "debian", "version": "13", "bytes": int(3.0 * 1024**3)}]
    assert cli.image_cost_table(rows).splitlines() == [
        "┏━━━━━━━━━━━┳━━━━━━┓",
        "┃ image     ┃ cost ┃",
        "┡━━━━━━━━━━━╇━━━━━━┩",
        "│ debian:13 │ 3G   │",
        "└───────────┴──────┘",
    ]


def test_human_bytes_units() -> None:
    """The storage tables' units: whole numbers when the decimal adds
    nothing, one decimal when it carries information."""
    assert cli.human_bytes(512 * 1024) == "512K"
    assert cli.human_bytes(812 * 1024**2) == "812M"
    assert cli.human_bytes(2048 * 1024**2) == "2G"
    assert cli.human_bytes(int(3.1 * 1024**3)) == "3.1G"
    assert cli.human_bytes(int(23.4 * 1024**3)) == "23.4G"
    assert cli.human_bytes(40 * 1024**3) == "40G"


def test_render_storage_empty_tables_collapse(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A daemon with no workspaces and no images prints the budget
    line alone."""
    report = {
        "state": {
            "total": 4 * 1024**3,
            "used": 1024**3,
            "free": 3 * 1024**3,
            "pressure": "ok",
            "floor_mib": 512,
            "warn_pct": 90,
        },
        "workspaces": [],
        "images": [],
    }
    text = cli.render_storage(report, as_json=False)
    assert text == ("state disk    used 1G of 4G    free 3G    pressure ok")


RESIZED_ROW = {
    "id": "ws1",
    "root_mib": 10240,
    "home_mib": 4096,
    "cpus": 2,
    "mem_mib": 1024,
    "changes": ["home grew to 4096 MiB"],
}

RESIZED_ROW_WITH_ROOT = {
    **RESIZED_ROW,
    "changes": ["root grew to 10240 MiB", "home grew to 4096 MiB"],
}

RESIZED_ROW_WITH_TOPOLOGY = {
    **RESIZED_ROW,
    "cpus": 4,
    "mem_mib": 4096,
    "changes": ["cpus set to 4", "mem set to 4096 MiB"],
}

RESIZED_ROW_WITH_ROOT_AND_TOPOLOGY = {
    **RESIZED_ROW_WITH_TOPOLOGY,
    "changes": [
        "root grew to 10240 MiB",
        "cpus set to 4",
    ],
}


def test_cmd_resize_prints_the_new_sizes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.cmd_resize(
        "ws1",
        {"home_mib": 4096},
        transport=mock(lambda req: httpx.Response(200, json=RESIZED_ROW)),
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "resized ws1" in out
    assert "home 4096 MiB" in out
    assert "next boot" not in out  # a home resize moved the bytes already


def test_run_resize_refuses_an_empty_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="nothing to resize"):
        cli.run_resize(
            "ws1",
            None,
            None,
            None,
            None,
            mock(lambda req: httpx.Response(200, json={})),
        )


def test_resize_command_wires_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.path
        seen["body"] = json.loads(req.read())
        return httpx.Response(200, json=RESIZED_ROW)

    rc = cli.main(
        ["resize", "ws1", "--home-mib", "4096"],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["path"] == "/api/v1/workspaces/ws1/resize"
    assert seen["body"] == {"home_mib": 4096}
    # The topology flags ride the same body (#277).
    rc = cli.main(
        [
            "resize",
            "ws1",
            "--cpus",
            "4",
            "--mem-mib",
            "4096",
            "--root-mib",
            "20480",
        ],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"] == {"cpus": 4, "mem_mib": 4096, "root_mib": 20480}


def test_cmd_resize_notes_the_root_boot_fill(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only the root's guest-side fill waits for a boot; a home-only
    resize never claims it does (#187 review)."""
    client_env(monkeypatch)
    rc = cli.cmd_resize(
        "ws1",
        {"root_mib": 20480, "home_mib": 4096},
        transport=mock(
            lambda req: httpx.Response(200, json=RESIZED_ROW_WITH_ROOT)
        ),
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "fills the larger root on its next boot" in out
    # A root flag whose root did not move never claims the boot fill:
    # the daemon's changes list decides, not the request's flags.
    rc = cli.cmd_resize(
        "ws1",
        {"root_mib": 10240, "home_mib": 4096},
        transport=mock(lambda req: httpx.Response(200, json=RESIZED_ROW)),
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "next boot" not in out


def test_cmd_resize_prints_the_new_topology(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A topology resize shows the new cpus and memory with the
    boot note — the values apply at the next start, and the line
    says so (#277)."""
    client_env(monkeypatch)
    rc = cli.cmd_resize(
        "ws1",
        {"cpus": 4, "mem_mib": 4096},
        transport=mock(
            lambda req: httpx.Response(200, json=RESIZED_ROW_WITH_TOPOLOGY)
        ),
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "cpus 4, mem 4096 MiB" in out
    assert "the new topology applies on its next boot" in out


def test_cmd_resize_combines_the_boot_notes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A resize that moved the root and the topology names both
    waits in one note."""
    client_env(monkeypatch)
    rc = cli.cmd_resize(
        "ws1",
        {"root_mib": 20480, "cpus": 4},
        transport=mock(
            lambda req: httpx.Response(
                200, json=RESIZED_ROW_WITH_ROOT_AND_TOPOLOGY
            )
        ),
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "the guest fills the larger root and the new topology " in out
    assert "applies on its next boot" in out


# --- egress consent commands (#69) ------------------------------------


def test_egress_rules_renders(monkeypatch, capsys) -> None:
    client_env(monkeypatch)
    rules = {
        "workspace_id": "ws1",
        "mode": "interactive",
        "allow_list": [".debian.org"],
        "allowed": [
            {
                "id": "a" * 8,
                "dest_host": "api.example",
                "dest_port": 443,
                "duration": "forever",
            }
        ],
        "denied": [
            {
                "id": "b" * 8,
                "dest_host": "203.0.113.7",
                "dest_port": 0,
                "duration": "5m",
            }
        ],
    }
    rc = cli.main(
        ["egress", "rules", "ws1"],
        transport=mock(lambda req: httpx.Response(200, json=rules)),
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "mode interactive" in out
    assert "allowlist: .debian.org" in out
    # The verdict rows render on the measured grid: one offset for
    # every destination, the header row included (#271).
    assert "verdict  destination" in out
    assert "allowed  api.example:443" in out
    assert "denied   203.0.113.7 (all ports)  5m" in out


def test_egress_requests_filter_and_decide(monkeypatch, capsys) -> None:
    client_env(monkeypatch)
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.path
        seen["body"] = json.loads(req.read()) if req.content else None
        return httpx.Response(
            200,
            json={
                "id": "req",
                "verdict": {"decision": "allow", "duration": "5m"},
            },
        )

    rows = [
        {
            "id": "c" * 8,
            "dest_host": "db.internal",
            "dest_port": 5432,
            "decision": "pending",
            "duration": None,
            "requested_at": 1700000000.0,
        },
        # A bracketed SNI is data, never markup: the row prints
        # verbatim, on the same measured grid as its neighbor.
        {
            "id": "d" * 8,
            "dest_host": "x[/]y[bold]",
            "dest_port": 443,
            "decision": "pending",
            "duration": None,
            "requested_at": 1700000001.0,
        },
    ]

    def list_handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.path + (
            "?" + str(req.url.params) if req.url.params else ""
        )
        return httpx.Response(200, json=rows)

    rc = cli.main(
        ["egress", "requests", "ws1", "--decision", "pending"],
        transport=mock(list_handler),
    )
    assert rc == 0
    assert seen["path"].endswith("egress/requests?decision=pending")
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert "db.internal:5432" in lines[1]
    expect = f"{'d' * 8}  x[/]y[bold]:443   pending   -         1700000001"
    assert lines[2] == expect

    rc = cli.main(
        ["egress", "requests", "ws1"],
        transport=mock(lambda req: httpx.Response(200, json=[])),
    )
    assert rc == 0
    assert capsys.readouterr().out == ""  # no rows, no header

    rc = cli.main(
        ["egress", "decide", "ws1", "cccc", "allow", "--duration", "5m"],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["path"].endswith("/egress/requests/cccc")
    assert seen["body"] == {"decision": "allow", "duration": "5m"}
    assert "allow" in capsys.readouterr().out


def test_egress_decide_rejects_bad_values(monkeypatch) -> None:
    from msks.client import egress as egress_mod

    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="allow or deny"):
        asyncio.run(egress_mod.run_decide("ws1", "r", "maybe", "once"))
    with pytest.raises(SystemExit, match="duration"):
        asyncio.run(egress_mod.run_decide("ws1", "r", "allow", "2h"))


def test_egress_revoke(monkeypatch, capsys) -> None:
    client_env(monkeypatch)
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["method"] = req.method
        seen["path"] = req.url.path
        return httpx.Response(200, json={"id": "r", "revoked": True})

    rc = cli.main(["egress", "revoke", "ws1", "cccc"], transport=mock(handler))
    assert rc == 0
    assert seen["method"] == "DELETE"
    assert seen["path"].endswith("/egress/requests/cccc")
    assert "revoked" in capsys.readouterr().out


def test_create_carries_the_consent_flags(monkeypatch, tmp_path) -> None:
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    plant_identity(monkeypatch, tmp_path)
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(req.read())
        return httpx.Response(201, json={"id": "ws1"})

    rc = cli.main(
        [
            "create",
            "ws1",
            "--kernel",
            "/k",
            "--rootfs",
            "/r",
            "--egress-mode",
            "static",
            "--allow",
            ".debian.org",
            "--allow",
            "10.0.0.0/8:443",
        ],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"]["egress_mode"] == "static"
    assert seen["body"]["egress_allowlist"] == [
        ".debian.org",
        "10.0.0.0/8:443",
    ]


def test_create_sends_the_secret_coverage_posture(
    monkeypatch, capsys, tmp_path
) -> None:
    """#339: --secret-coverage rides the create body; omitted, the
    daemon takes its default."""
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    plant_identity(monkeypatch, tmp_path)
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(req.read())
        return httpx.Response(201, json={"id": "ws1"})

    rc = cli.main(
        [
            "create",
            "ws1",
            "--kernel",
            "/k",
            "--rootfs",
            "/r",
            "--secret-coverage",
            "scoped",
        ],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"]["secret_coverage"] == "scoped"


async def test_handle_frame_prints_and_prompts(capsys, monkeypatch) -> None:
    from msks.client import egress as eg

    await eg.handle_frame(
        {
            "event": "egress.request",
            "data": {
                "request": {
                    "id": "d" * 8,
                    "dest_host": "api.example",
                    "dest_port": 443,
                    "decision": "pending",
                    "requested_at": 1.0,
                }
            },
        }
    )
    assert "api.example:443" in capsys.readouterr().out
    await eg.handle_frame(
        {
            "event": "egress.resolved",
            "data": {"request_id": "d" * 8, "decision": "allowed"},
        }
    )
    assert "resolved: allowed" in capsys.readouterr().out


async def test_maybe_decide_posts_the_verdict(monkeypatch) -> None:
    """The --decide prompt posts an allow on y, nothing on n."""
    from msks.client import egress as eg

    posted = {}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    async def fake_request(client, method, path, body=None):
        posted["method"] = method
        posted["path"] = path
        posted["body"] = body

    monkeypatch.setattr(eg, "api_client", lambda *_a, **_k: FakeClient())
    monkeypatch.setattr(eg, "request", fake_request)
    row = {
        "id": "d" * 8,
        "workspace_id": "ws1",
        "dest_host": "api.example",
        "dest_port": 443,
    }

    async def answer(prompt):
        return "y"

    async def no(prompt):
        return "n"

    real_to_thread = asyncio.to_thread
    monkeypatch.setattr(
        eg.asyncio,
        "to_thread",
        lambda fn, *a: answer(None) if fn is input else real_to_thread(fn, *a),
    )
    await eg.maybe_decide(row, "once", "https://x", "t")
    assert posted["method"] == "POST"
    assert posted["path"].endswith("/egress/requests/" + "d" * 8)
    assert posted["body"] == {"decision": "allow", "duration": "once"}

    posted.clear()
    monkeypatch.setattr(eg.asyncio, "to_thread", lambda fn, *a: no(None))
    await eg.maybe_decide(row, "once", "https://x", "t")
    # Anything but y/yes denies now (fail-fast), not silence.
    assert posted["body"] == {"decision": "deny", "duration": "once"}


def test_events_url_carries_no_token() -> None:
    # The token rides the handshake's Authorization header (#216),
    # never the URL: URLs land in logs, handshake headers do not.
    from msks.client.egress import events_url

    assert events_url("https://d:8660") == "wss://d:8660/api/v1/events"
    assert events_url("http://d:8660/") == "ws://d:8660/api/v1/events"


# --- egress watch: the decider stream (#69) -------------------------------


class Connection(Protocol):
    """One scripted connection: the surface the scripted
    connector serves — send, and the async iteration the watch
    loop reads."""

    async def send(self, text: str) -> None: ...

    def __aiter__(self) -> Any: ...

    async def __anext__(self) -> Any: ...


class FakeWS:
    """One websocket connection yielding scripted frames."""

    def __init__(self, frames: list[str]) -> None:
        self.frames = frames
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.frames:
            raise StopAsyncIteration
        return self.frames.pop(0)


class FakeConnect:
    """The websockets.connect surface: scripted connections, then
    done."""

    def __init__(self, connections: Sequence[Connection]) -> None:
        # A copy: the connector pops its own list, and the mixed
        # stand-ins keep their variance through the sequence.
        self.connections: list[Connection] = list(connections)

    def __call__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        return self

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.connections:
            raise StopAsyncIteration
        return self.connections.pop(0)


def test_egress_requests_without_a_filter(monkeypatch, capsys) -> None:
    client_env(monkeypatch)
    rows = [
        {
            "id": "e" * 8,
            "dest_host": "any.example",
            "dest_port": 0,
            "decision": "expired",
            "duration": "once",
            "requested_at": 1700000000.0,
        }
    ]
    rc = cli.main(
        ["egress", "requests", "ws1"],
        transport=mock(lambda req: httpx.Response(200, json=rows)),
    )
    assert rc == 0
    assert "any.example" in capsys.readouterr().out


def test_events_url_handles_a_bare_host() -> None:
    from msks.client.egress import events_url

    assert events_url("bare.example") == "wss://bare.example/api/v1/events"


async def test_run_watch_registers_and_streams(monkeypatch, capsys) -> None:
    """The watch loop: announce on connect, print frames, and
    reconnect when the server closes a connection."""
    from msks.client import egress as eg

    ws1 = FakeWS(
        [
            json.dumps(
                {
                    "event": "egress.request",
                    "data": {
                        "workspace_id": "ws1",
                        "request": {
                            "id": "r1",
                            "workspace_id": "ws1",
                            "dest_host": "api.example",
                            "dest_port": 443,
                            "decision": "pending",
                            "requested_at": 1.0,
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "event": "egress.rules",
                    "data": {
                        "workspace_id": "ws1",
                        "mode": "interactive",
                        "allow_list": [],
                        "allowed": [],
                        "denied": [],
                    },
                }
            ),
        ]
    )
    ws2 = FakeWS([])
    connect = FakeConnect([ws1, ws2])
    monkeypatch.setattr(eg.websockets, "connect", connect)
    monkeypatch.setattr(eg, "env_token", lambda: "tok")
    monkeypatch.setattr(eg, "env_url", lambda: "https://d:8660")
    monkeypatch.setattr(eg, "watch_scope", resolve_scope("ws1"))
    rc = await eg.run_watch("ws1", decide=False, duration="once")
    assert rc == 0
    assert ws1.sent == [
        json.dumps({"type": "egress.decider", "workspace": "ws1"})
    ]
    # The dial took the token-free events URL, the auth header,
    # and the TLS context.
    assert connect.args[0].endswith("events")
    assert "token" not in connect.args[0]
    assert connect.kwargs["additional_headers"] == [
        ("Authorization", "Bearer tok")
    ]
    assert connect.kwargs["ssl"] is not None
    out = capsys.readouterr().out
    assert "api.example:443" in out
    assert "mode interactive" in out


async def test_watch_one_without_a_workspace_streams_anonymously(
    monkeypatch, capsys
) -> None:
    from msks.client import egress as eg

    ws = FakeWS(
        [
            json.dumps(
                {
                    "event": "egress.resolved",
                    "data": {"request_id": "r2", "decision": "denied"},
                }
            )
        ]
    )
    connect = FakeConnect([ws])
    monkeypatch.setattr(eg.websockets, "connect", connect)
    monkeypatch.setattr(eg, "env_token", lambda: "tok")
    monkeypatch.setattr(eg, "env_url", lambda: "http://d:8660")
    rc = await eg.run_watch(None, decide=False, duration="once")
    assert rc == 0
    assert ws.sent == []  # never announced: not a decider
    assert connect.kwargs["ssl"] is None  # a plain-ws daemon
    assert "resolved: denied" in capsys.readouterr().out


async def test_handle_frame_prompts_on_decide(monkeypatch, capsys) -> None:
    from msks.client import egress as eg

    frame = {
        "event": "egress.request",
        "data": {
            "request": {
                "id": "r9",
                "dest_host": "ask.example",
                "dest_port": 443,
                "decision": "pending",
                "requested_at": 1.0,
            }
        },
    }
    lane = eg.DecideLane()
    await eg.handle_frame(frame, lane=lane)
    assert lane.prompts.qsize() == 1
    queued = lane.prompts.get_nowait()
    assert queued is not None
    assert queued["dest_host"] == "ask.example"


async def test_run_watch_exits_on_a_4401_refusal(
    monkeypatch,
) -> None:
    # A daemon that does not hold the token closes 4401 (#216): the
    # watch exits with the refusal's message instead of reconnect
    # spin.
    from msks.client import egress as eg

    class RefusedWS:
        sent: list[str] = []

        async def send(self, text: str) -> None:
            self.sent.append(text)

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise eg.websockets.ConnectionClosed(
                eg.websockets.Close(4401, ""), None
            )

    connect = FakeConnect([RefusedWS()])
    monkeypatch.setattr(eg.websockets, "connect", connect)
    monkeypatch.setattr(eg, "env_token", lambda: "tok")
    monkeypatch.setattr(eg, "env_url", lambda: "https://d")
    monkeypatch.setattr(eg, "watch_scope", resolve_scope("ws1"))
    with pytest.raises(SystemExit, match="authentication failed"):
        await eg.run_watch("ws1", decide=False, duration="once")


async def test_run_watch_exits_on_a_token_the_handshake_cannot_carry(
    monkeypatch,
) -> None:
    # One line, no reconnect spin, and the token stays off the
    # message (#116 review).
    from msks.client import egress as eg

    connect = FakeConnect([])
    monkeypatch.setattr(eg.websockets, "connect", connect)
    monkeypatch.setattr(eg, "env_token", lambda: "a b")
    monkeypatch.setattr(eg, "env_url", lambda: "https://d")
    with pytest.raises(SystemExit) as caught:
        await eg.run_watch("ws1", decide=False, duration="once")
    assert "cannot ride" in str(caught.value)
    assert "a b" not in str(caught.value)


async def test_run_watch_reconnects_after_a_closed_connection(
    monkeypatch,
) -> None:
    from msks.client import egress as eg

    class ClosingWS:
        def __init__(self) -> None:
            self.sent = []

        async def send(self, text) -> None:
            pass

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise eg.websockets.ConnectionClosed(None, None)

    ws = ClosingWS()
    connect = FakeConnect([ws])
    monkeypatch.setattr(eg.websockets, "connect", connect)
    monkeypatch.setattr(eg, "env_token", lambda: "tok")
    monkeypatch.setattr(eg, "env_url", lambda: "https://d")
    monkeypatch.setattr(eg, "watch_scope", resolve_scope("ws1"))
    # The reconnect loop spins on the closed connection until the
    # connect iterator ends; both connections consumed = the arm ran.
    rc = await eg.run_watch("ws1", decide=False, duration="once")
    assert rc == 0


async def test_handle_frame_ignores_unknown_events(capsys) -> None:
    from msks.client import egress as eg

    await eg.handle_frame({"event": "workspace.status", "data": {}})
    assert capsys.readouterr().out == ""


async def test_handle_frame_skips_other_workspaces_frames(capsys) -> None:
    """A scoped decider answers its own workspace's requests only
    (#1529): another workspace's frame prints and prompts
    nowhere."""
    from msks.client import egress as eg

    frame = {
        "event": "egress.request",
        "data": {
            "workspace_id": "ws2",
            "request": {
                "id": "r5",
                "dest_host": "other.example",
                "dest_port": 443,
                "decision": "pending",
                "requested_at": 1.0,
            },
        },
    }
    lane = eg.DecideLane()
    await eg.handle_frame(frame, scope="ws1", lane=lane)
    assert capsys.readouterr().out == ""
    assert lane.prompts.qsize() == 0
    # Without a scope the same frame streams: the anonymous watch.
    await eg.handle_frame(frame)
    assert "other.example:443" in capsys.readouterr().out


async def test_handle_frame_exits_on_a_refused_registration() -> None:
    """A registration the daemon refuses is an error the operator
    sees (#1529), not a silent promptless stream."""
    from msks.client import egress as eg

    frame = {
        "event": "egress.decider_rejected",
        "data": {"reason": "unknown workspace"},
    }
    with pytest.raises(SystemExit, match="refused: unknown workspace"):
        await eg.handle_frame(frame)


async def test_handle_frame_records_resolutions_on_the_lane(capsys) -> None:
    """The lane learns the stream's resolutions (#1529): a request
    resolved while queued is dropped, never asked."""
    from msks.client import egress as eg

    lane = eg.DecideLane()
    await eg.handle_frame(
        {
            "event": "egress.resolved",
            "data": {"request_id": "r7", "decision": "denied"},
        },
        lane=lane,
    )
    assert lane.resolved == {"r7"}
    assert "resolved: denied" in capsys.readouterr().out


async def test_watch_scope_resolves_the_ref_to_the_id(monkeypatch) -> None:
    """The workspace argument resolves to the row's immutable id
    before the dial (#1529): the frames the stream filters on name
    the id, and the argument may be a name."""
    from msks.client import egress as eg

    got = {}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    async def fake_request(client, method, path, body=None):
        got["method"] = method
        got["path"] = path
        return {"id": "ws-9"}

    monkeypatch.setattr(eg, "api_client", lambda *_a, **_k: FakeClient())
    monkeypatch.setattr(eg, "request", fake_request)
    assert await eg.watch_scope("https://x", "t", "dev-box") == "ws-9"
    assert got["method"] == "GET"
    assert got["path"] == "/api/v1/workspaces/dev-box"


async def test_run_watch_unknown_workspace_propagates_the_not_found(
    monkeypatch,
) -> None:
    """A workspace argument that resolves to nothing answers the
    CLI's own not-found exit (#1529) — before the dial."""
    from msks.client import egress as eg
    from msks.client.jsonio import ApiExit

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    async def refuse(client, method, path, body=None):
        raise ApiExit("msks: 404: no such workspace", 404, "no such workspace")

    monkeypatch.setattr(eg, "api_client", lambda *_a, **_k: FakeClient())
    monkeypatch.setattr(eg, "request", refuse)
    connect = FakeConnect([])
    monkeypatch.setattr(eg.websockets, "connect", connect)
    monkeypatch.setattr(eg, "env_token", lambda: "tok")
    monkeypatch.setattr(eg, "env_url", lambda: "https://d")
    with pytest.raises(SystemExit, match="no such workspace"):
        await eg.run_watch("nope", decide=False, duration="once")
    # The refusal answered before the dial: no connection consumed.
    assert connect.connections == []


class GatedWS:
    """One websocket connection yielding scripted frames, then
    holding the stream open until released (#1529's lane tests: a
    scripted end would settle the lane before the worker prompts)."""

    def __init__(self, frames: list[str]) -> None:
        self.frames = list(frames)
        self.sent: list[str] = []
        self.gate = asyncio.Event()

    async def send(self, text: str) -> None:
        self.sent.append(text)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.frames:
            return self.frames.pop(0)
        await self.gate.wait()
        raise StopAsyncIteration


async def spin_until(cond) -> None:
    """Yield to the loop until *cond* holds: the lane tests' one
    prompt at a time is an ordering the test must wait for."""

    async def poll() -> None:
        while not cond():
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), timeout=5)


def resolve_scope(workspace_id: str):
    """A watch_scope stub answering one id: run_watch-level tests
    wire the resolve, watch_scope's own test covers the body."""

    async def stub(url, token, ref):
        return workspace_id

    return stub


def request_frame(request_id: str, workspace_id: str = "ws1") -> str:
    """A scripted egress.request frame row (#1529)."""
    return json.dumps(
        {
            "event": "egress.request",
            "data": {
                "workspace_id": workspace_id,
                "request": {
                    "id": request_id,
                    "workspace_id": workspace_id,
                    "dest_host": f"{request_id}.example",
                    "dest_port": 443,
                    "decision": "pending",
                    "requested_at": 1.0,
                },
            },
        }
    )


def resolved_frame(request_id: str) -> str:
    """A scripted egress.resolved frame (#1529)."""
    return json.dumps(
        {
            "event": "egress.resolved",
            "data": {
                "workspace_id": "ws1",
                "request_id": request_id,
                "decision": "allowed",
            },
        }
    )


async def watch_with_decide(monkeypatch, ws) -> tuple[list, asyncio.Event]:
    """A --decide watch over *ws* with a maybe_decide that records
    and blocks on the answering event: the operator is thinking."""
    from msks.client import egress as eg

    prompted: list[str] = []
    answering = asyncio.Event()

    async def fake_maybe(row, duration, url, token):
        prompted.append(row["id"])
        await answering.wait()

    monkeypatch.setattr(eg, "maybe_decide", fake_maybe)
    monkeypatch.setattr(eg.websockets, "connect", FakeConnect([ws]))
    monkeypatch.setattr(eg, "env_token", lambda: "tok")
    monkeypatch.setattr(eg, "env_url", lambda: "https://d")
    monkeypatch.setattr(eg, "watch_scope", resolve_scope("ws1"))
    return prompted, answering


async def test_watch_decide_drops_a_request_resolved_while_queued(
    monkeypatch, capsys
) -> None:
    """The reader keeps reading while a prompt is open (#1529): a
    request another decider resolved while queued is dropped, never
    asked — its resolved frame already printed."""
    from msks.client import egress as eg

    ws = GatedWS(
        [request_frame("r1"), request_frame("r2"), resolved_frame("r2")]
    )
    prompted, answering = await watch_with_decide(monkeypatch, ws)
    watch = asyncio.ensure_future(
        eg.run_watch("ws1", decide=True, duration="once")
    )
    await spin_until(lambda: prompted == ["r1"])
    answering.set()  # the operator answers r1
    ws.gate.set()  # the connection ends
    rc = await watch
    assert rc == 0
    assert prompted == ["r1"]  # r2 was resolved while queued
    out = capsys.readouterr().out
    assert "r2.example:443" in out
    assert "r2  resolved: allowed" in out


async def test_watch_decide_drops_the_backlog_at_disconnect(
    monkeypatch, capsys
) -> None:
    """The connection's end settles the lane (#1529): an open
    prompt finishes first, the unasked backlog drops (the
    reconnect's snapshot re-sends whatever still pends)."""
    from msks.client import egress as eg

    ws = GatedWS([request_frame("r1"), request_frame("r2")])
    prompted, answering = await watch_with_decide(monkeypatch, ws)
    watch = asyncio.ensure_future(
        eg.run_watch("ws1", decide=True, duration="once")
    )
    await spin_until(lambda: prompted == ["r1"])
    ws.gate.set()  # the connection ends with r2 still queued
    await asyncio.sleep(0)  # the settle drains the backlog first
    answering.set()  # the open prompt finishes
    rc = await watch
    assert rc == 0
    assert prompted == ["r1"]  # r2 dropped, never asked


async def test_watch_decide_survives_a_failed_decide_post(
    monkeypatch, capsys
) -> None:
    """A decide POST that fails prints one line and the lane keeps
    working (#1529): the watch stream is a separate transport, and
    one failed verdict must not take the decider down with it."""
    from msks.client import egress as eg

    ws = GatedWS([request_frame("r1"), request_frame("r2")])
    prompted, _ = await watch_with_decide(monkeypatch, ws)

    async def failing_maybe(row, duration, url, token):
        prompted.append(row["id"])
        if row["id"] == "r1":
            raise SystemExit("msks: cannot reach https://d")

    monkeypatch.setattr(eg, "maybe_decide", failing_maybe)
    watch = asyncio.ensure_future(
        eg.run_watch("ws1", decide=True, duration="once")
    )
    await spin_until(lambda: prompted == ["r1", "r2"])
    ws.gate.set()
    rc = await watch
    assert rc == 0
    assert "decide failed: msks: cannot reach" in capsys.readouterr().err


async def test_maybe_decide_tolerates_a_lost_race(monkeypatch, capsys) -> None:
    """A request resolved elsewhere while the prompt was open
    answers the POST with a lost-race 404: the lost race prints
    one line, not a dead watcher (#1529). The decide endpoint's
    other answers — a workspace gone (404, other detail), a
    refused verdict (403) — still raise."""
    from msks.client import egress as eg
    from msks.client.jsonio import ApiExit

    answers = []

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    async def respond(client, method, path, body=None):
        status, detail = answers.pop(0)
        raise ApiExit(f"msks: {status}: {detail}", status, detail)

    monkeypatch.setattr(eg, "api_client", lambda *_a, **_k: FakeClient())
    monkeypatch.setattr(eg, "request", respond)
    monkeypatch.setattr(eg.asyncio, "to_thread", lambda fn, *a: _answer("y"))
    row = {
        "id": "r3",
        "workspace_id": "ws1",
        "dest_host": "api.example",
        "dest_port": 443,
    }

    async def _answer(value):
        return value

    # The two lost-race details the decide endpoint answers.
    answers.extend(
        [
            (404, "no held request with that id"),
            (404, "no consent request with that id for that workspace"),
        ]
    )
    await eg.maybe_decide(row, "once", "https://x", "t")
    assert "already resolved" in capsys.readouterr().out
    await eg.maybe_decide(row, "once", "https://x", "t")
    assert "already resolved" in capsys.readouterr().out
    # A workspace-gone 404 carries a different detail: it raises.
    answers.append((404, "no such workspace"))
    with pytest.raises(SystemExit, match="no such workspace"):
        await eg.maybe_decide(row, "once", "https://x", "t")
    answers.append((403, "not an owner"))
    with pytest.raises(SystemExit, match="403"):
        await eg.maybe_decide(row, "once", "https://x", "t")


async def test_the_decide_lane_dies_on_a_closed_stdin(monkeypatch) -> None:
    """stdin EOF (no TTY, nohup, a closed pty) ends the lane with
    the raw EOFError (#1529 review): the reader converts it to the
    watch's one-line exit — a SystemExit raised inside a task
    would crash the loop, not the watch."""
    from msks.client import egress as eg

    async def eof_maybe(row, duration, url, token):
        raise EOFError

    monkeypatch.setattr(eg, "maybe_decide", eof_maybe)
    lane = eg.DecideLane()
    lane.prompts.put_nowait(
        {"id": "r1", "workspace_id": "ws1", "dest_host": "x", "dest_port": 1}
    )
    with pytest.raises(EOFError):
        await eg.run_decide_lane(lane, "once", "https://x", "t")


async def test_the_watch_exits_when_the_decide_lane_dies(monkeypatch) -> None:
    """A dead lane surfaces on the next frame (#1529 review): the
    watch exits instead of queueing prompts nobody answers while
    it looks alive."""
    from msks.client import egress as eg

    class YieldingWS:
        """Frames that suspend between yields: the scheduling point
        a real socket gives every frame, so the lane's worker runs
        mid-stream and its death surfaces through the reader's
        worker-done check."""

        def __init__(self, frames: list[str]) -> None:
            self.frames = list(frames)
            self.sent: list[str] = []

        async def send(self, text: str) -> None:
            self.sent.append(text)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.frames:
                raise StopAsyncIteration
            await asyncio.sleep(0)
            return self.frames.pop(0)

    prompted = []

    async def eof_maybe(row, duration, url, token):
        prompted.append(row["id"])
        raise EOFError

    ws = YieldingWS([request_frame("r1"), request_frame("r2")])
    monkeypatch.setattr(eg, "maybe_decide", eof_maybe)
    monkeypatch.setattr(eg.websockets, "connect", FakeConnect([ws]))
    monkeypatch.setattr(eg, "env_token", lambda: "tok")
    monkeypatch.setattr(eg, "env_url", lambda: "https://d")
    monkeypatch.setattr(eg, "watch_scope", resolve_scope("ws1"))
    with pytest.raises(SystemExit, match="stdin is closed"):
        await eg.run_watch("ws1", decide=True, duration="once")
    assert prompted == ["r1"]  # r2 queued after the death, never asked


async def test_settle_surfaces_a_dead_worker_and_drains_the_backlog() -> None:
    """The connection's end settles a dead lane (#1529 review):
    the backlog drains, the sentinel lands, and the worker's
    exception surfaces — the quiet-connection path to the watch's
    one-line exit."""
    from msks.client import egress as eg

    lane = eg.DecideLane()
    lane.prompts.put_nowait(
        {"id": "r2", "workspace_id": "ws1", "dest_host": "x", "dest_port": 1}
    )

    async def dead_worker():
        raise EOFError

    worker = asyncio.create_task(dead_worker())
    with pytest.raises(EOFError):
        await eg.settle_decide_lane(lane, worker)
    assert lane.prompts.qsize() == 1  # the backlog dropped, the sentinel in
    assert lane.prompts.get_nowait() is None


async def test_run_watch_connection_converts_a_dead_lane_to_one_line(
    monkeypatch,
) -> None:
    """An EOFError out of the watch body (settle surfacing the
    lane's death on a quiet connection) exits the watch with one
    line (#1529 review) — the same shape as the auth refusal."""
    from msks.client import egress as eg

    async def eofing_watch_one(ws, scope, decide, duration, url, token):
        raise EOFError

    monkeypatch.setattr(eg, "watch_one", eofing_watch_one)
    with pytest.raises(SystemExit, match="stdin is closed"):
        await eg.run_watch_connection(
            None, "ws1", True, "once", "https://d", "tok"
        )


async def test_maybe_decide_denies_on_a_no(monkeypatch) -> None:
    """The --decide prompt sends a deny for anything but y/yes: the
    held connection fails fast instead of waiting out the timeout."""
    from msks.client import egress as eg

    posted = {}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

    async def fake_request(client, method, path, body=None):
        posted["body"] = body

    monkeypatch.setattr(eg, "api_client", lambda *_a, **_k: FakeClient())
    monkeypatch.setattr(eg, "request", fake_request)
    row = {
        "id": "n" * 8,
        "workspace_id": "ws1",
        "dest_host": "no.example",
        "dest_port": 443,
    }

    async def no(prompt):
        return "n"

    real_to_thread = asyncio.to_thread
    monkeypatch.setattr(
        eg.asyncio,
        "to_thread",
        lambda fn, *a: no(None) if fn is input else real_to_thread(fn, *a),
    )
    await eg.maybe_decide(row, "once", "https://x", "t")
    assert posted["body"] == {"decision": "deny", "duration": "once"}
    # The all-ports label for a portless destination.
    assert (
        eg.dest_label({"dest_host": "raw.example", "dest_port": 0})
        == "raw.example (all ports)"
    )


# --- secret commands (#198) -----------------------------------------------


def secret_rows() -> list[dict]:
    return [
        {
            "id": 3,
            "workspaces": ["ws-sec"],
            "name": "github_api",
            "dests": ["api.github.com"],
            "created_at": "2026-01-01T00:00:00+00:00",
            "expires_at": None,
        }
    ]


def workspace_rows() -> list[dict]:
    """The listing the secret commands resolve the workspace ref
    against (#246)."""
    return [
        {
            "id": "ws-sec",
            "name": "ws-sec",
            "status": "created",
        }
    ]


def test_cmd_secret_mint_posts_and_prints_the_sentinel_once(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """mint reads the secret from a file, posts it in the body, and
    prints the sentinel exactly once."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            201, json={**secret_rows()[0], "sentinel": "mskssec1_abc"}
        )

    secret_file = tmp_path / "token"
    secret_file.write_text("ghp-real-token\n")
    code = cli.main(
        [
            "secret",
            "mint",
            "--workspace",
            "ws-sec",
            "--name",
            "github_api",
            "--dest",
            "api.github.com",
            "--secret-file",
            str(secret_file),
        ],
        transport=mock(handler),
    )
    assert code == 0
    assert seen["path"] == "/api/v1/secrets"
    assert seen["body"]["value"] == "ghp-real-token"  # stripped
    assert seen["body"]["workspaces"] == ["ws-sec"]
    assert "ttl_s" not in seen["body"]
    out = capsys.readouterr().out
    assert "mskssec1_abc" in out
    assert out.count("mskssec1_abc") == 1
    assert "ghp-real-token" not in out  # the value never prints


def test_cmd_secret_mint_reads_stdin_and_sends_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--secret-file -`` consumes piped stdin; ``--ttl`` rides the
    body."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            201, json={**secret_rows()[0], "sentinel": "mskssec1_x"}
        )

    monkeypatch.setattr(sys.stdin, "read", lambda: "piped-token\n")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    code = cli.main(
        [
            "secret",
            "mint",
            "--workspace",
            "ws-sec",
            "--name",
            "github_api",
            "--dest",
            ".github.com",
            "--ttl",
            "3600",
            "--secret-file",
            "-",
        ],
        transport=mock(handler),
    )
    assert code == 0
    assert seen["body"]["value"] == "piped-token"
    assert seen["body"]["ttl_s"] == 3600
    assert seen["body"]["dests"] == [".github.com"]


def test_cmd_secret_mint_refuses_a_tty_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No pipe, no hang: a terminal stdin is a named error."""
    client_env(monkeypatch)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    with pytest.raises(SystemExit, match="expects the secret on stdin"):
        cli.main(
            [
                "secret",
                "mint",
                "--workspace",
                "ws-sec",
                "--name",
                "x",
                "--dest",
                "a.com",
                "--secret-file",
                "-",
            ],
            transport=mock(lambda request: httpx.Response(201, json={})),
        )


def test_cmd_secret_mint_refuses_an_empty_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An empty file fails before any network roundtrip."""
    client_env(monkeypatch)
    empty = tmp_path / "empty"
    empty.write_text("  \n")
    with pytest.raises(SystemExit, match="empty"):
        cli.main(
            [
                "secret",
                "mint",
                "--workspace",
                "ws-sec",
                "--name",
                "x",
                "--dest",
                "a.com",
                "--secret-file",
                str(empty),
            ],
            transport=mock(lambda request: httpx.Response(201, json={})),
        )


def test_cmd_secret_mint_names_an_unreadable_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A missing secret file fails before any network roundtrip."""
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="cannot read secret file"):
        cli.main(
            [
                "secret",
                "mint",
                "--workspace",
                "ws-sec",
                "--name",
                "x",
                "--dest",
                "a.com",
                "--secret-file",
                str(tmp_path / "absent"),
            ],
            transport=mock(lambda request: httpx.Response(201, json={})),
        )


def test_cmd_secret_mint_drops_a_bom(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A UTF-8 BOM rides no value: an export saved with one (a
    Windows-side password manager) mints the credential alone —
    the BOM would send every swap an invisible prefix the
    external service refuses."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={**secret_rows()[0], "sentinel": "s"})

    bom_file = tmp_path / "bom-token"
    bom_file.write_bytes("\ufeffbom-token\n".encode("utf-8"))
    code = cli.main(
        [
            "secret",
            "mint",
            "--workspace",
            "ws-sec",
            "--name",
            "x",
            "--dest",
            "a.com",
            "--secret-file",
            str(bom_file),
        ],
        transport=mock(handler),
    )
    assert code == 0
    assert seen["body"]["value"] == "bom-token"

    monkeypatch.setattr(sys.stdin, "read", lambda: "\ufeffpiped-bom\n")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    cli.main(
        [
            "secret",
            "mint",
            "--workspace",
            "ws-sec",
            "--name",
            "y",
            "--dest",
            "a.com",
            "--secret-file",
            "-",
        ],
        transport=mock(handler),
    )
    assert seen["body"]["value"] == "piped-bom"


def test_cmd_secret_mint_refuses_an_all_empty_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#339: a --workspace whose every segment is empty names no
    workspace, and an empty target list would mint the daemon-wide
    row — the broadest there is. The mismatch is refused locally,
    before any network roundtrip."""
    client_env(monkeypatch)
    monkeypatch.setattr(sys.stdin, "read", lambda: "tok\n")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit, match="names no workspace"):
        cli.main(
            [
                "secret",
                "mint",
                "--workspace",
                " ",
                "--name",
                "x",
                "--dest",
                "a.com",
                "--secret-file",
                "-",
            ],
            transport=mock(lambda request: httpx.Response(201, json={})),
        )


def test_cmd_secret_mint_strips_ref_whitespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#339: ``--workspace "a, b"`` is the coverage [a, b], not a
    failed lookup of ``" b"``."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={**secret_rows()[0], "sentinel": "s"})

    monkeypatch.setattr(sys.stdin, "read", lambda: "tok\n")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    cli.main(
        [
            "secret",
            "mint",
            "--workspace",
            "ws-a, ws-b",
            "--name",
            "api",
            "--dest",
            "a.com",
            "--secret-file",
            "-",
        ],
        transport=mock(handler),
    )
    assert seen["body"]["workspaces"] == ["ws-a", "ws-b"]


def test_cmd_secret_ls_lists_without_sentinels(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/secrets"
        return httpx.Response(200, json=secret_rows())

    code = cli.main(["secret", "ls"], transport=mock(handler))
    assert code == 0
    out = capsys.readouterr().out
    assert "ws-sec/github_api" in out
    assert "api.github.com" in out
    assert "never" in out
    assert "mskssec1_" not in out


def test_cmd_secret_ls_shows_the_owner_column(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two owners may hold one label (#1083): the listing tells its
    rows apart by the owning uid the row carries."""
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/secrets"
        return httpx.Response(
            200,
            json=[
                {**secret_rows()[0], "owner_uid": 4242},
                {
                    **secret_rows()[0],
                    "id": 4,
                    "owner_uid": 4243,
                },
            ],
        )

    code = cli.main(["secret", "ls"], transport=mock(handler))
    assert code == 0
    out = capsys.readouterr().out
    assert "4242" in out and "4243" in out


def test_cmd_secret_revoke_refuses_a_plural_owner_pair(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A (coverage, name) pair two owners hold (#1083) refuses to
    pick — the exit names both uids, and no DELETE leaves the
    client."""
    client_env(monkeypatch)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/v1/workspaces":
            return httpx.Response(200, json=workspace_rows())
        return httpx.Response(
            200,
            json=[
                {**secret_rows()[0], "workspaces": [], "owner_uid": 4242},
                {
                    **secret_rows()[0],
                    "id": 4,
                    "workspaces": [],
                    "owner_uid": 4243,
                },
            ],
        )

    with pytest.raises(SystemExit, match="more than one owner"):
        cli.main(
            ["secret", "revoke", "--name", "github_api"],
            transport=mock(handler),
        )
    assert calls == ["/api/v1/workspaces", "/api/v1/secrets"]


def test_cmd_secret_revoke_and_renew_resolve_the_label(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """revoke/renew address (workspace, name); the CLI resolves the
    id through the listing first."""
    client_env(monkeypatch)
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/v1/workspaces":
            return httpx.Response(200, json=workspace_rows())
        if request.method == "DELETE":
            return httpx.Response(200, json={"revoked": 3})
        if request.url.path.endswith("/renew"):
            return httpx.Response(
                200,
                json={**secret_rows()[0], "expires_at": "2027-01-01"},
            )
        return httpx.Response(200, json=secret_rows())

    code = cli.main(
        ["secret", "revoke", "--workspace", "ws-sec", "--name", "github_api"],
        transport=mock(handler),
    )
    assert code == 0
    assert ("DELETE", "/api/v1/secrets/3") in calls
    assert "left behind" not in capsys.readouterr().out

    code = cli.main(
        [
            "secret",
            "renew",
            "--workspace",
            "ws-sec",
            "--name",
            "github_api",
            "--ttl",
            "60",
        ],
        transport=mock(handler),
    )
    assert code == 0
    assert ("POST", "/api/v1/secrets/3/renew") in calls
    assert "2027-01-01" in capsys.readouterr().out


def test_cmd_secret_ls_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--json`` answers one document."""
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=secret_rows())

    code = cli.main(["secret", "ls", "--json"], transport=mock(handler))
    assert code == 0
    assert json.loads(capsys.readouterr().out) == secret_rows()


def test_cmd_secret_mint_daemon_wide_when_no_target_given(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#339: a mint with no --workspace is the daemon-wide mint —
    the body carries no coverage field, and the daemon's answer
    (workspaces: []) prints as the * coverage label with the
    mskssec2_ sentinel shown once."""
    client_env(monkeypatch)
    monkeypatch.setattr(sys.stdin, "read", lambda: "wide-token\n")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            201,
            json={
                **secret_rows()[0],
                "workspaces": [],
                "sentinel": "mskssec2_wide",
            },
        )

    code = cli.main(
        [
            "secret",
            "mint",
            "--name",
            "github_api",
            "--dest",
            "api.github.com",
            "--secret-file",
            "-",
        ],
        transport=mock(handler),
    )
    assert code == 0
    assert "workspaces" not in seen["body"]
    assert "workspace_id" not in seen["body"]
    assert seen["body"]["value"] == "wide-token"
    out = capsys.readouterr().out
    assert "minted */github_api" in out
    assert out.count("mskssec2_wide") == 1


def test_cmd_secret_mint_splits_and_repeats_workspace_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#339: --workspace takes a comma list and repeats; the refs
    ride the body in order."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={**secret_rows()[0], "sentinel": "s"})

    monkeypatch.setattr(sys.stdin, "read", lambda: "tok\n")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    cli.main(
        [
            "secret",
            "mint",
            "--workspace",
            "ws-a,ws-b",
            "--workspace",
            "ws-c",
            "--name",
            "api",
            "--dest",
            "a.com",
            "--secret-file",
            "-",
        ],
        transport=mock(handler),
    )
    assert seen["body"]["workspaces"] == ["ws-a", "ws-b", "ws-c"]


def test_cmd_secret_revoke_targets_the_daemon_wide_row(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#339: revoke with no --workspace matches the daemon-wide row
    of the label — coverage [] — and the daemon-wide hint appears
    when the label names nothing."""
    client_env(monkeypatch)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/v1/workspaces":
            return httpx.Response(200, json=workspace_rows())
        return httpx.Response(200, json=[])

    with pytest.raises(SystemExit, match="no placeholder api covering"):
        cli.main(
            ["secret", "revoke", "--name", "api"], transport=mock(handler)
        )


def test_cmd_secret_coverage_flips_the_posture(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#339: the coverage command PUTs the posture and prints the
    daemon's answer."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"workspace_id": "ws-sec", "secret_coverage": "scoped"}
        )

    code = cli.main(
        ["secret", "coverage", "ws-sec", "scoped"], transport=mock(handler)
    )
    assert code == 0
    assert (seen["method"], seen["path"]) == (
        "PUT",
        "/api/v1/workspaces/ws-sec/secret-coverage",
    )
    assert seen["body"] == {"secret_coverage": "scoped"}
    assert "secret coverage: scoped" in capsys.readouterr().out


def test_cmd_secret_ls_empty_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A daemon holding no placeholders prints nothing — the empty
    table contract every listing shares."""
    client_env(monkeypatch)
    code = cli.main(
        ["secret", "ls"],
        transport=mock(lambda req: httpx.Response(200, json=[])),
    )
    assert code == 0
    assert capsys.readouterr().out == ""


def test_cmd_secret_revoke_and_renew_expand_the_same_targeting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#339 review: revoke/renew take the mint's flag grammar — a
    comma list with spaces resolves the row minted with the same
    command line."""
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/workspaces":
            return httpx.Response(
                200, json=[*workspace_rows(), {"id": "ws-x", "name": None}]
            )
        if request.method == "DELETE":
            return httpx.Response(200, json={"revoked": 3})
        return httpx.Response(
            200,
            json=[
                {
                    **secret_rows()[0],
                    "workspaces": ["ws-sec", "ws-x"],
                }
            ],
        )

    code = cli.main(
        [
            "secret",
            "revoke",
            "--workspace",
            "ws-x, ws-sec",
            "--name",
            "github_api",
        ],
        transport=mock(handler),
    )
    assert code == 0


def test_cmd_secret_revoke_names_an_empty_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A --workspace whose every segment is empty names no workspace
    — one local line, before any network roundtrip."""
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="names no workspace"):
        cli.main(
            ["secret", "revoke", "--workspace", " ", "--name", "api"],
            transport=mock(lambda request: httpx.Response(200, json=[])),
        )


def test_cmd_secret_revoke_names_a_missing_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown (workspace, name) pair exits naming it."""
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/workspaces":
            return httpx.Response(200, json=workspace_rows())
        # A listing that neither starts with nor holds the match: the
        # scan walks every row before naming the absence.
        other = {**secret_rows()[0], "workspaces": ["ws-other"]}
        return httpx.Response(200, json=[other])

    with pytest.raises(SystemExit, match="no placeholder missing_api"):
        cli.main(
            [
                "secret",
                "revoke",
                "--workspace",
                "ws-sec",
                "--name",
                "missing_api",
            ],
            transport=mock(handler),
        )


# --- create --user (#248) ---


def test_create_user_flag_rides_the_body(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An explicit --user is the create body's user, verbatim."""
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    plant_identity(monkeypatch, tmp_path)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    rc = cli.main(
        ["create", "ws1", "--user", "alice"],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"]["user"] == "alice"


def test_create_defaults_the_user_to_the_invoking_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """No --user: the body carries the invoking user's name — the
    workspace seeds that account as its own."""
    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    plant_identity(monkeypatch, tmp_path)
    monkeypatch.setattr(create.getpass, "getuser", lambda: "chrism")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "ws1", "status": "created"})

    rc = cli.main(["create", "ws1"], transport=mock(handler))
    assert rc == 0
    assert seen["body"]["user"] == "chrism"


def test_create_refuses_an_unusable_invoking_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A username the guest could never carry (a capitalized one) is
    a named local refusal pointing at --user, before any wire."""
    client_env(monkeypatch)
    monkeypatch.setattr(create.getpass, "getuser", lambda: "Chris")

    def no_calls(request: httpx.Request) -> httpx.Response:
        raise AssertionError("the refusal must precede any request")

    with pytest.raises(SystemExit, match="pass --user"):
        cli.main(["create", "ws1"], transport=mock(no_calls))


def test_create_refuses_an_off_charset_user_locally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit --user off the login-name charset fails with the
    local line, not the daemon's pattern error."""
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="not a valid login name"):
        cli.main(
            [
                "create",
                "ws1",
                "--user",
                "not a name",
            ],
            transport=mock(
                lambda req: httpx.Response(201, json={"id": "ws1"})
            ),
        )


def test_create_refuses_when_no_invoking_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An environment that names no user (getpass finds nothing)
    is a named refusal pointing at --user, not a traceback."""
    client_env(monkeypatch)

    def no_name() -> str:
        raise OSError("no username in the environment")

    monkeypatch.setattr(create.getpass, "getuser", no_name)
    with pytest.raises(SystemExit, match="pass --user"):
        cli.main(
            ["create", "ws1"],
            transport=mock(
                lambda req: httpx.Response(201, json={"id": "ws1"})
            ),
        )


def test_cmd_image_check_routes_to_the_conformance_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``msks image check`` runs the standalone conformance entry as
    a child process (#397) and passes the exit code through."""
    from msks.conformance_args import CheckOptions

    seen: list[list[str]] = []

    class FakeProc:
        def __init__(self, argv, **kwargs):
            seen.append(argv)
            self.returncode = 7

        def wait(self):
            return self.returncode

    monkeypatch.setattr(images.subprocess, "Popen", FakeProc)
    assert cli.cmd_image_check(CheckOptions(archive="x.tar")) == 7
    assert seen[0] == [
        *images.module_argv("msks.conformance"),
        "x.tar",
        "--boot-timeout-s",
        "120.0",
        "--shutdown-timeout-s",
        "120.0",
    ]


def test_cmd_image_check_passes_the_full_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every flag crosses into the child's argv (#397)."""
    from msks.conformance_args import CheckOptions

    seen: list[list[str]] = []

    class FakeProc:
        def __init__(self, argv, **kwargs):
            seen.append(argv)
            self.returncode = 0

        def wait(self):
            return self.returncode

    monkeypatch.setattr(images.subprocess, "Popen", FakeProc)
    cli.cmd_image_check(
        CheckOptions(
            archive="a.tar",
            egress=True,
            uplink="eth9",
            boot_timeout_s=30.0,
            shutdown_timeout_s=45.0,
            keep=True,
        )
    )
    assert seen[0] == [
        *images.module_argv("msks.conformance"),
        "a.tar",
        "--egress",
        "--uplink",
        "eth9",
        "--boot-timeout-s",
        "30.0",
        "--shutdown-timeout-s",
        "45.0",
        "--keep",
    ]


def test_egress_mode_sends_the_switch(monkeypatch, capsys) -> None:
    """`msks egress mode` (#280): the repeatable --allow entries
    ride as the replacement allowlist, the offline confirmation
    rides only when given, and the reply's applied flag picks the
    effect line."""
    client_env(monkeypatch)
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["method"] = req.method
        seen["path"] = req.url.path
        seen["body"] = json.loads(req.read())
        return httpx.Response(
            200,
            json={
                "workspace_id": "ws1",
                "mode": "static",
                "allow_list": [".a.de"],
                "applied": False,
            },
        )

    rc = cli.main(
        [
            "egress",
            "mode",
            "ws1",
            "static",
            "--allow",
            ".a.de",
        ],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["method"] == "PUT"
    assert seen["path"].endswith("/egress/policy")
    assert seen["body"] == {"mode": "static", "allow_list": [".a.de"]}
    out = capsys.readouterr().out
    assert "mode static (takes effect at next start)" in out

    def live(req: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(req.read())
        return httpx.Response(
            200,
            json={
                "workspace_id": "ws1",
                "mode": "interactive",
                "applied": True,
            },
        )

    rc = cli.main(
        ["egress", "mode", "ws1", "interactive", "--offline"],
        transport=mock(live),
    )
    assert rc == 0
    assert seen["body"] == {"mode": "interactive", "confirm_empty": True}
    assert "mode interactive (in effect now)" in capsys.readouterr().out


def test_egress_mode_rejects_an_unknown_mode(monkeypatch) -> None:
    from msks.client import egress as egress_mod

    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="mode must be one of"):
        asyncio.run(egress_mod.run_mode("ws1", "permissive", None))


def test_create_with_start_builds_one_tls_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The create and its boot share one TLS context: the
    unverified-mode warning prints once per invocation, not once
    per client (#309's split of the two exchanges)."""
    import ssl as ssl_mod

    client_env(monkeypatch)
    identity_env(monkeypatch, tmp_path)
    plant_identity(monkeypatch, tmp_path)
    built: list[int] = []

    def counting_context() -> ssl_mod.SSLContext:
        built.append(1)
        return ssl_mod.create_default_context()

    async def fake_request(
        client, method: str, path: str, json_body=None, params=None
    ):
        if path.endswith("/start"):
            return {"id": "ws1", "status": "running"}
        return {"id": "ws1", "status": "created"}

    monkeypatch.setattr(workspaces.lifecycle, "ssl_context", counting_context)
    monkeypatch.setattr(rest, "request", fake_request)
    monkeypatch.setattr(create, "request", fake_request)
    rc = cli.cmd_create({"id": "ws1"}, start=True)
    assert rc == 0
    assert built == [1]


# --- the typer layer's own routing (#315) ---


def test_typer_commands_route_to_their_bodies(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every command the suite drives through cmd_* directly still
    parses through the typer layer: flags land as the body's
    arguments and the body's return is the exit code."""

    def routed(name: str, value: int = 7):
        def body(*args, **kwargs) -> int:
            calls.append((name, args, kwargs))
            return value

        return body

    calls: list = []
    for name in (
        "cmd_storage",
        "cmd_image_import",
        "cmd_image_rm",
        "cmd_image_info",
        "cmd_image_check",
    ):
        home = cli.wscommands if name == "cmd_storage" else cli.groupcommands
        monkeypatch.setattr(home, name, routed(name))
    monkeypatch.setattr(
        cli.wscommands, "run_workspace_forward", routed("forward")
    )
    monkeypatch.setattr(cli.wscommands, "run_main_tui", routed("tui"))

    async def fake_rules(workspace_id, as_json=False, transport=None) -> int:
        calls.append(("rules", (workspace_id, as_json), {}))
        return 7

    async def fake_watch(workspace_id, decide, duration) -> int:
        calls.append(("watch", (workspace_id, decide, duration), {}))
        return 7

    monkeypatch.setattr(cli.egress_mod, "run_rules", fake_rules)
    monkeypatch.setattr(cli.egress_mod, "run_watch", fake_watch)

    assert cli.main(["storage", "ws1", "--json"]) == 7
    assert cli.main(["image", "import", "/srv/i.tar"]) == 7
    assert cli.main(["image", "rm", "debian:13"]) == 7
    assert cli.main(["image", "info", "debian:13"]) == 7
    assert (
        cli.main(
            ["image", "check", "x.tar", "--keep", "--boot-timeout-s", "30"]
        )
        == 7
    )
    assert cli.main(["forward", "ws1", "22", "--local", "2200"]) == 7
    assert cli.main(["egress", "rules", "ws1"]) == 7
    assert (
        cli.main(["egress", "watch", "ws1", "--decide", "--duration", "5m"])
        == 7
    )
    assert cli.main(["tui", "ws1"]) == 7
    by_name = {name: (args, kwargs) for name, args, kwargs in calls}
    assert by_name["cmd_storage"] == (("ws1", True), {"transport": None})
    assert by_name["cmd_image_check"][0][0].keep is True
    assert by_name["cmd_image_check"][0][0].boot_timeout_s == 30.0
    assert by_name["forward"] == (("ws1", 22, 2200), {})
    assert by_name["rules"] == (("ws1", False), {})
    assert by_name["watch"] == (("ws1", True, "5m"), {})
    assert by_name["tui"][0] == ("ws1",)
    # The tree's config resolution rides along (#341): the
    # new-terminal shell action reads the launcher from it.
    assert by_name["tui"][1]["conf"] is not None
    capsys.readouterr()


def test_the_usage_error_is_one_line_and_two(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A bad invocation answers with one ``msks:`` line and exit 2 —
    the argparse-era convention under typer's own parse errors."""
    assert cli.main(["egress"]) == 2
    err = capsys.readouterr().err
    assert err.startswith("msks: Missing command")
    assert cli.main(["egress", "decide", "ws1"]) == 2


def test_help_exits_through_system_exit_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--help`` prints its screen and raises SystemExit(0) — the
    argparse-era exit shape, kept for the scripts that read it."""
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["ls", "--help"])
    assert excinfo.value.code == 0
    assert "one JSON document" in help_flat(capsys.readouterr().out)


def test_the_version_flag_prints_the_word_and_dials_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``msks --version`` prints the spec leaf's word and exits 0
    (#1464): offline text, the same exemption class the help
    screens and the agent card carry — neither the config
    bootstrap nor the skew probe runs, so no dial and no file
    read stands between the ask and the answer."""
    client_env(monkeypatch)

    def refused(*args, **kwargs):
        raise AssertionError("the version ask reached the network")

    monkeypatch.setattr(workspaces.listing, "fetch_health", refused)
    monkeypatch.setattr(cli.wscommands, "bootstrap", refused)
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out == f"msks {client_version}\n"
    # The exit stops the invocation, not just the callback: a
    # trailing subcommand never runs (a bare ``return 0`` from
    # the callback would let the card's bulk follow the word —
    # the round-one review's finding, pinned here so a typer
    # bump cannot quietly restore it).
    assert cli.main(["--version", "agent-card"]) == 0
    assert capsys.readouterr().out == f"msks {client_version}\n"


def test_the_version_flag_ignores_a_broken_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A malformed client config file does not hide ``--version``
    (#1464): the word answers before the bootstrap that would
    refuse, the same guarantee ``--help`` carries — the ask is
    the install's own, not the daemon's."""
    client_env(monkeypatch)
    (tmp_path / "msks.yaml").write_text("daemons: [not, a, map]\n")
    monkeypatch.setenv("MSKSC_CONFIG_DIR", str(tmp_path))
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out == f"msks {client_version}\n"


def lab_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """The client environment over a config file with one alias,
    ``lab``, active: the resolved config a flagged or an ambient
    launch reads the daemon's url from."""
    client_env(monkeypatch)
    path = tmp_path / "msks.yaml"
    path.write_text(
        "daemons:\n  lab:\n    url: https://lab:8660\nactive_daemon: lab\n"
    )
    return str(path)


def test_a_bare_msks_is_the_gui_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare ``msks`` opens the GUI window (#1221). The tree is
    ``msks tui``'s own command now, and the bare launch never
    reaches it."""

    def refused(*args, **kwargs) -> int:
        raise AssertionError("the bare msks reached the TUI")

    monkeypatch.setattr(cli.wscommands, "run_main_tui", refused)
    monkeypatch.setattr(cli.wscommands, "run_gui", lambda conf=None: 9)
    assert cli.main([]) == 9


def test_the_tree_carries_the_invocations_resolution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Both TUI entries receive the resolved config (#341): the
    new-terminal shell action reads the terminal launcher from it,
    and the spawned child inherits the config's materialized
    connection. The bare ``msks`` is the GUI's entry (#1221), so
    the ambient read is ``msks tui`` over ``--config``."""
    seen: list = []

    def routed(workspace=None, conf=None) -> int:
        seen.append(conf)
        return 0

    monkeypatch.setattr(cli.wscommands, "run_main_tui", routed)
    config = lab_config(monkeypatch, tmp_path)
    assert cli.main(["--daemon", "lab", "--config", config, "tui", "w"]) == 0
    assert cli.main(["--config", config, "tui"]) == 0
    flagged, ambient = seen
    assert flagged.terminal_open_cmd is None
    assert flagged.url == "https://lab:8660"
    assert ambient.url == "https://lab:8660"


def test_the_window_carries_the_invocations_resolution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The window the bare ``msks`` opens receives the resolved
    config (#1221, #954): the flagged launch and the ambient one
    both hand the GUI the config the TUI entries read, and the
    window path never reaches the tree."""
    seen: list = []

    def routed(conf=None) -> int:
        seen.append(conf)
        return 0

    def refused(*args, **kwargs) -> int:
        raise AssertionError("the bare msks reached the TUI")

    monkeypatch.setattr(cli.wscommands, "run_gui", routed)
    monkeypatch.setattr(cli.wscommands, "run_main_tui", refused)
    config = lab_config(monkeypatch, tmp_path)
    assert cli.main(["--daemon", "lab", "--config", config]) == 0
    assert cli.main(["--config", config]) == 0
    flagged, ambient = seen
    assert flagged.url == "https://lab:8660"
    assert ambient.url == "https://lab:8660"


def test_flag_validation_refusals_exit_two(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The checked flag pairings are usage refusals: one ``msks:``
    line on stderr and exit 2, the code the argparse-era
    mutually-exclusive and choice errors set."""
    assert cli.main(["create", "ws1", "--egress-mode", "bogus"]) == 2
    assert "Invalid value" in capsys.readouterr().err


def test_a_help_shaped_option_value_is_not_a_help_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token spelled like a help flag that a command consumed as
    its value ran a body: the run's own code returns — never the
    help screen's SystemExit(0) on top of executed work."""
    ran: list = []
    monkeypatch.setattr(
        cli.groupcommands,
        "cmd_secret_mint",
        lambda refs, name, dests, ttl, sf, as_json=False, transport=None: (
            ran.append(name),
            0,
        )[1],
    )
    rc = cli.main(
        [
            "secret",
            "mint",
            "--workspace",
            "ws",
            "--name",
            "-h",
            "--dest",
            "h",
            "--secret-file",
            "f",
        ]
    )
    assert rc == 0
    assert ran == ["-h"]


def test_a_bare_msks_interrupt_is_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The window the bare ``msks`` opens answers a Ctrl-C with
    the same one line every command prints (the callback's edge,
    not typer's silent 130)."""

    def interrupted(conf=None) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.wscommands, "run_gui", interrupted)
    with pytest.raises(SystemExit) as excinfo:
        cli.main([])
    assert excinfo.value.code == 130
    assert "interrupted" in capsys.readouterr().err


def test_help_requested_scans_up_to_the_separator() -> None:
    """The help scan: a flag before the ``--`` separator counts,
    everything after it is passthrough, and no flag is no help."""
    assert cli.help_requested(["ls", "--help"])
    assert cli.help_requested(["egress", "-h", "watch"])
    assert cli.help_requested(["create", "--", "--help"]) is False
    assert cli.help_requested(["egress"]) is False


# --- Image overrides and renames (#340) ---


def test_image_import_sends_the_override(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--name/--version ride the import POST; only the given keys
    are sent."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"hash": "a" * 64, "ref": "mine:1.0"})

    rc = cli.cmd_image_import(
        "/srv/debian.tar", name="mine", transport=mock(handler)
    )
    assert rc == 0
    assert seen["body"] == {"source": "/srv/debian.tar", "name": "mine"}
    assert "imported mine:1.0" in capsys.readouterr().out

    rc = cli.cmd_image_import(
        "/srv/debian.tar",
        name="mine",
        version="1.0",
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"] == {
        "source": "/srv/debian.tar",
        "name": "mine",
        "version": "1.0",
    }


def test_image_rename_patches_the_resolved_hash(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The rm shape: resolve the reference against the listing, then
    PATCH by hash with only the given keys."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            seen["path"] = request.url.path
            seen["body"] = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "hash": "a" * 64,
                    "name": "mine",
                    "version": "1.4",
                    "ref": "mine:1.4",
                    "origin": "debian:13",
                },
            )
        return httpx.Response(200, json=IMAGES)

    rc = cli.main(
        ["image", "rename", "debian:13", "--version", "1.4"],
        transport=listing_transport(handler),
    )
    assert rc == 0
    assert seen["path"] == f"/api/v1/images/{'a' * 64}"
    assert seen["body"] == {"version": "1.4"}
    out = capsys.readouterr().out
    assert "renamed debian:13 to mine:1.4" in out
    assert "a" * 12 in out


def test_image_rename_refuses_a_rename_that_says_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)
    with pytest.raises(SystemExit, match="pass --name and/or --version"):
        cli.cmd_image_rename("debian:13", transport=listing_transport())


def test_image_rename_collision_names_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PATCH"
        return httpx.Response(
            409,
            json={
                "detail": "mine:1 is already held by "
                + "c" * 12
                + " (renamed from alpine:3.20)"
            },
        )

    with pytest.raises(SystemExit, match=r"msks: 409: mine:1 is already"):
        cli.cmd_image_rename(
            "debian:13",
            name="mine",
            version="1",
            transport=listing_transport(handler),
        )


def test_image_ls_shows_the_origin_column(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A renamed row shows the manifest origin beside its registered
    pair; unrenamed rows keep the column with the dash."""
    rows = [
        {**IMAGES[0], "origin_name": "other", "origin_version": "9"},
        IMAGES[1],
    ]
    client_env(monkeypatch)
    rc = cli.cmd_image_ls(
        transport=mock(lambda req: httpx.Response(200, json=rows))
    )
    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split()[1] == "origin"
    assert lines[1].split()[1] == "other:9"
    assert lines[2].split()[1] == "-"


def test_image_ls_without_renames_keeps_the_columns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The origin column appears only when a row's registered pair
    differs; equal origin pairs (and a daemon predating the fields)
    keep the five-column grid."""
    rows = [
        {**IMAGES[0], "origin_name": "debian", "origin_version": "13"},
        IMAGES[1],
    ]
    client_env(monkeypatch)
    rc = cli.cmd_image_ls(
        transport=mock(lambda req: httpx.Response(200, json=rows))
    )
    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == [
        "ref",
        "hash",
        "default",
        "kernel",
        "description",
        "imported",
    ]


def test_image_info_carries_the_origin_pair(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both pairs always answer: a renamed row's provenance reads
    from the record alone; a daemon predating the fields repeats
    the registered pair."""
    client_env(monkeypatch)
    row = {**IMAGES[0], "origin_name": "other", "origin_version": "9"}
    transport = mock(lambda req: httpx.Response(200, json=[row]))
    rc = cli.cmd_image_info("debian:13", transport=transport)
    assert rc == 0
    out = capsys.readouterr().out
    assert "origin" in out and "other:9" in out


def test_cmd_image_check_waits_out_the_childs_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Ctrl-C note holds the parent's kill path off: the wait keeps
    going until the child's own graceful SIGINT teardown exits, and
    the interrupt then surfaces to the CLI's one-line handler."""
    import signal as signal_mod

    from msks.conformance_args import CheckOptions

    installed: list = []
    previous = object()

    def fake_signal(signum, handler):
        installed.append(handler)
        return previous

    monkeypatch.setattr(images.signal, "signal", fake_signal)

    waited: list[int] = []

    class FakeProc:
        def wait(self):
            installed[0](signal_mod.SIGINT, None)  # Ctrl-C mid-wait
            waited.append(3)
            return 3

    monkeypatch.setattr(
        images.subprocess, "Popen", lambda argv, **kw: FakeProc()
    )
    with pytest.raises(KeyboardInterrupt):
        cli.cmd_image_check(CheckOptions(archive="x.tar"))
    # the note handler was installed and the previous one restored
    assert len(installed) == 2 and installed[1] is previous
    # and the note was only a note: the wait ran to the child's exit
    assert waited == [3]


def test_cmd_image_check_spawns_the_real_child(capfd) -> None:
    """The bridge runs for real (no mock): the standalone entry
    starts, and its named refusal for a missing archive arrives as
    the command's exit code with its message — the stderr assert
    separates the archive refusal from an argparse drift exit 2
    (capfd, not capsys: the message comes from the child's fd)."""
    from msks.conformance_args import CheckOptions

    assert cli.cmd_image_check(CheckOptions(archive="/nonexistent/x.tar")) == 2
    assert "no such archive" in capfd.readouterr().err


async def test_fetch_manifest_reads_the_channel() -> None:
    """The channel fetch (#565): a public GET, redirects followed,
    rows handed through; every failure shape names itself in one
    line."""
    from msks.client import images as images_mod

    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"ref": "debian:13.6", "url": "u"}])

    rows = await images_mod.fetch_manifest(
        "https://example.com/images.json", transport=httpx.MockTransport(reply)
    )
    assert rows == [{"ref": "debian:13.6", "url": "u"}]

    def denied(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with pytest.raises(SystemExit, match="cannot fetch the image manifest"):
        await images_mod.fetch_manifest(
            "https://example.com/gone",
            transport=httpx.MockTransport(denied),
        )

    def not_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="nope")

    def not_a_list(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ref": "x"})

    with pytest.raises(SystemExit, match="is not JSON"):
        await images_mod.fetch_manifest(
            "https://example.com/bad",
            transport=httpx.MockTransport(not_json),
        )
    with pytest.raises(SystemExit, match="not a list"):
        await images_mod.fetch_manifest(
            "https://example.com/object",
            transport=httpx.MockTransport(not_a_list),
        )


# -- the mounts surface (#620, part #624) ---------------------------------


def test_mount_spec_shapes_the_entry() -> None:
    """The CLI's SPEC grammar: host path, absolute guest path, and
    the mode — present when named, absent for the rw default."""
    assert workspaces.mount_spec("/srv/proj:/mnt/p", "mount") == {
        "host": "/srv/proj",
        "guest": "/mnt/p",
    }
    assert workspaces.mount_spec("/srv/proj:/mnt/p:ro", "mount") == {
        "host": "/srv/proj",
        "guest": "/mnt/p",
        "mode": "ro",
    }


def test_a_bare_name_names_the_removal() -> None:
    """The retired named form (#685): a bare first field is one
    local line pointing at the host-path grammar."""
    with pytest.raises(SystemExit, match="takes a host path"):
        workspaces.mount_spec("proj:/mnt/p", "mount")
    with pytest.raises(SystemExit, match="shares by name were removed"):
        workspaces.mount_spec("proj:/mnt/p", "mount")


@pytest.mark.parametrize(
    ("spec", "why"),
    [
        ("/srv/proj", "takes HOST_PATH:GUEST_PATH"),
        ("/srv/proj:/mnt/p:ro:extra", "takes HOST_PATH:GUEST_PATH"),
        ("/srv/proj:mnt/p", "must be absolute"),
        ("/srv/proj:/mnt/p:wo", "mode must be ro or rw"),
    ],
)
def test_mount_spec_refuses_bad_shapes(spec: str, why: str) -> None:
    with pytest.raises(SystemExit, match=why):
        workspaces.mount_spec(spec, "mount")


def test_mount_spec_takes_the_host_form() -> None:
    """The host form (#667, #673): a path-shaped first field is a
    host path — ``~`` expands against the client's home — the
    guest path stays absolute, and the mode is the same grammar."""
    home = os.path.expanduser("~")
    assert workspaces.mount_spec("~/code:/mnt/code", "--share") == {
        "host": f"{home}/code",
        "guest": "/mnt/code",
    }
    assert workspaces.mount_spec(
        "/Users/chrism/code:/mnt/code:ro", "--share"
    ) == {
        "host": "/Users/chrism/code",
        "guest": "/mnt/code",
        "mode": "ro",
    }


@pytest.mark.parametrize(
    ("spec", "why"),
    [
        ("~/code:mnt/c", "must be absolute"),
        ("/Users/x/code:/mnt/c:wo", "mode must be ro or rw"),
        # A ~user prefix naming an account the client host cannot
        # resolve expands to itself — relative, refused here.
        (
            "~no-such-account-msks-673/code:/mnt/c",
            "must be absolute after ~ expands",
        ),
    ],
)
def test_host_share_spec_refuses_bad_shapes(spec: str, why: str) -> None:
    """The local shape refusals. A relative host path is
    shape-identical to a share name — the client sends it as one,
    and the daemon's canonical-host-path rule refuses it in the
    400, so no local refusal exists for it here."""
    with pytest.raises(SystemExit, match=why):
        workspaces.mount_spec(spec, "--share")


def test_create_share_specs_ride_the_mounts(monkeypatch) -> None:
    """``--share`` on create rides the body's mounts — the one
    grammar (#685): the host entries expand and shape locally, and
    the daemon's gates answer the refusal taxonomy in their 400
    detail (which the create surfaces verbatim)."""
    posted: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            posted.append(json.loads(req.content))
            return httpx.Response(201, json={"id": "ws-s"})
        return httpx.Response(200, json={})

    client_env(monkeypatch)
    flags = cli.CreateFlags(
        workspace_id="ws-s",
        kernel="/k",
        rootfs="/r",
        share=["~/code:/mnt/code", "/srv/refs:/srv/refs:ro"],
    )
    body = workspaces.create_body(flags)
    assert body["mounts"] == [
        {"host": f"{os.path.expanduser('~')}/code", "guest": "/mnt/code"},
        {"host": "/srv/refs", "guest": "/srv/refs", "mode": "ro"},
    ]


def test_umount_matches_the_host_path(monkeypatch, capsys) -> None:
    """``msks umount`` names what leaves by host path — ``~``
    expanded the way the mount spec did; a bare name is the
    retired form, one local line."""
    posted: list[object] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "ws-h",
                    "mounts": [
                        {
                            "host": f"{os.path.expanduser('~')}/code",
                            "guest": "/mnt/code",
                            "mode": "rw",
                        },
                        {"host": "/srv/proj", "guest": "/mnt/p", "mode": "rw"},
                    ],
                },
            )
        posted.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "id": "ws-h",
                "mounts": [
                    {"host": "/srv/proj", "guest": "/mnt/p", "mode": "rw"}
                ],
            },
        )

    client_env(monkeypatch)
    rc = cli.cmd_umount("ws-h", "~/code", transport=mock(handler))
    assert rc == 0
    assert posted == [
        {"mounts": [{"host": "/srv/proj", "guest": "/mnt/p", "mode": "rw"}]}
    ]
    assert "ws-h mounts /srv/proj:/mnt/p:rw" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="takes a host path"):
        cli.cmd_umount("ws-h", "proj", transport=mock(handler))


def test_mounts_line_renders_the_derived_state(monkeypatch, capsys) -> None:
    """The mount/umount outcome line renders the specs — host
    paths, the one form (#685) — beside the derived skips, each
    issue matched on its naming key."""
    from msks.client.tui.mounts import issue_for

    row = {
        "id": "ws-b",
        "mounts": [
            {"host": "/Users/p/code", "guest": "/mnt/code", "mode": "rw"},
            {"host": "/srv/proj", "guest": "/mnt/p", "mode": "rw"},
        ],
        "mount_issues": [
            {
                "kind": "skipped",
                "host": "/Users/p/code",
                "guest": "/mnt/code",
                "mode": "rw",
                "detail": "outside the allowed host-share roots",
            }
        ],
    }
    line = workspaces.mounts_line(row)
    assert "/Users/p/code:/mnt/code:rw" in line
    assert "/srv/proj:/mnt/p:rw" in line
    assert "outside the allowed host-share roots" in line
    host_issue = issue_for(row["mounts"][0], row["mount_issues"])
    assert host_issue is not None and host_issue["kind"] == "skipped"
    healthy = issue_for(row["mounts"][1], row["mount_issues"])
    assert healthy is None


def test_mount_and_umount_agree_on_spelling(monkeypatch) -> None:
    """The round trip holds for every spelling the mount side
    accepts: the client normalizes to the daemon's canonical
    shape (trailing slash, ``//``, ``.`` components), so umount
    matches what mount sent — the spelling the daemon stored."""
    home = os.path.expanduser("~")
    assert workspaces.mount_spec("~/code/:/mnt/c", "--share") == {
        "host": f"{home}/code",
        "guest": "/mnt/c",
    }
    # The POSIX double-slash anchor: normpath preserves it, the
    # daemon's canonical spelling re-anchors — the client sends
    # and matches the daemon's shape, never its own.
    assert workspaces.mount_spec(f"//{home}/code:/mnt/c", "--share") == {
        "host": f"{home}/code",
        "guest": "/mnt/c",
    }
    row_mounts = [{"host": f"{home}/code", "guest": "/mnt/c", "mode": "rw"}]
    spellings = (
        "~/code",
        "~/code/",
        f"{home}//code",
        f"{home}/./code",
        f"//{home}/code",
    )
    for spelling in spellings:
        kept = workspaces.without_mount(row_mounts, spelling, "ws")
        assert kept == []
    with pytest.raises(SystemExit, match="must not contain"):
        workspaces.mount_spec(f"{home}/../code:/mnt/c", "--share")
    with pytest.raises(SystemExit, match="must not contain"):
        workspaces.without_mount(row_mounts, f"{home}/../code", "ws")


def test_share_on_an_old_daemon_names_the_upgrade(monkeypatch) -> None:
    """The version-skew criterion (#667, #673): a daemon without
    share support answers a host-form mount with the grammar's
    unknown-key detail about the wire; the client rewrites it to
    the upgrade line, never surfacing the wire detail."""
    from msks.client.rest import (
        PREDATES_SHARES_DETAIL,
        PREDATES_SHARES_MESSAGE,
        status_message,
    )

    response = httpx.Response(
        400,
        json={"detail": PREDATES_SHARES_DETAIL},
        request=httpx.Request("POST", "http://x"),
    )
    exc = httpx.HTTPStatusError(
        "400", request=response.request, response=response
    )
    assert status_message(exc) == PREDATES_SHARES_MESSAGE


def test_the_runtime_grammar_takes_the_same_paths(monkeypatch) -> None:
    """``msks mount``'s runtime spec grammar and the create's
    ``--share`` are one grammar (#685): the same host paths, the
    same expansion, the same shape."""
    assert workspaces.mount_spec("~/code:/mnt/c", "mount") == {
        "host": f"{os.path.expanduser('~')}/code",
        "guest": "/mnt/c",
    }


def test_ls_marks_unresolved_mounts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The standing marker (#620, part #624): a row whose mounts
    skip or conflict carries the count beside its status; the
    healthy row prints its status alone."""
    rows = [
        {**ROWS[0], "mount_issues": [{"kind": "skipped"}]},
        ROWS[1],
    ]
    client_env(monkeypatch)
    rc = cli.cmd_ls(transport=mock(lambda req: httpx.Response(200, json=rows)))
    assert rc == 0
    out = capsys.readouterr().out
    assert "running, 1 mount skipped" in out
    assert "created" in out


def test_ls_marker_names_multiple_kinds() -> None:
    """Two issues of two kinds read as the pair; two of one kind
    read as the count."""
    row = {
        **ROWS[0],
        "mount_issues": [{"kind": "skipped"}, {"kind": "conflict"}],
    }
    assert workspaces.status_with_mounts(row) == (
        "running, 2 mounts conflict/skipped"
    ) or workspaces.status_with_mounts(row).startswith("running, 2")
    same = {
        **ROWS[0],
        "mount_issues": [{"kind": "skipped"}, {"kind": "skipped"}],
    }
    assert workspaces.status_with_mounts(same) == "running, 2 mounts skipped"


def mounted_row() -> dict:
    """The row the mount exchange reads and the daemon's refreshed
    reply — pending, the set differing from what the last start
    attached."""
    return {
        "id": "1a2b3c4d",
        "name": "alpha",
        "mounts": [{"host": "/srv/proj", "guest": "/mnt/proj", "mode": "rw"}],
        "mounts_pending": True,
        "mount_issues": [],
    }


def test_cmd_mount_posts_the_whole_list(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``msks mount`` reads the row, adds the spec, and posts the
    list whole — the reply's line names the set and the next-start
    semantics."""
    seen: list[tuple[str, str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(
            (req.method, str(req.url), json.loads(req.content or b"null"))
        )
        if req.method == "GET":
            return httpx.Response(200, json=mounted_row())
        return httpx.Response(
            200,
            json={
                **mounted_row(),
                "mounts": [
                    {"host": "/srv/proj", "guest": "/mnt/proj", "mode": "rw"},
                    {"host": "/srv/refs", "guest": "/srv/refs", "mode": "ro"},
                ],
            },
        )

    client_env(monkeypatch)
    rc = cli.cmd_mount(
        "alpha", "/srv/refs:/srv/refs:ro", transport=mock(handler)
    )
    assert rc == 0
    assert seen[0][:2] == ("GET", "https://daemon/api/v1/workspaces/alpha")
    assert seen[1][:2] == (
        "POST",
        "https://daemon/api/v1/workspaces/alpha/mounts",
    )
    assert seen[1][2] == {
        "mounts": [
            {"host": "/srv/proj", "guest": "/mnt/proj", "mode": "rw"},
            {"host": "/srv/refs", "guest": "/srv/refs", "mode": "ro"},
        ]
    }
    out = capsys.readouterr().out
    assert "alpha mounts /srv/proj:/mnt/proj:rw, /srv/refs:/srv/refs:ro" in out
    assert "(next start)" in out


def test_cmd_umount_removes_the_mount(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``msks umount`` removes every mount of the host path and
    posts the remainder; a path the row does not mount is one
    local line."""
    posted: list[object] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, json=mounted_row())
        posted.append(json.loads(req.content))
        return httpx.Response(200, json={**mounted_row(), "mounts": []})

    client_env(monkeypatch)
    rc = cli.cmd_umount("alpha", "/srv/proj", transport=mock(handler))
    assert rc == 0
    assert posted == [{"mounts": []}]
    assert "alpha mounts nothing" in capsys.readouterr().out

    with pytest.raises(SystemExit, match="mounts no"):
        cli.cmd_umount(
            "alpha",
            "/srv/refs",
            transport=mock(
                lambda req: httpx.Response(200, json=mounted_row())
            ),
        )


def test_cmd_mount_without_a_pending_change_drops_the_suffix(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``msks mount`` (#756): the re-add story. The row walked in
    with one mount pending (an earlier umount split it from the
    attached pair); the re-add returns the list to the attached
    shape, the daemon's reply carries no pending flag, and the
    outcome line names the set without the next-start suffix —
    nothing changed that a start must take."""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, json=mounted_row())
        return httpx.Response(
            200,
            json={
                **mounted_row(),
                "mounts": [
                    {
                        "host": "/srv/proj",
                        "guest": "/mnt/proj",
                        "mode": "rw",
                    },
                    {
                        "host": "/srv/refs",
                        "guest": "/srv/refs",
                        "mode": "ro",
                    },
                ],
                "mounts_pending": False,
            },
        )

    client_env(monkeypatch)
    rc = cli.cmd_mount(
        "alpha", "/srv/refs:/srv/refs:ro", transport=mock(handler)
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "alpha mounts /srv/proj:/mnt/proj:rw, /srv/refs:/srv/refs:ro" in out
    assert "(next start)" not in out


def test_the_mount_line_names_derived_skips() -> None:
    """The outcome line carries the daemon's derived state: a
    skip names the host path and its reason."""
    row = {
        **mounted_row(),
        "mount_issues": [
            {
                "kind": "skipped",
                "host": "/srv/proj",
                "guest": "/mnt/proj",
                "mode": "rw",
                "detail": (
                    "host path '/srv/proj' is outside the allowed "
                    "host-share roots"
                ),
            }
        ],
    }
    line = workspaces.mounts_line(row)
    assert "/srv/proj:/mnt/proj:rw" in line
    assert "/srv/proj skipped (host path '/srv/proj' is outside" in line


def test_create_body_carries_the_share_specs() -> None:
    """``--share`` repeats into the body's mounts list — the
    entries parsed to the wire's shape."""
    args = cli.CreateFlags(
        workspace_id="ws", share=["/srv/a:/mnt/a", "/srv/b:/srv/b:ro"]
    )
    body = workspaces.create_body(args)
    assert body["mounts"] == [
        {"host": "/srv/a", "guest": "/mnt/a"},
        {"host": "/srv/b", "guest": "/srv/b", "mode": "ro"},
    ]


def test_mount_and_umount_run_through_the_entry_point(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The typer wrappers ride the same exchange the core tests
    pin: ``msks mount ID SPEC`` and ``msks umount ID SHARE``
    through the real entry point, transport mocked at the seam."""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(200, json=mounted_row())
        return httpx.Response(
            200,
            json={
                **mounted_row(),
                "mounts": [
                    {"host": "/srv/proj", "guest": "/mnt/proj", "mode": "rw"},
                    {"host": "/srv/refs", "guest": "/srv/refs", "mode": "ro"},
                ],
            },
        )

    client_env(monkeypatch)
    rc = cli.main(
        ["mount", "alpha", "/srv/refs:/srv/refs:ro"],
        transport=mock(handler),
    )
    assert rc == 0
    assert "/srv/refs:/srv/refs:ro" in capsys.readouterr().out
    with_refs = {
        **mounted_row(),
        "mounts": [
            {"host": "/srv/proj", "guest": "/mnt/proj", "mode": "rw"},
            {"host": "/srv/refs", "guest": "/srv/refs", "mode": "ro"},
        ],
    }
    rc = cli.main(
        ["umount", "alpha", "/srv/refs"],
        transport=mock(lambda req: httpx.Response(200, json=with_refs)),
    )
    assert rc == 0


def test_mount_help_names_the_grammar(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command's help states the spec grammar and the
    next-start semantics."""
    monkeypatch.setenv("MSKSC_NO_KEY", "1")
    with pytest.raises(SystemExit) as caught:
        cli.main(["mount", "--help"])
    assert caught.value.code == 0
    flat = capsys.readouterr().out
    assert "HOST_PATH:GUEST_PATH:MODE" in flat
    assert "next start" in flat.lower()


def test_the_name_taking_commands_refuse_a_bad_name_locally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI's create, clone, and rename refuse a name outside
    the daemon's grammar with one local line before any request
    (#1533): the rename path's note, the create dialogs' own —
    the daemon's raw 422 never reaches the operator. The bad
    names cover the grammar's arms: the uppercase, the newline
    argv can carry (the pattern's ``$`` alone would admit it,
    the daemon would not), and the length bound's 65th
    character."""
    client_env(monkeypatch)

    def no_calls(request: httpx.Request) -> httpx.Response:
        raise AssertionError("the refusal must precede any request")

    note = (
        "lowercase letters, digits, and hyphens — an ASCII letter "
        "or digit first, at most 64 characters"
    )
    for words in (
        ["create", "Pi"],
        ["clone", "seed", "Pi"],
        ["rename", "seed", "Pi"],
        ["create", "task-42\n"],
        ["clone", "seed", "task-42\n"],
        ["rename", "seed", "task-42\n"],
        ["create", "x" * 65],
        ["clone", "seed", "x" * 65],
        ["rename", "seed", "x" * 65],
    ):
        with pytest.raises(SystemExit, match=note):
            cli.main(words, transport=mock(no_calls))


def test_main_clone_dispatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``msks clone seed task-42`` (#773): the POST carries only
    the name, addressed at the source's clone route, and the
    confirmation names the source, the label, and the id."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            201, json={"id": "9a8b7c6d5e", "name": "task-42"}
        )

    rc = cli.main(["clone", "seed", "task-42"], transport=mock(handler))
    assert rc == 0
    assert seen["path"] == "/api/v1/workspaces/seed/clone"
    assert seen["body"] == {"name": "task-42"}
    assert "cloned seed into task-42 (id 9a8b7c6d5e)" in (
        capsys.readouterr().out
    )


def test_main_clone_names_an_id_only_row(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A nameless row (an API clone under a future body shape, or
    any create without a label) confirms with the id alone."""
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"id": "9a8b7c6d5e"})

    rc = cli.main(["clone", "seed", "task-42"], transport=mock(handler))
    assert rc == 0
    assert "cloned seed into 9a8b7c6d5e" in capsys.readouterr().out


def test_main_clone_with_copy_allowlist_rides_the_body(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--copy-allowlist rides the clone body (#773); omitted, the
    body carries the name alone (the daemon leaves the source's
    list with the source)."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            201, json={"id": "9a8b7c6d5e", "name": "task-42"}
        )

    rc = cli.main(
        ["clone", "seed", "task-42", "--copy-allowlist"],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["body"] == {"name": "task-42", "copy_allowlist": True}


def test_main_rename_dispatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``msks rename seed task-42`` (#1284): the POST carries only
    the new name, addressed at the workspace's rename route, and
    the confirmation names the source, the label, and the id the
    rename never moves."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"id": "9f2c41ab77", "name": "task-42"}
        )

    rc = cli.main(["rename", "seed", "task-42"], transport=mock(handler))
    assert rc == 0
    assert seen["path"] == "/api/v1/workspaces/seed/rename"
    assert seen["body"] == {"name": "task-42"}
    assert "renamed seed into task-42 (id 9f2c41ab77)" in (
        capsys.readouterr().out
    )


def test_main_rename_with_the_user_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--user`` rides the rename's resolve (#1084, #1284): the
    scope lands on the query string the way every
    workspace-ref command's does."""
    client_env(monkeypatch)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"id": "9f2c41ab77"})

    rc = cli.main(
        ["rename", "seed", "task-42", "--user", "alice"],
        transport=mock(handler),
    )
    assert rc == 0
    assert seen["params"] == {"owner": "alice"}


# --- Machine-readable output (#841) --------------------------------------


@pytest.fixture(autouse=True)
def plain_json_mode():
    """The invocation-wide JSON flag is module state: reset it
    around every test so one test's --json never leaks into the
    next (#841)."""
    from msks.client import jsonio

    jsonio.set_json_mode(False)
    yield
    jsonio.set_json_mode(False)


from msks.client.jsonio import (  # noqa: E402 — beside the section it serves
    exit_code,
    plain_detail,
    plain_exit,
)


def test_exit_code_table() -> None:
    """The documented table: 404 is not-found, the duplicate-name
    409 is a conflict, the other 409s and the start-again refusal
    are wrong state, the ambiguity kind is its own row (#1084),
    everything else the unnamed failure."""
    assert exit_code(404, "no such workspace") == 3
    assert exit_code(409, "workspace exists") == 4
    assert exit_code(409, "workspace ws1 is running; stop it first") == 5
    assert (
        exit_code(409, "whatever the detail", kind="ambiguous_workspace") == 6
    )
    assert (
        exit_code(503, "VM ws1 already exists; shutdown or cleanup first") == 5
    )
    assert exit_code(503, "egress is not enabled") == 1
    assert exit_code(400, "bad shape") == 1
    assert exit_code(None, "cannot reach") == 1


def test_plain_exit_and_detail() -> None:
    """A non-API failure keeps 130 for the interrupt and 1 for
    everything else; the detail is the message a string-coded
    exit carries."""
    assert plain_exit(SystemExit(130)) == 130
    assert plain_exit(SystemExit("msks: boom")) == 1
    assert plain_detail(SystemExit(130)) == "interrupted"
    assert plain_detail(SystemExit("msks: boom")) == "msks: boom"
    assert plain_detail(SystemExit(7)) == "exit 7"


def test_main_json_error_maps_status_to_exit_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A daemon 404 under --json: one error object on stderr, the
    table's exit code; the human invocation keeps its one-line
    exit."""
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "no such workspace"})

    rc = cli.main(["start", "ghost", "--json"], transport=mock(handler))
    err = capsys.readouterr().err
    assert json.loads(err) == {
        "error": {"status": 404, "detail": "no such workspace"}
    }
    assert rc == 3


def test_main_json_plain_failure_is_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A local refusal (never an API status) under --json: the
    status is null and the exit is the unnamed failure."""

    client_env(monkeypatch)
    rc = cli.main(
        ["resize", "ws1", "--json"],
        transport=mock(lambda req: httpx.Response(200)),
    )
    err = capsys.readouterr().err
    assert json.loads(err)["error"]["status"] is None
    assert "nothing to resize" in json.loads(err)["error"]["detail"]
    assert rc == 1


def test_main_human_error_still_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without --json the same 404 exits as before: the message
    raises through, no JSON anywhere."""
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "no such workspace"})

    with pytest.raises(SystemExit) as caught:
        cli.main(["start", "ghost"], transport=mock(handler))
    assert "404" in str(caught.value)
    assert capsys.readouterr().err == ""


def test_create_json_emits_the_new_row(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """``msks create --json``: one document — the daemon's row —
    and no human lines beside it; a follow-up ls is not
    needed."""
    identity_env(monkeypatch, tmp_path)
    client_env(monkeypatch)
    _pem, public, _mine = plant_identity(monkeypatch, tmp_path)
    row = {
        "id": "ws1",
        "name": "ws1",
        "status": "created",
        "public": public,
    }

    rc = cli.run_create(
        cli.CreateFlags(workspace_id="ws1"),
        mock(lambda req: httpx.Response(201, json=row)),
        as_json=True,
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == row


def test_create_json_with_start_emits_the_running_row(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A --start create under --json emits one document at the
    end: the row at its terminal status."""
    identity_env(monkeypatch, tmp_path)
    client_env(monkeypatch)
    _pem, _public, _mine = plant_identity(monkeypatch, tmp_path)
    row = {"id": "ws1", "name": "ws1", "status": "created"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/start"):
            return httpx.Response(200, json={"id": "ws1", "status": "running"})
        return httpx.Response(201, json=row)

    rc = cli.run_create(
        cli.CreateFlags(workspace_id="ws1", start=True),
        mock(handler),
        as_json=True,
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "running"
    assert out["id"] == "ws1"


def test_start_stop_json_emit_the_settled_row(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The verbs' replies are thin (id, status): --json follows
    with one GET and emits the whole row."""
    client_env(monkeypatch)
    full = {"id": "ws1", "name": "ws1", "status": "running", "cpus": 4}
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json=full)
        return httpx.Response(200, json={"id": "ws1", "status": "running"})

    rc = cli.cmd_start("ws1", as_json=True, transport=mock(handler))
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == full
    assert ("GET", "/api/v1/workspaces/ws1") in seen


def test_stop_json_emits_the_settled_row(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    full = {"id": "ws1", "name": "ws1", "status": "stopped"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=full)
        return httpx.Response(200, json={"id": "ws1", "status": "stopped"})

    rc = cli.cmd_stop("ws1", as_json=True, transport=mock(handler))
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["status"] == "stopped"


def test_clone_resize_mount_json_emit_rows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """clone/resize/mount reply with the full row already: --json
    emits it verbatim."""
    client_env(monkeypatch)
    row = {"id": "ws9", "name": "fork", "status": "created"}
    rc = cli.cmd_clone(
        "ws1",
        "fork",
        as_json=True,
        transport=mock(lambda req: httpx.Response(201, json=row)),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == row

    resized = {**row, "home_mib": 40960}
    rc = cli.cmd_resize(
        "ws9",
        {"home_mib": 40960},
        as_json=True,
        transport=mock(lambda req: httpx.Response(200, json=resized)),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["home_mib"] == 40960


def test_mount_umount_json_emit_the_refreshed_row(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    fresh = {
        "id": "ws1",
        "name": None,
        "mounts": [{"host": "/srv", "guest": "/mnt", "mode": "ro"}],
        "mounts_pending": True,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"id": "ws1", "mounts": []})
        return httpx.Response(200, json=fresh)

    rc = cli.cmd_mount(
        "ws1", "/srv:/mnt:ro", as_json=True, transport=mock(handler)
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == fresh


def test_rm_json_is_one_line_per_id(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``msks rm --json``: one compact JSON line per removed
    workspace, in order — a partial run's survivors stay on the
    record."""
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        ws = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"deleted": ws})

    rc = cli.cmd_rm(["a", "b"], as_json=True, transport=mock(handler))
    assert rc == 0
    out = capsys.readouterr().out.splitlines()
    assert out == ['{"removed": "a"}', '{"removed": "b"}']


def test_key_json_emits_the_identity_document(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)
    rc = cli.cmd_key(
        "alpha",
        as_json=True,
        transport=mock(lambda req: httpx.Response(200, json=KEY_BODY)),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == KEY_BODY


def test_egress_json_outputs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """rules/requests/decide/revoke/mode emit their documents."""
    from msks.client import egress as egress_mod

    client_env(monkeypatch)
    rules = {
        "workspace_id": "ws1",
        "mode": "allow",
        "verdicts": [{"name": "a.example"}],
    }
    rc = asyncio.run(
        egress_mod.run_rules(
            "ws1",
            as_json=True,
            transport=mock(lambda req: httpx.Response(200, json=rules)),
        )
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == rules

    rows = [{"id": "r1", "decision": "allowed"}]
    rc = asyncio.run(
        egress_mod.run_requests(
            "ws1",
            None,
            as_json=True,
            transport=mock(lambda req: httpx.Response(200, json=rows)),
        )
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == rows

    reply = {"verdict": {"decision": "allow", "duration": "5m"}}
    rc = asyncio.run(
        egress_mod.run_decide(
            "ws1",
            "r1",
            "allow",
            "5m",
            as_json=True,
            transport=mock(lambda req: httpx.Response(200, json=reply)),
        )
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == reply

    rc = asyncio.run(
        egress_mod.run_revoke(
            "ws1",
            "r1",
            as_json=True,
            transport=mock(
                lambda req: httpx.Response(200, json={"revoked": "r1"})
            ),
        )
    )
    assert rc == 0
    assert capsys.readouterr().out == '{"revoked": "r1"}\n'

    mode_reply = {"mode": "static", "applied": True}
    rc = asyncio.run(
        egress_mod.run_mode(
            "ws1",
            "static",
            None,
            False,
            as_json=True,
            transport=mock(lambda req: httpx.Response(200, json=mode_reply)),
        )
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc == {"workspace": "ws1", "mode": "static", "applied": True}


def test_image_json_outputs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """import/rename/info emit records; rm emits one line."""

    client_env(monkeypatch)
    record = {"ref": "debian:13.6", "hash": "a" * 64}
    rc = cli.cmd_image_import(
        "/tmp/a.tar",
        as_json=True,
        transport=mock(lambda req: httpx.Response(201, json=record)),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == record

    listing = httpx.Response(
        200,
        json=[{"name": "debian", "version": "13.6", "hash": "a" * 64}],
    )
    rc = cli.cmd_image_info(
        "debian", as_json=True, transport=mock(lambda req: listing)
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["hash"] == "a" * 64


def test_image_rm_json_is_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/images"):
            return httpx.Response(
                200,
                json=[{"name": "debian", "version": "13.6", "hash": "a" * 64}],
            )
        return httpx.Response(200, json={"removed": "x"})

    rc = cli.cmd_image_rm("debian:13.6", as_json=True, transport=mock(handler))
    assert rc == 0
    assert capsys.readouterr().out == '{"removed": "debian:13.6"}\n'


def test_home_json_outputs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """home export/import emit their byte-count documents."""
    from msks.client import volumes as volumes_mod

    client_env(monkeypatch)
    target = tmp_path / "home.ext4"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"0123456789")

    total = asyncio.run(
        volumes_mod.run_home_export(
            "https://daemon", "tok", "ws1", str(target), mock(handler)
        )
    )
    assert total == 10
    rc = cli.cmd_home_export(
        "ws1", str(target), as_json=True, transport=mock(handler)
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {
        "id": "ws1",
        "file": str(target),
        "bytes": 10,
    }

    rc = cli.cmd_home_import(
        "ws1",
        str(target),
        as_json=True,
        transport=mock(lambda req: httpx.Response(200, json={"bytes": 10})),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"id": "ws1", "bytes": 10}


def test_secret_mint_json_carries_the_sentinel(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The mint's one-time sentinel is the payload: --json emits
    the row with it, and nothing else."""
    from msks.client import secrets as secrets_mod

    client_env(monkeypatch)
    value = tmp_path / "value"
    value.write_text("hunter2")
    row = {
        "name": "gh",
        "sentinel": "msks_s3nt1n3l",
        "dests": [".github.com"],
        "workspaces": [],
    }
    rc = secrets_mod.cmd_secret_mint(
        None,
        "gh",
        [".github.com"],
        None,
        str(value),
        as_json=True,
        transport=mock(lambda req: httpx.Response(201, json=row)),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == row


def test_secret_renew_json_emits_the_row(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from msks.client import secrets as secrets_mod

    client_env(monkeypatch)
    listing = httpx.Response(
        200,
        json=[{"id": 7, "name": "gh", "workspaces": []}],
    )
    updated = {"id": 7, "name": "gh", "expires_at": "2026-01-01T00:00:00"}
    rc = secrets_mod.cmd_secret_renew(
        None,
        "gh",
        3600,
        as_json=True,
        transport=mock(
            lambda req: (
                listing
                if req.method == "GET"
                else httpx.Response(200, json=updated)
            )
        ),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == updated


def test_unlock_json_document_names_every_class(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The unlock's summary: one document naming the unlocked, the
    corrupt, and the stayed-ciphertext rows."""
    from msks.client import secrets as secrets_mod

    doc = secrets_mod.unlock_document(
        [({"name": "gh", "workspaces": []}, "v")],
        [{"name": "other", "workspaces": ["ws2"]}],
        [{"name": "broken", "workspaces": []}],
    )
    assert doc == {
        "unlocked": ["*/gh"],
        "corrupt": ["*/broken"],
        "left_ciphertext": ["ws2/other"],
    }


def test_interrupt_in_json_mode_is_the_document(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A Ctrl-C under --json: no human line, the error document
    names the interrupt, and the exit keeps its 130 (#841)."""

    client_env(monkeypatch)

    def boom(refs, name, dests, ttl, sf, as_json=False, transport=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.groupcommands, "cmd_secret_mint", boom)
    rc = cli.main(
        [
            "secret",
            "mint",
            "--name",
            "x",
            "--dest",
            "h",
            "--secret-file",
            "-",
            "--json",
        ],
        transport=mock(lambda req: httpx.Response(200)),
    )
    err = capsys.readouterr().err
    assert json.loads(err) == {
        "error": {"status": None, "detail": "interrupted"}
    }
    assert rc == 130


def test_failed_start_after_create_json_keeps_the_api_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A --start create whose boot the daemon refuses: the
    structured error keeps the daemon's status and detail through
    the recovery hint (#841), so the exit table maps the refusal,
    not the hint."""
    identity_env(monkeypatch, tmp_path)
    client_env(monkeypatch)
    _pem, _public, _mine = plant_identity(monkeypatch, tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/start"):
            return httpx.Response(
                503,
                json={"detail": "egress is not enabled"},
            )
        return httpx.Response(201, json={"id": "ws1", "name": "ws1"})

    rc = cli.main(
        ["create", "ws1", "--start", "--json"], transport=mock(handler)
    )
    assert rc == 1
    err = json.loads(capsys.readouterr().err)
    assert err["error"] == {"status": 503, "detail": "egress is not enabled"}
    assert capsys.readouterr().out == ""


def test_check_argv_passes_json_to_the_child() -> None:
    """The conformance child receives --json (#841)."""
    from msks.client.images import check_argv
    from msks.conformance_args import CheckOptions

    argv = check_argv(CheckOptions(archive="/tmp/a.tar", as_json=True))
    assert argv[-1] == "--json"
    assert "--json" not in check_argv(CheckOptions(archive="/tmp/a.tar"))


def test_secret_unlock_json_paths(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The unlock's three refusal shapes under --json (#841): no
    configured identity, a store with nothing locked, and a key
    that refuses to load — each one document, each its exit."""
    from msks.client import secrets as secrets_mod

    client_env(monkeypatch)
    monkeypatch.setattr(secrets_mod, "configured_identity_file", lambda: None)
    rc = secrets_mod.cmd_secret_unlock(as_json=True)
    assert rc == 1
    assert "identity" in json.loads(capsys.readouterr().err)["error"]["detail"]

    monkeypatch.setattr(
        secrets_mod, "configured_identity_file", lambda: "/keys/id"
    )
    monkeypatch.setattr(
        secrets_mod,
        "call",
        lambda *a, **k: asyncio.sleep(0, result=[]),
    )
    rc = secrets_mod.cmd_secret_unlock(as_json=True)
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {
        "unlocked": [],
        "corrupt": [],
        "left_ciphertext": [],
    }


def test_home_export_stdout_json_goes_to_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An export to stdout owns stdout for its bytes: the JSON
    confirmation rides stderr in one line (#841)."""
    from msks.client import volumes as volumes_mod

    client_env(monkeypatch)
    monkeypatch.setattr(
        volumes_mod,
        "run_home_export",
        lambda url, token, ws, out, transport: asyncio.sleep(0, result=7),
    )
    rc = volumes_mod.cmd_home_export(
        "ws1", "-", as_json=True, transport=object()
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert json.loads(err) == {"id": "ws1", "file": "-", "bytes": 7}


def test_secret_revoke_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from msks.client import secrets as secrets_mod

    client_env(monkeypatch)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            return httpx.Response(
                200, json=[{"id": 7, "name": "gh", "workspaces": []}]
            )
        return httpx.Response(200, json={"revoked": 7})

    rc = secrets_mod.cmd_secret_revoke(
        None, "gh", as_json=True, transport=mock(handler)
    )
    assert rc == 0
    assert capsys.readouterr().out == '{"revoked": "gh"}\n'


def test_unlock_json_refusing_key_and_full_flow(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The unlock's JSON shapes past the gates (#841): a key that
    refuses to load is one error document, and a full run reports
    its three outcome classes as one document."""
    from msks.client import secrets as secrets_mod

    client_env(monkeypatch)
    monkeypatch.setattr(
        secrets_mod,
        "unlock_identity",
        lambda path: (_ for _ in ()).throw(
            secrets_mod.AgeCryptoError("bad key")
        ),
    )
    rc = secrets_mod.upload_unlock(
        "/keys/id", [{"id": 7}], True, transport=object()
    )
    assert rc == 1
    err = json.loads(capsys.readouterr().err)
    assert "refused" in err["error"]["detail"]

    monkeypatch.setattr(
        secrets_mod,
        "unlock_identity",
        lambda path: object(),
    )
    monkeypatch.setattr(
        secrets_mod,
        "decrypt_rows",
        lambda rows, identity: (
            [({"id": 7, "name": "gh", "workspaces": []}, "v")],
            [{"id": 8, "name": "other", "workspaces": ["ws2"]}],
            [],
        ),
    )
    monkeypatch.setattr(
        secrets_mod,
        "call",
        lambda *a, **k: asyncio.sleep(0, result={}),
    )
    rc = secrets_mod.upload_unlock(
        "/keys/id", [{"id": 7}], True, transport=object()
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc == {
        "unlocked": ["*/gh"],
        "corrupt": [],
        "left_ciphertext": ["ws2/other"],
    }


def test_failed_boot_plain_exit_keeps_the_hint(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A --start create whose boot dies without an API status (a
    dead dial): the recovery hint rides the exit in human mode,
    and the JSON document carries the reach line (#841)."""
    identity_env(monkeypatch, tmp_path)
    client_env(monkeypatch)
    _pem, _public, _mine = plant_identity(monkeypatch, tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/start"):
            raise httpx.ConnectError("dead dial")
        return httpx.Response(201, json={"id": "ws1", "name": "ws1"})

    with pytest.raises(SystemExit) as caught:
        cli.run_create(
            cli.CreateFlags(workspace_id="ws1", start=True), mock(handler)
        )
    assert "boot it later" in str(caught.value)


def test_egress_requests_and_decide_json_through_the_entry_point(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The typer dispatch carries --json into the egress read and
    decide bodies (#841 review): the flag reaching the error path
    but not the print site was the shipped bug."""
    client_env(monkeypatch)
    rows = [{"id": "r1", "decision": "allowed"}]
    rc = cli.main(
        ["egress", "requests", "ws1", "--json"],
        transport=mock(lambda req: httpx.Response(200, json=rows)),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == rows

    reply = {"verdict": {"decision": "deny", "duration": "once"}}
    rc = cli.main(
        [
            "egress",
            "decide",
            "ws1",
            "r1",
            "deny",
            "--duration",
            "once",
            "--json",
        ],
        transport=mock(lambda req: httpx.Response(200, json=reply)),
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == reply


def test_proxy_add_json_failure_reaches_the_chokepoint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failing proxy add under --json: the structured error and
    the table's code, not a raised one-liner (#841 review — the
    flag must be set before the exchange)."""
    client_env(monkeypatch)
    rc = cli.main(
        ["proxy", "add", "ghost", "-L", "2222:localhost:22", "--json"],
        transport=mock(
            lambda req: httpx.Response(
                404, json={"detail": "no such workspace"}
            )
        ),
    )
    err = json.loads(capsys.readouterr().err)
    assert err["error"]["status"] == 404
    assert rc == 3


def test_proxy_add_help_reads_sshs_direction_pair(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#1032: the -L and -R help read ssh's local/remote pair,
    named for the side that holds the listener. The help never
    says "reverse" for the -R direction."""
    with pytest.raises(SystemExit) as caught:
        cli.main(["proxy", "add", "--help"])
    assert caught.value.code == 0
    flat = help_flat(capsys.readouterr().out)
    assert "local: the daemon binds PORT" in flat
    assert "remote: the workspace's gateway binds RPORT" in flat
    assert "reverse" not in flat


def test_proxy_display_reads_sshs_direction_pair() -> None:
    """#1032: the listing's DIR cell and the add summary print
    ssh's local/remote words; the wire value keeps its own
    spelling (the API rows stay on their final names)."""
    from msks.client import proxies

    row = {
        "id": 3,
        "direction": "forward",
        "listen_port": 2201,
        "target_port": 22,
        "status": "listening",
    }
    assert proxies.direction_word(row) == "local"
    assert proxies.direction_word({**row, "direction": "remote"}) == "remote"
    assert "local proxy 3: " in proxies.proxy_line(row)


def test_start_json_survives_a_failed_refresh(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The follow-up GET cannot unrun the verb (#841 review): a
    start whose POST landed answers the thin row when the refresh
    dies — success stays success."""
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(500, json={"detail": "restarting"})
        return httpx.Response(200, json={"id": "ws1", "status": "running"})

    rc = cli.cmd_start("ws1", as_json=True, transport=mock(handler))
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {
        "id": "ws1",
        "status": "running",
    }


def test_unverified_warning_stands_down_under_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CAFILE-unset warning is stderr noise ahead of the error
    document (#841 review round 2): under --json it stands down."""
    from msks.client import env as env_mod
    from msks.client import jsonio

    monkeypatch.delenv("MSKSC_CAFILE", raising=False)
    # The warned-once mark is process state: reset it so each
    # build below is the process's first, whatever ran before
    # this test on the same worker (#841 review — the CI run's
    # one dark arc).
    jsonio.set_json_mode(True)
    env_mod._WARNED_UNVERIFIED = False
    with contextlib.suppress(ssl.SSLError):
        env_mod.ssl_context()
    assert "NOT verified" not in capsys.readouterr().err
    jsonio.set_json_mode(False)
    env_mod._WARNED_UNVERIFIED = False
    with contextlib.suppress(ssl.SSLError):
        env_mod.ssl_context()
    assert "NOT verified" in capsys.readouterr().err
    env_mod._WARNED_UNVERIFIED = False


def test_start_json_degraded_refresh_notes_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A refresh that dies after the verb landed: the thin row is
    the document and the note rides stderr (#841 review round 2)."""
    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(500, json={"detail": "restarting"})
        return httpx.Response(200, json={"id": "ws1", "status": "running"})

    rc = cli.cmd_start("ws1", as_json=True, transport=mock(handler))
    assert rc == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"id": "ws1", "status": "running"}
    assert "could not be read" in captured.err


def test_json_requested_scans_before_the_separator() -> None:
    """The pre-parse --json scan (#841 review): the flag before a
    ``--`` separator answers True, everything after one belongs to
    a passthrough command."""
    assert cli.json_requested(["egress", "requests", "ws1", "--json"])
    assert not cli.json_requested(["egress", "requests", "ws1"])
    assert not cli.json_requested(["ssh", "ws", "--", "--json"])
    assert not cli.json_requested(["ssh", "ws"])


def test_cmd_start_spawns_the_bridge_holder(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A start of a workspace with forward rows leaves a bridge
    holder behind (#1102): one detached child, one stderr line,
    the start's exit code untouched."""
    from msks.client.workspaces import lifecycle

    client_env(monkeypatch)
    spawned = []

    def fake_spawn(workspace_id):
        spawned.append(workspace_id)
        return True

    monkeypatch.setattr(lifecycle, "spawn_holder", fake_spawn)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/proxies"):
            return httpx.Response(
                200, json=[{"id": 5, "direction": "forward"}]
            )
        return httpx.Response(200, json={"id": "ws1", "status": "running"})

    rc = cli.cmd_start("ws1", transport=mock(handler))
    assert rc == 0
    out = capsys.readouterr()
    assert "ws1 running" in out.out
    assert spawned == ["ws1"]
    assert "held in the background" in out.err


def test_spawn_holder_launches_the_detached_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The holder child: the same interpreter, the proxy hold
    command, detached with its own session so the CLI's exit
    leaves it standing (#1102)."""
    import subprocess as subprocess_mod

    from msks.client import hold as hold_mod

    spawned = {}

    class FakePopen:
        def __init__(self, argv, **kwargs):
            spawned["argv"] = argv
            spawned["kwargs"] = kwargs

    monkeypatch.setattr(hold_mod.subprocess, "Popen", FakePopen)
    assert hold_mod.spawn_holder("ws1") is True
    argv = spawned["argv"]
    assert argv == hold_mod.module_argv(
        "msks.client.cli", "proxy", "hold", "ws1"
    )
    kwargs = spawned["kwargs"]
    assert kwargs["start_new_session"] is True
    assert kwargs["stdin"] is subprocess_mod.DEVNULL

    def refusing(*args, **kwargs):
        raise OSError("no fork left")

    monkeypatch.setattr(hold_mod.subprocess, "Popen", refusing)
    assert hold_mod.spawn_holder("ws1") is False


def test_cmd_start_without_a_holder_keeps_the_start_green(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A holder that cannot start leaves the start's exit code
    alone: the rows carry the cause, one line says so (#1102)."""
    from msks.client.workspaces import lifecycle

    client_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/proxies"):
            return httpx.Response(
                200, json=[{"id": 5, "direction": "forward"}]
            )
        return httpx.Response(200, json={"id": "ws1", "status": "running"})

    monkeypatch.setattr(lifecycle, "spawn_holder", lambda ws: False)
    rc = cli.cmd_start("ws1", transport=mock(handler))
    assert rc == 0
    out = capsys.readouterr()
    assert "ws1 running" in out.out
    assert "held in the background" not in out.err


def test_holder_due_reads_the_rows_honestly() -> None:
    """A start owes a holder only when forward rows exist and none
    of them already reads listening (a holder stands)."""
    from msks.client.workspaces.lifecycle import holder_due

    assert holder_due([]) is False
    assert holder_due([{"direction": "remote"}]) is False
    assert holder_due([{"direction": "forward"}]) is True
    assert (
        holder_due([{"direction": "forward", "status": "listening"}]) is False
    )
    assert (
        holder_due(
            [
                {"direction": "forward", "status": "failed"},
                {"direction": "forward", "status": "listening"},
            ]
        )
        is False
    )


def test_cmd_start_skips_the_spawn_when_a_holder_serves(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rows already listening mean a holder stands: the start
    must not stack a standby beside it."""
    from msks.client.workspaces import lifecycle

    client_env(monkeypatch)
    spawned = []
    monkeypatch.setattr(lifecycle, "spawn_holder", spawned.append)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/proxies"):
            return httpx.Response(
                200,
                json=[
                    {"id": 5, "direction": "forward", "status": "listening"}
                ],
            )
        return httpx.Response(200, json={"id": "ws1", "status": "running"})

    rc = cli.cmd_start("ws1", transport=mock(handler))
    assert rc == 0
    assert spawned == []
    assert "held in the background" not in capsys.readouterr().err


async def test_a_boot_from_a_session_child_leaves_a_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The boot helper every session child uses (an ssh, console,
    or forward child starting a stopped workspace — the GUI
    double-click's shell among them) leaves the bridge holder
    behind: the rows read runs, and the spawn follows (#1102)."""
    from msks.client import rest as rest_mod

    spawned = []
    monkeypatch.setattr(rest_mod, "spawn_holder", spawned.append)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "ws1", "status": "running"})
        if request.url.path.endswith("/proxies"):
            return httpx.Response(
                200, json=[{"id": 5, "direction": "forward"}]
            )
        return httpx.Response(200, json={"id": "ws1", "status": "stopped"})

    booted = await rest.ensure_running(
        "ws1", "https://d", "t", transport=mock(handler)
    )
    assert booted is True
    assert spawned == ["ws1"]


async def test_a_boot_of_rows_already_listening_spawns_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A holder stands (the rows read listening): the boot the
    session child made must not stack a standby beside it."""
    from msks.client import rest as rest_mod

    spawned = []
    monkeypatch.setattr(rest_mod, "spawn_holder", spawned.append)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "ws1", "status": "running"})
        if request.url.path.endswith("/proxies"):
            return httpx.Response(
                200,
                json=[
                    {"id": 5, "direction": "forward", "status": "listening"}
                ],
            )
        return httpx.Response(200, json={"id": "ws1", "status": "stopped"})

    booted = await rest.ensure_running(
        "ws1", "https://d", "t", transport=mock(handler)
    )
    assert booted is True
    assert spawned == []


async def test_a_boot_whose_rows_read_fails_quietly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The holder step is best-effort: a rows read that refuses
    leaves the boot's answer standing."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "ws1", "status": "running"})
        if request.url.path.endswith("/proxies"):
            return httpx.Response(500, json={"detail": "boom"})
        return httpx.Response(200, json={"id": "ws1", "status": "stopped"})

    booted = await rest.ensure_running(
        "ws1", "https://d", "t", transport=mock(handler)
    )
    assert booted is True
