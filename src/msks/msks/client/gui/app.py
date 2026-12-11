"""The GUI entry: what a bare ``msks`` and the ``msks gui`` command
run.

Typing-only imports ride ``TYPE_CHECKING``: the module stays
Qt-free at parse time (the CLI imports it at load), and the
annotations name the classes the window path builds.

The Qt import lives inside :func:`run` — the CLI imports this
module at load time (``wscommands.py``), so a module-scope
PySide6 import would break every command on a base install. The
window shell is the phase-1 surface (#928) carrying the
workspace list screen (#939, phase 3 of the plan): a main
window over the daemon's REST API whose central tab strip
(#962) hosts the presenter's row models and refreshes them
through the bridge.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Protocol

    class DpiScreen(Protocol):
        """A screen read for its font dpi: the Qt screen the
        application names, the suite's own fake."""

        def logicalDotsPerInch(self) -> float: ...

    class ScreenSession(Protocol):
        """The session read for its primary screen: the GUI
        application the window builds, the suite's own fake."""

        def primaryScreen(self) -> DpiScreen | None: ...


from ..sshsessions import state_dir
from .data import GuiData
from .dictatekeys import SETTINGS_TAB_LABEL
from .rows import WINDOW_TITLE
from .shortcut import DESKTOP_ID, ICON_FILE, ensure_installed, icon_dir

# The terminal entry every refusal below ends with (#1221): a
# bare ``msks`` opens the window now, and an operator who typed
# that where the window cannot open needs the TUI's own command.
TUI_POINTER = "; msks tui opens the terminal UI instead"

# What a stripped or partial install hears when it asks for
# the window (#928) — and what a self-composed host package
# hears when its set leaves the binding out (#1289): the
# flake's own nix build ships the wheel pair (#1325), so the
# line's nix clause answers a host that composed its own
# package, not the module's default. One stderr line, the
# client's error convention.
HINT = (
    "msks: the desktop GUI needs PySide6, a base dependency of "
    "the wheel: pip install --force-reinstall msks (a nix-built "
    "install: pip install msks)" + TUI_POINTER
)

# The binding is installed but will not load (a broken wheel set
# or missing system libraries): the reinstall that fixes one
# shape; the caught error's own text names the other (the exact
# missing soname). The print site adds that text in parentheses
# and the pointer after it, so this line too ends with the entry.
BROKEN = (
    "msks: the PySide6 install does not load; reinstall it with "
    "pip install --force-reinstall msks"
)

# A Linux session with no display and no platform override: Qt's
# own failure here is an abort (qFatal, a multi-line dump and exit
# 134), past anything Python can catch — the pre-flight keeps the
# client's one-line convention instead. macOS is exempt: a stock
# session sets none of the three, and cocoa, its default platform,
# needs none of them.
NO_DISPLAY = (
    "msks: the GUI needs a display (set DISPLAY or "
    "WAYLAND_DISPLAY, or QT_QPA_PLATFORM=offscreen)" + TUI_POINTER
)


# The style the window asks Qt for by name (#937). A desktop
# session can hand the wheel's Qt a style engine plugin built
# for the host's Qt (the union style: its css subplugin then
# loads a rust parser that resolves against the host's
# libstdc++ and fails, and its breeze fallback is nowhere in
# the wheel). Fusion is compiled into QtWidgets — no plugin,
# no session lookup — and ships identical on every platform,
# so the window looks the same wherever it opens.
FUSION_STYLE = "Fusion"

#: The window's font scale (#939, #1046, #1056): the multiplier
#: the window's fonts take over the chrome's pixel anchor — the
#: anchor :func:`open_window` writes, 15 logical pixels, the size
#: the terminal face's 15pt default rasterizes to on macOS — so
#: the tabs, the buttons, and the tables' headers open at one
#: size on every platform. One scale for the whole window,
#: applied to the application font before the first widget
#: reads it.
FONT_SCALE = 1.0

#: Points per inch — Qt's own divisor: a point size and the
#: screen's logical dpi together name the pixels a face
#: rasterizes to (``pixels = points * dpi / 72``).
PT_PER_INCH = 72.0

#: The dpi a session with no screen answers (#1056): a
#: defensive floor — Qt hands the window a screen on every
#: platform the client runs (offscreen included, which
#: synthesizes its own), a branch no desktop session reaches.
NO_SCREEN_DPI = 96.0

#: The window's opening size (#939), the shape no saved
#: geometry answers: 1280 by 720 — a listing six columns wide
#: reads comfortably, and a 16:9 desktop shows it whole.
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720

#: The environment knob for the font scale (#939, #1046, #1056):
#: an operator whose display or taste reads the anchored size
#: wrong sets the multiplier, over the 15-pixel anchor. The
#: window's size needs no knob — it answers to the saved
#: geometry or the fixed default above.
FONT_SCALE_ENV = "MSKSC_GUI_FONT_SCALE"

#: The saved window geometry's file name, under the client
#: state root (#939): the window opens where it last closed,
#: and the fixed default applies only until the first close
#: remembers a geometry.
GEOMETRY_FILE = "gui-window.json"

#: What the listing's status line says for **Set up a key…** under a
#: launch with no file to write (#1240): the Identity subtab stands
#: dark there, so the settings page is no answer — the variable is.
NO_FILE_IDENTITY = (
    "--config=none reads and writes no file, so the settings cannot "
    "save a key: set MSKSC_IDENTITY_FILE in your shell and relaunch"
)


def apply_identity(app) -> None:
    """Name the application and window for the desktop (#1021,
    #1043): the application name macOS's menu bar titles the
    application menu after (a bare console script names the
    interpreter there otherwise), the desktop file name a
    compositor matches — the app id a Wayland taskbar resolves
    the icon by, the class an X11 one — plus the icon itself,
    which the surfaces that read the window rather than the
    entry show (macOS's dock reads this one alone). The entry
    and its icon land on the desktop through
    :func:`msks.client.gui.shortcut.run`."""
    # allow-deferred-import — the icon type comes from the
    # binding the window path already loaded (run's guards
    # answered absence); this module stays Qt-free at parse
    # time so the CLI's every command parses without it.
    from PySide6 import QtGui

    app.setDesktopFileName(DESKTOP_ID)
    app.setApplicationName(WINDOW_TITLE)
    app.setWindowIcon(QtGui.QIcon(str(icon_dir() / ICON_FILE)))


def geometry_path() -> Path:
    """The saved-geometry file under the client state root
    (#939) — ``MSKSC_STATE_DIR`` when set, else the XDG state
    home's msks subtree, the sessions' own root."""
    return state_dir() / GEOMETRY_FILE


def scale_from_env(name: str, default: float) -> float:
    """The scale the environment names, else the default
    (#939): a presentation knob, not a config gate — a value
    that does not parse as a number reads as the default, and
    so does one that parses but is not usable (``nan``, an
    infinity, anything at or under zero), so the window opens
    rather than refusing."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if math.isfinite(value) and value > 0:
        return value
    return default


def screen_dpi(app: ScreenSession) -> float:
    """The primary screen's font dpi (#1056): the divisor the
    chrome's pixel anchor converts through. The floor answers
    a session that carries no screen at all — defensive, for
    Qt hands every platform the client runs a screen."""
    screen = app.primaryScreen()
    if screen is None:
        return NO_SCREEN_DPI
    return screen.logicalDotsPerInch()


def chrome_pt(pixels: float, dpi: float) -> float:
    """The point size that rasterizes to the asked logical
    pixels at the platform's font dpi (#1056): a point size
    rasterizes through that dpi — the same 15pt opens at 15
    pixels where a session answers 72 (macOS) and a third
    larger at the 96 an X11 or Wayland session answers — so a
    size meant to read the same everywhere names pixels and
    converts through the screen's own dpi."""
    return pixels * PT_PER_INCH / dpi


def read_geometry() -> tuple[int, int, int, int] | None:
    """The saved window geometry (#939) as a plain rect — x, y,
    width, height — or ``None`` when nothing usable is saved: no
    file, text that does not parse, fields that are missing or
    not whole numbers, or a rect with no area."""
    try:
        doc = json.loads(geometry_path().read_text())
        rect = (
            int(doc["x"]),
            int(doc["y"]),
            int(doc["width"]),
            int(doc["height"]),
        )
    except OSError, ValueError, TypeError, KeyError:
        return None
    x, y, width, height = rect
    if width <= 0 or height <= 0:
        return None
    return rect


def save_geometry(window) -> None:
    """The window's last geometry written (#939): the rect the
    operator left — place and size together — for the next open
    to take back. The write is best-effort: a state root it
    cannot write (read-only, unwritable) says so on stderr, the
    client's one-line convention, and the window still closes."""
    box = window.geometry()
    try:
        root = geometry_path().parent
        root.mkdir(parents=True, exist_ok=True)
        geometry_path().write_text(
            json.dumps(
                {
                    "x": box.x(),
                    "y": box.y(),
                    "width": box.width(),
                    "height": box.height(),
                }
            )
        )
    except OSError as exc:
        print(f"msks: cannot save the window geometry: {exc}", file=sys.stderr)


def restore_geometry(window) -> bool:
    """The saved geometry applied to the window (#939): the rect
    the last close wrote, when a connected screen still shows
    some of it — a monitor change or an unplugged display leaves
    the old rect off the desktop, and a window opened where
    nothing can see it never comes back. Nothing usable saved
    answers False, and the caller opens on the scaled
    defaults."""
    # allow-deferred-import — the binding loads only on the
    # window path (run's guards answered absence already).
    from PySide6 import QtCore, QtGui

    rect = read_geometry()
    if rect is None:
        return False
    x, y, width, height = rect
    box = QtCore.QRect(x, y, width, height)
    if not any(
        screen.availableGeometry().intersects(box)
        for screen in QtGui.QGuiApplication.screens()
    ):
        return False
    window.setGeometry(box)
    return True


def gui_session_present() -> bool:
    """Whether this macOS user owns a GUI login session: the
    launchd probe the host-setup workflow uses for the same
    distinction. A desktop login answers true however the
    process was started (the session exists while an ssh login
    rides on it); a headless mac — a CI runner, a server — has
    no WindowServer for cocoa to talk to, and Qt's event loop
    there never returns, so the absence answer matters as much
    as the presence one. A launchd that will not answer (absent,
    slow) reads as headless: the safe side is the notice, not
    the hang."""
    try:
        probed = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}"],
            capture_output=True,
            timeout=5,
        )
    except OSError, subprocess.SubprocessError:
        return False
    return probed.returncode == 0


def display_present() -> bool:
    """Whether Qt has a display or a platform override to build on.

    The Linux pre-flight for the window: Qt's own failure at the
    QApplication constructor is an abort (qFatal, a multi-line
    dump and exit 134) past anything Python can catch. macOS
    asks launchd instead of the environment: a stock desktop
    session sets none of the three variables, and cocoa, its
    default platform, needs none of them — but a headless mac
    must hear the same one-line notice a headless Linux box
    does, or the event loop never comes back (#934: the macOS
    runner hung exactly there).
    """
    if sys.platform == "darwin":
        return gui_session_present()
    return any(
        os.environ.get(var)
        for var in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM")
    )


#: The Qt plugin-path variables a desktop session exports for
#: its own Qt (#1472): a KDE session hands every child the
#: system qtbase's plugin dirs, and Qt searches them before the
#: plugin dirs of the client's own binding — the wheel's
#: vendored set, the flake's build — so the window loads
#: platform plugins built against a Qt the process is not
#: running, and the process aborts before one initializes. The
#: macOS bundle's launcher scrubs the plugin-path pair at exec,
#: the platform override with it (``scripts/app/launcher.c``);
#: this guard covers the other install shapes in-process, plus
#: the nix QML path the macOS side never meets.
#: ``QT_QPA_PLATFORM`` is not in the
#: family: the platform override is a supported knob (the
#: suite's offscreen runs, an operator's explicit choice).
FOREIGN_QT_ENV = (
    "QT_PLUGIN_PATH",
    "QT_QPA_PLATFORM_PLUGIN_PATH",
    "NIXPKGS_QT6_QML_IMPORT_PATH",
)


def scrub_foreign_qt_env() -> None:
    """Drop the session's Qt plugin-path exports (#1472): the
    client's binding owns its plugin dirs, so a path a session
    named for another Qt build can only mix the two. The drop
    lands before the window path builds its ``QApplication``
    (run calls this ahead of :func:`open_window`): the
    constructor is the moment Qt resolves the platform plugin,
    and a variable dropped after that point arrives one plugin
    load too late — the same law the style pin's write follows
    inside the window path.
    """
    for name in FOREIGN_QT_ENV:
        os.environ.pop(name, None)


def run(conf=None) -> int:
    """Open the GUI window; the guards keep the parse path
    Qt-free and answer every failure with one stderr line.
    ``conf`` is the invocation's resolved client config
    (#954) — the external-terminal action reads the configured
    launcher (``terminal_open_cmd``) off it, the TUI's own
    read."""
    if find_spec("PySide6") is None:
        print(HINT, file=sys.stderr)
        return 1
    try:
        # allow-deferred-import — the base install's GUI
        # dependency (#1023); the CLI loads this module at parse
        # time on every command, so the binding imports only
        # when the window is asked for (the guard above already
        # answered absence).
        from PySide6 import QtWidgets
    except ImportError as exc:
        print(f"{BROKEN} ({exc}){TUI_POINTER}", file=sys.stderr)
        return 1
    # The gate sits between the import and the window: the
    # import needs no display; the constructor does.
    if not display_present():
        print(NO_DISPLAY, file=sys.stderr)
        return 1
    # The launch plants the desktop shortcut (#1045) before
    # the window maps: the compositor resolves the taskbar
    # icon from the desktop entry the window's app id names,
    # so the plant lands ahead of the first surface on a
    # fresh install — the wheel itself cannot run a step
    # after pip installs it. Quiet on success; a refusal
    # inside says one line on stderr and the window still
    # opens.
    ensure_installed()
    # The session's Qt plugin-path exports drop before the
    # window path (#1472): open_window's QApplication resolves
    # its platform plugin from the environment at construction,
    # and a variable naming a foreign Qt's plugins is the launch
    # abort the drop prevents — the constructor never sees it.
    # QT_QPA_PLATFORM rides past the drop untouched (the
    # supported override; the display gate above reads it).
    scrub_foreign_qt_env()
    return open_window(QtWidgets, conf)


def terminal_command(conf) -> list[str] | None:
    """The configured terminal launcher (#954, the TUI's own
    read in its app shell): the list the config resolved — a
    string form arrives shell-split already — or None when no
    bootstrap resolved one."""
    if conf is None or not conf.terminal_open_cmd:
        return None
    return list(conf.terminal_open_cmd)


def compose_dictation(conf, app):
    """The dictation's composition (#1214): the controller over
    the resolved settings — the environment and the merged config
    document, in that precedence (#1224) — and the client's cache
    root, plus the pill host that equips every top-level window
    the application shows. The config the launch resolved is the
    one the controller reads: a file that would not load refused
    the launch on the CLI. The imports land here, on the window
    path, never at CLI parse time: the Qt-free leaves first, then
    the two that carry PySide6 at module scope (the screens' own
    contract).
    """
    # allow-deferred-import — the client's cache root (Qt-free):
    # the speech models and the tones live under it.
    from ..identity import cache_dir

    # allow-deferred-import — Qt-free: the dictation keys'
    # resolution.
    from .dictatekeys import resolve

    # allow-deferred-import — PySide6 at module scope there.
    from .dictatepill import PillHost

    # allow-deferred-import — PySide6 at module scope there, the
    # screens' own contract.
    from .dictation import Dictation

    operator = conf.doc if conf is not None else {}
    dictation = Dictation(resolve(os.environ, operator), cache_dir())
    pills = PillHost(dictation, app)
    return dictation, pills


def seat_settings(tabs, dictation, conf, tree: dict):
    """The settings page under one landing's strip (#1214): the
    page as the fourth tab over the controller and the launch's
    resolved config (the merged keys it resolves over, the user
    file it writes, #1224), kept under ``tree["settings"]`` for
    the no-model click's opener to find."""
    # allow-deferred-import — the settings page carries the
    # screens' own contract: PySide6 at module scope, loaded only
    # on the window path after the guards.
    from .settingspage import SettingsPage

    page = SettingsPage(dictation, conf)
    tabs.addTab(page, SETTINGS_TAB_LABEL)
    tree["settings"] = page


def wire_tree(
    shell, tabs, secrets, bridge, connections, reconnect, unlock, tree
):
    """A landed tree's wires (#1009, #1152, #1147): the picker's
    menu hosts from the presenter's rows and its picks re-dial;
    the page's terminal-only mode asks the strip to hide its bar
    through this wire — the page's own hide ends the mode, so the
    listing and the other tabs never show under a hidden strip;
    the unlock follows the fresh tree, its outcome flashing on the
    listing and the offer of the daemon's locked rows going out at
    once; and the tree remembers its bridge and shell."""
    shell.listing.host_presets(connections.presets())
    shell.listing.connection_picked.connect(reconnect)
    shell.detail.chrome_hidden.connect(tabs.set_bar_hidden)
    unlock.retarget(bridge, shell.listing, secrets)
    offer = tree.get("onboarding")
    if offer is not None:
        offer(shell)
    tree["bridge"] = bridge
    tree["shell"] = shell


def offer_onboarding(window, connections, landing) -> None:
    """Open the onboarding window (#1457) over the main window:
    the modal flow the first run takes — a row per phase, the
    streamed lines, Resume from a refusal — and a successful
    run re-dials over the config it wrote: the managed alias
    the flow landed is the connection the fresh tree dials,
    exactly the pick the operator could make by hand. A run
    that ended any other way leaves the standing tree alone —
    the outage it showed stands, and the picker's menu entry
    stays as the route back in."""
    # allow-deferred-import — the dialog carries the screens'
    # own contract (PySide6 at module scope there); the window
    # path loads it here, and the CLI's parse path never does.
    from .onboarding import OnboardingDialog

    dialog = OnboardingDialog(window)
    try:
        dialog.exec()
        if dialog.succeeded:
            redial_managed(window, connections, landing)
    finally:
        # Repeated opens never accumulate dead dialogs: the
        # modal loop ends here and the dialog leaves with it
        # (the window's own close takes whatever stands).
        dialog.deleteLater()


def redial_managed(window, connections, landing) -> None:
    """The successful run's re-dial (#1457): the managed alias
    the client-config phase landed — the connection the fresh
    tree dials, exactly the pick the operator could make by
    hand. A config that landed no alias the menu can name (the
    phase's own kept-config arm) flashes the listing instead,
    the operator told to relaunch rather than left on a dead
    tree."""
    # allow-deferred-import — the managed alias the client-config
    # phase lands, from the phase package the window path owns.
    from ..hostsetup_macos import MANAGED_ALIAS

    for row in connections.presets():
        if row.name == MANAGED_ALIAS:
            landing.reconnect(row)
            return
    listing = landing.tree.get("shell")
    if listing is not None:
        listing.flash(
            "the setup finished, but the connection menu carries no "
            "msksd-vm entry to dial — relaunch the app"
        )


def seat_app_onboarding(window, conf, connections, landing, tree) -> None:
    """The onboarding hooks (#1457) on the one platform whose
    app owns the setup: the macOS app alone — every other
    platform's window keeps its listing plain."""
    if sys.platform == "darwin":
        seat_onboarding(window, conf, connections, landing, tree)


def seat_onboarding(window, conf, connections, landing, tree: dict) -> None:
    """The onboarding hooks the window path takes (#1457): the
    first unanswered refresh opens the flow when no finished
    install stands — the app opens so the refusal it may end in
    reads — and the picker's **Set up this Mac…** entry re-opens
    it any time after. The startup hook fires once per window;
    a finished install never sees it again while the daemon
    answers, the outage that breaks later answered by the menu
    entry alone.

    The wiring rides every landing: the opener lands in
    ``tree["onboarding"]`` and :func:`wire_tree` applies it to
    each fresh tree, so a re-dial's new listing carries the
    offer too. The dialog itself opens deferred — a
    zero-interval timer, never inside the failure's own
    emission — and one at a time: a modal loop that re-entered
    the emission would stack itself on every failure that
    landed inside it."""
    # allow-deferred-import — the timer the deferral arms; the
    # window path already loaded the binding (run's guards
    # answered absence).
    from PySide6 import QtCore

    # allow-deferred-import — Qt-free: the flow's own finished
    # question, read on the window path only.
    from ..hostsetup_macos import appflow

    opened: list[bool] = []
    standing: list[bool] = []

    def offer() -> None:
        if standing:
            return
        standing.append(True)
        try:
            offer_onboarding(window, connections, landing)
        finally:
            standing.clear()

    def on_outage() -> None:
        if opened:
            return
        opened.append(True)
        if appflow.finished():
            # A working install broke: the menu entry is the
            # route, never the auto-open.
            return
        if appflow.machine_configured() and not (
            appflow.state_stands_unfinished()
        ):
            # A machine that names a daemon — the CLI's own
            # install, an onboarding that wrote its config and
            # finished — keeps the main window plain (#1457's
            # present-config acceptance); the half-finished
            # state beside the config is the resume's own
            # marker, and it auto-opens.
            return
        # The timer is the window's own (#1457): scoped to the
        # parent, a destroyed window severs the pending open the
        # way every window-scoped callback is severed — a retired
        # tree's late outage cannot open a dialog over a window
        # that is gone.
        QtCore.QTimer.singleShot(0, window, offer)

    def wire(shell) -> None:
        shell.listing.daemon_outage.connect(on_outage)
        shell.listing.connection.setup_requested.connect(offer)

    tree["onboarding"] = wire


class Landing:
    """The window's content tree builder (#962, #1009): one call
    lands the shell under the strip — the bridge behind it, the
    Images and Secrets pages, the settings page (#1214) — and
    wires the tree (#1009, #1152, #1147). The first build and every
    re-dial share this one construction; the collaborators are the
    window's own, standing past the trees."""

    def __init__(
        self, window, app, conf, connections, unlock, dictation, tree
    ) -> None:
        self.window = window
        self.app = app
        self.conf = conf
        self.connections = connections
        self.unlock = unlock
        self.dictation = dictation
        self.tree = tree
        #: The re-dial's retargets (#976, #1006): each takes the
        #: fresh tree's hub — the zoom and the scheme pairing join
        #: once they stand.
        self.followers: list = []

    def reconnect(self, preset) -> None:
        """One pick's re-dial (#1009): the preset applies to the
        environment through the config layer's own resolution,
        the standing tree closes — its bridge stopped, its shell
        hub's terminals gone with the connection they belonged to
        — and a fresh tree lands over the picked values, the
        followers retargeted at the new hub. A pick the presenter
        refused (the file changed under the menu) re-dials
        nothing — the picker re-hosts on the standing truth
        instead."""
        if not self.connections.pick(preset):
            refuse_pick(
                self.tree["shell"].listing, self.connections, preset.name
            )
            return
        self.tree["bridge"].stop()
        self.tree["shell"].hub.shutdown()
        shell = self.land()
        for follow in self.followers:
            follow(shell.hub)

    def land(self):
        """Land one tree (#1009): the bridge started, the shell and
        its pages under the strip, the tree wired — the picker's
        picks re-dialing through :meth:`reconnect` — and the strip
        the window's central widget."""
        # allow-deferred-import — the bridge brings PySide6 with
        # it (module scope there); this module stays Qt-free at
        # parse time, so the import lands only on the window path.
        from .bridge import Bridge

        # allow-deferred-import — Qt-free: the asyncio events feed
        # riding the same window path.
        from .feed import EventsFeed

        # allow-deferred-import — the Images tab's cells (#964):
        # the channel URL, plain data beside the Qt-bearing tab.
        from .images.cells import channel_url

        # allow-deferred-import — the Images tab (#964) carries
        # the screens' contract: PySide6 at module scope, loaded
        # only on the window path.
        from .images.tab import ImagesTab

        # allow-deferred-import — the Secrets tab (#966) carries
        # the screens' contract: PySide6 at module scope, loaded
        # only on the window path.
        from .secrets.tab import SecretsTab

        # allow-deferred-import — the strip carries the screens'
        # own shape (#962): PySide6 at module scope there.
        from .tabs import IMAGES_LABEL, SECRETS_LABEL, MainTabs

        # allow-deferred-import — the screen module brings
        # PySide6 with it (module scope there, like the bridge);
        # the window path loads it after the guards.
        from .workspace.shell import WorkspaceShell

        conf = self.conf
        bridge = Bridge(GuiData(), feed_factory=EventsFeed)
        bridge.start()
        self.app.aboutToQuit.connect(bridge.stop)
        shell = WorkspaceShell(
            bridge,
            terminal_cmd=terminal_command(conf),
            dictation=self.dictation,
        )
        tabs = MainTabs(shell, bridge)
        tabs.addTab(
            ImagesTab(bridge, channel_url(conf), self.dictation), IMAGES_LABEL
        )
        secrets = SecretsTab(bridge, self.dictation)
        tabs.addTab(secrets, SECRETS_LABEL)
        seat_settings(tabs, self.dictation, conf, self.tree)
        self.window.setCentralWidget(tabs)
        wire_tree(
            shell,
            tabs,
            secrets,
            bridge,
            self.connections,
            self.reconnect,
            self.unlock,
            self.tree,
        )
        # The create dialog's key notice (#1240): the settings page
        # on Identity, through the landing — the one place that
        # holds the window and the tree together.
        shell.key_setup_requested.connect(
            lambda: open_identity_settings(
                self.window, self.tree, shell.listing
            )
        )
        return shell


def refuse_pick(listing, connections, name: str) -> None:
    """A refused connection pick (#1009): the refusal shows where
    every flash shows — the listing's own status line — and the
    picker re-hosts on the standing truth beside it."""
    listing.flash(f"the connection pick was refused — {name} did not resolve")
    listing.host_presets(connections.presets())


def show_settings_page(window, tree: dict, subtab: str = "dictation") -> None:
    """The settings page on the main window (#1214): whichever
    window's pill or dialog asked, the window comes forward, and the
    strip opens on the named subtab — the Dictation subtab for the
    no-model click's answer (the form with the Download button), the
    Identity subtab for the create dialog's key notice — not on the
    Connection subtab the strip starts on. A page without the
    subtab's opener shows on whatever it stands on."""
    page = tree.get("settings")
    if page is not None:
        window.centralWidget().setCurrentWidget(page)
        opener = getattr(page, f"show_{subtab}", None)
        if opener is not None:
            opener()
    window.showNormal()
    window.raise_()
    window.activateWindow()


def open_identity_settings(window, tree: dict, listing) -> None:
    """The create dialog's **Set up a key…** (#1240): the settings
    page on its Identity subtab. A launch with no file to write
    cannot save a key path, so the listing's status line says so
    and the page stays where it is — the dialog has closed either
    way."""
    page = tree.get("settings")
    if page is not None and not page.writable():
        listing.flash(NO_FILE_IDENTITY)
        return
    show_settings_page(window, tree, "identity")


def open_window(QtWidgets: ModuleType, conf=None) -> int:
    """Show the main-window shell and run the event loop.

    The instance check reuses an existing ``QApplication`` — the
    offscreen window test enters through :func:`run` and makes
    the first one; the reuse arc is pinned by the stub test. Qt
    wants one application per process. The window owns the
    bridge (phase 2 of #924): started with the window, stopped
    on close — ``aboutToQuit`` first, then the return path, both
    through the idempotent stop — and opens on the top-level
    tab strip (#962): the workspace screens (#939, #945) — the
    shell, the list and the detail page over one bridge — live
    under the Workspaces tab, the first of the strip the images
    and secrets tabs of phase 4.6 join. The bridge's answers
    land on the shell wherever the strip shows it, and the
    window carries the terminal font zoom (#976, #1425) and
    the desktop-scheme pairing (#1006): Ctrl+Plus/Minus and
    Ctrl+0 step the shell hub's terminals' faces wherever the
    focus stands, the chrome's font keeps the size the window
    opened with, and the desktop's color scheme paints the
    chrome's palette and the terminal grids together — light
    with light, dark with dark, switched live when the desktop
    switches. The window
    owns the unlock flow (#1147) the same way: one flow over
    the window's whole life, standing past the strip's swaps,
    offering the unlock at every landing — the prompt is the
    session's one, whichever tree asked it.
    """
    # The dictation's composition (#1214) lands before the first
    # tree: its Qt-free leaves and its two PySide6-bearing modules
    # import there, never here — this module stays Qt-free at
    # parse time, and the window path loads each piece once.
    # The style pin sits in the environment, before the
    # constructor: QApplication's own theme setup resolves the
    # session's style name (a Plasma portal answers "union"
    # there) and loads the named engine right there — a
    # setStyle after construction comes one plugin load too
    # late. A preset override is the user's own choice: both
    # this write and the setStyle below leave it standing.
    mine = os.environ.get("QT_STYLE_OVERRIDE") is None
    if mine:
        os.environ["QT_STYLE_OVERRIDE"] = FUSION_STYLE
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(
        sys.argv[:1]
    )
    if mine:
        app.setStyle(FUSION_STYLE)
    # allow-deferred-import — the terminal faces (#952) carry
    # the screens' contract: PySide6 at module scope there; the
    # chrome's anchor is the default those faces open at, read
    # here on the window path after the guards.
    from .terminal import fonts

    # The bundled faces sit in the database before the first
    # widget builds (#1211): a host with no fonts answers every
    # font request with the fallback face until they are seated,
    # and a tab bar sizes itself once and keeps that size. The
    # first terminal used to seat them, so the strips built before
    # it carried a bar 4 px shorter than every strip after it.
    fonts.register_faces()

    # The chrome's anchor sits on the application before the
    # first widget builds (#939, #1046, #1056): every screen the
    # window opens — the table, the button, the status line —
    # inherits the anchored size without a per-widget hand-tune.
    # The anchor is the terminal face's own default *in pixels*:
    # the face's 15pt rasterizes to 15 logical pixels where a
    # session answers 72 dpi (macOS) but 20 — a third larger —
    # at the 96 an X11 or Wayland session answers (#1056), so
    # the write converts the pixel anchor through the screen's
    # own dpi and the chrome opens at one size on every
    # platform, the platform's own font default (13pt on macOS,
    # 9–10pt on Linux) deciding nothing. A preset knob is the
    # operator's own choice and multiplies the anchor. The write
    # is absolute — a second open in one process writes the same
    # size again, never a scale compounded onto the standing
    # font.
    dpi = screen_dpi(app)
    font = app.font()
    font.setPointSizeF(
        chrome_pt(
            fonts.DEFAULT_PT * scale_from_env(FONT_SCALE_ENV, FONT_SCALE), dpi
        )
    )
    app.setFont(font)
    apply_identity(app)
    window = QtWidgets.QMainWindow()
    window.setWindowTitle(WINDOW_TITLE)
    # allow-deferred-import — the macOS menu bar (#1007) carries
    # the screens' own contract: PySide6 at module scope there,
    # loaded only on the window path after the guards.
    from .menubar import install_bar

    # The macOS menu bar (#1007): the platform's own bar, with
    # the two standard roles; the gate inside the module leaves
    # every other platform's window the shape it has.
    install_bar(window)
    # allow-deferred-import — the picker's presenter (#1009):
    # Qt-free, plain data over the client's own config layer.
    from .connection import Connections

    # The connection picker and its re-dial (#1009, phase 5):
    # the picker rides the listing's status row below the flash
    # line (the presenter feeds it), never a pane of its own,
    # and a pick rebuilds the window's whole content tree over
    # the picked values — the shell, the tabs, the bridge
    # behind them. The first build lands the same path a pick
    # re-runs, so the standing tree and every re-dial share one
    # construction (:class:`Landing`).
    connections = Connections(conf)
    # The dictation (#1214): one controller over the window's
    # whole life, standing past the strip's swaps the unlock
    # does — every pill on every window reads it, and each
    # landing's settings page writes its settings back into it.
    dictation, pills = compose_dictation(conf, app)
    app.aboutToQuit.connect(dictation.shutdown)
    app.aboutToQuit.connect(pills.remove)
    tree: dict = {}
    # The unlock flow (#1147): one per window, before the first
    # tree lands — each landing retargets it at its own bridge,
    # listing, and Secrets tab, and the offer stands from there.
    # allow-deferred-import — the unlock flow carries the screens'
    # own contract: PySide6 at module scope there, loaded only on
    # the window path after the guards.
    from .unlock import UnlockFlow

    unlock = UnlockFlow(window)
    # The no-model click (#1214) opens the settings page on the
    # main window, whichever window's pill was clicked.
    dictation.settings_requested.connect(
        lambda: show_settings_page(window, tree)
    )
    landing = Landing(window, app, conf, connections, unlock, dictation, tree)
    # The onboarding hooks (#1457) land in the tree before the
    # first landing builds it: the wiring rides every tree the
    # landing grows — the first and each re-dial's.
    seat_app_onboarding(window, conf, connections, landing, tree)
    shell = landing.land()
    # allow-deferred-import — the terminal zoom (#976, #1425)
    # carries the screen modules' own contract: PySide6 at
    # module scope there, loaded only on the window path.
    from .zoom import Zoom

    # The terminal font zoom (#976, #1425): Ctrl+Plus/Minus and
    # Ctrl+0 as application shortcuts, stepping every live
    # terminal's face the shell's hub owns — the keys answer
    # wherever the focus stands, and the chrome's application
    # font never moves. The zoom stands past the strip's swaps
    # (#1009): its retarget carries the operator's steps to
    # each re-dialed tree's hub.
    zoom = Zoom(shell.hub, window)
    # Every re-dial (#1009) retargets the zoom and the scheme
    # pairing at the fresh tree's hub.
    landing.followers.append(lambda hub: zoom.retarget(hub))
    # allow-deferred-import — the desktop-scheme pairing
    # (#1006) carries the screens' own contract: PySide6 at
    # module scope there, loaded only on the window path.
    from .scheme import Scheme

    # The desktop's scheme (#1006): the chrome's palette and
    # the terminal grids paint together from the desktop's
    # color scheme — one set for a light desktop, one for a
    # dark one — and a switch mid-session lands live. The
    # pairing stands past the strip's swaps (#1009): its
    # retarget carries the standing scheme to each re-dialed
    # tree's hub.
    scheme = Scheme(shell.hub, app)
    landing.followers.append(lambda hub: scheme.retarget(hub))
    # The opening geometry (#939): the last-closed rect wins —
    # a saved geometry the screens still show — and the fixed
    # 1280 by 720 is the first-open shape until a close
    # remembers one.
    if not restore_geometry(window):
        window.resize(DEFAULT_WIDTH, DEFAULT_HEIGHT)
    # allow-deferred-import — the opening settle carries PySide6
    # at module scope there, loaded only on the window path
    # after the guards.
    from .arrival import Settle

    # The opening settle: the content cleared before the show,
    # so the first frame draws the frame over a clear content
    # area, and the content shows once the window's first paint
    # pass stands and the bridge's first refreshes have landed
    # — once per window, not per re-dial.
    Settle(window.centralWidget(), tree["bridge"]).after_first_paint(window)
    window.show()
    # allow-deferred-import — the Ctrl-C wiring (#1037) carries
    # PySide6 at module scope there; the window path loads it
    # after the guards, the screens' own contract.
    from .interrupt import arm_sigint

    # The starting terminal's Ctrl-C (#1037): the wiring arms
    # before the loop. The settle lands after the close path's
    # own cleanup, the last step before the return, so a
    # repeated Ctrl-C cannot cut the bridge's stop or the
    # geometry save short of the end the first one asked for.
    settle = arm_sigint(app)
    code = app.exec()
    tree["bridge"].stop()
    dictation.shutdown()
    pills.remove()
    save_geometry(window)
    return settle(code)
