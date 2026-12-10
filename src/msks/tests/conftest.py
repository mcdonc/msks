import asyncio
import errno
import hashlib
import ipaddress
import os
import shutil
import socket
import sys
import tempfile
from collections.abc import Generator
from pathlib import Path

import pytest
from guestassets import load_guest_assets, smoke_env_defaults

# Use the sysmon coverage engine — on Python 3.14 sys.monitoring measures
# branches and tracks greenlet-executed code natively, which is why CI
# runs with `-n auto` (a single-process run under-counts and shows a
# false low total; see AGENTS.md). No `concurrency` option anywhere:
# sysmon does not support it.
os.environ.setdefault("COVERAGE_CORE", "sysmon")

# Self-provisioned smoke-test assets (#5): when the msks-build-guest
# script has built the guest assets (.devenv/state/guest by default;
# GUEST_DIR relocates it) and /dev/kvm is usable, point the
# TEST_* variables at the built artifacts. Explicitly exported
# variables win; when nothing was built the smoke tests keep
# skipping themselves.
for _name, _value in smoke_env_defaults(load_guest_assets()).items():
    os.environ.setdefault(_name, _value)


@pytest.fixture(scope="session", autouse=True)
def own_qt_plugins() -> None:
    """The suite's QApplications answer from the binding's own
    plugins (#1472): a desktop session — KDE Plasma verified —
    hands every child ``QT_PLUGIN_PATH`` naming the system Qt's
    plugin dirs, and the wheel's Qt searches it before its own,
    so the icon engine loads from the foreign build and the
    GUI tests go red on a host whose system Qt moved ahead of
    the wheel's. The same scrub the window path runs before its
    ``QApplication`` (``msks.client.gui.app``) holds here: the
    import lands at fixture time, never at conftest import time
    (the client chain is not the suite's startup bill)."""
    from msks.client.gui.app import FOREIGN_QT_ENV

    for name in FOREIGN_QT_ENV:
        os.environ.pop(name, None)


def chain_key() -> str:
    """A content hash that pins the migration template to the chain
    that produced it: every file under the migrations directory, the
    ``migrate`` wrapper in model.py, the alembic and sqlalchemy
    versions whose DDL semantics the chain leans on, and the euid —
    the owner-uid migrations bake their column defaults from it
    (``server_default=str(os.geteuid())``), so an account never
    reuses a template another account's defaults built. An edit to
    any of these changes the key, so a stale template is never
    reused."""
    from importlib import import_module

    from msks.model import model as model_module
    from msks.model.model import MIGRATIONS_DIR

    digest = hashlib.sha256()
    for path in sorted(MIGRATIONS_DIR.rglob("*")):
        # __pycache__ appears and rewrites as the chain executes, and
        # its bytes are not chain content — a key that moved with it
        # would rebuild the template every run.
        if path.is_file() and "__pycache__" not in path.parts:
            digest.update(str(path.relative_to(MIGRATIONS_DIR)).encode())
            digest.update(path.read_bytes())
    digest.update(Path(model_module.__file__).read_bytes())
    for name in ("alembic", "sqlalchemy"):
        digest.update(f"{name}={import_module(name).__version__}".encode())
    digest.update(f"euid={os.geteuid()}".encode())
    return digest.hexdigest()


def walk_chain(db_path: Path) -> None:
    """Run the one real Alembic walk to head into *db_path*."""
    from msks.app import App
    from msks.model.model import Model
    from msks.settings import ServerSettings, Settings

    Model(App(Settings(server=ServerSettings(db_path=db_path)))).migrate()


def shared_migration_template() -> Path | None:
    """The migrated-at-head template one Alembic walk produced,
    shared by every worker and run of the same chain.

    The template lives under the system temp directory in a
    chain-keyed directory: the first process to want a given chain
    content holds a file lock and walks Alembic once, and every
    other worker of this run, and every later run of the same
    chain, finds the finished file and copies it. ``None`` when
    the shared store is unusable (a keyed path another account
    owns or a non-directory stands at, a platform without file
    locks, a template another account left in the keyed
    directory) — the caller falls back to a private template, and
    the warning the fallback prints is the signal a host reverted
    to one walk per worker."""
    import warnings

    shared = Path(tempfile.gettempdir()) / (
        f"msks-pytest-migrations-{chain_key()[:16]}"
    )
    try:
        import fcntl

        shared.mkdir(mode=0o700, parents=True, exist_ok=True)
        template = shared / "head.db"
        # The lock spans the daemon-chain import and the Alembic
        # walk: waiting workers park here for the one build, the
        # price of serving every worker from a single walk instead
        # of one apiece.
        with open(shared / "build.lock", "a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                if template.exists() and (
                    template.stat().st_uid != os.getuid()
                ):
                    # The directory is ours (0700), but the file is
                    # not: a stand-in directory left world-writable
                    # with a dropped head.db is one mkdir away, and
                    # an unauthenticated template is not copied.
                    warnings.warn(
                        "the shared migration template was left by "
                        "another account; each worker walks Alembic "
                        "privately"
                    )
                    return None
                if not template.exists():
                    # No other builder can be mid-walk (this process
                    # holds the exclusive lock), so every staging
                    # file is a crashed builder's litter — sweep it
                    # before building onto the same name.
                    for stale in shared.glob("head.db.*.building"):
                        stale.unlink()
                    staging = shared / f"head.db.{os.getpid()}.building"
                    walk_chain(staging)
                    os.replace(staging, template)
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except (OSError, ImportError) as exc:
        warnings.warn(
            f"the shared migration template store is unusable "
            f"({exc!r}); each worker walks Alembic privately"
        )
        return None
    return template


@pytest.fixture(scope="session", autouse=True)
def preseeded_migrations(tmp_path_factory):
    """Give every fresh test database a pre-migrated copy.

    ``Model.migrate`` walks the full Alembic chain to head on every
    app startup, and this suite builds a fresh app (so a fresh
    database) per test — the walk dominated the suite's setup time
    while proving nothing per-test that the migration tests do not
    already pin. The session provides a template at head, and a
    migrate onto an absent path copies it instead of re-walking the
    chain. A path that already has a file (the torn-migration and
    legacy-schema tests prepare their own databases first) keeps
    the real walk, so the heal and upgrade paths stay exercised.

    One walk serves the whole run (#1341): the template is shared
    across workers under a file lock, keyed by the chain's content,
    and each worker copies it instead of walking Alembic itself; a
    worker that cannot use the shared store builds a private
    template, the earlier behavior. The imports the fixture needs —
    the daemon import chain above all — are paid here at fixture
    time, not at conftest import time, so worker startup and
    collection no longer front the daemon chain to every worker
    (#1341).
    """
    from msks.model.db import tighten_db_mode
    from msks.model.model import Model

    template = shared_migration_template()
    if template is None:
        template = tmp_path_factory.mktemp("migrated-template") / "head.db"
        walk_chain(template)
    real_migrate = Model.migrate

    def migrate(self) -> None:
        db_path = self._db_path()
        if db_path.exists():
            real_migrate(self)
            return
        # The real migrate's first act is tighten_db_mode's
        # parent-dir mkdir — smoke harnesses build their app in a
        # state dir nothing else made yet, so the copy path owes
        # the same guarantee (#433 review: without it every
        # fresh-dir smoke failed at copyfile).
        db_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(template, db_path)
        tighten_db_mode(db_path)

    Model.migrate = migrate
    yield


@pytest.fixture(autouse=True)
def quiet_listing_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """The listing's subscriber connection, scripted quiet
    (#1019): the main screen holds one for the app's whole life,
    and a test that does not care about its frames must not dial
    the environment. A test that needs frames calls
    :func:`test_main_tui.scripted_listing` on top — the later
    patch wins, and both restore at teardown."""
    from msks.client.tui.main_screen import ListingLink, MainScreen

    class QuietWS:
        """A socket that connects and never speaks — the listing's
        quiet seam needs a connection that holds, not frames."""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc) -> None:
            return None

        async def close(self) -> None:
            return None

        def __aiter__(self):
            return self

        async def __anext__(self) -> str:
            await asyncio.Event().wait()  # parked forever
            raise StopAsyncIteration

    def factory():
        return QuietWS()

    # The real factory stays reachable beside the patch: the
    # wiring test reads it (the patch replaces the class
    # attribute wholesale, and every mounted screen takes the
    # patched one).
    # The real factory pinned under its own name — MainScreen
    # declares no such attribute; the wiring test reads it.
    MainScreen.make_real_link = MainScreen.make_link  # ty: ignore[unresolved-attribute]
    monkeypatch.setattr(
        MainScreen,
        "make_link",
        lambda self: ListingLink(
            self.refresh_rows, self.bridge_frame, ws_factory=factory
        ),
    )


@pytest.fixture(autouse=True)
def isolated_client_config(
    client_config_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the client's first-run template out of the home tree.

    Every ``msks`` invocation reads (and on first run generates)
    ``msks.yaml`` under ``$MSKSC_CONFIG_DIR`` (#314); the suite
    points that root at a throwaway directory so a bare
    ``cli.main`` run never writes into the operator's
    ``~/.config``. Tests that exercise the documented default-path
    resolution relocate it themselves, the way the msksd tests
    do.
    """
    monkeypatch.setenv("MSKSC_CONFIG_DIR", str(client_config_root))
    # The system file layer (#1224): no floor under any test's user
    # file unless the test sets one — a host carrying
    # /etc/msks/msks.yaml (the NixOS module) stays out of the suite.
    monkeypatch.setenv("MSKSC_SYSTEM_CONFIG", "")


@pytest.fixture(scope="session")
def client_config_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The throwaway config-tree root for one test session."""
    return tmp_path_factory.mktemp("msks-client-config")


@pytest.fixture(autouse=True)
def devenv_shell_presets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the devenv shell's presets out of the suite.

    # #555: the client no longer dials an implicit default — the
    # suite's TCP-mode tests start with the pre-#555 default named,
    # and the tests of the unconfigured refusal clear it themselves.
    The shell presets MSKSC_CACHE_DIR at the worktree's own state
    (#251) and MSKSD_CONFIG_DIR at the worktree
    root (#262); tests exercise the documented defaults (the XDG
    roots, the home config tree) and their own explicit overrides,
    so the ambient presets never pick the root for them.
    MSKSC_IDENTITY_FILE (#336) joins them for the same reason: the
    operator identity is file-based state an ambient export would
    pin for every create-resolution test.
    """
    monkeypatch.delenv("MSKSC_CACHE_DIR", raising=False)
    monkeypatch.delenv("MSKSC_IDENTITY_FILE", raising=False)
    monkeypatch.delenv("MSKSD_CONFIG_DIR", raising=False)
    monkeypatch.setenv("MSKSC_URL", "https://127.0.0.1:8660")
    monkeypatch.delenv("MSKSC_SOCKET", raising=False)
    monkeypatch.delenv("MSKSC_TOKEN", raising=False)
    monkeypatch.delenv("MSKSC_CAFILE", raising=False)
    # MSKSC_STATE_DIR (#858) joins the cleared presets: the
    # session-record root is host state an ambient export would
    # pin, and the per-test isolation below points it at a
    # throwaway tree anyway.
    monkeypatch.delenv("MSKSC_STATE_DIR", raising=False)
    # MSKSC_SCREENSHOT_COMMAND (#1194) joins them: a host
    # configured for screenshots exports it, and the start path
    # would read the bridge holder as owed on that ambient state
    # alone — the no-spawn arms of the start tests would fail
    # only on such hosts.
    monkeypatch.delenv("MSKSC_SCREENSHOT_COMMAND", raising=False)


@pytest.fixture(autouse=True)
def isolated_client_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the client's session records out of the home tree
    (#858).

    Every interactive ``msks ssh`` writes heartbeat records under
    ``$MSKSC_STATE_DIR`` (default ``~/.local/state/msks``), and
    the workspaces list counts them per workspace. The suite
    points the root at a throwaway per-test directory, so a
    run-loop test never writes into the operator's state and a
    listing test never counts the host's live shells. Tests that
    exercise the documented default-path resolution relocate it
    themselves, the way the config tree's isolation does.
    """
    monkeypatch.setenv("MSKSC_STATE_DIR", str(tmp_path / "msks-state"))


DAEMON_PORT = 8660
PORT_REFUSAL = "the unit suite never touches the daemon port 8660"
# The pristine calls the guards delegate to, read once at import:
# a patch stack (a test patching on top of the fixture's) unwinds
# back to these, never to one of the guards itself.
real_getaddrinfo = socket.getaddrinfo
real_connect = socket.socket.connect
real_bind = socket.socket.bind


@pytest.fixture(autouse=True)
def hermetic_sockets(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two guards keep the unit suite's network traffic hermetic
    (#1342): a name the hosts file cannot answer fails at once,
    and the daemon's real port is never bound or connected.

    The version-skew probe connects to the configured URL beside
    the client's command paths, and the suite's test URLs carry
    hosts that exist nowhere (``daemon``, ``lab``): the probe's
    lookup blocks its executor thread until the host's resolver
    gives up — 3.6-8s per lookup through nscd on a dev host, and
    the connect timeout cannot cancel a lookup already running.
    The unit suite's contract is hermetic: a connection may name a
    numeric address or ``localhost``, and any other name gets the
    resolver's own refusal, the same error, answered now instead
    of after the wait.

    Port 8660 is refused at the socket layer, whatever the
    address form: the operator's daemon serves it for real, and a
    unit test never listens on it or connects to it — a test that
    needs the daemon's surface stubs its transport. The refusal
    sits at connect and bind, not at name resolution, because a
    dial to a numeric address never consults the resolver (anyio
    and asyncio build the address from the literal directly). The
    real-boot lane keeps the real resolver and the real port: its
    guests test DNS, and its client runs against a live daemon.
    """
    if request.node.get_closest_marker("real_guest") is not None:
        return

    def fast(host, *args, **kwargs):
        name = (
            host.decode("utf-8", "replace")
            if isinstance(host, bytes)
            else host
        )
        lowered = name.lower() if isinstance(name, str) else name
        if lowered in (None, "", "localhost"):
            return real_getaddrinfo(host, *args, **kwargs)
        try:
            ipaddress.ip_address(name)
        except ValueError:
            raise socket.gaierror(
                socket.EAI_NONAME, "Name or service not known"
            ) from None
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fast)

    def on_daemon_port(address) -> bool:
        """True when *address* is an (any-family) internet address
        whose port is the daemon's: a unix path or a foreign shape
        is never it."""
        if not isinstance(address, tuple) or len(address) < 2:
            return False
        try:
            return int(address[1]) == DAEMON_PORT
        except TypeError, ValueError:
            return False

    def connect(self, address):
        if on_daemon_port(address):
            raise ConnectionRefusedError(errno.ECONNREFUSED, PORT_REFUSAL)
        return real_connect(self, address)

    def bind(self, address):
        if on_daemon_port(address):
            raise OSError(PORT_REFUSAL)
        return real_bind(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "bind", bind)


@pytest.fixture(autouse=True)
def released_keyboard_modifiers() -> Generator[None]:
    """A GUI test leaves no modifier key held (#1161).

    A test that sends a modified key through QtTest (``Ctrl+1``
    on the shell tabs, ``Shift+Up`` in a list) leaves the
    application's keyboard modifier state set: QtTest names the
    modifiers on the press and the release alike, and nothing
    afterwards reports them released — the offscreen platform has
    no keyboard. Qt 6 has no setter for the state, and the next
    test in the worker reads Ctrl as held: an item view's
    ``selectRow`` then toggles or deselects instead of selecting,
    and a listing's first fill holds nothing. One plain key event
    to a spare widget clears the state, the way a real keypress
    does. The binding's modules are read from ``sys.modules``, the
    ones the worker already loaded: a test may stub the package
    broken (#939), so nothing imports here, and a worker that never
    loaded Qt pays a dictionary lookup.
    """
    yield
    loaded = sys.modules.get
    widgets = loaded("PySide6.QtWidgets")
    core = loaded("PySide6.QtCore")
    test = loaded("PySide6.QtTest")
    if widgets is None or core is None or test is None:
        return
    if widgets.QApplication.instance() is not None:
        test.QTest.keyClick(widgets.QWidget(), core.Qt.Key.Key_Shift)
