"""The tree app's runtime shell (#309): the state and behavior
every screen reads off ``self.app`` — the data seam, the flash,
the daemon URL, the config, the terminal launchers, the unlock
flows, and the follow queue — extracted from
:mod:`msks.client.tui.main_app` as a leaf the screen modules can
import: the composer imports the screens (the root screen, the
workspace page), so a screen that reached the app's class for its
type would close a cycle. The screens read the seam as
``app: TreeApp`` — the plain mixins a screen carries declare the
attribute, and a screen without one declares its own — and the
checker resolves it against this module.

:class:`MsksTuiApp` — the composer's concrete app — subclasses
this shell and adds the composition: the CSS, the root screen,
the mount worker, and the remembered page. Nothing here imports
a screen.
"""

import asyncio

from textual.app import App

from ..env import display_url, env_url
from ..unlock import SPENT_PROMPT_LINE, unlock_flow
from .data import RestFailure, TuiData
from .flash import FlashLine
from .follow import TuiFollow
from .unlock import PassphraseScreen, unlock_flash


class TreeApp(App):
    """The tree app's screen-facing shell: the data seam, the
    flash, and the unlock flows the screens read off the app they
    stand in. The screens' status lines and actions never hold
    their own copies — one app run, one of each, shared through
    here."""

    def __init__(
        self, follow: TuiFollow | None = None, data=None, conf=None
    ) -> None:
        super().__init__()
        self.follow = follow or TuiFollow()
        self.data = data or TuiData()
        self.flash_line = FlashLine()
        # The configured daemon's URL, read once at construction
        # as the operator reads it — a unix address shows its
        # socket path decoded (#779), the quoting staying in the
        # transport forms: the bootstrap materialized every winner
        # into the environment before the tree started, and the
        # screens' status lines read it off the app instead of
        # each holding its own env edge.
        self.url = display_url(env_url())
        # The invocation's resolved config, kept for the screens
        # that read a setting from it (#565's manifest URL).
        self.conf = conf
        # The operator's terminal launcher (#341, #562): configured
        # means the page's shell action opens windows through it;
        # None — the default, and a tree without a resolution
        # (a test's injected data seam) — means the shell runs in
        # the TUI's own terminal.
        self.terminal_cmd = (
            list(conf.terminal_open_cmd)
            if conf is not None and conf.terminal_open_cmd
            else None
        )
        # The launchers the page has spawned (#341): held until
        # they exit, so a running window's Process never collects
        # with an unawaited exit (the reaper drops each at its
        # close; the asyncio watcher does the reaping itself).
        self.reapers: set = set()
        # The start unlock's armed re-run (#920): True when the
        # flow failed against a daemon that answered nothing —
        # the listing's next answered refresh (#904's recovery
        # tick) fires the flow once more, so a tree opened before
        # msksd stands still unlocks when the daemon arrives. The
        # arm needs a session that has not spent its passphrase
        # prompt: the prompt is one per session whatever the
        # daemon does.
        self.unlock_retry = False
        # The session's passphrase, spent (#515, #920): True once
        # the modal has asked — answered or cancelled — so a
        # failure after the prompt never re-arms a second ask.
        self.passphrase_asked = False
        # The unlock flows' turnstile (#920): the automatic
        # re-run and the secrets page's ``u`` action take the
        # flow one at a time — two flows loose in one session
        # could each reach the prompt and stack their modals.
        self.unlock_lock = asyncio.Lock()

    def hold_child(self, proc) -> None:
        """Hold one spawned launcher until it exits (#341): the
        referenced task survives collection, and its done-callback
        drops it from the set once the window has closed."""
        task = asyncio.create_task(proc.wait())
        self.reapers.add(task)
        task.add_done_callback(self.reapers.discard)

    def flash(self, message: str) -> None:
        """Give the status lines to a message for FLASH_TTL
        seconds."""
        self.flash_line.set(message)

    def quit_after(self, kind: str, workspace_id: str) -> None:
        """Record one full-terminal flow and exit the tree; the
        runner executes the flow and restarts the tree on the page
        it left."""
        self.follow.request(kind, workspace_id)
        self.exit()

    async def unlock_at_start(self) -> None:
        """The session-start unlock (#515): the configured
        identity file against the daemon's locked rows — the
        passphrase prompt (when the file is encrypted) is the
        session's one, and the outcome flashes on the standing
        screen's status line. A daemon that cannot be reached or
        refuses is a named flash, not a retry and not a failed
        tree — with one carry (#920): a daemon that answered
        nothing arms a re-run, and the listing's first answered
        refresh fires it, so a tree opened before msksd stands
        still unlocks once the daemon arrives."""
        try:
            async with self.unlock_lock:
                message = await unlock_flow(
                    self.data,
                    self.ask_passphrase_once,
                    spent_line=SPENT_PROMPT_LINE.format(
                        "the secrets page's u action"
                    ),
                )
            if message is not None:
                self.flash_standing(unlock_flash(message))
        except RestFailure as exc:
            self.flash_standing(unlock_flash(f"unlock failed: {exc}"))
            self.arm_unlock_retry(exc)
        except (Exception, SystemExit) as exc:
            self.flash_standing(unlock_flash(f"unlock failed: {exc}"))

    def arm_unlock_retry(self, failure: RestFailure) -> None:
        """Arm the start unlock's one re-run (#920): the flow
        failed against a daemon that answered nothing, and a
        session that has not spent its passphrase prompt may
        still open the store when the daemon answers. A refusal —
        the daemon answering — arms nothing, and a spent prompt
        arms nothing: the one-prompt rule survives the retry."""
        if failure.reach and not self.passphrase_asked:
            self.unlock_retry = True

    def unlock_daemon_back(self) -> None:
        """The listing answered the daemon again (#904, #920):
        fire the armed re-run once — the same flow, the same
        prompt rule, silent unless an outcome lands. The arm
        clears first, so one answered refresh serves one re-run.
        A session that spent its prompt in between — the page's
        ``u`` action asked while the arm stood — drops the arm:
        the one prompt is the session's, whichever surface asked
        it. An outage the re-run itself hits arms the next
        answered refresh the same way."""
        if not self.unlock_retry:
            return
        spent, self.unlock_retry = self.passphrase_asked, False
        if spent:
            return
        self.run_worker(self.unlock_at_start, group="unlock")

    async def ask_passphrase_once(self, path) -> str | None:
        """The automatic flow's prompt seam (#920): a session
        whose prompt another surface already asked answers as a
        cancel — the operator's ``u`` may still ask by hand, the
        tree never asks twice."""
        if self.passphrase_asked:
            return None
        return await self.ask_passphrase(path)

    async def ask_passphrase(self, path) -> str | None:
        """The passphrase modal over whatever screen stands — the
        one prompt the session asks (#515): asked once, answered
        or cancelled, the automatic flows never ask again
        (#920)."""
        self.passphrase_asked = True
        answer = await self.push_screen(
            PassphraseScreen(path), wait_for_dismiss=True
        )
        return answer or None

    def flash_standing(self, message: str) -> None:
        """Flash where the operator stands (#920): the pages
        paint their own status lines, the list paints the app's.
        The walk takes the nearest status line down the open
        stack — a modal over a page (the audit view, the sentinel
        panel) flashes the page's line beneath it, which the
        modal's close reveals."""
        for screen in reversed(self.screen_stack):
            screen_flash = getattr(screen, "flash", None)
            if screen_flash is not None:
                screen_flash(message)
                return
        self.flash(message)
