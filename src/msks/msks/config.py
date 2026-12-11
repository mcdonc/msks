"""The msksd YAML configuration file (#46), modeled on klangkd's.

A YAML file is the primary substrate for a deployment's durable
settings; ``MSKSD_*`` environment variables override file values,
and the settings dataclass defaults are the floor — precedence
**env > config file > built-in defaults**.

Key mapping (klangkd's convention): a config key is its ``MSKSD_*``
variable with the prefix stripped and lowercased — ``MSKSD_PORT`` →
``port``, ``MSKSD_EGRESS_SUBNET`` → ``egress_subnet``. The mapping
is derived from :data:`SETTING_ENV_VARS` by that one rule, so the
file spelling and the variable spelling cannot drift apart, and
either is recoverable from the other without a lookup table. A
hyphen and an underscore spell the same key in the file (#332):
``egress-dns-upstream`` and ``egress_dns_upstream`` are one setting
spelled two ways, the same rule the ``MSKSD_LLM_MODELS`` entries'
keys already follow. The snake_case spelling is the canonical one —
the template, the docs, and the error messages write it.

Mechanics: the file is parsed into a flat ``MSKSD_*`` variable layer
and folded under the live environment as :class:`LayeredEnv`, which
the settings parsers read like any env mapping. Native YAML scalars
keep their meaning — ``port: 8660`` and ``access_log: true`` arrive
at the parsers as ``"8660"`` and ``"true"`` — so both sources share
one validation path and an invalid value fails identically wherever
it came from, with the error naming the ``MSKSD_*`` variable.

The file is located through three ``--config`` modes (klangkd's):

- bare ``msksd`` → ``$MSKSD_CONFIG_DIR/msksd.yaml`` when the variable
  is set, else :data:`DEFAULT_CONFIG_PATH` (``/etc/msks/msksd.yaml``,
  #1227). There is no per-user or XDG lookup. A missing file is the
  normal state of a host whose setup wrote none: the daemon runs on
  environment variables and defaults, and ``msksd`` never writes the
  file itself. The host setup tools write it
  (:func:`render_template`) so its location is discoverable.
- ``msksd --config /path/to/msksd.yaml`` → exactly that file; a
  missing file is a startup error. Explicit paths are never
  auto-generated.
- ``msksd --config=none`` → environment variables and built-in
  defaults only.

``MSKSD_CONFIG_DIR`` is deliberately not a config key: the file
cannot relocate the directory it lives in, so the directory must
be resolvable from the environment before the file is located
(klangkd's bootstrap rule).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

import yaml

from .configio import UniqueKeyLoader, write_exclusive
from .settings import Settings
from .spec.hosts import DEFAULT_CONFIG_PATH as DEFAULT_CONFIG_PATH

# The ``--config=none`` sentinel: env vars + built-in defaults only.
NO_CONFIG = "none"

# The filename inside the config directory.
CONFIG_FILENAME = "msksd.yaml"

# The path a bare msksd reads when MSKSD_CONFIG_DIR is unset
# (#1227): the one documented location, beside the client's
# /etc/msks/msks.yaml. The host setup tools write it; the daemon
# never does. The constant's one home is the spec leaf the
# setup tools share (#1457) — this module imports it from the
# module that defines it, so the daemon's read and the tools'
# write cannot drift.

# Every settings variable (#46), grouped by the settings class that
# reads it. The config-key form is derived by the one rule — strip
# ``MSKSD_``, lowercase — so each group here reads as the file's
# documentation order, not a separate naming scheme.
SETTING_ENV_VARS: tuple[str, ...] = (
    # VmmSettings — the local cloud-hypervisor driver.
    "MSKSD_VMM_DRIVER",
    "MSKSD_CLOUD_HYPERVISOR",
    "MSKSD_NESTED",
    "MSKSD_STATE_DIR",
    "MSKSD_SOCKET_WAIT_TIMEOUT_S",
    "MSKSD_REQUEST_TIMEOUT_S",
    "MSKSD_SHUTDOWN_TIMEOUT_S",
    "MSKSD_CONSOLE_WAIT_TIMEOUT_S",
    "MSKSD_FORWARD_WAIT_TIMEOUT_S",
    "MSKSD_CONSOLE_STALL_TIMEOUT_S",
    "MSKSD_MOVE_WAIT_TIMEOUT_S",
    "MSKSD_DEFAULT_IMAGE",
    "MSKSD_SEED_IMAGES",
    "MSKSD_QEMU_IMG",
    "MSKSD_MKFS_EXT4",
    "MSKSD_RESIZE2FS",
    "MSKSD_E2FSCK",
    "MSKSD_MKISOFS",
    "MSKSD_HOST_NAME",
    "MSKSD_ROOT_MIB",
    "MSKSD_HOME_MIB",
    "MSKSD_STORAGE_WARN_PCT",
    "MSKSD_STORAGE_FLOOR_MIB",
    "MSKSD_IMAGE_IMPORT_MAX_MIB",
    "MSKSD_IMAGE_IMPORT_TIMEOUT_S",
    # ServerSettings — the API listener.
    "MSKSD_HOST",
    "MSKSD_PORT",
    "MSKSD_SOCKET",
    "MSKSD_SOCKET_GROUP",
    "MSKSD_TLS_CERT",
    "MSKSD_TLS_KEY",
    "MSKSD_EVENT_POLL_S",
    "MSKSD_BOOTSTRAP_TOKEN",
    "MSKSD_ACCESS_LOG",
    "MSKSD_AUDIT_HMAC_KEY",
    # NetSettings — per-workspace egress networking.
    "MSKSD_EGRESS_ENABLED",
    "MSKSD_EGRESS_SUBNET",
    "MSKSD_EGRESS_UPLINK",
    "MSKSD_EGRESS_DNS_UPSTREAM",
    "MSKSD_IP_TOOL",
    "MSKSD_NFT_TOOL",
    "MSKSD_EGRESS_LEASE_S",
    "MSKSD_EGRESS_DNS_TIMEOUT_S",
    # Egress consent (#69).
    "MSKSD_EGRESS_MODE",
    "MSKSD_EGRESS_CONSENT_TIMEOUT_S",
    "MSKSD_EGRESS_CONSENT_RATE_LIMIT",
    "MSKSD_EGRESS_CONSENT_RETENTION_DAYS",
    "MSKSD_EGRESS_CONSENT_ROW_CAP",
    "MSKSD_EGRESS_QUEUE_BASE",
    "MSKSD_CONNTRACK_TOOL",
    # The egress interceptor's shared listener port (#199).
    "MSKSD_INTERCEPTOR_PORT",
    # The probe service's own per-tap listener port (#532).
    "MSKSD_PROBE_PORT",
    # SecretStoreSettings — the placeholder secret store (#198).
    "MSKSD_SECRET_STORE_UNLOCK_TIMEOUT_S",
    # LlmSettings — the workspace LLM proxy (#259).
    "MSKSD_LLM_PORT",
    "MSKSD_LLM_MODELS",
    "MSKSD_LLM_API_KEY",
    # VmmSettings — the virtiofs daemon behind host mounts
    # (#620, part #622); the owner-exec helper a cross-owner
    # share execs through (#1087, #1088).
    "MSKSD_VIRTIOFSD",
    "MSKSD_VIRTIOFSD_AS",
    # MountSettings — the host-share gates (#667, #672): the
    # mode and the allowed roots. The #620 named-share list
    # (MSKSD_MOUNT_SHARES) is removed (#685).
    "MSKSD_MOUNT_HOST_MODE",
    "MSKSD_MOUNT_HOST_ROOTS",
)

# The key↔variable mapping, derived by the one rule. ``state_dir``
# (``MSKSD_STATE_DIR``) feeds both consumers of the variable: the
# VMM driver's artifacts and the server's sqlite database path
# (``<state_dir>/msks.db`` — there is no separate ``db_path`` key,
# matching the environment variable).
CONFIG_ENV_VARS: dict[str, str] = {
    var.removeprefix("MSKSD_").lower(): var for var in SETTING_ENV_VARS
}


def default_config_path() -> str:
    """The path a bare ``msksd`` reads: ``$MSKSD_CONFIG_DIR/msksd.yaml``
    when the variable is set, else :data:`DEFAULT_CONFIG_PATH`.

    Resolved purely from the environment (#1227): ``HOME`` and
    ``XDG_CONFIG_HOME`` play no part, so a unit running under the
    ``msksd`` account and a hand-run daemon on the same host read the
    same file.
    """
    override = os.environ.get("MSKSD_CONFIG_DIR")
    if override:
        return os.path.join(override, CONFIG_FILENAME)
    return DEFAULT_CONFIG_PATH


def scalar_to_str(key: str, value: object) -> str:
    """A YAML scalar as the env-var string the settings parsers read.

    Native YAML scalars keep their meaning: a bare int/float arrives
    as its digits, a bare bool as ``true``/``false``, a quoted string
    as itself. Anything else (a list or mapping — the list-valued
    keys are ``llm_models`` and ``seed_images``, handled before
    this rule) is rejected so a misplaced block fails at startup
    instead of stringifying into garbage.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, str)):
        return str(value)
    kind = type(value).__name__
    raise ValueError(
        f"config key {key!r} must be a number, boolean, or string, got {kind}"
    )


#: The file's list-valued keys (#259, #448): ``llm_models``
#: entries may be colon-delimited strings or LiteLLM-native dicts,
#: matching klangk's YAML shape; ``seed_images`` entries are
#: archive path strings; ``mount_host_roots`` entries are host
#: paths. Env vars stay strings (comma-separated; the roots key
#: reads JSON).
LIST_KEYS = {
    "llm_models": "MSKSD_LLM_MODELS",
    "seed_images": "MSKSD_SEED_IMAGES",
    "mount_host_roots": "MSKSD_MOUNT_HOST_ROOTS",
}


def list_value(key: str, value: list) -> list:
    """One list-valued key's entries: each a string or a mapping,
    else a named error at load (a misplaced block fails at startup,
    the same rule scalar keys carry)."""
    entries = []
    for entry in value:
        if isinstance(entry, (str, dict)):
            entries.append(entry)
        else:
            kind = type(entry).__name__
            raise ValueError(
                f"config key {key!r} entries must be strings or "
                f"mappings, got {kind}"
            )
    return entries


def parse_config_doc(text: str, path: str) -> dict:
    """Parse config-file text into an ``MSKSD_*`` env-var layer.

    Unknown keys are errors — a typo'd key fails fast at startup
    naming the key and the valid ones. A null value (``key:`` with
    nothing after it) is the unset form: the default (or the
    environment) applies, exactly as an unset variable would.
    """
    try:
        doc = yaml.load(text, Loader=UniqueKeyLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: invalid YAML: {exc}") from None
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        kind = type(doc).__name__
        raise ValueError(
            f"{path}: the config file must be a mapping of keys, got {kind}"
        )
    return key_layer(doc, path)


def key_layer(doc: dict, path: str) -> dict:
    """The validated key walk of a parsed config document.

    A hyphen and an underscore spell the same key (#332): each key
    is normalized (``-`` → ``_``) before the lookup, so
    ``egress-dns-upstream`` and ``egress_dns_upstream`` are one
    setting spelled two ways. The snake_case spelling is the
    canonical one — the template, the docs, and the valid-keys list
    an unknown key reports write it.
    """
    layer: dict = {}
    spelled: dict[str, str] = {}
    for key, value in doc.items():
        check_key_string(key, path)
        var = config_var(key, path)
        note_spelling(var, key, spelled, path)
        if value is None:
            continue
        layer[var] = layer_value(key, value, var)
    return layer


def check_key_string(key: object, path: str) -> None:
    """One mapping key must be a string, named when it is not."""
    if not isinstance(key, str):
        raise ValueError(f"{path}: config keys must be strings, got {key!r}")


def config_var(key: str, path: str) -> str:
    """One key's ``MSKSD_*`` variable: the hyphen-to-underscore
    normalization (#332) then the one-rule lookup; an unknown key
    fails naming itself and the snake_case valid-keys list. The
    removed key names the removal (#685): the message points at
    the one surface that replaced it, not the valid-keys list a
    retiree would drown in."""
    var = CONFIG_ENV_VARS.get(key.replace("-", "_"))
    if var is None:
        if key.replace("-", "_") == "mount_shares":
            raise ValueError(
                f"{path}: config key {key!r} was removed (#685); host "
                "paths are the one share surface — allow them with "
                "mount_host_roots and mount them with 'msks create "
                "--share' / 'msks mount HOST:GUEST[:MODE]'"
            )
        valid = ", ".join(sorted(CONFIG_ENV_VARS))
        raise ValueError(
            f"{path}: unknown config key {key!r} (valid keys: {valid})"
        )
    return var


def note_spelling(var: str, key: str, spelled: dict, path: str) -> None:
    """Both spellings of one key in a file is an error naming both
    (#332) — the same fail-fast rule duplicate keys already carry,
    checked before the null-value skip so a null spelling counts
    too."""
    if var in spelled:
        raise ValueError(
            f"{path}: duplicate config key {key!r} (already spelled "
            f"{spelled[var]!r}; a hyphen and an underscore spell the "
            f"same key)"
        )
    spelled[var] = key


def layer_value(key: str, value: object, var: str):
    """One key's env-layer value: the one list-valued key keeps its
    validated list (looked up by its normalized spelling, so a
    kebab-case ``llm-models`` is the same key); every other key
    must be a scalar."""
    name = key.replace("-", "_")
    if isinstance(value, list) and LIST_KEYS.get(name) == var:
        return list_value(key, value)
    return scalar_to_str(key, value)


def file_env_overrides(path: str) -> dict:
    """Read the config file at *path* into an ``MSKSD_*`` env-var layer.

    Raises on anything the operator should see at startup: an
    unreadable file, a malformed document, an unknown key — the
    callers' guards report all of them as one clean line.
    """
    return parse_config_doc(Path(path).read_text(encoding="utf-8"), path)


#: Variables whose empty string is a real value, not the unset
#: form (#555 review): the local listener's disable spelling and
#: the TCP listener's (#799) — everywhere else an empty export
#: means "unset, take the next layer", while MSKSD_SOCKET=""
#: means "serve TCP alone" and MSKSD_HOST="" means "serve the
#: socket alone".
RAW_EMPTY_VARS = frozenset({"MSKSD_SOCKET", "MSKSD_HOST"})


class LayeredEnv(Mapping):
    """The live environment over the config-file layer (#46).

    Lookup order: ``os.environ`` first, then the file — so a variable
    set in the process overrides the same key in the file (an env
    string overrides the file's list for the one list-valued key the
    same way). A variable
    set to an empty string is the unset form and falls through to the
    file, matching the settings parsers' empty-means-default rule —
    except the raw-empty set, whose empty string is a real value
    (the local listener's disable spelling, #555). Iteration applies
    the same rule: an empty-string environment entry does not shadow
    the file's value.
    """

    def __init__(self, overrides: Mapping) -> None:
        self._overrides = dict(overrides)

    def _merged(self) -> dict:
        merged = dict(self._overrides)
        merged.update(
            {
                name: value
                for name, value in os.environ.items()
                # Empty is the unset form for every variable except
                # the raw-empty set below.
                if value or name in RAW_EMPTY_VARS
            }
        )
        return merged

    def __getitem__(self, name: str):
        value = os.environ.get(name)
        if value or (name in RAW_EMPTY_VARS and value is not None):
            return value
        return self._overrides[name]

    def __iter__(self):
        return iter(self._merged())

    def __len__(self) -> int:
        return len(self._merged())


def load_settings(config: str | None) -> Settings:
    """Settings from the resolved config file + environment (#46).

    *config* is the ``--config`` argument: ``None`` resolves the
    default path, ``"none"`` reads env vars and defaults only, and a
    path reads exactly that file. A missing default-path file reads
    as env vars and defaults too (#1227): the file is optional at
    its default location and nothing generates it. Precedence env >
    file > defaults holds for every key.
    """
    path = resolve_config_path(config)
    if path == NO_CONFIG or not os.path.isfile(path):
        return Settings.from_env()
    overrides = file_env_overrides(path)
    if not overrides:
        return Settings.from_env()
    return Settings.from_env(LayeredEnv(overrides))


def resolve_config_path(config: str | None) -> str:
    """Resolve the ``--config`` value into a path or the "none" sentinel.

    Three modes (klangkd's, #46):

    - ``None`` (bare ``msksd``, no ``--config``) → the default path
      (:func:`default_config_path`), whether or not a file is
      there; the caller reads a missing file as no file (#1227). A
      directory sitting at the path is refused, as an explicit one
      is.
    - ``"none"`` → the explicit env-only opt-out (no config file).
    - a path → that path, required to exist; missing raises
      ``ValueError``. Explicit paths are never auto-generated.
    """
    if config is None:
        return default_path_or_error()
    if config == NO_CONFIG:
        return NO_CONFIG
    if Path(config).is_dir():
        raise ValueError(f"config path is a directory: {config}")
    if not Path(config).is_file():
        raise ValueError(f"config file not found: {config}")
    return config


def default_path_or_error() -> str:
    """The default path, refused when a directory sits there: the
    same error an explicit ``--config`` directory draws, so a
    stray directory never reads as "no file" in silence."""
    path = default_config_path()
    if os.path.isdir(path):
        raise ValueError(f"config path is a directory: {path}")
    return path


def render_template() -> str:
    """The ``msksd.yaml`` template body: a commented near-empty file.

    The template's purpose is discoverability (this is where the
    daemon's config lives) plus a commented example of every key
    carrying its default. The settings themselves come from the
    built-in defaults until the operator edits the file. The host
    setup tools write it at :data:`DEFAULT_CONFIG_PATH` and the dev
    daemon at ``<repo>/msksd.yaml``; ``msksd`` itself writes nothing
    (#1227).
    """
    timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    return f"""\
# msksd configuration, written {timestamp} by the setup that landed
# msksd here (msks-setup-debian-host, msks-setup-fedora-host, or
# msks-dev on a dev tree).
#
# A bare msksd (no --config argument) reads this file at
# /etc/msks/msksd.yaml, or at $MSKSD_CONFIG_DIR/msksd.yaml when that
# variable is set. msksd never writes this file: remove it and the
# daemon runs on MSKSD_* environment variables and built-in defaults.
#
# This file is the durable home for msksd's settings. Every key here
# also exists as an MSKSD_* environment variable, spelled the same
# with the prefix stripped and lowercased (MSKSD_PORT -> port,
# MSKSD_EGRESS_SUBNET -> egress_subnet). A hyphen may be written
# for the underscore (egress-subnet is the same key as
# egress_subnet); the underscores shown here are the canonical
# spelling. A variable set in the
# process overrides the same key in this file, and a key set nowhere
# uses the built-in default. Precedence:
#   environment > this file > built-in defaults
#
# The file is flat — one key per setting, no sections. The comments
# below group the keys by the subsystem that reads them.
#
# Values may be written as native YAML scalars — port: 8660,
# access_log: true, socket_wait_timeout_s: 12.5 — or as quoted
# strings; both parse identically.
#
# SIGHUP re-reads this file: changed values apply to everything that
# reads settings live. The API listener's address, port, TLS
# material, and access logging are bound at startup and keep their
# startup values until a restart; so are the database path, the
# workspace status scan's interval, the egress pool's NAT base
# table, and the egress-enabled switch itself.
#
# The full key-by-key reference — each key with its environment
# variable, type, default, and meaning — is docs/config.md in the
# msks repository: https://github.com/mcdonc/msks
#
# --- Example (every line commented; the values shown are the
# --- built-in defaults) ---
#
# --- The API listener ---
# host: 127.0.0.1           # the listener's bind address; the
#                           # empty string turns the TCP
#                           # listener off (#799) and serves the
#                           # unix socket alone
# port: 8660                # the listener's port
# socket: ""                # the local listener's socket path
#                           # (#555): same-host clients connect
#                           # through it with peer-credential
#                           # auth and no token. Unset binds the
#                           # default ($XDG_RUNTIME_DIR/msks/
#                           # msksd.sock); without a runtime dir
#                           # (a container) name a path here —
#                           # TCP serves alone otherwise; the
#                           # empty string always serves TCP
#                           # alone
# socket_group: msks        # the group the local listener is
#                           # handed to at bind (#1093): the
#                           # socket's runtime directory and the
#                           # socket file land under the group
#                           # (0750/0660), and its members connect
#                           # with no token. Unset keeps the
#                           # bind's own group
# tls_cert: /etc/msks/tls.crt  # operator-provided TLS material;
# tls_key: /etc/msks/tls.key   # both unset -> a self-signed CA is
#                           # generated on first run and its
#                           # fingerprint printed for pinning
# event_poll_s: 1.0         # seconds between workspace status
#                           # scans (applies at startup)
# bootstrap_token: secret   # seeds the first bearer token at first
#                           # boot; must fit the HTTP token grammar
#                           # (letters, digits, separators) — it
#                           # rides the Authorization header
#                           # (REST and websockets)
# access_log: false         # uvicorn access logging (request
#                           # lines: method, path, query — never
#                           # headers); websocket tokens ride the
#                           # Authorization header (#216), so
#                           # the log holds no credentials
#
# --- The local cloud-hypervisor driver ---
# vmm_driver: local         # the backend that runs workspaces
# state_dir: ~/.local/state/msksd  # the daemon's state: the sqlite
#                           # database (<state_dir>/msks.db) and
#                           # per-workspace artifacts
# cloud_hypervisor: cloud-hypervisor  # the VMM binary the local
#                           # driver execs
# nested: false            # let workspaces run VMs of their own
#                           # (cloud-hypervisor passes VMX/SVM
#                           # through only when asked, #1140). The
#                           # host's KVM must nest. On x86_64,
#                           # msksd doctor says when it does not
# virtiofsd: virtiofsd       # the daemon that serves host mounts
#                           # (#620); a daemon without allowed
#                           # host roots never execs it
# console_wait_timeout_s: 15.0  # seconds to wait for the console
#                           # device at boot
# console_stall_timeout_s: 60.0  # seconds of input-unanswered
#                           # silence before a console session is
#                           # closed as stalled (4502); 0 disables
# socket_wait_timeout_s: 10.0   # seconds to wait for the VMM API
#                           # socket at start
# request_timeout_s: 5.0    # seconds per VMM API request
# shutdown_timeout_s: 90.0  # seconds a stop waits for guest poweroff
# default_image: ""         # a container-image tar imported and
#                           # designated default on first boot
# seed_images: ""           # container-image tars imported into
#                           # the catalog at every start (list or
#                           # comma-separated), never designated
# qemu_img: qemu-img        # builds the root overlay
# mkfs_ext4: mkfs.ext4      # builds the /home volume
# resize2fs: resize2fs      # moves a /home volume's size (#184)
# e2fsck: e2fsck            # quiets the volume before a resize (#184)
# mkisofs: mkisofs          # builds the user_data seed disk
# host_name: ""             # the host recorded as owning created
#                           # workspaces; empty -> the hostname
# root_mib: 20480           # default root overlay size (MiB)
# home_mib: 20480           # default /home volume size (MiB)
# storage_warn_pct: 90      # state-disk percent used that moves
#                           # pressure to warn (#184)
# storage_floor_mib: 512    # free state-disk MiB below which
#                           # creates answer 507 (#184)
#
# --- Per-workspace egress networking ---
# egress_enabled: false     # arm per-workspace NICs, DHCP, NAT, and
#                           # the DNS forwarder (applies at startup;
#                           # the deployment turns this on)
# egress_subnet: 172.31.0.0/16  # the IPv4 pool per-workspace /30s
#                           # are carved from
# egress_uplink: eth0       # the interface egress is NATed out of
#                           # (the base NAT table applies at startup)
# egress_dns_upstream: ""   # the resolver to relay DNS to; empty ->
#                           # the host's /etc/resolv.conf
# ip_tool: ip               # the ip binary
# nft_tool: nft             # the nft binary
# egress_lease_s: 3600      # DHCP lease seconds
# egress_dns_timeout_s: 3.0 # seconds waiting on the upstream
#                           # resolver
#
# --- The placeholder secret store (#198) ---
# secret_store_unlock_timeout_s: 86400.0  # how long unlocked
#                           # plaintext lives in the daemon after
#                           # the unlock POST that supplied it;
#                           # zero holds it only while at least
#                           # one operator websocket stays
#                           # connected — the last disconnect
#                           # drops it
#
# --- The workspace LLM proxy (#259) ---
# llm_port: 8770            # the port each workspace's proxy
#                           # listener binds on its tap
# llm_models: ""           # comma-separated provider/model:api_base:
#                           # api_key entries; the file may carry a
#                           # list whose entries are also
#                           # LiteLLM-native dicts; a single *
#                           # entry is passthrough mode; empty
#                           # presents no LLM surface at all
# llm_api_key: ""          # a default key for entries that name
#                           # none; file:/cmd: indirection works on
#                           # every key
"""


def generate_template(path: str) -> None:
    """Write the ``msksd.yaml`` template at *path* when nothing is
    there (the dev daemon's first-start seed, ``scripts/dev-daemon.sh``).

    The parent directory is created (0700) when missing, and the
    file is written 0600: the dev tree's copy is a personal file,
    and an existing file is the developer's config, which the
    exclusive create refuses to overwrite. The template carries no
    secret (every value is a commented default), so the host setup
    tools write the same text root-owned and world-readable through
    their own file seam.
    """
    write_exclusive(path, render_template())
