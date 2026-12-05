"""The settings page's suite (#1226): the subtab strip over every
client ``msks.yaml`` key — the partition, the seed from the merged
document, the edits Apply writes (a field the operator leaves alone
stays out of the file, a cleared field unsets its key, a pinned key
is left to the variable), the Connection subtab's ``daemons:``
editor over the in-place alias merge, the session-only apply, the
arrows across the strip, and the vocabulary's resolution. The
dictation subtab's own suite stays in ``test_gui_dictatepill``.
Offscreen, over the controller's recorded seams, with the client's
variables blanked so no shell export pins a field."""

from __future__ import annotations

import json
import os
import textwrap

import httpx
import pytest
from msks.client.data import RestFailure
from msks.client.gui.settingspage.vocabulary import (
    FILES_LABEL,
    IDENTITY_LABEL,
    SCREENSHOT_LABEL,
    SHELL_LABEL,
    SUBTAB_LABELS,
    TIPS,
    VARIABLES,
    display_value,
    effective,
    pinned_keys,
)
from test_client_config import CLIENT_VARS
from test_gui_dictatepill import (
    controller,
    file_doc,
    launched,
    spin,
    user_file,
)
from test_gui_dictatepill import (
    qt as qt,
)
from test_gui_tabs import press

USER_TEXT = textwrap.dedent(
    """\
    # mine
    cache_dir: /user-cache
    # the launcher
    terminal_open_cmd:
      - konsole
      - -e
    ssh_options: -A -o ServerAliveInterval=30
    screenshot_port: 8662
    """
)

SYSTEM = textwrap.dedent(
    """\
    # the host's file
    cafile: /etc/msks/hv-1-ca.pem
    cache_dir: /sys-cache
    daemons:
      host:
        url: https://host:8660
      lab:
        url: https://lab:8660
    """
)

ALIASES_TEXT = textwrap.dedent(
    """\
    url: https://127.0.0.1:8660

    # my daemons
    daemons:
      # the lab
      lab:
        url: https://my-lab:8660
        token_file: ~/lab.token
      dev:
        socket: /run/user/1000/msks/msksd.sock
    """
)

#: A stock install's file (#1229), the shape
#: ``msks-setup-macos-host`` writes: the ``msksd-vm`` alias carries
#: the URL, the token file, and the CA file, ``active_daemon``
#: names it, and the identity pair stands as the two global keys
#: (the tool leaves them commented; the issue's reporter had them
#: live). The five keys bootstrap materializes into the
#: environment.
STOCK = textwrap.dedent(
    """\
    daemons:
      msksd-vm:
        url: https://127.0.0.1:8660
        token_file: {token}
        cafile: ~/.config/msks/msksd-vm-ca.pem
    active_daemon: msksd-vm
    identity_file: ~/.ssh/id_ed25519
    pubkey_file: ~/.ssh/id_ed25519.pub
    """
)


def bootstrapped(qt, text: str):
    """A launch the way ``msks gui`` gets one (#1229): the file
    resolved, then the file-derived winners materialized into the
    environment — what the window's children inherit, and what a
    pin read off the raw environment would mistake for an export."""
    from msks.client.config import apply as apply_config

    conf = launched(qt, text=text)
    apply_config(conf)
    return conf


@pytest.fixture(autouse=True)
def client_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every variable the page reads blanked: a devenv shell
    exports ``MSKSC_CACHE_DIR`` and ``MSKSC_IDENTITY_FILE``, a
    pinned field would make the suite read the host's shell, and
    an exact ``page.pinned`` reads a host's ``MSKSC_DICTATE_*``
    export too."""
    for var in (*CLIENT_VARS, *VARIABLES.values()):
        monkeypatch.setenv(var, "")


def system_file(qt, text: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The system file under the temporary tree, pointed at by the
    relocation variable; the next launch reads it under the user
    file."""
    path = qt.tmp / "system" / "msks.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    monkeypatch.setenv("MSKSC_SYSTEM_CONFIG", str(path))


def window_over(qt, page):
    """The page shown in a real offscreen window, kept alive for the
    test's span — the shape a focus test reads."""
    from PySide6 import QtWidgets

    window = QtWidgets.QMainWindow()
    window.setCentralWidget(page)
    window.show()
    qt.keep.append(window)
    return window


def page_over(qt, conf=None, **seams):
    """A settings page over a real controller and a resolved
    launch, with the seams passed through."""
    from msks.client.gui.settingspage import SettingsPage

    conf = launched(qt) if conf is None else conf
    held, _fake = controller(qt, conf.doc)
    return SettingsPage(held, conf, **seams), held


def field(page, panel: str, key: str):
    """One panel's field by key."""
    return getattr(page, panel).fields[key]


def test_every_key_has_a_field_and_the_strip_partitions_them(qt) -> None:
    """The partition (#1226, #1234): the strip carries the six
    subtabs in order, every scalar key the file accepts sits on
    exactly one panel, the groups are the chapter's, and every field
    and label carries its description."""
    from msks.client.config_keys import GLOBAL_ENV_VARS

    page, _held = page_over(qt)
    assert [page.bar.tabText(i) for i in range(page.bar.count())] == list(
        SUBTAB_LABELS
    )
    assert set(page.connection.fields) == {
        "url",
        "socket",
        "token_file",
        "cafile",
        "expected_image",
        "active_daemon",
    }
    assert set(page.files.fields) == {
        "cache_dir",
        "state_dir",
        "image_manifest_url",
    }
    assert set(page.identity.fields) == {
        "identity_file",
        "pubkey_file",
    }
    assert set(page.shell.fields) == {
        "terminal_open_cmd",
        "ssh_options",
    }
    assert set(page.screenshot.fields) == {
        "screenshot_command",
        "screenshot_port",
    }
    assert set(page.dictate.fields) == {
        "dictate_model",
        "dictate_device",
        "dictate_prompt",
    }
    every = set()
    for panel in page.panels:
        for key, widget in panel.fields.items():
            every.add(key)
            assert widget.toolTip() == TIPS[key]
            assert len(TIPS[key]) > 60  # a description, not a label
            assert panel.labels[key].toolTip() == TIPS[key]
    assert every == {
        *GLOBAL_ENV_VARS,
        "terminal_open_cmd",
        "ssh_options",
        "active_daemon",
    }


def test_the_key_files_stand_on_their_own_subtab(qt, monkeypatch) -> None:
    """The Identity subtab (#1234): the strip carries it right after
    Files, it holds the two key files with their Browse buttons
    alone, and Files holds the three paths. Down from the strip
    enters the identity file; a pinned identity file is no tab stop,
    so Down lands on the public key file, whose Up returns to the
    strip."""
    page, _held = page_over(qt)
    window = window_over(qt, page)
    spin(qt, 20)
    files = SUBTAB_LABELS.index(FILES_LABEL)
    identity = SUBTAB_LABELS.index(IDENTITY_LABEL)
    assert identity == files + 1
    assert list(page.identity.fields) == ["identity_file", "pubkey_file"]
    assert list(page.identity.sides) == ["identity_file", "pubkey_file"]
    assert list(page.files.fields) == [
        "cache_dir",
        "state_dir",
        "image_manifest_url",
    ]
    page.bar.setCurrentIndex(identity)
    press(qt, page.bar, qt.QtCore.Qt.Key.Key_Down)
    assert window.focusWidget() is field(page, "identity", "identity_file")
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", "/env-key")
    page.load()
    assert field(page, "identity", "identity_file").isEnabled() is False
    page.bar.setFocus()
    press(qt, page.bar, qt.QtCore.Qt.Key.Key_Down)
    assert window.focusWidget() is field(page, "identity", "pubkey_file")
    press(qt, window.focusWidget(), qt.QtCore.Qt.Key.Key_Up)
    assert window.focusWidget() is page.bar
    assert field(page, "identity", "identity_file").text() == "/env-key"
    assert page.identity.marks["identity_file"].text() == (
        "set by MSKSC_IDENTITY_FILE"
    )


def test_the_panels_seed_from_the_document_and_write_the_edits_alone(
    qt,
) -> None:
    """The seed and the save (#1226): a list-form command shows its
    string form, a port its digits; Apply writes the fields that
    moved and nothing else — the list form the operator left alone
    stays a list, byte for byte, and the comments stay."""
    page, _held = page_over(qt, launched(qt, text=USER_TEXT))
    assert field(page, "files", "cache_dir").text() == "/user-cache"
    assert field(page, "shell", "terminal_open_cmd").text() == "konsole -e"
    assert field(page, "shell", "ssh_options").text() == (
        "-A -o ServerAliveInterval=30"
    )
    assert field(page, "screenshot", "screenshot_port").text() == "8662"
    assert field(page, "screenshot", "screenshot_command").text() == ""
    assert not page.apply_button.isEnabled()
    field(page, "files", "cache_dir").setText("/elsewhere")
    field(page, "screenshot", "screenshot_port").setText("8700")
    assert page.file_edits() == (
        {"cache_dir": "/elsewhere", "screenshot_port": 8700},
        {},
    )
    page.apply()
    assert page.status.text() == "saved to msks.yaml"
    text = user_file(qt).read_text()
    assert text == textwrap.dedent(
        """\
        # mine
        cache_dir: /elsewhere
        # the launcher
        terminal_open_cmd:
          - konsole
          - -e
        ssh_options: -A -o ServerAliveInterval=30
        screenshot_port: 8700
        """
    )
    assert file_doc(qt)["terminal_open_cmd"] == ["konsole", "-e"]
    assert not page.dirty and not page.apply_button.isEnabled()


def test_a_cleared_field_unsets_its_key_and_the_system_file_applies_again(
    qt, monkeypatch
) -> None:
    """The unset path (#1226): the user file's value clears, Apply
    deletes the key, and the system file's value under it shows and
    applies again. A key only the system file carries shows its
    value and stays out of the user file: an inherited value stays
    inherited through a save of other fields."""
    system_file(qt, SYSTEM, monkeypatch)
    page, _held = page_over(qt, launched(qt, text="cache_dir: /user-cache\n"))
    assert field(page, "files", "cache_dir").text() == "/user-cache"
    assert (
        field(page, "connection", "cafile").text() == "/etc/msks/hv-1-ca.pem"
    )
    field(page, "files", "cache_dir").setText("")
    field(page, "files", "state_dir").setText("/state")
    assert page.file_edits() == (
        {"cache_dir": None, "state_dir": "/state"},
        {},
    )
    page.apply()
    assert file_doc(qt) == {"state_dir": "/state"}
    assert page.operator["cache_dir"] == "/sys-cache"
    assert field(page, "files", "cache_dir").text() == "/sys-cache"
    assert "cafile" not in file_doc(qt)
    # Clearing the inherited value is no edit in the file: the key is
    # absent already, and the system file's value stands.
    field(page, "files", "cache_dir").setText("")
    page.apply()
    assert file_doc(qt) == {"state_dir": "/state"}
    assert field(page, "files", "cache_dir").text() == "/sys-cache"


def test_a_pinned_key_reads_read_only_on_its_subtab_and_apply_leaves_it(
    qt, monkeypatch
) -> None:
    """A key a variable pins (#1214, #1226): its field shows the
    variable's value, stands read-only with the notice on the field
    and its label, the panel's note names the variable, and Apply
    leaves the key out of the file — on every subtab alike."""
    monkeypatch.setenv("MSKSC_CACHE_DIR", "/env-cache")
    monkeypatch.setenv("MSKSC_SSH_OPTIONS", "-o Pin=yes")
    monkeypatch.setenv("MSKSC_SCREENSHOT_PORT", "9999")
    monkeypatch.setenv("MSKSC_SCREENSHOT_COMMAND", "  ")  # blank: unset
    page, _held = page_over(qt, launched(qt))
    for panel, key, value in (
        ("files", "cache_dir", "/env-cache"),
        ("shell", "ssh_options", "-o Pin=yes"),
        ("screenshot", "screenshot_port", "9999"),
    ):
        widget = field(page, panel, key)
        assert widget.text() == value
        assert widget.isEnabled() is False
        notice = (
            f"{page.variable_of(key)} pins this setting; "
            "the page cannot change it."
        )
        assert widget.toolTip().endswith(notice)
        assert widget.toolTip().startswith(TIPS[key])
        assert getattr(page, panel).labels[key].toolTip() == widget.toolTip()
    # The pin's mark stands beside the pinned field alone (#1226):
    # the variable's name at the row's end, nothing under the form.
    assert page.files.marks["cache_dir"].text() == "set by MSKSC_CACHE_DIR"
    assert page.shell.marks["ssh_options"].text() == (
        "set by MSKSC_SSH_OPTIONS"
    )
    assert page.screenshot.marks["screenshot_port"].text() == (
        "set by MSKSC_SCREENSHOT_PORT"
    )
    assert page.files.marks["state_dir"].isHidden()
    assert page.screenshot.marks["screenshot_command"].isHidden()
    for panel in page.panels:
        assert panel.note.isHidden()
    assert page.connection.marks["url"].isHidden()
    assert field(page, "screenshot", "screenshot_command").isEnabled() is True
    field(page, "files", "cache_dir").setText("/typed-anyway")
    field(page, "shell", "terminal_open_cmd").setText("xterm -e")
    page.apply()
    doc = file_doc(qt)
    assert doc == {"terminal_open_cmd": ["xterm", "-e"]}
    assert field(page, "files", "cache_dir").text() == "/env-cache"


def stock_token(qt):
    """The stock alias's token file under the temporary tree, its
    path in the stock text."""
    token = qt.tmp / "dev.token"
    token.write_text("devtok\n")
    return token, STOCK.format(token=token)


def test_the_launchs_own_materialization_pins_nothing(qt) -> None:
    """The pins read the shell's exports alone (#1229): a launch
    over the stock file materializes its five keys into the
    environment (the token read from its file), exactly as a stock
    macOS install does with nothing exported, and the Settings tab
    pins nothing. The Identity fields read the two key paths, editable.
    The Connection globals hold the file's global keys, which the
    stock file leaves absent: they read blank and editable, the
    alias's own entry below carries the dial, and a note under the
    globals names it. The environment keeps the materialized
    values: the window's child processes still inherit the dial."""
    token, text = stock_token(qt)
    conf = bootstrapped(qt, text)
    assert sorted(k for k, v in conf.env_layer.items() if v) == [
        "MSKSC_CAFILE",
        "MSKSC_IDENTITY_FILE",
        "MSKSC_PUBKEY_FILE",
        "MSKSC_TOKEN",
        "MSKSC_URL",
    ]
    page, _held = page_over(qt, conf)
    assert page.pinned == frozenset()
    for key in ("url", "token_file", "cafile"):
        widget = field(page, "connection", key)
        assert widget.text() == ""
        assert widget.isEnabled() is True
        assert widget.toolTip() == TIPS[key]  # no pin notice
        assert page.connection.marks[key].isHidden()
    for key, value in (
        ("identity_file", "~/.ssh/id_ed25519"),
        ("pubkey_file", "~/.ssh/id_ed25519.pub"),
    ):
        widget = field(page, "identity", key)
        assert widget.text() == value
        assert widget.isEnabled() is True
        assert widget.toolTip() == TIPS[key]
        assert page.identity.marks[key].isHidden()
        assert page.identity.sides[key].isEnabled() is True
    # The dial stands in the alias's entry, and the note says so.
    assert page.connection.active.currentData() == "msksd-vm"
    assert page.connection.aliases.item(0).text() == (
        "msksd-vm — https://127.0.0.1:8660"
    )
    assert page.connection.address.text() == "https://127.0.0.1:8660"
    assert page.connection.token.text() == str(token)
    assert page.connection.ca.text() == "~/.config/msks/msksd-vm-ca.pem"
    assert page.connection.alias_note.text() == (
        "msksd-vm is the active alias. Its entry under Daemon aliases "
        "names the URL, Token file, and CA file a bare msks reads. "
        "Those fields above hold the keys for a launch with no "
        "active alias."
    )
    assert "devtok" not in page.connection.token.text()
    # The launch's materialization stands in the environment: the
    # subtraction is the page's snapshot alone.
    assert os.environ["MSKSC_URL"] == "https://127.0.0.1:8660"
    assert os.environ["MSKSC_TOKEN"] == "devtok"
    # An edit writes the file's key: nothing is left out as pinned,
    # and the alias's entry stays as the file holds it.
    field(page, "identity", "identity_file").setText("~/.ssh/other")
    page.apply()
    assert file_doc(qt)["identity_file"] == "~/.ssh/other"
    assert file_doc(qt)["daemons"] == {
        "msksd-vm": {
            "url": "https://127.0.0.1:8660",
            "token_file": str(token),
            "cafile": "~/.config/msks/msksd-vm-ca.pem",
        }
    }


def test_the_active_alias_note_follows_the_picker_and_the_entry(qt) -> None:
    """The note under the globals (#1229) reads the working state:
    no alias picked and no note, the entry's own keys named and
    only those (a socket entry, or one the operator cleared, names
    fewer), and the singular form for one key."""
    _token, text = stock_token(qt)
    page, _held = page_over(qt, bootstrapped(qt, text))
    note = page.connection.alias_note
    assert note.text().startswith("msksd-vm is the active alias.")
    page.connection.active.setCurrentIndex(0)  # (none)
    assert note.text() == ""
    page.connection.active.setCurrentIndex(1)
    assert "URL, Token file, and CA file" in note.text()
    page.connection.ca.setText("")
    assert "names the URL, and Token file a bare msks reads" in note.text()
    assert "Those fields above hold the keys" in note.text()
    page.connection.token.setText("")
    assert note.text() == (
        "msksd-vm is the active alias. Its entry under Daemon aliases "
        "names the URL a bare msks reads. That field above holds the "
        "key for a launch with no active alias."
    )
    page.connection.kind.setCurrentIndex(1)  # Socket: the url goes
    assert "names the Socket a bare msks reads" in note.text()
    page.connection.address.setText("")
    assert note.text() == ""
    # A revert reseeds the note with the picker: the seed's own
    # move dresses nothing, and the rebuild after it dresses all.
    page.connection.active.setCurrentIndex(0)
    page.revert()
    assert page.connection.active.currentData() == "msksd-vm"
    assert "URL, Token file, and CA file" in note.text()


def test_a_launch_without_a_file_shows_the_dial_it_runs_on(qt) -> None:
    """A launch with no file to write (#1229) makes no subtraction:
    ``--config=none --daemon <url>`` leaves the flagged dial in the
    snapshot, so the dark Connection globals show it, as they did
    before the pins read the launchless snapshot."""
    from msks.client import config as client_config

    conf = client_config.resolve(daemon="https://flagged:8660", config="none")
    client_config.apply(conf)
    page, _held = page_over(qt, conf)
    assert page.pinned == frozenset({"url"})
    assert field(page, "connection", "url").text() == "https://flagged:8660"
    assert field(page, "connection", "url").isEnabled() is False
    assert page.connection.note.isHidden() is False


def test_an_export_over_a_materialized_launch_still_pins(
    qt, monkeypatch
) -> None:
    """The subtraction takes only what the launch left standing
    (#1229): a variable the file never provided is the shell's own
    export and pins, and so is one the shell set to a value other
    than the materialized one. A page with no config subtracts
    nothing."""
    token, text = stock_token(qt)
    conf = bootstrapped(qt, text)
    monkeypatch.setenv("MSKSC_STATE_DIR", "/env-state")
    monkeypatch.setenv("MSKSC_CAFILE", "/shell-ca.pem")  # not the file's
    page, _held = page_over(qt, conf)
    assert page.pinned == frozenset({"state_dir", "cafile"})
    assert page.exports["MSKSC_CAFILE"] == "/shell-ca.pem"
    assert page.exports["MSKSC_URL"] == ""  # the launch's, subtracted
    assert page.exports["MSKSC_STATE_DIR"] == "/env-state"
    assert field(page, "connection", "cafile").text() == "/shell-ca.pem"
    assert field(page, "connection", "cafile").isEnabled() is False
    assert field(page, "files", "state_dir").text() == "/env-state"
    assert field(page, "files", "state_dir").isEnabled() is False
    assert field(page, "connection", "url").isEnabled() is True
    monkeypatch.setenv("MSKSC_URL", "https://shell:8660")
    page.load()
    assert "url" in page.pinned
    assert field(page, "connection", "url").text() == "https://shell:8660"
    # No conf at all: the suite's form, nothing to subtract.
    from msks.client.gui.settingspage import SettingsPage

    bare = SettingsPage(_held, None)
    assert bare.exports["MSKSC_URL"] == "https://shell:8660"


def test_the_dirty_flag_marks_the_edited_subtab(qt) -> None:
    """The marker (#1226): the subtab holding a changed field wears
    the marker from the first change to the settle, the other tabs
    stay plain, and Apply clears every marker with the dirty flag."""
    page, _held = page_over(qt, launched(qt))
    assert [page.bar.tabText(i) for i in range(page.bar.count())] == list(
        SUBTAB_LABELS
    )
    field(page, "shell", "terminal_open_cmd").setText("xterm -e")
    assert page.dirty and page.apply_button.isEnabled()
    assert page.bar.tabText(SUBTAB_LABELS.index(SHELL_LABEL)) == (
        "* Terminal and ssh"
    )
    assert page.bar.tabText(0) == "Connection"
    field(page, "screenshot", "screenshot_command").setText(
        "import -window root"
    )
    assert (
        page.bar.tabText(SUBTAB_LABELS.index(SCREENSHOT_LABEL))
        == "* Screenshot"
    )
    page.revert()
    assert not page.dirty
    assert [page.bar.tabText(i) for i in range(page.bar.count())] == list(
        SUBTAB_LABELS
    )


def test_the_strip_crosses_by_arrows(qt, monkeypatch) -> None:
    """The spatial-navigation rule (#962, #1226): Down on the strip
    enters the panel below at its first tab stop, Up from a panel's
    first field returns to the strip, and the editable combo's Up
    on the Dictation subtab leaves the same way instead of cycling
    the models."""
    from msks.client.gui.settingspage import SettingsPage

    conf = launched(qt)
    held, _fake = controller(qt, conf.doc)
    page = SettingsPage(held, conf)
    window = window_over(qt, page)
    spin(qt, 20)
    page.bar.setFocus()
    press(qt, page.bar, qt.QtCore.Qt.Key.Key_Down)
    assert window.focusWidget() is field(page, "connection", "url")
    press(qt, window.focusWidget(), qt.QtCore.Qt.Key.Key_Up)
    assert window.focusWidget() is page.bar
    page.bar.setCurrentIndex(1)
    press(qt, page.bar, qt.QtCore.Qt.Key.Key_Down)
    assert window.focusWidget() is field(page, "files", "cache_dir")
    page.bar.setCurrentIndex(page.panels.index(page.dictate))
    press(qt, page.bar, qt.QtCore.Qt.Key.Key_Down)
    assert window.focusWidget() is page.dictate.model
    assert page.dictate.model.lineEdit().hasFocus()  # the cursor sits there
    standing = page.dictate.model.currentIndex()
    press(qt, window.focusWidget(), qt.QtCore.Qt.Key.Key_Up)
    assert window.focusWidget() is page.bar
    assert page.dictate.model.currentIndex() == standing  # no cycling
    # A pinned first field is no tab stop: Down lands on the row
    # after it, and that row's Up returns to the strip the same way.
    page.bar.setCurrentIndex(1)
    monkeypatch.setenv("MSKSC_CACHE_DIR", "/env-cache")
    page.load()
    assert field(page, "files", "cache_dir").isEnabled() is False
    press(qt, page.bar, qt.QtCore.Qt.Key.Key_Down)
    assert window.focusWidget() is field(page, "files", "state_dir")
    press(qt, window.focusWidget(), qt.QtCore.Qt.Key.Key_Up)
    assert window.focusWidget() is page.bar


def test_browse_buttons_land_the_pick_in_the_field(qt, monkeypatch) -> None:
    """A **Browse…** button (#1226) opens the picker over the
    standing path and lands the pick in its field; a cancelled
    dialog changes nothing."""
    from msks.client.gui.settingspage import fields as fields_mod

    picks: list[tuple[str, str | None]] = []

    def fake_file(parent, start):
        picks.append(("file", start))
        return "/picked/key"

    def fake_dir(parent, start):
        picks.append(("dir", start))
        return ""

    monkeypatch.setattr(fields_mod, "pick_file", fake_file)
    monkeypatch.setattr(fields_mod, "pick_directory", fake_dir)
    page, _held = page_over(qt)
    from PySide6 import QtWidgets

    page.findChild(QtWidgets.QPushButton, "browse-identity_file").click()
    assert field(page, "identity", "identity_file").text() == "/picked/key"
    field(page, "files", "cache_dir").setText("/standing")
    page.findChild(QtWidgets.QPushButton, "browse-cache_dir").click()
    assert field(page, "files", "cache_dir").text() == "/standing"
    assert picks == [("file", None), ("dir", "/standing")]


def test_the_connection_panel_edits_the_aliases_in_place(qt) -> None:
    """The ``daemons:`` editor (#1226): the list and the active
    picker seed from the merged document, the selected entry fills
    the form (a socket entry's credential fields dark), an edit, an
    add, a rename, and a remove land through Apply as in-place
    block edits — the comments stay, the edited alias is rewritten,
    the renamed one moves, the removed one goes, the added one
    joins — and the active alias saves as a scalar."""
    from msks.client.gui.settingspage import connection as conn_mod

    page, _held = page_over(qt, launched(qt, text=ALIASES_TEXT))
    panel = page.connection
    assert panel.daemons == {
        "lab": {"url": "https://my-lab:8660", "token_file": "~/lab.token"},
        "dev": {"socket": "/run/user/1000/msks/msksd.sock"},
    }
    # Moving the selection is no edit: the form fills, the entry
    # stands, and the dirty flag stays down.
    panel.aliases.setCurrentRow(1)
    panel.select("lab")
    assert not page.dirty and panel.daemon_edits() == {}
    assert [panel.aliases.item(i).text() for i in range(2)] == [
        "lab — https://my-lab:8660",
        "dev — /run/user/1000/msks/msksd.sock",
    ]
    assert [panel.active.itemData(i) for i in range(panel.active.count())] == [
        "",
        "lab",
        "dev",
    ]
    assert panel.active.currentData() == "" and panel.selected() == "lab"
    # A socket entry: its kind, its credential fields dark.
    panel.aliases.setCurrentRow(1)
    assert panel.kind.currentData() == "socket"
    assert panel.address.text() == "/run/user/1000/msks/msksd.sock"
    assert panel.token.isEnabled() is False and panel.ca.isEnabled() is False
    # Edit the lab entry: the address moves, the image joins.
    panel.select("lab")
    assert (
        panel.kind.currentData() == "url" and panel.token.isEnabled() is True
    )
    assert panel.token.text() == "~/lab.token"
    panel.address.setText("https://lab-2:8660")
    panel.image.setText("msks/debian13:1.1")
    assert panel.daemons["lab"] == {
        "url": "https://lab-2:8660",
        "token_file": "~/lab.token",
        "expected_image": "msks/debian13:1.1",
    }
    assert panel.aliases.item(0).text() == "lab — https://lab-2:8660"
    assert page.bar.tabText(0) == "* Connection"
    # Add one through the prompt seam, give it a url.
    asked: list[tuple] = []
    panel.ask = lambda parent, title, label, current="": (
        asked.append((title, label, current)) or "farm"
    )
    panel.add_alias()
    assert asked == [(conn_mod.ADD_TITLE, conn_mod.ADD_LABEL, "")]
    assert panel.selected() == "farm" and panel.daemons["farm"] == {}
    assert panel.kind.currentData() == "url"
    panel.address.setText("https://farm:8660")
    # Rename dev with the active alias naming it; the prompt opens
    # with the standing name, and the active pick follows.
    panel.ask = lambda parent, title, label, current="": (
        asked.append((title, label, current)) or "local"
    )
    panel.active.setCurrentIndex(panel.active.findData("dev"))
    panel.select("dev")
    panel.rename_alias()
    assert asked[-1] == (conn_mod.RENAME_TITLE, "New name for dev:", "dev")
    assert set(panel.daemons) == {"lab", "farm", "local"}
    assert panel.selected() == "local"
    assert panel.active.currentData() == "local"
    # Remove it: the active pick clears, nothing names a gone alias.
    panel.remove_alias()
    assert set(panel.daemons) == {"lab", "farm"}
    assert panel.active.count() == 3  # none, lab, farm
    assert panel.active.currentData() == ""
    panel.active.setCurrentIndex(panel.active.findData("farm"))
    scalars, daemons = page.file_edits()
    assert scalars == {"active_daemon": "farm"}
    assert panel.removed == {"dev"}  # the seed's name, the one written
    assert daemons == {
        "lab": {
            "url": "https://lab-2:8660",
            "token_file": "~/lab.token",
            "expected_image": "msks/debian13:1.1",
        },
        "dev": None,
        "farm": {"url": "https://farm:8660"},
    }
    page.apply()
    assert page.status.text() == "saved to msks.yaml"
    assert user_file(qt).read_text() == textwrap.dedent(
        """\
        url: https://127.0.0.1:8660

        # my daemons
        daemons:
          # the lab
          lab:
            url: https://lab-2:8660
            token_file: ~/lab.token
            expected_image: msks/debian13:1.1
          farm:
            url: https://farm:8660
        active_daemon: farm
        """
    )
    assert file_doc(qt)["daemons"] == {
        "lab": {
            "url": "https://lab-2:8660",
            "token_file": "~/lab.token",
            "expected_image": "msks/debian13:1.1",
        },
        "farm": {"url": "https://farm:8660"},
    }
    assert panel.daemons == panel.seeded_daemons == file_doc(qt)["daemons"]
    assert panel.removed == set()
    assert not page.dirty and page.bar.tabText(0) == "Connection"


def test_an_entry_without_an_address_is_refused_and_nothing_is_written(
    qt,
) -> None:
    """The loader's one-address rule through the editor (#1226): an
    entry with no address flashes its refusal, the file stands as it
    was, the fields keep the edit, and the marker stays."""
    page, _held = page_over(qt, launched(qt, text=ALIASES_TEXT))
    panel = page.connection
    panel.ask = lambda *args, **kwargs: "blank"
    panel.add_alias()
    before = user_file(qt).read_text()
    page.apply()
    assert "daemon 'blank' needs a url or a socket" in page.status.text()
    assert str(user_file(qt)) in page.status.text()
    assert user_file(qt).read_text() == before
    assert page.dirty and page.bar.tabText(0) == "* Connection"
    assert "blank" in panel.daemons


def test_the_one_address_rule_runs_on_the_merged_entry(
    qt, monkeypatch
) -> None:
    """An alias the system file gives a url (#1224, #1226): the
    editor shows the merged entry, and switching its kind to a
    socket is refused on the save — the entry merged with the
    floor's carries both — with nothing written."""
    system_file(
        qt,
        "daemons:\n  lab:\n    url: https://lab:8660\n    token_file: /tok\n",
        monkeypatch,
    )
    page, _held = page_over(qt, launched(qt, text="daemons:\n  lab: {}\n"))
    panel = page.connection
    assert panel.daemons == {
        "lab": {"url": "https://lab:8660", "token_file": "/tok"}
    }
    panel.kind.setCurrentIndex(panel.kind.findData("socket"))
    panel.address.setText("/run/lab.sock")
    before = user_file(qt).read_text()
    page.apply()
    assert "carries both a url and a socket" in page.status.text()
    assert user_file(qt).read_text() == before


def test_an_alias_the_system_file_defines_comes_back_after_a_remove(
    qt, monkeypatch
) -> None:
    """A removed alias the system file defines (#1226): the user
    file loses nothing it held, the alias stands in the merged
    document after the save, and the panel says where it comes
    from."""
    system_file(qt, SYSTEM, monkeypatch)
    page, _held = page_over(qt, launched(qt))
    panel = page.connection
    panel.select("host")
    panel.remove_alias()
    page.apply()
    assert page.status.text() == (
        "host still stands: the system file defines it"
    )
    assert set(panel.daemons) == {"host", "lab"}
    assert file_doc(qt) == {}


def test_a_port_out_of_range_is_refused(qt) -> None:
    """The loader's range check through the field (#1226): a port
    out of range flashes the refusal with the path, and the file
    stands as it was."""
    page, _held = page_over(qt, launched(qt))
    field(page, "screenshot", "screenshot_port").setText("99999")
    page.apply()
    assert "screenshot_port 99999 is out of range" in page.status.text()
    assert str(user_file(qt)) in page.status.text()
    assert file_doc(qt) == {}
    assert page.dirty


def test_a_launch_without_a_file_stands_the_file_backed_subtabs_dark(
    qt,
) -> None:
    """A launch under ``--config=none`` (#1224, #1226): no file to
    write, and the file-backed keys were read at launch — so the
    five file-backed subtabs stand dark under a note, and only the
    Dictation subtab's Apply applies for the session and says so.
    Nothing is written."""
    from msks.client import config as client_config
    from msks.client.gui.settingspage import NO_FILE_NOTE, SESSION_ONLY
    from PySide6 import QtWidgets

    conf = client_config.resolve(config="none")
    page, _held = page_over(qt, conf)
    for panel in (
        page.connection,
        page.files,
        page.identity,
        page.shell,
        page.screenshot,
    ):
        boxes = panel.findChildren(QtWidgets.QGroupBox)
        assert boxes and all(not box.isEnabled() for box in boxes)
        assert panel.note.text() == NO_FILE_NOTE
        assert panel.note.isHidden() is False
        assert panel.note.isEnabled()  # the note stays black
        assert page.file_edits() == ({}, {})  # nothing to write from them
    assert page.dictate.isEnabled() and page.dictate.note.isHidden()
    page.dictate.device.setEditText("mic-session")
    page.apply()
    assert page.status.text() == SESSION_ONLY
    assert _held.settings.device == "mic-session"
    assert not user_file(qt).exists()
    # The note survives the reseed the apply ran.
    assert page.files.note.text() == NO_FILE_NOTE
    # A window built with no config at all stands the same way.
    from msks.client.gui.settingspage import SettingsPage

    bare = SettingsPage(_held, None)
    boxes = bare.files.findChildren(QtWidgets.QGroupBox)
    assert boxes and all(not box.isEnabled() for box in boxes)
    assert bare.files.note.text() == NO_FILE_NOTE


def test_session_document_lands_the_values_and_drops_blanks() -> None:
    """The session document's merge (#1224, #1226): a value lands
    over the standing one, a blank deletes its key, and the standing
    document is left as it was."""
    from msks.client.gui.settingspage import session_document

    operator = {"url": "x", "cafile": "c"}
    assert session_document(operator, {"url": "", "token_file": "t"}) == {
        "cafile": "c",
        "token_file": "t",
    }
    assert session_document(operator, {}) == operator
    assert operator == {"url": "x", "cafile": "c"}


def test_a_panel_without_aliases_has_no_daemon_edits(qt) -> None:
    """The base panel's ``daemons:`` edits (#1226): none — only the
    Connection panel's editor answers any."""
    page, _held = page_over(qt, launched(qt))
    for panel in (page.files, page.shell, page.screenshot, page.dictate):
        assert panel.daemon_edits() == {}
    assert page.connection.daemon_edits() == {}


def test_the_vocabulary_reads_the_effective_value_and_the_pins() -> None:
    """The vocabulary's resolution (#1226): a non-blank variable pins
    its key with its stripped text, a blank one does not, a key with
    no variable never pins, and a list-form command or a port shows
    in its display form."""
    assert effective("url", {"MSKSC_URL": " https:env "}, {"url": "file"}) == (
        "https:env",
        True,
    )
    assert effective("url", {"MSKSC_URL": " "}, {"url": "file"}) == (
        "file",
        False,
    )
    assert effective("active_daemon", {"MSKSC_URL": "x"}, None) == ("", False)
    assert effective("active_daemon", {}, {"active_daemon": "lab"}) == (
        "lab",
        False,
    )
    assert effective(
        "ssh_options", {}, {"ssh_options": ["-A", "-o", "X=1"]}
    ) == (
        "-A -o X=1",
        False,
    )
    assert effective("screenshot_port", {}, {"screenshot_port": 8662}) == (
        "8662",
        False,
    )
    assert pinned_keys({"MSKSC_URL": " ", "MSKSC_SOCKET": "s"}) == frozenset(
        {"socket"}
    )
    assert pinned_keys({}) == frozenset()
    assert display_value(None) == ""
    assert display_value("  /x  ") == "/x"
    assert (
        display_value(["import", "-window", "root"]) == "import -window root"
    )


def test_the_no_model_click_opens_the_dictation_subtab(qt) -> None:
    """The no-model click's answer (#1214, #1226): the settings page
    comes forward on the main strip and opens on its Dictation
    subtab, the Download button's own page, not the Connection
    subtab the strip starts on."""
    from msks.client.gui import app as gui_app
    from msks.client.gui.settingspage import SettingsPage

    conf = launched(qt)
    held, _fake = controller(qt, conf.doc)
    page = SettingsPage(held, conf)
    assert page.bar.currentIndex() == 0
    shown: list = []

    class Win:
        def centralWidget(self) -> object:  # noqa: N802
            return self

        def setCurrentWidget(self, widget) -> None:  # noqa: N802
            shown.append(widget)

        def showNormal(self) -> None:  # noqa: N802
            pass

        def raise_(self) -> None:
            pass

        def activateWindow(self) -> None:  # noqa: N802
            pass

    gui_app.show_settings_page(Win(), {"settings": page})
    assert shown == [page]
    from PySide6 import QtWidgets

    dictation = page.panels.index(page.dictate)
    assert page.bar.currentIndex() == dictation
    assert page.stack.currentIndex() == dictation
    current = page.stack.currentWidget()
    assert isinstance(current, QtWidgets.QScrollArea)
    assert current.widget() is page.dictate


def test_the_aliases_list_leaves_upward_from_its_first_row(qt) -> None:
    """The aliases' list (#962, #1226): Up on the first row hands the
    keyboard to the previous tab stop, the way every table in the
    window does; Up on a later row moves within the list."""
    page, _held = page_over(qt, launched(qt, text=ALIASES_TEXT))
    panel = page.connection
    window = window_over(qt, page)
    spin(qt, 20)
    panel.aliases.setCurrentRow(1)
    panel.aliases.setFocus()
    spin(qt, 10)
    assert window.focusWidget() is panel.aliases
    press(qt, panel.aliases, qt.QtCore.Qt.Key.Key_Up)
    assert panel.aliases.currentRow() == 0
    assert window.focusWidget() is panel.aliases
    press(qt, panel.aliases, qt.QtCore.Qt.Key.Key_Up)
    assert panel.aliases.currentRow() == 0
    assert window.focusWidget() is panel.active


def test_the_alias_prompts_refuse_blank_and_standing_names(qt) -> None:
    """The add and rename prompts (#1226): a blank answer changes
    nothing, a name that already stands is refused with a flash, a
    rename to the same name is no edit, and the buttons with no
    selection do nothing."""
    page, _held = page_over(qt, launched(qt, text=ALIASES_TEXT))
    panel = page.connection
    answers = iter(["", "lab", "lab"])
    panel.ask = lambda *args, **kwargs: next(answers)
    panel.add_alias()
    assert set(panel.daemons) == {"lab", "dev"} and not page.dirty
    panel.add_alias()
    assert page.status.text() == "daemon 'lab' already stands"
    assert set(panel.daemons) == {"lab", "dev"}
    # A rename answered with the standing name is no edit.
    panel.select("dev")
    panel.rename_alias()
    assert set(panel.daemons) == {"lab", "dev"} and not page.dirty
    # A rename to a fresh name with no active pick naming the old
    # one: the entry moves alone, the pick stands blank.
    panel.ask = lambda *args, **kwargs: "lab-2"
    panel.select("lab")
    panel.rename_alias()
    assert set(panel.daemons) == {"lab-2", "dev"} and page.dirty
    assert panel.active.currentData() == ""
    page.revert()
    # No selection: the buttons answer nothing.
    panel.aliases.setCurrentRow(-1)
    assert panel.selected() is None
    panel.rename_alias()
    panel.remove_alias()
    panel.select("no-such-alias")  # a row that is not there: nothing
    panel.address.setText("typed into a dark form")  # no alias to land in
    assert set(panel.daemons) == {"lab", "dev"} and not page.dirty
    assert (
        panel.kind.isEnabled() is False and panel.address.isEnabled() is False
    )


def test_the_device_refresh_is_no_edit(qt) -> None:
    """The Dictation subtab's Refresh (#1226): the picker refills and
    the standing pick returns, and the refill lights no Apply — a
    read of the desktop's sources is no edit. A standing edit stays
    lit through it."""
    page, _held = page_over(qt)
    page.dictate.list_devices()
    assert not page.dirty and not page.apply_button.isEnabled()
    page.dictate.prompt.setText("msks")
    page.dictate.list_devices()
    assert page.dirty and page.apply_button.isEnabled()


def test_removing_the_last_alias_drops_the_block_and_the_active_pick(
    qt,
) -> None:
    """The last alias removed (#1226): the ``daemons:`` key goes with
    it — a bare key reads as null and the loader refuses it — the
    active alias that named it clears in the same save, and Apply
    lands."""
    page, _held = page_over(
        qt,
        launched(
            qt,
            text="daemons:\n  dev:\n    socket: /run/s.sock\n"
            "active_daemon: dev\n",
        ),
    )
    panel = page.connection
    assert panel.active.currentData() == "dev"
    panel.remove_alias()
    assert page.file_edits() == ({"active_daemon": None}, {"dev": None})
    page.apply()
    assert page.status.text() == "saved to msks.yaml"
    assert file_doc(qt) == {}
    assert panel.daemons == {} and panel.active.currentData() == ""
    # The entry form stands dark and blank over the empty list.
    assert panel.kind.isEnabled() is False and panel.address.text() == ""


def test_a_revert_after_a_remove_keeps_the_files_active_pick(qt) -> None:
    """Remove the active alias, then Revert (#1226 review): the
    picker's items rebuild from the file and the pick shows the
    file's own alias again — not the blank the stale items left —
    so a later Apply does not drop ``active_daemon`` from the
    file."""
    page, _held = page_over(
        qt,
        launched(
            qt,
            text=ALIASES_TEXT.replace(
                "url: https://127.0.0.1:8660",
                "url: https://127.0.0.1:8660\nactive_daemon: dev",
            ),
        ),
    )
    panel = page.connection
    assert panel.active.currentData() == "dev"
    panel.select("dev")
    panel.remove_alias()
    assert panel.active.currentData() == ""
    page.revert()
    assert panel.active.currentData() == "dev"
    assert panel.daemons == panel.seeded_daemons
    field(page, "connection", "url").setText("https://other:8660")
    page.apply()
    assert file_doc(qt)["active_daemon"] == "dev"
    assert file_doc(qt)["daemons"]["dev"]["socket"] == (
        "/run/user/1000/msks/msksd.sock"
    )


def test_the_still_stands_note_names_the_system_file_alone(
    qt, monkeypatch
) -> None:
    """The note after a remove (#1226 review): an alias the operator
    removed and added back is no removal, an alias the user's own
    file defines and a refused save left standing is no system
    alias, and only an alias the system file defines draws the
    note."""
    page, _held = page_over(qt, launched(qt, text=ALIASES_TEXT))
    panel = page.connection
    panel.select("dev")
    panel.remove_alias()
    panel.ask = lambda *args, **kwargs: "dev"
    panel.add_alias()
    panel.kind.setCurrentIndex(panel.kind.findData("socket"))
    panel.address.setText("/run/user/1000/msks/msksd.sock")
    page.apply()
    # The alias stands as it was seeded: no edit, no write, no note.
    assert page.status.text() == "nothing to save: the fields stand as saved"
    assert panel.removed == set()
    assert file_doc(qt)["daemons"]["dev"]["socket"] == (
        "/run/user/1000/msks/msksd.sock"
    )
    # A refused save leaves the removal standing under a Revert: the
    # user's own alias, not the system's.
    panel.select("lab")
    panel.address.setText("")
    panel.remove_alias()
    panel.ask = lambda *args, **kwargs: "blank"
    panel.add_alias()  # an entry with no address: the save refuses
    page.apply()
    assert "needs a url or a socket" in page.status.text()
    page.revert()
    assert panel.removed == set()  # the Revert dropped the removal
    assert panel.daemons == panel.seeded_daemons
    # The system file's alias, removed: the note names it.
    system_file(qt, SYSTEM, monkeypatch)
    conf = launched(qt)
    page, _held = page_over(qt, conf)
    panel = page.connection
    panel.select("host")
    panel.remove_alias()
    page.apply()
    assert page.status.text() == (
        "host still stands: the system file defines it"
    )


def test_a_pinned_token_file_shows_the_variable_not_the_token(
    qt, monkeypatch
) -> None:
    """``MSKSC_TOKEN`` carries the token itself (#1226 review): the
    pinned Token file field names the variable and keeps the secret
    off the screen; the tooltip still carries the notice."""
    from msks.client.gui.settingspage.vocabulary import TOKEN_PINNED

    monkeypatch.setenv("MSKSC_TOKEN", "SEKRIT")
    page, _held = page_over(qt, launched(qt))
    widget = field(page, "connection", "token_file")
    assert widget.text() == TOKEN_PINNED
    assert "SEKRIT" not in widget.text()
    assert page.effective("token_file") == (TOKEN_PINNED, True)
    assert widget.isEnabled() is False
    assert widget.toolTip().endswith(
        "MSKSC_TOKEN pins this setting; the page cannot change it."
    )
    assert page.connection.marks["token_file"].text() == "set by MSKSC_TOKEN"
    assert TOKEN_PINNED == "(the token, set through MSKSC_TOKEN)"


def test_an_edited_system_alias_writes_its_own_changes_alone(
    qt, monkeypatch
) -> None:
    """An alias the system file completes (#1226 review): the editor
    shows the merged entry, and an edit writes the user's own keys
    and the changed ones — a value inherited from the system file
    and left alone stays out, so the system's keeps reaching this
    user. A new alias writes its whole entry; a cleared inherited
    key writes nothing and the system's value stands."""
    system_file(
        qt,
        "daemons:\n  lab:\n    url: https://sys-lab:8660\n"
        "    token_file: /etc/msks/token\n    expected_image: msks/sys-img\n",
        monkeypatch,
    )
    page, _held = page_over(
        qt,
        launched(qt, text="daemons:\n  lab:\n    token_file: ~/mine.token\n"),
    )
    panel = page.connection
    assert panel.daemons["lab"] == {
        "url": "https://sys-lab:8660",
        "token_file": "~/mine.token",  # the user's own wins
        "expected_image": "msks/sys-img",
    }
    panel.select("lab")
    panel.address.setText("https://my-lab:8660")
    panel.image.setText("")  # clearing an inherited key
    assert panel.daemon_edits() == {
        "lab": {"token_file": "~/mine.token", "url": "https://my-lab:8660"}
    }
    page.apply()
    assert user_file(qt).read_text() == (
        "daemons:\n"
        "  lab:\n"
        "    url: https://my-lab:8660\n"
        "    token_file: ~/mine.token\n"
    )
    assert page.operator["daemons"]["lab"]["expected_image"] == "msks/sys-img"
    # A new alias is the user's whole entry.
    panel.ask = lambda *args, **kwargs: "farm"
    panel.add_alias()
    panel.address.setText("https://farm:8660")
    assert panel.daemon_edits() == {"farm": {"url": "https://farm:8660"}}
    page.apply()
    assert file_doc(qt)["daemons"]["farm"] == {"url": "https://farm:8660"}


def test_an_apply_over_fields_changed_back_writes_nothing(qt) -> None:
    """Changed and changed back (#1226): Apply stays lit, and the
    click says there is nothing to save, writes nothing, and
    darkens the buttons — no write of an unchanged file."""
    page, _held = page_over(qt, launched(qt, text="url: https://u\n"))
    before = user_file(qt).read_text()
    field(page, "connection", "url").setText("https://other")
    field(page, "connection", "url").setText("https://u")
    assert page.apply_button.isEnabled() and page.dirty
    page.apply()
    assert page.status.text() == "nothing to save: the fields stand as saved"
    assert user_file(qt).read_text() == before
    assert not page.dirty and not page.apply_button.isEnabled()


def test_a_system_alias_removed_over_an_empty_mapping_draws_the_note(
    qt, monkeypatch
) -> None:
    """A user file carrying ``daemons: {}`` (#1226 review): removing
    a system alias over it lands — the empty mapping stays as it
    was, no null ``daemons`` refusal — and the note says the system
    file keeps the alias."""
    system_file(qt, SYSTEM, monkeypatch)
    page, _held = page_over(
        qt, launched(qt, text="url: https://u\ndaemons: {}\n")
    )
    panel = page.connection
    panel.select("host")
    panel.remove_alias()
    page.apply()
    assert page.status.text() == (
        "host still stands: the system file defines it"
    )
    assert user_file(qt).read_text() == "url: https://u\ndaemons: {}\n"
    assert set(panel.daemons) == {"host", "lab"}


async def create_door(monkeypatch: pytest.MonkeyPatch):
    """The running window's create door over a scripted transport
    (#1235): ``GuiData`` with the dial the transport serves bound
    in place of the environment readers (no export lands in the
    shell the page reads pins from), the bodies it posts recorded
    — the create the window's dialog sends, run in-process."""
    from msks.client import data as clientdata
    from msks.client.gui.data import GuiData

    monkeypatch.setattr(
        clientdata, "env_url", lambda: "https://127.0.0.1:9660"
    )
    monkeypatch.setattr(clientdata, "env_token", lambda: "t" * 32)
    monkeypatch.setattr(clientdata, "shared_ssl", lambda: None)
    monkeypatch.setattr(clientdata, "invoking_user", lambda: "pat")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "ws-9"})

    return GuiData(transport=httpx.MockTransport(handler)), seen


async def test_a_saved_identity_pair_reaches_the_running_windows_create(
    qt, monkeypatch
) -> None:
    """Apply hands the identity pair to the running window (#1235):
    a launch with no pair configured — the window's create door
    refuses — saves the two key paths, and the environment the
    window's readers consult carries them at once: the next create
    plants the saved key. The launch's ``env_layer`` follows, so the
    reseeded page reads the pair as the launch's own materialization
    and the fields stay editable, not pinned as an export."""
    from testkeys import mint

    data, seen = await create_door(monkeypatch)
    with pytest.raises(RestFailure) as refused:
        await data.create({"name": "dev"})
    assert "no identity configured" in str(refused.value)
    assert seen == []
    conf = launched(qt)  # the template: no pair
    page, _held = page_over(qt, conf)
    pem, public = mint("ed25519")
    key = qt.tmp / "id_ed25519"
    key.write_text(pem)
    pub = qt.tmp / "id_ed25519.pub"
    pub.write_text(f"{public} me@host\n")
    field(page, "identity", "identity_file").setText(str(key))
    field(page, "identity", "pubkey_file").setText(str(pub))
    page.apply()
    assert page.status.text() == "saved to msks.yaml"
    assert os.environ["MSKSC_IDENTITY_FILE"] == str(key)
    assert os.environ["MSKSC_PUBKEY_FILE"] == str(pub)
    assert conf.env_layer == {
        "MSKSC_IDENTITY_FILE": str(key),
        "MSKSC_PUBKEY_FILE": str(pub),
    }
    assert page.pinned == frozenset()
    for key_name in ("identity_file", "pubkey_file"):
        widget = field(page, "identity", key_name)
        assert widget.isEnabled() is True
        assert widget.toolTip() == TIPS[key_name]  # no pin notice
        assert page.identity.marks[key_name].isHidden()
    assert field(page, "identity", "pubkey_file").text() == str(pub)
    # The window's create: the public half the saved file names.
    row = await data.create({"name": "dev"})
    assert row == {"id": "ws-9"}
    assert seen[0]["ssh_pubkey"] == f"{public} me@host"


async def test_a_saved_pair_replaces_the_launchs_and_a_cleared_one_leaves(
    qt, monkeypatch
) -> None:
    """Over a launch that materialized a pair (#1229's stock file):
    a saved identity file replaces the launch's in the environment
    and in its ``env_layer``, and the page stays unpinned. Clearing
    the public key file leaves the identity file to supply the
    half; clearing both deletes the keys and removes the two
    variables, and the window's create refuses again."""
    from testkeys import mint

    data, seen = await create_door(monkeypatch)
    token, text = stock_token(qt)
    conf = bootstrapped(qt, text)
    assert os.environ["MSKSC_IDENTITY_FILE"] == "~/.ssh/id_ed25519"
    page, _held = page_over(qt, conf)
    pem, public = mint("ed25519")
    key = qt.tmp / "other"
    key.write_text(pem)
    field(page, "identity", "identity_file").setText(str(key))
    page.apply()
    assert page.status.text() == "saved to msks.yaml"
    assert os.environ["MSKSC_IDENTITY_FILE"] == str(key)
    assert conf.env_layer["MSKSC_IDENTITY_FILE"] == str(key)
    assert conf.env_layer["MSKSC_PUBKEY_FILE"] == "~/.ssh/id_ed25519.pub"
    assert page.pinned == frozenset()
    assert field(page, "identity", "identity_file").isEnabled() is True
    assert field(page, "identity", "identity_file").text() == str(key)
    # The saved identity file supplies the half once the public
    # key file is gone: the derived line, no comment.
    field(page, "identity", "pubkey_file").setText("")
    page.apply()
    assert "MSKSC_PUBKEY_FILE" not in os.environ
    await data.create({"name": "dev"})
    assert seen[0]["ssh_pubkey"] == public
    field(page, "identity", "identity_file").setText("")
    page.apply()
    assert file_doc(qt) == {
        "daemons": {
            "msksd-vm": {
                "url": "https://127.0.0.1:8660",
                "token_file": str(token),
                "cafile": "~/.config/msks/msksd-vm-ca.pem",
            }
        },
        "active_daemon": "msksd-vm",
    }
    assert "MSKSC_IDENTITY_FILE" not in os.environ
    # The dial's pairs stand as the launch wrote them.
    assert set(conf.env_layer) == {
        "MSKSC_URL",
        "MSKSC_SOCKET",
        "MSKSC_TOKEN",
        "MSKSC_CAFILE",
    }
    assert conf.env_layer["MSKSC_URL"] == "https://127.0.0.1:8660"
    with pytest.raises(RestFailure) as refused:
        await data.create({"name": "dev"})
    assert "no identity configured" in str(refused.value)
    assert len(seen) == 1


def test_a_cleared_pair_takes_the_system_files_value(qt, monkeypatch) -> None:
    """A cleared field unsets the user's key and the system file's
    value applies again — in the running window too (#1226, #1235):
    the variable carries the system's path after the save, and the
    page's field shows it, editable."""
    system_file(qt, "identity_file: /etc/msks/id_ed25519\n", monkeypatch)
    conf = bootstrapped(qt, "identity_file: /user-key\n")
    assert os.environ["MSKSC_IDENTITY_FILE"] == "/user-key"
    page, _held = page_over(qt, conf)
    field(page, "identity", "identity_file").setText("")
    page.apply()
    assert page.status.text() == "saved to msks.yaml"
    assert file_doc(qt) == {}
    assert os.environ["MSKSC_IDENTITY_FILE"] == "/etc/msks/id_ed25519"
    assert conf.env_layer["MSKSC_IDENTITY_FILE"] == "/etc/msks/id_ed25519"
    assert page.pinned == frozenset()
    shown = field(page, "identity", "identity_file")
    assert shown.text() == "/etc/msks/id_ed25519"
    assert shown.isEnabled() is True


def test_a_refused_re_read_hands_nothing_to_the_window(
    qt, monkeypatch
) -> None:
    """The hand-off reads the re-read document (#1235): a save that
    lands but whose re-read refuses flashes its own line and leaves
    the launch's pair standing — nothing half-read reaches the
    environment."""
    from msks.client.gui import settingspage as page_mod

    token, text = stock_token(qt)
    conf = bootstrapped(qt, text)
    page, _held = page_over(qt, conf)
    field(page, "identity", "identity_file").setText("~/.ssh/other")

    def broken(_conf):
        raise ValueError("cannot read config file x: gone")

    monkeypatch.setattr(page_mod, "reload_doc", broken)
    page.apply()
    assert page.status.text() == (
        "saved to msks.yaml, but the re-read refused: "
        "cannot read config file x: gone"
    )
    assert file_doc(qt)["identity_file"] == "~/.ssh/other"  # the write landed
    assert os.environ["MSKSC_IDENTITY_FILE"] == "~/.ssh/id_ed25519"
    assert conf.env_layer["MSKSC_IDENTITY_FILE"] == "~/.ssh/id_ed25519"


def test_a_pinned_export_stands_through_a_save_and_a_revert(
    qt, monkeypatch
) -> None:
    """A key the shell exported (#1226, #1235) never reaches the
    window through the page: the public key file's export pins its
    field, a save of the identity file leaves the export and its pin
    alone, and Revert — which hands the pair — skips the pinned key
    too."""
    token, text = stock_token(qt)
    exported = qt.tmp / "exported.pub"
    monkeypatch.setenv("MSKSC_PUBKEY_FILE", str(exported))
    conf = bootstrapped(qt, text)
    page, _held = page_over(qt, conf)
    assert page.pinned == frozenset({"pubkey_file"})
    assert "MSKSC_PUBKEY_FILE" not in conf.env_layer  # the launch's rule
    field(page, "identity", "identity_file").setText("~/.ssh/other")
    page.apply()
    assert page.status.text() == "saved to msks.yaml"
    assert os.environ["MSKSC_PUBKEY_FILE"] == str(exported)
    assert os.environ["MSKSC_IDENTITY_FILE"] == "~/.ssh/other"
    assert conf.env_layer["MSKSC_IDENTITY_FILE"] == "~/.ssh/other"
    assert page.pinned == frozenset({"pubkey_file"})
    assert field(page, "identity", "pubkey_file").isEnabled() is False
    # A hand edit under the page, then Revert: the pair follows the
    # file, the export stands.
    user_file(qt).write_text(text.replace("id_ed25519", "hand-edited"))
    field(page, "identity", "identity_file").setText("~/.ssh/typed")
    page.revert()
    assert os.environ["MSKSC_IDENTITY_FILE"] == "~/.ssh/hand-edited"
    assert os.environ["MSKSC_PUBKEY_FILE"] == str(exported)
    assert conf.doc["identity_file"] == "~/.ssh/hand-edited"
    assert (
        field(page, "identity", "identity_file").text() == "~/.ssh/hand-edited"
    )


def test_a_reverts_hand_off_follows_the_files(qt) -> None:
    """Revert reads the files again and hands the pair the way Apply
    does (#1235): a file edited by hand under the page moves the
    running window's pair on Revert, and the conf's document — the
    one a re-dial's page seeds from — follows."""
    conf = bootstrapped(qt, "identity_file: ~/.ssh/first\n")
    page, _held = page_over(qt, conf)
    assert os.environ["MSKSC_IDENTITY_FILE"] == "~/.ssh/first"
    user_file(qt).write_text("identity_file: ~/.ssh/second\n")
    field(page, "files", "state_dir").setText("/typed")
    assert page.dirty
    page.revert()
    assert os.environ["MSKSC_IDENTITY_FILE"] == "~/.ssh/second"
    assert conf.env_layer["MSKSC_IDENTITY_FILE"] == "~/.ssh/second"
    assert conf.doc == {"identity_file": "~/.ssh/second"}
    assert field(page, "identity", "identity_file").text() == "~/.ssh/second"
    assert field(page, "files", "state_dir").text() == ""
    assert user_file(qt).read_text() == "identity_file: ~/.ssh/second\n"


def test_a_redials_page_seeds_from_the_saved_pair(qt) -> None:
    """A re-dial builds a fresh page over the same conf (#1009): its
    Files fields show the saved pair, the one the window now runs
    on, and its fields match the file — not the launch's document."""
    from msks.client.gui.settingspage import SettingsPage

    token, text = stock_token(qt)
    conf = bootstrapped(qt, text)
    page, held = page_over(qt, conf)
    field(page, "identity", "identity_file").setText("~/.ssh/other")
    page.apply()
    fresh = SettingsPage(held, conf)
    assert field(fresh, "identity", "identity_file").text() == "~/.ssh/other"
    assert field(fresh, "identity", "pubkey_file").text() == (
        "~/.ssh/id_ed25519.pub"
    )
    assert field(fresh, "identity", "identity_file").isEnabled() is True
    assert fresh.pinned == frozenset()
    assert fresh.doc["identity_file"] == "~/.ssh/other"
    assert os.environ["MSKSC_IDENTITY_FILE"] == "~/.ssh/other"


def test_a_launch_without_a_file_hands_nothing_to_the_window(
    qt, monkeypatch
) -> None:
    """A launch with no file to write hands nothing (#1235): the
    dark Files fields carry no edit, and a value forced into one
    anyway reaches neither the environment nor the conf — under
    ``--config=none`` and under no config at all."""
    from msks.client import config as client_config
    from msks.client.gui.settingspage import SESSION_ONLY, SettingsPage

    conf = client_config.resolve(config="none")
    page, held = page_over(qt, conf)
    field(page, "identity", "identity_file").setText("/forced")
    page.apply()
    assert page.status.text() == SESSION_ONLY  # the session's apply
    assert os.environ.get("MSKSC_IDENTITY_FILE", "") == ""
    assert conf.env_layer == {}
    bare = SettingsPage(held, None)
    field(bare, "identity", "identity_file").setText("/forced")
    bare.apply()
    assert bare.status.text() == SESSION_ONLY
    assert os.environ.get("MSKSC_IDENTITY_FILE", "") == ""
    # Revert reads nothing and hands nothing there either.
    page.revert()
    bare.revert()
    assert os.environ.get("MSKSC_IDENTITY_FILE", "") == ""


def keygen_seams(monkeypatch: pytest.MonkeyPatch, picked, made=None):
    """The **Create new key…** seams (#1240): the save dialog answering
    *picked* (a callable, or a path), and ``run_keygen`` in place of
    ssh-keygen — recording its argv, and making a real key at the
    ``-f`` path when *made* names a mint (``testkeys``'s) so the
    running window's readers find one."""
    from pathlib import Path

    from msks.client.gui.settingspage import identity as identity_mod
    from testkeys import mint

    calls: list[list[str]] = []

    def fake_pick(parent, start: str) -> str:
        calls.append(["pick", start])
        return picked() if callable(picked) else picked

    def fake_keygen(args: list[str]) -> None:
        calls.append(args)
        if made is not None:
            pem, public = mint(made)
            target = Path(args[args.index("-f") + 1])
            target.write_text(pem)  # the pair ssh-keygen writes
            Path(f"{target}.pub").write_text(f"{public} me@host\n")

    monkeypatch.setattr(identity_mod, "pick_new_file", fake_pick)
    monkeypatch.setattr(identity_mod, "run_keygen", fake_keygen)
    return calls


def test_create_new_key_makes_a_key_and_apply_saves_it(
    qt, monkeypatch
) -> None:
    """**Create new key…** (#1240): the save dialog opens on a free
    path, ssh-keygen runs for an ed25519 key with no passphrase, and
    the path lands in the identity file field as an edit — the page
    goes dirty, and Apply writes it. The note says what was made and
    the passphrase's way in. The running window's create then plants
    the new key (#1235's hand-off)."""
    from msks.client.create import operator_pubkey
    from PySide6 import QtWidgets

    conf = launched(qt)
    page, _held = page_over(qt, conf)
    key = qt.tmp / "id_ed25519"
    calls = keygen_seams(monkeypatch, str(key), made="ed25519")
    button = page.findChild(QtWidgets.QPushButton, "new-identity_file")
    assert button.text() == "Create new key…"
    assert page.identity.sides["identity_file"].isAncestorOf(button)
    assert page.dirty is False
    button.click()
    assert calls[0][0] == "pick"  # the dialog opened on a free path
    assert calls[1] == [
        "ssh-keygen",
        "-q",
        "-t",
        "ed25519",
        "-N",
        "",
        "-f",
        str(key),
    ]
    assert field(page, "identity", "identity_file").text() == str(key)
    # The .pub lands in the public key file field too, so a stale
    # public half cannot keep winning the create over the new key.
    assert field(page, "identity", "pubkey_file").text() == f"{key}.pub"
    assert page.dirty is True
    assert page.identity.note.text() == (
        f"Created an ed25519 key at {key}, without a passphrase. "
        "Apply saves it as the identity file and its .pub as the "
        f"public key file. To add a passphrase later, run ssh-keygen "
        f"-p -f {key} and ssh-add the key: msks cannot read an "
        "encrypted identity file, and the create then plants the "
        "public key file."
    )
    assert not page.identity.note.isHidden()
    page.apply()
    assert file_doc(qt)["identity_file"] == str(key)
    assert file_doc(qt)["pubkey_file"] == f"{key}.pub"
    assert os.environ["MSKSC_IDENTITY_FILE"] == str(key)
    assert os.environ["MSKSC_PUBKEY_FILE"] == f"{key}.pub"
    line, note = operator_pubkey()
    assert line.startswith("ssh-ed25519 ")
    assert note == f"identity: {key}.pub (public half)"
    # The reseed cleared the note: the save's flash stands instead.
    assert page.identity.note.isHidden()


def test_create_new_key_never_overwrites(qt, monkeypatch) -> None:
    """The button never overwrites (#1240): a path whose file stands
    refuses and points at Browse…, a path whose ``.pub`` stands
    refuses too, ssh-keygen runs in neither case, and the field and
    the dirty flag stand as they were."""
    from pathlib import Path

    from PySide6 import QtWidgets

    page, _held = page_over(qt)
    standing = qt.tmp / "id_ed25519"
    standing.write_text("a key")
    orphan = qt.tmp / "orphan"
    Path(f"{orphan}.pub").write_text("a public half")
    calls = keygen_seams(monkeypatch, str(standing))
    button = page.findChild(QtWidgets.QPushButton, "new-identity_file")
    button.click()
    assert page.identity.note.text() == (
        f"{standing} already exists: pick it with Browse… instead"
    )
    assert field(page, "identity", "identity_file").text() == ""
    assert field(page, "identity", "pubkey_file").text() == ""
    assert page.dirty is False
    keygen_seams(monkeypatch, str(orphan))
    button.click()
    assert page.identity.note.text() == (
        f"{orphan}.pub already exists: choose another name"
    )
    assert field(page, "identity", "identity_file").text() == ""
    assert field(page, "identity", "pubkey_file").text() == ""
    assert page.dirty is False
    assert [call for call in calls if call[0] != "pick"] == []


def test_a_failed_keygen_is_the_notes_line(qt, monkeypatch) -> None:
    """ssh-keygen's own failure: its stderr on the note, the field
    standing, nothing to Apply. A directory that cannot be made is
    the same shape."""
    import subprocess

    from msks.client.gui.settingspage import identity as identity_mod
    from PySide6 import QtWidgets

    page, _held = page_over(qt)
    key = qt.tmp / "fresh" / "id_ed25519"

    def failing(args: list[str]) -> None:
        raise subprocess.CalledProcessError(
            255, "ssh-keygen", stderr="open failed: Permission denied\n"
        )

    keygen_seams(monkeypatch, str(key))
    monkeypatch.setattr(identity_mod, "run_keygen", failing)
    button = page.findChild(QtWidgets.QPushButton, "new-identity_file")
    button.click()
    assert page.identity.note.text() == (
        "ssh-keygen failed: open failed: Permission denied"
    )
    assert field(page, "identity", "identity_file").text() == ""
    assert field(page, "identity", "pubkey_file").text() == ""
    assert page.dirty is False

    # The directory cannot be made: a file stands where it should.
    blocker = qt.tmp / "blocked"
    blocker.write_text("a file where the directory should be")
    keygen_seams(monkeypatch, str(blocker / "id_ed25519"))
    button.click()
    assert page.identity.note.text() == (
        f"cannot make the key: [Errno 17] File exists: '{blocker}'"
    )
    assert field(page, "identity", "identity_file").text() == ""
    assert field(page, "identity", "pubkey_file").text() == ""
    assert page.dirty is False


def test_a_cancelled_save_dialog_changes_nothing(qt, monkeypatch) -> None:
    """A cancelled save dialog: no key, no edit, no note."""
    from msks.client.gui.settingspage.identity import unused_key_path
    from PySide6 import QtWidgets

    page, _held = page_over(qt)
    calls = keygen_seams(monkeypatch, "")
    page.findChild(QtWidgets.QPushButton, "new-identity_file").click()
    assert calls == [["pick", str(unused_key_path())]]
    assert page.identity.note.isHidden()
    assert page.dirty is False


def test_the_unused_key_path_skips_standing_names(qt, monkeypatch) -> None:
    """The save dialog's opening path: ``~/.ssh/id_ed25519`` on a
    fresh account, ``id_ed25519_msks`` once that name or its ``.pub``
    stands, then a numbered one — the first name whose file and
    ``.pub`` are both free."""
    from msks.client.gui.settingspage.identity import unused_key_path

    home = qt.tmp / "home"
    monkeypatch.setenv("HOME", str(home))
    ssh = home / ".ssh"
    assert unused_key_path() == ssh / "id_ed25519"  # no ~/.ssh yet
    ssh.mkdir(parents=True)
    (ssh / "id_ed25519.pub").write_text("a public half alone")
    assert unused_key_path() == ssh / "id_ed25519_msks"
    (ssh / "id_ed25519_msks").write_text("a key")
    assert unused_key_path() == ssh / "id_ed25519_msks2"
    (ssh / "id_ed25519_msks2.pub").write_text("a public half")
    (ssh / "id_ed25519_msks3").write_text("a key")
    assert unused_key_path() == ssh / "id_ed25519_msks4"


def test_a_pinned_identity_file_darkens_both_buttons(qt, monkeypatch):
    """A pinned identity file (#1226): its row's side widget goes
    dark under the pin, and both buttons sit in it — Browse… and
    **Create new key…** alike, since a made key could not apply."""
    from PySide6 import QtWidgets

    page, _held = page_over(qt)
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", "/env-key")
    page.load()
    side = page.identity.sides["identity_file"]
    assert side.isEnabled() is False
    assert side.isAncestorOf(
        page.findChild(QtWidgets.QPushButton, "browse-identity_file")
    )
    assert side.isAncestorOf(
        page.findChild(QtWidgets.QPushButton, "new-identity_file")
    )


def test_show_identity_opens_the_strip_on_identity(qt) -> None:
    """The create dialog's key notice's answer (#1240): the settings
    page opens on its Identity subtab, where the key files and
    **Create new key…** stand."""
    from msks.client.gui import app as gui_app

    conf = launched(qt)
    held, _fake = controller(qt, conf.doc)
    from msks.client.gui.settingspage import SettingsPage

    page = SettingsPage(held, conf)
    shown: list = []

    class Win:
        def centralWidget(self) -> object:  # noqa: N802
            return self

        def setCurrentWidget(self, widget) -> None:  # noqa: N802
            shown.append(widget)

        def showNormal(self) -> None:  # noqa: N802
            pass

        def raise_(self) -> None:
            pass

        def activateWindow(self) -> None:  # noqa: N802
            pass

    identity = page.panels.index(page.identity)
    from PySide6 import QtWidgets

    gui_app.show_settings_page(Win(), {"settings": page}, "identity")
    assert shown == [page]
    assert page.bar.currentIndex() == identity
    current = page.stack.currentWidget()
    assert isinstance(current, QtWidgets.QScrollArea)
    assert current.widget() is page.identity
    # The opener over a listing: the same page, the same subtab.
    gui_app.open_identity_settings(Win(), {"settings": page}, page.status)
    assert shown == [page, page]
    assert page.bar.currentIndex() == identity


def test_set_up_a_key_under_no_file_flashes_and_stays(qt) -> None:
    """A launch with no file to write (#1240, #1226): the Identity
    subtab stands dark there, so the opener flashes the variable's
    way on the listing's status line and the page is not shown."""
    from msks.client.config import NO_CONFIG
    from msks.client.gui import app as gui_app

    conf = launched(qt, text="")
    conf.config_path = NO_CONFIG
    held, _fake = controller(qt, conf.doc)
    from msks.client.gui.settingspage import SettingsPage

    page = SettingsPage(held, conf)
    shown: list = []
    flashed: list = []

    class Win:
        def centralWidget(self) -> object:  # noqa: N802
            return self

        def setCurrentWidget(self, widget) -> None:  # noqa: N802
            shown.append(widget)

        def showNormal(self) -> None:  # noqa: N802
            pass

        def raise_(self) -> None:
            pass

        def activateWindow(self) -> None:  # noqa: N802
            pass

    class Listing:
        def flash(self, message: str, **_flags) -> None:
            flashed.append(message)

    gui_app.open_identity_settings(Win(), {"settings": page}, Listing())
    assert shown == []
    assert flashed == [
        "--config=none reads and writes no file, so the settings cannot "
        "save a key: set MSKSC_IDENTITY_FILE in your shell and relaunch"
    ]


def test_create_new_key_refuses_under_a_pinned_key(qt, monkeypatch) -> None:
    """A shell export pinning either key file refuses the button before
    the save dialog opens (#1240): the pair is what Apply writes, a
    pinned field's edit is dropped, and the new key would be saved as
    one half and never planted. The note names the variable; nothing
    is made and nothing is dirty."""
    from PySide6 import QtWidgets

    page, _held = page_over(qt)
    monkeypatch.setenv("MSKSC_PUBKEY_FILE", "/env-key.pub")
    page.load()
    button = page.findChild(QtWidgets.QPushButton, "new-identity_file")
    assert button.isEnabled()  # the identity file's row is free
    calls = keygen_seams(monkeypatch, "/never/picked")
    button.click()
    assert calls == []  # no save dialog, no ssh-keygen
    assert page.identity.note.text() == (
        "A new key cannot be saved: MSKSC_PUBKEY_FILE pins this setting; "
        "the page cannot change it. Point the variable at a key instead."
    )
    assert not page.identity.note.isHidden()
    assert field(page, "identity", "identity_file").text() == ""
    assert page.dirty is False
    # The identity file's own pin darkens the button itself: the
    # row's side widget holds both buttons, so a click on it reaches
    # nothing, and the reseed has cleared the note.
    monkeypatch.setenv("MSKSC_IDENTITY_FILE", "/env-key")
    page.load()
    assert button.isEnabled() is False
    button.click()
    assert page.identity.note.isHidden()
    assert calls == []
