"""The msks client's YAML configuration file (#314), modeled on
msksd's (#46) and klangk's ``klangk.yaml``.

A YAML file is the durable home for the client's settings; the
``MSKSC_*`` environment variables override file values, and the
built-in defaults are the floor — precedence **flag > environment >
per-alias file values > global file values > defaults**. The one
flag is ``--daemon <alias-or-url>``: an alias names an entry in the
file's ``daemons:`` section, a raw URL names the daemon outright,
and either form outranks the environment for the invocation it
appears on (an explicit per-invocation choice beats the ambient
exports — the reverse of the flag-less path, where the environment
wins so the devenv per-worktree presets keep working unchanged
beside a user config file).

The file carries one structural key the environment cannot:
``daemons:`` — named daemon aliases, each with its ``url`` (the
one required key), ``token_file``, ``cafile``, and an optional
``expected_image`` override. ``active_daemon:`` picks the default
alias. A token arrives as a **file reference** (``token_file``):
tokens are minted by the daemon and the dev daemon's token already
lives in a file, so a path keeps each secret's permissions on the
file that holds it and the config file stays free of inline
credentials — ``MSKSC_TOKEN`` still carries an inline token when
the environment is the more convenient place for one.

Key mapping (the daemon's convention, #46): a config key is its
``MSKSC_*`` variable with the prefix stripped and lowercased —
``MSKSC_URL`` → ``url``, ``MSKSC_EXPECTED_IMAGE`` →
``expected_image`` — with the two deliberate exceptions the
sectioned vocabulary adds: ``daemons``/``active_daemon`` (no
variable form) and ``token_file`` (the variable ``MSKSC_TOKEN``
carries the token itself, not a path).

Both spellings of a key are accepted — hyphens fold to
underscores before the walk (``token-file`` and ``token_file``
are one key; klangk's file spelled kebab, msks's variables spell
snake) — and one file cannot carry both spellings of the same
key: the second is a duplicate, refused with the rule named.

The file is located through three ``--config`` modes (msksd's):

- bare ``msks`` → two files layered (#1224): the system file
  ``/etc/msks/msks.yaml`` (relocated by ``MSKSC_SYSTEM_CONFIG``, an
  empty value meaning none) as the floor, and the user's
  ``$MSKSC_CONFIG_DIR/msks.yaml`` (default
  ``~/.config/msks/msks.yaml``) over it, key by key. A missing user
  file is generated as a commented template pointing at the docs:
  the template parses to an empty document, which layers as
  "every key inherited". ``daemons:`` merges by alias, an alias both
  files define merging key by key.
- ``msks --config /path/to/msks.yaml`` → exactly that file; a
  missing file is an error. Explicit paths are never auto-generated
  and never layered.
- ``msks --config=none`` → environment variables and built-in
  defaults only.

The precedence, highest first: ``--daemon`` flag > ``MSKSC_*``
environment > the merged file's daemon aliases > the merged file's
global keys > built-in defaults. The merged file is one document —
the user's keys over the system's, alias by alias — and the client
resolves it exactly as it resolves a single file: the active alias's
entry (the user's keys over the system's) beats every global, the
user's global ``url`` included. A user who wants a daemon other than
the host's ``active_daemon`` sets their own alias and names it, or
exports ``MSKSC_URL``.

The user's file is also the one file the client writes after the
first run: :func:`save_keys` merges keys into it in place
(:func:`msks.configio.set_scalars`), through a symlink and never
into the system file, for the GUI's settings page (#1224). A save
of the identity pair then hands it to the running window
(:func:`rematerialize`), whose readers read the environment the
launch materialized.

``MSKSC_CONFIG_DIR`` is deliberately not a config key: the file
cannot relocate the config tree it lives in (klangkd's bootstrap
rule, shared with :mod:`msks.config`).

The resolved values are **materialized into the environment** by
:func:`bootstrap` — every existing ``os.environ`` reader
(:func:`msks.client.env.env_url`, the ssh state roots, the
expected-image drift check) keeps working unchanged, and only the
values the file or the flag contributed are written (an
environment-provided value is already there; a default is left to
the readers). ``terminal_open_cmd`` resolves the same way — variable,
then file, then the built-in ``xterm -e`` — and lands on the
returned :class:`ClientConfig`, where the workspace TUI's
new-terminal shell action (#341) reads it: the launcher the
action appends its ssh invocation to, falling back to the
same-terminal shell when the launcher cannot start.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from ..configio import set_daemon, set_scalars, write_atomic, write_exclusive
from .config_keys import (
    GLOBAL_ENV_VARS,
    SCREENSHOT_COMMAND_ENV,
    SCREENSHOT_PORT_ENV,
    SSH_OPTIONS_ENV,
    TERMINAL_ENV_VAR,
)
from .template import render_template
from .validate import parse_config_doc, split_words

# The ``--config=none`` sentinel: env vars + built-in defaults only.
NO_CONFIG = "none"

# The filename inside the config directory.
CONFIG_FILENAME = "msks.yaml"

#: The system file's relocation variable (#1224): the path of the
#: host-wide file a bare ``msks`` layers under the user's, an empty
#: value meaning there is none. Set for the suite and for a sysadmin
#: who wants the file elsewhere; the default is where the NixOS
#: module writes it.
SYSTEM_CONFIG_ENV = "MSKSC_SYSTEM_CONFIG"

#: The system file's default path (#1224).
SYSTEM_CONFIG_PATH = "/etc/msks/msks.yaml"

#: The terminal-launch setting's variable (#314): the string form

#: The remembered-passthrough setting's variable (#385): the string
#: form of the file value (shell-split), overriding it for one

#: Where the TUI's image import reads the published channel's
#: manifest (#565): the latest release's images.json, fetched
#: client-side with no daemon involvement. The setting names a
#: fork's or a self-hoster's channel instead.
DEFAULT_IMAGE_MANIFEST_URL = (
    "https://github.com/mcdonc/msks/releases/latest/download/images.json"
)


def config_dir() -> str:
    """The config-tree root: ``$MSKSC_CONFIG_DIR``, else
    ``$XDG_CONFIG_HOME/msks`` (XDG fallback ``~/.config/msks``).

    Resolved purely from the environment — ``msks.yaml`` cannot
    relocate the config tree it lives in, so the root must be
    computable before the file is located (msksd's bootstrap rule,
    #46).
    """
    override = os.environ.get("MSKSC_CONFIG_DIR")
    if override:
        return override
    xdg = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return str(Path(xdg).expanduser() / "msks")


def default_config_path() -> str:
    """The path a bare ``msks`` resolves: ``<config_dir>/msks.yaml``."""
    return os.path.join(config_dir(), CONFIG_FILENAME)


def system_config_path() -> str | None:
    """The system file a bare ``msks`` layers under the user's
    (#1224): ``MSKSC_SYSTEM_CONFIG`` when it carries a path, the
    default ``/etc/msks/msks.yaml`` when the variable is unset, and
    None when the variable is empty — the explicit "no system
    file", the suite's form."""
    raw = os.environ.get(SYSTEM_CONFIG_ENV)
    if raw == "":
        return None
    return raw or SYSTEM_CONFIG_PATH


def resolve_config_path(config: str | None) -> str:
    """Resolve the ``--config`` value into a path or the sentinel.

    Three modes (msksd's, #46): ``None`` → the default path,
    generated as a near-empty template on first run; ``"none"`` →
    the env-only opt-out; a path → that file, required to exist.
    """
    if config is None:
        return ensure_default_config()
    if config == NO_CONFIG:
        return NO_CONFIG
    if Path(config).is_dir():
        raise ValueError(f"config path is a directory: {config}")
    if not Path(config).is_file():
        raise ValueError(f"config file not found: {config}")
    return config


def ensure_default_config() -> str:
    """The default path: generated on first run, else as-is.

    A concurrent ``msks`` generating the file between the check
    and the open is "the file is there now", not an error. A
    template that cannot be written (a read-only config tree) is
    a one-line refusal, not a traceback — the operator's fix is
    at the filesystem, and the line names the path.
    """
    path = default_config_path()
    if os.path.isfile(path):
        return path
    try:
        generate_template(path)
    except FileExistsError:
        pass
    except OSError as exc:
        raise ValueError(
            f"cannot write the first-run config template at {path}: "
            f"{exc.strerror or exc}"
        ) from None
    return path


def layered_paths(config: str | None) -> list[str]:
    """The files the ``--config`` mode reads, floor first (#1224).

    The bare mode resolves its user path (the template generated
    on first run) and puts the system file under it when there is
    one and it stands there; the explicit modes read what they
    read today, with no system layer."""
    if config is not None:
        return explicit_paths(config)
    user = ensure_default_config()
    system = system_config_path()
    if system and os.path.isfile(system):
        return [system, user]
    return [user]


def explicit_paths(config: str) -> list[str]:
    """The explicit modes' files (#1224): the one ``--config``
    path, validated by :func:`resolve_config_path`; none under
    ``--config=none``."""
    path = resolve_config_path(config)
    return [] if path == NO_CONFIG else [path]


def load_layered(config: str | None) -> tuple[list[str], dict]:
    """The files the mode reads and their merged document (#1224):
    each file validated on its own — a refusal gives its path — with
    the files under it as its floor, and the later file layered
    over the earlier."""
    paths = layered_paths(config)
    return paths, load_paths(paths)


def load_paths(paths: list[str]) -> dict:
    """The documents of *paths* merged floor to top (#1224): each
    file is validated against the aliases of the files under it,
    so an overlay entry completes a floor alias."""
    merged: dict = {}
    for path in paths:
        merged = merge_over(merged, load_config(path, floor_aliases(merged)))
    return merged


def floor_aliases(merged: dict) -> dict | None:
    """The aliases of the files under the one being read (#1224):
    the merged document's ``daemons:``, None when there are none
    (the first file, or no ``daemons:`` under it)."""
    return merged.get("daemons") or None


def merge_over(floor: dict, over: dict) -> dict:
    """One document over another (#1224): every key the upper
    document carries replaces the floor's, ``daemons`` alone merging
    by alias."""
    merged = dict(floor)
    for key, value in over.items():
        if key == "daemons":
            merged[key] = merge_aliases(floor.get("daemons") or {}, value)
        else:
            merged[key] = value
    return merged


def merge_aliases(floor: dict, over: dict) -> dict:
    """The ``daemons:`` mapping merged (#1224): an alias both files
    define merges key by key, the upper file's keys winning; an
    alias one file defines alone survives as it is."""
    merged = {alias: dict(entry) for alias, entry in floor.items()}
    for alias, entry in over.items():
        merged[alias] = {**merged.get(alias, {}), **entry}
    return merged


def reload_doc(conf: ClientConfig) -> dict:
    """The merged document read again from the files *conf*
    resolved (#1224) — the GUI's re-read after a save, through the
    same files the launch read, those still standing: a system file
    removed under the window stops layering instead of refusing
    every later save."""
    return load_paths(standing_paths(conf.config_paths))


def standing_paths(paths: list[str]) -> list[str]:
    """The paths of *paths* that are files now (#1224): the layer's
    own rule — a file that is not there is no layer."""
    return [path for path in paths if os.path.isfile(path)]


def save_keys(
    conf: ClientConfig, values: dict, daemons: dict | None = None
) -> None:
    """Merge *values* into the user's file in place (#1224), for
    the GUI's settings page: the file at ``conf.config_path`` —
    never the system file under bare ``msks`` — read (the first-run
    template's text when the file is gone under a bare launch; an
    explicit path is never generated), edited by
    :func:`msks.configio.set_scalars`, checked through the loader
    against the files under it still standing (a result the loader
    refuses is never written), and written through a symlink by
    :func:`msks.configio.write_atomic`.
    ``--config=none`` has no file to write and returns; a file that
    will not read, a result that will not load, and a tree that will
    not write surface as ``ValueError`` or ``OSError`` with the path
    in the message.

    *daemons* (#1226) carries the ``daemons:`` entries the edit
    lands beside the scalar keys, alias by alias through
    :func:`msks.configio.set_daemon`: an entry dict replaces or adds
    the alias, ``None`` removes it. The one-address rule and the
    rest of the entry vocabulary are the loader's to check, over the
    entry merged with the floor's, exactly as a hand edit is."""
    if conf.config_path == NO_CONFIG:
        return
    path = conf.config_path
    try:
        text = read_for_save(path, bare=conf.config_arg is None)
    except OSError as exc:
        raise ValueError(
            f"cannot read config file {path}: {exc.strerror or exc}"
        ) from None
    edited = merge_edits(text, values, daemons)
    parse_config_doc(edited, path, floor_daemons(conf))
    write_atomic(path, edited)


def floor_daemons(conf: ClientConfig) -> dict:
    """The ``daemons:`` aliases the files under the user's hold
    (#1224, #1226): the system file's entries under a bare launch,
    none under ``--config`` — the floor a save checks an entry
    against, and the aliases a user file cannot remove. Empty when no
    floor carries aliases."""
    return (
        floor_aliases(load_paths(standing_paths(conf.config_paths[:-1]))) or {}
    )


def own_doc(conf: ClientConfig) -> dict:
    """The user's own file, validated (#1226): the keys — and the
    ``daemons:`` entries — the file at ``conf.config_path`` carries
    alone, each entry's address rule checked against the floor's
    entry the way the load checked it (a user entry that only
    completes a system alias is valid, and reads as its own keys).
    What the settings page may rewrite without touching a value the
    system file holds. Empty under ``--config=none``, and for a file
    that is not there (the first-run template reads as no keys)."""
    if conf.config_path == NO_CONFIG:
        return {}
    try:
        return load_config(conf.config_path, floor_daemons(conf))
    except OSError, ValueError:
        return {}  # a file that will not read fails the save itself


def merge_edits(text: str, values: dict, daemons: dict | None) -> str:
    """The file's text with the edits landed (#1224, #1226): the
    scalar keys through :func:`msks.configio.set_scalars`, then each
    alias through :func:`msks.configio.set_daemon`, in the order
    given."""
    edited = set_scalars(text, values)
    for alias, entry in (daemons or {}).items():
        edited = set_daemon(edited, alias, entry)
    return edited


def read_for_save(path: str, *, bare: bool) -> str:
    """The file's text for a save (#1224): the first-run template's
    when the file is gone under a bare launch — the launch's own rule
    for a missing file, so the next write lands the template with the
    keys merged in. An explicit path is never generated: under
    ``--config <path>`` a missing file is the read error the launch
    would give."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        if bare:
            return render_template()
        raise


def generate_template(path: str) -> None:
    """Write the first-run ``msks.yaml`` template at *path*.

    The parent directory is created (0700) when missing and the
    file is written 0600 — the template's examples name token-file
    paths, so the file joins the house pattern of secret-bearing
    artifacts readable only by its owner. An existing file is the
    operator's config: the exclusive create refuses to overwrite.
    """
    write_exclusive(path, render_template())


def load_config(path: str, floor: dict | None = None) -> dict:
    """Read and validate the config file at *path* into its keys,
    its ``daemons:`` entries checked against *floor* (the aliases
    of the file under it, #1224).

    An unreadable file is a one-line refusal naming the path —
    the bootstrap contract every other config problem carries.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(
            f"cannot read config file {path}: {exc.strerror or exc}"
        ) from None
    return parse_config_doc(text, path, floor)


@dataclass
class Selection:
    """Which daemon the invocation addresses (#314).

    ``alias`` names a ``daemons:`` entry (``None`` when the flag
    carried a raw URL or nothing selected an alias); ``flagged`` is
    True only for a ``--daemon`` selection — the flag's entry keys
    outrank the environment, an ``active_daemon`` selection's sit
    below it; ``url_override`` is a raw-URL flag's address.
    """

    alias: str | None
    flagged: bool
    url_override: str | None = None
    socket_override: str | None = None


def select_daemon(daemon_arg: str | None, doc: dict, path: str) -> Selection:
    """Resolve the ``--daemon`` flag and ``active_daemon`` into one
    selection, refusing names the file does not define."""
    if daemon_arg is None:
        return ambient_selection(doc, path)
    return flag_selection(daemon_arg, doc, path)


def ambient_selection(doc: dict, path: str) -> Selection:
    """The file's own pick: ``active_daemon``, or nothing."""
    active = doc.get("active_daemon")
    if active is None:
        return Selection(None, False, None, None)
    aliases = doc.get("daemons", {})
    if active not in aliases:
        raise ValueError(
            f"{path}: active_daemon {active!r} is not defined by "
            f"this file's daemons ({alias_list(aliases)})"
        )
    return Selection(active, False, None, None)


def flag_selection(daemon_arg: str, doc: dict, path: str) -> Selection:
    """The flag's pick: an alias the file defines first, else a
    raw URL, else an absolute path naming a local listener's
    socket (#555) (an alias named like a URL stays reachable —
    the table is consulted before the scheme sniff)."""
    aliases = doc.get("daemons", {})
    if daemon_arg in aliases:
        return Selection(daemon_arg, True, None, None)
    if "://" in daemon_arg:
        return Selection(None, True, daemon_arg, None)
    if daemon_arg.startswith("/"):
        return Selection(None, True, None, daemon_arg)
    raise ValueError(
        f"{path}: unknown daemon {daemon_arg!r} "
        f"(defined: {alias_list(aliases)})"
    )


def alias_list(aliases: dict) -> str:
    """The defined alias names, for a refusal's parenthetical."""
    return ", ".join(sorted(aliases)) or "none"


def file_layered(key: str, entry: dict | None, flagged: bool, doc: dict):
    """The file-side winner for one key: ``(value, beats_env)``.

    A flagged alias's entry key outranks the environment (the
    operator named the daemon for this invocation); every other
    file value — an ``active_daemon`` entry's, a global — sits
    below it.
    """
    if entry is not None and key in entry:
        return entry[key], flagged
    return doc.get(key), False


def connect_setting(key: str, entry: dict | None, flagged: bool, doc: dict):
    """One URL-shaped key's winner: the env-form value when the
    environment has one (same semantics both sides), else the
    file-side winner."""
    value, beats_env = file_layered(key, entry, flagged, doc)
    if beats_env:
        return value, True
    env = os.environ.get(GLOBAL_ENV_VARS[key], "")
    if env:
        return env, False
    return value, value is not None


def token_setting(entry: dict | None, flagged: bool, doc: dict, path: str):
    """The bearer token: ``(token, from_file)``.

    ``MSKSC_TOKEN`` carries the token itself, so the environment
    wins without any path reading; ``token_file`` names a file on
    the file side only, read here — before any network activity —
    so an unreadable or empty file is a load-time error naming both
    places a token can come from.
    """
    token_file, beats_env = file_layered("token_file", entry, flagged, doc)
    if beats_env:
        return read_token_file(token_file, path), True
    env = os.environ.get("MSKSC_TOKEN", "")
    if env:
        return env, False
    if token_file is not None:
        return read_token_file(token_file, path), True
    return None, False


def read_token_file(token_file: str, path: str) -> str:
    """The stripped token inside ``token_file`` (#314).

    A missing or unreadable file names both places a token can
    come from — the file key and the variable — the same pair
    :func:`msks.client.env.env_token` names when nothing at all
    provides one.
    """
    target = Path(token_file).expanduser()
    try:
        token = target.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError(
            f"cannot read token file {target} ({exc.strerror or exc}); "
            f"point token_file in {path} at a readable token file, or "
            "export MSKSC_TOKEN"
        ) from None
    if not token:
        raise ValueError(
            f"token file {target} is empty; point token_file in {path} "
            "at a token file with a token in it, or export MSKSC_TOKEN"
        )
    return token


def global_or_env(key: str, doc: dict):
    """A global-only key's winner (``cache_dir``,
    ``identity_file``): the environment first, then the file's
    global value."""
    env = os.environ.get(GLOBAL_ENV_VARS[key], "")
    if env:
        return env, False
    value = doc.get(key)
    return value, value is not None


def terminal_command(doc: dict) -> list[str] | None:
    """The terminal launcher for shells that open in a new window
    (#314): the variable's string form, else the file's value —
    or None, the unconfigured form, and the workspace TUI's shell
    action (#341, #562) then runs ``msks ssh`` in the TUI's own
    terminal instead. A configured launcher is the desktop
    opt-in: windows beside a running tree, on hosts that carry a
    terminal to open."""
    env = os.environ.get(TERMINAL_ENV_VAR, "")
    if env.strip():
        return split_words(env, TERMINAL_ENV_VAR, "environment")
    return doc.get("terminal_open_cmd") or None


def resolved_ssh_options(doc: dict, layer: dict) -> list[str]:
    """The remembered ssh passthrough (#385): the variable's string
    form, else the file's value, else none. The file's winner is
    materialized into the environment (shell-joined — a faithful
    round trip through the reader's shell split) because the
    readers live deep in the ssh and rsync call paths, the same
    substrate :func:`apply` gives every other file-derived value —
    and the terminal launcher's child and the ProxyCommand child
    inherit it whole."""
    env = os.environ.get(SSH_OPTIONS_ENV, "")
    if env.strip():
        return split_words(env, SSH_OPTIONS_ENV, "environment")
    options = doc.get("ssh_options") or []
    if options:
        layer[SSH_OPTIONS_ENV] = shlex.join(options)
    return list(options)


def resolved_screenshot_command(doc: dict, layer: dict) -> list[str] | None:
    """The capture command (#1194): the variable's string form, else
    the file's value, else none. The file's winner is materialized
    into the environment (shell-joined, the same round trip
    :func:`resolved_ssh_options` gives ``ssh_options``) because the
    reader lives in the holder's child — the detached process the
    start path spawns — and the environment is the one substrate
    both inherit. The command's presence alone is the pipe's
    enablement: an unset command leaves the pipe down.
    """
    env = os.environ.get(SCREENSHOT_COMMAND_ENV, "")
    if env.strip():
        return split_words(env, SCREENSHOT_COMMAND_ENV, "environment")
    words = doc.get("screenshot_command") or []
    if words:
        layer[SCREENSHOT_COMMAND_ENV] = shlex.join(words)
    return list(words) or None


def resolved_screenshot_port(doc: dict, layer: dict) -> int | None:
    """The pipe's guest-side port (#1194): the variable's digit
    string, else the file's value, else none (the reader's own
    default answers). The file's winner is materialized so the
    holder's child — and the ssh child it spawns — read one form.
    """
    env = os.environ.get(SCREENSHOT_PORT_ENV, "")
    if env.strip():
        return port_number(env)
    value = doc.get("screenshot_port")
    if value is not None:
        layer[SCREENSHOT_PORT_ENV] = str(value)
    return value


def port_number(raw: str) -> int:
    """One port value from the environment: a whole number
    1-65535, else the load-time refusal naming the variable."""
    if not raw.strip().isdigit():
        raise ValueError(
            f"{SCREENSHOT_PORT_ENV} must be a port number, got {raw!r}"
        )
    port = int(raw)
    if not 1 <= port <= 65535:
        raise ValueError(
            f"{SCREENSHOT_PORT_ENV} {port} is out of range (1-65535)"
        )
    return port


@dataclass
class ClientConfig:
    """One invocation's resolved client settings (#314).

    ``env_layer`` carries the values the file or the ``--daemon``
    flag contributed, keyed by their ``MSKSC_*`` variables — the
    pairs :func:`apply` materializes into the environment. An
    environment-provided value never appears (it is already there);
    a built-in default never appears (the readers hold the floor).
    """

    url: str
    socket: str
    token: str | None
    cafile: str
    expected_image: str
    cache_dir: str | None
    state_dir: str | None
    identity_file: str | None
    pubkey_file: str | None
    terminal_open_cmd: list[str] | None
    image_manifest_url: str
    ssh_options: list[str]
    daemon: str | None
    screenshot_command: list[str] | None = None
    screenshot_port: int | None = None
    env_layer: dict[str, str] = field(default_factory=dict)
    #: The config file the resolution read (#1009): the user's path
    #: under bare ``msks`` — the file :func:`save_keys` writes —
    #: the explicit path under ``--config <path>``, or the ``none``
    #: opt-out sentinel. The GUI's connection picker re-reads the
    #: same files its launch resolved through :func:`reload_doc`.
    config_path: str = ""
    #: Every file the resolution read, floor first (#1224): the
    #: system file when there is one, then the user's — or the one
    #: explicit path. Empty under ``--config=none``.
    config_paths: list[str] = field(default_factory=list)
    #: The ``--config`` argument the resolution ran under (#1224):
    #: None for the bare mode, the ``none`` sentinel, or the path.
    #: A reader that re-resolves the way the launch did — the
    #: GUI's connection picker — passes it back to
    #: :func:`load_layered` and :func:`resolve`.
    config_arg: str | None = None
    #: The validated file keys, merged (#1214, #1224): what the
    #: files read before the environment and the flag layered over
    #: them, the user's keys over the system's — for the readers
    #: whose own precedence stops at the file: the GUI's dictation
    #: keys. Empty under ``--config=none``. The GUI's settings page
    #: replaces it after every re-read (#1235), so a re-dial's page
    #: seeds from the files as they stand.
    doc: dict = field(default_factory=dict)


def resolve(
    daemon: str | None = None, config: str | None = None
) -> ClientConfig:
    """Resolve the config file, the environment, and the flags
    into one :class:`ClientConfig` (#314).

    Pure apart from the token-file read and the first-run template
    generation — the environment is read, never written; callers
    that want the readers to see the result pass the outcome to
    :func:`apply`.
    """
    paths, doc = load_layered(config)
    path = paths[-1] if paths else NO_CONFIG
    selection = select_daemon(daemon, doc, path)
    entry = selection_entry(doc, selection)
    layer: dict[str, str] = {}
    url, socket = resolved_address(entry, selection, doc, layer)
    token = resolved_token(entry, selection.flagged, doc, path, layer)
    cafile = resolved_scalar("cafile", entry, selection, doc, layer)
    image = resolved_scalar("expected_image", entry, selection, doc, layer)
    cache = resolved_global("cache_dir", doc, layer)
    state = resolved_global("state_dir", doc, layer)
    identity = resolved_global("identity_file", doc, layer)
    pubkey = resolved_global("pubkey_file", doc, layer)
    return ClientConfig(
        url=url,
        socket=socket,
        token=token,
        cafile=cafile or "",
        expected_image=image or "",
        cache_dir=cache,
        state_dir=state,
        identity_file=identity,
        pubkey_file=pubkey,
        terminal_open_cmd=terminal_command(doc),
        image_manifest_url=(
            resolved_global("image_manifest_url", doc, layer)
            or DEFAULT_IMAGE_MANIFEST_URL
        ),
        ssh_options=resolved_ssh_options(doc, layer),
        daemon=selection.alias,
        screenshot_command=resolved_screenshot_command(doc, layer),
        screenshot_port=resolved_screenshot_port(doc, layer),
        env_layer=layer,
        config_path=path,
        config_paths=paths,
        config_arg=config,
        doc=doc,
    )


def selection_entry(doc: dict, selection: Selection) -> dict | None:
    """The selected alias's entry, when a selection named one."""
    if selection.alias is None:
        return None
    return doc.get("daemons", {}).get(selection.alias)


def resolved_address(
    entry: dict | None, selection: Selection, doc: dict, layer: dict
) -> tuple[str, str]:
    """The daemon's address as ``(url, socket)`` — exactly one
    non-empty when something named a daemon, both empty when
    nothing did (the readers then look for the default socket,
    #555).

    The tiers are the precedence rule itself (#314): the
    ``--daemon`` flag (3) beats the environment (2) beats the
    file (1) — an ``active_daemon`` entry's socket does not reach
    past an exported ``MSKSC_URL``. A tie goes to the url (both
    in the environment, or both in the file: the url names a
    daemon anywhere, a socket only this host). The winner is
    materialized **exclusively** when the flag or the file
    provided it — the loser's variable is written empty — so the
    environment readers (:func:`msks.client.env.env_url`, which
    reads ``MSKSC_URL`` first) dial what this pick chose, not
    what an ambient export left behind.
    """
    if (
        selection.url_override is not None
        or selection.socket_override is not None
    ):
        return flag_address(selection, layer)
    url, url_tier = address_tier("url", entry, selection.flagged, doc)
    sock, sock_tier = address_tier("socket", entry, selection.flagged, doc)
    if url_tier == 0 and sock_tier == 0:
        return "", ""
    return sided_pick(url, url_tier, sock, sock_tier, layer)


def flag_address(
    selection: Selection, layer: dict[str, str]
) -> tuple[str, str]:
    """A ``--daemon`` flag's address, materialized exclusively."""
    if selection.url_override is not None:
        return filed_address(selection.url_override.rstrip("/"), "", layer)
    # flag_selection's shapes set exactly one override, and the
    # caller reaches here only when one is set: the socket flag
    # carries the address.
    assert selection.socket_override is not None
    return filed_address("", selection.socket_override, layer)


def sided_pick(
    url: str,
    url_tier: int,
    sock: str,
    sock_tier: int,
    layer: dict[str, str],
) -> tuple[str, str]:
    """The below-flag pick: the higher tier wins, a tie goes to
    the url, and a file-tier winner is materialized exclusively
    (an environment winner needs no write — the reader already
    sees it, and the loser's export stays untouched)."""
    socket_won = sock_tier > url_tier
    url_value = "" if socket_won else url.rstrip("/")
    sock_value = sock if socket_won else ""
    if max(url_tier, sock_tier) in (1, 3):
        return filed_address(url_value, sock_value, layer)
    return url_value, sock_value


def address_tier(
    key: str, entry: dict | None, flagged: bool, doc: dict
) -> tuple[str, int]:
    """One address key's own winner and its precedence tier: the
    flagged entry (3) beats the environment (2) beats the file
    (#314). A tier of 0 is the empty winner — no side named the
    key."""
    if entry is not None and flagged and key in entry:
        return entry[key], 3
    env = os.environ.get(GLOBAL_ENV_VARS[key], "")
    if env:
        return env, 2
    return file_tier(key, entry, doc)


def file_tier(key: str, entry: dict | None, doc: dict) -> tuple[str, int]:
    """The file's side of one address key: the selected alias's
    entry or the global key, tier 1 either way."""
    if entry is not None and key in entry:
        return entry[key], 1
    value = doc.get(key)
    if value is not None:
        return value, 1
    return "", 0


def filed_address(
    url: str, socket: str, layer: dict[str, str]
) -> tuple[str, str]:
    """Write the pick exclusively: the winner's variable carries
    it, the loser's carries the empty (unset) form — one dial,
    whichever variable a reader checks first."""
    layer["MSKSC_URL"] = url
    layer["MSKSC_SOCKET"] = socket
    return url, socket


def resolved_token(
    entry: dict | None,
    flagged: bool,
    doc: dict,
    path: str,
    layer: dict,
):
    """The bearer token, filed for materialization when the file
    or the flag provided it."""
    token, from_file = token_setting(entry, flagged, doc, path)
    if from_file and token:
        layer["MSKSC_TOKEN"] = token
    return token


def resolved_scalar(
    key: str,
    entry: dict | None,
    selection: Selection,
    doc: dict,
    layer: dict,
):
    """One URL-shaped key's winner (``cafile``,
    ``expected_image``), filed when the file or the flag provided
    it."""
    value, from_file = connect_setting(key, entry, selection.flagged, doc)
    if from_file:
        layer[GLOBAL_ENV_VARS[key]] = value
    return value


def resolved_global(key: str, doc: dict, layer: dict):
    """One global-only key's winner (``cache_dir``,
    ``identity_file``), filed when the file provided it."""
    value, from_file = global_or_env(key, doc)
    if from_file and value is not None:
        layer[GLOBAL_ENV_VARS[key]] = value
    return value


def apply(conf: ClientConfig) -> None:
    """Materialize the file-derived winners into the environment.

    The readers (:func:`msks.client.env.env_url` and its kin) stay
    environment-driven — one materialization point instead of a
    config object threaded through every call. A value the
    environment already provided is never rewritten (it won its
    layer; writing it back would only blur provenance) — with one
    exception: the address pick (#555) writes the loser's variable
    empty, deliberately, so an ambient export cannot take the dial
    back from a flag or file choice.
    """
    for name, value in conf.env_layer.items():
        os.environ[name] = value


#: The keys :func:`rematerialize` writes (#1235): the identity pair,
#: the file keys whose readers consult the environment at use time
#: inside a running window — the create's identity read, the shells'
#: key rungs — so a save lands in the window without a relaunch. The
#: launch materializes the other file keys the same way, but a
#: running window holds their readers' values from the launch (the
#: dictation's cache root, the Images tab's manifest URL) or resolves
#: them at a re-dial (the connection's), and ``token_file`` names a
#: token rather than a path: a write to those variables would reach
#: nothing, or reach it wrong.
REMATERIALIZABLE_KEYS = frozenset({"identity_file", "pubkey_file"})


def rematerialize(conf: ClientConfig, keys: Iterable[str], doc: dict) -> None:
    """Write *keys*' values from the merged document *doc* into the
    environment (#1235), the way a launch materializes them: the
    running window's readers are environment-driven, and a save
    that lands in the file alone leaves the launch's own
    materialization standing over it — a create after the save
    planted the key the launch read, or refused with no identity
    when the launch had none. Each key's value in *doc* — the
    user's over the system's — is written to its variable, and a
    key the document carries nothing for loses its variable, so
    the readers see the unset form. The conf's ``env_layer``
    follows, so the GUI's pin subtraction
    (:func:`msks.client.gui.connection.launchless`) keeps reading
    each pair as the launch's own, never as an export. A key
    outside :data:`REMATERIALIZABLE_KEYS` is passed over."""
    for key in keys:
        if key not in REMATERIALIZABLE_KEYS:
            continue
        variable = GLOBAL_ENV_VARS[key]
        value = doc.get(key)
        if value:
            os.environ[variable] = str(value)
            conf.env_layer[variable] = str(value)
        else:
            os.environ.pop(variable, None)
            conf.env_layer.pop(variable, None)


def bootstrap(daemon: str | None = None, config: str | None = None):
    """The CLI's config entry: resolve, then materialize (#314).

    A config problem the operator should see as one line — an
    unreadable file, a malformed document, an unknown key or alias,
    an unreadable token file — arrives as ``SystemExit``; the
    callers' conventions make that a clean exit with the line.
    """
    try:
        conf = resolve(daemon, config)
    except ValueError as exc:
        raise SystemExit(f"msks: {exc}") from None
    apply(conf)
    return conf
