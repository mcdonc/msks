"""The /api/v1 surface: versioned, token-authenticated, one
listener (#8).

The package composes per-resource routers (#417): every module
under ``msks.server.api`` owns one surface — tokens, secrets,
workspaces, volumes, images, the console and forward bridges, the
event stream, egress consent — and :func:`build_api` mounts them
on one FastAPI application in registration order. Routes stay
thin: they parse, call the model layer or the microvm seam, and
shape responses. No business logic lives here, and no database
query is built outside ``msks.model``.
"""

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncGenerator
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi import __version__ as fastapi_version
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ...imagestore import sweep_crash_leftovers
from ...microvm.errors import MicrovmError
from ...spec.version import __version__
from ..watcher import watch_loop
from . import (
    bridge,
    clone,
    console,
    egress,
    events,
    forward,
    images,
    proxies,
    rename,
    secrets,
    tokens,
    volumes,
    workspaces,
)
from .images import bootstrap_default_image, bootstrap_seed_images
from .workspaces import stop_running_workspaces

LOG = logging.getLogger(__name__)


#: The daemon's boot cmdline — a deployment names the
#: image it booted on it (``msksd.image=<store path>``), and
#: :func:`cmdline_image` reports that in ``/health`` so a client
#: can name drift between a running daemon and the tree's
#: current build (#160).
CMDLINE = Path("/proc/cmdline")


def cmdline_image() -> str | None:
    """The image this daemon booted from, when it says.

    A bare ``msksd`` carries no ``msksd.image`` pair
    and reports ``None``; clients treat that as "unknown" and skip
    the drift comparison.
    """
    with contextlib.suppress(OSError):
        for pair in CMDLINE.read_text().split():
            if pair.startswith("msksd.image="):
                return pair.split("=", 1)[1]
    return None


async def microvm_error(_request: Request, exc: Exception) -> JSONResponse:
    """A 503 naming the driver's refusal."""
    return JSONResponse(status_code=503, content={"detail": str(exc)})


def redacted_validation_error(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    """A validation refusal without the offending input (#423).

    FastAPI's default handler echoes pydantic's ``input`` — the
    raw field value — back in the response body, and a refused
    mint body can carry a whole secret in it. The answer keeps
    the type, the location, and the message, drops the input (and
    the request's url): the caller already holds what it sent,
    and nothing between should learn it.
    """
    errors = [
        {key: error[key] for key in ("type", "loc", "msg") if key in error}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


def build_api(app) -> FastAPI:
    """The FastAPI application bound to one msks App.

    The hub lives on ``app.state`` (#69) — the consent engine
    publishes verdict frames to it before the api exists. The
    resource routers mount in registration order (#417); the
    catalog lock serializes image imports and renames daemon-wide
    (#258, #340).
    """
    hub = app.state.hub
    app.state.create_locks = {}
    # The starts in flight (#620, part #621): a launch writes
    # ``starting`` before it begins so the rw-exclusivity
    # derivation holds through the pre-socket window, and the
    # watcher consults this set to leave the mark alone while the
    # launch lives in this process (a crashed daemon leaves no
    # marker, and the next scan reconciles the row).
    app.state.starting_workspaces = set()
    # The stops in flight (#789): a stop writes ``stopping``
    # before the graceful shutdown begins so the row tells the
    # truth through a window that lasts up to the shutdown
    # timeout, and the watcher consults this set to leave the
    # mark alone while the stop lives in this process (a crashed
    # daemon leaves no marker, and the next scan reconciles the
    # row against the seam).
    app.state.stopping_workspaces = set()
    # Catalog mutations serialize daemon-wide (#258, #340): the
    # floor check under concurrent URL imports would each clamp to
    # the same headroom and stream real bytes in parallel — the
    # lock keeps the ceiling's promise that the disk never dips
    # below the floor mid-download. Path imports ride the same
    # lock: their floor check has the same race, just a narrower
    # window. Renames join it (#340 review): an import swaps the
    # whole per-hash cache aside, so an unlocked rename landing in
    # that window would write its override into the cache the
    # import then deletes — a committed rename silently lost.
    catalog_lock = asyncio.Lock()
    app.state.home_locks = {}

    @contextlib.asynccontextmanager
    async def lifespan(api: FastAPI) -> AsyncGenerator[None]:
        watcher: asyncio.Task | None = None
        try:
            app.state.model.migrate()
            await app.state.model.bootstrap_token()
            # The catalog's startup sweep runs before either image
            # bootstrap: an interrupted import (a seed or default
            # that hit a full disk mid-unpack) leaves dot-prefixed
            # staging debris the next start must clear, whichever
            # setting pointed at it (#448 review).
            sweep_crash_leftovers(app.state.settings.vmm.state_dir)
            bootstrap_default_image(app)
            bootstrap_seed_images(app)
            # The probe placeholder (#424): seeded before any
            # workspace can attach, so every boot arms the probe's
            # interception path with zero operator minting.
            await secrets.seed_probe_placeholder(app)
            await app.state.net.start()
            await app.state.consent.start()
            watcher = asyncio.create_task(watch_loop(app, hub))
            api.state.watcher = watcher
            yield
        finally:
            # Close the model's engine so pooled sqlite connections
            # close deterministically — on shutdown and on a failed
            # startup step (migrate/bootstrap can have created the
            # engine before raising). The exit stop and the watcher
            # teardown each get their own try so an unexpected error
            # in one cannot skip the close.
            try:
                # #1278: the running workspaces stop the way the stop
                # route stops them — the power-button shutdown that
                # flushes the guest's writes — before the net manager
                # goes away (the shutdown's egress detach needs it
                # alive). The unit's KillMode=mixed keeps the stop's
                # signal phase off the VMMs until this has run; left
                # to the kill instead, a first boot's host keys and
                # seed units never reach the overlay, and the
                # workspace started again cannot serve its forward.
                await stop_running_workspaces(app)
            finally:
                try:
                    if watcher is not None:
                        watcher.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await watcher
                finally:
                    await app.state.consent.stop()
                    await app.state.net.stop()
                    # After the net detach: every armed listener's
                    # teardown ran through it; what remains is the
                    # master itself (#199).
                    await app.state.interceptor.stop()
                    await app.state.model.close()

    api = FastAPI(title="msksd", version=__version__, lifespan=lifespan)
    api.state.msks_app = app
    api.state.hub = hub

    @api.get("/api/v1/health")
    async def health() -> dict:
        return {
            "status": "ok",
            "version": __version__,
            "machine": os.uname().machine,
            "fastapi": fastapi_version,
            "image": cmdline_image(),
        }

    api.add_exception_handler(MicrovmError, microvm_error)
    api.add_exception_handler(
        RequestValidationError,
        # starlette types the handler parameter as Exception; the
        # registry dispatches by the class above, so the narrowed
        # exc is exactly what starlette hands this handler.
        # microvm_error widens to Exception instead — its body
        # needs nothing narrower than str(exc).
        redacted_validation_error,  # ty: ignore[invalid-argument-type]
    )
    for sub_router in (
        tokens.router(app),
        secrets.router(app, hub),
        workspaces.router(app),
        rename.router(app),
        clone.router(app),
        images.router(app, catalog_lock),
        volumes.router(app, hub),
        console.router(app),
        forward.router(app, hub),
        bridge.router(app, hub),
        proxies.router(app, hub),
        events.router(app, hub),
        egress.router(app),
    ):
        api.include_router(sub_router)
    return api
