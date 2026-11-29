"""Re-invoking the client as a child process (#1252).

A nixpkgs install keeps the import path inside the ``msks`` console
script, so ``sys.executable -m msks.client.cli`` cannot import
``msks`` there and every ssh session died in its ProxyCommand.
:mod:`msks.client.reinvoke` answers the shape once for every site:
the running console script when there is one, else the interpreter
with the module form and this process's import path in front.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from msks.client import reinvoke, ssh

#: What a ``python -m msks.client.cli`` launch reports as argv[0].
MODULE_FILE = "/venv/lib/msks/client/cli/__main__.py"


def script_at(
    tmp_path: Path, name: str = "msks", *, executable: bool = True
) -> Path:
    """A console script standing in for the running entry point."""
    path = tmp_path / name
    path.write_text("#!/bin/sh\n")
    if executable:
        path.chmod(0o755)
    return path


def launched_as(monkeypatch: pytest.MonkeyPatch, argv0: str) -> None:
    """The process as if launched through *argv0*: the resolved
    launch path the module read at import."""
    monkeypatch.setattr(reinvoke, "ARGV0", argv0)


def test_the_launch_argv0_is_resolved_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # No argv[0], or an empty one, resolves to nothing.
    assert reinvoke.resolve_launch([]) == ""
    assert reinvoke.resolve_launch([""]) == ""
    # A relative path is absolute against the start directory.
    monkeypatch.chdir(tmp_path)
    script = script_at(tmp_path)
    assert reinvoke.resolve_launch(["./msks"]) == str(script)
    # A bare word goes through PATH; a word PATH never held stays
    # unresolved rather than resolving against a later cwd.
    monkeypatch.setenv("PATH", str(tmp_path))
    assert reinvoke.resolve_launch(["msks"]) == str(script)
    # A PATH holding "." or an empty entry answers relative: the
    # resolution is absolute all the same, against the start directory.
    monkeypatch.setenv("PATH", f".{os.pathsep}{tmp_path}")
    assert reinvoke.resolve_launch(["msks"]) == str(script)
    monkeypatch.setenv("PATH", f"{os.pathsep}{tmp_path}")
    assert reinvoke.resolve_launch(["msks"]) == str(script)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert reinvoke.resolve_launch(["msks-term-popup"]) == ""
    # A path is taken as given, there or not: existence is the
    # entry point's question, asked at call time.
    assert reinvoke.resolve_launch(["/no/such/msks"]) == "/no/such/msks"
    # The once-ness: ARGV0 was read at import, so a later sys.argv
    # (this test runner's, or anything) moves nothing.
    monkeypatch.setattr(sys, "argv", [str(script), "ls"])
    assert reinvoke.entry_point("msks.client.cli") is None


def test_the_running_console_script_is_the_shape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launched_as(monkeypatch, str(script_at(tmp_path)))
    assert reinvoke.entry_point("msks.client.cli") == str(tmp_path / "msks")
    assert reinvoke.module_argv("msks.client.cli", "forward", "ws", "22") == [
        str(tmp_path / "msks"),
        "forward",
        "ws",
        "22",
    ]


def test_a_python_m_launch_takes_the_interpreter_form(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launched_as(monkeypatch, MODULE_FILE)
    monkeypatch.setattr(sys, "path", ["", str(tmp_path), "/no/such/dir"])
    assert reinvoke.entry_point("msks.client.cli") is None
    assert reinvoke.import_path() == str(tmp_path)
    assert reinvoke.module_argv("msks.client.cli", "ssh", "ws") == [
        "env",
        f"PYTHONPATH={tmp_path}",
        sys.executable,
        "-m",
        "msks.client.cli",
        "ssh",
        "ws",
    ]


def test_another_launcher_is_not_the_script(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The test runner's own launcher, and the term popup's script for
    # the client's module: neither is the client's console script.
    launched_as(monkeypatch, str(script_at(tmp_path, "pytest")))
    assert reinvoke.entry_point("msks.client.cli") is None
    popup = script_at(tmp_path, "msks-term-popup")
    launched_as(monkeypatch, str(popup))
    assert reinvoke.entry_point("msks.client.cli") is None
    assert reinvoke.module_argv("msks.client.term_popup", "pane") == [
        str(popup),
        "pane",
    ]


def test_a_module_without_a_console_script_takes_the_interpreter_form(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launched_as(monkeypatch, str(script_at(tmp_path)))
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    command = reinvoke.module_argv("msks.client.tui.decide_app", "-w", "ws")
    assert command == [
        "env",
        f"PYTHONPATH={tmp_path}",
        sys.executable,
        "-m",
        "msks.client.tui.decide_app",
        "-w",
        "ws",
    ]
    assert reinvoke.entry_point("msks.client.tui.decide_app") is None


def test_an_unresolved_or_unexecutable_launch_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launched_as(monkeypatch, "")
    assert reinvoke.entry_point("msks.client.cli") is None
    # A launch path that names nothing now, or names a file without
    # the execute bit, is no script to re-invoke.
    launched_as(monkeypatch, str(tmp_path / "msks"))
    assert reinvoke.entry_point("msks.client.cli") is None
    plain = script_at(tmp_path, executable=False)
    assert reinvoke.entry_point("msks.client.cli") is None
    assert plain.exists()


def test_no_import_path_means_no_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launched_as(monkeypatch, "/usr/bin/pytest")
    monkeypatch.setattr(sys, "path", ["", "/no/such/dir"])
    assert reinvoke.import_path() == ""
    assert reinvoke.module_argv("msks.client.cli", "ssh", "ws") == [
        sys.executable,
        "-m",
        "msks.client.cli",
        "ssh",
        "ws",
    ]


def test_the_proxy_command_names_the_running_script(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launched_as(monkeypatch, str(script_at(tmp_path)))
    assert ssh.proxy_command("03c31bd241") == (
        f"ProxyCommand={tmp_path}/msks forward 03c31bd241 22"
    )


def test_the_proxy_command_carries_the_import_path_in_the_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launched_as(monkeypatch, MODULE_FILE)
    monkeypatch.setattr(sys, "path", ["", str(tmp_path)])
    assert ssh.proxy_command("03c31bd241") == (
        f"ProxyCommand=env PYTHONPATH={tmp_path} "
        f"{shlex.quote(sys.executable)} -m msks.client.cli"
        " forward 03c31bd241 22"
    )


def test_the_interpreter_form_runs_a_module_without_a_console_script() -> None:
    """The fallback shape works end to end: ``env PYTHONPATH=…
    <interpreter> -m msks.conformance --help`` is the child ``msks
    image check`` spawns, run here under the test runner's launcher
    (no console script in argv[0])."""
    completed = subprocess.run(
        reinvoke.module_argv("msks.conformance", "--help"),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert "usage:" in completed.stdout


def test_the_carried_import_path_is_enough_on_its_own(tmp_path: Path) -> None:
    """Under nixpkgs the carried path is the only way in: the child
    is the bare interpreter, which finds nothing on its own. ``-S``
    stands in for that here — it skips the site processing that makes
    the venv importable — so the child finds ``msks`` through the
    carried ``PYTHONPATH`` alone, and the same child without the
    prefix cannot."""
    argv = reinvoke.module_argv("msks.conformance", "--help")
    at = argv.index(sys.executable)
    # The children run from a neutral directory with no inherited
    # PYTHONPATH: only the carried one may let the import through.
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    carried = subprocess.run(
        [*argv[: at + 1], "-S", *argv[at + 1 :]],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
        env=env,
    )
    assert carried.returncode == 0, carried.stderr
    assert "usage:" in carried.stdout
    bare = subprocess.run(
        [sys.executable, "-S", "-m", "msks.conformance", "--help"],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
        env=env,
    )
    assert bare.returncode != 0
    assert "No module named" in bare.stderr


def test_import_path_keeps_directories_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "path", ["/no/such/dir", "", os.getcwd()])
    assert reinvoke.import_path() == os.getcwd()
