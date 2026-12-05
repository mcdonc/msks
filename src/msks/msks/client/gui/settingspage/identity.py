"""The Identity subtab (#1234): the operator's ssh key files. The
identity file is the private half, read in place: ``msks create``
derives the public half from it and copies nothing. The public key
file is the half a bare create plants instead, the form for a key
kept encrypted or held by a hardware token. Both carry **Browse…**
buttons beside their fields (the platform's own picker,
:func:`msks.client.gui.settingspage.fields.pick_file`); a path types
free as well.

The identity file's row carries a second button, **Create new
key…** (#1240): a client with no key anywhere gets one without
leaving the GUI. It opens a save dialog on a path nothing stands at, runs
``ssh-keygen`` there for an ed25519 key with no passphrase, and
fills the identity file field and its ``.pub`` into the public key
file field. **Apply** saves the pair like any other edit. The
button never overwrites: a path whose file or ``.pub`` already
stands refuses and points at **Browse…**. The
panel's note then says what was made and how a passphrase can be
added later. msks still mints nothing of its own (#486): the key is
the operator's, in the operator's ``~/.ssh``, under a name they
chose.

This module imports PySide6 at module scope, the screens' own
contract: nothing imports it at CLI parse time (#927).
"""

from __future__ import annotations

import itertools
import subprocess
from pathlib import Path

from PySide6 import QtWidgets

from ..dictatekeys import DictateSettings
from .fields import BROWSE, Panel
from .vocabulary import IDENTITY_LABEL, pin_notice

#: The create button's label.
CREATE_NEW = "Create new key…"

#: The key **Create new key…** makes: ssh-keygen's ed25519, the
#: type every image's sshd takes, with no passphrase so the identity
#: file alone serves the create and the shells. ssh-keygen writes its
#: own comment (``user@host``).
KEY_TYPE = "ed25519"

#: The save dialog's title.
SAVE_TITLE = "Create a new ssh key"

#: What the note says after a key is made: the path, the type, the
#: two fields Apply saves, and the way a passphrase joins later — an
#: encrypted key is one msks cannot read, so the create then plants
#: the public key file, which already points at the ``.pub``.
CREATED_NOTE = (
    "Created an %s key at %s, without a passphrase. Apply saves it "
    "as the identity file and its .pub as the public key file. To "
    "add a passphrase later, run ssh-keygen -p -f %s and ssh-add "
    "the key: msks cannot read an encrypted identity file, and the "
    "create then plants the public key file."
)

#: The never-overwrite refusals: the file stands, or its ``.pub``
#: does. The first points at **Browse…**, the standing key being the
#: one to use.
EXISTS = "%s already exists: pick it with Browse… instead"
PUB_EXISTS = "%s.pub already exists: choose another name"

#: ssh-keygen's own failure: its stderr when it gave any, the
#: exception's text otherwise.
KEYGEN_FAILED = "ssh-keygen failed: %s"

#: The refusal when a shell export pins either key file (#1240): the
#: pair is the unit a save writes, and a pinned field's edit is
#: dropped, so the new key would be saved as one half and never
#: planted. The pin notices name the variables; the way out is the
#: variable itself.
PINNED_NOTE = (
    "A new key cannot be saved: %s Point the variable at a key instead."
)


def stands_free(path: Path) -> bool:
    """Whether nothing stands at *path* or at its ``.pub``: the
    save dialog's opening pick and the never-overwrite rule's
    test."""
    return not path.exists() and not Path(f"{path}.pub").exists()


def unused_key_path() -> Path:
    """The save dialog's opening path: the first name under
    ``~/.ssh`` whose file and ``.pub`` both stand free —
    ``id_ed25519`` on a fresh account, ``id_ed25519_msks`` beside a
    standing key, then a numbered one."""
    ssh = Path.home() / ".ssh"
    names = itertools.chain(
        ("id_ed25519", "id_ed25519_msks"),
        (f"id_ed25519_msks{n}" for n in itertools.count(2)),
    )
    return next(ssh / name for name in names if stands_free(ssh / name))


def pick_new_file(parent, start: str) -> str:  # pragma: no cover
    """One path for a new file: the platform's save dialog over
    *parent*, opened on *start*, without the platform's own
    overwrite question (the button refuses an existing path itself,
    with its own line). An empty string for a cancelled dialog. The
    platform's modal dialog is the suite's fake, as ``pick_file``'s
    is."""
    path, _filter = QtWidgets.QFileDialog.getSaveFileName(
        parent,
        SAVE_TITLE,
        start,
        options=QtWidgets.QFileDialog.Option.DontConfirmOverwrite,
    )
    return path


def run_keygen(args: list[str]) -> None:  # pragma: no cover
    """``ssh-keygen`` over *args*: a nonzero exit raises, with
    stderr captured for the caller's line, and no stdin to read
    (a GUI process inherits none worth typing into, and ssh-keygen
    asks before overwriting a file that appeared since the check).
    The suite's fake."""
    subprocess.run(
        args,
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )


def standing_refusal(path: Path) -> str | None:
    """The never-overwrite rule's line for *path*: the file stands, or
    its ``.pub`` does — the standing key is the operator's to pick
    with **Browse…**, not to replace. None when both are free."""
    if path.exists():
        return EXISTS % path
    if Path(f"{path}.pub").exists():
        return PUB_EXISTS % path
    return None


def keygen_argv(path: Path) -> list[str]:
    """ssh-keygen's invocation: the quiet ed25519 key at *path*, the
    empty passphrase as ``-N ""``, ssh-keygen's own comment."""
    return [
        "ssh-keygen",
        "-q",
        "-t",
        KEY_TYPE,
        "-N",
        "",
        "-f",
        str(path),
    ]


def generate_key(path: Path) -> str | None:
    """Make the key at *path*: ``ssh-keygen`` for an ed25519 key with
    no passphrase, the parent directory made first (``~/.ssh`` on a
    fresh account, 0700). None when the key stands; the refusal's
    line when the path or its ``.pub`` already exists — the button
    never overwrites — or when ``ssh-keygen`` fails."""
    refused = standing_refusal(path)
    if refused is not None:
        return refused
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_keygen(keygen_argv(path))
    except OSError as exc:
        return f"cannot make the key: {exc}"
    except subprocess.SubprocessError as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        return KEYGEN_FAILED % detail.strip()
    return None


def beside(*buttons: QtWidgets.QPushButton) -> QtWidgets.QWidget:
    """One row's side widget holding several buttons: the panel
    darkens the one container under a pin, so every button goes with
    its field."""
    box = QtWidgets.QWidget(buttons[0].parentWidget())
    line = QtWidgets.QHBoxLayout(box)
    line.setContentsMargins(0, 0, 0, 0)
    for button in buttons:
        line.addWidget(button)
    return box


class IdentityPanel(Panel):
    """The Identity subtab (#1234): the identity file and the public
    key file, each with a file picker, and the identity file's
    **Create new key…** beside its Browse… button."""

    def __init__(self, page, parent=None) -> None:
        super().__init__(page, IDENTITY_LABEL, parent)
        field = QtWidgets.QLineEdit(self)
        browse = QtWidgets.QPushButton(BROWSE, self)
        browse.setObjectName("browse-identity_file")
        browse.clicked.connect(lambda: self.browse("file", field))
        create = QtWidgets.QPushButton(CREATE_NEW, self)
        create.setObjectName("new-identity_file")
        create.clicked.connect(self.create_key)
        self.row("identity_file", field, beside(browse, create))
        self.text("pubkey_file", browse="file")
        self.load()

    def load(self, settings: DictateSettings | None = None) -> None:
        """The seed, then the key note cleared: it described a key
        made since the last seed, and the reseed is the page's own
        answer (the save's flash lands beside it). A launch with no
        file writes its own note back after every seed."""
        super().load(settings)
        self.note.setText("")
        self.note.setVisible(False)

    def create_key(self) -> None:
        """The **Create new key…** click: the save dialog on a free
        path, the key made there, the path in the identity file field
        and its ``.pub`` in the public key file field (edits like
        typed ones — **Apply** saves them), and the note saying what
        was made. Both fields change so a stale public key file cannot
        keep winning the create over the new key. A shell export
        pinning either key refuses before the save dialog opens: a
        pinned field's edit is dropped, so the pair could not be
        saved whole. A cancelled dialog changes nothing; a refused
        path or a failed ``ssh-keygen`` is the note's line and the
        fields stand."""
        pinned = self.pinned_refusal()
        if pinned is not None:
            self.show_note(pinned)
            return
        chosen = pick_new_file(self, str(unused_key_path()))
        if not chosen:
            return
        path = Path(chosen).expanduser()
        refused = generate_key(path)
        if refused is not None:
            self.show_note(refused)
            return
        self.write("identity_file", str(path))
        self.write("pubkey_file", f"{path}.pub")
        self.show_note(CREATED_NOTE % (KEY_TYPE, path, path))

    def pinned_refusal(self) -> str | None:
        """The refusal when a shell export pins either key file: the
        pair is what Apply writes, and a pinned field's edit is
        dropped, so the new key could not be saved whole. None when
        both fields are free."""
        pinned = [key for key in self.fields if key in self.page.pinned]
        if not pinned:
            return None
        return PINNED_NOTE % " ".join(pin_notice(key) for key in pinned)

    def show_note(self, text: str) -> None:
        """The panel's note standing with *text*."""
        self.note.setText(text)
        self.note.setVisible(True)
