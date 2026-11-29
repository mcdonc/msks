"""The tree's follow-up machinery (#309, #341): the queue of
full-terminal flows a page records, the shell flow's runner, and
the new-terminal window's spawn — the pieces the app shell
(:mod:`msks.client.tui.main_app`) and the workspace page
(:mod:`msks.client.tui.workspace`) share, with no screen imports
of their own.
"""

import asyncio
import logging
import os

from .. import forward as forward_mod
from ..console import run_workspace_shell
from ..env import env_token, env_url, is_unix, ssl_context
from ..reinvoke import module_argv
from ..rest import ensure_running
from ..ssh import SSH_PORT, run_workspace_ssh
from ..wintitle import TITLE_MARKER
from .refusal import ssh_hint

#: The full-terminal flows a page can record (#309): the
#: same-terminal ssh session the shell action takes by default
#: (#562), and the console shell — the dead-launcher fallback
#: (a configured launcher that cannot start runs the console in
#: this terminal instead). The consent decider stopped chaining
#: when it moved into the tree (#358).
FLOW_SSH = "ssh"
FLOW_SHELL = "shell"

logger = logging.getLogger(__name__)


class TuiFollow:
    """What happens after the TUI exits (#309): one full-terminal
    flow — a console shell, the dead-launcher fallback — or nothing
    (the operator quit; the consent decider stopped chaining when
    it moved into the tree, #358). Also carries the workspace
    page the tree reopens when a flow hands the terminal back."""

    def __init__(self) -> None:
        self.action: tuple[str, str] | None = None
        self.reopen: str | None = None
        self.seed: str | None = None

    def request(self, kind: str, workspace_id: str) -> None:
        """Record one flow to run after the TUI exits."""
        self.action = (kind, workspace_id)

    def take(self) -> tuple[str, str] | None:
        """The recorded flow, cleared as it is taken."""
        action, self.action = self.action, None
        return action


def run_shell_flow(workspace_id: str) -> str | None:
    """A console shell in the workspace — the dead-launcher
    fallback's flow (the console boots a stopped workspace first)."""
    run_workspace_shell(workspace_id)
    return None


def ensure_forward(workspace_id: str) -> None:
    """Read the forward's verdict before ssh runs (#562): a
    stopped workspace boots first — the shell action's session
    boots it itself (#479), and the daemon refuses a stopped
    workspace's forward instantly — then the daemon dials the
    guest at the upgrade and names its refusal there, so the
    probe lands it in this process, where the console fallback
    and the flash live, instead of in the ProxyCommand child ssh
    spawns, whose exit code carries no reason."""
    url = env_url()
    token = env_token()
    ssl_ctx = None if is_unix(url) else ssl_context()
    asyncio.run(ensure_running(workspace_id, url, token, ssl_ctx=ssl_ctx))
    address = forward_mod.ws_url(url, workspace_id, SSH_PORT)
    asyncio.run(forward_mod.probe(address, token, ssl_ctx))


def first_line(text: str) -> str:
    """The first line of a refusal: the recovery paragraph an
    identity refusal carries would ellipsize off the flash's one
    row — its opening line is the part the operator acts on. An
    empty refusal reads as the bare word, never an empty
    parenthetical."""
    line = text.strip().splitlines()[:1]
    return line[0] if line else "refused"


def run_ssh_flow(workspace_id: str) -> str | None:
    """An ssh session in the TUI's own terminal (#562): the tree
    exited for this flow, ssh runs where it stood, and the tree
    restarts when the session hands the terminal back. A refusal
    — the probe's (no NIC, not running, the service not
    listening, an identity the daemon rejected), or one the ssh
    run raises itself (ssh missing from PATH, an identity
    setting that points nowhere) — opens nothing in the
    session's place (#748): the full refusal is logged, and the
    note the restarted tree flashes puts a suggestion first and
    the refusal's first line after it (the flash's one row
    ellipsizes at its end, and the suggestion is the part the
    operator acts on). The suggestion is ``msks console``, unless
    the boot refused on a VMM exit — then it is the host's
    ``msksd doctor`` (#1139). An ssh that ran reports only
    its exit code — 255 included, since ssh hands a session's
    own exit through unchanged."""
    try:
        ensure_forward(workspace_id)
        code = run_workspace_ssh(workspace_id, [])
        if code == 0:
            return None
        return f"ssh exited {code}"
    except SystemExit as exc:
        logger.warning(
            "msks ssh refused for %s:\n%s",
            workspace_id,
            str(exc).strip() or "refused",
        )
        return f"ssh refused — {ssh_hint(str(exc))} ({first_line(str(exc))})"


def ssh_child_argv(workspace_id: str) -> list[str]:
    """The ssh invocation the new-terminal action appends to the
    launcher (#341): this client again through :func:`module_argv`
    (#1252) — the console script that is running, or its interpreter
    with the module form and the import path — then the ssh command
    and the workspace; ssh over the console because a fresh window
    gets resized, and the console session sizes its guest pty once,
    at connect, while ssh carries every resize to the guest. The
    child needs no connection flags: the tree's bootstrap already
    materialized every winner — the file's and the ``--daemon``
    flag's alike — into the environment the child inherits, so it
    reaches the same daemon by inheritance.
    """
    return module_argv("msks.client.cli", "ssh", workspace_id)


async def spawn_window(argv: list[str]):
    """Run the launcher detached (#341): its own session, its
    stdio on devnull — the window borrows no terminal the tree
    holds, and the tree's later exit never takes it down. The
    asyncio child watcher reaps the launcher when it closes, so
    the tree holds no waitable handle and leaves no zombie. The
    child's environment carries the new-window marker (#445): the
    window msks opened takes the msks title — the launcher names
    it when it runs one, and the appended ``msks ssh`` names it
    (with the session record's token, #858) when none does.
    """
    return await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
        env={**os.environ, TITLE_MARKER: "1"},
    )


#: The full-terminal flows, keyed by the kind a page records.
FLOWS = {
    FLOW_SSH: run_ssh_flow,
    FLOW_SHELL: run_shell_flow,
}


def run_follow_up(action: tuple[str, str]) -> str | None:
    """Run one recorded flow, answering the flash the restarted
    tree should carry (None for none); the kinds a page can record
    are exactly the FLOWS keys."""
    kind, workspace_id = action
    return FLOWS[kind](workspace_id)
