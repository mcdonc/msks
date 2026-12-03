"""``msks rsync`` tests: the argument dispatch, the host fill,
the remote-shell string, the run loop.

The argv pieces are pinned separately, probed against the real
binary on both flavors a host ships (the last ``-e`` wins and
the ``-e`` value is word-split honoring double quotes in GNU
rsync and openrsync alike; a ``user@host:`` destination names
the user to the shell after the ``-e`` words — GNU as ``-l user
host``, openrsync as one ``user@host`` word), and — where a
local sshd exists — one integration test runs stock rsync
against it through the agent, proving the transport path
rsync's ssh children take. The scp-form dispatch (#1337) is
pinned at the parse and the CLI layers: the forms a command
line may take, and the refusals for none and for two.
"""

import shlex
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from msks.client import agent, cli, rsync, ssh
from test_client_ssh import (
    KEY,
    KEYGEN_BIN,
    PEM,
    SSH_BIN,
    SSHD_BIN,
    free_port,
    needs_sshd,
    wait_listening,
)
from testkeys import encrypted, mint


@pytest.fixture
def client_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The client environment the run loop reads — the operator
    identity KEY's public half pairs with (the session's file
    rung, #497), and no ambient agent, so the staging path stays
    deterministic (#490); tests that want an agent set
    SSH_AUTH_SOCK themselves."""
    monkeypatch.setenv("MSKSC_URL", "https://daemon")
    monkeypatch.setenv("MSKSC_TOKEN", "tok")
    operator = tmp_path / "operator-key"
    operator.write_text(PEM)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(operator))
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)


RSYNC_BIN = shutil.which("rsync")

needs_rsync = pytest.mark.skipif(
    RSYNC_BIN is None,
    reason="rsync must be on PATH (the devenv shell ships it)",
)


def rsync_flavor() -> str:
    """The stock binary's flavor, read from its own banner: GNU
    rsync and openrsync (macOS's stock rsync) agree on the
    word-splitting and the last-``-e`` semantics msks leans on
    but spell the ``user@host`` destination differently — the
    stock-argv pins branch on it (#1038)."""
    done = subprocess.run(
        [RSYNC_BIN, "--version"], capture_output=True, timeout=30
    )
    banner = (done.stdout + done.stderr).lower()
    return "openrsync" if b"openrsync" in banner else "gnu"


# --- the empty-host fill ---


@pytest.mark.parametrize(
    ("raw", "filled"),
    [
        (":/root/site/", "alpha:/root/site/"),
        (":out.tar", "alpha:out.tar"),
        (":", "alpha:"),
        ("root@:/root/site/", "root@alpha:/root/site/"),
        ("root@:out.tar", "root@alpha:out.tar"),
        ("a@b@:/x", "a@b@alpha:/x"),
        ("host:/x", "host:/x"),
        ("root@host:/x", "root@host:/x"),
        ("::mod", "::mod"),  # the daemon protocol, not an empty host
        ("host::mod", "host::mod"),
        ("./local", "./local"),
        ("out.tar", "out.tar"),
        ("-av", "-av"),
        ("sub/dir:file", "sub/dir:file"),  # colon past a slash is local
    ],
)
def test_filled_host(raw: str, filled: str) -> None:
    assert rsync.filled_host(raw, "alpha") == filled


def test_rsync_paths_fills_each_argument() -> None:
    assert rsync.rsync_paths(
        ["-av", "./site/", ":/root/site/", "--delete"], "alpha"
    ) == ["-av", "./site/", "alpha:/root/site/", "--delete"]


# --- the scp-form dispatch (#1337) ---


@pytest.mark.parametrize(
    ("arg", "host"),
    [
        ("alpha:/dst", "alpha"),
        ("alpha:", "alpha"),
        ("root@alpha:/root/x", "alpha"),
        ("a@b@alpha:/x", "alpha"),
        ("-avzP", None),
        ("--exclude=alpha:pat", None),
        ("--", None),
        ("./local", None),
        ("out.tar", None),
        ("sub/dir:file", None),  # colon past a slash is local
        ("/abs/path", None),
        (":/dst", None),  # the empty host: the workspace-first
        ("root@:/root/x", None),  # fill's own spelling, never a spec
        ("::mod", None),  # the daemon protocol, not a workspace
        ("host::mod", None),
        ("rsync://host/mod", None),
    ],
)
def test_spec_host(arg: str, host: str | None) -> None:
    assert rsync.spec_host(arg) == host


def test_spec_hosts_keeps_first_seen_order() -> None:
    assert rsync.spec_hosts(
        ["alpha:/a", "beta:/b", "alpha:/c", "./x", "-av"]
    ) == ["alpha", "beta"]
    assert rsync.spec_hosts(["-av", "./x"]) == []


def test_path_token_reads_a_local_path_shape() -> None:
    assert rsync.path_token("./src")
    assert rsync.path_token("src/x")
    assert rsync.path_token("/abs")
    assert rsync.path_token(".")
    assert rsync.path_token("..")
    assert rsync.path_token(".env")
    assert not rsync.path_token("alpha")


@pytest.mark.parametrize(
    ("arg", "marked"),
    [
        (":/dst", True),
        ("root@:/root/x", True),
        ("a@b@:/x", True),
        ("alpha:/dst", False),
        ("root@alpha:/x", False),
        ("-av", False),
        ("./local", False),
    ],
)
def test_fill_marked(arg: str, marked: bool) -> None:
    """The workspace-first form's own marker: an empty-host path,
    never a named spec, an option, or a local path."""
    assert rsync.fill_marked(arg) is marked


@pytest.mark.parametrize(
    ("argv", "parsed"),
    [
        # the scp spelling: flags, paths, and specs in one list
        (
            ["-avzP", "./local", "alpha:/place"],
            ("alpha", ["-avzP", "./local", "alpha:/place"]),
        ),
        (
            ["./localfiles", "alpha:/path"],
            ("alpha", ["./localfiles", "alpha:/path"]),
        ),
        (
            ["alpha:/path", "./localfiles"],
            ("alpha", ["alpha:/path", "./localfiles"]),
        ),
        (
            ["-aP", "root@alpha:/root/place", "./local"],
            ("alpha", ["-aP", "root@alpha:/root/place", "./local"]),
        ),
        # a bare word before a spec is a local source, the scp reading
        (["out.tar", "alpha:/dst"], ("alpha", ["out.tar", "alpha:/dst"])),
        # the empty host fills with the spec's own workspace
        (
            ["-av", "./s", "alpha:/d", ":/e"],
            ("alpha", ["-av", "./s", "alpha:/d", "alpha:/e"]),
        ),
        # the workspace-first spelling
        (
            ["alpha", "-av", ":/d", "./s"],
            ("alpha", ["-av", "alpha:/d", "./s"]),
        ),
        (
            ["alpha", "--", "-av", "./s", ":/d"],
            ("alpha", ["-av", "./s", "alpha:/d"]),
        ),
        (["--", "alpha", "-av", ":/d"], ("alpha", ["-av", "alpha:/d"])),
        # a spec naming the workspace-first word keeps that reading
        (
            ["alpha", "-av", "alpha:/s", "./x"],
            ("alpha", ["-av", "alpha:/s", "./x"]),
        ),
        (
            ["alpha", "-av", "root@alpha:/s", "./x"],
            ("alpha", ["-av", "root@alpha:/s", "./x"]),
        ),
        # the workspace-first form's own markers keep that reading,
        # whatever a split-apart option value seems to name: the
        # `--` separator and the empty-host path never flip a real
        # workspace-first line into the scp one (pre-#1337 parity)
        (
            ["alpha", "--", "-av", "beta:/s", "./x"],
            ("alpha", ["-av", "beta:/s", "./x"]),
        ),
        (
            ["alpha", "-av", "--exclude", "beta:pat", ":/d"],
            ("alpha", ["-av", "--exclude", "beta:pat", "alpha:/d"]),
        ),
        (
            ["alpha", "-av", ":/d", "beta:/e"],
            ("alpha", ["-av", "alpha:/d", "beta:/e"]),
        ),
    ],
)
def test_parse_argv(argv: list[str], parsed: tuple[str, list[str]]) -> None:
    assert rsync.parse_argv(argv) == parsed


def test_parse_argv_refuses_a_list_that_names_no_workspace() -> None:
    with pytest.raises(SystemExit, match="no workspace named"):
        rsync.parse_argv(["-av", "./a", "./b"])
    with pytest.raises(SystemExit, match="no workspace named"):
        rsync.parse_argv(["./a", "./b"])


def test_parse_argv_refuses_two_workspaces() -> None:
    with pytest.raises(SystemExit, match="one copy targets one"):
        rsync.parse_argv(["-av", "alpha:/a", "beta:/b", "./x"])
    with pytest.raises(SystemExit, match="one copy targets one"):
        rsync.parse_argv(["alpha", "-av", "alpha:/a", "beta:/b"])


def test_parse_argv_requires_arguments() -> None:
    """The bare word and the bare `--` refuse before any staging:
    the session never boots for rsync's own usage dump."""
    with pytest.raises(SystemExit, match="pass the copy arguments"):
        rsync.parse_argv([])
    with pytest.raises(SystemExit, match="pass the copy arguments"):
        rsync.parse_argv(["--"])
    with pytest.raises(SystemExit, match="pass the copy arguments"):
        rsync.parse_argv(["alpha"])
    with pytest.raises(SystemExit, match="pass the copy arguments"):
        rsync.parse_argv(["alpha", "--"])


# --- the remote-shell string and the argv ---


def test_config_directives_restate_the_session_options() -> None:
    lines = rsync.config_directives(
        [
            "-o",
            'ProxyCommand="/usr/bin/python -m x" fwd a 22',
            "-o",
            'UserKnownHostsFile="/tmp/known hosts"',
            "-o",
            "IdentitiesOnly=yes",
            "-i",
            "/tmp/my id.pub",
        ],
        "msks",
    )
    assert lines == [
        "User msks",
        'ProxyCommand "/usr/bin/python -m x" fwd a 22',
        'UserKnownHostsFile "/tmp/known hosts"',
        "IdentitiesOnly yes",
        'IdentityFile "/tmp/my id.pub"',
    ]


def test_config_directives_skip_words_that_name_no_directive() -> None:
    """A word that is neither ``-o`` nor ``-i`` (session_options
    emits none) adds no line — the translation restates the options
    it knows and invents nothing for the rest."""
    assert rsync.config_directives(["-q"], "msks") == ["User msks"]


def test_rsh_string_is_one_quoting_level() -> None:
    assert rsync.rsh_string("/tmp/msks-agent-x/ssh_config", []) == (
        "ssh -F /tmp/msks-agent-x/ssh_config"
    )
    assert rsync.rsh_string("/tmp/known cfg", []) == 'ssh -F "/tmp/known cfg"'


def test_rsh_string_carries_the_remembered_options() -> None:
    """The config's remembered ssh options (#385) ride the ``-e``
    value behind ``-F`` — ssh command-line tokens, so they outrank
    the settings the config file states the stock way."""
    extra = ["-A", "-o", "ServerAliveInterval=30"]
    assert rsync.rsh_string("/cfg", extra) == (
        "ssh -F /cfg -A -o ServerAliveInterval=30"
    )


def test_rsh_word_doubles_the_quotes_rsync_reads() -> None:
    """rsync's remote-shell splitter tracks quote characters alone
    (no backslash escapes), so an inner quote survives as a
    doubled quote and a backslash rides literally — verified
    against the real binary in the stand-in test below."""
    assert rsync.rsh_word('ForwardAgent="/a b"') == ('"ForwardAgent=""/a b"""')
    assert rsync.rsh_word("back\\slash word") == '"back\\slash word"'
    assert rsync.rsh_word("plain") == "plain"


def test_rsh_word_quotes_a_bare_quote_character() -> None:
    # A quote character in an otherwise plain word opens rsync's
    # quote mode and dies as a missing trailing quote — so any
    # word carrying one rides wrapped.
    assert rsync.rsh_word("it's") == '"it\'s"'
    assert rsync.rsh_word('say"hi') == '"say""hi"'


def test_write_ssh_config_carries_user_and_transport(tmp_path: Path) -> None:
    with agent.serve(agent.load_private(PEM), "") as served:
        options = ssh.session_options(
            "alpha", served.server_address, served.identity_path, "/kh"
        )
        path = rsync.write_ssh_config(served, options, "alice")
        assert path == str(Path(served.identity_path).parent / "ssh_config")
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        assert lines[0] == "User alice"
        assert ssh.proxy_command("alpha").partition("=")[2] in " ".join(lines)
        assert any(line.startswith("IdentityAgent ") for line in lines)
        assert any(line.startswith("IdentityFile ") for line in lines)
        assert "UserKnownHostsFile /kh" in lines
        assert "StrictHostKeyChecking accept-new" in lines
        assert "IdentitiesOnly yes" in lines


def test_build_args_carries_the_transport_and_fills_the_paths() -> None:
    argv = rsync.build_args("alpha", "/cfg", ["-av", ":/dst/"])
    assert argv[0] == "rsync"
    assert argv[1] == "-e"
    assert argv[2] == "ssh -F /cfg"  # every setting rides the config
    assert argv[3:] == ["-av", "alpha:/dst/"]


def test_build_args_quotes_a_config_path_with_whitespace() -> None:
    argv = rsync.build_args("alpha", "/tmp/known cfg", [])
    assert argv[2] == 'ssh -F "/tmp/known cfg"'


def test_build_args_puts_a_passthrough_e_last() -> None:
    """rsync takes the last ``-e`` it receives, so a passthrough
    ``-e`` overrides msks's transport — the same override shape
    ssh passthrough options have."""
    argv = rsync.build_args("alpha", "/cfg", ["-e", "ssh -l root", ":/dst/"])
    assert argv[1:3] == ["-e", "ssh -F /cfg"]  # msks's shell comes first
    assert argv[3:] == ["-e", "ssh -l root", "alpha:/dst/"]


def test_require_args_names_the_usage() -> None:
    with pytest.raises(SystemExit, match="pass the copy arguments"):
        rsync.require_args([])
    rsync.require_args(["-av", ":/x"])


# --- the run loop ---


class FakeAgent:
    """The served agent stand-in: socket and pubkey paths the run
    loop can write beside."""

    def __init__(self, tmp_path: Path) -> None:
        self.server_address = str(tmp_path / "agent.sock")
        self.identity_path = str(tmp_path / "identity.pub")


def fake_agent_serve(tmp_path: Path):
    """The agent.serve stand-in for one tmp directory."""

    @contextmanager
    def serve(private, comment):
        yield FakeAgent(tmp_path)

    return serve


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    """The run loop with a not-running workspace, a fake agent, and a
    recording subprocess; the recorded argvs come back."""

    async def fake_prepare(*args, **kwargs) -> tuple[dict, bool]:
        return KEY, False

    monkeypatch.setattr(ssh, "prepare", fake_prepare)
    monkeypatch.setattr(
        ssh,
        "known_hosts_path",
        lambda ws, base=None, instance=None: str(tmp_path),
    )
    monkeypatch.setattr(ssh.agent, "serve", fake_agent_serve(tmp_path))
    commands: list[list[str]] = []
    monkeypatch.setattr(
        ssh.subprocess,
        "run",
        lambda argv, **kwargs: (
            commands.append(argv),
            SimpleNamespace(returncode=7, stderr=""),
        )[1],
    )
    return commands


def test_run_workspace_rsync_runs_rsync_and_stops_the_agent(
    monkeypatch: pytest.MonkeyPatch,
    client_env: None,
    tmp_path: Path,
    wired: list[list[str]],
) -> None:
    stopped: list = []

    @contextmanager
    def tracking_serve(private, comment):
        try:
            yield FakeAgent(tmp_path)
        finally:
            stopped.append("stopped")

    monkeypatch.setattr(ssh.agent, "serve", tracking_serve)
    rc = rsync.run_workspace_rsync(["alpha", "-av", "./s/", ":/d/"])
    assert rc == 7
    argv = wired[0]
    assert argv[0] == "rsync"
    assert argv[1] == "-e"
    assert argv[-1] == "alpha:/d/"  # the empty host was filled
    assert stopped == ["stopped"]  # the agent tears down after rsync exits
    # A copy is a connection, not a shell (#858): rsync registers
    # no session record, and the host's open-shell count stays
    # empty after the run.
    from msks.client import sshsessions

    assert sshsessions.count_sessions() == {}


def test_run_workspace_rsync_reads_the_scp_form(
    client_env: None, wired: list[list[str]], tmp_path: Path
) -> None:
    """#1337: the scp spelling stages the workspace the spec's host
    names and hands rsync the list verbatim — the host already
    names the target, so no fill rewrites it."""
    rc = rsync.run_workspace_rsync(["-avzP", "./s/", "alpha:/d/"])
    assert rc == 7
    argv = wired[0]
    assert argv[0] == "rsync"
    assert argv[3:] == ["-avzP", "./s/", "alpha:/d/"]
    config = (tmp_path / "ssh_config").read_text(encoding="utf-8")
    assert ssh.proxy_command("alpha").partition("=")[2] in config


def test_run_workspace_rsync_refuses_the_bare_word_before_staging(
    client_env: None, wired: list[list[str]]
) -> None:
    """`msks rsync alpha` never reaches the session: no identity
    fetch, no boot, no rsync invocation — the usage line alone
    (the pre-#1337 behavior, kept)."""
    with pytest.raises(SystemExit, match="pass the copy arguments"):
        rsync.run_workspace_rsync(["alpha"])
    assert wired == []


def test_run_workspace_rsync_refuses_the_old_call_shape() -> None:
    """The pre-#1337 two-positional call binds silently wrong
    against the one-list signature — a string argv would
    character-slice into nonsense workspaces — so it refuses
    loudly instead."""
    with pytest.raises(TypeError, match="whole argument list"):
        rsync.run_workspace_rsync("alpha", ["-av", ":/d/"])


def test_run_workspace_rsync_rides_the_operator_agent(
    monkeypatch: pytest.MonkeyPatch,
    client_env: None,
    tmp_path: Path,
) -> None:
    """#490 on the copy side: an encrypted identity_file and the
    operator's agent holding the key — the per-session ssh config
    carries the operator's socket as the identity agent and names
    the identity by the served public half, and nothing stages."""
    pem, public = mint("ed25519")
    locked = tmp_path / "locked"
    locked.write_text(encrypted(pem))
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", str(locked))
    row = {
        "public_key": f"{public} msksd:alpha",
        "user": "alice",
    }

    async def fake_prepare(*args, **kwargs) -> tuple[dict, bool]:
        return row, False

    monkeypatch.setattr(ssh, "prepare", fake_prepare)
    monkeypatch.setattr(
        ssh,
        "known_hosts_path",
        lambda ws, base=None, instance=None: str(tmp_path),
    )

    def refuse_to_stage(private, comment):
        raise AssertionError("the private half must not be staged")

    with agent.serve(agent.load_private(pem), "yours") as held:
        monkeypatch.setattr(ssh.agent, "serve", refuse_to_stage)
        monkeypatch.setenv("SSH_AUTH_SOCK", held.server_address)
        commands: list[list[str]] = []
        configs: list[str] = []
        named: list[str] = []

        def fake_run(argv, **kwargs):
            commands.append(list(argv))
            words = shlex.split(argv[2])  # the -e value's ssh words
            config = Path(words[words.index("-F") + 1]).read_text(
                encoding="utf-8"
            )
            configs.append(config)
            identity_file = next(
                line[len("IdentityFile ") :].strip('"')
                for line in config.splitlines()
                if line.startswith("IdentityFile")
            )
            # Read while the session still holds the directory —
            # the adopted directory goes away with the session.
            named.append(Path(identity_file).read_text(encoding="utf-8"))
            return SimpleNamespace(returncode=0, stderr="")

        monkeypatch.setattr(ssh.subprocess, "run", fake_run)
        rc = rsync.run_workspace_rsync(["alpha", "-av", "./s/", ":/d/"])
    assert rc == 0
    argv = commands[0]
    assert argv[0] == "rsync"
    assert argv[-1] == "alpha:/d/"
    lines = configs[0].splitlines()
    assert f"IdentityAgent {held.server_address}" in lines
    assert named == [f"{public} msksd:alpha\n"]


def test_run_workspace_rsync_skips_the_wait_when_not_booted(
    client_env: None, wired: list[list[str]]
) -> None:
    rc = rsync.run_workspace_rsync(["alpha", ":/d/", "./d/"])
    assert rc == 7
    assert len(wired) == 1  # an already-running guest gets one command


def test_run_workspace_rsync_waits_out_a_first_boot(
    monkeypatch: pytest.MonkeyPatch,
    client_env: None,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def fake_prepare(*args, **kwargs) -> tuple[dict, bool]:
        return KEY, True

    monkeypatch.setattr(ssh, "prepare", fake_prepare)
    monkeypatch.setattr(
        ssh,
        "known_hosts_path",
        lambda ws, base=None, instance=None: str(tmp_path),
    )
    monkeypatch.setattr(ssh.agent, "serve", fake_agent_serve(tmp_path))
    clock = {"now": 0.0}
    monkeypatch.setattr(rsync.time, "monotonic", lambda: clock["now"])

    def advance(seconds: float) -> None:
        clock["now"] += 1.0

    monkeypatch.setattr(rsync.time, "sleep", advance)
    codes = iter([255, 255, 0, 7])  # two refusals, then seeded; rsync: 7
    commands: list[list[str]] = []

    def fake_run(argv, **kwargs) -> SimpleNamespace:
        commands.append(argv)
        clock["now"] += 1.0
        return SimpleNamespace(returncode=next(codes), stderr="")

    monkeypatch.setattr(ssh.subprocess, "run", fake_run)
    rc = rsync.run_workspace_rsync(["alpha", "-av", "./s/", ":/d/"])
    assert rc == 7
    assert len(commands) == 4  # three probes, then the one real run
    assert commands[-1][0] == "rsync"  # the copy itself carries no probe
    assert all(c[-1] == "true" for c in commands[:-1])
    err = capsys.readouterr().err
    assert err.count("not accepting the login yet") == 2


def test_run_workspace_rsync_names_a_missing_binary(
    monkeypatch: pytest.MonkeyPatch, client_env: None, wired: list[list[str]]
) -> None:
    def missing(argv, **kwargs):
        raise FileNotFoundError("rsync")

    monkeypatch.setattr(ssh.subprocess, "run", missing)
    with pytest.raises(SystemExit, match="rsync not found"):
        rsync.run_workspace_rsync(["alpha", ":/x", "./x"])


def test_run_workspace_rsync_names_a_missing_ssh_from_the_wait(
    monkeypatch: pytest.MonkeyPatch,
    client_env: None,
    tmp_path: Path,
) -> None:
    """The booted path probes before the copy: a missing ssh is the
    one-line exit there, naming THIS command (the probe machinery is
    shared with ``msks ssh``)."""

    async def fake_prepare(*args, **kwargs) -> tuple[dict, bool]:
        return KEY, True

    monkeypatch.setattr(ssh, "prepare", fake_prepare)
    monkeypatch.setattr(
        ssh,
        "known_hosts_path",
        lambda ws, base=None, instance=None: str(tmp_path),
    )
    monkeypatch.setattr(ssh.agent, "serve", fake_agent_serve(tmp_path))

    def probe_only(argv, timeout=None, **kwargs):
        if argv[0] == "ssh":
            raise FileNotFoundError("ssh")
        raise AssertionError("rsync ran before the probe")

    monkeypatch.setattr(ssh.subprocess, "run", probe_only)
    with pytest.raises(SystemExit, match="msks rsync: ssh not found"):
        rsync.run_workspace_rsync(["alpha", "-av", ":/x", "./x"])


# --- CLI wiring ---


def test_cli_hands_the_rsync_arguments_over_verbatim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everything after ``rsync`` reaches the module's own parse as
    one list — flags, remote specs, the workspace-first ``--``
    included — and the CLI layer adds no split of its own (typer's
    interspersed-off parse, #315; the scp form, #1337)."""
    calls: list = []
    monkeypatch.setattr(
        cli.wscommands,
        "run_workspace_rsync",
        lambda argv, transport=None: (calls.append(argv), 0)[1],
    )
    assert cli.main(["rsync", "alpha", "--", "-av", "./s/", ":/d/"]) == 0
    assert cli.main(["rsync", "-avzP", "./local", "alpha:/d"]) == 0
    assert cli.main(["rsync", "alpha", "-av", ":/d", "./s/"]) == 0
    assert calls == [
        ["alpha", "--", "-av", "./s/", ":/d/"],
        ["-avzP", "./local", "alpha:/d"],
        ["alpha", "-av", ":/d", "./s/"],
    ]


def test_cli_dispatch_reaches_the_rsync_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list = []
    monkeypatch.setattr(
        cli.wscommands,
        "run_workspace_rsync",
        lambda argv, transport=None: (calls.append(argv), 5)[1],
    )
    assert cli.main(["rsync", "./s/", "alpha:/d/"]) == 5
    assert calls == [["./s/", "alpha:/d/"]]


# --- the precedence the design rides on (ssh -G, stock parsing) ---


def ssh_g(config_path: str, *extra: str) -> dict[str, str]:
    """ssh's resolved configuration for a destination, as a
    keyword→value map (``ssh -G`` answers the parse the real
    connection would use)."""
    done = subprocess.run(
        [SSH_BIN, "-G", "-F", config_path, *extra, "alpha"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    return {
        line.split(None, 1)[0]: line.split(None, 1)[1]
        for line in done.stdout.splitlines()
        if len(line.split(None, 1)) == 2
    }


@needs_rsync
def test_the_config_user_is_a_default_the_command_line_overrides(
    tmp_path: Path,
) -> None:
    """The two stock-ssh behaviors the ``root@:`` spelling rides
    on, pinned: the generated config's ``User`` is the resolved
    default, and rsync's appended ``-l user`` (its ``user@host:``
    translation) overrides it. Also the translated, quoted config
    lines parse — a whitespace-carrying ``UserKnownHostsFile`` and
    ``ProxyCommand`` survive ``ssh``'s own config parser whole."""
    with agent.serve(agent.load_private(PEM), "") as served:
        options = ssh.session_options(
            "alpha",
            served.server_address,
            served.identity_path,
            str(tmp_path / "known hosts"),
        )
        cfg = tmp_path / "ssh_config"
        cfg.write_text(
            "\n".join(rsync.config_directives(options, "msks")) + "\n",
            encoding="utf-8",
        )
        resolved = ssh_g(str(cfg))
        assert resolved["user"] == "msks"
        assert resolved["userknownhostsfile"] == str(tmp_path / "known hosts")
        assert (
            resolved["proxycommand"]
            == (ssh.proxy_command("alpha").partition("=")[2])
        )
        assert resolved["identityfile"].splitlines()[0] == (
            served.identity_path
        )
        # rsync appends -l user after the -e words for user@host:
        # paths — the command line wins over the config default.
        assert ssh_g(str(cfg), "-l", "root")["user"] == "root"


@needs_rsync
def test_stock_rsync_shapes_the_remote_shell_argv(tmp_path: Path) -> None:
    """rsync's own argument shaping, pinned against the real
    binary with a stand-in remote shell: the ``-e`` value is
    word-split honoring double quotes — the one quoting level the
    design allows — the last ``-e`` wins, and a ``user@host:``
    destination names the user to the shell AFTER the ``-e``
    words: GNU rsync spells it ``-l user host``, openrsync
    (macOS's stock) as one ``user@host`` word — ssh reads both
    the same. The empty host GNU passes as an EMPTY word (ssh
    would parse rsync's first remote-command word as its
    destination), and openrsync refuses outright — why msks
    fills it either way."""
    flavor = rsync_flavor()
    argv_log = tmp_path / "rsh-argv.txt"
    standin = tmp_path / "ssh"
    standin.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$@" > ' + shlex_quote(str(argv_log)) + "\n"
    )
    standin.chmod(0o755)
    spaced = tmp_path / "ssh cfg"
    spaced.write_text("")
    source = tmp_path / "f"
    source.write_text("x")

    def recorded(*call: str) -> list[str]:
        argv_log.write_text("")
        done = subprocess.run(
            [RSYNC_BIN, *call], capture_output=True, timeout=30
        )
        assert done.returncode != 0 or argv_log.read_text(), done
        return argv_log.read_text().splitlines()

    argv = recorded(
        "-e", f'{standin} -F "{spaced}"', str(source), "root@alpha:/x"
    )
    assert argv[:2] == ["-F", str(spaced)]  # one word, quotes honored
    if flavor == "gnu":
        assert argv[2:5] == ["-l", "root", "alpha"]
        assert argv[5] == "rsync" and "--server" in argv
        assert recorded("-e", f"{standin}", str(source), ":/x")[:2] == [
            "",
            "rsync",
        ]
    else:
        # openrsync: the destination arrives as ONE user@host word
        # (ssh parses it as it parses the split pair), and the empty
        # host is refused before any remote shell runs — the same
        # two faces of the fill msks makes, seen from openrsync.
        assert argv[2] == "root@alpha"
        assert argv[3] == "rsync" and "--server" in argv
        assert recorded("-e", f"{standin}", str(source), ":/x") == []

    # The remembered-options tail rides the same one level: a
    # token carrying ssh's config quoting (a spaced ForwardAgent
    # socket) arrives at ssh with its quotes intact (#385).
    extra = ["-o", f'ForwardAgent="{tmp_path}/my agent/sock"', "-A"]
    tail = " ".join(rsync.rsh_word(word) for word in extra)
    argv = recorded(
        "-e", f'{standin} -F "{spaced}" {tail}', str(source), "alpha:/x"
    )
    assert argv[0:2] == ["-F", str(spaced)]
    assert argv[2:5] == extra
    later = tmp_path / "later-shell"
    later.write_text("#!/bin/sh\nexit 42\n")
    later.chmod(0o755)
    argv_log.write_text("")
    done = subprocess.run(
        [
            RSYNC_BIN,
            "-e",
            f"{standin}",
            "-e",
            str(later),
            str(source),
            "alpha:/x",
        ],
        capture_output=True,
        timeout=30,
    )
    # The exit status is whichever side of rsync's internal race
    # wins: 42, the later shell's own status, when rsync reaps the
    # child first; 12, rsync's protocol-stream error, when it sees
    # the closed pipe first (both observed on 3.5.0, ~2% the
    # latter locally; openrsync has only been observed reaping the
    # child). Either way the LAST -e ran and the first one never
    # did — its log stayed empty.
    statuses = (42, 12) if flavor == "gnu" else (42,)
    assert done.returncode in statuses and not argv_log.read_text()


def shlex_quote(value: str) -> str:
    """A path safe inside the stand-in's own double-quoted shell
    string."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


# --- stock rsync against a local sshd, through the agent ---


@needs_sshd
@needs_rsync
def test_rsync_copies_both_directions_through_the_agent(
    tmp_path: Path,
) -> None:
    """The semantics ``msks rsync`` depends on, proven against the
    real tools: rsync's ssh child authenticates from the
    IdentityAgent listing alone (no identity file), under
    IdentitiesOnly, and the per-session ``-F`` config supplies the
    default login user — the stock behaviors the ``-e`` string and
    :func:`rsync.write_ssh_config` build on."""
    import os
    import pwd

    user = pwd.getpwuid(os.getuid()).pw_name
    hostkey = tmp_path / "host_ed25519"
    keygen = subprocess.run(
        [KEYGEN_BIN, "-t", "ed25519", "-N", "", "-q", "-f", str(hostkey)],
        timeout=30,
    )
    assert keygen.returncode == 0, keygen.stderr
    authorized = tmp_path / "authorized_keys"
    private = agent.load_private(PEM)
    authorized.write_text(
        private.public_key()
        .public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        .decode()
        + "\n"
    )
    port = free_port()
    config = tmp_path / "sshd_config"
    config.write_text(
        f"Port {port}\n"
        "ListenAddress 127.0.0.1\n"
        f"HostKey {hostkey}\n"
        f"AuthorizedKeysFile {authorized}\n"
        "UsePAM no\n"
        "StrictModes no\n"
        "PasswordAuthentication no\n"
        f"PidFile {tmp_path / 'sshd.pid'}\n",
    )
    sshd_stderr = tmp_path / "sshd.log"
    sshd_log = open(sshd_stderr, "ab")
    sshd = subprocess.Popen(
        [SSHD_BIN, "-D", "-e", "-f", str(config)],
        stdout=subprocess.DEVNULL,
        stderr=sshd_log,
    )
    try:
        wait_listening(port, evidence=sshd_stderr)
        with agent.serve(private, "msksd:alpha") as served:
            # The real machinery's shape: the session settings as a
            # per-session config, the -e value at "ssh -F <path>" —
            # with the test's port and host-key posture in place of
            # the forward transport.
            ssh_config = tmp_path / "ssh_config"
            ssh_config.write_text(
                "\n".join(
                    rsync.config_directives(
                        [
                            "-o",
                            f"Port={port}",
                            "-o",
                            "BatchMode=yes",
                            "-o",
                            "IdentitiesOnly=yes",
                            "-o",
                            f"IdentityAgent={served.server_address}",
                            "-i",
                            served.identity_path,
                            "-o",
                            "StrictHostKeyChecking=no",
                            "-o",
                            "UserKnownHostsFile=/dev/null",
                        ],
                        user,
                    )
                )
                + "\n"
            )
            rsh = rsync.rsh_string(str(ssh_config), [])
            src = tmp_path / "src"
            src.mkdir()
            (src / "payload.txt").write_text("over the forward\n")
            remote = tmp_path / "remote-out"
            remote.mkdir()
            pushed = subprocess.run(
                [
                    RSYNC_BIN,
                    "-e",
                    rsh,
                    "-a",
                    f"{src}/",
                    f"127.0.0.1:{remote}/",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert pushed.returncode == 0, pushed.stderr
            assert (remote / "payload.txt").read_text() == "over the forward\n"
            pulled_to = tmp_path / "pull"
            pulled_to.mkdir()
            pulled = subprocess.run(
                [
                    RSYNC_BIN,
                    "-e",
                    rsh,
                    "-a",
                    f"127.0.0.1:{remote}/payload.txt",
                    str(pulled_to / "back.txt"),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert pulled.returncode == 0, pulled.stderr
            assert (pulled_to / "back.txt").read_text() == "over the forward\n"
    finally:
        sshd.terminate()
        sshd.wait(timeout=10)
        sshd_log.close()
