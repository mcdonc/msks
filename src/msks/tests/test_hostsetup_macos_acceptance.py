"""The macOS acceptance harness (#740): the setup tool's phases
run for real on a disposable macOS host — a GitHub Actions runner
— against a local fake msksd, real launchd, the real brew prefix,
and the real client config tree.

The harness fakes exactly one seam: the runner's in-VM shell
(``Runner.shell``, the ``limactl shell`` coupling #1455 gathered
into one method), the tool's only VM coupling. Everything else
executes the shipped code against the host's real facilities, so
a green run is the release confidence the Linux CI cannot give
the macOS surface: nobody hand-verifies it between releases.

Gated twice: darwin only, and ``MSKS_MACOS_ACCEPTANCE=1`` — the
harness loads a real LaunchAgent and writes into the real brew
prefix, so it must never run in a plain developer checkout. The
release workflow copies this module and its sibling
``test_hostsetup_macos`` (whose ``patch_phase`` the harness
reuses) out of the checkout and runs the acceptance module
against the installed wheel — the sibling only rides its import
— where the checkout's tree must not shadow the code under test;
the sibling imports only the wheel, pytest, and the stdlib, so
the pair imports whole there.

The LaunchAgent test runs under its own label, never the real
tool's: a disposable host cannot have a real agent under
``com.msks.msksd-vm``, and a developer machine that does stays
untouched. The brew-prefix link test stands down the same way
when any file already holds a path the claim or the uninstall
sweep would touch.
"""

import http.server
import json
import os
import plistlib
import shutil
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from pathlib import Path

import pytest
from msks.client import hostsetup_macos as mac
from msks.client.config import parse_config_doc
from msks.server import hostsetup_macos as cli
from msks.server.tls import load_or_generate
from test_hostsetup_macos import patch_phase

pytestmark = [
    pytest.mark.skipif(
        sys.platform != "darwin",
        reason="the acceptance harness runs on macOS",
    ),
    pytest.mark.skipif(
        os.environ.get("MSKS_MACOS_ACCEPTANCE") != "1",
        reason="set MSKS_MACOS_ACCEPTANCE=1 on a disposable macOS "
        "host (loads a LaunchAgent, writes the brew prefix)",
    ),
]

#: The harness's own launchd label: the real tool's label stays
#: untouched on any host that carries a real agent.
AGENT_TEST_LABEL = "com.msks.acceptance"

#: The open-mechanics test's own label, beside the one above.
OPEN_TEST_LABEL = "com.msks.acceptance.open"

#: The throwaway app's bundle identifier — the name the open
#: program resolves by, never the real app's.
THROWN_ID = "sh.msks.acceptance.thrown"

#: LaunchServices' registration tool, by its long path (no
#: shorter alias ships on the stock macOS).
LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/"
    "Frameworks/LaunchServices.framework/Support/lsregister"
)


class HealthHandler(http.server.BaseHTTPRequestHandler):
    """The daemon's public surface: /api/v1/health answers the
    version word; anything else answers 401 (any HTTP answer
    proves the listener, the verify pass's own rule)."""

    def do_GET(self) -> None:
        if self.path == "/api/v1/health":
            body = json.dumps(
                {"status": "ok", "version": mac.vm_version()}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(401)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        del format, args  # keep the runner's log readable


class FakeDaemon:
    """A local msksd stand-in: the daemon's real TLS shape — a
    self-signed CA and leaf minted by the daemon's own code — on
    a random loopback port, plus the fake VM state the vm_shell
    seam serves (the CA file and the bootstrap token beside it)."""

    def __init__(self, state_dir: Path) -> None:
        state_dir.mkdir(parents=True)
        cert, key, _fp = load_or_generate(state_dir, "127.0.0.1", None, None)
        self.state_dir = state_dir
        self.ca_pem = (state_dir / "msks-ca.pem").read_text()
        (state_dir / "bootstrap-token").write_text("acceptance-token\n")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), HealthHandler
        )
        self.server.socket = context.wrap_socket(
            self.server.socket, server_side=True
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.serving = False

    def start(self) -> None:
        """Serve — the fixture's daemon; the negative arms' second
        daemons stay unstarted (a listener that answers TCP but
        never completes a handshake is exactly their shape)."""
        self.thread.start()
        self.serving = True

    def close(self) -> None:
        """Stop the listener. shutdown() waits on an event only a
        running serve loop raises, so a daemon that never started
        skips straight to closing the socket."""
        if self.serving:
            self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def daemon(tmp_path: Path) -> Generator[FakeDaemon]:
    """One fake msksd per test, started and stopped around it."""
    fake = FakeDaemon(tmp_path / "daemon-state")
    fake.start()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def client_tree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The client's config tree and the agent's paths, relocated:
    the harness writes real files, never the host's own."""
    monkeypatch.setenv("MSKSC_CONFIG_DIR", str(tmp_path / "config"))
    patch_phase(monkeypatch, "MAC_CA", tmp_path / "config" / "ca.pem")
    patch_phase(monkeypatch, "MAC_TOKEN", tmp_path / "config" / "vm.token")
    patch_phase(
        monkeypatch, "AGENT_PLIST", tmp_path / "LaunchAgents" / "agent.plist"
    )
    patch_phase(monkeypatch, "AGENT_LOG", tmp_path / "Logs" / "agent.log")
    return tmp_path


@pytest.fixture
def vm_seam(monkeypatch: pytest.MonkeyPatch, daemon: FakeDaemon) -> FakeDaemon:
    """The one faked seam: the runner's in-VM shell answers the
    tool's cat probes from the fake daemon's state, the way the
    VM's own files would (``Runner.shell`` — #1455 gathered every
    phase's ``limactl shell`` into the one method this patches)."""

    def fake_vm_shell(script: str) -> str:
        if "msks-ca.pem" in script:
            return (daemon.state_dir / "msks-ca.pem").read_text()
        if "bootstrap-token" in script:
            return "acceptance-token\n"
        return ""

    monkeypatch.setattr(
        mac.Runner,
        "shell",
        lambda self, script: fake_vm_shell(script),
    )
    return daemon


# --- the runner itself ------------------------------------------------


def test_the_chip_gate_answers_on_real_hardware() -> None:
    """#676's gate against the host's real chip word: an M1/M2
    class chip refuses (the runner's own shape, and the reason a
    full setup run can never happen there), anything else passes
    — both arms are the pinned behavior, read from the real
    sysctl, not a mock."""
    brand = subprocess.run(
        ["sysctl", "-n", "machdep.cpu.brand_string"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if brand.startswith(("Apple M1", "Apple M2")):
        with pytest.raises(mac.MacSetupError, match="nested"):
            mac.check_chip_class()
    else:
        mac.check_chip_class()


@pytest.mark.skipif(
    shutil.which("limactl") is not None,
    reason="limactl is installed — the stock-runner arm needs its absence",
)
def test_a_stock_host_names_the_install_remedy() -> None:
    """The check pass on a host without Lima: the real PATH, the
    real refusal — the remedy names the tool, never an install
    (the check pass mutates nothing)."""
    with pytest.raises(mac.MacSetupError, match="run the tool"):
        mac.require_lima(mac.Runner(), install=False)


@pytest.mark.skipif(
    shutil.which("limactl") is None,
    reason="brew install lima first (the weekly drift job)",
)
def test_lima_parsing_against_the_real_binary() -> None:
    """The drift probe (#740): the version word and the floor,
    read from the real limactl the drift job just installed —
    an upstream change in the CLI's answers or exit codes
    surfaces here, weekly, instead of in a user's terminal. The
    listing-schema arm (the name/status fields every entry
    carries) runs wherever the host's limactl lists at least
    one instance — a dev Mac with a real VM; a stock runner's
    empty listing keeps that arm vacuous, and standing up a
    throwaway VM weekly would cost a full image download."""
    word = mac.lima_version_output(mac.Runner())
    assert word
    assert mac.lima_version_tuple(word) >= mac.LIMA_FLOOR
    listing = mac.Runner().run(["limactl", "list", "--json"], capture=True)
    entries = mac.listing_entries(listing)
    assert all("name" in entry and "status" in entry for entry in entries)
    # A host with a real msksd VM (a dev machine) reads its
    # entry back; a stock runner reads absence.
    entry = mac.vm_entry(mac.Runner(), mac.VM_NAME)
    if entry is not None:
        assert entry["status"]


# --- the verify pass --------------------------------------------------


def test_the_verify_pass_holds_against_a_real_listener(
    daemon: FakeDaemon, tmp_path: Path
) -> None:
    """Real TLS end to end: the any-answer probe, the chain
    proof, and the version word — and the negative arm: a CA
    from another daemon fails the chain and maps to the --port
    remedy (a real handshake refusal, not a mock)."""
    mac.verify_daemon(daemon.port)
    mac.verify_chain(daemon.port, daemon.ca_pem)
    assert cli.daemon_version(daemon.port) == mac.vm_version()
    other = FakeDaemon(tmp_path / "other-state")
    try:
        with pytest.raises(mac.MacSetupError, match="--port"):
            mac.verify_chain(daemon.port, other.ca_pem)
    finally:
        other.close()


def test_a_mismatched_vm_ca_refuses_before_any_file_lands(
    daemon: FakeDaemon,
    client_tree: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#733's ordering against real TLS: when the VM seam serves
    a CA from another daemon (the fetch and the listener
    disagreeing), client_preset refuses at the chain proof and
    no client file lands — the CA, the token, and the config a
    working client reads all stay absent."""
    other = FakeDaemon(tmp_path / "other-state")

    def other_ca_vm_shell(script: str) -> str:
        if "msks-ca.pem" in script:
            return (other.state_dir / "msks-ca.pem").read_text()
        if "bootstrap-token" in script:
            return "acceptance-token\n"
        return ""

    monkeypatch.setattr(
        mac.Runner,
        "shell",
        lambda self, script: other_ca_vm_shell(script),
    )
    try:
        with pytest.raises(mac.MacSetupError, match="--port"):
            mac.client_preset(mac.Runner(), daemon.port)
    finally:
        other.close()
    assert not mac.MAC_CA.exists()
    assert not mac.MAC_TOKEN.exists()
    assert not Path(mac.default_config_path()).exists()


def test_client_preset_lands_the_real_client_files(
    daemon: FakeDaemon, vm_seam: FakeDaemon, client_tree: Path
) -> None:
    """The whole preset pass against the fake daemon: the CA,
    the token, and the config land with the house modes, the
    preset names the config a bare msks reads (#1238 — no
    exports), the config loads under the client's own
    parser, and a second run is the idempotent no-op."""
    preset = mac.client_preset(mac.Runner(), daemon.port)
    assert (
        f"a bare msks reaches the daemon at https://127.0.0.1:{daemon.port}"
        in preset
    )
    assert str(Path(mac.default_config_path())) in preset
    assert "export MSKSC" not in preset
    assert mac.MAC_CA.read_text() == daemon.ca_pem.strip() + "\n"
    assert mac.MAC_CA.stat().st_mode & 0o777 == 0o600
    assert mac.MAC_TOKEN.read_text() == "acceptance-token\n"
    assert mac.MAC_TOKEN.stat().st_mode & 0o777 == 0o600
    config = Path(mac.default_config_path())
    assert config.read_text() == mac.client_config_body(daemon.port)
    doc = parse_config_doc(config.read_text(), str(config))
    entry = doc["daemons"][mac.MANAGED_ALIAS]
    assert entry["url"] == f"https://127.0.0.1:{daemon.port}"
    assert entry["token_file"] == str(mac.MAC_TOKEN)
    assert entry["cafile"] == str(mac.MAC_CA)
    assert doc["active_daemon"] == mac.MANAGED_ALIAS
    # The rerun leaves every client file unchanged — bytes and
    # mode exactly as the first run left them (the
    # operator-visible contract; whether the writes happened
    # again underneath is not observable and not asserted).
    ca_bytes = mac.MAC_CA.read_bytes()
    token_bytes = mac.MAC_TOKEN.read_bytes()
    config_bytes = config.read_bytes()
    mac.client_preset(mac.Runner(), daemon.port)
    assert mac.MAC_CA.read_bytes() == ca_bytes
    assert mac.MAC_CA.stat().st_mode & 0o777 == 0o600
    assert mac.MAC_TOKEN.read_bytes() == token_bytes
    assert config.read_bytes() == config_bytes


# --- the login agent and the client link -------------------------------


def test_the_login_agent_loads_and_unloads_through_launchd(
    monkeypatch: pytest.MonkeyPatch, client_tree: Path
) -> None:
    """The agent pass through the real launchd: the plist is
    written, the label bootstraps into the runner's gui domain,
    kickstart runs the job, and the uninstall mirror boots it
    out again. The program is /usr/bin/true — limactl's slot in
    the plist, held by a command the runner carries; the label is
    the harness's own, never the real tool's."""
    patch_phase(monkeypatch, "limactl_path", lambda runner: "/usr/bin/true")
    patch_phase(monkeypatch, "AGENT_LABEL", AGENT_TEST_LABEL)
    mac.ensure_agent(mac.Runner())
    try:
        assert mac.agent_loaded()
        doc = plistlib.loads(mac.AGENT_PLIST.read_bytes())
        assert doc["Label"] == AGENT_TEST_LABEL
        assert doc["ProgramArguments"] == [
            "/usr/bin/true",
            "start",
            mac.VM_NAME,
        ]
    finally:
        mac.remove_agent()
    assert not mac.agent_loaded()
    assert not mac.AGENT_PLIST.exists()


def build_thrown_app(app: Path, log: Path) -> None:
    """The throwaway app the open-mechanics test resolves: a
    script main executable that records its argv and its own
    path (the two facts the test asserts — the argument
    arrived, and the app ran from the location LaunchServices
    resolved), the Info.plist naming the harness's own bundle
    identifier, and nothing else."""
    exe = app / "Contents" / "MacOS" / "thrown"
    exe.parent.mkdir(parents=True)
    exe.write_text(f'#!/bin/sh\necho "argv=[$*] exe=$0" >> "{log}"\n')
    exe.chmod(0o755)
    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleExecutable": "thrown",
                "CFBundleIdentifier": THROWN_ID,
                "CFBundleName": "Thrown",
                "CFBundlePackageType": "APPL",
            }
        )
    )


def wait_for_log(log: Path, needle: str, *, seconds: float = 30.0) -> bool:
    """Poll the throwaway app's record: LaunchServices resolves
    and launches asynchronously past `open`'s own return, and
    its database updates land on their own schedule after a
    registration or a move — the poll is the wait, not a
    sleep's guess."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if log.exists() and needle in log.read_text(errors="ignore"):
            return True
        time.sleep(0.5)
    return False


def test_the_open_launch_resolves_follows_the_app_and_unloads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The app's login mechanics on the real OS (#1459): the
    plist the shipped code writes — `open -n -g -b <id> --args
    --start-vm` over the throwaway app's identifier — loads
    through the real launchd, and the kickstart runs the job:
    the app's record answers with the argument in its argv.
    The app then moves (renamed and relocated — LaunchServices
    follows both a Finder drag and a shell move, the spike's
    own finding), a second kickstart resolves the new home, and
    the uninstall mirror boots the agent out. The label is the
    harness's own, never the real tool's; the app lives under
    the user's Applications — a location LaunchServices scans —
    and leaves with the test."""
    applications = Path.home() / "Applications"
    applications.mkdir(parents=True, exist_ok=True)
    app = applications / "Thrown.app"
    log = tmp_path / "thrown.log"
    moved = applications / "Moved" / "Renamed.app"
    patch_phase(monkeypatch, "AGENT_LABEL", OPEN_TEST_LABEL)
    patch_phase(
        monkeypatch, "AGENT_PLIST", tmp_path / "LaunchAgents" / "open.plist"
    )
    patch_phase(monkeypatch, "AGENT_LOG", tmp_path / "Logs" / "open.log")
    try:
        build_thrown_app(app, log)
        # Registration plus one launch by path: the executable's
        # own sanity run, and the app in the database the -b
        # lookup reads.
        subprocess.run(
            [LSREGISTER, "-f", str(app)], capture_output=True, check=True
        )
        subprocess.run(
            ["/usr/bin/open", str(app)], capture_output=True, check=True
        )
        assert wait_for_log(log, "argv=[] exe=")
        try:
            mac.ensure_agent(mac.Runner(), contents=app / "Contents")
            assert mac.agent_loaded()
            doc = plistlib.loads(mac.AGENT_PLIST.read_bytes())
            assert doc["ProgramArguments"] == [
                "/usr/bin/open",
                "-n",
                "-g",
                "-b",
                THROWN_ID,
                "--args",
                mac.START_VM,
            ]
            # The kickstart's job: the argument reached the app.
            assert wait_for_log(log, "argv=[--start-vm]")
            # The move: the app renamed and relocated, the same
            # drag a user takes out of /Applications — and the
            # resolution still finds it from the identifier.
            moved.parent.mkdir(parents=True, exist_ok=True)
            app.rename(moved)
            mac.ensure_agent(mac.Runner(), contents=moved / "Contents")
            assert wait_for_log(log, "Renamed.app")
            line = [
                text
                for text in log.read_text().splitlines()
                if "Renamed.app" in text
            ][-1]
            assert "argv=[--start-vm]" in line
        finally:
            mac.remove_agent()
    finally:
        shutil.rmtree(app, ignore_errors=True)
        shutil.rmtree(moved, ignore_errors=True)
        shutil.rmtree(applications / "Moved", ignore_errors=True)
        log.unlink(missing_ok=True)
        subprocess.run([LSREGISTER, "-u", str(app)], capture_output=True)
        subprocess.run([LSREGISTER, "-u", str(moved)], capture_output=True)
    assert not mac.agent_loaded()
    assert not mac.AGENT_PLIST.exists()


@pytest.mark.skipif(
    shutil.which("brew") is None,
    reason="the harness needs the brew prefix",
)
def test_the_client_links_claim_the_brew_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The link pass against the real brew prefix (#719, #734):
    both client commands claim their path, the check row reads
    them back green, and the uninstall sweep removes them. The
    harness stands down when any file already holds a link path
    or any sweep path already holds a symlink — the sweep's
    fallback dirs (/usr/local/bin on an arm64 Mac migrated from
    Intel) can carry a real deployment's stale links, and a real
    deployment's links are never touched."""
    for command in cli.CLIENT_COMMANDS:
        (tmp_path / command).write_text("#!/bin/sh\n")
    patch_phase(
        monkeypatch,
        "client_sibling",
        lambda command: str(tmp_path / command),
    )
    prefix = cli.brewed_prefix(mac.Runner())
    sweep = {
        path
        for command in cli.CLIENT_COMMANDS
        for path in ([f"{prefix}/bin/{command}"] if prefix else [])
        + [f"{bin_}/{command}" for bin_ in cli.FALLBACK_BREW_BINS]
    }
    held = [p for p in sweep if Path(p).is_symlink()]
    held += [p for p in sweep if Path(p).exists()]
    if held:
        pytest.skip(
            f"{sorted(set(held))} already hold paths — the "
            "harness never touches a file it did not place"
        )
    sweep_note = ""
    try:
        note = cli.link_client_mac(mac.Runner())
        for command in cli.CLIENT_COMMANDS:
            assert f"{prefix}/bin/{command}" in note
        row = cli.client_link_row(mac.Runner())
        for command in cli.CLIENT_COMMANDS:
            assert f"{command} answers at " in row
            link = Path(f"{prefix}/bin/{command}")
            assert link.is_symlink() and link.exists()
    finally:
        sweep_note = cli.remove_client_link(mac.Runner())
    assert "are gone" in sweep_note
    for command in cli.CLIENT_COMMANDS:
        assert not Path(f"{prefix}/bin/{command}").exists()


@pytest.mark.skipif(
    shutil.which("brew") is None,
    reason="the harness needs the brew prefix",
)
def test_the_dictation_shims_claim_the_brew_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dictation phase against the real brew prefix (#1216):
    the shims claim their paths executable and
    sentinel-carrying, the check row reads them back green, and
    the uninstall sweep removes them. The engines' brew arm is
    the unit suite's capture (the fake run boundary); the
    harness pins the probe so the phase lands shims alone. The
    harness stands down when any file already holds a path — a
    real deployment's shims are never touched."""
    patch_phase(monkeypatch, "missing_engines", lambda: [])
    prefix = cli.brewed_prefix(mac.Runner())
    sweep = {
        path
        for name in cli.SHIM_NAMES
        for path in ([f"{prefix}/bin/{name}"] if prefix else [])
        + [f"{bin_}/{name}" for bin_ in cli.FALLBACK_BREW_BINS]
    }
    held = [p for p in sweep if Path(p).is_symlink()]
    held += [p for p in sweep if Path(p).exists()]
    if held:
        pytest.skip(
            f"{sorted(set(held))} already hold paths — the "
            "harness never touches a file it did not place"
        )
    sweep_note = ""
    try:
        note = cli.install_dictation(mac.Runner())
        for name in cli.SHIM_NAMES:
            assert f"{prefix}/bin/{name}" in note
        row = cli.dictation_row(mac.Runner())
        assert "the shims at" in row
        for name in cli.SHIM_NAMES:
            path = Path(f"{prefix}/bin/{name}")
            assert path.exists() and cli.SENTINEL in path.read_text()
            assert path.stat().st_mode & 0o777 == 0o755
    finally:
        sweep_note = cli.remove_dictation_shims(mac.Runner())
    assert "are gone" in sweep_note
    for name in cli.SHIM_NAMES:
        assert not Path(f"{prefix}/bin/{name}").exists()
