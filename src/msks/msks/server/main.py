"""The msksd entry point: run the API server over TLS (#8),
with the local unix listener beside it (#555)."""

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Literal

import uvicorn

from ..app import build_app
from ..config import default_config_path, load_settings
from ..settings import Settings
from ..spec.version import __version__
from . import doctor, localsocket
from .api import build_api
from .doctor.kvm import (
    NESTED_FIX,
    NESTED_OFF,
    NESTED_ON,
    host_nested_support,
    linux_x86_64,
)
from .reload import arm_reload_watcher
from .tls import load_or_generate

LOG = logging.getLogger(__name__)


def ssl_paths(app) -> tuple[str | None, str | None]:
    """Resolve listener TLS material; None/None means plain HTTP."""
    server = app.state.settings.server
    if server.tls_cert is None and server.tls_key is None:
        return None, None
    return server.tls_cert, server.tls_key


def server_config(app, api=None) -> uvicorn.Config:
    """The uvicorn config for one msks App (testable, not run here)."""
    server = app.state.settings.server
    cert, key = ssl_paths(app)
    # A half-configured pair reads as TLS off, the same as an
    # absent pair: uvicorn takes None for both as no TLS, exactly
    # what passing no ssl kwargs always meant (arm_tls refuses a
    # half-pair on the serve path before any config is built).
    if not (cert and key):
        cert = key = None
    return uvicorn.Config(
        api if api is not None else build_api(app),
        host=server.host,
        port=server.port,
        log_level="info",
        access_log=server.access_log,
        # No proxy fronts msksd, and the proxy-header middleware
        # would let a TCP caller rewrite scope["client"] — the
        # very pair the local listener's policy trusts (#555
        # review: a forged X-Forwarded-For reached the unix marker).
        proxy_headers=False,
        ssl_certfile=cert,
        ssl_keyfile=key,
    )


def socket_config(
    app, api, lifespan: Literal["auto", "on", "off"] = "off"
) -> uvicorn.Config:
    """The local listener's uvicorn config (#555).

    Same app, no TLS (the kernel vouches for both ends of a unix
    socket), lifespan off — the TCP server beside it owns the
    application's startup and shutdown, so a shared app runs
    them exactly once. The peer-credential protocol wrap lands on
    this config alone: a TCP connection never carries the local
    marker. ``lifespan="auto"`` is the socket-alone shape (#799):
    with no TCP server beside it, the socket server owns the
    process and runs the app's startup and shutdown itself.
    """
    server = app.state.settings.server
    return uvicorn.Config(
        api,
        host="127.0.0.1",
        port=server.port,
        log_level="info",
        access_log=server.access_log,
        lifespan=lifespan,
        proxy_headers=False,
    )


def tcp_enabled(server) -> bool:
    """The TCP listener's switch: an empty host keeps it off
    (#799) — the mirror of the socket setting's empty string —
    and the daemon serves the unix listener alone.
    """
    return server.host != ""


def arm_tls(app, no_tls: bool) -> None:
    """Resolve listener TLS material into the live settings.

    ``--no-tls`` wins over configured cert paths: an operator asking
    for plain HTTP in development must not get TLS because the
    environment still carries stale variables. An empty host
    (#799) resolves nothing either: no TCP listener exists to
    serve TLS, so no CA is generated for a wire that is not
    there. Split out of :func:`serve` so ``main`` can fail fast
    on unusable material — a half-configured operator pair raises
    here with the clean one-line error instead of a traceback
    from inside uvicorn.
    """
    server = app.state.settings.server
    if no_tls:
        server.tls_cert = None
        server.tls_key = None
        return
    if server.host == "":
        socket_only_tls(server)
        return
    state_dir = Path(server.db_path).parent
    cert, key, ca_fp = load_or_generate(
        state_dir, server.host, server.tls_cert, server.tls_key
    )
    server.tls_cert, server.tls_key = cert, key
    if ca_fp:
        print(
            f"msksd: CA fingerprint (pin on first connect): {ca_fp}",
            file=sys.stderr,
        )


def socket_only_tls(server) -> None:
    """The empty host's TLS resolution (#799).

    No TCP listener exists to serve TLS, so nothing resolves — no
    CA is generated for a wire that is not there. Material a
    config nevertheless names is contradictory: a listener that
    cannot serve it would silently ignore the operator's pair, so
    the refusal names the fix instead (the same fail-fast shape a
    half-configured pair takes in :func:`arm_tls`).
    """
    if server.tls_cert is not None or server.tls_key is not None:
        raise ValueError(
            "tls_cert/tls_key are set but host is empty — the TCP "
            "listener is off and TLS material cannot serve; unset "
            "the pair or give host an address"
        )
    server.tls_cert = None
    server.tls_key = None


def serve(app, no_tls: bool) -> None:
    """Resolve listener TLS material, then run the server forever."""
    arm_tls(app, no_tls)
    run_forever(app)


def run_forever(app) -> None:
    """Block on the listeners — structurally untestable, one line."""
    # The TCP config's loop factory keeps the uvloop choice the
    # single-server path always had.
    asyncio.run(
        serve_listeners(app),
        loop_factory=server_config(app).get_loop_factory(),
    )  # pragma: no cover


async def serve_listeners(app) -> None:
    """Serve the TCP listener, plus the local listener when on.

    The TCP server owns the process: it runs in this coroutine —
    its signals, its startup failures, its shutdown are the
    process's, exactly as the single-listener daemon always ran.
    The local listener (#555) serves the same app through a
    :class:`~msks.server.localsocket.QuietServer` under
    :func:`local_listener` — no signal handlers of its own — and
    stops when the TCP server stops.

    An empty host (#799) flips the shape: the local listener
    serves alone and owns the process (signals and lifespan
    included) through :func:`serve_socket_only`. Both listeners
    off is a configuration that serves nothing — refused here
    with the one line that names it, before anything binds.
    """
    server = app.state.settings.server
    api = build_api(app)
    path = resolved_socket_path(server)
    if tcp_enabled(server):
        await serve_tcp_with_optional_socket(app, api, path)
    elif path is None:
        raise OSError(
            "host is empty (the TCP listener is off) and no unix "
            "socket is set or defaulted — refusing to serve nothing; "
            "set socket, or give host an address"
        )
    else:
        await serve_socket_only(app, api, path)


def resolved_socket_path(server) -> Path | None:
    """The local listener's path for these settings, or None.

    The ``socket`` setting resolves to its bind path (#555); a
    host without the credential plumbing (non-Linux) serves TCP
    alone and says so — the socket setting would refuse there,
    not surprise at runtime.
    """
    path = localsocket.enabled(server.socket)
    if path is None:
        return None
    if not localsocket.platform_supported():
        print(  # pragma: no cover
            "msksd: the unix listener needs Linux peer credentials; "
            "serving TCP only",
            file=sys.stderr,
        )
        return None  # pragma: no cover — the platform gate above
    return path


async def serve_tcp_with_optional_socket(app, api, path: Path | None) -> None:
    """The TCP-owning shapes: TCP alone, or the socket beside it.

    One coroutine — the TCP server's — runs whichever shape the
    *path* picks; the socket's lifetime rides the TCP server's
    through :func:`local_listener`.
    """
    tcp_server = uvicorn.Server(server_config(app, api))
    if path is None:
        await tcp_server.serve()
        # A clean, signal-driven exit of the plain serve.
        return  # pragma: no cover
    async with local_listener(app, api, path):
        await tcp_server.serve()


async def serve_socket_only(app, api, path: Path) -> None:
    """The socket-alone daemon (#799): the local listener owns
    the process.

    One server, so the plain :class:`uvicorn.Server` runs it —
    signals captured, lifespan on, shutdown when the signal says
    so. The socket file is unlinked on the way out for the same
    reason the shared shape does it: a restart binds cleanly.
    """
    config = socket_config(app, api, lifespan="auto")
    localsocket.wrap_protocols(config)
    sock = localsocket.bind(path)
    try:
        # The same handover the shared shape runs (#1080): the
        # gid the peer policy reads is captured after the chgrp,
        # and a refused handover raises into the finally that
        # unlinks — the file never leaks from a refused startup.
        group = app.state.settings.server.socket_group
        app.state.unix_socket_gid = (
            localsocket.share_with_group(path, group)
            if group is not None
            else path.stat().st_gid
        )
        server = uvicorn.Server(config)
        await server.serve(sockets=[sock])
    finally:
        localsocket.unlink(path)


@contextlib.asynccontextmanager
async def local_listener(app, api, path: Path):
    """The local listener's lifetime: bind, hand the socket to
    the configured group (#1080), serve beside the TCP listener,
    stop and unlink on the way out (#555).

    The socket file is removed when the TCP server ends — a
    graceful stop, a startup failure, or a refused handover — so
    a restart binds cleanly; a hard kill can leave the file, and
    ``bind`` replaces a stale socket it finds.
    """
    config = socket_config(app, api)
    localsocket.wrap_protocols(config)
    sock = localsocket.bind(path)
    task: asyncio.Task | None = None
    try:
        group = app.state.settings.server.socket_group
        # The gid the peer policy reads is captured after any
        # sharing chgrp (#1080): the group gate agrees with the
        # group the file on disk holds, never the one it was
        # born with. A refused handover — an unknown group, a
        # chown the daemon's membership does not back — raises
        # here, inside the try whose finally unlinks: the file
        # never leaks from a refused startup.
        app.state.unix_socket_gid = (
            localsocket.share_with_group(path, group)
            if group is not None
            else path.stat().st_gid
        )
        server = localsocket.QuietServer(config)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        yield server
    finally:
        if task is not None:
            server.should_exit = True
            # BaseException: a TCP startup failure raises SystemExit
            # through the caller, and the loop's teardown can cancel
            # this await — either way the socket file must go.
            with contextlib.suppress(BaseException):
                await task
        localsocket.unlink(path)


def reload_settings(app, config: str | None) -> None:
    """SIGHUP action: re-read the config file into the live settings.

    Subsystems read settings off ``app.state.settings`` at call time,
    so the swap propagates without per-module ``reconfigure()``
    calls. The listener (host, port, TLS material) and the database
    path are bound at startup and keep their startup values until a
    restart. A config that fails to load or validate leaves the
    previous settings in force. A default-path file deleted since
    startup reads as no file (#1227): the file is optional at its
    default location, so the reload applies environment variables
    and defaults, nothing regenerates it, and a warning names the
    absent file. A second SIGHUP arriving mid-reload re-enters and
    finishes too; each swap is one attribute assignment, so the last
    writer wins with no torn state.
    """
    try:
        settings = load_settings(config)
    except Exception as exc:  # any operator config mistake, foreseen or not
        print(
            f"msksd: SIGHUP reload refused, keeping current settings: {exc}",
            file=sys.stderr,
        )
        return
    absent_config_notice(config)
    keep_startup_bound(app.state.settings, settings)
    app.state.settings = settings
    # A root or identity swap invalidates every cached value: the
    # next read re-fetches from the new settings' store instead of
    # serving the old vault's bytes until a restart.
    app.state.secrets.cache_clear()


def keep_startup_bound(old: Settings, new: Settings) -> None:
    """Latch startup-bound settings across a SIGHUP reload.

    The listener runs on the TLS pair it booted with (``serve``
    resolves unset paths to the generated CA pair and writes them
    back). The database engine is open on its path. The local driver
    resolves every workspace's artifact directory live from
    ``vmm.state_dir`` — a reload that moved it would report each
    running workspace absent, orphan its VMM, and point deletes at
    the new tree. The local listener's socket path and sharing
    group are bound at startup with the TLS pair. Each of these
    keeps its startup value until a
    restart; a reload naming a new one changes nothing.
    """
    if new.server.tls_cert is None:
        new.server.tls_cert = old.server.tls_cert
    if new.server.tls_key is None:
        new.server.tls_key = old.server.tls_key
    new.server.socket = old.server.socket
    new.server.socket_group = old.server.socket_group
    new.vmm.state_dir = old.vmm.state_dir
    new.server.db_path = old.server.db_path


def absent_config_notice(config: str | None) -> None:
    """The warning for a default-path file that is not there
    (#1227): the file is optional, so the daemon runs on
    environment variables and defaults, and the journal says so
    at startup and on every SIGHUP that finds it gone (a reload
    that drops file-set values must not pass in silence). An
    explicit ``--config`` path or ``--config=none`` returns at once:
    a missing explicit file is the startup error, not a warning."""
    if config is not None:
        return
    path = default_config_path()
    if not os.path.isfile(path):
        LOG.warning(
            "config file %s is absent; settings come from MSKSD_* "
            "variables and built-in defaults",
            path,
        )


def install_sighup_reload(app, config: str | None) -> None:
    """Wire SIGHUP to :func:`reload_settings` (main thread only)."""
    signal.signal(
        signal.SIGHUP, lambda signum, frame: reload_settings(app, config)
    )


# Flags both the bare invocation and every subcommand accept. They
# live on one parent so `msksd --no-tls` (no subcommand) and
# `msksd serve --no-tls` parse the same way; the defaults are
# SUPPRESS plus set_defaults below because a subparser applies its
# own defaults over values the main parser already parsed
# (bpo-9351) — SUPPRESS leaves the main parser's value in place.
CONFIG_FLAGS = argparse.ArgumentParser(add_help=False)
CONFIG_FLAGS.add_argument(
    "--config",
    metavar="PATH",
    default=argparse.SUPPRESS,
    help=(
        "YAML config file to read (env vars still override it); "
        "'none' reads env vars and defaults only; default: "
        "$MSKSD_CONFIG_DIR/msksd.yaml, else /etc/msks/msksd.yaml "
        "(a missing file reads env vars and defaults; msksd never "
        "writes one)"
    ),
)
SHARED_FLAGS = argparse.ArgumentParser(add_help=False, parents=[CONFIG_FLAGS])
SHARED_FLAGS.add_argument(
    "--no-tls",
    action="store_true",
    default=argparse.SUPPRESS,
    help="serve plain HTTP (development only)",
)
SHARED_FLAGS.add_argument(
    "--reload",
    action="store_true",
    default=argparse.SUPPRESS,
    help=(
        "development: watch the msks package source tree and "
        "restart the process when it changes (used by the "
        "dev-tree flow, #144)"
    ),
)
# --version on every parser: a subcommand position must not turn
# it into an unrecognized argument.
VERSION_FLAGS = argparse.ArgumentParser(add_help=False)
VERSION_FLAGS.add_argument("--version", action="version", version=__version__)


def build_parser() -> argparse.ArgumentParser:
    """The msksd argument parser: subcommands plus the bare serve."""
    parser = argparse.ArgumentParser(
        prog="msksd", parents=[SHARED_FLAGS, VERSION_FLAGS]
    )
    parser.set_defaults(command=None)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser(
        "serve",
        parents=[SHARED_FLAGS, VERSION_FLAGS],
        help="run the API server (the default when no subcommand is given)",
    )
    # Doctor reads a config but takes no serve flags: giving it the
    # serve-only ones would parse them into silence.
    doctor = sub.add_parser(
        "doctor",
        parents=[CONFIG_FLAGS, VERSION_FLAGS],
        help="check the host for the daemon's external tools (#464)",
    )
    doctor.add_argument(
        "--json",
        action="store_true",
        help="print the rows as one JSON document (#841)",
    )
    return parser


def nested_notice(settings: Settings) -> None:
    """The startup lines for ``MSKSD_NESTED`` (#1140): the setting
    on, and the host's answer where the kernel publishes one. A
    host whose KVM does not nest earns a warning, because the
    daemon keeps booting workspaces there, each without the
    feature the setting asked for and with nothing else said
    (cloud-hypervisor only clears the guest's VMX/SVM bit when the
    config says not to). A setting left off prints nothing."""
    if not settings.vmm.nested:
        return
    support = host_nested_support()
    if support == NESTED_OFF:
        LOG.warning(
            "MSKSD_NESTED is on, but this host's KVM does not nest; "
            "workspaces will boot without VMX/SVM. Fix: %s",
            NESTED_FIX,
        )
        return
    LOG.info("%s", nested_on_line(support))


def nested_on_line(support: str) -> str:
    """The info line for the setting on, given the host's answer:
    the plain fact on a nesting host, and otherwise why the
    answer could not be read — the x86_64 switch is published
    but unreadable, or the machine publishes no switch at all."""
    if support == NESTED_ON:
        return "nested virtualization on: workspaces may run VMs of their own"
    if linux_x86_64():
        return (
            "nested virtualization on; no kvm_intel or kvm_amd nested "
            "parameter is readable under /sys/module, so msksd doctor "
            "cannot verify the setting here"
        )
    return (
        "nested virtualization on; this host publishes no KVM nested "
        "switch, so msksd doctor cannot verify the setting here"
    )


def main(argv: list[str] | None = None) -> int:
    """Console-script entry: parse args, run the server or doctor."""
    logging.basicConfig(
        format="%(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("msks").setLevel(logging.INFO)
    args = build_parser().parse_args(argv)
    # Subparser defaults are SUPPRESS (bpo-9351, above); fill the
    # gaps so every path below reads plain attribute values.
    args.__dict__.setdefault("config", None)
    args.__dict__.setdefault("no_tls", False)
    args.__dict__.setdefault("reload", False)
    if args.command == "doctor":
        return doctor.doctor_main(args.config, getattr(args, "json", False))
    try:
        settings = load_settings(args.config)
        absent_config_notice(args.config)
        nested_notice(settings)
        app = build_app(settings)
        install_sighup_reload(app, args.config)
        arm_tls(app, args.no_tls)
    except Exception as exc:  # config + TLS errors read as one line
        print(f"msksd: {exc}", file=sys.stderr)
        return 2
    if args.reload:
        arm_reload_watcher()
    try:
        serve(app, args.no_tls)
    except OSError as exc:
        # The unix listener's bind the kernel refused (a socket
        # path without permissions, a name too long) — uvicorn
        # handles its own TCP bind failure inside serve. One
        # operator-shaped line, the same shape config and TLS
        # failures take above.
        print(f"msksd: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
