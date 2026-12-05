"""The GUI's unlock flow (#1147, #515): the client's shared unlock
run as two flights over the bridge, the passphrase prompt between
them on the window's own thread.

The window offers the flow at every landing — the first tree and
each of the picker's re-dials (#1009). The first flight reads the
daemon's locked rows and the configured key file's state
(:meth:`msks.client.gui.data.GuiData.unlock_prepare`); a file
that asks for a passphrase opens the window's own prompt
(:func:`msks.client.gui.forms.prompt_password`) before the second
flight loads the key, uploads the rows it opens, and answers with
the outcome line
(:meth:`msks.client.gui.data.GuiData.unlock_finish`). Every
flight's key carries its landing's generation: the stopped bridge
of a re-dial runs out the calls it had out, and their answers
land on no one. The prompt is the window's one per session,
whichever surface asks: the
Secrets tab's Unlock button asks by hand, the automatic flow
never asks twice, and a start against a daemon that answered
nothing arms one re-run on the feed's next serve (#920) — the
poke every screen re-reads on when the daemon comes back. The
outcome lands on the status line of the screen the ask stood on:
the listing's for the automatic flow, the Secrets tab's for the
button.

The failure arrives typed — the bridge's ``failed`` signal
carries :class:`~msks.client.data.RestFailure`, the shape every
screen's slot takes. The classes the flow's seams name ride
``TYPE_CHECKING``: the flow holds them only as annotations, and
the modules stay unloaded where nothing else pulls them.

This module imports PySide6 at module scope — the screens' own
contract: nothing imports it at CLI parse time, and ``.app``'s
window path loads it after its guards.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6 import QtCore

from ..data import RestFailure
from ..unlock import SPENT_PROMPT_LINE, prompt_refusal
from .forms import prompt_password

if TYPE_CHECKING:
    from .bridge import Bridge
    from .secrets.tab import SecretsTab
    from .statusflash import StatusFlash
    from .workspaces import WorkspaceList

#: The two flights' key stems (#1147): each landing's flights
#: carry the landing's generation after the stem, the bridge
#: answers each by its own, and another key's answer is not the
#: flow's to take.
PREPARE_KEY = "unlock-prepare"
FINISH_KEY = "unlock-finish"

#: The prompt's frame (#1147): the window's title, the note the
#: TUI modal shows (#916 — the key file's name leading, its
#: purpose after it), and the OK button's word.
PROMPT_TITLE = "Unlock secrets"
PROMPT_NOTE = "{} passphrase for secrets unlock"
PROMPT_ACCEPT = "Unlock"

#: The by-hand action the spent prompt's line points at (#920).
BY_HAND = "the Secrets tab's Unlock button"


class UnlockFlow(QtCore.QObject):
    """The window's unlock flow (#1147): one per window, standing
    over the re-dials — the prompt count is the session's — and
    following each landed tree through :meth:`retarget`. The
    receivers here live in the GUI thread, so the bridge's
    answers arrive queued, the prompt opens over ``window``, and
    one ask runs at a time."""

    def __init__(self, window) -> None:
        super().__init__()
        self.window = window
        self.bridge: Bridge | None = None
        self.listing: WorkspaceList | None = None
        self.secrets: SecretsTab | None = None
        #: The standing ask's screen (#1147): its status line
        #: takes the outcome, the listing's for the automatic
        #: flow and the Secrets tab's for the button.
        self.target: StatusFlash | None = None
        #: The standing ask's kind: the button's asks by hand.
        self.explicit = False
        self.busy = False
        self.passphrase_asked = False
        self.retry = False
        #: The landing's generation (#1147): every ask's flight key
        #: carries it, so an answer the retired bridge already
        #: queued for the old tree lands on no one — the stopped
        #: loop runs out its in-flight calls, and Qt may deliver
        #: what it queued before the unhook.
        self.generation = 0

    @property
    def prepare_key(self) -> str:
        """The standing landing's fetch key (#1147)."""
        return f"{PREPARE_KEY}#{self.generation}"

    @property
    def finish_key(self) -> str:
        """The standing landing's second-flight key (#1147)."""
        return f"{FINISH_KEY}#{self.generation}"

    def retarget(self, bridge, listing, secrets) -> None:
        """A landed tree (#1009, #1147): the flow follows the
        fresh bridge, the listing its start outcome flashes on,
        and the Secrets tab whose button asks by hand — the
        stopped tree's hooks let go first, and its flight, keyed
        to the generation it left, lands on no one. The offer
        stands at every landing: the daemon behind the fresh tree
        is asked for its locked rows at once, the TUI's own start
        rule (#515)."""
        if self.bridge is not None:
            self.bridge.succeeded.disconnect(self.on_succeeded)
            self.bridge.failed.disconnect(self.on_failed)
            self.bridge.feed_served.disconnect(self.served)
            # The retired tab goes with the central-widget swap
            # (Qt deleteLater()s the previous one) once the loop
            # turns; this unhook covers it while it still stands,
            # which is every landing — the swap and this call
            # share one turn. A signal Qt already destroyed
            # raises here; its connection went with it, and a slot
            # never connected answers False instead.
            # retarget() set the tree together: the secrets
            # tab stands wherever the bridge does.
            assert self.secrets is not None
            try:
                self.secrets.unlock_asked.disconnect(self.by_hand)
            except RuntimeError:
                pass  # Qt severed the destroyed tab's connection
        self.bridge, self.listing, self.secrets = bridge, listing, secrets
        bridge.succeeded.connect(self.on_succeeded)
        bridge.failed.connect(self.on_failed)
        bridge.feed_served.connect(self.served)
        secrets.unlock_asked.connect(self.by_hand)
        self.generation += 1
        self.busy = False
        self.target = None
        self.retry = False
        self.automatic()

    def automatic(self) -> None:
        """The automatic flow (#515) — the landing's offer and
        the re-run alike — on the listing's status line: a flow
        already standing carries it instead, the one at a time
        the TUI's turnstile keeps."""
        if self.busy:
            return
        # retarget() set the listing before any landing offers.
        assert self.listing is not None
        self.begin(self.listing, explicit=False)

    @QtCore.Slot()
    def by_hand(self) -> None:
        """The Secrets tab's Unlock button (#515, the ``u``
        action's counterpart): the ask on the tab's own status
        line, asking for the passphrase whatever the session
        already asked. A flow already standing takes no second
        ask."""
        if self.busy:
            return
        # retarget() set the tab whose button asks by hand.
        assert self.secrets is not None
        self.begin(self.secrets, explicit=True)

    def begin(self, target: StatusFlash, explicit: bool) -> None:
        """One ask's start: the screen its outcome lands on and
        its kind remembered, the fetch out over the bridge under
        the landing's key."""
        self.busy = True
        self.target = target
        self.explicit = explicit
        # retarget() set the bridge before any ask: the flow
        # follows every landed tree.
        assert self.bridge is not None
        self.bridge.call(self.prepare_key, "unlock_prepare", explicit)

    @QtCore.Slot(str, object)
    def on_succeeded(self, key: str, result: object) -> None:
        """One answered flight (#1147): the fetch's landing
        decides the prompt, the second flight's answers the
        outcome. Another key's answer is not the flow's to take —
        another landing's keys included."""
        if key == self.prepare_key:
            self.offered(result)
        elif key == self.finish_key:
            self.answer(outcome_line(result))

    def offered(self, result: object) -> None:
        """The fetch's landing (#1147): a flow that ended on the
        worker — no rows to unlock — lands its line on the
        standing screen, or nothing when the line is None (the
        automatic flow's quiet cases). An encrypted key file asks
        the window for its passphrase before the second flight; a
        refused ask names the rows locked and sends nothing.
        Otherwise the second flight flies with the answer, empty
        for a file that needs none."""
        offering = result if isinstance(result, dict) else {}
        rows, first = offering.get("rows"), offering.get("line")
        if rows is None:
            self.answer(first)
            return
        path = offering["path"]
        answer = ""
        if offering["encrypted"]:
            answer, refusal = self.ask_passphrase(path)
            if refusal is not None:
                self.answer(refusal)
                return
        self.finish(rows, path, answer)

    def finish(self, rows, path, answer: str) -> None:
        """The second flight out (#1147): the upload of the rows
        the fetch read, over the bridge the fetch rode."""
        # begin() sent the fetch the landing answers: the
        # bridge stands.
        assert self.bridge is not None
        self.bridge.call(self.finish_key, "unlock_finish", rows, path, answer)

    def ask_passphrase(self, path) -> tuple[str, str | None]:
        """The window's passphrase ask for an encrypted key file
        (#1147): the typed answer, or the line the rows stay
        locked under beside it. The automatic flow of a session
        that already asked is answered as a spent prompt (#920);
        the button's asks whatever the session asked. The ask
        spends the session's prompt, and a prompt the operator
        dismisses answers the cancel line — the rows stay
        locked, named, not retried."""
        if self.passphrase_asked and not self.explicit:
            return "", prompt_refusal(path, SPENT_PROMPT_LINE.format(BY_HAND))
        self.passphrase_asked = True
        answer = prompt_password(
            self.window,
            PROMPT_TITLE,
            PROMPT_NOTE.format(path.name),
            accept=PROMPT_ACCEPT,
        )
        if answer:
            return answer, None
        return "", prompt_refusal(path, None)

    @QtCore.Slot(str, object)
    def on_failed(self, key: str, failure: RestFailure) -> None:
        """A refused flight (#1147): the failure flashes on the
        standing screen the way every screen's does — an outage
        stands, a refusal clears with its span — and an automatic
        ask the daemon answered nothing arms the one re-run the
        feed's next serve fires (#920): a refusal, a by-hand ask,
        and a spent prompt arm nothing. Another key's failure is
        not the flow's to show. The failure rides opaquely here
        (``msks.client.data`` sits at the import fan-in ceiling):
        every delivered failure carries ``reach``."""
        if key not in (self.prepare_key, self.finish_key):
            return
        reach = bool(failure.reach)
        if reach and not self.explicit and not self.passphrase_asked:
            self.retry = True
        self.answer(f"unlock failed: {failure}", reach=reach)

    @QtCore.Slot()
    def served(self) -> None:
        """The feed reached its serve loop (#920): the armed
        re-run fires once — the same automatic flow, the same
        prompt rule — and the arm clears first, so one serve
        serves one re-run. A session that spent its prompt in
        between drops the arm, and a flow already standing takes
        no second ask."""
        if not self.retry or self.busy:
            return
        spent, self.retry = self.passphrase_asked, False
        if spent:
            return
        self.automatic()

    def answer(self, line: str | None, reach: bool | None = None) -> None:
        """One ask's end (#1147): the gate opens, and the line
        lands on the standing screen's status line — an outcome
        under a reached daemon, the refusal kind when *reach*
        says which — while None says nothing, the quiet cases'
        own rule."""
        self.busy = False
        if line is None:
            return
        # begin() named the target the outcome lands on; the
        # answer closes the ask it started.
        assert self.target is not None
        if reach is None:
            self.target.outcome(line)
        else:
            self.target.refuse(line, reach=reach)


def outcome_line(result: object) -> str | None:
    """The second flight's answer (#1147): the outcome line as
    the data layer sends it, anything else read as nothing to
    say."""
    return result if isinstance(result, str) else None
