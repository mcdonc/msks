"""The version pair (#1461): this app's own word beside the
daemon's, and the direction a disagreement names.

The daemon serves its version on ``/api/v1/health`` (the
``--version`` surface ``msks.spec.version`` feeds) and the app
knows its own. The CLI's skew row
(:mod:`msks.server.hostsetup_macos.skew`) reasons about the
same pair for the setup tool; this leaf is the GUI's own
vocabulary for it — the direction, the marker word the
connection bar carries, the pair line the Settings page shows,
and the daemon's word out of a health document. Plain data,
no Qt: the connection bar, the update window, and the Settings
page import it beside their Qt-bearing trees.
"""

from __future__ import annotations

from ...spec.version import __version__, ordering

#: The pair agrees: the daemon runs this client's own version.
AGREE = "agree"

#: The app is newer: an update for the daemon is available —
#: the one direction the Update-daemon action serves.
APP_NEWER = "app-newer"

#: The daemon is newer: this app is behind — the app-update
#: direction (#1462), never a daemon downgrade.
DAEMON_NEWER = "daemon-newer"

#: The marker's word while the app is newer (#1461): the
#: connection bar carries it beside the standing name.
UPDATE_WORD = "update available"

#: The marker's word while the daemon is newer (#1461): the app
#: wants updating, and no Update button stands.
BEHIND_WORD = "the app wants updating"

#: The Settings page's pair row before the first health answer
#: lands (#1461): the read is out, nothing to show yet.
READING = "reading the daemon's version…"


def app_version() -> str:
    """This app's own version word — the pair's client side."""
    return __version__


def printable_word(word: str) -> str:
    """One version word with its control codes dropped (#1461)
    — the same treatment the TUI's skew marker gives its word
    (#852): a proxy's junk string cannot push escape codes into
    a label."""
    return "".join(ch for ch in word if ch.isprintable())


def daemon_word(health: dict | None) -> str | None:
    """The daemon's version word out of a ``/health`` document
    (#1461): the version with its control codes dropped and its
    edges trimmed. None for every silent side: no document, no
    version key, a non-string word, or a word only control codes
    and spaces — the caller keeps whatever pair it held when the
    answer does not come."""
    theirs = health.get("version") if health else None
    if not isinstance(theirs, str):
        return None
    word = printable_word(theirs).strip()
    return word or None


def direction(theirs: str, mine: str) -> str:
    """The pair's direction (#1461): AGREE on equal words, else
    the side that orders above the other — ``ordering``'s own
    rule, the same one the CLI's skew remedy takes (#715): a dev
    marker names the release it is becoming, and a word that
    parses to nothing compares below every release."""
    if theirs == mine:
        return AGREE
    if ordering(mine) > ordering(theirs):
        return APP_NEWER
    return DAEMON_NEWER


def marker_word(state: str) -> str:
    """The marker's word for one direction (#1461): the
    update-available word while the app is newer, the
    app-wants-updating word while the daemon is, and nothing
    while the pair agrees."""
    return {APP_NEWER: UPDATE_WORD, DAEMON_NEWER: BEHIND_WORD}.get(state, "")


def pair_line(theirs: str, mine: str) -> str:
    """The pair in words, the Settings page's row (#1461): both
    words named, the direction's own words after them when they
    disagree."""
    state = direction(theirs, mine)
    if state == AGREE:
        return f"this app and the daemon both run {mine}"
    word = marker_word(state)
    return f"this app runs {mine}; the daemon {theirs} — {word}"
