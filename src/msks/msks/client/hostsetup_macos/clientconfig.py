"""Phase 5: the client config.

The msks client config that points at the VM's daemon, the ssh
alias stanza, and the rows a re-run reports about an existing
config's allegiance.
"""

from __future__ import annotations

import os
from pathlib import Path

from ..config import default_config_path, parse_config_doc
from ..template import render_template
from .agent import MAC_CA, MAC_TOKEN, MANAGED_ALIAS, MANAGED_HEADER
from .base import TOOL, MacSetupError

# --- phase 5: the client config and the login agent -------------------

#: The connection variables a shell can carry (#1238), the
#: client's documented names (docs/cli.md) — spelled here as the
#: exports block spells them, since the package's coupling to the
#: client's key table stays at the two names it reads. The socket
#: belongs beside the three: an exported socket outranks the
#: alias's url (the client's own tiers), so a bare msks in that
#: shell reaches the socket, not the VM's forward.
CONNECTION_ENV_VARS = (
    "MSKSC_URL",
    "MSKSC_TOKEN",
    "MSKSC_CAFILE",
    "MSKSC_SOCKET",
)


def write_private(path: Path, body: str) -> None:
    """Write a private file the house way: the parent 0700 when
    created, the file 0600 — the token is a credential, and the
    CA and the config join it for uniformity. A step the
    filesystem refuses (the mkdir, the open, the write) is a
    named refusal, never a raw traceback."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
    except OSError as exc:
        raise MacSetupError(
            f"could not write {path} ({exc}); fix the path or its "
            "permissions, then re-run"
        ) from None


def client_config_body(port: int) -> str:
    """The managed client config: the daemon alias a bare ``msks``
    addresses — the forwarded port, the token file, the CA — with
    ``active_daemon`` naming it, so every CLI invocation reaches
    the daemon with no exports in the shell profile. The identity
    settings ride as commented examples (#730), the client's own
    first-run template's shape: the file a fresh install lands
    with names the two keys a ``msks create`` reads, one uncomment
    away."""
    return (
        f"{MANAGED_HEADER} (#689); this tool writes the file when\n"
        "# it is missing, and over the client's own first-run\n"
        "# template (#1477) — edit it freely; any other existing\n"
        "# file a rerun keeps exactly as it is (#730).\n"
        + alias_stanza(port)
        + identity_examples()
    )


def identity_examples() -> str:
    """The commented identity pair under the alias stanza: the
    ssh identity a ``msks create`` plants into every workspace,
    and its public half for a key the operator keeps encrypted.
    Commented, so the file sets nothing until the operator
    uncomments a line — the client reads both keys as global-
    only settings, exactly where they sit here."""
    return (
        "\n"
        "# identity_file: ~/.ssh/id_ed25519  # your own private "
        "key — the ssh\n"
        "#                                 # identity msks create "
        "plants into\n"
        "#                                 # every workspace\n"
        "# pubkey_file: ~/.ssh/id_ed25519.pub  # your key's public "
        "half, for a\n"
        "#                                 # key you keep encrypted: "
        "create reads no\n"
        "#                                 # private half, and ssh "
        "sessions sign\n"
        "#                                 # through your agent when it "
        "holds the\n"
        "#                                 # key. The secrets unlock "
        "still reads\n"
        "#                                 # identity_file\n"
    )


def alias_stanza(port: int) -> str:
    """The daemon alias block alone: the managed config's body —
    for the file this tool writes."""
    return (
        "daemons:\n" + alias_entry(port) + f"active_daemon: {MANAGED_ALIAS}\n"
    )


def alias_entry(port: int) -> str:
    """The alias's own entry block, indented to sit under a
    ``daemons:`` mapping — the paste-able piece for an
    operator's own ``msks.yaml``. It carries no top-level key
    (the client's loader refuses duplicates, so a verbatim paste
    can never corrupt the file) and no managed header (the entry
    names no author; the operator's file stays theirs)."""
    return (
        f"  {MANAGED_ALIAS}:\n"
        f"    url: https://127.0.0.1:{port}\n"
        f"    token_file: {MAC_TOKEN}\n"
        f"    cafile: {MAC_CA}\n"
    )


def ensure_client_config(port: int) -> str:
    """Write or report the client config, idempotently.

    A missing file is written; a file the read cannot reach is a
    named refusal (never the missing arm's overwrite); an
    existing file stays exactly as it is (#730), and the status
    :func:`existing_config_status` builds names that choice for
    the caller to say. The one file that is not an operator's
    config: the first-run template the client's own bootstrap
    generates at launch (every line commented, nothing set) —
    the app's placeholder over the very path this phase owns
    (#1477), written over rather than kept, so the flow lands
    the managed alias the launch's placeholder pre-empted."""
    path = Path(default_config_path())
    body = client_config_body(port)
    try:
        text = path.read_text()
    except FileNotFoundError:
        write_private(path, body)
        return f"wrote the client config ({path})"
    except OSError as exc:
        raise MacSetupError(
            f"the client config ({path}) cannot be read ({exc}); fix "
            "the file or remove it, then re-run"
        ) from None
    if text == render_template():
        # The launch's own placeholder (#1477): every line
        # commented, nothing set — the app's first-run shape,
        # not an operator's edits.
        write_private(path, body)
        return f"wrote the client config over the first-run template ({path})"
    return existing_config_status(text, body, port, path)


def existing_config_status(text: str, body: str, port: int, path: Path) -> str:
    """The report over an existing config file's text: the
    current body is a no-op; a file whose active alias already
    dials this daemon is named as such — it needs no hand edit,
    whatever header prose a past release wrote into it; anything
    else — a file this tool wrote on an earlier run, an
    operator's own file — stays byte-for-byte (#730), with the
    hand path named in the status
    and the alias block to paste or update riding the preset.
    A file that will not load takes the hand path too."""
    if text == body:
        return f"the client config is current ({path})"
    if points_at_this_daemon(text, port, path):
        return (
            f"the client config already points a bare msks at this "
            f"daemon ({path}) — kept as written"
        )
    return (
        f"kept the config at {path} — a rerun writes it only when "
        "it is missing; edit the file by hand or remove it and "
        "re-run"
    )


def points_at_this_daemon(text: str, port: int, path: Path) -> bool:
    """Whether the file's active alias already dials this forward
    with the VM's token and CA — the machinery the check row
    uses, reused for the kept report. A file that will not load
    answers False: the kept arm's hand path is its remedy too."""
    try:
        entry = active_daemon_entry(text, path)
    except MacSetupError:
        return False
    return entry_points_at(entry, port)


def config_is_the_dial(port: int) -> bool:
    """Whether the user's client config as it stands on disk dials
    this daemon through its active alias (#1238): the file the
    run wrote, the one already current, or an operator's own
    whose alias dials this forward under a name of their own. The
    read is the check row's — the user's file alone, no system
    file under it — so the two agree on every input. A file the
    read cannot reach answers False: the exports are then the
    shell's fallback."""
    path = Path(default_config_path())
    try:
        text = path.read_text()
    except OSError:
        return False
    return points_at_this_daemon(text, port, path)


def exported_connection_settings() -> list[str]:
    """The connection variables this shell carries (#1238), in
    the config's own key order. Each one outranks the active
    alias — the socket over its url, the others over the keys
    they name — so a bare ``msks`` run from this shell reaches
    what the variables say. An empty value does not count: the
    client reads an empty export as unset."""
    return [name for name in CONNECTION_ENV_VARS if os.environ.get(name)]


def dial_line(port: int) -> str:
    """The preset for a config that is the dial (#1238): the one
    line naming the file a bare ``msks`` reads. A shell that
    carries a connection variable hears of it — the file's claim
    holds only where the environment stays out of the way, so
    the line says when the shell's variables leave."""
    line = (
        "a bare msks reaches the daemon at "
        f"https://127.0.0.1:{port} through {default_config_path()}"
    )
    exported = exported_connection_settings()
    if not exported:
        return line + "; the shell needs no exports"
    names = ", ".join(exported)
    alone = len(exported) == 1
    be = "is" if alone else "are"
    one = "it" if alone else "each"
    return (
        line + f" once this shell's {names} {be} unset ({one} outranks "
        "the file)"
    )


def client_config_row(port: int) -> str:
    """The check row: a bare ``msks`` reaches THIS daemon — the
    active alias names this forward with the VM's token and CA.
    Anything else (no file, a file that will not parse, an active
    daemon pointing elsewhere) is a named refusal with the
    hand-edit remedy."""
    path = Path(default_config_path())
    try:
        text = path.read_text()
    except FileNotFoundError:
        raise MacSetupError(
            f"the client config ({path}) does not exist; re-run {TOOL} "
            "or write the daemon alias into it by hand"
        ) from None
    except OSError as exc:
        raise MacSetupError(
            f"the client config ({path}) cannot be read ({exc}); fix "
            "the file or remove it, then re-run"
        ) from None
    entry = active_daemon_entry(text, path)
    if not entry_points_at(entry, port):
        raise MacSetupError(
            f"the client config's active daemon does not point a bare "
            f"msks at this daemon (https://127.0.0.1:{port} with the "
            f"VM's token and CA); edit {path} by hand or remove it "
            f"and re-run {TOOL}"
        )
    return f"a bare msks reaches the daemon ({path})"


def active_daemon_entry(text: str, path: Path) -> dict:
    """The active alias's settings from the config file's text,
    parsed by the client's own loader — a file that will not load
    is a named refusal, and an active name no alias defines
    answers an empty entry (the pointing check refuses it)."""
    try:
        doc = parse_config_doc(text, str(path))
    except ValueError as exc:
        raise MacSetupError(
            f"the client config does not load ({exc})"
        ) from None
    return doc.get("daemons", {}).get(doc.get("active_daemon"), {})


def entry_points_at(entry: dict, port: int) -> bool:
    """Whether an alias's settings name this forward with the VM's
    token and CA — the three facts a bare ``msks`` dials."""
    return (
        entry.get("url") == f"https://127.0.0.1:{port}"
        and entry.get("token_file") == str(MAC_TOKEN)
        and entry.get("cafile") == str(MAC_CA)
    )
