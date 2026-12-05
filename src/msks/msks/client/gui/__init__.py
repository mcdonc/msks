"""Client-side GUI screens (PySide6; the daemon never imports these).

The package presents its parts: the entry a bare ``msks``
and the ``msks gui`` command run (:mod:`.app`), the screen actions over the
transport (:mod:`.data`, PySide6-free), the workspace list's
presenter (:mod:`.rows`, phase 3 of #924 — plain row models,
PySide6-free), and the workspace detail view's presenter
(:mod:`.detail`, phase 4 — plain section models,
PySide6-free), the live events feed (:mod:`.feed`, phase 4 of
#924 — plain asyncio over the shared dial seams, no Qt in it),
the workspace page's decider registration (:mod:`.decider`,
phase 5.5 of #924 — #999: the page's own second events
connection, plain asyncio over the feed's same seams with the
TUI's pure consent controller behind it, no Qt in it; the
bridge imports it at module scope, so it loads on the window
path the bridge itself does), and the consent presenter
(:mod:`.consent`, phase 5.5 of #924 — #1000: the decider's
state and verdict seam over the TUI's same pure controller —
the held rows as plain models and the decide flight the panel
sends — no Qt in it),
and the libghostty-vt ctypes binding (:mod:`.ghostty`,
phase 4.5 — #950: pure ctypes over the C ABI, no Qt in it),
the PTY session behind a terminal tab (:mod:`.termsession`,
phase 4.5 — #951: a child on a pty, pure stdlib, no Qt in it),
and the shell tabs that host the terminals inside the detail
page (:mod:`.shells`, #954: the session hub and the tab strip —
#1203 adds the drag gestures over them (:mod:`.shelldrag`), the
window a tab tears off into (:mod:`.shellwindow`), and the in-place
title edit the two share (:mod:`.titleedit`)),
and the terminal widget package (:mod:`.terminal`, phase 4.5
— #952 and #953: the cell-grid screen over the render state,
with grid-anchored selection, the clipboard paths, OSC 8 and
plain-text hyperlinks, and find; its own init imports no Qt,
so it parses safe here while its widgets wait for #954's tab
wiring to reach them), the images tab's presenter
(:mod:`.imagerows`, #963 — the catalog and published groups
as plain row models, PySide6-free), and the secrets tab's
presenter (:mod:`.secretrows`, #965 — the placeholder rows,
the TTL choices, and the audit rows as plain data,
PySide6-free), and the workspace mounts tab's
presenter (:mod:`.mountrows`, #987 — the editing list's
arithmetic, the spec parse, and the pending words, plain data,
PySide6-free), and the proxies tab's presenter
(:mod:`.proxyrows`, #988 — the spec grammar, the parse through
the CLI's own parsers, and the seeds, plain data, PySide6-free),
and the connection picker's presenter (:mod:`.connection`,
#1009 — the presets the window picks its daemon from and the
environment application a pick makes, over the client's own
config layer, plain data, PySide6-free).
The screen widgets
(:mod:`.workspaces`, #939 — the list; :mod:`.workspace`, #945
— the detail page, a package since #1321 whose :mod:`.workspace.shell`
holds the screen stack that swaps the two), the terminal
font zoom (:mod:`.zoom`, #976, #1425 — the application
shortcuts that step every live terminal's face, the chrome's
font standing still), the desktop-scheme pairing (:mod:`.scheme`, #1006
— the chrome palette and the terminal color sets swapped
together when the desktop's color scheme switches), and the
asyncio worker (:mod:`.bridge`) are pinned
by nothing here — all import the
Qt binding at module scope, and this package's own init runs
at CLI parse time on every command (``wscommands`` imports
``.app`` through it), so pinning any of them would break a
base install's every command (#927). ``.app`` imports each
lazily on the window path, which is the reachability the gate
counts.
"""

from . import (  # noqa: F401 — reachability pins for the gate;
    # the bridge and the screen modules reach through app.py's
    # lazy window-path import; the feed rides the same path.
    app,
    connection,
    consent,
    data,
    detail,
    feed,
    ghostty,
    imagerows,
    mountrows,
    proxyrows,
    rows,
    secretrows,
    terminal,
    termsession,
)
