# The msks python package built by nixpkgs' python machinery (#10):
# the daemon closure as store paths, resolved against the same
# pinned nixpkgs that builds the guest assets.
#
# Version pinning is looser than uv.lock (nixpkgs carries its own
# fastapi/uvicorn/sqlalchemy minor versions within the floors and
# ceilings pyproject.toml declares); test_pkg_mirror.py pins the
# dependency NAME set
# against pyproject, so a missing dependency fails a test, not a
# build. Nothing boots the nix-built daemon in CI today.
{
  lib,
  buildPythonPackage,
  hatchling,
  # Runtime dependencies, mirroring [project.dependencies]:
  fastapi,
  httpx,
  # The platform CA bundle (#424): the interceptor's upstream
  # verification loads the probe CA appended to certifi's platform
  # roots. Resolved from the pinned set, which carries
  # the floor (#1290); nix/certifi-floor.nix is the eval-time
  # tripwire that names a pin below it.
  certifi,
  pydantic,
  pyyaml,
  sqlalchemy,
  aiosqlite,
  uvicorn,
  cryptography,
  alembic,
  websockets,
  # The egress interceptor's engine (#199), straight from the
  # pinned nixpkgs (12.2.3 — the version the #194 spike ran);
  # test_pkg_mirror.py keeps the name set honest against
  # pyproject.toml.
  mitmproxy,
  # The consent decider TUI framework (#195), from the
  # pinned set — its 8.2.8 sits exactly at the >=8.2.8 floor
  # pyproject declares. The ListView focus semantics the floor
  # exists for are pinned at 8.2.8; a set below the floor fails
  # the runtime-deps check at build time.
  textual,
  # The listings' and help's measured columns (#271): textual
  # already ships it, and the CLI imports it directly on every
  # path — nixpkgs' own rich serves the closure (the pyproject
  # floor is >=13; test_pkg_mirror.py keeps the name set honest).
  rich,
  # The client's command tree (#315): the typer app renders the
  # help screens and parses the flags (nixpkgs' own typer; the
  # vendored-click import in cli falls back to the plain click
  # when a typer without one serves the closure).
  typer,
  # The LLM router's multi-provider mode (#259), lazily imported
  # (the passthrough mode runs without it), pinned to the exact
  # wheel uv.lock vets — the hand-built package records the
  # range survey and the bump workflow (nix/litellm-pkg.nix).
  litellm,
  # The GUI's Qt binding and the terminal's VT library (#1325):
  # each the exact wheel uv.lock pins, built by its own file
  # (nix/pyside6-essentials-pkg.nix with nix/shiboken6-pkg.nix,
  # nix/pyghostty-pkg.nix). The daemon, the CLI, and the TUI
  # never import them; a bare `msks` on a module host opens the
  # window with the pair in the closure.
  pyside6-essentials,
  pyghostty,
}:

let
  src = import ./source.nix { inherit lib; };
in
buildPythonPackage {
  pname = "msks";
  version = "0.16.2";
  pyproject = true;
  inherit src;

  build-system = [ hatchling ];

  dependencies = [
    fastapi
    httpx
    certifi
    pydantic
    pyyaml
    sqlalchemy
    aiosqlite
    uvicorn
    cryptography
    alembic
    websockets
    mitmproxy
    textual
    rich
    typer
    litellm
    pyside6-essentials
    pyghostty
  ];

  # No nix-side test run: the unit suite runs in the devenv shell
  # and CI, not in this build.
  doCheck = false;

  # uvicorn[standard] extra: the plain nixpkgs uvicorn package
  # serves the speedups here. The remove entry matches by name
  # prefix — the plain "uvicorn" drops the whole bracketed
  # requirement line (a bracketed entry would be a sed bracket
  # expression and match nothing). The entry is lowercase
  # because the match is case-sensitive: the remove hook's sed
  # compares against the wheel METADATA, and hatchling
  # normalizes every dependency name to lower case there
  # (PEP 503) — a mixed-case entry matches nothing and the
  # runtime-deps check fails the build.
  #
  # The GUI names rode this list once (#1023's lean-closure
  # stance held the GUI a pip surface on a nix host). #1325
  # brought them back as wheels the closure builds, so the list
  # holds the bracketed uvicorn line alone.
  pythonRemoveDeps = [ "uvicorn" ];

  meta = {
    description = "Microvm workspace daemon (klangkd analogue on cloud-hypervisor)";
    mainProgram = "msksd";
    license = lib.licenses.mit;
  };
}
