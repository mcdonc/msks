"""The msks.yaml grammar: parse and validate.

Every key the client's config file carries, validated as the
parser walks it — unique keys, known spellings, scalar shapes,
and the daemons section's entry grammar — so a bad file refuses
with the key and the reason.
"""

from __future__ import annotations

import shlex

import yaml

from ..configio import UniqueKeyLoader
from .config_keys import (
    DAEMON_ENTRY_KEYS,
    GLOBAL_ENV_VARS,
)


def load_mapping(text: str, path: str, what: str = "config file") -> dict:
    """The YAML text as a flat mapping: an empty document is an
    empty mapping, anything but a mapping is refused with the file
    in the message, and duplicate keys are refused by the loader
    (:class:`msks.configio.UniqueKeyLoader`), shared with msksd so
    every file carries one duplicate-key story."""
    try:
        doc = yaml.load(text, Loader=UniqueKeyLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: invalid YAML: {exc}") from None
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        kind = type(doc).__name__
        raise ValueError(
            f"{path}: the {what} must be a mapping of keys, got {kind}"
        )
    return doc


def parse_config_doc(text: str, path: str, floor: dict | None = None) -> dict:
    """Parse config-file text into its validated key walk.

    Unknown keys are errors naming the key and the valid ones; a
    null value (``key:`` with nothing after it) is the unset form —
    the environment (or the default) applies, exactly as an unset
    variable would. Duplicate keys are refused by the loader
    (:class:`msks.configio.UniqueKeyLoader`), shared with msksd so
    the two files carry one duplicate-key story.

    *floor* is the ``daemons:`` mapping of the file layered under
    this one (#1224), None for a file read alone: the one-address
    rule runs over an entry merged with the floor's entry of the
    same alias, so an overlay entry that adds a key to a floor
    alias needs no address of its own, and one that adds a socket
    to a floor alias carrying a url is refused as both.
    """
    return validated_doc(load_mapping(text, path), path, floor)


def normalized_key(key: str) -> str:
    """One key's canonical spelling: hyphens fold to underscores.

    klangk's file spelled its keys kebab (``terminal-open-cmd``);
    msks's variables spell snake (``terminal_open_cmd``). Both are
    accepted here, and the walk compares normalized spellings so
    either writes the same setting.
    """
    return key.replace("-", "_")


def validated_doc(doc: dict, path: str, floor: dict | None = None) -> dict:
    """The validated key walk: each key normalized, then checked
    against the floor's aliases where a ``daemons:`` entry needs
    one (#1224)."""
    out: dict = {}
    seen: set[str] = set()
    for key, value in doc.items():
        if not isinstance(key, str):
            raise ValueError(
                f"{path}: config keys must be strings, got {key!r}"
            )
        name = normalized_key(key)
        if name in seen:
            raise ValueError(
                f"{path}: duplicate config key {key!r} — hyphens "
                "and underscores spell the same key"
            )
        seen.add(name)
        out.update(validated_pair(name, key, value, path, floor))
    return out


def validated_pair(
    key: str,
    spelling: str,
    value: object,
    path: str,
    floor: dict | None = None,
) -> dict:
    """One top-level key's checked {key: value} pair — *key* the
    normalized name, *spelling* the operator's own, echoed by the
    refusal."""
    pair = sectioned_pair(key, value, path, floor)
    if pair is not None:
        return pair
    if key in GLOBAL_ENV_VARS:
        return optional_pair(key, scalar_value(key, value, path))
    valid = ", ".join(valid_top_level_keys())
    raise ValueError(
        f"{path}: unknown config key {spelling!r} (valid keys: "
        f"{valid}; hyphens and underscores spell the same key)"
    )


def sectioned_pair(
    key: str, value: object, path: str, floor: dict | None = None
) -> dict | None:
    """The structural and typed-value keys' checked pairs — None
    when the key is none of them, handing the scalar globals and
    the refusal back to :func:`validated_pair`. The typed-value
    keys dispatch through :data:`SECTIONED_VALUE_KEYS`, one reader
    per key."""
    if key == "daemons":
        return {key: daemons_section(value, path, floor)}
    if key == "active_daemon":
        return {key: active_value(value, path)}
    reader = SECTIONED_VALUE_KEYS.get(key)
    if reader is None:
        return None
    return optional_pair(key, reader(value, path))


def optional_pair(key: str, value) -> dict:
    """A pair whose unset form (null, empty) simply drops out."""
    return {key: value} if value is not None else {}


def valid_top_level_keys() -> list[str]:
    """Every accepted top-level key, sorted for the error message."""
    return sorted(
        [*GLOBAL_ENV_VARS, "daemons", "active_daemon", "ssh_options"]
    )


def scalar_value(key: str, value: object, path: str) -> str | None:
    """One scalar global key's value: a string, or the unset form.

    Every scalar key here names a URL, a path, a reference, or a
    window-title template — YAML's native numbers and booleans
    have no meaning for any of them, so a bare one is a typo held
    up at load instead of stringifying into a URL like ``8660``.
    Null and the empty string are the unset form (an explicit empty
    beats a silent default: neither overrides anything).
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        kind = type(value).__name__
        raise ValueError(
            f"{path}: config key {key!r} must be a string, got {kind}"
        )
    return value


def active_value(value: object, path: str) -> str:
    """``active_daemon``: a non-empty alias name."""
    if not isinstance(value, str) or not value:
        kind = type(value).__name__
        raise ValueError(
            f"{path}: active_daemon must be a daemon alias name, got {kind}"
        )
    return value


def daemons_section(
    value: object, path: str, floor: dict | None = None
) -> dict[str, dict]:
    """The ``daemons:`` mapping: alias name → validated entry, each
    entry's address rule run against the floor's entry of the same
    alias (#1224)."""
    if not isinstance(value, dict):
        kind = type(value).__name__
        raise ValueError(
            f"{path}: daemons must be a mapping of alias names to "
            f"settings, got {kind}"
        )
    return {
        alias: daemon_entry(alias, entry, path, floor)
        for alias, entry in value.items()
    }


def daemon_entry(
    alias: object, entry: object, path: str, floor: dict | None = None
) -> dict:
    """One alias's settings: its keys, with the address rule —
    exactly one of ``url`` and ``socket`` (#555) — over the entry
    the floor's alias of the same name completes (#1224)."""
    if not isinstance(alias, str) or not alias:
        raise ValueError(
            f"{path}: daemon aliases must be names, got {alias!r}"
        )
    if not isinstance(entry, dict):
        kind = type(entry).__name__
        raise ValueError(
            f"{path}: daemon {alias!r} must be a mapping of settings, "
            f"got {kind}"
        )
    out = entry_keys(alias, entry, path)
    refuse_addressless_entry(
        {**(floor or {}).get(alias, {}), **out}, alias, path
    )
    return out


def refuse_addressless_entry(out: dict, alias: str, path: str) -> None:
    """The one-address rule: an entry names a url or a socket,
    never both, never neither."""
    if "url" not in out and "socket" not in out:
        raise ValueError(f"{path}: daemon {alias!r} needs a url or a socket")
    if "url" in out and "socket" in out:
        raise ValueError(
            f"{path}: daemon {alias!r} carries both a url and a "
            "socket; a daemon is reached one way"
        )


def entry_keys(alias: str, entry: dict, path: str) -> dict:
    """The entry's carried keys, each normalized and checked
    against the four the section defines (a null or empty value is
    simply absent)."""
    out: dict = {}
    seen: set[str] = set()
    for key, value in entry.items():
        name = checked_entry_key(alias, key, seen, path)
        if scalar_value(name, value, path) is not None:
            out[name] = value
    return out


def checked_entry_key(alias: str, key: object, seen: set, path: str) -> str:
    """One entry key's normalized name — refused when it is not a
    string, unknown to the section, or the other spelling of a
    key the entry already carries."""
    if not isinstance(key, str):
        raise ValueError(
            f"{path}: daemon {alias!r} keys must be strings, got {key!r}"
        )
    name = normalized_key(key)
    if name in seen:
        raise ValueError(
            f"{path}: duplicate key {key!r} in daemon {alias!r} — "
            "hyphens and underscores spell the same key"
        )
    if name not in DAEMON_ENTRY_KEYS:
        valid = ", ".join(DAEMON_ENTRY_KEYS)
        raise ValueError(
            f"{path}: unknown key {key!r} in daemon {alias!r} "
            f"(valid keys: {valid})"
        )
    seen.add(name)
    return name


def terminal_value(value: object, path: str) -> list[str] | None:
    """``terminal_open_cmd``: a command prefix, string or list form.

    The string form is shell-split (the operator writes it the way
    the shell would take it); the list form is taken verbatim — no
    quoting to reason about. Either form must name at least one
    word: the msks invocation is appended after it (#314).
    """
    if value is None:
        return None
    if isinstance(value, str):
        return terminal_string(value, path)
    if isinstance(value, list):
        return terminal_list(value, path)
    kind = type(value).__name__
    raise ValueError(
        f"{path}: terminal_open_cmd must be a string or a list of "
        f"strings, got {kind}"
    )


def terminal_string(value: str, path: str) -> list[str] | None:
    """The string form: shell-split, empty meaning unset."""
    if not value.strip():
        return None
    return split_words(value, "terminal_open_cmd", path)


def terminal_list(value: list, path: str) -> list[str]:
    """The list form: at least one non-empty string entry."""
    if not value:
        raise ValueError(
            f"{path}: terminal_open_cmd must name a command, got []"
        )
    return nonempty_words(value, "terminal_open_cmd", path)


def nonempty_words(value: list, key: str, path: str) -> list[str]:
    """A list form's entries: non-empty strings only."""
    words = []
    for word in value:
        if not isinstance(word, str) or not word:
            raise ValueError(
                f"{path}: {key} entries must be non-empty strings"
            )
        words.append(word)
    return words


def ssh_options_value(value: object, path: str) -> list[str] | None:
    """``ssh_options`` (#385): ssh option tokens, string or list
    form — the ssh options an operator would type after ``--`` on
    the ``msks ssh`` command line, remembered.

    The string form is shell-split (the operator writes it the way
    the shell would take it); the list form is taken verbatim —
    flag tokens like ``-A`` stay whole with no quoting to reason
    about. The empty list is the unset form: no options ride.
    """
    if value is None:
        return None
    words = ssh_options_words(value, path)
    if words is not None:
        refuse_separator(words, path)
    return words


def ssh_options_words(value: object, path: str) -> list[str] | None:
    """The value's token list in either form; the caller checks
    the separator."""
    if isinstance(value, str):
        return ssh_options_string(value, path)
    if isinstance(value, list):
        return nonempty_words(value, "ssh_options", path) or None
    kind = type(value).__name__
    raise ValueError(
        f"{path}: ssh_options must be a string or a list of strings, "
        f"got {kind}"
    )


def refuse_separator(words: list[str], path: str) -> None:
    """Refuse the ssh options/command separator among the
    remembered options: msks appends the list to its own options,
    so a remembered ``--`` would hand ssh msks's transport options
    and the workspace id as the remote command."""
    if "--" in words:
        raise ValueError(
            f"{path}: ssh_options carries the ssh options, not the "
            "-- separator — list the options themselves (-A, -o "
            "ServerAliveInterval=30)"
        )


def ssh_options_string(value: str, path: str) -> list[str] | None:
    """The string form: shell-split, empty meaning unset."""
    if not value.strip():
        return None
    return split_words(value, "ssh_options", path)


def split_words(value: str, key: str, path: str) -> list[str]:
    """Shell-split one string value, naming the key on bad quoting."""
    try:
        return shlex.split(value)
    except ValueError as exc:
        raise ValueError(f"{path}: config key {key!r}: {exc}") from None


def screenshot_command_value(value: object, path: str) -> list[str] | None:
    """``screenshot_command`` (#1194): the capture command the
    client holder runs per guest request, string or list form —
    the command's own argv exactly as the operator writes it.

    The string form is shell-split (the operator writes it the
    way the shell would take it); the list form is taken
    verbatim. The empty form is the unset one: the pipe stays
    down. A ``--`` token is legitimate command argv (an
    end-of-options marker the command itself reads), so unlike
    ``ssh_options`` it is not refused.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return screenshot_command_string(value, path)
    if isinstance(value, list):
        return nonempty_words(value, "screenshot_command", path) or None
    kind = type(value).__name__
    raise ValueError(
        f"{path}: screenshot_command must be a string or a list of "
        f"strings, got {kind}"
    )


def screenshot_command_string(value: str, path: str) -> list[str] | None:
    """The string form: shell-split, blank meaning unset."""
    if not value.strip():
        return None
    return split_words(value, "screenshot_command", path)


def screenshot_port_value(value: object, path: str) -> int | None:
    """``screenshot_port`` (#1194): the loopback TCP port the
    guest's sshd binds for the pipe, 1-65535 — a whole number
    in YAML's native int or digit-string form. The unset form is
    the built-in default.
    """
    if value is None or value == "":
        return None
    if not port_value_shape(value):
        kind = type(value).__name__
        raise ValueError(
            f"{path}: screenshot_port must be a port number, got {kind}"
        )
    # port_value_shape's rule admits an int or a digit string
    # alone; the assert narrows the object for int().
    assert isinstance(value, (int, str))
    return port_in_range(int(value), path)


def port_value_shape(value: object) -> bool:
    """Whether the value spells a whole port number: YAML's native
    int or a digit string. A boolean is not one — it spells an
    integer but answers a different question."""
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (
        isinstance(value, str) and value.strip().isdigit()
    )


def port_in_range(port: int, path: str) -> int:
    """The 1-65535 check, naming the key on the refusal."""
    if 1 <= port <= 65535:
        return port
    raise ValueError(
        f"{path}: screenshot_port {port} is out of range (1-65535)"
    )


#: The typed-value keys' readers (#314's shapes beside #1194's
#: and #1214's): a command prefix, ssh option tokens, a capture
#: command, and a port. Defined after
#: its readers (each is a plain function above) —
#: :func:`sectioned_pair` reads it at call time.
SECTIONED_VALUE_KEYS = {
    "terminal_open_cmd": terminal_value,
    "ssh_options": ssh_options_value,
    "screenshot_command": screenshot_command_value,
    "screenshot_port": screenshot_port_value,
}
