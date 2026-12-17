"""The workspace TUI's app shell (#309): the tree app's
composition, its styles, and the chained-flow runner — the
full-screen tree rooted at the workspaces list, launched by
``msks tui``. The screens live in sibling modules (the listing
here in :mod:`msks.client.tui.main_screen`, the workspace page in
:mod:`msks.client.tui.workspace`, the egress consent page in
:mod:`msks.client.tui.consent_ui`, the secrets
page in :mod:`msks.client.tui.secrets`, the proxies page in
:mod:`msks.client.tui.proxies`, the forms in
:mod:`msks.client.tui.forms`) and this module composes them. The
app's runtime shell — the state and behavior the screens read off
``self.app`` — lives in :mod:`msks.client.tui.tree_app` as a leaf
the screens type their seam against; :class:`MsksTuiApp` composes
it with the tree's CSS, the root screen, and the mount work.

The tree's one leaf that needs the whole terminal — a console
shell as the new-terminal action's dead-launcher fallback — runs
as a chained app: the page action records itself on the
:class:`TuiFollow` queue and exits the tree, :func:`run_main_tui`
runs the flow, and the tree restarts where it left off (the
workspace page reopens). The consent decider lives inside the
tree instead (#358, #454): the workspace page holds a
:class:`DeciderLink` so pending holds land on it, and the egress
consent page it opens — a full-screen visit holding both the
held-request queue and the in-effect verdicts — is the tree's
only deciding surface. The screens talk to the daemon through
:class:`TuiData` — the same REST surface the ``msksc`` commands
use.

Spatial navigation: every screen is a list the arrows walk, the
create form's arrows move between its fields, and Escape always
leaves the screen it is on — no screen traps focus.
"""

import sys

from textual.screen import Screen

from ..config import ClientConfig
from ..context import env_token, env_url, shared_ssl
from .consent_ui import flash_safe
from .data import RestFailure  # through the TUI's door
from .follow import TuiFollow, run_follow_up
from .main_screen import MainScreen
from .tree_app import TreeApp
from .workspace import WorkspaceScreen


def require_terminal() -> None:
    """The tree owns the terminal; a pipe on either side cannot host
    it (the console command's own guard, with this command's
    name)."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit(
            "msks: the TUI needs an interactive tty on stdin and stdout"
        )


def land_flow(follow: TuiFollow, action: tuple[str, str]) -> None:
    """Run one recorded flow and land its answer on the follow
    queue: a note the flow answers becomes the restarted tree's
    first flash (the ssh flow's refusal note names why no
    session ran), and a refusal's SystemExit reason lands the same way
    (it prints nowhere until the interpreter's top level, which
    the restart would eat). Real exceptions (bugs) still surface."""
    try:
        seed = run_follow_up(action)
        if seed:
            follow.seed = seed
    except KeyboardInterrupt:
        # Ctrl-C in a flow's cooked-mode setup (a boot wait, the
        # identity probe) hands the terminal back to the tree
        # instead of ending it (#562): the operator keeps their
        # place. During the session itself ssh's raw mode has
        # already carried the interrupt to the guest.
        follow.seed = "interrupted — the tree reopened"
    except SystemExit as exc:
        follow.seed = str(exc)


def run_main_tui(
    open_ref: str | None = None, data=None, conf: ClientConfig | None = None
) -> int:
    """``msks tui`` (#309): the tree, chaining the full-terminal
    flows.

    ``open_ref`` names a workspace (by name or id) whose page the
    tree opens directly — ``msks tui my-workspace`` — instead of
    the list. The env and TLS context are read before the first
    screen draws (a missing token exits with the one readable line
    every sibling command prints, and the TOFU warning lands once,
    before a screen owns the terminal). Each recorded flow runs
    between two runs of the tree; the tree reopens the workspace
    page it was on, and an exit with no recorded flow is the
    operator's quit.

    ``conf`` is the invocation's resolved client config (#341,
    #562): the page's shell action reads the terminal launcher
    from it — None, the default, runs the shell in the TUI's own
    terminal.
    """
    if data is None:
        require_terminal()
        env_url()
        env_token()
        shared_ssl()
    follow = TuiFollow()
    follow.reopen = open_ref
    while True:
        MsksTuiApp(follow, data=data, conf=conf).run()
        action = follow.take()
        if action is None:
            return 0
        land_flow(follow, action)


class MsksTuiApp(TreeApp):
    """The tree app: the workspaces list at the root, one page per
    workspace above it, the create form above that."""

    # (#524) The command palette stays off: the tree registers no
    # commands of its own, and the footer key it would dock —
    # twelve columns — is the difference between every screen's
    # bindings fitting an 80-column terminal and the last one
    # being cut off (the consent decider app made the same call).
    ENABLE_COMMAND_PALETTE = False

    # #detail starts hidden (#1179): paint_detail shows it with the
    # first focused row, so the empty state never stands over a
    # blank strip.
    CSS = """
    Screen { layout: vertical; }
    #status { height: 1; padding: 0 1; background: $panel;
              color: $text-muted; text-wrap: nowrap;
              text-overflow: ellipsis; }
    #listing { border: round $primary; background: $panel; }
    #columns { padding: 0 1; color: $text-muted; }
    #rows ListItem { height: 1; padding: 0 1; }
    #rows ListItem Static { text-wrap: nowrap; }
    #empty { padding: 1 2; color: $text-muted; }
    #detail { display: none; height: 2; padding: 0 1; background: $panel;
              color: $text; text-wrap: nowrap;
              text-overflow: ellipsis; }
    #header { height: 1; padding: 0 1; background: $panel;
              text-wrap: nowrap; text-overflow: ellipsis; }
    #header-meta { height: 1; padding: 0 1; background: $panel;
                   color: $text-muted; text-wrap: nowrap;
                   text-overflow: ellipsis; }
    #consent, #mounts, #proxy-line { height: 1; padding: 0 1;
                        text-wrap: nowrap;
                        text-overflow: ellipsis; }
    #page-body { width: 1fr; height: 1fr; }
    #page { height: 1fr; align: center middle; }
    #actions { width: 64; height: auto; max-width: 100%;
              max-height: 100%; background: $panel;
              border: round $primary; padding: 1 2; }
    #actions ListItem { height: 1; padding: 0 1; }
    #actions ListItem.caption { color: $text-muted; }
    #actions ListItem.caption.spaced { margin-top: 1; }
    #actions ListItem Static { text-wrap: nowrap;
                              text-overflow: ellipsis; }
    WorkspaceForm { align: center middle; }
    SearchScreen { align: center middle; }
    #search-input { width: 48; border: round $primary; }
    #form { width: 64; height: auto; background: $panel;
            border: round $primary; padding: 1 2; }
    #form-note { color: $text-muted; margin-bottom: 1;
                 text-wrap: nowrap; text-overflow: ellipsis; }
    .form-row { height: 1; margin-bottom: 1; }
    .form-label { width: 12; color: $text-muted; }
    .form-row Input, .form-row Select { width: 1fr; }
    #form Input:focus { background-tint: $foreground 15%; }
    #form-buttons { height: auto; align-horizontal: center;
                    margin-top: 1; }
    #form-buttons Button { margin: 0 2; }
    ConfirmScreen { align: center middle; }
    #question { padding: 1 2; background: $panel;
                border: round $primary; }
    HelpScreen { align: center middle; }
    #help-panel { width: 64; height: auto; max-width: 100%;
                  max-height: 100%; background: $panel;
                  border: round $primary; padding: 1 2; }
    #help-title { height: 1; color: $text-muted; }
    #help-keys { margin-top: 1; }
    #help-note { color: $text-muted; margin-top: 1; }
    CloneNameScreen { align: center middle; }
    #clone-prompt { width: 48; height: auto; padding: 1 2;
                     background: $panel; border: round $primary; }
    #clone-question { height: 1; color: $text-muted; }
    #clone-input { margin-top: 1; }
    #clone-note { height: 1; color: $text-muted;
                  text-wrap: nowrap; text-overflow: ellipsis; }
    #consent-page { padding: 0 1; }
    #allowlist { height: 1; color: $text-muted;
                 text-wrap: nowrap; text-overflow: ellipsis; }
    #holds-hint { height: 1; padding: 0 1; color: $text-muted; }
    #consent-status { height: 1; color: $text-muted;
                      text-wrap: nowrap;
                      text-overflow: ellipsis; }
    #holds-zone, #rules-zone { height: auto; }
    #holds-label, #rules-label { height: 1; margin-top: 1;
                                 color: $text-muted;
                                 text-style: bold; }
    #hold-rows { height: auto; max-height: 12; margin: 0 1; }
    #hold-rows ListItem { height: 1; }
    #holds-empty { height: 1; padding: 0 1; color: $text-muted; }
    #rules-zone { height: 1fr; min-height: 3; }
    #rule-rows { margin: 0 1; }
    #rule-rows ListItem { height: 1; }
    #secrets-listing { border: round $primary; background: $panel; }
    #secret-columns { padding: 0 1; color: $text-muted; }
    #secret-rows ListItem { height: 1; padding: 0 1; }
    #secret-rows ListItem Static { text-wrap: nowrap; }
    #secret-empty { padding: 1 2; color: $text-muted; }
    #proxy-status { height: 1; padding: 0 1; background: $panel;
                    color: $text-muted; text-wrap: nowrap;
                    text-overflow: ellipsis; }
    #proxies-listing { border: round $primary; background: $panel; }
    #proxy-columns { padding: 0 1; color: $text-muted; }
    #proxy-rows ListItem { height: 1; padding: 0 1; }
    #proxy-rows ListItem Static { text-wrap: nowrap; }
    #proxy-empty { padding: 1 2; color: $text-muted; }
    #mount-status { height: 1; padding: 0 1; background: $panel;
                    color: $text-muted; text-wrap: nowrap;
                    text-overflow: ellipsis; }
    #mounts-listing { border: round $primary; background: $panel; }
    #mount-columns { padding: 0 1; color: $text-muted; }
    #mount-rows ListItem { height: 1; padding: 0 1; }
    #mount-rows ListItem Static { text-wrap: nowrap; }
    #mount-empty { padding: 1 2; color: $text-muted; }
    #mount-note { height: 1; padding: 0 1; color: $text-muted;
                  text-wrap: nowrap; text-overflow: ellipsis; }
    #audit-note { padding: 0 1; color: $text-muted; }
    #audit-status { height: 1; padding: 0 1; color: $text-muted;
                    text-wrap: nowrap; text-overflow: ellipsis; }
    #audit-empty { padding: 0 1; color: $text-muted; }
    #audit-rows ListItem { height: 1; }
    #audit-rows ListItem.sighting { color: $warning; text-style: bold; }
    MintScreen { align: center middle; }
    ProxyFormScreen { align: center middle; }
    MountFormScreen { align: center middle; }
    .form-row.tall { height: auto; }
    .form-row.tall SelectionList { width: 1fr; height: 4;
                                   border: none; padding: 0;
                                   background: $boost; }
    SentinelPanel { align: center middle; }
    #sentinel-panel { width: 64; height: auto; background: $panel;
                      border: round $primary; padding: 1 2; }
    #panel-note { color: $text-muted; margin-bottom: 1;
                  text-wrap: nowrap; text-overflow: ellipsis; }
    #panel-label { color: $text-muted; }
    #panel-sentinel { text-style: bold; text-wrap: nowrap;
                      text-overflow: ellipsis; margin-bottom: 1; }
    #panel-reach { margin-bottom: 1; }
    #panel-rule { color: $text-muted; margin-bottom: 1; }
    #panel-buttons { height: auto; align-horizontal: center;
                     margin-top: 1; }
    #panel-buttons Button { margin: 0 2; }
    FailurePanel { align: center middle; }
    #failure-panel { width: 64; height: auto; max-height: 100%;
                     background: $panel; border: round $primary;
                     padding: 1 2; }
    #failure-title { color: $warning; margin-bottom: 1;
                     text-wrap: wrap; }
    #failure-detail { margin-bottom: 1; text-wrap: wrap; }
    #failure-buttons { height: auto; align-horizontal: center;
                       margin-top: 1; }
    #failure-buttons Button { margin: 0 2; }
    """

    # (#442) The exit keys are Textual's own, carried with no
    # override here: ctrl+q quits from every screen (a priority
    # binding on the App), and a bare ctrl+c names the quit key
    # in a notification on the tree's own screens — a form field
    # keeps ctrl+c as the field's own copy shortcut, and a
    # stacked panel away from its fields leaves the key silent
    # (the modal chain cuts the App's binding; the stock Textual
    # behavior). The tree's
    # q and Escape exits stand as they were. (#437) Ctrl+Shift+C
    # stays the terminal's own gesture: the kitty keyboard
    # protocol is off (the package's __init__), and a terminal
    # that passes the key through sends Ctrl+C's byte — the
    # notification answers it on the tree's own screens, so no
    # path of the gesture exits the client.

    def get_default_screen(self) -> Screen:
        """The tree's root: the workspaces list."""
        return MainScreen()

    def on_mount(self) -> None:
        self.title = "msks"
        # The session's unlock offer (#515): the store's values
        # live only inside an unlock window, and a session that
        # starts against a cold cache is the moment the operator
        # can open it — the flow runs in the background and stays
        # silent unless there is an outcome worth a status line.
        self.run_worker(self.unlock_at_start, group="unlock")
        if self.follow.seed is not None:
            # A refused flow's one-line refusal, carried from the
            # plain terminal the flow owned (a SystemExit prints
            # nowhere until the interpreter's top level — which the
            # tree's restart would otherwise eat), escaped for the
            # status line's markup parsing.
            self.flash(flash_safe(self.follow.seed))
            self.follow.seed = None
        if self.follow.reopen is not None:
            self.run_worker(self.push_remembered, exclusive=True)

    async def push_remembered(self) -> None:
        """Open the remembered workspace's page against a fresh
        listing; a workspace that left stays on the list (its own
        refresh names the failure)."""
        ref = self.follow.reopen
        try:
            rows = await self.data.workspaces()
        except RestFailure:
            return
        for row in rows:
            if ref in (row["id"], row.get("name")):
                # The operator may have opened a page by hand while
                # this worker fetched — never stack a second one.
                if isinstance(self.screen, MainScreen):
                    self.push_screen(WorkspaceScreen(row))
                return
