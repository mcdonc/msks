"""The minted workspace identity (#111): mint, seed script, compose."""

import base64
import os
import shutil
import subprocess

import pytest
from cryptography.hazmat.primitives import serialization
from msks.identity import (
    KEYS_PER_BOOT_DIR,
    KEYS_PER_BOOT_INSTALLER,
    MIME_BOUNDARY,
    compose_user_data,
    home_mount_wait_block,
    keyless_seed_script,
    operator_content_type,
    per_boot_keys_script,
    seed_script,
    trailing_newline,
    unique_boundary,
)
from testkeys import KEY_TYPES, mint

PUBLIC = "ecdsa-sha2-nistp256 AAAAE2VjZHNh user@host"

#: The wait's fake clock pace (#1345): each ``sleep 1`` call
#: advances the sandbox's /proc/uptime by ten fake seconds, so
#: the 1200s cap arrives in 120 polls and the 60s grace in six.
#: The wait's logic reads the clock, never the poll count, and
#: the 30s retry window still spans three polls — the
#: one-start-per-window shape stays distinguishable from a
#: start per poll.
UPTIME_TICK_S = 10


def minted_public(private_pem: str) -> str:
    """The public line a private half derives to, for round-trip
    checks that the two halves mint() returns are one keypair."""
    key = serialization.load_ssh_private_key(
        private_pem.encode(), password=b""
    )
    return (
        key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        .decode()
    )


def test_mint_each_supported_type() -> None:
    """Every KEY_TYPES entry mints to its own OpenSSH name."""
    for key_type, ssh_name in KEY_TYPES.items():
        private_pem, public = mint(key_type)
        assert public.startswith(f"{ssh_name} ")
        assert minted_public(private_pem).split()[:2] == public.split()[:2]


def test_mint_rejects_unknown_type() -> None:
    try:
        mint("bogus")
    except ValueError as exc:
        assert "unknown ssh key type" in str(exc)
    else:
        raise AssertionError("mint accepted an unknown type")


def test_seed_script_plants_both_users_and_the_trust_store() -> None:
    """The script targets root and the msks user with the
    mkdir/chmod/append shape, and a key already present is not
    duplicated."""
    script = seed_script(PUBLIC)
    assert script.startswith("#!/bin/sh\n")
    assert f"key='{PUBLIC}'" in script
    assert script.count("grep -qxF") == 5
    assert "/root/.ssh/authorized_keys" in script
    assert "/home/msks/.ssh/authorized_keys" in script
    assert "chown msks:msks" in script
    # The home comes from the seed too (#171): created owned by the
    # user, populated from skel once (the guard), .ssh private.
    assert "install -d -m 0755 -o msks -g msks /home/msks" in script
    assert "cp -a /etc/skel/. /home/msks/" in script
    assert "chown -R msks:msks /home/msks" in script
    assert "install -d -m 0700 -o msks -g msks /home/msks/.ssh" in script
    # Idempotent shape: the append only runs when grep misses. The
    # #1441 per-boot planter plants its own three (root, msks, and
    # the login user's guarded half) beside the per-instance
    # script's two.
    assert script.count("|| printf") == 5
    assert script.count(">> /root/.ssh/authorized_keys") == 2
    assert script.count(">> /home/msks/.ssh/authorized_keys") == 2
    # The console challenge's trust store (#123): the workspace id
    # principal, the key's own two fields (the authorized_keys
    # comment is not signers syntax), root-owned and private.
    # No login user named: the shipped accounts are the whole
    # provisioning, and no useradd runs (#248).
    assert "useradd" not in script


def test_seed_script_provisions_a_named_login_user() -> None:
    """A login user the image does not ship (#248) is created at
    first boot: the account (only when missing), the #171 home
    shape, its authorized_keys, and the #169 passwordless-sudo
    grant — the same posture the msks account carries."""
    script = seed_script(PUBLIC, "alice")
    assert "luser='alice'" in script
    # The account is made only when passwd names it — a
    # re-provision or an operator-premade account keeps its uid.
    # passwd is parsed directly (no getent): cloud-init's job PATH
    # carries no NSS tool on every image.
    assert 'luid=$(grep "^$luser:" /etc/passwd | cut -d: -f3)' in script
    assert 'if [ -z "$luid" ]; then' in script
    # The shell comes from the image's workspace user (Debian's
    # /bin/bash, NixOS's store bash), not a hardcoded path.
    assert 'wshell=$(grep "^msks:" /etc/passwd | cut -d: -f7)' in script
    assert '[ -n "$wshell" ] || wshell=/bin/bash' in script
    assert 'useradd -m -s "$wshell" -G wheel "$luser" 2>/dev/null' in script
    assert 'useradd -m -s "$wshell" "$luser"' in script
    # The sudo grant rides the image's workspace group: the seed
    # joins the account to it (at creation, or usermod for an
    # operator-premade one) and writes no sudo configuration — a
    # rebuilt guest keeps exactly what its config declares.
    assert "sudoers" not in script
    assert 'usermod -aG wheel "$luser" 2>/dev/null' in script
    # The home and key, in the same shape the msks user gets;
    # ownership rides the chown colon form, which works whatever
    # the account's primary group is named.
    assert 'install -d -m 0755 "/home/$luser"' in script
    assert 'cp -a /etc/skel/. "/home/$luser/" || true' in script
    assert 'install -d -m 0700 "/home/$luser/.ssh"' in script
    # The per-boot planter (#1441) plants the same path behind its
    # own account guard, so the append count is two.
    assert script.count('>> "/home/$luser/.ssh/authorized_keys"') == 2
    assert 'chown -R "$luser:" "/home/$luser"' in script
    assert 'chmod 0600 "/home/$luser/.ssh/authorized_keys"' in script
    # The root and msks lines ride along unchanged.
    assert script.count("grep -qxF") == 6


def test_seed_script_skips_a_system_account_name() -> None:
    """A name that lands on a system account the image ships
    (Debian's base-passwd carries charset-valid names like
    ``sync``) seeds nothing: a system account is not a login, and
    adding one to the workspace group would be a privilege write
    with no login behind it — the block says so on stderr, the
    provisioning sits behind a guard, and the rest of the script
    still runs."""
    script = seed_script(PUBLIC, "sync")
    assert 'elif [ "$luid" -lt 1000 ] && [ "$luid" -ne 0 ]; then' in script
    assert "names a system account" in script
    assert "seed_user=no" in script
    assert 'if [ "$seed_user" = yes ]; then' in script
    guarded = script.split('if [ "$seed_user" = yes ]; then')[1]
    assert "usermod -aG wheel" in guarded
    # The root keys stay outside the guard — a skipped login user
    # never costs the workspace its identity.
    assert script.index(
        "chmod 0600 /root/.ssh/authorized_keys"
    ) < script.index('if [ "$seed_user" = yes ]; then')


def sandboxed(script: str, sandbox) -> str:
    """The seed with every filesystem path pointed into
    ``sandbox`` — the logic (the guard above all) runs unchanged."""
    return (
        script.replace("/home/", f"{sandbox}/home/")
        .replace("/root", f"{sandbox}/root")
        .replace("/etc/passwd", f"{sandbox}/passwd")
        .replace("/etc/msks", f"{sandbox}/msks")
        # #623: the mounts block's per-boot installer copies into
        # systemd's runtime unit dir — pointed into the sandbox
        # before any test passes real mounts to run_seed.
        .replace("/run/systemd/system", f"{sandbox}/run-system")
        .replace("/etc/skel", f"{sandbox}/skel")
        .replace("/etc/ssl/certs", f"{sandbox}/ssl-certs")
        .replace("/etc/profile.d", f"{sandbox}/profile.d")
        .replace("/etc/profile.local", f"{sandbox}/profile.local")
        .replace(
            "/usr/local/share/ca-certificates",
            f"{sandbox}/usr-local-ca",
        )
        # #1441: the per-boot key planter parks under cloud-init's
        # per-boot scripts directory — pointed into the sandbox
        # before any test runs the seed for real.
        .replace("/var/lib/cloud/scripts/per-boot", f"{sandbox}/per-boot")
        # #662: the home-volume wait reads the guest's mount table
        # and scans its virtio disks — pointed into the sandbox so
        # a scenario decides what is mounted and whether a
        # writable volume disk exists (the grep's ' /home ' pattern
        # rides unrewritten — it matches the table's mount-point
        # column, and the sandbox's table names the real path).
        .replace("/proc/mounts", f"{sandbox}/mounts")
        .replace("/proc/uptime", f"{sandbox}/uptime")
        .replace("/dev/vd[b-z]", f"{sandbox}/dev-vd/vd[b-z]")
        .replace("/sys/block/", f"{sandbox}/sys-block/")
    )


def run_seed(
    sandbox,
    guest_passwd_line: str,
    useradd_fails: bool = False,
    ca_pem: str | None = None,
    home_mounted: bool = True,
    home_device: bool = True,
    home_mount_arrives: bool = False,
    home_start_mounts: bool = False,
):
    """Execute the sandboxed seed under stubbed guest tools.

    ``getent`` answers the passwd line the scenario wants, and
    only for the name the script queries (empty for a name the
    guest does not know); ``useradd`` and ``chown`` log instead of
    touching the host's accounts — the caller can make ``useradd``
    fail to exercise the seed's tolerance; ``install`` mkdirs its
    last non-flag argument, ignoring the ownership flags only root
    could apply. Everything else — the shell, cut, grep, printf,
    cp, touch, chmod — runs for real against the sandbox.

    The #662 home-volume wait has its own scenario knobs, all
    against the sandbox's mount table and virtio disks (sandboxed()
    points /proc/mounts and the disk scan there) with the
    sandbox's /proc/uptime as the wait's clock:
    ``home_mounted`` is the already-mounted guest (the wait's
    one-grep fast path); ``home_device`` is the writable volume
    disk — absent, the volumeless shape (the demo-VM boot without
    a volume); ``home_mount_arrives`` starts the table bare and
    has the ``sleep`` stub mount /home off its second call — the
    seed waits, then seeds; and ``home_start_mounts`` makes the
    ``systemctl`` stub itself mount off ``start home.mount`` —
    the #686 dependency-failed shape, where the retry is the
    thing that mounts. ``sleep`` is stubbed to a logger that
    ticks the fake uptime ten seconds per call (#1345): the
    capped shape runs its whole wait in 120 polls, the grace in
    six, and the wait's clock arithmetic is what the tests
    assert.
    """
    stubs = sandbox / "bin"
    stubs.mkdir(exist_ok=True)
    log = sandbox / "stub.log"
    # The guest's /etc/passwd: the scenario's account line when it
    # has one (the seed reads the file directly — no getent in the
    # sandbox either, by design), plus the image's own accounts so
    # the workspace-user shell resolution has something to find.
    passwd = sandbox / "passwd"
    passwd.write_text(
        "root:x:0:0:root:/root:/bin/sh\n"
        "msks:x:1000:1000:msks:/home/msks:/bin/bash\n"
        + (f"{guest_passwd_line}\n" if guest_passwd_line else "")
    )
    # #662: the slow-host scenarios start the mount table bare —
    # no /home line, the fsck still running — and the volumeless
    # one removes the writable volume disk (the seed stays, the
    # only other virtio disk, and its RO flag is what tells the
    # scan no volume is attached).
    if not home_mounted:
        (sandbox / "mounts").write_text("/dev/vda / ext4 rw,relatime 0 0\n")
    if not home_device:
        (sandbox / "dev-vd" / "vdb").unlink()
    verdict = "exit 1" if useradd_fails else "exit 0"
    stubs.joinpath("useradd").write_text(
        f'#!/bin/sh\necho "useradd $*" >> "{log}"\n{verdict}\n'
    )
    stubs.joinpath("usermod").write_text(
        f'#!/bin/sh\necho "usermod $*" >> "{log}"\nexit 0\n'
    )
    stubs.joinpath("id").write_text(
        f'#!/bin/sh\necho "id $*" >> "{log}"\necho ""\nexit 0\n'
    )
    stubs.joinpath("chown").write_text(
        f'#!/bin/sh\necho "chown $*" >> "{log}"\n'
    )
    stubs.joinpath("install").write_text(
        "#!/bin/sh\n"
        f'echo "install $*" >> "{log}"\n'
        "for arg; do case $arg in -*) ;; *) dir=$arg ;; esac; done\n"
        'exec mkdir -p "$dir"\n'
    )
    stubs.joinpath("update-ca-certificates").write_text(
        f'#!/bin/sh\necho "update-ca-certificates $*" >> "{log}"\nexit 0\n'
    )
    # #620 part #623: the mounts block speaks to systemd through
    # systemctl — stubbed, it logs like the guest tools and never
    # reaches the runner's own manager (an unstubbed systemctl
    # rides the host's D-Bus and trips the desktop's polkit).
    # #686: `systemctl start home.mount` can be the thing that
    # mounts (the dependency-failed unit, retried) — the stub
    # appends the /home line to the mount table when the knob
    # says so, exactly what the real guest's start does.
    if home_start_mounts:
        stubs.joinpath("systemctl").write_text(
            "#!/bin/sh\n"
            f'echo "systemctl $*" >> "{log}"\n'
            'case "$*" in "start home.mount") '
            f'printf "/dev/vdb /home ext4 rw,relatime 0 0\n" '
            f'>> "{sandbox}/mounts";; esac\n'
            "exit 0\n"
        )
    else:
        stubs.joinpath("systemctl").write_text(
            f'#!/bin/sh\necho "systemctl $*" >> "{log}"\nexit 0\n'
        )
    # #662: the wait's clock is the sandbox's /proc/uptime — a
    # monotonic read (a shell builtin, so no stub), advanced ten
    # fake seconds by the sleep stub below (#1345), so the cap
    # and the grace run in test time, each poll costing one
    # fork.
    # The wait's poll cadence: a logger that ticks the uptime
    # file ten fake seconds per call — and mounts /home off its
    # second call when the scenario brings the volume in. #838:
    # the stub is builtin-only (read, parameter expansion,
    # echo),
    # one fork per call — its own shell. The cut fork an
    # earlier stub paid on every call was a third of the
    # capped shape's whole fork count, and a loaded shared
    # macOS runner forks slowly enough to carry the run past
    # run_seed's budget.
    if home_mount_arrives:
        stubs.joinpath("sleep").write_text(
            "#!/bin/sh\n"
            f'echo "sleep $*" >> "{log}"\n'
            f'read -r u _ < "{sandbox}/uptime"\n'
            "u=${u%%.*}\n"
            f'echo "$((u+{UPTIME_TICK_S})).00 8000.00" > "{sandbox}/uptime"\n'
            "c=0\n"
            f'[ -r "{sandbox}/sleep-n" ] '
            f'&& read -r c < "{sandbox}/sleep-n"\n'
            "c=$((c+1))\n"
            f'echo "$c" > "{sandbox}/sleep-n"\n'
            'if [ "$c" -ge 2 ]; then '
            f'printf "/dev/vdb /home ext4 rw,relatime 0 0\\n" '
            f'>> "{sandbox}/mounts"; fi\n'
            "exit 0\n"
        )
    else:
        stubs.joinpath("sleep").write_text(
            "#!/bin/sh\n"
            f'echo "sleep $*" >> "{log}"\n'
            f'read -r u _ < "{sandbox}/uptime"\n'
            "u=${u%%.*}\n"
            f'echo "$((u+{UPTIME_TICK_S})).00 8000.00" > "{sandbox}/uptime"\n'
            "exit 0\n"
        )
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    env = {
        "PATH": f"{stubs}:{os.environ['PATH']}",
    }
    # #838: this budget exists to catch a hung or looping seed
    # (a broken stub pays the real tools' wall clock), not to
    # bound a paced run: the capped shape's 120 polls fork ~400
    # host processes (the loop's grep, the volume scan's cats,
    # and the sleep stub's shell per poll), about a second on a
    # dev host and a few more on a loaded shared macOS runner —
    # 50s sits far above the paced worst case. It must also sit
    # under the per-test ceiling, or a hang surfaces
    # pytest-timeout's kill instead of this budget's
    # TimeoutExpired with the seed's stderr: the addopts default
    # is --timeout=60 and the macOS workflow lifts its runs to
    # 120 (#776's rule); no test here carries a timeout marker, so
    # the default ceilings bind and the budget fires first.
    return subprocess.run(
        [
            "sh",
            "-c",
            sandboxed(seed_script(PUBLIC, "alice", ca_pem=ca_pem), sandbox),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=50,
    )


def prepare_sandbox(tmp_path):
    """The sandbox tree the rewritten paths land in."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    for member in ("root", "msks", "skel"):
        (tmp_path / member).mkdir()
    (tmp_path / "skel" / ".profile").write_text("# skel\n")
    # #662: the guest's mount table, /home on its persistent volume
    # by default — the already-mounted guest every fast host boots
    # — and its virtio disks: the writable volume (vdb) beside the
    # read-only cidata seed (vdc), each carrying its /sys/block RO
    # flag. A slow-host scenario rewrites the table bare
    # (run_seed's home_mounted=False); a volumeless one removes the
    # writable disk (home_device=False).
    (tmp_path / "mounts").write_text(
        "/dev/vda / ext4 rw,relatime 0 0\n"
        "/dev/vdb /home ext4 rw,relatime 0 0\n"
    )
    # The wait's clock: a booted system's monotonic seconds (the
    # sleep stub ticks it ten fake seconds per poll when a
    # scenario runs the wait past its first grep).
    (tmp_path / "uptime").write_text("15000.00 8000.00\n")
    dev_vd = tmp_path / "dev-vd"
    dev_vd.mkdir()
    (dev_vd / "vdb").write_text("")
    (dev_vd / "vdc").write_text("")
    for name, ro in (("vdb", "0\n"), ("vdc", "1\n")):
        block = tmp_path / "sys-block" / name
        block.mkdir(parents=True)
        (block / "ro").write_text(ro)
    return tmp_path


def test_seed_script_executes_provisioning(tmp_path) -> None:
    """The guard's executable pin, missing-account shape: useradd
    runs with the workspace group and the image's own shell
    (getent knows no msks account here, so the POSIX fallback
    applies), the membership step stands down for the fresh
    account's own -G, and the key lands in the named user's
    authorized_keys at mode 0600 — the whole block exits clean
    under ``set -eu``."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_seed(sandbox, guest_passwd_line="")
    assert done.returncode == 0, done.stderr
    stub_log = sandbox.joinpath("stub.log").read_text()
    assert "useradd -m -s /bin/bash -G wheel alice" in stub_log
    # The membership check consults the account's groups; the stub
    # answers empty (it tracks no group state), so the join runs —
    # idempotent by construction in the real guest, where the -G
    # above already made it a no-op.
    assert "usermod -aG wheel alice" in stub_log
    keys = sandbox / "home" / "alice" / ".ssh" / "authorized_keys"
    assert keys.read_text().strip() == PUBLIC
    assert keys.stat().st_mode & 0o777 == 0o600


def test_seed_script_executes_the_skip_for_a_system_uid(tmp_path) -> None:
    """The guard's executable pin, system-account shape: a passwd
    entry under uid 1000 seeds nothing for the name the script
    targets (no home, no group join — the paths the seeded
    shape WOULD touch) while the rest of the script — root's keys,
    the msks home — still lands."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_seed(
        sandbox,
        guest_passwd_line="alice:x:15:15:sync:/home/alice:/usr/sbin/nologin",
    )
    assert done.returncode == 0, done.stderr
    assert "names a system account" in done.stderr
    log = sandbox.joinpath("stub.log").read_text()
    assert "useradd" not in log
    # The script targets alice in every scenario (run_seed renders
    # her name): the skip must keep HER seeded paths absent — the
    # seeded shape below writes exactly these.
    assert not (sandbox / "home" / "alice").exists()
    assert "usermod" not in log
    # The rest of the seed still ran.
    assert (sandbox / "root" / ".ssh" / "authorized_keys").read_text()
    assert (sandbox / "home" / "msks" / ".ssh" / "authorized_keys").exists()


def test_seed_script_tolerates_a_failed_useradd(tmp_path) -> None:
    """A useradd that fails stands the seeding down without
    aborting the script: an abort under ``set -eu`` would plant the
    keys but never finish the seeded accounts' provisioning."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_seed(sandbox, guest_passwd_line="", useradd_fails=True)
    assert done.returncode == 0, done.stderr
    assert "could not be created" in done.stderr
    assert not (sandbox / "home" / "alice").exists()
    assert "usermod" not in sandbox.joinpath("stub.log").read_text()


def test_seed_script_executes_the_keep_for_a_regular_uid(tmp_path) -> None:
    """The guard's executable pin, existing-regular-account shape:
    uid 1000 keeps its account (no useradd) and takes the
    provisioning — including the group join, which an
    operator-premade account needs because its creation never
    made it."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_seed(
        sandbox,
        guest_passwd_line="alice:x:1000:1000:Alice:/home/alice:/bin/bash",
    )
    assert done.returncode == 0, done.stderr
    log = sandbox.joinpath("stub.log").read_text()
    assert "useradd" not in log
    assert "usermod -aG wheel alice" in log
    assert (
        sandbox / "home" / "alice" / ".ssh" / "authorized_keys"
    ).read_text().strip() == PUBLIC


def test_seed_script_skips_provisioning_for_shipped_users() -> None:
    """The image already ships root and the msks account: naming
    either as the login user records it on the row and seeds
    nothing new — no useradd, no group join."""
    for shipped in ("root", "msks"):
        script = seed_script(PUBLIC, shipped)
        assert "useradd" not in script
        assert "usermod" not in script
        assert script == seed_script(PUBLIC)


def test_seed_script_waits_for_the_home_volume(tmp_path) -> None:
    """The #662 slow-host shape, executable: the mount table starts
    bare (the volume's first fsck still running) with the volume's
    writable disk present, the seed polls the mount table, the
    mount lands, and the seed then seeds on the volume — the wait
    holds only as long as the volume has a chance of mounting."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_seed(
        sandbox,
        guest_passwd_line="",
        home_mounted=False,
        home_mount_arrives=True,
    )
    assert done.returncode == 0, done.stderr
    log = sandbox.joinpath("stub.log").read_text()
    # The wait held at least one poll before the mount landed.
    assert log.count("sleep 1") >= 1
    # No give-up or cap message: the mount came.
    assert "root filesystem /home" not in done.stderr
    # The seeded paths land under the (rewritten) home — on the
    # volume, in the guest.
    assert (sandbox / "home" / "alice" / ".ssh" / "authorized_keys").exists()


def test_seed_script_gives_up_when_no_volume_disk_exists(tmp_path) -> None:
    """The #662 volumeless shape, executable: no writable virtio
    disk beyond the root (the demo-VM boot without a volume, the
    seed disk alone) — /home will not mount this boot, so the seed
    stands the wait down at the grace with a line on stderr and
    seeds under the root filesystem's /home, the pre-#662 posture
    that is correct whenever the volume is not coming."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_seed(
        sandbox,
        guest_passwd_line="",
        home_mounted=False,
        home_device=False,
    )
    assert done.returncode == 0, done.stderr
    assert "no writable volume disk" in done.stderr
    log = sandbox.joinpath("stub.log").read_text()
    # The grace is 60 fake seconds — not the 1200s cap: the
    # wait ends as soon as the volume has no path to mount.
    sleeps = log.count("sleep 1")
    assert 5 <= sleeps <= 7
    assert (sandbox / "home" / "alice" / ".ssh" / "authorized_keys").exists()


def test_seed_script_caps_the_home_wait_in_uptime_seconds(
    tmp_path,
) -> None:
    """The #662 stuck-boot shape, executable: the writable volume
    disk is there but the mount never lands (udev's label probe
    crawling past every bound, a fsck that never finishes). The
    cap counts monotonic uptime seconds, not polls — a slow host where
    each fork costs seconds must not stretch the cap into tens of
    minutes of blocked first boot. The seed proceeds at the cap
    and says so."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_seed(sandbox, guest_passwd_line="", home_mounted=False)
    assert done.returncode == 0, done.stderr
    assert "did not mount within 1200s" in done.stderr
    log = sandbox.joinpath("stub.log").read_text()
    # Exactly the cap in fake seconds: 120 polls at ten fake
    # seconds each (the stub's #1345 tick), then the boundary
    # check fires — a silently retuned cap changes this count,
    # so the message and the bound stay pinned together.
    assert log.count("sleep 1") == 120


def test_the_home_volume_wait_rides_every_seed() -> None:
    """The wait rides the keyless seed too: its homes sit on the
    same volume, and a slow host buries them the same way. The
    already-mounted guest is the fast path — one grep, no polls —
    so the ride costs nothing a host can notice. The wait also
    stays where it is — ahead of everything the seed writes under
    /home — and never speaks to systemd: an is-failed give-up was
    an earlier falsified cut (a dependency failure leaves the unit
    inactive, invisible to the state query), so its return is
    pinned out."""
    assert "/proc/mounts" in keyless_seed_script(0, None)
    assert "/proc/mounts" in seed_script(PUBLIC, "alice")
    keyed = seed_script(PUBLIC, "alice")
    assert keyed.index("/proc/mounts") < keyed.index(
        "install -d -m 0755 -o msks -g msks /home/msks"
    )
    # #686 grows the start-verb retry; the falsified state query
    # stays out (a dependency failure leaves the unit inactive,
    # invisible to it).
    wait = home_mount_wait_block()
    assert "systemctl start home.mount" in wait
    assert "systemctl is-" not in wait
    assert "systemctl status" not in wait
    assert "systemctl show" not in wait


def run_planter(sandbox, luser_uid: str | None):
    """Execute the parked #1441 planter under stubbed guest tools.

    This runs the planter the way cloud-init's per-boot stage
    would, against the sandbox's already-mounted /home (the
    wait's one-grep fast path). The ``id`` stub answers the
    login user's uid the scenario wants — None means the account
    is missing — while ``install`` and ``chown`` take the same
    log-and-mkdir shapes ``run_seed`` gives them."""
    stubs = sandbox / "bin"
    stubs.mkdir(exist_ok=True)
    log = sandbox / "stub.log"
    if luser_uid is None:
        stubs.joinpath("id").write_text("#!/bin/sh\nexit 1\n")
    else:
        stubs.joinpath("id").write_text(
            f'#!/bin/sh\n[ "$1" = "-u" ] || exit 1\necho {luser_uid}\n'
        )
    stubs.joinpath("chown").write_text(
        f'#!/bin/sh\necho "chown $*" >> "{log}"\n'
    )
    stubs.joinpath("install").write_text(
        "#!/bin/sh\n"
        f'echo "install $*" >> "{log}"\n'
        "for arg; do case $arg in -*) ;; *) dir=$arg ;; esac; done\n"
        'exec mkdir -p "$dir"\n'
    )
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    return subprocess.run(
        [
            "sh",
            "-c",
            sandboxed(per_boot_keys_script(PUBLIC, "alice"), sandbox),
        ],
        env={"PATH": f"{stubs}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=50,
    )


def test_the_per_boot_planter_rides_every_keyed_seed() -> None:
    """#1441's ride: every keyed seed parks the per-boot planter
    under cloud-init's per-boot directory, executable, and parks
    it first — a per-instance run that fails partway (a full home
    volume among them) still leaves the planter behind, so every
    later boot re-plants through it. The keyless seed parks
    nothing: there is no key to plant."""
    keyed = seed_script(PUBLIC, "alice")
    assert f"cat > '{KEYS_PER_BOOT_INSTALLER}' <<'MSEOF'" in keyed
    assert f"chmod 0755 '{KEYS_PER_BOOT_INSTALLER}'" in keyed
    assert keyed.index(KEYS_PER_BOOT_INSTALLER) < keyed.index(
        "install -d -m 0755 -o msks -g msks /home/msks"
    )
    # The name sorts ahead of the mounts half's installer, so an
    # account's keys land before the share mounts a boot tries to
    # use.
    assert KEYS_PER_BOOT_INSTALLER < (
        "/var/lib/cloud/scripts/per-boot/50-msks-mounts"
    )
    assert KEYS_PER_BOOT_DIR not in keyless_seed_script(0, None)
    # Precision on that last assert: a keyless seed with mounts
    # still parks the mounts half's installer under the same
    # directory — the keys planter is the half the keyless seed
    # carries none of.
    planter = per_boot_keys_script(PUBLIC, "alice")
    assert f"key='{PUBLIC}'" in planter
    assert "luser='alice'" in planter
    assert per_boot_keys_script(PUBLIC, None).count("luser=''") == 1
    # The login user's plant is guarded by the account's existence
    # and a regular uid; root and msks ride unguarded — the image
    # ships both.
    assert 'id -u "$luser"' in planter
    assert 'install -d -m 0700 "/home/$luser/.ssh"' in planter
    assert 'chown "$luser:" "/home/$luser/.ssh"' in planter
    # The per-boot half waits behind the same #662 mount wait: its
    # /home writes are exactly the writes the wait protects.
    assert "/proc/mounts" in planter


def test_the_executed_seed_parks_the_planter(tmp_path) -> None:
    """The seed's own run parks the planter file: the per-boot
    directory gains 40-msks-keys at mode 0755, carrying the key
    and the login user's name — the file every later boot runs."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_seed(sandbox, guest_passwd_line="")
    assert done.returncode == 0, done.stderr
    parked = sandbox / "per-boot" / "40-msks-keys"
    assert parked.is_file()
    assert parked.stat().st_mode & 0o777 == 0o755
    text = parked.read_text()
    assert f"key='{PUBLIC}'" in text
    assert "luser='alice'" in text


def test_the_per_boot_planter_replants_a_lost_line(tmp_path) -> None:
    """#1441's done-when, executable: the boot after the loss
    replants the login user's authorized_keys line — the issue's
    shape, a file present and empty — and the replant is
    idempotent: a second run leaves one line, not two. Root and
    the msks user replant on the same run."""
    sandbox = prepare_sandbox(tmp_path)
    keys = sandbox / "home" / "alice" / ".ssh" / "authorized_keys"
    keys.parent.mkdir(parents=True)
    keys.write_text("")
    done = run_planter(sandbox, luser_uid="1001")
    assert done.returncode == 0, done.stderr
    assert keys.read_text().strip() == PUBLIC
    # The ownership travels with the replant: a file a failed
    # earlier write left root-owned returns to the account.
    log = sandbox.joinpath("stub.log").read_text()
    assert "chown alice:" in log
    assert (sandbox / "root" / ".ssh" / "authorized_keys").read_text()
    assert (sandbox / "home" / "msks" / ".ssh" / "authorized_keys").read_text()
    # The second boot is a no-op on the guest's files: the grep
    # guard holds the append.
    done = run_planter(sandbox, luser_uid="1001")
    assert done.returncode == 0, done.stderr
    assert keys.read_text().count("\n") == 1


def test_the_per_boot_planter_skips_a_missing_account(tmp_path) -> None:
    """The account-missing shape: an account a failed ``useradd``
    never made (or a name the per-instance script refused to seed)
    stays unplanted, while root and msks still plant, and the
    script exits clean — the per-instance script owns the
    account's first plant."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_planter(sandbox, luser_uid=None)
    assert done.returncode == 0, done.stderr
    assert not (sandbox / "home" / "alice").exists()
    assert (sandbox / "root" / ".ssh" / "authorized_keys").read_text()
    assert (sandbox / "home" / "msks" / ".ssh" / "authorized_keys").read_text()


def test_the_per_boot_planter_skips_a_system_uid(tmp_path) -> None:
    """The same line the per-instance script drew: a name that
    lands on a system account seeds nothing — a system account is
    not a login, and planting its keys would be a privilege write
    with no login behind it."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_planter(sandbox, luser_uid="15")
    assert done.returncode == 0, done.stderr
    assert not (sandbox / "home" / "alice").exists()


def test_seed_retries_a_dependency_failed_home_mount(tmp_path) -> None:
    """The #686 shape, executable: the by-label device unit
    expired before udev's symlink, home.mount failed as a
    dependency at boot, and systemd never retries it — the volume
    disk is present, the mount is one ``systemctl start`` away,
    and the wait asks for it. The start mounts; the seed proceeds
    in seconds, seeding under the volume, never near the cap."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_seed(
        sandbox,
        guest_passwd_line="",
        home_mounted=False,
        home_start_mounts=True,
    )
    assert done.returncode == 0, done.stderr
    log = sandbox.joinpath("stub.log").read_text()
    assert log.count("systemctl start home.mount") == 1
    # Seconds, not the cap: the first paced retry window opened at
    # the seed's start, the start fired on its first poll.
    assert log.count("sleep 1") <= 2
    assert "root filesystem /home" not in done.stderr
    assert (sandbox / "home" / "alice" / ".ssh" / "authorized_keys").exists()


def test_seed_paces_the_home_mount_retry(tmp_path) -> None:
    """The retry's pace: a stuck boot (the start cannot succeed,
    the mount never lands) pays one start per 30s window — not
    one per poll — and still caps at 1200s."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_seed(sandbox, guest_passwd_line="", home_mounted=False)
    assert done.returncode == 0, done.stderr
    assert "did not mount within 1200s" in done.stderr
    log = sandbox.joinpath("stub.log").read_text()
    starts = log.count("systemctl start home.mount")
    # 1200 fake seconds in 120 ten-second polls, starts every 30
    # fake seconds: the first window at t=0, then 39 more — a
    # per-poll start would log 120.
    assert 39 <= starts <= 41, starts


def test_seed_never_retries_without_a_volume_disk(tmp_path) -> None:
    """The volumeless shape asks systemd for nothing: with no
    writable disk beyond the root, the start has no device to
    find, and the wait stands down at the grace instead."""
    sandbox = prepare_sandbox(tmp_path)
    done = run_seed(
        sandbox,
        guest_passwd_line="",
        home_mounted=False,
        home_device=False,
    )
    assert done.returncode == 0, done.stderr
    assert "no writable volume disk" in done.stderr
    log = sandbox.joinpath("stub.log").read_text()
    assert "systemctl start home.mount" not in log


def test_compose_without_key_is_verbatim() -> None:
    """No minted identity: the operator payload travels unchanged
    (the #41 contract)."""
    payload = "#!/bin/sh\necho hi\n"
    assert compose_user_data(payload, None) == payload


def test_compose_without_payload_is_the_script() -> None:
    """A minted key and no operator payload: the seed is the script
    alone, one plain document."""
    assert compose_user_data(None, PUBLIC) == seed_script(PUBLIC)


def test_compose_carries_the_login_user_into_the_script() -> None:
    """The login user rides the composed document the same way it
    rides the bare script (#248): the seed the guest runs is the
    one for THIS workspace's user."""
    assert compose_user_data(None, PUBLIC, "alice") == seed_script(
        PUBLIC, "alice"
    )


def test_compose_merges_script_and_script_payload() -> None:
    """Both halves present: MIME multipart, script first, the
    operator's shell payload second with its sniffed type."""
    payload = "#!/bin/sh\necho operator\n"
    composed = compose_user_data(payload, PUBLIC)
    assert composed is not None
    assert composed.startswith(
        f'Content-Type: multipart/mixed; boundary="{MIME_BOUNDARY}"'
    )
    assert 'Content-Type: text/x-shellscript; charset="utf-8"' in composed
    assert 'Content-Type: text/cloud-config; charset="utf-8"' not in composed
    assert seed_script(PUBLIC) in composed
    assert payload in composed
    assert composed.endswith(f"--{MIME_BOUNDARY}--\n")


def test_compose_merges_cloud_config_payload() -> None:
    """A #cloud-config operator payload rides as text/cloud-config."""
    payload = "#cloud-config\npackages: []\n"
    composed = compose_user_data(payload, PUBLIC)
    assert composed is not None
    assert 'Content-Type: text/cloud-config; charset="utf-8"' in composed


def test_compose_appends_missing_trailing_newline() -> None:
    """A payload without a final newline gets one: the closing
    boundary must start on its own line."""
    payload = "#!/bin/sh\necho operator"
    composed = compose_user_data(payload, PUBLIC)
    assert composed is not None
    assert f"\n--{MIME_BOUNDARY}--" in composed


def test_unique_boundary_falls_back_when_embedded() -> None:
    """A payload embedding the boundary string forces a random one;
    ordinary payloads keep the documented boundary."""
    hostile = f"echo {MIME_BOUNDARY}\n"
    assert MIME_BOUNDARY not in unique_boundary(hostile, seed_script(PUBLIC))
    assert MIME_BOUNDARY in unique_boundary("echo hi\n", seed_script(PUBLIC))


def test_operator_content_type_by_first_line() -> None:
    assert operator_content_type("#cloud-config\n") == "text/cloud-config"
    assert operator_content_type("#!/bin/sh\n") == "text/x-shellscript"
    # Anything without a recognized first line is a shell script —
    # the #41 forms are exactly these.
    assert operator_content_type("echo bare") == "text/x-shellscript"
    # Whole-line match: cloud-config-archive is its own cloud-init
    # handler, not a prefix of cloud-config.
    assert (
        operator_content_type("#cloud-config-archive\n")
        == "text/cloud-config-archive"
    )
    assert operator_content_type("#cloud-config-with-suffix\n") == (
        "text/x-shellscript"
    )


def test_trailing_newline() -> None:
    assert trailing_newline("x\n") == "x\n"
    assert trailing_newline("x") == "x\n"


def test_normalize_public_key_round_trips_every_minted_type() -> None:
    """A supplied line validates for each type the daemon itself
    mints (#121), and the comment is dropped — the daemon annotates
    provenance its own way."""
    from msks.identity import normalize_public_key

    for key_type in KEY_TYPES:
        _private, public = mint(key_type)
        algo, body = normalize_public_key(f"{public} operator@laptop")
        expected = public.split()
        assert (algo, body) == (expected[0], expected[1])
        # The minted line's own form (no comment) validates identically.
        assert normalize_public_key(public) == (algo, body)


def test_normalize_public_key_accepts_any_supplied_type() -> None:
    """A supplied line passes shape validation at any key type
    (#132): the types the daemon mints, a non-default RSA size,
    another ECDSA curve, and hardware/certificate labels — the
    guest's sshd stays the authority on what it authenticates."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from msks.identity import normalize_public_key

    lines = [mint(key_type)[1] for key_type in KEY_TYPES]
    lines.append(
        rsa.generate_private_key(public_exponent=65537, key_size=3072)
        .public_key()
        .public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        .decode()
    )
    lines.append(
        ec.generate_private_key(ec.SECP384R1())
        .public_key()
        .public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        .decode()
    )
    # A hardware-key label the daemon cannot mint: structurally the
    # same wire shape, synthesized (embedded name matches label).
    sk = "sk-ssh-ed25519@openssh.com"
    lines.append(
        f"{sk} "
        + base64.b64encode(
            len(sk).to_bytes(4, "big") + sk.encode() + b"rest"
        ).decode()
    )
    for line in lines:
        algo, body = normalize_public_key(f"{line} operator@laptop")
        assert (algo, body) == (line.split()[0], line.split()[1])


def test_normalize_public_key_rejects_a_shell_crafted_label() -> None:
    """A label carrying shell metacharacters cannot ride the
    annotation into the seed script's single-quoted assignment
    (#132): the blob may embed the crafted label consistently — the
    charset check is what refuses it, not the shape."""
    from msks.identity import normalize_public_key

    for label in (
        "x';poweroff;'",
        'x" && rm -rf / && "',
        "a;b",
        "x$HOME",
        "a%b",
        "SSH-RSA",
        "café",
    ):
        blob = base64.b64encode(
            len(label).to_bytes(4, "big") + label.encode() + b"rest"
        ).decode()
        with pytest.raises(ValueError, match="not a valid name"):
            normalize_public_key(f"{label} {blob}")


def test_normalize_public_key_rejects_malformed_lines() -> None:
    """Each way a public line can lie: no body, a body that is not
    base64, a truncated blob, and a label that disagrees with the
    body it carries — at any type, the label/body agreement is the
    one check that pins the line to its own material."""
    from msks.identity import normalize_public_key

    _private, ecdsa = mint("ecdsa")
    _private, ed25519 = mint("ed25519")
    # A blob whose embedded length runs past its own end: decodes
    # fine, claims more than it carries.
    oversized = base64.b64encode(b"\x00\x00\x00\x10AB").decode()
    dss = "ssh-dss"
    dss_mislabeled = base64.b64encode(
        len(dss).to_bytes(4, "big") + dss.encode() + b"rest"
    ).decode()
    bad_lines = [
        "lonely-label",
        "ecdsa-sha2-nistp256 !!not-base64!!",
        "ecdsa-sha2-nistp256 QUJD",
        f"ecdsa-sha2-nistp256 {oversized}",
        f"ecdsa-sha2-nistp256 {ed25519.split()[1]}",
        f"ssh-rsa {dss_mislabeled}",
    ]
    details = [
        "needs an algorithm",
        "not valid base64",
        "truncated",
        "truncated",
        "does not match its key body",
        "does not match its key body",
    ]
    for line, detail in zip(bad_lines, details, strict=True):
        with pytest.raises(ValueError, match=detail):
            normalize_public_key(line)


# --- the LLM credential block (#259) -----------------------------------------


def test_seed_script_appends_the_llm_block() -> None:
    """A key-minted workspace with a proxy port seeds both: the
    identity machinery and the proxy-environment block after it
    (#483: the exports name the proxy, the key is the placeholder).
    The MSKSWS pair carries the msks prefix (#266): the proxy is
    this daemon's own service, so the names say so. The seed
    carries no Anthropic-shaped pair: claude-code reads such a
    pair as bearer auth and skips its OAuth login, so the proxy
    route is a manual export instead."""
    script = seed_script(PUBLIC, llm_port=8770)
    assert "/etc/msks/llm.token" not in script
    assert "/etc/profile.d/msks-llm.sh" in script
    assert 'MSKSWS_BASE_URL="http://$gw:8770/v1"' in script
    assert 'MSKSWS_API_KEY="msks-local-proxy"' in script
    assert "export MSKSWS_BASE_URL MSKSWS_API_KEY" in script
    assert "ANTHROPIC" not in script
    assert "OPENAI" not in script
    # The agent toolchain is the image's, not the seed's (#266):
    # the seed carries per-workspace facts only.
    assert "/usr/local" not in script
    assert ".pi/" not in script
    # The heredoc plants unexpanded (quoted delimiter); the gateway
    # computes at login.
    assert "<<'MSEOF'" in script
    assert "MSEOF" in script.split("<<'MSEOF'", 1)[1]


def test_seed_script_carries_the_proxy_block_without_an_identity() -> None:
    """A pre-#111 row healing its seed with a port plants the
    proxy-environment block beside the home block every seed
    carries — under a shebang, so cloud-init runs it."""
    script = seed_script(None, llm_port=99)
    assert script.startswith("#!/bin/sh\n")
    assert 'MSKSWS_API_KEY="msks-local-proxy"' in script
    assert "authorized_keys" not in script
    assert ':99/v1"' in script
    # The keyless seed still makes the workspace home (#171): the
    # home volume mounts empty, so the skeleton copy is the msks
    # account's only scaffolding (#486 — the identity half is gone
    # but the home block stays).
    assert "install -d -m 0755 -o msks -g msks /home/msks" in script


def test_compose_with_only_a_port_builds_a_seed() -> None:
    """No key, no payload, a port: the seed is the script the home
    and proxy blocks make (the seed's presence condition includes
    the port)."""
    script = compose_user_data(None, None, llm_port=8770)
    assert script is not None
    assert 'MSKSWS_API_KEY="msks-local-proxy"' in script
    assert script.startswith("#!/bin/sh\n")
    # Neither a key nor a token: the operator's payload verbatim (the
    # #41 contract).
    assert compose_user_data(None, None) is None


# --- the interceptor CA block (#424, #200's create-time half) ----------------


CA_PEM = "-----BEGIN CERTIFICATE-----\nZmFrZQ==\n-----END CERTIFICATE-----\n"


def test_seed_script_installs_the_interceptor_ca() -> None:
    """With a CA present the script stages it, names it beside the
    system roots for the export-honoring clients, hooks NixOS's
    profile.local, and links Debian's system trust store (#424)."""
    script = seed_script(PUBLIC, ca_pem=CA_PEM)
    assert f"ca_cert='{CA_PEM}'" in script
    assert "> /etc/msks/interceptor-ca.crt" in script
    # The export bundle builds from whichever platform bundle name
    # the distro ships — never the CA alone.
    assert "/etc/ssl/certs/ca-bundle.crt" in script
    assert "/etc/ssl/certs/ca-certificates.crt" in script
    assert "/etc/msks/ca-bundle.crt" in script
    assert "export SSL_CERT_FILE=/etc/msks/ca-bundle.crt" in script
    assert "export GIT_SSL_CAINFO=/etc/msks/ca-bundle.crt" in script
    assert "export NODE_EXTRA_CA_CERTS=/etc/msks/interceptor-ca.crt" in script
    assert "/etc/profile.local" in script
    assert "update-ca-certificates" in script


def test_keyless_seed_without_a_port_is_home_and_ca() -> None:
    """A daemon serving no model list plants no proxy environment
    (#483): the port of zero names no listener, so the keyless
    seed carries the home block beside the CA block."""
    script = keyless_seed_script(0, CA_PEM)
    assert "MSKSWS_BASE_URL" not in script
    assert "interceptor-ca.crt" in script
    assert "install -d -m 0755 -o msks -g msks /home/msks" in script


def test_the_ca_block_tolerates_a_guest_without_the_tool() -> None:
    """A guest with no update-ca-certificates (NixOS manages its
    trust store) keeps booting: the CA is staged, the exports are
    written, and the miss lands on stderr (#424)."""
    script = seed_script(None, llm_port=1, ca_pem=CA_PEM)
    assert "command -v update-ca-certificates" in script
    assert "staged and exported" in script


def test_the_ca_block_executes_on_a_nixos_shaped_sandbox(
    tmp_path,
) -> None:
    """The NixOS guest's shape (#424): no /usr/local tree, no
    update-ca-certificates, a store bundle at /etc/ssl/certs — the
    seed still exits clean, stages the certificate, builds the
    export bundle beside the system roots, and hooks
    /etc/profile.local (which is what makes the exports — and the
    LLM block's — load in a NixOS login shell)."""
    sandbox = prepare_sandbox(tmp_path / "nx")
    ssl = sandbox / "ssl-certs"
    ssl.mkdir()
    (ssl / "ca-bundle.crt").write_text("SYSTEM-ROOTS\n")
    stubs = sandbox / "bin"
    stubs.mkdir(exist_ok=True)
    log = sandbox / "stub.log"
    (sandbox / "passwd").write_text(
        "root:x:0:0:root:/root:/bin/sh\n"
        "msks:x:1000:1000:msks:/home/msks:/bin/bash\n"
        "alice:x:1001:1001::/home/alice:/bin/bash\n"
    )
    for name, body in (
        ("useradd", f'echo "useradd $*" >> "{log}"\nexit 0\n'),
        ("usermod", f'echo "usermod $*" >> "{log}"\nexit 0\n'),
        ("id", f'echo "id $*" >> "{log}"\necho ""\nexit 0\n'),
        ("chown", f'echo "chown $*" >> "{log}"\n'),
        (
            "install",
            f'echo "install $*" >> "{log}"\n'
            "for arg; do case $arg in -*) ;; *) dir=$arg ;; esac; done\n"
            'exec mkdir -p "$dir"\n',
        ),
        # #620 part #623: the mounts block's systemctl, stubbed
        # with the rest (this sandbox rebuilds the whole PATH — an
        # unstubbed systemctl would reach the runner's manager).
        ("systemctl", f'echo "systemctl $*" >> "{log}"\nexit 0\n'),
        # #662: the wait's clock is /proc/uptime (sandboxed() points
        # it at the sandbox file prepare_sandbox writes) — a shell
        # builtin read, so no stub here — and with the mounts table
        # already carrying /home, the wait's first grep exits it
        # before any poll runs.
        ("sleep", f'echo "sleep $*" >> "{log}"\nexit 0\n'),
    ):
        stubs.joinpath(name).write_text("#!/bin/sh\n" + body)
        stubs.joinpath(name).chmod(0o755)
    # The guest's whole PATH, rebuilt: only the stubs and the few
    # real tools the seed uses — no host binary can leak in (a CI
    # runner's own update-ca-certificates would otherwise run
    # against the runner's /etc, not the sandbox).
    tools = sandbox / "tools"
    tools.mkdir()
    for name in (
        "sh",
        "cut",
        "grep",
        "cp",
        "cat",
        "mkdir",
        "touch",
        "chmod",
    ):
        found = shutil.which(name)
        assert found, f"the seed's toolset needs {name}"
        (tools / name).symlink_to(found)
    script = sandboxed(seed_script(PUBLIC, "alice", ca_pem=CA_PEM), sandbox)
    done = subprocess.run(
        ["sh", "-c", script],
        env={"PATH": f"{stubs}:{tools}"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    staged = sandbox / "msks" / "interceptor-ca.crt"
    assert staged.read_text().strip() == CA_PEM.strip()
    # The export bundle: the system roots first, the workspace's
    # CA appended behind them (printf adds the PEM its newline).
    bundle = (sandbox / "msks" / "ca-bundle.crt").read_text()
    assert bundle.startswith("SYSTEM-ROOTS\n")
    assert "ZmFrZQ==" in bundle
    exports = sandbox / "profile.d" / "msks-ca.sh"
    assert "SSL_CERT_FILE" in exports.read_text()
    assert "profile.d/*.sh" in (sandbox / "profile.local").read_text()
    # No update-ca-certificates on this guest: nothing staged under
    # /usr/local at all (the linker check gates the staging), and
    # the note says so.
    assert not (sandbox / "usr-local-ca").exists()
    assert "links no system trust store" in done.stderr


def test_the_ca_block_executes_the_debian_link(tmp_path) -> None:
    """The Debian guest's shape (#424): update-ca-certificates
    present — the seed stages, links the system trust store, and
    builds the export bundle from Debian's OWN bundle name (the
    ca-certificates.crt spelling — a ca-bundle.crt-only probe would
    leave SSL_CERT_FILE holding the interceptor CA alone, breaking
    login-shell TLS to every real service)."""
    sandbox = prepare_sandbox(tmp_path / "deb")
    ssl = sandbox / "ssl-certs"
    ssl.mkdir()
    (ssl / "ca-certificates.crt").write_text("DEBIAN-ROOTS\n")
    done = run_seed(sandbox, "", ca_pem=CA_PEM)
    assert done.returncode == 0, done.stderr
    stub_log = (sandbox / "stub.log").read_text()
    assert "update-ca-certificates" in stub_log
    staged = sandbox / "usr-local-ca" / "msks-interceptor.crt"
    assert staged.read_text().strip() == CA_PEM.strip()
    bundle = (sandbox / "msks" / "ca-bundle.crt").read_text()
    assert bundle.startswith("DEBIAN-ROOTS\n")
    assert "ZmFrZQ==" in bundle
    exports = (sandbox / "profile.d" / "msks-ca.sh").read_text()
    # The export is guarded: no bundle, no SSL_CERT_FILE (an unguarded
    # export of a missing or CA-only bundle breaks real TLS).
    assert "export SSL_CERT_FILE=" in exports
    assert "if [ -r " in exports


def test_compose_user_data_carries_the_ca() -> None:
    """The composed document includes the CA wherever a seed script
    exists — with a key, and keyless with a token alone."""
    with_key = compose_user_data(None, PUBLIC, ca_pem=CA_PEM)
    assert with_key is not None
    assert "ca_cert=" in with_key
    keyless = compose_user_data(None, None, llm_port=8770, ca_pem=CA_PEM)
    assert keyless is not None
    assert "ca_cert=" in keyless
    # Without key, token, or CA the operator payload travels alone.
    assert compose_user_data("payload", None) == "payload"


def test_compose_user_data_carries_the_mounts_block() -> None:
    """A mounts block makes the seed script (the verbatim-payload
    contract needs no key, no CA, no port, AND no block), and the
    script carries the block verbatim; with a payload the
    multipart carries the script half with the block inside it."""
    block = "#!/bin/sh\nthe-block\n"
    doc = compose_user_data(None, None, mounts_block=block)
    assert doc is not None
    assert doc.startswith("#!/bin/sh")
    assert "the-block" in doc
    with_payload = compose_user_data("payload", PUBLIC, mounts_block=block)
    assert with_payload is not None
    assert with_payload.startswith("Content-Type: multipart/mixed")
    assert "the-block" in with_payload
    assert compose_user_data("payload", None) == "payload"


def test_the_timezone_block_sets_the_clock() -> None:
    """The #633 block: timedatectl applies the zone live when
    systemd's timedated is up, and the plain symlink pins the
    persistent state either way — both tolerated, never able to
    abort the seed."""
    from msks.identity import timezone_block

    block = timezone_block("Europe/Berlin")
    assert "command -v timedatectl" in block
    assert "timedatectl set-timezone 'Europe/Berlin'" in block
    assert "ln -nsf /usr/share/zoneinfo/Europe/Berlin /etc/localtime" in block
    # Debian's companion file rides beside the link (timedated
    # refreshes it when present; the write covers the rest).
    assert r"printf '%s\n' 'Europe/Berlin' > /etc/timezone" in block
    # The second wall: a row edited by hand never reaches the
    # guest's shell.
    import pytest as _pytest

    with _pytest.raises(ValueError, match="not a timezone zone name"):
        timezone_block("'; rm -rf /")
    # The two walls stay one grammar: boot's capture and the
    # block's re-validation must not drift apart.
    from msks.identity import ZONE_RE
    from msks.server.api.boot import ZONE_NAME_RE

    assert ZONE_RE.pattern == ZONE_NAME_RE.pattern


def test_the_timezone_rides_beside_the_payload() -> None:
    """A captured timezone is one of the things that ride (#633):
    the verbatim contract holds only without one, a timezone alone
    is the script, and with a payload the two merge — the block
    present in every form, the keyed script and the keyless one
    alike."""
    zone = "Europe/Berlin"
    payload = "#!/bin/sh\necho operator\n"
    # No timezone: the #41 verbatim contract holds.
    assert compose_user_data(payload, None) == payload
    # A timezone and no key: the keyless script carries it.
    keyless = compose_user_data(None, None, timezone=zone)
    assert keyless == keyless_seed_script(0, None, "", zone)
    assert keyless is not None
    assert "timedatectl set-timezone 'Europe/Berlin'" in keyless
    # A timezone with a payload: multipart, block inside.
    composed = compose_user_data(payload, None, timezone=zone)
    assert composed is not None
    assert composed.startswith(
        f'Content-Type: multipart/mixed; boundary="{MIME_BOUNDARY}"'
    )
    assert "timedatectl set-timezone 'Europe/Berlin'" in composed
    # A keyed script carries it too.
    assert "timedatectl set-timezone 'Europe/Berlin'" in seed_script(
        PUBLIC, timezone=zone
    )
