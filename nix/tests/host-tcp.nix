# The NixOS-host TCP listener test (#1269): the remote-client
# branch of the module, run. checks.host (#1256) pins the default
# posture — the shared socket, egress on, a workspace with a host
# share; checks.module reads both branches as evaluated strings.
# This lane boots the other listener: the daemon on one VM serving
# TCP alone (the pre-#1255 default, the shape a host that serves
# remote clients keeps), and a client-only host on a second VM
# connecting over programs.msks — the first runtime exercise of the
# client-only branch too (its file was eval-only, through
# clientCfgClientOnly in checks.module).
#
# The shapes it covers, and the lanes they stay with:
#
#   - the unit's fail-closed secrets contract: the EnvironmentFile
#     (services.msksd.environmentFile) does not exist at boot, the
#     start job refuses, Restart=always retries, and the file's
#     arrival brings the unit up — asserted as the auto-restart
#     SubState before the write and the active unit after it.
#   - TLS the daemon generates: the CA written 0644 into the state
#     dir, copied to the client the way an operator copies it
#     (out of band, through the test driver), and a client that
#     does not trust it refused at the handshake.
#   - the firewall: openFirewall opens the listener's port to the
#     test network, and the client's curl and msks reach it through
#     NixOS's default-on firewall — the first runtime exercise of
#     the module's allowedTCPPorts.
#   - the token: the bootstrap token from the environment file
#     authenticates the client, and a wrong token is refused with
#     the daemon's own 401 message.
#
# Egress stays off and no workspace boots: the listener is the
# lane's subject, and the workspace paths stay with checks.host.
# No microvm runs, so the lane needs no nested KVM — every runner
# class can build it (the #1266 AMD refusal belongs to the host
# check alone, whose workspace microvm is what those draws cannot
# carry).
#
# The test network: the framework assigns 192.168.1.1 and
# 192.168.1.2 by sorted node name (verified live: client, server),
# so the daemon's listenAddress is the server node's own address,
# the one spelling its generated certificate covers and the
# client's url must match.
{
  pkgs,
  packages,
}:
let
  # #1289: the module the way a consumer's host imports it — the
  # flake's package set applied, so the daemon the VMs run is the
  # flake's pinned build, the default every consumer gets.
  module = import ../module.nix { inherit packages; };
in
pkgs.testers.runNixOSTest {
  name = "msks-host-tcp";

  meta = {
    maintainers = [ ];
    timeout = 1800;
  };

  nodes.server =
    { ... }:
    {
      imports = [ module ];

      services.msksd = {
        enable = true;
        # TCP alone, the remote-serving shape: the socket's
        # verdicts stay with checks.host, the default posture.
        socket.enable = false;
        tcp.enable = true;
        # The server node's own test-network address — the
        # spelling the generated certificate covers, which the
        # client's url repeats.
        listenAddress = "192.168.1.2";
        openFirewall = true;
        # The listener is the subject: egress and the workspace
        # boots stay with checks.host, and the unit here runs the
        # module's egress-off branch (no capabilities, no kernel
        # modules, the direct ExecStart).
        egress.enable = false;
        # The secrets file the fail-closed contract waits for:
        # written by the test at runtime, root-only, the way a
        # deployment provisions it out of band — never a store
        # path.
        environmentFile = "/etc/msks/env";
      };

      # The daemon alone: no operators (the socket is off), no
      # extra kernel modules (egress is off), no guest archive (no
      # workspace boots). The wheel's closure carries everything
      # the listener needs.
      virtualisation.memorySize = 2048;
    };

  nodes.client =
    { ... }:
    {
      imports = [ module ];

      # The client-only host: programs.msks with no daemon — the
      # system file the module generates (url, cafile, token_file),
      # with the secret material the test lands at runtime: the CA
      # copied from the daemon and the token the file points at.
      programs.msks = {
        enable = true;
        settings = {
          url = "https://192.168.1.2:8660";
          cafile = "/etc/msks/server-ca.pem";
          token_file = "/etc/msks/token";
        };
      };

      users.users.carol = {
        isNormalUser = true;
        description = "the client host's msks user";
      };

      # The HTTP-level probes beside the client CLI: the port
      # through the firewall and the handshake refusal.
      environment.systemPackages = [ pkgs.curl ];

      virtualisation.memorySize = 1024;
    };

  testScript = ''
    start_all()

    with subtest("the unit waits for its secrets file"):
        # Fail-closed: /etc/msks/env does not exist, the start job
        # refuses to load it, and Restart=always
        # (StartLimitIntervalSec=0) keeps retrying — the SubState
        # the unit sits in until the file arrives. This wait spans
        # the VM's boot (the first command after start_all), so its
        # budget covers the slower TCG draw too; the 60-second waits
        # below are post-boot latency, where a minute is the ceiling
        # worth failing inside.
        server.wait_until_succeeds(
            "systemctl show -p SubState msksd | grep -qw auto-restart",
            timeout=300,
        )

    # The operator's secrets file: the bootstrap token both the
    # daemon and the client's token file carry.
    server.succeed(
        "mkdir -p /etc/msks && umask 077 && "
        "printf 'MSKSD_BOOTSTRAP_TOKEN=%s\\n' "
        "module-host-tcp-test-token > /etc/msks/env"
    )
    server.wait_for_unit("msksd.service")

    with subtest("the daemon's CA is written"):
        # TLS material lands in the state dir on first serve,
        # world-readable for the copy to the client host.
        server.wait_for_file("/var/lib/msksd/msks-ca.pem", timeout=60)
        mode = server.succeed(
            "stat -c '%a' /var/lib/msksd/msks-ca.pem"
        ).strip()
        assert mode == "644", f"the CA is {mode!r}, not 644"

    # The client's pieces: the CA copied from the daemon (base64
    # through the driver, one line, no quoting; public material,
    # 0644) and the token file the system config points at — the
    # deployment's shape, group-readable and closed to the world.
    ca_b64 = server.succeed(
        "base64 -w0 /var/lib/msksd/msks-ca.pem"
    ).strip()
    client.succeed(
        "mkdir -p /etc/msks && "
        f"echo {ca_b64} | base64 -d > /etc/msks/server-ca.pem && "
        "chmod 0644 /etc/msks/server-ca.pem"
    )
    client.succeed(
        "printf '%s\\n' module-host-tcp-test-token"
        " > /etc/msks/token"
        " && chown root:users /etc/msks/token"
        " && chmod 0640 /etc/msks/token"
    )
    digest = server.succeed("sha256sum /var/lib/msksd/msks-ca.pem").split()[0]
    copied = client.succeed("sha256sum /etc/msks/server-ca.pem").split()[0]
    assert digest == copied, "the copied CA differs from the daemon's"

    with subtest("the port answers through the host firewall"):
        # openFirewall opened the listener's port to the test
        # network: the client's curl, with the daemon's CA and the
        # token, reads the API over TLS.
        code = client.wait_until_succeeds(
            "curl -sS -o /dev/null -w '%{http_code}' "
            "--cacert /etc/msks/server-ca.pem "
            "-H 'authorization: Bearer module-host-tcp-test-token' "
            "https://192.168.1.2:8660/api/v1/images",
            timeout=60,
        ).strip()
        assert code == "200", f"the API answered HTTP {code!r}"

    with subtest("a wrong token is refused"):
        code = client.succeed(
            "curl -sS -o /dev/null -w '%{http_code}' "
            "--cacert /etc/msks/server-ca.pem "
            "-H 'authorization: Bearer wrong-token' "
            "https://192.168.1.2:8660/api/v1/images"
        ).strip()
        assert code == "401", f"the refusal answered HTTP {code!r}"

    with subtest("a client that does not trust the CA is refused"):
        # The daemon's CA is its own: the system bundle does not
        # carry it, and the handshake fails before any HTTP answer
        # — curl exit 60, a TLS verification refusal, not a timeout.
        client.succeed(
            "curl -sS -o /dev/null --max-time 10 "
            "https://192.168.1.2:8660/api/v1/images"
            " > /dev/null 2>&1 || echo $? > /tmp/curl-code"
        )
        code = client.succeed("cat /tmp/curl-code").strip()
        assert code == "60", (
            f"curl exited {code!r}, expected 60 "
            "(the peer certificate does not verify)"
        )
        # The client's own TLS verification refuses the same peer:
        # the env var points the client at the system bundle, which
        # does not carry the daemon's CA — the refusal is the reach
        # message carrying the SSL failure, not any nonzero exit.
        client.fail(
            "su - carol -c 'MSKSC_CAFILE=/etc/ssl/certs/ca-certificates.crt "
            "msks image ls' > /tmp/tls-refusal.log 2>&1"
        )
        text = client.succeed("cat /tmp/tls-refusal.log")
        assert "CERTIFICATE_VERIFY_FAILED" in text, (
            f"the refusal printed {text!r}"
        )

    with subtest("the client host's msks reads the API with the token"):
        # carol holds nothing but the system file: the module's
        # generated config, the CA, and the token file. The JSON
        # form of the empty catalog is one deterministic document —
        # the table form prints nothing for a rowless table.
        out = client.succeed("su - carol -c 'msks image ls --json'")
        assert out.strip() == "[]", f"image ls printed {out!r}"

    with subtest("the client refuses an invalid token"):
        # The env var overrides token_file: the daemon's own 401
        # message is the refusal the client prints.
        client.fail(
            "su - carol -c 'MSKSC_TOKEN=not-the-token "
            "msks image ls' > /tmp/refusal.log 2>&1"
        )
        text = client.succeed("cat /tmp/refusal.log")
        assert "invalid or revoked token" in text, (
            f"the refusal printed {text!r}"
        )
  '';
}
