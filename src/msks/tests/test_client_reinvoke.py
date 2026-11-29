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
import subprocess
import sys
from pathlib import Path

import pytest
from msks.client import reinvoke, ssh
from msks.client.forwarding import config_quote


def script_at(
    tmp_path: Path, name: str = "msks", *, executable: bool = True
) -> Path:
    """A console script standing in for the running entry point."""
    path = tmp_path / name
    path.write_text("#!/bin/sh\n")
    if executable:
        path.chmod(0o755)
    return path


def test_the_running_console_script_is_the_shape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = script_at(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(script), "ls"])
    assert reinvoke.entry_point("msks.client.cli") == str(script)
    assert reinvoke.module_argv("msks.client.cli", "forward", "ws", "22") == [
        str(script),
        "forward",
        "ws",
        "22",
    ]


def test_a_bare_script_name_resolves_on_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A shell that ran ``msks`` passes the bare word as argv[0].
    script = script_at(tmp_path)
    monkeypatch.setattr(sys, "argv", ["msks", "ssh", "ws"])
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    assert reinvoke.module_argv("msks.client.cli", "ssh", "ws") == [
        str(script),
        "ssh",
        "ws",
    ]


def test_a_bare_script_name_off_path_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "argv", ["msks", "ls"])
    monkeypatch.setenv("PATH", str(tmp_path))
    assert reinvoke.launcher_path("msks") is None
    assert reinvoke.entry_point("msks.client.cli") is None
    assert reinvoke.module_argv("msks.client.cli", "ls")[-3:] == [
        "-m",
        "msks.client.cli",
        "ls",
    ]


def test_a_python_m_launch_takes_the_interpreter_form(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["/venv/lib/msks/client/cli/__main__.py", "ssh", "ws"]
    )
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
    monkeypatch.setattr(sys, "argv", [str(script_at(tmp_path, "pytest"))])
    assert reinvoke.entry_point("msks.client.cli") is None
    popup = script_at(tmp_path, "msks-term-popup")
    monkeypatch.setattr(sys, "argv", [str(popup), "pane"])
    assert reinvoke.entry_point("msks.client.cli") is None
    assert reinvoke.module_argv("msks.client.term_popup", "pane") == [
        str(popup),
        "pane",
    ]


def test_a_module_without_a_console_script_takes_the_interpreter_form(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "argv", [str(script_at(tmp_path))])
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


def test_a_missing_or_unexecutable_script_falls_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "msks"), "ls"])
    assert reinvoke.entry_point("msks.client.cli") is None
    plain = script_at(tmp_path, executable=False)
    assert reinvoke.entry_point("msks.client.cli") is None
    assert plain.exists()


def test_no_import_path_means_no_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "argv", [str(script_at(tmp_path, "pytest"))])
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
    script = script_at(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(script), "ssh", "ws"])
    assert ssh.proxy_command("03c31bd241") == (
        f"ProxyCommand={script} forward 03c31bd241 22"
    )


def test_the_proxy_command_carries_the_import_path_in_the_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "argv", ["/venv/lib/msks/client/cli/__main__.py"])
    monkeypatch.setattr(sys, "path", ["", str(tmp_path)])
    assert ssh.proxy_command("03c31bd241") == (
        f"ProxyCommand=env PYTHONPATH={tmp_path} "
        f"{config_quote(sys.executable)} -m msks.client.cli"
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
