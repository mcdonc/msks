"""Settings for msksd, loaded from ``MSKSD_*`` environment variables.

Env naming follows the house rule: the category word ``MSKSD``
(daemon) concatenated onto the prefix with no underscore before it,
then a single underscore before the field (``MSKSD_STATE_DIR``,
``MSKSD_PORT``). All values are read live off
``app.state.settings`` — never materialized onto subsystems — so a
runtime settings swap (SIGHUP) propagates without per-module
``reconfigure()`` calls.

The parsers read through a mapping that defaults to the live
``os.environ``. :mod:`msks.config` layers a parsed YAML config file
under the environment — precedence **env > config file > built-in
defaults** (#46) — so both sources share one validation path: an
invalid value fails the same way wherever it came from, and the
error names the ``MSKSD_*`` variable either way.
"""

import ipaddress
import json
import math
import os
import shutil
import socket
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from ipaddress import IPv4Network
from pathlib import Path

from .spec.egress import EGRESS_MODES, MODE_ALLOW
from .spec.mounts import (
    HOST_MODE_IDENTITY,
    HOST_MODE_PREFIX,
    HOST_MODES,
    canonical_host_path,
)
from .spec.tokens import validate_token_plaintext

VALID_DRIVERS = ("local",)

#: The env the settings read: string variables, plus the config
#: file's list-valued keys as sequences.
Env = Mapping[str, "str | Sequence[object]"]


def live_env(env: Env | None) -> Env:
    """The env to read: an explicit mapping, or the live environment."""
    return os.environ if env is None else env


def _env(env: Env, name: str, default: str) -> str:
    """One string variable; a non-string value is a named error."""
    value = env.get(name)
    if value in (None, ""):
        return default
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string: {type(value).__name__}")
    return value


def _parse_int(env: Env, name: str, default: int) -> int:
    raw = _env(env, name, str(default))
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None


def _parse_positive_int(env: Env, name: str, default: int) -> int:
    value = _parse_int(env, name, default)
    if value <= 0:
        raise ValueError(f"{name} must be positive, got {value}")
    return value


def _env_float(env: Env, name: str, default: float) -> float:
    raw = _env(env, name, str(default))
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {raw!r}")
    return value


def move_wait_seconds(env) -> float:
    """The move-wait bound from MSKSD_MOVE_WAIT_TIMEOUT_S (#80):
    zero is a valid fail-fast deadline, a negative one is a
    configuration error."""
    seconds = _env_float(env, "MSKSD_MOVE_WAIT_TIMEOUT_S", 120.0)
    if seconds < 0:
        raise ValueError(
            f"MSKSD_MOVE_WAIT_TIMEOUT_S must be zero or positive, "
            f"got {seconds}"
        )
    return seconds


#: The distro archive locations the virtiofsd package installs its
#: binary at, off PATH (#643): Debian's and Ubuntu's packages put
#: it under /usr/libexec (older Debian suites under /usr/lib/qemu),
#: and neither release links it into PATH.
VIRTIOFSD_LOCATIONS = ("/usr/libexec/virtiofsd", "/usr/lib/qemu/virtiofsd")


def resolve_virtiofsd(
    name: str,
    which_fn: Callable[[str], str | None] = shutil.which,
    exists_fn: Callable[[str], bool] = lambda path: (
        Path(path).is_file() and os.access(path, os.X_OK)
    ),
) -> str:
    """The virtiofsd binary to exec (#643): a name with a slash is
    used exactly as named (the operator pointed at a path); a bare
    name resolves on PATH first, then the archive locations the
    package installs it at. A bare name nothing carries is
    returned as given, so the later exec error names what was
    configured instead of a silent swap."""
    if "/" in name:
        return name
    found = which_fn(name)
    if found is not None:
        return found
    for location in VIRTIOFSD_LOCATIONS:
        if exists_fn(location):
            return location
    return name


@dataclass
class VmmSettings:
    """Local VMM (cloud-hypervisor) driver settings."""

    driver: str = "local"
    cloud_hypervisor: str = "cloud-hypervisor"
    # Nested virtualization for every workspace the daemon boots
    # (#1140): cloud-hypervisor v54 stopped passing VMX/SVM through
    # to guests by default (#9045 upstream — the host kernel's
    # attack surface), so a workspace that runs VMs of its own needs
    # the daemon to ask for it. Off keeps the vm.create payload
    # byte-identical to the pre-setting form.
    nested: bool = False
    # The virtiofs daemon behind host mounts (#620, part #622):
    # the platform's own binary, exec'd once per attached share.
    virtiofsd: str = "virtiofsd"
    # The owner-exec helper behind cross-owner shares (#1087,
    # #1088): the setuid binary the daemon execs a share's
    # virtiofsd through as the workspace's owner, resolved by
    # resolve_virtiofsd_as. The shortcut lane (owner == the
    # daemon's own uid) never touches it, so a dev daemon
    # without one stays fully functional.
    virtiofsd_as: str = "virtiofsd-as"
    state_dir: Path = field(
        default_factory=lambda: Path("~/.local/state/msksd").expanduser()
    )
    socket_wait_timeout_s: float = 10.0
    request_timeout_s: float = 5.0
    shutdown_timeout_s: float = 90.0
    # Console bring-up wait (#481): the dial retries against the
    # virtio-console socket until this deadline — nested-virt
    # guests can take longer than bare metal to arm the device.
    console_wait_timeout_s: float = 15.0
    # Forward bring-up wait (#109): a freshly booted guest races
    # DHCP against its services, so a refused dial during this window
    # retries; past the deadline the refusal names the cause.
    forward_wait_timeout_s: float = 15.0
    # Mid-session stall window (#103): the guest pty echoes every
    # input byte, so input that draws zero guest bytes for this long
    # names a wedged stream, and the console websocket closes with
    # 4502 instead of hanging open and silent. An idle session never
    # trips it — the clock only runs after client input.
    console_stall_timeout_s: float = 60.0
    # How long a boot or volume move waits for the workspace's other
    # volume move to finish (#80): a stalled reader holds an export's
    # lock as long as its connection lives, and the waiter answers a
    # named 409 past this bound instead of hanging with it. Zero is a
    # valid fail-fast deadline.
    move_wait_timeout_s: float = 120.0
    # A host-side container-image tar imported into the catalog on first boot
    # and designated default (the dev daemon points this at its state
    # image's store path through its cmdline bridge).
    default_image: str = ""
    # Container-image tars imported into the catalog at every start,
    # warm when unchanged (#448): the dev daemon points this at the
    # archives its opt-in guest builds leave behind, so a rebuilt
    # guest is what a bare-name create boots. Seeded rows never
    # touch the default designation.
    seed_images: tuple[str, ...] = ()
    # Per-workspace persistent artifacts (#14): the tools that make
    # them, the host that owns them, and their default sizes.
    qemu_img: str = "qemu-img"
    mkfs_ext4: str = "mkfs.ext4"
    # The #184 resize pair: e2fsck quiets the home volume's journal
    # before resize2fs moves it (both directions). The deployment
    # ships both (#183's state-disk grow pins them in its root
    # image); a bare-host daemon points these at its own e2fsprogs.
    resize2fs: str = "resize2fs"
    e2fsck: str = "e2fsck"
    # The tool that builds the #41 seed disk: a small iso9660 image
    # labeled ``cidata`` carrying the workspace's user_data. mkisofs
    # is genisoimage (same tool): cdrtools and every distro's
    # alternatives system serve the name.
    mkisofs: str = "mkisofs"
    # The host that owns locally-created artifacts; every instance
    # knows its name (direct constructions skip from_env).
    host_name: str = field(default_factory=socket.gethostname)
    root_mib: int = 20480
    home_mib: int = 20480
    # The state-disk pressure thresholds (#184): past the warn
    # percentage used the watcher publishes a named warning, and at
    # or below the floor's free bytes workspace creates answer 507
    # — a named refusal where #180's EIO storm used to be the first
    # signal.
    storage_warn_pct: int = 90
    storage_floor_mib: int = 512
    # URL image imports (#258): the download's size ceiling (the
    # archive alone — the storage floor still counts its import
    # cost twice, like a path import) and its overall deadline.
    image_import_max_mib: int = 8192
    image_import_timeout_s: float = 600.0

    @classmethod
    def from_env(cls, env: Env | None = None) -> VmmSettings:
        return vmm_settings_from_env(cls, live_env(env))


@dataclass
class ServerSettings:
    """The API server's own settings (HTTPS + WSS on one listener,
    the unix listener beside it)."""

    # The empty string turns the TCP listener off (#799) — the
    # mirror of socket's empty string on the local listener. A
    # socket-only daemon serves peer-credential auth alone: no
    # TLS material resolves, no token surface answers. Startup-
    # bound like every listener setting.
    host: str = "127.0.0.1"
    port: int = 8660
    tls_cert: str | None = None
    tls_key: str | None = None
    # The local listener (#555): a unix socket same-host clients
    # reach with peer-credential auth and no token. None binds the
    # default path ($XDG_RUNTIME_DIR/msks/msksd.sock, TCP alone
    # when no runtime dir exists); the empty string disables the
    # listener and serves TCP alone; any other value is the
    # socket path. Startup-bound: a
    # SIGHUP reload naming a new path changes nothing until a
    # restart.
    socket: str | None = None
    # The group the bound local listener is handed to (#1080):
    # after the bind, the daemon chgrps the socket's runtime
    # directory and the socket file to this group (0750/0660),
    # so the group's members connect with no token — the #555
    # policy's group gate. None keeps the bind's own group (the
    # same-user deployment's shape). Startup-bound: a reload
    # naming a new group changes nothing until a restart.
    socket_group: str | None = None
    db_path: Path = field(
        default_factory=lambda: Path(
            "~/.local/state/msksd/msks.db"
        ).expanduser()
    )
    event_poll_s: float = 1.0
    bootstrap_token: str | None = None
    # Off by default to keep the daemon's own log quiet; websocket
    # tokens ride the handshake's Authorization header (#216), not
    # the URL, so the access log (request lines only) holds no
    # credentials either way.
    access_log: bool = False
    # HMAC key for consent audit tags (#69): opt-in integrity
    # protection — unset stores no tags, set tags every consent
    # row at write time (read live, so a reload applies to later
    # rows only).
    audit_hmac_key: str | None = None

    @classmethod
    def from_env(cls, env: Env | None = None) -> ServerSettings:
        return _server_settings_from_env(cls, live_env(env))


@dataclass
class NetSettings:
    """Guest egress networking (#52).

    Disabled by default: a daemon that never enabled egress presents
    no net machinery at all, and workspaces without ``egress`` keep
    the no-NIC posture on every backend. Enabled, the settings name
    the per-workspace /30 pool, the uplink the NAT masquerade hides
    behind, and the upstream the DNS forwarder relays to (unset
    reads the host's own /etc/resolv.conf).

    The privilege contract (#101): a daemon serving egress holds
    exactly two ambient capabilities — ``CAP_NET_ADMIN`` (taps and
    their addresses, the nftables tables, and through exec
    inheritance the VMM opening its tap) and
    ``CAP_NET_BIND_SERVICE`` (DHCP 67, DNS 53) — and verifies,
    never writes, ``net.ipv4.ip_forward``: the deployment host ships it
    as a boot-time sysctl, and a daemon that reads ``0`` refuses
    egress naming the sysctl key.
    """

    enabled: bool = False
    pool: IPv4Network = field(
        default_factory=lambda: IPv4Network("172.31.0.0/16")
    )
    uplink: str = "eth0"
    dns_upstream: str | None = None
    ip_tool: str = "ip"
    nft_tool: str = "nft"
    lease_s: int = 3600
    dns_timeout_s: float = 3.0
    # --- egress consent (#69) ----------------------------------------------
    # The mode workspaces get at create when the request names none
    # (the fleet default). ``allow`` keeps #52's posture: new flows
    # pass, off-list names are recorded.
    egress_mode: str = MODE_ALLOW
    # How long a held SYN waits for a decider before the hold
    # expires to a deny. The kernel's own SYN retransmit budget is
    # ~127 s, so the default answers inside it.
    consent_timeout_s: float = 120.0
    # The per-workspace pending-hold cap (the prompt-spam bound);
    # 0 disables it (unlimited holds).
    consent_rate_limit: int = 8
    # Retention for consent rows: days and a per-workspace row cap;
    # 0 disables either bound.
    consent_retention_days: int = 30
    consent_row_cap: int = 1000
    # The base per-VM NFQUEUE numbers derive from (base + pool
    # slice); a slice past the 16-bit queue range refuses by name
    # at attach.
    queue_base: int = 1024
    # The conntrack tool revocation uses to kill a revoked
    # destination's established flows.
    conntrack_tool: str = "conntrack"
    # The port every per-tap interceptor listener binds (#199): one
    # port, one address per workspace — the listeners differ by tap
    # address, so they share the number.
    interceptor_port: int = 8643
    # The port every per-tap probe service listener binds (#532):
    # the same one-port-many-addresses shape. The port is the
    # service's own, not the guest's — the guest dials 443 (the
    # redirect catches it, and the interceptor's dial is repointed
    # here), so the number needs no privilege and no host's 443
    # to be free.
    probe_port: int = 8644

    @classmethod
    def from_env(cls, env: Env | None = None) -> NetSettings:
        return _net_settings_from_env(cls, live_env(env))


@dataclass
class SecretStoreSettings:
    """The placeholder secret store (#198, #514): per-recipient
    ciphertext blobs in the daemon's database, plaintext only
    through the operator's unlock.

    The unlock window is the one setting: accepted plaintext
    lives in the daemon's cache for *unlock_timeout_s* past the
    unlock POST that supplied it. The timer resets on an unlock
    itself — an operator action carrying plaintext — and on
    nothing else: websocket traffic, keepalives, and scheduled
    tasks never extend it. Zero holds plaintext only while at
    least one operator websocket stays connected — the last
    disconnect drops it, and an unlock over HTTP alone holds
    nothing past the reply.
    """

    unlock_timeout_s: float = 86400.0

    @classmethod
    def from_env(cls, env: Env | None = None) -> SecretStoreSettings:
        return secret_store_settings_from_env(cls, live_env(env))


@dataclass
class LlmSettings:
    """The workspace LLM proxy (#259).

    The model list is the switch: a daemon with no ``MSKSD_LLM_MODELS``
    presents no LLM surface at all (nothing binds on a tap, the
    per-VM input chain admits nothing), and a daemon with one serves
    the OpenAI-shaped proxy on every workspace tap at *port*.
    Entries are ``provider/model:api_base:api_key`` strings —
    comma-separated in the environment, or the config file's list,
    whose entries may also be LiteLLM-native dicts (klangk's YAML
    shape: ``model_name``/``litellm_params``, kebab- or snake-case,
    the routing knobs the string grammar cannot spell). Secret-
    bearing values carry ``file:``/``cmd:``
    indirection (resolved at configure time), and a single entry
    whose model name is ``*`` is single-upstream passthrough mode.
    The settings are read live, so a SIGHUP swap re-routes requests
    wherever a listener already serves.
    """

    port: int = 8770
    models: tuple[str | dict, ...] = ()
    api_key: str | None = None

    @classmethod
    def from_env(cls, env: Env | None = None) -> LlmSettings:
        return llm_settings_from_env(cls, live_env(env))


@dataclass
class MountSettings:
    """The host-share gates' inputs (#667, #672): the host mode
    (``identity`` on a bare-Linux daemon — host paths are its
    own local paths; ``prefix`` on a VM-hosted daemon — the
    Lima/macOS host, where share roots mount under the reserved
    prefix) and the allowed roots the policy gate bounds
    host-path shares to, typed as host paths and translated by
    the same rule at gate time. Both read live, so a SIGHUP
    reload re-opens the surface without a restart: running VMs
    keep their attached devices, and the next start of each
    workspace runs the gates against the current set. Empty
    roots allow nothing — the host-share surface stays off until
    the operator lists one.

    The #620 named-share list (``mount_shares`` /
    ``MSKSD_MOUNT_SHARES``) is removed (#685): host paths are the
    one share surface, and a config still naming the key fails
    at load with the removal message.
    """

    host_mode: str = HOST_MODE_IDENTITY
    host_roots: tuple[str, ...] = ()

    @property
    def disk_grow_hint(self) -> str:
        """The low-disk messages' Mac lever (#721): the grow
        command a prefix-mode daemon answers its storage warning
        and floor refusal with — the host that mounted the
        reserved prefix is the Mac the setup tool runs on. A
        bare-Linux daemon (identity mode) answers the empty
        hint: its state disk grows by the host's own means, a
        bigger mount under the state dir."""
        if self.host_mode != HOST_MODE_PREFIX:
            return ""
        return (
            "; grow the VM's disk on the Mac instead "
            "(msks-setup-macos-host --disk <larger-GiB> — the disk "
            "only grows, and the VM restarts)"
        )

    @classmethod
    def from_env(cls, env: Env | None = None) -> MountSettings:
        live = live_env(env)
        # The removed env spelling refuses like the config key
        # (#685): a profile or unit still exporting it would
        # otherwise turn the surface off in silence. The tuple is
        # the mounts-side sibling of REMOVED_SECRET_STORE_KEYS —
        # the pin test subtracts both.
        stale = [name for name in REMOVED_MOUNT_VARS if live.get(name)]
        if stale:
            raise ValueError(
                f"{' and '.join(stale)} was removed (#685); host paths "
                "are the one share surface — allow them with "
                "MSKSD_MOUNT_HOST_ROOTS and mount them with 'msks "
                "create --share' / 'msks mount HOST:GUEST[:MODE]'"
            )
        return MountSettings(
            host_mode=host_mode_from(live),
            host_roots=host_roots_from(live),
        )


@dataclass
class Settings:
    """The live-swappable settings root msksd subsystems read."""

    vmm: VmmSettings = field(default_factory=VmmSettings)
    server: ServerSettings = field(default_factory=ServerSettings)
    net: NetSettings = field(default_factory=NetSettings)
    secret_store: SecretStoreSettings = field(
        default_factory=SecretStoreSettings
    )
    llm: LlmSettings = field(default_factory=LlmSettings)
    mounts: MountSettings = field(default_factory=MountSettings)

    @classmethod
    def from_env(cls, env: Env | None = None) -> Settings:
        settings = cls(
            vmm=VmmSettings.from_env(env),
            server=ServerSettings.from_env(env),
            net=NetSettings.from_env(env),
            secret_store=SecretStoreSettings.from_env(env),
            llm=LlmSettings.from_env(env),
            mounts=MountSettings.from_env(env),
        )
        check_tap_port_collision(settings)
        return settings


def check_tap_port_collision(settings: Settings) -> None:
    """Refuse a daemon whose per-tap services would bind the same
    port (#259 review, #532): the LLM proxy binds first at attach,
    the probe and the interceptor after it — a shared number would
    fail one of the later binds with an error naming neither
    setting, so the comparisons at load name them all."""
    net = settings.net
    if settings.llm.models and settings.llm.port in (
        net.interceptor_port,
        net.probe_port,
    ):
        raise ValueError(
            f"MSKSD_LLM_PORT names the same port as a per-tap "
            f"listener ({settings.llm.port}); the proxy cannot "
            "share it"
        )
    if net.probe_port == net.interceptor_port:
        raise ValueError(
            "MSKSD_PROBE_PORT and MSKSD_INTERCEPTOR_PORT name the "
            f"same port ({net.probe_port}); the probe and the "
            "interceptor cannot share it"
        )


def storage_warn_pct(env: Env, name: str, default: int) -> int:
    """The state-disk warn line (#184): 1–99, a named error outside."""
    value = _parse_int(env, name, default)
    if not 1 <= value <= 99:
        raise ValueError(f"{name} must sit between 1 and 99, got {value}")
    return value


def vmm_settings_from_env(cls: type[VmmSettings], env: Env) -> VmmSettings:
    """Build VmmSettings from the environment (helper: keeps the
    class block itself at xenon rank A, like its siblings)."""
    driver = _env(env, "MSKSD_VMM_DRIVER", cls.driver)
    if driver not in VALID_DRIVERS:
        raise ValueError(
            f"MSKSD_VMM_DRIVER must be one of {VALID_DRIVERS}, got {driver!r}"
        )
    # Zero is the documented off switch for the stall close; a
    # negative window would close healthy sessions.
    stall_timeout_s = _env_float(
        env, "MSKSD_CONSOLE_STALL_TIMEOUT_S", cls.console_stall_timeout_s
    )
    if stall_timeout_s < 0:
        raise ValueError(
            "MSKSD_CONSOLE_STALL_TIMEOUT_S must be zero or positive, "
            f"got {stall_timeout_s}"
        )
    # The same shape as the stall window: zero is a valid
    # fail-fast deadline, a negative one is a configuration error.
    forward_wait_s = _env_float(
        env, "MSKSD_FORWARD_WAIT_TIMEOUT_S", cls.forward_wait_timeout_s
    )
    if forward_wait_s < 0:
        raise ValueError(
            "MSKSD_FORWARD_WAIT_TIMEOUT_S must be zero or positive, "
            f"got {forward_wait_s}"
        )
    return cls(
        driver=driver,
        cloud_hypervisor=_env(
            env, "MSKSD_CLOUD_HYPERVISOR", cls.cloud_hypervisor
        ),
        nested=flag_env(env, "MSKSD_NESTED", cls.nested),
        virtiofsd=resolve_virtiofsd(
            _env(env, "MSKSD_VIRTIOFSD", cls.virtiofsd)
        ),
        virtiofsd_as=_env(env, "MSKSD_VIRTIOFSD_AS", cls.virtiofsd_as),
        state_dir=Path(
            _env(env, "MSKSD_STATE_DIR", str(cls().state_dir))
        ).expanduser(),
        socket_wait_timeout_s=_env_float(
            env, "MSKSD_SOCKET_WAIT_TIMEOUT_S", 10.0
        ),
        request_timeout_s=_env_float(env, "MSKSD_REQUEST_TIMEOUT_S", 5.0),
        shutdown_timeout_s=_env_float(env, "MSKSD_SHUTDOWN_TIMEOUT_S", 90.0),
        console_wait_timeout_s=_env_float(
            env, "MSKSD_CONSOLE_WAIT_TIMEOUT_S", cls.console_wait_timeout_s
        ),
        forward_wait_timeout_s=forward_wait_s,
        console_stall_timeout_s=stall_timeout_s,
        move_wait_timeout_s=move_wait_seconds(env),
        default_image=_env(env, "MSKSD_DEFAULT_IMAGE", cls.default_image),
        seed_images=seed_images_from(env),
        qemu_img=_env(env, "MSKSD_QEMU_IMG", cls.qemu_img),
        mkfs_ext4=_env(env, "MSKSD_MKFS_EXT4", cls.mkfs_ext4),
        resize2fs=_env(env, "MSKSD_RESIZE2FS", cls.resize2fs),
        e2fsck=_env(env, "MSKSD_E2FSCK", cls.e2fsck),
        mkisofs=_env(env, "MSKSD_MKISOFS", cls.mkisofs),
        host_name=_env(env, "MSKSD_HOST_NAME", cls().host_name),
        root_mib=_parse_positive_int(env, "MSKSD_ROOT_MIB", cls.root_mib),
        home_mib=_parse_positive_int(env, "MSKSD_HOME_MIB", cls.home_mib),
        storage_warn_pct=storage_warn_pct(
            env, "MSKSD_STORAGE_WARN_PCT", cls.storage_warn_pct
        ),
        storage_floor_mib=_parse_positive_int(
            env, "MSKSD_STORAGE_FLOOR_MIB", cls.storage_floor_mib
        ),
        image_import_max_mib=image_import_max_mib(env),
        image_import_timeout_s=image_import_timeout_s(env),
    )


def image_import_max_mib(env: Env) -> int:
    """The URL-import ceiling (#258): a positive MiB count."""
    return _parse_positive_int(env, "MSKSD_IMAGE_IMPORT_MAX_MIB", 8192)


def seed_images_from(env) -> tuple[str, ...]:
    """The seed list (#448): the env's comma-separated archive
    paths, or the config file's list (the form a path containing
    a comma needs). Blank entries drop; a non-string entry is a
    named error, the same walk both sources take."""
    raw = env.get("MSKSD_SEED_IMAGES", "")
    entries = raw if isinstance(raw, list) else raw.split(",")
    paths = []
    for entry in entries:
        if not isinstance(entry, str):
            raise ValueError(
                "MSKSD_SEED_IMAGES entries must be strings, got "
                f"{type(entry).__name__}"
            )
        if entry.strip():
            paths.append(entry.strip())
    return tuple(paths)


def image_import_timeout_s(env: Env) -> float:
    """The URL-import deadline (#258): a positive second count."""
    value = _env_float(env, "MSKSD_IMAGE_IMPORT_TIMEOUT_S", 600.0)
    if value <= 0:
        raise ValueError(
            f"MSKSD_IMAGE_IMPORT_TIMEOUT_S must be positive, got {value}"
        )
    return value


def secret_store_settings_from_env(
    cls: type[SecretStoreSettings], env: Env
) -> SecretStoreSettings:
    """Build SecretStoreSettings from the environment (helper: keeps
    the class block itself at xenon rank A, like its siblings)."""
    refuse_removed_store_settings(env)
    unlock = _env_float(
        env, "MSKSD_SECRET_STORE_UNLOCK_TIMEOUT_S", cls.unlock_timeout_s
    )
    if unlock < 0:
        raise ValueError(
            "MSKSD_SECRET_STORE_UNLOCK_TIMEOUT_S must be zero or "
            f"positive, got {unlock}"
        )
    return cls(unlock_timeout_s=unlock)


#: Store settings the blob store removed: #423 retired the
#: provider family (the store became the agefile), and #514
#: retired the agefile family itself (the store became the
#: database's per-recipient blobs — no vault file, no identity, no
#: CLI child, no per-call timeout). A config that still names any
#: of them names behavior msksd no longer has; refused at load
#: with the removal named — not silently ignored — so a stale
#: half-written config fails before the first mint, not at it.
REMOVED_SECRET_STORE_KEYS = (
    "MSKSD_SECRET_STORE_PROVIDER",
    "MSKSD_SECRET_STORE_REGION",
    "MSKSD_SECRET_STORE_PROFILE",
    "MSKSD_SECRET_STORE_PREFIX",
    "MSKSD_SECRET_STORE_PROJECT",
    "MSKSD_SECRET_STORE_ROOT",
    "MSKSD_SECRET_STORE_AGE_IDENTITY",
    "MSKSD_SECRET_STORE_CLI",
    "MSKSD_SECRET_STORE_TIMEOUT_S",
)


#: The removed mounts-side settings (#685): the named-share
#: list. Refused at load beside the config key's removal message
#: — the store tuple's pattern, mounts-scoped.
REMOVED_MOUNT_VARS = ("MSKSD_MOUNT_SHARES",)


def refuse_removed_store_settings(env: Env) -> None:
    """Name every removed store setting still set."""
    stale = [name for name in REMOVED_SECRET_STORE_KEYS if env.get(name)]
    if stale:
        raise ValueError(
            f"{' and '.join(stale)} no longer exist: the secret store is "
            "the database's per-recipient blobs (docs/secrets.md) — "
            "remove the settings; the store needs none of them"
        )


def _parse_subnet(env: Env, name: str, default: str) -> IPv4Network:
    """The per-workspace /30 pool: an IPv4 network of at least a /30."""
    value = _env(env, name, default)
    try:
        pool = ipaddress.IPv4Network(value)
    except ValueError:
        raise ValueError(
            f"{name} must be an IPv4 network, got {value!r}"
        ) from None
    if pool.prefixlen > 30:
        raise ValueError(f"{name} must hold at least one /30, got {value!r}")
    return pool


def _net_settings_from_env(cls: type[NetSettings], env: Env) -> NetSettings:
    """Build NetSettings from the environment (helper: keeps the
    class block itself at xenon rank A)."""
    default = cls()
    lease = _parse_int(env, "MSKSD_EGRESS_LEASE_S", default.lease_s)
    timeout = _env_float(
        env, "MSKSD_EGRESS_DNS_TIMEOUT_S", default.dns_timeout_s
    )
    if lease <= 0:
        raise ValueError(f"MSKSD_EGRESS_LEASE_S must be positive, got {lease}")
    if timeout <= 0:
        raise ValueError(
            f"MSKSD_EGRESS_DNS_TIMEOUT_S must be positive, got {timeout}"
        )
    mode = egress_mode(env, "MSKSD_EGRESS_MODE", default.egress_mode)
    consent_timeout = _env_float(
        env, "MSKSD_EGRESS_CONSENT_TIMEOUT_S", default.consent_timeout_s
    )
    if consent_timeout <= 0:
        raise ValueError(
            "MSKSD_EGRESS_CONSENT_TIMEOUT_S must be positive, "
            f"got {consent_timeout}"
        )
    interceptor_port = parse_tap_port(
        env, "MSKSD_INTERCEPTOR_PORT", default.interceptor_port
    )
    probe_port = parse_tap_port(env, "MSKSD_PROBE_PORT", default.probe_port)
    return cls(
        enabled=_env(env, "MSKSD_EGRESS_ENABLED", str(default.enabled)).lower()
        == "true",
        pool=_parse_subnet(env, "MSKSD_EGRESS_SUBNET", str(default.pool)),
        uplink=_env(env, "MSKSD_EGRESS_UPLINK", default.uplink),
        dns_upstream=_env(env, "MSKSD_EGRESS_DNS_UPSTREAM", "") or None,
        ip_tool=_env(env, "MSKSD_IP_TOOL", default.ip_tool),
        nft_tool=_env(env, "MSKSD_NFT_TOOL", default.nft_tool),
        lease_s=lease,
        dns_timeout_s=timeout,
        egress_mode=mode,
        consent_timeout_s=consent_timeout,
        consent_rate_limit=_parse_int(
            env, "MSKSD_EGRESS_CONSENT_RATE_LIMIT", default.consent_rate_limit
        ),
        consent_retention_days=_parse_int(
            env,
            "MSKSD_EGRESS_CONSENT_RETENTION_DAYS",
            default.consent_retention_days,
        ),
        consent_row_cap=_parse_int(
            env, "MSKSD_EGRESS_CONSENT_ROW_CAP", default.consent_row_cap
        ),
        queue_base=_parse_int(
            env, "MSKSD_EGRESS_QUEUE_BASE", default.queue_base
        ),
        conntrack_tool=_env(
            env, "MSKSD_CONNTRACK_TOOL", default.conntrack_tool
        ),
        interceptor_port=interceptor_port,
        probe_port=probe_port,
    )


def parse_tap_port(env: Env, name: str, default: int) -> int:
    """A per-tap listener port (#199, #532): a named error outside
    the port range."""
    value = _parse_int(env, name, default)
    if not 1 <= value <= 65535:
        raise ValueError(f"{name} must be a TCP port, got {value}")
    return value


def host_mode_from(env: Env) -> str:
    """The host-share mode (#672): ``MSKSD_MOUNT_HOST_MODE``,
    defaulting to ``identity`` (a bare-Linux daemon — every
    deployment that predates the macOS host). Any other value is
    a named error at load, the same fail-at-startup rule every
    config key carries."""
    mode = _env(env, "MSKSD_MOUNT_HOST_MODE", HOST_MODE_IDENTITY)
    if mode not in HOST_MODES:
        raise ValueError(
            "MSKSD_MOUNT_HOST_MODE must be one of "
            f"{list(HOST_MODES)}, got {mode!r}"
        )
    return mode


def host_roots_from(env: Env) -> tuple[str, ...]:
    """The allowed host-share roots (#672): the config file's
    list under one flat key, or the environment's JSON array
    string — the same walk the shares list takes. Each root is
    canonicalized at load (a relative or traversing root is a
    config bug named at startup, not a gate surprise later);
    existence is not required — a root may name a tree the
    operator mounts later. Empty or unset allows nothing: the
    host-share surface stays off until the operator lists one."""
    raw = env.get("MSKSD_MOUNT_HOST_ROOTS", "")
    if raw in ("", None):
        return ()
    entries = env_list_entries(raw, "MSKSD_MOUNT_HOST_ROOTS")
    if not all(isinstance(entry, str) for entry in entries):
        raise ValueError("MSKSD_MOUNT_HOST_ROOTS must be a list of host paths")
    return tuple(canonical_host_path(entry) for entry in entries)


def env_list_entries(raw: object, name: str) -> list:
    """The raw entries behind a list-valued environment key: the
    file layer's already-parsed list, or the environment's JSON
    array string; anything else is a named error."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except ValueError:
            raise ValueError(f"{name} must be a JSON array") from None
        if isinstance(decoded, list):
            return decoded
    raise ValueError(f"{name} must be a JSON array")


def egress_mode(env: Env, name: str, default: str) -> str:
    """One of the three egress modes (#69): a named error
    otherwise, so a typo fails at settings load, not at first
    boot."""
    value = _env(env, name, default)
    if value not in EGRESS_MODES:
        raise ValueError(
            f"{name} must be one of {list(EGRESS_MODES)}, got {value!r}"
        )
    return value


def llm_settings_from_env(cls: type[LlmSettings], env: Env) -> LlmSettings:
    """Build LlmSettings from the environment (helper: keeps the
    class block itself at xenon rank A, like its siblings)."""
    default = cls()
    port = _parse_int(env, "MSKSD_LLM_PORT", default.port)
    if not 1 <= port <= 65535:
        raise ValueError(f"MSKSD_LLM_PORT must be a port, got {port}")
    return cls(
        port=port,
        models=llm_models_from(env),
        api_key=optional_env(env, "MSKSD_LLM_API_KEY"),
    )


def llm_models_from(env) -> tuple[str | dict, ...]:
    """The model list: the env's comma-separated strings, or the
    config file's list (its entries already validated as strings
    or mappings — the same shapes mix freely)."""
    raw = env.get("MSKSD_LLM_MODELS", "")
    entries = raw if isinstance(raw, list) else raw.split(",")
    return tuple(
        entry
        for entry in (model_entry(item) for item in entries)
        if entry != ""
    )


def model_entry(entry) -> str | dict:
    """One entry, kept: a mapping validated in place, a stripped
    non-empty string, a blank string dropped; anything else is a
    named error (the env's string form and the file's list share
    this walk). The dict check is the load-time half of the file's
    fail-at-startup rule — a malformed entry names itself here,
    not as an unnamed exception at the first request (#259
    review)."""
    if isinstance(entry, dict):
        check_dict_entry(entry)
        return entry
    if isinstance(entry, str):
        return entry.strip()
    raise ValueError("MSKSD_LLM_MODELS entries must be strings or mappings")


def check_dict_entry(entry: dict) -> None:
    """The load-time shape check for one dict entry: keys must be
    strings (the normalizer's kebab→snake walk reads them),
    ``params``/``litellm_params`` a mapping when present (a null
    block is a named error, not a None crash at configure),
    ``model_name``/``model-name`` a string, and the params block's
    keys strings too."""
    check_entry_keys(entry)
    check_entry_name(entry)
    check_params_keys(entry)


def check_entry_keys(entry: dict) -> None:
    """The top-level walk: string keys, mapping-valued params."""
    for key, value in entry.items():
        if not isinstance(key, str):
            raise ValueError(
                f"MSKSD_LLM_MODELS entry keys must be strings, got {key!r}"
            )
        if key.replace("-", "_") in ("params", "litellm_params") and not (
            isinstance(value, dict)
        ):
            raise ValueError(
                "MSKSD_LLM_MODELS litellm_params must be a mapping, "
                f"got {type(value).__name__}"
            )


def check_entry_name(entry: dict) -> None:
    """The logical name is the entry's address — a string, either
    spelling."""
    name = entry.get("model_name", entry.get("model-name"))
    if not isinstance(name, str):
        raise ValueError(
            f"MSKSD_LLM_MODELS entries need a string model_name, got {name!r}"
        )


def check_params_keys(entry: dict) -> None:
    """The params block's keys are read by the same kebab→snake
    walk — strings only."""
    params = entry.get("litellm_params", entry.get("params", {}))
    for key in params:
        if not isinstance(key, str):
            raise ValueError(
                "MSKSD_LLM_MODELS litellm_params keys must be strings, "
                f"got {key!r}"
            )


def _server_settings_from_env(
    cls: type[ServerSettings], env: Env
) -> ServerSettings:
    """Build ServerSettings from the environment (helper: keeps the
    class block itself at xenon rank A)."""
    state = Path(
        _env(env, "MSKSD_STATE_DIR", str(cls().db_path.parent))
    ).expanduser()
    poll = _env_float(env, "MSKSD_EVENT_POLL_S", cls.event_poll_s)
    if poll <= 0:
        raise ValueError(f"MSKSD_EVENT_POLL_S must be positive, got {poll}")
    bootstrap = checked_bootstrap(env)
    # The socket setting keeps its empty string: "" disables the
    # local listener (#555), and optional_env would collapse it
    # into the default-path bind. host's empty string travels the
    # same way: MSKSD_HOST="" turns the TCP listener off (#799).
    socket_setting = raw_env(env, "MSKSD_SOCKET")
    host_value = raw_env(env, "MSKSD_HOST")
    host_setting = cls.host if host_value is None else host_value
    return cls(
        host=host_setting,
        port=_parse_int(env, "MSKSD_PORT", cls.port),
        tls_cert=optional_env(env, "MSKSD_TLS_CERT"),
        tls_key=optional_env(env, "MSKSD_TLS_KEY"),
        socket=socket_setting,
        socket_group=optional_env(env, "MSKSD_SOCKET_GROUP"),
        db_path=state / "msks.db",
        event_poll_s=poll,
        bootstrap_token=bootstrap,
        access_log=flag_env(env, "MSKSD_ACCESS_LOG", cls.access_log),
        audit_hmac_key=optional_env(env, "MSKSD_AUDIT_HMAC_KEY"),
    )


def checked_bootstrap(env: Env) -> str | None:
    """The bootstrap token from the environment, grammar-checked
    (#116): the token rides the websocket handshake's
    Authorization header, so a plaintext the HTTP token grammar
    rejects would seed a credential that fails every websocket
    authentication. Refused here, the failure is one startup line
    naming the variable."""
    bootstrap = optional_env(env, "MSKSD_BOOTSTRAP_TOKEN")
    if bootstrap is None:
        return None
    try:
        validate_token_plaintext(bootstrap)
    except ValueError as exc:
        raise ValueError(f"MSKSD_BOOTSTRAP_TOKEN: {exc}") from None
    return bootstrap


def optional_env(env: Env, name: str) -> str | None:
    """An environment value that is None when unset or empty."""
    return _env(env, name, "") or None


def raw_env(env: Env, name: str) -> str | None:
    """One string variable keeping its empty string (the disable
    spelling #555/#799): None when unset, a non-string value a
    named error."""
    value = env.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string: {type(value).__name__}")
    return value


def flag_env(env: Env, name: str, default: bool) -> bool:
    """A boolean flag spelled ``true``/anything-else."""
    return _env(env, name, str(default)).lower() == "true"
