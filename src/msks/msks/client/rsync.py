"""``msks rsync``: file copies over the forward, zero setup.

Two spellings name the workspace. The scp spelling puts it in
the remote path as the host part, the way rsync and scp spell a
remote: ``msks rsync -aP ./src/ alpha:/dst/`` pushes,
``msks rsync -aP alpha:/src/ ./dst/`` pulls, ``root@alpha:/root/``
logs in as root, and rsync's own flags sit wherever rsync takes
them (``msks rsync -avzP ./src/ alpha:/dst/``). The
workspace-first spelling keeps working: ``msks rsync alpha -- -aP
./src/ :/dst/``, its remote side the empty host msks fills with
the workspace the command names. In both spellings msks parses
no rsync flags; the one shaping pass is the empty host, filled
with the workspace the command names.

The same composition ``msks ssh`` (#112) runs, answering the copy
half of "git and rsync over the forward": the workspace is booted
when the daemon reports it as not running (the same notices as
``msks console``), the workspace identity is fetched over the
authenticated API, and the host ``rsync`` runs with the forward
websocket (#109) as its ssh transport. The private half is staged
in the transient in-process ssh-agent
(:mod:`msks.client.agent`) and rsync's ssh children name the
identity by its public half and sign through the agent socket
(``IdentityAgent``), so the command writes no key file: the
operator identity (`identity_file`, #486) is read from its one
file and left exactly there; a pre-#486 daemon-held half arrives
over the API and stays in memory for the session. A session whose
pre-flight booted the workspace waits out the first-boot identity
seed (#168) with the same probe login ``msks ssh`` runs.

The form a command line takes is :func:`parse_argv`'s one rule:
the first argument picks it. An option, a path (a ``/`` anywhere
or a leading ``.``), or a remote spec reads the whole list the
scp way, the workspace the spec's host part names. A bare word
reads it the workspace-first way, the word itself the workspace —
unless a remote spec follows and names a different workspace:
then the list is the scp way and the bare word is a local source
(``msks rsync out.tar alpha:/dst/`` copies a local ``out.tar``).
A spec naming the workspace the bare word already gave keeps the
workspace-first reading (``msks rsync alpha -- -av alpha:/s/ ./x``
is that form with the host spelled out), and so does the rest
carrying the workspace-first form's own markers — the ``--``
separator, an empty-host path — whatever a split-apart option
value seems to name.

The spec detector is rsync's own rule for a remote: a single
colon in the first path component, the ``user@`` prefix stripped
as the login user, the daemon spellings (``::`` and
``rsync://``) excluded — the workspace image runs no rsync
daemon (sshd stays the guest's one inbound service, #110), so
those never target a workspace. A copy targets one workspace:
specs naming two refuse (stock rsync refuses two remotes the
same way), and a split-apart option value shaped like a remote
path (``--exclude alpha:pat``) must use the attached form
(``--exclude=alpha:pat``) — the rule the empty-host fill
already carries for ``--filter :rules``, because msks parses
no rsync flags to tell a value from a path.

Everything after the workspace id in the workspace-first
spelling (or after ``--``) is passed to rsync verbatim; the scp
spelling passes the whole list verbatim. The direction comes
entirely from the rsync
arguments. A path that names a host keeps it (the transport is
the proxy, so the name never resolves); ``::`` (rsync's daemon
protocol) is left as typed, and the workspace image runs no rsync
daemon — sshd stays the guest's one inbound service (#110).

The login user defaults to the workspace's recorded user the
same way ``msks ssh`` injects ``-l <user>`` — but rsync itself
appends
``-l user`` to the remote shell when a path spells ``user@host:``,
and ssh keeps the first user it obtains, so the default cannot
ride the ``-e`` string. It rides a generated per-session ssh
config (``-F``) instead — the session's transport and identity
settings restated as config directives, with the user as the
default stock ssh semantics make it: overridden by rsync's
``user@`` (``root@:/root/site`` logs in as root) and by anything
else that names a user. Keeping the settings in the config keeps
the ``-e`` value to ``ssh -F <path>`` — one word-splitting level,
with no ssh-option quoting to nest inside it (rsync splits the
``-e`` value on whitespace honoring double quotes, one level
only). An explicit ``-e`` in the passthrough replaces msks's
remote shell entirely (rsync takes the last ``-e``), the same
override shape ssh passthrough options have. The config file's
remembered ssh options (#385) ride the ``-e`` value behind ``-F``
— ssh takes command-line tokens over the config the path names,
so they outrank the session settings the stock way.
"""

import time
from pathlib import Path

from .ssh import (
    SSH_SEED_WAIT_S,
    config_quote,
    exec_child,
    forward_agent_args,
    probe_args,
    session_options,
    staged_session,
    wait_for_identity,
    with_config_options,
)


def empty_host(spec: str) -> bool:
    """Whether a host spec names the empty host: a leading single
    colon (``:path``), or a user whose ``@`` is followed directly
    by one (``user@:path``). The double-colon daemon forms name a
    different protocol, not an empty host."""
    return spec.startswith(":") and not spec.startswith("::")


def empty_host_at(first: str) -> int:
    """Where a first path component's empty host sits: 0 for
    ``:path`` (the colon's index), the index past the ``@`` for
    ``user@:path``, ``-1`` when the component names a host or none
    at all. One source of truth for the two faces of the fill
    (:func:`filled_host`'s splice and :func:`fill_marked`'s
    marker)."""
    if empty_host(first):
        return 0
    at = first.rfind("@")
    if at != -1 and empty_host(first[at + 1 :]):
        return at + 1
    return -1


def filled_host(arg: str, workspace_id: str) -> str:
    """One rsync path argument, its empty host filled to the
    workspace this command names.

    Only the first path component can carry a host spec (a colon
    past a slash is a local filename to rsync), and only the empty
    host is filled — a named host rides the same forward untouched.
    A split-form option value that begins with a colon
    (``--filter :rules``) is indistinguishable from a remote path
    without parsing rsync's flags, so that spelling uses the
    attached form (``--filter=:rules``), which msks never touches.
    """
    at = empty_host_at(arg.partition("/")[0])
    if at == -1:
        return arg
    return f"{arg[:at]}{workspace_id}{arg[at:]}"


def fill_marked(arg: str) -> bool:
    """Whether one rsync argument is an empty-host path the fill
    rewrites — the workspace-first form's own marker token: the scp
    spelling has no use for one (its spec always names the host),
    so a line carrying it was written the workspace-first way."""
    return empty_host_at(arg.partition("/")[0]) != -1


def rsync_paths(args: list[str], workspace_id: str) -> list[str]:
    """The rsync arguments with every empty-host path filled."""
    return [filled_host(arg, workspace_id) for arg in args]


def spec_host(arg: str) -> str | None:
    """The workspace a remote-spec argument names, or ``None`` when
    the argument is not one: rsync's own rule for a remote — a
    colon in the first path component (a colon past a slash is a
    local filename), the host the component before the colon with
    any ``user@`` prefix stripped, ``::`` and ``rsync://`` (the
    daemon protocol, which the workspace image does not run) and
    the empty-host spellings (``:/x``, ``user@:/x``) excluded —
    they belong to the workspace-first form's fill, not to a
    spec."""
    if arg.startswith("-") or arg.startswith("rsync://"):
        return None
    first = arg.partition("/")[0]
    if "::" in first:
        return None
    return colon_host(first)


def colon_host(component: str) -> str | None:
    """The workspace one first path component names, when its single
    colon splits a non-empty host: the host with any ``user@``
    prefix stripped (the login user, rsync's own ``user@host:``
    translation), or ``None`` — the component has no colon (a
    local path), or its host is empty (the empty-host spellings
    the workspace-first form fills)."""
    host, colon, _ = component.partition(":")
    if not colon or not host:
        return None
    return host.rpartition("@")[2] or None


def spec_hosts(argv: list[str]) -> list[str]:
    """The workspaces the remote specs in one argument list name,
    each once, first-seen order."""
    return list(dict.fromkeys(h for h in map(spec_host, argv) if h))


def path_token(arg: str) -> bool:
    """Whether a first argument is a local path, never a workspace
    id: a ``/`` anywhere (``./src``, ``src/x``, ``/abs``) or a
    leading dot (``.``, ``..``, ``.env``) — a bare word could be
    either reading, and the dispatch's spec scan settles it."""
    return "/" in arg or arg.startswith(".")


def scp_usage() -> str:
    """The usage line for an argument list that names no workspace."""
    return (
        "msks rsync: no workspace named: give a remote path its host "
        "(msks rsync -aP ./src alpha:/dst) or give the workspace "
        "first (msks rsync alpha -- -aP ./src :/dst)"
    )


def one_workspace(hosts: list[str]) -> None:
    """Refuse specs that name two workspaces: one copy targets one
    workspace (stock rsync refuses two remotes the same way). A
    split-apart option value shaped like a remote path can read
    as a second spec — the attached form (``--exclude=alpha:pat``)
    keeps values out of the scan."""
    if len(hosts) > 1:
        raise SystemExit(
            f"msks rsync: the arguments name the workspaces "
            f"{', '.join(hosts)}, and one copy targets one; an "
            f"option value shaped like a remote path uses the "
            f"attached form (--exclude=alpha:pat)"
        )


def parse_argv(argv: list[str]) -> tuple[str, list[str]]:
    """The workspace and the rsync arguments one ``msks rsync``
    argument list gives: the first argument picks the form
    (:func:`path_token`, :func:`spec_host`) — the scp spelling
    (:func:`scp_argv`) or the workspace-first one
    (:func:`workspace_first_argv`).

    A leading ``--`` (click eats one at the CLI; a library caller
    may pass it through) drops before the decision."""
    if argv[:1] == ["--"]:
        argv = argv[1:]
    require_args(argv)
    first = argv[0]
    if first.startswith("-") or spec_host(first) or path_token(first):
        return scp_argv(argv)
    return workspace_first_argv(argv)


def scp_argv(argv: list[str]) -> tuple[str, list[str]]:
    """The scp spelling's parse: the whole list is rsync's, and the
    workspace is the (single) spec's host. The empty-host paths
    fill with it, the named ones ride verbatim."""
    hosts = spec_hosts(argv)
    if not hosts:
        raise SystemExit(scp_usage())
    one_workspace(hosts)
    return hosts[0], rsync_paths(argv, hosts[0])


def workspace_first_argv(argv: list[str]) -> tuple[str, list[str]]:
    """The workspace-first spelling's parse: a bare word is the
    workspace and the rest is rsync's, the one ``--`` right after
    it dropped (``--`` a second time reaches rsync verbatim, the
    options/command split rsync reads). An empty rest refuses
    with the usage line — the session never stages for a bare
    rsync invocation.

    A spec in the rest that names a different workspace re-reads
    the whole list the scp way (the bare word a local source,
    ``msks rsync out.tar alpha:/dst/``) — unless the rest carries
    the workspace-first form's own markers (:func:`old_reading`:
    the ``--`` separator, an empty-host path) or names the bare
    word's own workspace, when this reading stands (the old form
    with the host spelled out, ``msks rsync alpha -- -av alpha:/s/
    ./x``)."""
    rest = argv[1:]
    separator = rest[:1] == ["--"]
    rest = rest[1:] if separator else rest
    require_args(rest)
    hosts = spec_hosts(rest)
    one_workspace(hosts)
    if separator or old_reading(rest, hosts, argv[0]):
        return argv[0], rsync_paths(rest, argv[0])
    return hosts[0], rsync_paths(argv, hosts[0])


def old_reading(rest: list[str], hosts: list[str], workspace_id: str) -> bool:
    """Whether a bare first word keeps the workspace-first reading
    against the rsync arguments that follow: the rest carries the
    form's own markers (an empty-host path :func:`fill_marked` —
    a split-apart option value shaped like ``--exclude beta:pat``
    then never flips a real workspace-first line into the scp
    reading), or its specs name no other workspace."""
    if any(map(fill_marked, rest)):
        return True
    return not hosts or hosts[0] == workspace_id


def config_directives(options: list[str], user: str) -> list[str]:
    """ssh config lines from the session's option words, the
    default user first — one source of truth for the session's
    settings (:func:`msks.client.ssh.session_options` builds them
    as ``-o``/``-i`` argv words for ``msks ssh``), restated as the
    directives a per-session ``-F`` file carries.

    The ``-o`` words are keyword=value pairs; an ``-o`` value's
    optional double quotes (:func:`msks.client.ssh.config_quote`)
    ride into the config line, where ssh's config parser strips
    them the same way its option parser would. The session's
    ``-i`` word becomes ``IdentityFile`` — quoted here, because
    the argv word carries its path raw and the config line's
    value must not split on whitespace."""
    lines = [f"User {user}"]
    pending = iter(options)
    for word in pending:
        if word == "-o":
            keyword, _, value = next(pending).partition("=")
            lines.append(f"{keyword} {value}")
        elif word == "-i":
            lines.append(f"IdentityFile {config_quote(next(pending))}")
    return lines


def write_ssh_config(served, options: list[str], user: str) -> str:
    """The per-session ssh config beside the served identity's
    public half, inside the agent's mode-0700 temporary directory —
    it exists exactly as long as the session does. The user lives
    in a config file, not the ``-e`` string, because rsync appends
    its own ``-l user`` (a path's ``user@host:`` spelling) after
    the ``-e`` words and ssh keeps the first user it obtains: in
    a config, the default is what stock ssh makes it — overridden
    from the command line."""
    path = Path(served.identity_path).parent / "ssh_config"
    path.write_text(
        "\n".join(config_directives(options, user)) + "\n",
        encoding="utf-8",
    )
    return str(path)


def rsh_word(word: str) -> str:
    """One ssh argv word for the ``-e`` string, quoted the way
    rsync's remote-shell splitter reads it: wrapped in double
    quotes with every inner double quote doubled, applied when the
    word needs it — whitespace to split on, or any quote character
    (a bare quote in an unquoted word opens rsync's quote mode and
    dies as a missing trailing quote).

    rsync's splitter tracks quote characters alone: it honors no
    backslash escapes, so a doubled quote is the one spelling an
    inner quote survives and a backslash rides as the literal
    character it already is. A remembered option value that
    carries ssh's config quoting
    (:func:`msks.client.ssh.config_quote`) therefore arrives at
    ssh with its quotes intact, for ssh's own parser to strip.
    """
    if not (any(c.isspace() for c in word) or '"' in word or "'" in word):
        return word
    return f'"{word.replace('"', '""')}"'


def rsh_string(config_path: str, extra: list[str]) -> str:
    """The ``-e`` value: the ssh command rsync runs per connection.
    Every setting rides the per-session config the path names — the
    same transport and host-key posture ``msks ssh`` carries, plus
    the default login user — and the config file's remembered ssh
    options (#385) ride after it as ssh command-line tokens: ssh
    takes command-line options over the ``-F`` config, so the
    remembered options outrank the session settings the config
    file states, the stock precedence."""
    words = ("ssh", "-F", config_path, *extra)
    return " ".join(rsh_word(word) for word in words)


def build_args(
    workspace_id: str,
    config_path: str,
    passthrough: list[str],
    extra: list[str] | None = None,
) -> list[str]:
    """rsync's argv: msks's remote shell first, then the passthrough
    verbatim (empty hosts filled). rsync takes the last ``-e`` it
    receives, so a passthrough ``-e`` overrides msks's transport —
    the same override shape ssh passthrough options have. ``extra``
    is the remembered-options tail of the ``-e`` value (#385)."""
    return [
        "rsync",
        "-e",
        rsh_string(config_path, list(extra or [])),
        *rsync_paths(passthrough, workspace_id),
    ]


def require_args(argv: list[str]) -> None:
    """Refuse the argumentless form with the usage line — rsync's
    own usage error names no workspace."""
    if not argv:
        raise SystemExit(
            "msks rsync: pass the copy arguments, e.g. msks rsync "
            "-aP ./src/ alpha:/dst/ or msks rsync alpha -- -aP "
            "./src/ :/dst/"
        )


def run_workspace_rsync(argv: list[str], transport=None) -> int:
    """One rsync run, from argument parse to rsync's own exit
    code: :func:`parse_argv` names the workspace and the rsync
    arguments, then the same run ``msks ssh`` (#112) composes —
    boot pre-flight, identity staged in memory, the copy over the
    forward.

    The pre-#1337 call shape (a workspace id and a separate
    argument list) binds silently wrong against this one-argument
    signature — a string argv character-slices into nonsense —
    so it refuses loudly instead.

    The first-boot probe dials as the workspace's login user even
    when the copy logs in as another (``root@:`` paths): the
    guest's seed writes every login user's ``authorized_keys`` in
    one cloud-init run, so the workspace user's acceptance is the
    seed's arrival either way."""
    if isinstance(argv, str):
        raise TypeError(
            "msks rsync: pass the whole argument list, e.g. "
            "['alpha', '--', '-av', ':/d'] or ['-av', './src', "
            "'alpha:/d'] (#1337)"
        )
    workspace_id, passthrough = parse_argv(argv)
    with staged_session(workspace_id, transport) as (
        booted,
        served,
        known_hosts,
        user,
        pin,
        label,
    ):
        extra = forward_agent_args(with_config_options([]), "msks rsync")
        config_path = write_ssh_config(
            served,
            session_options(
                pin,
                served.server_address,
                served.identity_path,
                known_hosts,
            ),
            user,
        )
        if booted:
            wait_for_identity(
                workspace_id,
                probe_args(
                    pin,
                    served.server_address,
                    served.identity_path,
                    known_hosts,
                    [],
                    user,
                    "msks rsync",
                ),
                time.monotonic() + SSH_SEED_WAIT_S,
                "msks rsync",
            )
        return exec_child(
            build_args(pin, config_path, passthrough, extra),
            "msks rsync: rsync not found on PATH",
        )
