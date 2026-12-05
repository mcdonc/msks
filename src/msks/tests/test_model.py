"""Model-layer tests: CRUD, tokens, bootstrap, status validation."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from msks.app import App, build_app
from msks.microvm import VmSpec
from msks.model import db as db_mod
from msks.model import hash_token, new_token
from msks.model import model as model_mod
from msks.model.db import BUSY_TIMEOUT_S, Base, engine_for
from msks.model.model import alembic_config
from msks.settings import ServerSettings, Settings
from sqlalchemy.exc import IntegrityError, OperationalError


@pytest.fixture
async def app_for(tmp_path: Path):
    """Build apps over a per-test database; every engine disposed on
    teardown so pooled sqlite connections close deterministically
    (no unclosed-database ResourceWarnings from the GC)."""
    made: list[App] = []

    def factory(
        bootstrap: str | None = None, db_path: Path | None = None
    ) -> App:
        settings = Settings(
            server=ServerSettings(
                db_path=db_path or tmp_path / "t.db", bootstrap_token=bootstrap
            )
        )
        app = build_app(settings)
        made.append(app)
        return app

    yield factory
    for app in made:
        model = app.state.model
        assert model is not None
        await model.close()


def spec(wid: str = "ws1", **kw) -> VmSpec:
    fields: dict[str, Any] = {
        "workspace_id": wid,
        "kernel": Path("/k"),
        "rootfs": Path("/r"),
        "initrd": None,
        "cpus": 2,
        "mem_mib": 512,
    }
    fields.update(kw)
    return VmSpec(**fields)


async def test_create_and_get_workspace(app_for) -> None:
    app = app_for()
    await app.state.model.create_all()
    row = await app.state.model.create_workspace(spec(initrd="/i"))
    assert row["id"] == "ws1"
    assert row["name"] is None
    assert row["status"] == "created"
    assert row["initrd"] == "/i"
    fetched = await app.state.model.get_workspace("ws1")
    assert fetched["cpus"] == 2


async def test_the_row_carries_its_seed_epoch_to_the_spec(app_for) -> None:
    """The seam #1069 rides: the start path reads the row through
    get_workspace and hands it to spec_for, so the row dict must
    carry the seed epoch — a suffix that hashed content alone
    re-minted an instance-id the guest had already consumed, and
    cloud-init's once-per-instance skip left a returned mount set
    unmounted. The bumped row reaches the spec, and the epoch it
    carries is what tells two bakes of one content apart."""
    from msks.server.api.rows import spec_for

    app = app_for()
    await app.state.model.create_all()
    await app.state.model.create_workspace(spec())
    # The pre-bump read the launch's spec takes: zero until a
    # boot-time bake bumps it.
    assert spec_for(await app.state.model.get_workspace("ws1")).seed_epoch == 0
    assert await app.state.model.bump_seed_epoch("ws1") is True
    assert await app.state.model.bump_seed_epoch("ws1") is True
    row = await app.state.model.get_workspace("ws1")
    assert row["seed_epoch"] == 2
    assert spec_for(row).seed_epoch == 2


async def test_workspace_name_roundtrip_and_ref_resolution(app_for) -> None:
    """The #246 split: the name rides the row, and a lookup by name
    resolves the same row a lookup by id does — the id stays the
    canonical key every other surface uses."""
    app = app_for()
    await app.state.model.create_all()
    row = await app.state.model.create_workspace(spec("abc123"), name="ws")
    assert (row["id"], row["name"]) == ("abc123", "ws")
    by_id = await app.state.model.get_workspace("abc123")
    by_name = await app.state.model.get_workspace("ws")
    assert by_id == by_name
    assert by_id["id"] == "abc123"


async def test_workspace_names_are_unique(app_for) -> None:
    """Two workspaces cannot share a label (#246): the second insert
    answers the unique index's IntegrityError."""
    from sqlalchemy.exc import IntegrityError

    app = app_for()
    await app.state.model.create_all()
    await app.state.model.create_workspace(spec("one"), name="ws")
    assert (await app.state.model.get_workspace("ws"))["id"] == "one"
    with pytest.raises(IntegrityError):
        await app.state.model.create_workspace(spec("two"), name="ws")


async def test_migration_moves_coverage_into_the_workspaces_column(
    tmp_path: Path, app_for
) -> None:
    """A database stamped at 0012 upgrades in place (#339): every
    placeholder row's single workspace id becomes its one-element
    coverage list, the audit rows carry the same shape, and the
    (name, coverage) unique constraint rides along — a second row
    cannot take a label another coverage set-free mint owns. The
    workspaces table gains its secret_coverage posture with the
    shipped default."""
    from sqlalchemy.exc import IntegrityError

    app = app_for()
    db_path = tmp_path / "t.db"
    config = alembic_config(db_path)
    command.upgrade(config, "0012")
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            placeholders = sa.Table(
                "placeholders", sa.MetaData(), autoload_with=conn
            )
            audit = sa.Table("secret_audit", sa.MetaData(), autoload_with=conn)
            assert "workspaces" not in placeholders.columns
            conn.execute(
                placeholders.insert().values(
                    id=1,
                    workspace_id="legacy",
                    name="github_api",
                    sentinel="mskssec1_old",
                    dests='["api.github.com"]',
                    backend_ref="MSKSWS_LEGACY_GITHUB_API",
                    created_at=datetime(2026, 1, 1),
                    expires_at=None,
                )
            )
            conn.execute(
                audit.insert().values(
                    id=1,
                    kind="mint",
                    workspace_id="legacy",
                    name="github_api",
                    dests='["api.github.com"]',
                    created_at=datetime(2026, 1, 1),
                )
            )
    finally:
        engine.dispose()
    app.state.model.migrate()
    # The replay's read needs the workspace row (#1083): it keys
    # on the workspace's owner to scope the audit match.
    await app.state.model.create_workspace(spec("legacy"))
    row = await app.state.model.get_placeholder(1)
    assert row["workspaces"] == ["legacy"]
    assert (
        await app.state.model.placeholder_for(["legacy"], "github_api")
        is not None
    )
    # The (name, coverage) unique constraint rode along on the
    # rebuild: a second row cannot take a label another row's
    # coverage set already owns.
    with pytest.raises(IntegrityError):
        await app.state.model.create_placeholder(
            ["legacy"],
            "github_api",
            "mskssec1_dup",
            [],
            "MSKSWS_DUP",
            None,
        )
    (audit_row,) = await app.state.model.list_audit()
    assert audit_row["workspaces"] == ["legacy"]
    assert [
        row["name"]
        for row in await app.state.model.list_workspace_audit("legacy")
    ] == ["github_api"]
    # The posture column arrives at its shipped default, and a
    # scoped flip survives the round-trip.
    await app.state.model.create_workspace(spec("fresh"))
    fresh = await app.state.model.get_workspace("fresh")
    assert fresh["secret_coverage"] == "all"
    assert await app.state.model.set_secret_coverage("fresh", "scoped")
    assert (await app.state.model.get_workspace("fresh"))[
        "secret_coverage"
    ] == "scoped"


async def test_migration_survives_a_torn_head_and_downgrades(
    tmp_path: Path, app_for
) -> None:
    """#339 review pins, generalized past 0013 (#697): a torn head
    (schema at head, alembic stamp lost one step back — the #10
    story healing exists for) re-runs as a no-op and stamps head,
    because the upgrade inspects the live columns instead of
    trusting the stamp. The heal bridges exactly one torn step —
    the last pending one — so the stamp rewinds to head's parent,
    whatever head is when this runs (a new migration must not move
    the tear into history, where an operator is needed). The
    downgrade stages through shadow tables: rows survive it with
    their first workspace back in the legacy column, and a
    re-upgrade returns to the coverage shape."""
    app = app_for()
    db_path = tmp_path / "t.db"
    config = alembic_config(db_path)
    command.upgrade(config, "0012")
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            placeholders = sa.Table(
                "placeholders", sa.MetaData(), autoload_with=conn
            )
            conn.execute(
                placeholders.insert().values(
                    id=1,
                    workspace_id="legacy",
                    name="api",
                    sentinel="mskssec1_old",
                    dests="[]",
                    backend_ref="MSKSWS_LEGACY_API",
                    created_at=datetime(2026, 1, 1),
                    expires_at=None,
                )
            )
    finally:
        engine.dispose()
    # Complete the migration, then rewind ONLY the stamp — one step:
    # the torn shape a hard cut between the committed DDL and the
    # version write leaves behind, at the one depth the heal
    # bridges.
    command.upgrade(config, "head")
    script = ScriptDirectory.from_config(config)
    parent = next(script.walk_revisions()).down_revision
    assert parent is not None
    command.stamp(config, parent)
    app.state.model.migrate()  # re-runs the torn head, no-op, stamps
    row = await app.state.model.get_placeholder(1)
    assert row["workspaces"] == ["legacy"]
    # The downgrade keeps the rows: first workspace back in the
    # legacy column, daemon-wide rows onto the lossy "*" id.
    await app.state.model.create_placeholder(
        [], "wide", "mskssec2_w", [], "MSKSDAEMON_WIDE", None
    )
    command.downgrade(config, "0012")
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            rows = conn.execute(
                sa.text("SELECT workspace_id, name FROM placeholders")
            ).all()
            assert set(rows) == {("legacy", "api"), ("*", "wide")}
    finally:
        engine.dispose()
    command.upgrade(config, "head")
    # The lossy edge the downgrade names: the daemon-wide row came
    # back scoped to a workspace literally called "*" — a scoped
    # row on an id no workspace can own, not the daemon-wide row.
    starred = await app.state.model.placeholder_for(["*"], "wide")
    assert starred is not None
    assert starred["backend_ref"] == "MSKSDAEMON_WIDE"


async def test_migration_0015_drops_the_private_half_column(
    tmp_path: Path, app_for
) -> None:
    """#497's deliverable, pinned on the schema itself: a database
    stamped at 0014 upgrades to head with `workspaces.ssh_privkey`
    gone — the stored halves drop as dead bytes, the rows survive —
    and a torn 0015 (DDL committed, stamp rewound to 0014) re-runs
    as a no-op, the same live-columns guard 0013/0014 heal with.
    The re-run is bounded to 0015: replaying to head would cross
    later unguarded steps, and the torn-**head** half of that
    story is the sibling test's (#697 generalized it past 0015)."""
    app = app_for()
    db_path = tmp_path / "t.db"
    config = alembic_config(db_path)
    command.upgrade(config, "0014")
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            # A pre-#486 row carrying a planted half, the exact
            # shape the upgrade drops.
            conn.execute(
                sa.text(
                    "INSERT INTO workspaces (id, kernel, rootfs, "
                    "cmdline, cpus, mem_mib, status, ssh_pubkey, "
                    "ssh_privkey, created_at, updated_at) "
                    "VALUES ('ws-old', '/k', '/r', 'console=hvc0', 1, "
                    "128, 'stopped', 'ssh-ed25519 AAAA x', "
                    "'-----BEGIN OPENSSH PRIVATE KEY-----', "
                    "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                )
            )
    finally:
        engine.dispose()
    command.upgrade(config, "head")

    def columns() -> set[str]:
        engine = sa.create_engine(f"sqlite:///{db_path}")
        try:
            with engine.begin() as conn:
                return {
                    row[1]
                    for row in conn.execute(
                        sa.text("PRAGMA table_info(workspaces)")
                    )
                }
        finally:
            engine.dispose()

    assert "ssh_privkey" not in columns()
    assert "ssh_pubkey" in columns()  # the public half stays
    row = await app.state.model.get_ssh_key("ws-old")
    assert row == {
        "id": "ws-old",
        "name": None,
        "public_key": "ssh-ed25519 AAAA x",
        "created_at": row["created_at"],
        "login_user": None,
        "disk_epoch": 0,
        "seed_epoch": 0,
    }
    # The torn shape: DDL committed, stamp rewound — the guard
    # inspects the live columns and lands as a no-op.
    command.stamp(config, "0014")
    command.upgrade(config, "0015")  # re-runs 0015 onto the finished shape
    assert "ssh_privkey" not in columns()
    command.stamp(config, "head")


async def test_migration_gives_legacy_rows_a_null_name(
    tmp_path: Path, app_for
) -> None:
    """A database stamped before #246 upgrades in place: every row
    keeps its operator-chosen id (its label IS its id, so ref
    resolution addresses it unchanged), the name column arrives
    NULL, and the column carries its unique constraint — a second
    row cannot take a name the first one owns."""
    from sqlalchemy.exc import IntegrityError

    app = app_for()
    db_path = tmp_path / "t.db"
    config = alembic_config(db_path)
    command.upgrade(config, "0009")
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            workspaces = sa.Table(
                "workspaces", sa.MetaData(), autoload_with=conn
            )
            assert "name" not in workspaces.columns
            conn.execute(
                workspaces.insert().values(
                    id="legacy",
                    kernel="/k",
                    initrd=None,
                    rootfs="/r",
                    cmdline="c",
                    cpus=1,
                    mem_mib=256,
                    status="stopped",
                    created_at=datetime(2026, 1, 1),
                    updated_at=datetime(2026, 1, 1),
                )
            )
    finally:
        engine.dispose()
    app.state.model.migrate()
    row = await app.state.model.get_workspace("legacy")
    assert (row["id"], row["name"]) == ("legacy", None)
    # The unique constraint rode along on the single ALTER: a second
    # row cannot claim the first one's name.
    await app.state.model.create_workspace(spec("new"), name="taken")
    with pytest.raises(IntegrityError):
        await app.state.model.create_workspace(spec("new2"), name="taken")


def test_migration_is_one_atomic_statement() -> None:
    """The #246 review pin: 0010 must rebuild the table once — the
    column and its unique constraint inside the same batch (one
    transaction) — so a torn migration (DDL committed, stamp lost)
    leaves both or neither, and the daemon's stamp-past healing
    cannot lose the constraint. A bare add_column + create_index
    pair would tear between the two; a backfill UPDATE would be
    unrepairable for the same reason."""
    import ast

    source = Path(
        "src/msks/msks/migrations/versions/0010_workspace_name.py"
    ).read_text()
    tree = ast.parse(source)
    upgrade = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef)
        and node.name == "upgrade"
    )
    calls = [
        node.func.attr
        for node in ast.walk(upgrade)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    ]
    assert "batch_alter_table" in calls and "add_column" in calls
    # The pair a torn migration could lose half of, and the data
    # step it could lose whole — none of them may appear.
    assert "create_index" not in calls
    assert "execute" not in calls
    assert "unique=True" in source
    assert "UPDATE" not in source  # no backfill step to tear


async def test_get_ssh_key_serves_the_public_half_alone(app_for) -> None:
    """The identity columns round-trip: the spec's public half on
    the row and the login user (#248) beside it — the private
    half is always None (#497 — the column is gone; the answer
    keeps the field so one wire shape serves old and new clients
    alike)."""
    app = app_for()
    await app.state.model.create_all()
    pub = "ecdsa-sha2-nistp256 AAAA msksd:ws1"
    row = await app.state.model.create_workspace(
        spec(ssh_pubkey=pub, login_user="alice")
    )
    assert row["ssh_pubkey"] == pub
    assert row["login_user"] == "alice"
    key = await app.state.model.get_ssh_key("ws1")
    assert key == {
        "id": "ws1",  # the immutable id, for client caches (#246)
        "name": None,
        "public_key": pub,
        "created_at": key["created_at"],  # the instance stamp (#245)
        "login_user": "alice",
        "disk_epoch": 0,  # the disks have not been recreated (#697)
        "seed_epoch": 0,  # the seed has not been re-baked (#803)
    }
    assert key["created_at"]  # present, non-empty, per-instance
    # A recreated overlay advances the epoch (#697); the client
    # rotates its host-key cache on the change.
    assert await app.state.model.bump_disk_epoch("ws1") is True
    assert (await app.state.model.get_ssh_key("ws1"))["disk_epoch"] == 1
    assert await app.state.model.bump_disk_epoch("nope") is False
    # A baked or renewed seed advances the epoch (#803); the
    # client rotates its host-key cache on the change, and an
    # absent row records nothing.
    assert (await app.state.model.get_ssh_key("ws1"))["seed_epoch"] == 0
    assert await app.state.model.bump_seed_epoch("ws1") is True
    assert (await app.state.model.get_ssh_key("ws1"))["seed_epoch"] == 1
    assert await app.state.model.bump_seed_epoch("ws1") is True
    assert (await app.state.model.get_ssh_key("ws1"))["seed_epoch"] == 2
    assert await app.state.model.bump_seed_epoch("nope") is False


async def test_get_ssh_key_without_identity_and_absent(app_for) -> None:
    """A pre-#111 row carries NULL halves; a missing workspace is
    None — the caller distinguishes row-missing from
    identity-missing. A pre-#248 row carries a NULL login user the
    same way."""
    app = app_for()
    await app.state.model.create_all()
    await app.state.model.create_workspace(spec())
    key = await app.state.model.get_ssh_key("ws1")
    assert key == {
        "id": "ws1",
        "name": None,
        "public_key": None,
        "created_at": key["created_at"],
        "login_user": None,
        "disk_epoch": 0,
        "seed_epoch": 0,
    }
    assert await app.state.model.get_ssh_key("nope") is None


async def test_workspace_carries_artifact_facts(app_for) -> None:
    """The #14 columns round-trip: image binding, owning host, sizes."""
    app = app_for()
    await app.state.model.create_all()
    row = await app.state.model.create_workspace(
        spec(root_mib=512, home_mib=128),
        image_hash="ab" * 32,
        host="metal-2",
    )
    assert (row["image_hash"], row["host"]) == ("ab" * 32, "metal-2")
    assert (row["root_mib"], row["home_mib"]) == (512, 128)
    fetched = await app.state.model.get_workspace("ws1")
    assert fetched["image_hash"] == "ab" * 32
    assert fetched["root_mib"] == 512


async def test_migration_backfills_pre14_rows(tmp_path: Path, app_for) -> None:
    """A database stamped at 0001 upgrades in place: existing rows
    gain the #14 columns with usable defaults, data intact."""
    app = app_for()
    db_path = tmp_path / "t.db"
    config = alembic_config(db_path)
    command.upgrade(config, "0001")
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            # Reflected off the migrated database, so the insert sees
            # exactly the 0001 shape — a row written before #14.
            workspaces = sa.Table(
                "workspaces", sa.MetaData(), autoload_with=conn
            )
            assert "image_hash" not in workspaces.columns
            conn.execute(
                workspaces.insert().values(
                    id="old",
                    kernel="/k",
                    initrd=None,
                    rootfs="/r",
                    cmdline="c",
                    cpus=1,
                    mem_mib=256,
                    status="stopped",
                    created_at=datetime(2026, 1, 1),
                    updated_at=datetime(2026, 1, 1),
                )
            )
    finally:
        engine.dispose()
    app.state.model.migrate()
    row = await app.state.model.get_workspace("old")
    assert row is not None
    assert row["image_hash"] is None  # explicit-boot rows bind no image
    assert row["host"] is None  # pre-#14 rows adopt the starting host
    assert row["root_mib"] == 10240
    assert row["home_mib"] == 20480
    assert row["egress"] is False  # pre-egress rows keep the no-NIC posture
    assert row["status"] == "stopped"


async def test_get_absent_workspace(app_for) -> None:
    app = app_for()
    await app.state.model.create_all()
    assert await app.state.model.get_workspace("nope") is None


async def test_list_workspaces(app_for) -> None:
    app = app_for()
    await app.state.model.create_all()
    await app.state.model.create_workspace(spec("a"))
    await app.state.model.create_workspace(spec("b"))
    ids = [row["id"] for row in await app.state.model.list_workspaces()]
    assert ids == ["a", "b"]


async def test_set_status_roundtrip_and_reject(app_for) -> None:
    app = app_for()
    await app.state.model.create_all()
    await app.state.model.create_workspace(spec())
    assert await app.state.model.set_status("ws1", "running") is True
    assert (await app.state.model.get_workspace("ws1"))["status"] == "running"
    assert await app.state.model.set_status("ghost", "running") is False
    with pytest.raises(ValueError, match="unknown workspace status"):
        await app.state.model.set_status("ws1", "teleported")


async def test_delete_workspace(app_for) -> None:
    app = app_for()
    await app.state.model.create_all()
    await app.state.model.create_workspace(spec())
    assert await app.state.model.delete_workspace("ws1") is True
    assert await app.state.model.delete_workspace("ws1") is False


async def test_token_lifecycle(app_for) -> None:
    app = app_for()
    await app.state.model.create_all()
    token_id, plaintext = await app.state.model.create_token("cli")
    assert await app.state.model.token_valid(plaintext) is True
    assert await app.state.model.token_valid("wrong") is False
    rows = await app.state.model.list_tokens()
    assert rows[0]["name"] == "cli"
    assert await app.state.model.revoke_token(token_id) is True
    assert await app.state.model.token_valid(plaintext) is False
    assert await app.state.model.revoke_token(999) is False


async def test_bootstrap_token_inserts_once(app_for) -> None:
    app = app_for(bootstrap="boot-secret")
    await app.state.model.create_all()
    assert await app.state.model.bootstrap_token() == "boot-secret"
    assert await app.state.model.bootstrap_token() is None
    assert await app.state.model.token_valid("boot-secret") is True


async def test_bootstrap_absent_without_config(app_for) -> None:
    app = app_for()
    await app.state.model.create_all()
    assert await app.state.model.bootstrap_token() is None


async def test_engine_is_cached(app_for) -> None:
    app = app_for()
    assert app.state.model.engine() is app.state.model.engine()


async def test_engine_recreates_after_close(app_for) -> None:
    app = app_for()
    await app.state.model.create_all()
    await app.state.model.close()
    await app.state.model.create_all()
    assert await app.state.model.get_workspace("x") is None


def test_hash_and_new_tokens() -> None:
    first = new_token()
    assert first != new_token()
    assert hash_token(first) == hash_token(first)
    assert len(hash_token(first)) == 64


def test_new_tokens_fit_the_handshake_grammar() -> None:
    # A bearer token rides the ``Authorization`` header on the REST
    # surface and the websocket handshake (#216): the credential
    # must fit the HTTP ``token`` grammar (RFC 9110), which rejects
    # spaces and separators — every minted token must fit it.
    from msks.spec.tokens import TCHAR_RE

    for _ in range(64):
        assert TCHAR_RE.fullmatch(new_token())


async def test_supplied_plaintext_outside_the_grammar_is_refused(
    app_for,
) -> None:
    # Seeding (the bootstrap path) passes the same guard minting
    # does (#116): a token the daemon cannot authenticate on the
    # websocket handshake is refused at insertion.
    from msks.spec.tokens import validate_token_plaintext

    app = app_for()
    await app.state.model.create_all()
    for bad in ("has space", "pad=ding", "com,ma", ""):
        with pytest.raises(ValueError, match="token grammar"):
            await app.state.model.create_token("bad", plaintext=bad)
    with pytest.raises(ValueError, match="token grammar"):
        validate_token_plaintext("new\nline")
    # The grammar's own edges pass.
    assert validate_token_plaintext("aZ9!#$%&'*+-.^_`|~") == (
        "aZ9!#$%&'*+-.^_`|~"
    )


async def test_close_without_engine(app_for) -> None:
    app = app_for()
    await app.state.model.close()
    assert app.state.model._engine is None


async def test_the_engine_runs_wal_with_a_busy_timeout(
    tmp_path: Path,
) -> None:
    """#744: the engine leaves sqlite's defaults behind — WAL
    journaling, and a lock wait past the 5-second builtin — so a
    writer that meets a contender waits it out instead of raising
    into a client-facing 500."""
    engine = engine_for(tmp_path / "t.db")
    try:
        async with engine.connect() as conn:
            mode = (
                await conn.execute(sa.text("PRAGMA journal_mode"))
            ).scalar()
            wait = (
                await conn.execute(sa.text("PRAGMA busy_timeout"))
            ).scalar()
    finally:
        await engine.dispose()
    assert mode == "wal"
    assert wait == int(BUSY_TIMEOUT_S * 1000)


async def test_wal_persists_and_a_clean_dispose_removes_the_siblings(
    tmp_path: Path,
) -> None:
    """WAL lives in the file, not the connection: a later engine on
    the same file runs WAL without re-setting anything, and the
    last clean close checkpoints and removes the ``-wal``/``-shm``
    siblings — the state dir holds the one db file again (#744)."""
    db_path = tmp_path / "t.db"
    engine = engine_for(db_path)
    async with engine.begin() as conn:
        await conn.execute(sa.text("CREATE TABLE t(x INTEGER)"))
    await engine.dispose()
    assert not db_path.with_name("t.db-wal").exists()
    assert not db_path.with_name("t.db-shm").exists()

    second = engine_for(db_path)
    try:
        async with second.connect() as conn:
            mode = (
                await conn.execute(sa.text("PRAGMA journal_mode"))
            ).scalar()
    finally:
        await second.dispose()
    assert mode == "wal"


def test_enable_wal_refuses_a_mode_it_cannot_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filesystem that cannot host WAL's shared-memory file
    (an NFS-style state dir) answers the pragma with the old mode
    instead of raising — the daemon must fail the startup loudly,
    not run the whole process on the defaults #744 removed
    (#744 review)."""

    class Staying:
        def execute(self, sql: str):
            assert "journal_mode" in sql
            return SimpleNamespace(fetchone=lambda: ("delete",))

        def close(self) -> None:
            pass

    monkeypatch.setattr(db_mod.sqlite3, "connect", lambda *a, **k: Staying())
    with pytest.raises(OSError, match="journal_mode stayed"):
        db_mod.engine_for(tmp_path / "t.db")


async def test_a_second_writer_waits_out_the_first(tmp_path: Path) -> None:
    """Two live write transactions (#744): the first holds the
    write lock through an uncommitted insert, and the second — a
    create racing the watcher's status transition, in the daemon —
    waits behind it on the busy timeout and lands once the first
    commits, instead of raising OperationalError into a 500."""
    engine = engine_for(tmp_path / "t.db")
    try:
        async with engine.begin() as conn:
            await conn.execute(sa.text("CREATE TABLE t(x INTEGER)"))

        first = await engine.connect()
        tx = await first.begin()
        await first.execute(sa.text("INSERT INTO t VALUES (1)"))

        async def second_write() -> None:
            second = await engine.connect()
            try:
                await second.execute(sa.text("INSERT INTO t VALUES (2)"))
                await second.commit()
            finally:
                await second.close()

        task = asyncio.create_task(second_write())
        await asyncio.sleep(0.1)
        # Still behind the first writer's lock — waiting, not failed.
        assert not task.done()
        await tx.commit()
        await asyncio.wait_for(task, timeout=5)
        await first.close()

        async with engine.connect() as conn:
            rows = (
                (await conn.execute(sa.text("SELECT x FROM t ORDER BY x")))
                .scalars()
                .all()
            )
    finally:
        await engine.dispose()
    assert rows == [1, 2]


async def test_migrate_recovers_from_torn_migration(
    tmp_path: Path, app_for
) -> None:
    # A power cut between 0001's committed DDL and its version stamp
    # leaves tables present with no alembic_version row; migrate()
    # stamps head instead of wedging on "table already exists".
    settings = Settings(server=ServerSettings(db_path=tmp_path / "t.db"))
    engine = engine_for(settings.server.db_path)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await engine.dispose()
    with closing(sqlite3.connect(settings.server.db_path)) as connection:
        names = {
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert "tokens" in names  # DDL present, no alembic_version row
    app = app_for()  # Model takes the app (house rule)
    app.state.settings = settings
    app.state.model.migrate()  # must not raise
    with closing(sqlite3.connect(settings.server.db_path)) as connection:
        stamped = connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchall()
    assert stamped


def test_migrate_reraises_unrelated_operational_errors(
    tmp_path: Path, monkeypatch
) -> None:
    # Only the torn-migration "already exists" heals; any other
    # OperationalError (locked db, io error) surfaces unchanged.
    def boom(config, revision):
        raise OperationalError(
            "statement", {}, Exception("database is locked")
        )

    monkeypatch.setattr(command, "upgrade", boom)
    settings = Settings(server=ServerSettings(db_path=tmp_path / "locked.db"))
    # An existing file takes the real migration walk (the suite's
    # session template fast-path only covers absent paths).
    settings.server.db_path.touch()
    with pytest.raises(OperationalError, match="locked"):
        model_mod.Model(App(settings)).migrate()


def test_migrate_refuses_to_stamp_past_an_older_gap(
    tmp_path, monkeypatch
) -> None:
    """A torn-shaped error on a database already at head must not be
    stamped past: with a longer chain, that gap would skip pending
    DDL — it needs an operator, not a guess (#14 round two)."""
    settings = Settings(server=ServerSettings(db_path=tmp_path / "at-head.db"))
    model_mod.Model(App(settings)).migrate()  # DB now stamped at head

    def boom(config, revision):
        raise OperationalError(
            "statement", {}, Exception("duplicate column name")
        )

    monkeypatch.setattr(command, "upgrade", boom)
    with pytest.raises(OperationalError, match="duplicate column name"):
        model_mod.Model(App(settings)).migrate()


async def test_workspace_egress_default_and_opt_out(app_for) -> None:
    """Egress is the workspace default (#52); egress=False opts out."""
    app = app_for()
    await app.state.model.create_all()
    row = await app.state.model.create_workspace(spec())
    assert row["egress"] is True
    quiet = await app.state.model.create_workspace(spec("ws2", egress=False))
    assert quiet["egress"] is False
    fetched = await app.state.model.get_workspace("ws1")
    assert fetched["egress"] is True


async def test_workspace_carries_user_data(app_for) -> None:
    """The #41 payload round-trips through the row (None when the
    workspace was created without one)."""
    app = app_for()
    await app.state.model.create_all()
    payload = "#!/bin/sh\necho first boot > /root/stamp\n"
    row = await app.state.model.create_workspace(spec(user_data=payload))
    assert row["user_data"] == payload
    fetched = await app.state.model.get_workspace("ws1")
    assert fetched["user_data"] == payload
    plain = await app.state.model.create_workspace(spec("ws2"))
    assert plain["user_data"] is None


async def test_database_file_is_private(app_for, tmp_path: Path) -> None:
    """The database records user_data payloads (#41), which can embed
    tokens: the file is created 0600, whichever path makes it first
    (migrate or the engine) — and a looser mode carried over from a
    pre-#41 database is tightened, not just avoided."""
    db_path = tmp_path / "private" / "msks.db"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"")  # a pre-#41 file at its old mode
    db_path.chmod(0o644)
    app = app_for(db_path=db_path)
    app.state.model.migrate()
    assert db_path.stat().st_mode & 0o777 == 0o600


async def test_set_sizes_updates_named_columns(app_for) -> None:
    app = app_for()
    await app.state.model.create_all()
    await app.state.model.create_workspace(
        VmSpec(
            workspace_id="ws-size",
            kernel=Path("/k"),
            rootfs=Path("/r"),
            root_mib=10240,
            home_mib=2048,
        )
    )
    assert await app.state.model.set_sizes(
        "ws-size", root_mib=20480, home_mib=4096
    )
    row = await app.state.model.get_workspace("ws-size")
    assert row["root_mib"] == 20480
    assert row["home_mib"] == 4096
    # One side alone keeps the other.
    assert await app.state.model.set_sizes("ws-size", None, 8192)
    row = await app.state.model.get_workspace("ws-size")
    assert row["root_mib"] == 20480
    assert row["home_mib"] == 8192
    assert not await app.state.model.set_sizes("ghost", None, 64)


async def test_set_topology_updates_named_columns(app_for) -> None:
    """cpus and mem_mib move through set_topology (#277): a None
    keeps the column, and a vanished row answers False."""
    app = app_for()
    await app.state.model.create_all()
    await app.state.model.create_workspace(
        VmSpec(
            workspace_id="ws-topo",
            kernel=Path("/k"),
            rootfs=Path("/r"),
        )
    )
    assert await app.state.model.set_topology("ws-topo", cpus=4, mem_mib=4096)
    row = await app.state.model.get_workspace("ws-topo")
    assert row["cpus"] == 4
    assert row["mem_mib"] == 4096
    # One side alone keeps the other.
    assert await app.state.model.set_topology("ws-topo", 8, None)
    row = await app.state.model.get_workspace("ws-topo")
    assert row["cpus"] == 8
    assert row["mem_mib"] == 4096
    assert not await app.state.model.set_topology("ghost", 4, 4096)


async def test_workspace_row_carries_the_consent_posture(app_for) -> None:
    """The mode and specs round-trip through the row (#69), and a
    workspace delete cascades its consent rows."""
    app = app_for()
    await app.state.model.create_all()
    from msks.spec.egress import DECISION_ALLOWED

    await app.state.model.create_workspace(
        spec(
            "ws-consent",
            egress_mode="static",
            egress_allowlist=(".debian.org", "10.0.0.0/8:443"),
        )
    )
    row = await app.state.model.get_workspace("ws-consent")
    assert row["egress_mode"] == "static"
    assert row["egress_allowlist"] == [".debian.org", "10.0.0.0/8:443"]
    # A legacy spec (no posture) stores the #52 defaults.
    await app.state.model.create_workspace(spec("ws-plain"))
    plain = await app.state.model.get_workspace("ws-plain")
    assert plain["egress_mode"] == "allow"
    assert plain["egress_allowlist"] == []
    # Delete cascades the consent rows.
    request = await app.state.model.egress_consent.create_request(
        "ws-consent", "x.example", 443
    )
    await app.state.model.egress_consent.decide(
        request["id"], DECISION_ALLOWED, "token", "once"
    )
    assert await app.state.model.delete_workspace("ws-consent")
    assert (
        await app.state.model.egress_consent.list_requests("ws-consent") == []
    )


async def test_placeholder_for_keys_on_the_exact_coverage(app_for) -> None:
    """One row per label per coverage set (#339): the same label
    lives on the daemon-wide row and a scoped row beside it, and
    the mint's collision read matches only its own set."""
    app = app_for()
    model = app.state.model
    model.migrate()
    from msks.model.workspaces import daemon_uid
    from msks.secretstore import backend_ref, new_sentinel

    for coverage in ([], ["ws1"], ["ws1", "ws2"]):
        row = await model.create_placeholder(
            coverage,
            "api",
            new_sentinel(),
            ["api.example.com"],
            backend_ref(daemon_uid(), coverage, "api"),
            None,
        )
        assert row["workspaces"] == sorted(coverage)
        assert await model.placeholder_for(coverage, "api") is not None
    assert await model.placeholder_for(["ws2"], "api") is None
    # A mint's coverage normalizes: order and duplicates collapse
    # onto the same row.
    normalized = await model.placeholder_for(["ws1", "ws1", "ws2"], "api")
    assert normalized["id"] == row["id"]


async def test_workspace_audit_matches_coverage(app_for) -> None:
    """The decider replay's read (#305/#339, #1083): rows whose
    coverage includes the workspace AND whose owner owns it — an
    owner-wide event on its own owner's workspaces alone, a scoped
    event on its members', and another owner's events nowhere."""
    from msks.model.workspaces import daemon_uid

    app = app_for()
    model = app.state.model
    model.migrate()
    for wid in ("ws1", "ws2", "ws3"):
        await model.create_workspace(spec(wid))
    await model.create_workspace(spec("theirs"), owner_uid=4242)
    owner = daemon_uid()
    await model.record_audit(
        "mint",
        {"owner_uid": owner, "workspaces": [], "name": "a", "dests": []},
    )
    await model.record_audit(
        "mint",
        {
            "owner_uid": owner,
            "workspaces": ["ws1", "ws2"],
            "name": "b",
            "dests": [],
        },
    )
    await model.record_audit(
        "mint",
        {"owner_uid": owner, "workspaces": ["ws3"], "name": "c", "dests": []},
    )
    # Another owner's events replay onto that owner's workspaces
    # alone (#1083) — ws1 never sees them.
    await model.record_audit(
        "mint",
        {"owner_uid": 4242, "workspaces": [], "name": "x", "dests": []},
    )
    await model.record_audit(
        "mint",
        {
            "owner_uid": 4242,
            "workspaces": ["theirs"],
            "name": "y",
            "dests": [],
        },
    )
    names = [row["name"] for row in await model.list_workspace_audit("ws1")]
    assert names == ["a", "b"]
    assert [
        row["name"] for row in await model.list_workspace_audit("ws2")
    ] == ["a", "b"]
    assert [
        row["name"] for row in await model.list_workspace_audit("ws3")
    ] == ["a", "c"]
    assert [
        row["name"] for row in await model.list_workspace_audit("theirs")
    ] == ["x", "y"]
    # A workspace with no row replays nothing: the owner the
    # match keys on is unknowable (#1083).
    assert await model.list_workspace_audit("ghost") == []


async def test_set_egress_policy_updates_named_columns(app_for) -> None:
    """The mode switch's row write (#280): the mode always writes,
    a None allowlist keeps the column, and a vanished row answers
    False."""
    app = app_for()
    await app.state.model.create_all()
    await app.state.model.create_workspace(
        VmSpec(
            workspace_id="ws-mode",
            kernel=Path("/k"),
            rootfs=Path("/r"),
            egress_mode="static",
            egress_allowlist=(".a.de",),
        )
    )
    assert await app.state.model.set_egress_policy(
        "ws-mode", "interactive", [".b.de"]
    )
    row = await app.state.model.get_workspace("ws-mode")
    assert row["egress_mode"] == "interactive"
    assert row["egress_allowlist"] == [".b.de"]
    # A mode-only switch keeps the list.
    assert await app.state.model.set_egress_policy("ws-mode", "static", None)
    row = await app.state.model.get_workspace("ws-mode")
    assert row["egress_mode"] == "static"
    assert row["egress_allowlist"] == [".b.de"]
    assert not await app.state.model.set_egress_policy("ghost", "allow", None)


async def test_rename_placeholder_ref(app_for) -> None:
    """#335's stored-format rename: the row repoints at the new
    backend ref, and a vanished row answers False instead of
    raising."""
    app = app_for()
    model = app.state.model
    model.migrate()
    from msks.model.workspaces import daemon_uid
    from msks.secretstore import backend_ref, new_sentinel

    row = await model.create_placeholder(
        ["ws1"],
        "github_api",
        new_sentinel(),
        ["api.example.com"],
        backend_ref(daemon_uid(), ["ws1"], "github_api"),
        None,
    )
    assert (
        await model.rename_placeholder_ref(row["id"], "MSKSWS_OTHER") is True
    )
    assert (await model.get_placeholder(row["id"]))["backend_ref"] == (
        "MSKSWS_OTHER"
    )
    assert await model.rename_placeholder_ref(row["id"] + 1000, "X") is False


# --- secret blobs (#513, #504) --------------------------------------


def pubkey_fixture() -> str:
    """One fresh ed25519 public line per call — fresh, so key
    hashes never collide between the workspaces a staleness check
    spans."""
    from testkeys import mint

    _pem, pub = mint("ed25519")
    return pub


async def test_secret_blob_write_read_drop_replace(app_for) -> None:
    app = app_for()
    await app.state.model.create_all()
    model = app.state.model
    row = await model.create_placeholder(
        ["ws1"], "api", "mskssec1_x", ["api.example.com"], "MSKSWS_WS1_API"
    )
    await model.write_secret_blobs(row["id"], {"ws1": ("hash-a", b"cipher-a")})
    seen = await model.secret_blobs(row["id"])
    assert [
        (b["recipient"], b["key_hash"], b["ciphertext"]) for b in seen
    ] == [("ws1", "hash-a", b"cipher-a")]
    assert seen[0]["created_at"]

    # Replace-all: the second write lands whole, the first goes.
    await model.write_secret_blobs(row["id"], {"ws2": ("hash-b", b"cipher-b")})
    assert [b["recipient"] for b in await model.secret_blobs(row["id"])] == [
        "ws2"
    ]

    assert await model.drop_secret_blob(row["id"], "ws2") is True
    assert await model.drop_secret_blob(row["id"], "ws2") is False
    assert await model.secret_blobs(row["id"]) == []
    assert await model.secret_blobs(row["id"] + 1000) == []


async def test_secret_blob_staleness_scoped(app_for) -> None:
    """The rule from rows alone: a covered workspace without a
    blob is missing; one whose blob names another key hash is
    stale; a matching hash is fresh."""
    app = app_for()
    await app.state.model.create_all()
    model = app.state.model
    pub1, pub2 = pubkey_fixture(), pubkey_fixture()
    await model.create_workspace(spec("ws1", ssh_pubkey=pub1))
    await model.create_workspace(spec("ws2", ssh_pubkey=pub2))
    row = await model.create_placeholder(
        ["ws1", "ws2"], "api", "mskssec1_y", [], "MSKSWS_WS1_WS2_API"
    )

    # No blobs: every covered key-carrying workspace is missing.
    assert await model.secret_blob_staleness(row["id"]) == {
        "missing": ["ws1", "ws2"],
        "stale": [],
    }

    fresh = model_mod.secret_key_hash(pub1)
    stale = model_mod.secret_key_hash(pub2) + "rotated"
    await model.write_secret_blobs(
        row["id"],
        {"ws1": (fresh, b"c1"), "ws2": (stale, b"c2")},
    )
    assert await model.secret_blob_staleness(row["id"]) == {
        "missing": [],
        "stale": ["ws2"],
    }
    assert await model.secret_blob_staleness(row["id"] + 1000) is None


async def test_secret_blob_staleness_daemon_wide(app_for) -> None:
    """A daemon-wide row's expected set is every key-carrying
    workspace with ``all`` coverage — a scoped workspace and a
    keyless one stay out of the rule entirely."""
    app = app_for()
    await app.state.model.create_all()
    model = app.state.model
    pub_all = pubkey_fixture()
    pub_scoped = pubkey_fixture()
    await model.create_workspace(spec("wsA", ssh_pubkey=pub_all))
    await model.create_workspace(
        spec("wsS", ssh_pubkey=pub_scoped, secret_coverage="scoped")
    )
    await model.create_workspace(spec("wsK"))  # keyless: never a recipient
    row = await model.create_placeholder(
        [], "api", "mskssec2_z", [], "MSKSDAEMON_API"
    )
    await model.write_secret_blobs(
        row["id"], {"wsA": (model_mod.secret_key_hash(pub_all), b"c")}
    )
    assert await model.secret_blob_staleness(row["id"]) == {
        "missing": [],
        "stale": [],
    }
    # A workspace added later (daemon-wide coverage, a key) is
    # missing until an unlock refreshes the row's blobs.
    await model.create_workspace(spec("wsR", ssh_pubkey=pubkey_fixture()))
    assert await model.secret_blob_staleness(row["id"]) == {
        "missing": ["wsR"],
        "stale": [],
    }


async def test_migration_0016_adds_secret_blobs(tmp_path: Path) -> None:
    """#513's deliverable, pinned on the schema: a database
    stamped at 0015 upgrades to head with the blob table, the
    unique (placeholder, recipient) constraint holds, and the
    downgrade drops it."""
    db_path = tmp_path / "t.db"
    config = alembic_config(db_path)
    command.upgrade(config, "0015")

    def tables() -> set[str]:
        engine = sa.create_engine(f"sqlite:///{db_path}")
        try:
            with engine.begin() as conn:
                return {
                    row[0]
                    for row in conn.execute(
                        sa.text(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    )
                }
        finally:
            engine.dispose()

    assert "secret_blobs" not in tables()
    command.upgrade(config, "head")
    assert "secret_blobs" in tables()
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO placeholders (workspaces, name,"
                    " sentinel, dests, backend_ref, created_at)"
                    " VALUES ('[]', 'api', 'mskssec1_m', '[]',"
                    " 'MSKSDAEMON_API', '2026-01-01 00:00:00')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO secret_blobs (placeholder_id,"
                    " recipient, key_hash, ciphertext, created_at)"
                    " VALUES (1, 'ws1', 'h', X'00',"
                    " '2026-01-01 00:00:00')"
                )
            )
    finally:
        engine.dispose()
    with pytest.raises(IntegrityError):
        engine = sa.create_engine(f"sqlite:///{db_path}")
        try:
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO secret_blobs (placeholder_id,"
                        " recipient, key_hash, ciphertext, created_at)"
                        " VALUES (1, 'ws1', 'h2', X'01',"
                        " '2026-01-01 00:00:00')"
                    )
                )
        finally:
            engine.dispose()
    command.downgrade(config, "0015")
    assert "secret_blobs" not in tables()


# --- the booted-sizes snapshot and the pending flag (#898) -----------------


async def test_booted_sizes_roundtrip_and_pending(app_for) -> None:
    """set_booted_sizes writes the snapshot; the row's
    ``sizes_pending`` reads the pair the way ``mounts_pending``
    reads its own (#756): a row no start has booted stands
    pending, the snapshot the launch's sizes wrote reconciles it,
    a later edit splits it again, and the next snapshot takes it
    back. An absent row answers False."""
    app = app_for()
    model = app.state.model
    model.migrate()
    await model.create_workspace(
        VmSpec(workspace_id="ws-s", kernel=Path("/k"), rootfs=Path("/r"))
    )
    row = await model.get_workspace("ws-s")
    assert row["sizes_pending"] is True  # no start has booted one
    sizes = {
        "cpus": row["cpus"],
        "mem_mib": row["mem_mib"],
        "root_mib": row["root_mib"],
    }
    assert await model.set_booted_sizes("ws-s", **sizes) is True
    row = await model.get_workspace("ws-s")
    assert row["sizes_pending"] is False
    # A resize while stopped splits the pair — the deferred half
    # is cpus, memory, and root (the set_topology/set_sizes
    # writes the resize route makes); the home volume's bytes
    # applied at resize and ride nothing, so a home-only move is
    # not a boot's business.
    assert await model.set_topology("ws-s", 8, None) is True
    row = await model.get_workspace("ws-s")
    assert row["cpus"] == 8
    assert row["sizes_pending"] is True
    # A home-only move keeps the flag where it stood.
    assert await model.set_sizes("ws-s", None, 40960) is True
    assert (await model.get_workspace("ws-s"))["sizes_pending"] is True
    await model.set_booted_sizes(
        "ws-s", cpus=8, mem_mib=sizes["mem_mib"], root_mib=sizes["root_mib"]
    )
    assert (await model.get_workspace("ws-s"))["sizes_pending"] is False
    assert await model.set_booted_sizes("ws-gone", **sizes) is False


def test_booted_sizes_of_reads_only_its_shape() -> None:
    """The snapshot parser (#898): the column's NULL and a value
    that is not the JSON object the writer wrote both read as no
    snapshot — a hand-edited or corrupt column leaves the row
    pending, never a crash on every read."""
    from msks.model.serialize import booted_sizes_of
    from msks.model.workspaces import Workspace

    def bare(**column):
        return Workspace(
            id="ws-x",
            name=None,
            kernel="/k",
            rootfs="/r",
            cmdline="",
            cpus=4,
            mem_mib=8192,
            root_mib=10240,
            home_mib=20480,
            egress=True,
            egress_mode="allow",
            secret_coverage="all",
            disk_epoch=0,
            seed_epoch=0,
            status="stopped",
            **column,
        )

    assert booted_sizes_of(bare()) is None
    assert booted_sizes_of(bare(booted_sizes="not json")) is None
    assert booted_sizes_of(bare(booted_sizes="[1, 2]")) is None
    assert booted_sizes_of(
        bare(booted_sizes='{"cpus": 4, "mem_mib": 8192, "root_mib": 10240}')
    ) == {"cpus": 4, "mem_mib": 8192, "root_mib": 10240}
    # A snapshot the writer's own shape lost a field of still
    # reads — the missing key answers None, a value no row's
    # sizes equal.
    assert booted_sizes_of(bare(booted_sizes='{"cpus": 4}')) == {
        "cpus": 4,
        "mem_mib": None,
        "root_mib": None,
    }


# --- workspace ownership (#1082) -----------------------------------------


async def test_workspaces_record_their_owner(app_for) -> None:
    """The creating peer's uid lands on the row (#1082); a create
    that names no owner records the daemon's own uid — the TCP
    surface's mapping — and the row serialization carries it."""
    import os

    app = app_for()
    model = app.state.model
    model.migrate()
    mine = await model.create_workspace(
        spec("ws-own"), name="mine", owner_uid=4242
    )
    unowned = await model.create_workspace(spec("ws-tcp"), name="tcp")
    assert mine["owner_uid"] == 4242
    assert unowned["owner_uid"] == os.geteuid()
    assert (await model.get_workspace("mine"))["owner_uid"] == 4242


async def test_names_are_unique_per_owner(app_for) -> None:
    """Two owners may each hold one ``build``; one owner may not
    hold it twice (#1082) — the (owner_uid, name) pair."""
    app = app_for()
    model = app.state.model
    model.migrate()
    await model.create_workspace(spec("ws-a"), name="build", owner_uid=4242)
    await model.create_workspace(spec("ws-b"), name="build", owner_uid=4243)
    with pytest.raises(IntegrityError):
        await model.create_workspace(
            spec("ws-c"), name="build", owner_uid=4242
        )


async def test_the_owner_filter_masks_and_bypasses(app_for) -> None:
    """The viewer rules (#1082): a peer sees its own row; another
    owner's row answers None (the 404 mask); root, the daemon's
    uid, and the daemon's own unfiltered reads see every row."""
    import os

    app = app_for()
    model = app.state.model
    model.migrate()
    await model.create_workspace(spec("ws-m"), name="theirs", owner_uid=4242)
    assert await model.get_workspace("theirs", viewer=4242) is not None
    assert await model.get_workspace("ws-m", viewer=4243) is None
    assert await model.get_workspace("theirs", viewer=0) is not None
    assert await model.get_workspace("ws-m", viewer=os.geteuid()) is not None
    assert await model.get_workspace("theirs") is not None


async def test_a_plural_name_refuses_to_pick(app_for) -> None:
    """A name two owners hold is legal (#1082); a bypassing viewer
    addressing it gets the named ambiguity refusal, and a scoped
    viewer gets its own row."""
    from msks.model.workspaces import AmbiguousRef

    app = app_for()
    model = app.state.model
    model.migrate()
    await model.create_workspace(spec("ws-a"), name="build", owner_uid=4242)
    await model.create_workspace(spec("ws-b"), name="build", owner_uid=4243)
    for viewer in (None, 0):
        with pytest.raises(AmbiguousRef) as raised:
            await model.get_workspace("build", viewer=viewer)
        assert "4242" in str(raised.value) and "4243" in str(raised.value)
    mine = await model.get_workspace("build", viewer=4243)
    assert mine["id"] == "ws-b"


async def test_create_ref_blocked_branches(app_for) -> None:
    """The create refusal rules (#1082): the caller's own name and
    any live id block; another (non-bypassed) owner's name is free;
    root's namespace spans every owner."""
    app = app_for()
    model = app.state.model
    model.migrate()
    await model.create_workspace(spec("ws-a"), name="build", owner_uid=4242)
    # The peer's own held name blocks; another owner's does not.
    assert await model.create_ref_blocked("build", 4242) is True
    assert await model.create_ref_blocked("build", 4243) is False
    # Root (and the daemon uid) see every row, so any held name
    # blocks their creates.
    assert await model.create_ref_blocked("build", 0) is True
    # The one-namespace rule (#246) stays daemon-wide: a name equal
    # to any live id blocks every create.
    assert await model.create_ref_blocked("ws-a", 4243) is True
    assert await model.create_ref_blocked("unheard-of", 4243) is False


async def test_list_workspaces_filters_by_viewer(app_for) -> None:
    """The listing serves the caller's own rows alone (#1082); the
    bypass uids and the daemon's own reads keep the whole
    table."""
    import os

    app = app_for()
    model = app.state.model
    model.migrate()
    await model.create_workspace(spec("ws-a"), name="a", owner_uid=4242)
    await model.create_workspace(spec("ws-b"), name="b", owner_uid=4243)
    assert [r["id"] for r in await model.list_workspaces(viewer=4242)] == [
        "ws-a"
    ]
    assert [r["id"] for r in await model.list_workspaces(viewer=4243)] == [
        "ws-b"
    ]
    assert len(await model.list_workspaces(viewer=0)) == 2
    assert len(await model.list_workspaces(viewer=os.geteuid())) == 2
    assert len(await model.list_workspaces()) == 2


async def test_migration_0024_owns_legacy_rows_and_swaps_the_constraint(
    tmp_path: Path, app_for
) -> None:
    """A database stamped at 0023 upgrades with every row owned by
    the daemon's own uid (#1082), the daemon-wide unique on names
    gone, and the per-owner pair in its place: two owners may hold
    one name afterwards and one owner may not hold it twice."""
    import os

    from sqlalchemy.exc import IntegrityError

    db_path = tmp_path / "own.db"
    config = alembic_config(db_path)
    command.upgrade(config, "0023")
    # The app reads the database the chain built: bound to
    # own.db, not the fixture's default path.
    app = app_for(db_path=db_path)
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            workspaces = sa.Table(
                "workspaces", sa.MetaData(), autoload_with=conn
            )
            assert "owner_uid" not in workspaces.columns
            for wid, name in (("legacy", "build"), ("older", "other")):
                conn.execute(
                    workspaces.insert().values(
                        id=wid,
                        name=name,
                        kernel="/k",
                        initrd=None,
                        rootfs="/r",
                        cmdline="c",
                        cpus=1,
                        mem_mib=256,
                        status="stopped",
                        created_at=datetime(2026, 1, 1),
                        updated_at=datetime(2026, 1, 1),
                    )
                )
    finally:
        engine.dispose()
    app.state.model.migrate()
    rows = await app.state.model.list_workspaces()
    assert {row["owner_uid"] for row in rows} == {os.geteuid()}
    # The pair constraint: the same name under a second owner
    # inserts (the daemon-wide unique would have refused it),
    # under the same owner does not.
    await app.state.model.create_workspace(
        spec("ws-new"), name="build", owner_uid=4242
    )
    with pytest.raises(IntegrityError):
        await app.state.model.create_workspace(
            spec("ws-new3"), name="build", owner_uid=os.geteuid()
        )


async def test_migration_0025_owns_legacy_secret_rows_and_swaps_the_constraint(
    tmp_path: Path, app_for
) -> None:
    """A database stamped at 0024 upgrades with every placeholder
    and audit row owned by the daemon's own uid (#1083), the
    daemon-wide unique on (name, workspaces) gone, and the
    (owner, name, workspaces) triple in its place: two owners may
    hold one label on one coverage shape afterwards and one owner
    may not hold it twice."""
    import os

    db_path = tmp_path / "own.db"
    config = alembic_config(db_path)
    command.upgrade(config, "0024")
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO placeholders (workspaces, name,"
                    " sentinel, dests, backend_ref, created_at)"
                    " VALUES ('[]', 'api', 'mskssec2_old', '[]',"
                    " 'MSKSDAEMON_OLD', '2026-01-01 00:00:00')"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO secret_audit (kind, workspaces, name,"
                    " dests, created_at)"
                    " VALUES ('mint', '[]', 'api', '[]',"
                    " '2026-01-01 00:00:00')"
                )
            )
    finally:
        engine.dispose()
    app = app_for(db_path=db_path)
    app.state.model.migrate()
    placeholders = await app.state.model.list_placeholders()
    assert {row["owner_uid"] for row in placeholders} == {os.geteuid()}
    (audit_row,) = await app.state.model.list_audit()
    assert audit_row["owner_uid"] == os.geteuid()
    # The triple constraint: the same label on the same coverage
    # under a second owner inserts (the daemon-wide unique would
    # have refused it), under the same owner does not.
    await app.state.model.create_placeholder(
        [],
        "api",
        "mskssec2_new",
        [],
        "MSKSDAEMON_4242_API",
        None,
        owner_uid=4242,
    )
    with pytest.raises(IntegrityError):
        await app.state.model.create_placeholder(
            [],
            "api",
            "mskssec2_dup",
            [],
            "MSKSDAEMON_DUP",
            None,
            owner_uid=os.geteuid(),
        )
