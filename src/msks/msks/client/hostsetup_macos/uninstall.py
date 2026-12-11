"""The app's uninstall (#1460): one reach, every item named first.

The Settings page's **Remove msks from this Mac…** button opens a
window that lists what the app created on the Mac — the msksd
VM, the login item, the app's files under the application-support
root, the terminal command's two shims, and (a checkbox, off by
default) the client config — naming each item's path and size
before anything is deleted. The VM's row carries the words the
typed-name confirmation gates: ``limactl delete -f`` takes the
VM's tree and every workspace's disk with it, so the workspace
files under the VM's home are lost. The CLI tool's ``--uninstall``
arm gains nothing new here; this module gives the app the same
reach without a terminal.

The removal is idempotent and continues past a failure: each
item lands with its outcome, a ``launchctl bootout`` with no
agent loaded is a skip (the tolerant probe the install path
already uses), and the closing summary lists what remains by
hand. What the app never created stays and is named: ``/opt/msks``
and the brew links of an earlier CLI install are the shell
install's (the CLI's own ``--uninstall`` removes them), a
foreign ``~/.local/bin/msks`` is kept, and the workspaces'
mounted folders under the home are never touched.
``msks.app`` itself stays — the window says the operator drags
it to the Trash to finish.

Qt-free by design, the onboarding flow's own shape: the window
module adapts the events to signals; the suite drives this
module over a fake runner and faked ground.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from ..volumes import human_bytes

# The config path comes through the package root (the declared
# facade): msks.client.config sits at the fan-in ceiling, and the
# root is the module every side of this package already reaches —
# the same relief the base vocabulary takes.
from . import agent, appflow, default_config_path, shims
from .base import VM_NAME, MacSetupError, Outcome, Runner, SetupCancelled
from .vm import delete_vm

#: The removal rows' names, in the order the window runs them:
#: the login item first (launchd must not stand over a VM the
#: removal is deleting), the VM, the terminal command, the app's
#: files, and the client config last — its checkbox off leaves it
#: standing.
LOGIN_ITEM = "Login item"
VM_ITEM = "The msksd VM"
COMMAND_ITEM = "Terminal command"
APP_FILES_ITEM = "The app's files"
CONFIG_ITEM = "Client config"

ITEM_NAMES = (
    LOGIN_ITEM,
    VM_ITEM,
    COMMAND_ITEM,
    APP_FILES_ITEM,
    CONFIG_ITEM,
)

#: The VM row's warning (#1460): the words the typed-name
#: confirmation stands on — the workspace disks go with the VM.
VM_WARNING = (
    "every workspace's disk goes with it: the workspace files "
    "under the VM's home are lost"
)


@dataclass(frozen=True)
class RemoveItem:
    """One item the window names before it deletes it (#1460):
    the paths it holds, whether anything stands at them, the
    bytes those paths sum to (0 when nothing stands), and the
    warning the row carries — the VM's disk-loss words, the
    kept-and-named word on a foreign shim."""

    name: str
    paths: tuple[Path, ...]
    present: bool
    size: int
    warning: str | None = None


@dataclass
class RemoveResult:
    """One removal's landing: the outcome the row paints and the
    note beside it — the removed paths, the skip's reason, or
    the failure's own by-hand word."""

    name: str
    outcome: Outcome
    note: str


def vm_dir() -> Path:
    """The VM's ground: ``~/.lima/msksd`` — the tree limactl's
    delete takes, every workspace's disk inside it."""
    return Path.home() / ".lima" / VM_NAME


def login_item_paths() -> tuple[Path, ...]:
    """The login item's files: the plist launchd loads and the
    log its program writes."""
    return (agent.AGENT_PLIST, agent.AGENT_LOG)


def shim_paths() -> tuple[Path, ...]:
    """The terminal command's two shims, in the commands' own
    order."""
    return tuple(shims.shim_path(command) for command in shims.SHIM_COMMANDS)


def config_paths() -> tuple[Path, ...]:
    """The client config's three files: the yaml a bare ``msks``
    resolves, the CA, and the bootstrap token."""
    return (Path(default_config_path()), agent.MAC_CA, agent.MAC_TOKEN)


def foreign_shims() -> list[Path]:
    """The shim paths a foreign file stands at — named in the
    window as kept, never removed."""
    return [
        path
        for path in shim_paths()
        if path.exists() and not shims.is_ours(path)
    ]


def tree_files(root: Path) -> Iterator[Path]:
    """Every file under the tree, the walk's own order — a
    missing root answers nothing, and a subdirectory the walk
    cannot read drops from the inventory the same way (the
    sizes are the advisory side of the window, never a
    refusal)."""
    for dirpath, _dirs, files in root.walk():
        for name in files:
            yield Path(dirpath) / name


def file_bytes(path: Path) -> int:
    """One file's own size. A best-effort probe: a stat that
    cannot read the path (a dangling symlink, a file an
    operator's rm took mid-dialog) answers nothing — the size is
    advisory in the window, never a refusal."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def tree_size(root: Path) -> int:
    """One tree's bytes: the files' own sizes summed, sparse
    disks counting their apparent size."""
    if root.is_file():
        return file_bytes(root)
    return sum(file_bytes(path) for path in tree_files(root))


def paths_size(paths: tuple[Path, ...] | list[Path]) -> int:
    """The bytes several paths sum to: each one's tree, the
    missing ones counting nothing."""
    return sum(tree_size(path) for path in paths)


def join_paths(paths: tuple[Path, ...] | list[Path]) -> str:
    """The paths as one line for the window's rows."""
    return ", ".join(str(path) for path in paths)


def item_line(item: RemoveItem) -> str:
    """One plan row's text: the name, the paths, the size where
    the item stands, and the absence word where it does not."""
    if not item.present:
        return f"{item.name} — {join_paths(item.paths)} (not present)"
    size = f" ({human_bytes(item.size)})" if item.size else ""
    return f"{item.name} — {join_paths(item.paths)}{size}"


def kept_lines() -> list[str]:
    """What every run ends by naming as staying (#1460): the
    shell install's own ground, the workspaces' mounted folders,
    and the app itself — each with its reason and, where one
    applies, the command that owns its removal."""
    return [
        "/opt/msks and the brew links of an earlier CLI install "
        "stay (the shell install's); msks-setup-macos-host "
        "--uninstall removes them",
        "the workspaces' mounted folders under your home stay, untouched",
        "msks.app stays; drag it to the Trash to finish",
    ]


def foreign_warning(foreign: list[Path]) -> str | None:
    """The shims' row's warning when a foreign file stands at a
    path: kept, never removed."""
    if not foreign:
        return None
    return (
        f"a foreign file stands at {join_paths(foreign)}; "
        "it is kept, never removed"
    )


def login_plan_item() -> RemoveItem:
    """The login item's plan row: its two files, their standing
    state, and their size."""
    paths = login_item_paths()
    return RemoveItem(
        LOGIN_ITEM,
        paths,
        any(path.exists() for path in paths),
        paths_size(paths),
    )


def vm_plan_item() -> RemoveItem:
    """The VM's plan row: its tree, its standing state, its size,
    and the disk-loss warning the typed-name confirmation stands
    on."""
    return RemoveItem(
        VM_ITEM,
        (vm_dir(),),
        vm_dir().exists(),
        tree_size(vm_dir()),
        VM_WARNING,
    )


def command_plan_item() -> RemoveItem:
    """The terminal command's plan row: the two shim paths, what
    stands at them, and the kept word when a foreign file holds
    one."""
    standing = [path for path in shim_paths() if path.exists()]
    return RemoveItem(
        COMMAND_ITEM,
        shim_paths(),
        bool(standing),
        paths_size(standing),
        foreign_warning(foreign_shims()),
    )


def app_files_plan_item() -> RemoveItem:
    """The app's files' plan row: the application-support tree,
    the app's own state."""
    root = appflow.app_support_root()
    return RemoveItem(APP_FILES_ITEM, (root,), root.exists(), tree_size(root))


def config_plan_item() -> RemoveItem:
    """The client config's plan row: the yaml, the CA, and the
    token."""
    paths = config_paths()
    return RemoveItem(
        CONFIG_ITEM,
        paths,
        any(path.exists() for path in paths),
        paths_size(paths),
    )


def plan() -> list[RemoveItem]:
    """The inventory the confirmation window lists (#1460):
    every item with its paths, its standing state, and its size
    where known — named before anything is deleted."""
    return [
        login_plan_item(),
        vm_plan_item(),
        command_plan_item(),
        app_files_plan_item(),
        config_plan_item(),
    ]


def standing_paths(paths: tuple[Path, ...]) -> list[Path]:
    """The paths anything stands at."""
    return [path for path in paths if path.exists()]


def sweep_shims() -> tuple[list[Path], list[Path]]:
    """The shims' sweep: every path with a file standing, ours
    unlinked, a foreign file kept where it stands."""
    removed: list[Path] = []
    foreign: list[Path] = []
    for path in shim_paths():
        if not path.exists():
            continue
        if shims.is_ours(path):
            path.unlink()
            removed.append(path)
        else:
            foreign.append(path)
    return removed, foreign


def shim_outcome(
    removed: list[Path], foreign: list[Path]
) -> tuple[Outcome, str]:
    """The sweep's answer: what went and what stayed, in the
    row's own words — a foreign file alone stands the row down
    with its kept word."""
    if removed and foreign:
        return Outcome.DONE, (
            f"removed {join_paths(removed)}; kept the foreign "
            f"{join_paths(foreign)}"
        )
    if removed:
        return Outcome.DONE, f"removed {join_paths(removed)}"
    if foreign:
        return Outcome.SKIPPED, (
            f"kept the foreign {join_paths(foreign)}; the "
            "command stays whatever it is"
        )
    return Outcome.SKIPPED, "no terminal command stands"


def unlink_all(paths: list[Path]) -> None:
    """Every path unlinked; a refusal the caller names."""
    for path in paths:
        path.unlink()


def empty_the_parents(paths: tuple[Path, ...]) -> None:
    """The directories the removal emptied: each parent removed
    when it holds nothing else. A directory that stays — its
    other files, its permissions — is the result note's own
    word, never a failure here."""
    for parent in {path.parent for path in paths}:
        try:
            parent.rmdir()
        except OSError:
            pass  # the note names what stayed


def config_refusal(stood: list[Path], exc: OSError) -> tuple[Outcome, str]:
    """The config arm's refusal: the paths that still stand, as
    the by-hand word."""
    return Outcome.FAILED, (
        f"could not remove the client config ({exc}); remove "
        f"{join_paths([path for path in stood if path.exists()])} by hand"
    )


def config_result_note(stood: list[Path], paths: tuple[Path, ...]) -> str:
    """The config arm's landing note: the removed files, and any
    parent directory that stayed because it holds other
    files."""
    note = f"removed {join_paths(stood)}"
    left = [
        parent for parent in {path.parent for path in paths} if parent.exists()
    ]
    if left:
        note += f"; {join_paths(left)} holds other files and stays"
    return note


def stopped_line(stopped: str | None) -> list[str]:
    """The stopped item's own line — the close that cancelled the
    run mid-flight."""
    if stopped is None:
        return []
    return [f"the removal stopped at {stopped}; open it again to finish"]


def failure_lines(failures: list[RemoveResult]) -> list[str]:
    """The failed items' by-hand lines: each name with the note
    that says what remains to remove."""
    return [f"{result.name} remains: {result.note}" for result in failures]


def config_stay_line(remove_config: bool) -> list[str]:
    """The config's standing line when the checkbox left it —
    the CLI on this Mac may still use the tree."""
    if remove_config or not any(path.exists() for path in config_paths()):
        return []
    return [
        "the client config under "
        f"{Path(default_config_path()).parent} stays (the checkbox "
        "was off); remove it by hand when you want it gone"
    ]


class RemoveEvents:
    """What the flow tells its caller as it runs — the window's
    Qt signals adapt these; the suite's recorder answers them.

    The lines a removal emits arrive as they happen, so the
    minutes-long VM deletion shows it is alive."""

    def item_started(self, name: str) -> None:
        """One removal began."""

    def item_done(self, name: str, outcome: Outcome, note: str) -> None:
        """One removal landed: its outcome and its note — the
        row's own line, the refusal's by-hand word on a
        failure."""

    def line(self, text: str) -> None:
        """One progress line from the running removal — the
        spawned limactl's own output."""

    def flow_finished(self, ok: bool, summary: str) -> None:
        """The flow ended: no item failed, or the summary names
        what remains by hand."""


class UninstallFlow:
    """The removal flow over the app's own runner: the items in
    the window's row order, each a callable answering its outcome
    and note. The caller supplies the events sink; the
    client-config item reads the checkbox the window set on
    ``remove_config`` before the thread starts."""

    def __init__(
        self,
        *,
        runner: Runner | None = None,
        remove_config: bool = False,
    ) -> None:
        #: The runner the VM's deletion runs through: the
        #: bundle's own limactl (#1456) — PATH's own outside a
        #: bundle, the CLI's own way.
        self.runner = runner or Runner(limactl=appflow.bundled_limactl())
        #: The client-config checkbox's state: off leaves the
        #: config standing (the CLI on this Mac may still use
        #: it).
        self.remove_config = remove_config
        #: Every item's landing, the run's own record — the
        #: summary reads it.
        self.results: list[RemoveResult] = []

    def plan(self) -> list[RemoveItem]:
        """The inventory the confirmation window lists: the
        module's own :func:`plan`."""
        return plan()

    def run(self, events) -> bool:
        """Drive the removals in order, telling the caller as
        each lands; the answer is whether every item finished. A
        failure never stops the run — the summary names what
        remains by hand — and a stop flag the runner answers
        mid-command cancels cleanly, the summary naming the item
        that stopped. The spawned limactl's output streams to the
        caller while it runs."""
        self.results = []
        steps = (
            (LOGIN_ITEM, self.remove_login_item),
            (VM_ITEM, self.remove_vm),
            (COMMAND_ITEM, self.remove_terminal_command),
            (APP_FILES_ITEM, self.remove_app_files),
            (CONFIG_ITEM, self.remove_client_config),
        )
        stopped: str | None = None
        self.runner.stream = events.line
        try:
            for name, step in steps:
                events.item_started(name)
                try:
                    outcome, note = step()
                except SetupCancelled:
                    stopped = name
                    break
                self.results.append(RemoveResult(name, outcome, note))
                events.item_done(name, outcome, note)
        finally:
            self.runner.stream = None
        ok = stopped is None and not self.failures()
        events.flow_finished(ok, self.summary(stopped))
        return ok

    def failures(self) -> list[RemoveResult]:
        """The items that refused — the summary's by-hand
        list."""
        return [
            result
            for result in self.results
            if result.outcome is Outcome.FAILED
        ]

    def summary(self, stopped: str | None = None) -> str:
        """The closing text: the stopped item's own line, each
        failed item's note as its by-hand word, the config's
        standing line when the checkbox left it, and the kept
        lines every run ends with."""
        return "\n".join(
            stopped_line(stopped)
            + failure_lines(self.failures())
            + config_stay_line(self.remove_config)
            + kept_lines()
        )

    # --- the items ------------------------------------------------------

    def remove_login_item(self) -> tuple[Outcome, str]:
        """The login item's removal: the agent booted out
        (tolerant of nothing being loaded — the state after a
        first install and after an uninstall alike), the plist
        unlinked, the log its program wrote unlinked with it.
        Nothing standing is the skip, never a failure."""
        paths = login_item_paths()
        stood = standing_paths(paths)
        if not stood:
            return Outcome.SKIPPED, "no login item stands"
        try:
            agent.remove_agent()
            agent.AGENT_LOG.unlink(missing_ok=True)
        except OSError as exc:
            return Outcome.FAILED, (
                f"could not remove the login item ({exc}); remove "
                f"{join_paths([path for path in stood if path.exists()])} "
                "by hand"
            )
        return Outcome.DONE, f"removed {join_paths(stood)}"

    def remove_vm(self) -> tuple[Outcome, str]:
        """The VM's removal: ``limactl delete -f`` through the
        runner — the bundle's own limactl when a bundle stands
        behind the flow. A bundled limactl that has gone missing
        is the app's own refusal (re-install the app, or the
        by-hand removal of ``~/.lima/msksd``); a limactl that
        answers nonzero, or one the host refuses to exec, is the
        runner's named refusal with the same by-hand word. No
        VM standing is the skip."""
        if not vm_dir().exists():
            return Outcome.SKIPPED, "no VM stands"
        limactl = self.runner.limactl
        if limactl is not None and not Path(limactl).is_file():
            return Outcome.FAILED, (
                f"the app's limactl at {limactl} is missing; "
                f"re-install the app and remove {vm_dir()} again, "
                "or remove it by hand"
            )
        try:
            delete_vm(self.runner, VM_NAME)
        except (MacSetupError, OSError) as exc:
            return Outcome.FAILED, (
                f"{exc}; the VM's files live under {vm_dir()} — "
                "remove them by hand"
            )
        return (
            Outcome.DONE,
            f"removed {vm_dir()}, every workspace's disk with it",
        )

    def remove_terminal_command(self) -> tuple[Outcome, str]:
        """The terminal command's removal: only the two shims
        carrying the app's mark — a foreign file at a path is
        kept and named, never removed. Nothing of the app's
        standing is the skip; a foreign file alone stands the row
        down with its kept word."""
        try:
            removed, foreign = sweep_shims()
        except OSError as exc:
            return Outcome.FAILED, (
                f"could not remove the shims ({exc}); remove them by hand"
            )
        return shim_outcome(removed, foreign)

    def remove_app_files(self) -> tuple[Outcome, str]:
        """The app's own state tree: the onboarding record and
        everything else under the application-support root —
        the app's alone, removed whole."""
        root = appflow.app_support_root()
        if not root.exists():
            return Outcome.SKIPPED, "no app files stand"
        try:
            shutil.rmtree(root)
        except OSError as exc:
            return Outcome.FAILED, (
                f"could not remove {root} ({exc}); remove it by hand"
            )
        return Outcome.DONE, f"removed {root}"

    def remove_client_config(self) -> tuple[Outcome, str]:
        """The client config's removal (the checkbox's own arm):
        the yaml, the CA, and the token unlinked, the directory
        removed with them when it holds nothing else — a file
        the app never wrote stays and is named. The checkbox off
        is the skip, its note naming the standing config."""
        if not self.remove_config:
            return Outcome.SKIPPED, "the checkbox was off; it stays"
        paths = config_paths()
        stood = standing_paths(paths)
        if not stood:
            return Outcome.SKIPPED, "no client config stands"
        try:
            unlink_all(stood)
        except OSError as exc:
            return config_refusal(stood, exc)
        empty_the_parents(paths)
        return Outcome.DONE, config_result_note(stood, paths)
