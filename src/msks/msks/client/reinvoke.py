"""Running this client again as a child process (#1252).

Every client path that starts a second msks process goes through
:func:`module_argv`: the ssh ``ProxyCommand`` and the TUI's and the
GUI's shell children, the detached proxy holder, the term popup's tmux
commands, the screenshot helper, and the ``image check`` child. It
answers one of two shapes.

**The console script that is already running**, when there is one. A
nixpkgs install keeps the import path inside the script: the wrapped
``bin/msks`` adds every dependency's ``site-packages`` with
``site.addsitedir`` in its own header, and nothing in the environment
tells the bare interpreter behind the shebang where ``msks`` lives.
``sys.executable -m msks.client.cli`` fails there with
``ModuleNotFoundError``, and with it every ssh session. The script
carries its own path, so it is the shape that works from every
install: a venv, ``pip install --user``, ``nix profile install``, and
the NixOS module's ``programs.msks``.

**The interpreter with the module form**, otherwise: ``python -m``
launches, and the modules with no console script (``msks.conformance``,
the consent decider, the screenshot helper). The command starts with
``env PYTHONPATH=<this process's import path>``, so the child imports
what the parent imports whatever the interpreter finds on its own.

``sys.argv[0]`` names the script only when the client was started
through it. A ``python -m`` launch reports the module's file, and a
test runner its own launcher, so the script shape is taken only when
``argv[0]``'s basename is the module's entry point and the path is an
executable regular file. The launch's ``argv[0]`` is resolved once, at
import (:data:`ARGV0`): a bare word through the PATH the process
started with, a path against the directory it started in. Every later
call reads that, so a cwd or PATH change between launch and the call
cannot point the child at another file.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys

#: The console scripts pyproject installs for client modules, by
#: module: the client itself, and the term popup.
SCRIPTS = {
    "msks.client.cli": "msks",
    "msks.client.term_popup": "msks-term-popup",
}


def launcher_path(argv0: str) -> str | None:
    """The path ``argv[0]`` names, absolute: a bare word is looked
    up on PATH (which may answer relative to a ``.`` or an empty
    entry), a path is taken against the start directory."""
    if os.sep not in argv0:
        argv0 = shutil.which(argv0) or ""
    return os.path.abspath(argv0) if argv0 else None


def resolve_launch(argv: list[str]) -> str:
    """The launch's ``argv[0]`` as an absolute path, or the empty
    string when there is none or it is a bare word PATH never held
    (a path is taken as given, there or not: existence is the entry
    point's question, asked at call time)."""
    if not argv or not argv[0]:
        return ""
    return launcher_path(argv[0]) or ""


#: The launch's ``argv[0]``, resolved once at import (see the module).
ARGV0 = resolve_launch(sys.argv)


def is_executable_file(path: str) -> bool:
    """Whether *path* is an existing regular file with the
    execute bit."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return False
    return bool(stat.S_ISREG(mode) and os.access(path, os.X_OK))


def entry_point(module: str) -> str | None:
    """The absolute path of *module*'s console script when that
    script is what runs this process, else None."""
    name = SCRIPTS.get(module)
    if name is None or os.path.basename(ARGV0) != name:
        return None
    if is_executable_file(ARGV0):
        return ARGV0
    return None


def import_path() -> str:
    """This process's import path: the directories on ``sys.path``
    that exist, joined for ``PYTHONPATH``."""
    return os.pathsep.join(p for p in sys.path if p and os.path.isdir(p))


def module_argv(module: str, *args: str) -> list[str]:
    """The argv that runs *module* again with *args*: the running
    console script when there is one, else ``env PYTHONPATH=…
    <interpreter> -m <module>``."""
    script = entry_point(module)
    if script is not None:
        return [script, *args]
    prefix: list[str] = []
    path = import_path()
    if path:
        prefix = ["env", f"PYTHONPATH={path}"]
    return [*prefix, sys.executable, "-m", module, *args]
