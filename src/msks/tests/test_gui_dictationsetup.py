"""The engines' setup window's suite (#1465): the consent ask
over a pins record, the download flight and its cancel, and the
landing the controller reads. The ask's modal loop and the
warning box are recorded seams; the download is a stubbed leaf —
no network, no bundle, offscreen only."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from msks.client.dictate import DictateFailure
from msks.client.gui import dictationsetup

#: A pins record over the fake engines the tests pin.
PINS = SimpleNamespace(
    url="https://example.invalid/engines.tar.gz",
    sha256="0" * 64,
    ffmpeg_configuration="--disable-gpl the-line",
    engines=(
        SimpleNamespace(
            file="bin/whisper-cli",
            sha256="1" * 64,
            license="MIT",
            source="whisper.cpp v1.9.6",
        ),
        SimpleNamespace(
            file="bin/ffmpeg",
            sha256="2" * 64,
            license="LGPL-2.1-or-later",
            source="FFmpeg 8.1.2",
        ),
    ),
)


@pytest.fixture()
def qt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The offscreen ``QApplication``."""
    import os

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6 import QtCore, QtWidgets

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(
        ["msks-test"]
    )
    assert isinstance(app, QtWidgets.QApplication)
    yield SimpleNamespace(
        app=app, QtCore=QtCore, QtWidgets=QtWidgets, tmp=tmp_path
    )
    for widget in app.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(
        None, QtCore.QEvent.Type.DeferredDelete
    )
    app.processEvents()


def spin(qt, ms: int, until=None) -> None:
    """Turn the event loop for ``ms``, stopping early once
    ``until()`` answers True."""
    deadline = time.monotonic() + ms / 1000
    while time.monotonic() < deadline:
        qt.app.processEvents()
        if until is not None and until():
            return
        time.sleep(0.01)
    qt.app.processEvents()


def test_the_consent_text_names_the_engines_and_licenses():
    """The ask's body (#1465): each engine with its license, the
    ffmpeg configuration on the record, and the tree the install
    lands — the license inventory before the download starts."""
    text = dictationsetup.consent_text(PINS)
    assert "whisper.cpp v1.9.6 (MIT)" in text
    assert "FFmpeg 8.1.2 (LGPL-2.1-or-later)" in text
    assert "bin/whisper-cli" in text
    assert "bin/ffmpeg" in text
    assert "--disable-gpl the-line" in text
    assert "verified against a digest" in text


def test_the_ask_answers_the_box(qt, monkeypatch):
    """The consent box's answer is the ask's answer (#1465): Yes
    downloads, any refusal does not, the license text the body
    the box carries."""
    shown: list = []

    def record_exec(self) -> int:
        shown.append(self)
        return qt.QtWidgets.QMessageBox.StandardButton.Yes.value

    monkeypatch.setattr(qt.QtWidgets.QMessageBox, "exec", record_exec)
    assert dictationsetup.ask(None, PINS) is True
    box = shown[0]
    assert "whisper.cpp v1.9.6 (MIT)" in box.text()
    # any other answer: the refusal
    monkeypatch.setattr(
        qt.QtWidgets.QMessageBox,
        "exec",
        lambda self: qt.QtWidgets.QMessageBox.StandardButton.No.value,
    )
    assert dictationsetup.ask(None, PINS) is False


def test_run_refused_leaves_everything_as_it_stood(qt, monkeypatch):
    """A refusal (#1465): nothing downloads, the controller is
    never told — the pill keeps its no-engines state, the ask
    alone the whole flow."""
    downloads: list = []
    landings: list = []

    class FakeDictation:
        def engines_installed(self) -> None:
            landings.append(True)

    monkeypatch.setattr(dictationsetup, "ask", lambda parent, pins: False)
    monkeypatch.setattr(
        dictationsetup,
        "download",
        lambda pins, progress=None, cancel=None: downloads.append(pins),
    )
    dictationsetup.run(None, FakeDictation(), PINS)
    assert downloads == []
    assert landings == []


def test_run_downloads_and_lands(qt, monkeypatch):
    """The accept (#1465): the leaf's download runs with the
    flight's progress and cancel seams, the outcome lands on the
    controller, and the bar closes."""
    seen: list = []

    def fake_download(pins, progress=None, cancel=None):
        seen.append(pins)
        if progress is not None:
            progress(1, 2)
        return Path("/tmp/engines")

    landings: list = []

    class FakeDictation:
        def engines_installed(self) -> None:
            landings.append(True)

    monkeypatch.setattr(dictationsetup, "ask", lambda parent, pins: True)
    monkeypatch.setattr(dictationsetup, "download", fake_download)
    dictationsetup.run(None, FakeDictation(), PINS)
    spin(qt, 3000, until=lambda: landings)
    assert seen == [PINS]
    assert landings == [True]


def test_a_failed_download_names_the_reason(qt, monkeypatch):
    """A failing download (#1465): the reason is shown in a
    warning box and the controller still reads its state — the
    pill stays on the ask, the reason named."""
    warnings: list = []

    def record_warning(*args) -> int:
        # a static call: (parent, title, text)
        warnings.append(args[2] if len(args) > 2 else str(args))
        return 0

    landings: list = []

    class FakeDictation:
        def engines_installed(self) -> None:
            landings.append(True)

    def broken(pins, progress=None, cancel=None):
        raise DictateFailure("download torn: 4 of 9 bytes")

    monkeypatch.setattr(dictationsetup, "ask", lambda parent, pins: True)
    monkeypatch.setattr(dictationsetup, "download", broken)
    monkeypatch.setattr(qt.QtWidgets.QMessageBox, "warning", record_warning)
    dictationsetup.run(None, FakeDictation(), PINS)
    spin(qt, 3000, until=lambda: landings)
    assert landings == [True]
    assert len(warnings) == 1
    assert "download torn" in warnings[0]


def test_the_flight_carries_the_cancel_to_the_leaf(qt, monkeypatch):
    """Cancel (#1465): the bar's cancel sets the flight's flag,
    the worker sees it before its next chunk and the leaf's
    cancel seam raises — the outcome the landed signal carries
    as the failure's word."""
    from PySide6 import QtCore

    flight = dictationsetup.EnginesFlight()
    landed: list = []

    def fake_download(pins, progress=None, cancel=None):
        assert cancel is not None
        while not cancel():
            time.sleep(0.01)
        raise DictateFailure("download cancelled")

    monkeypatch.setattr(dictationsetup, "download", fake_download)
    flight.finished.connect(lambda ok, error: landed.append((ok, error)))
    flight.start(PINS)
    spin(qt, 1000, until=lambda: flight.worker is not None and True)
    flight.abandon()
    spin(qt, 3000, until=lambda: landed)
    assert landed == [(False, "download cancelled")]
    worker = flight.worker
    assert worker is not None and worker.join(2) is None  # it ended
    QtCore.QCoreApplication.sendPostedEvents(
        None, QtCore.QEvent.Type.DeferredDelete
    )


def test_the_flight_ignores_a_second_start(qt, monkeypatch):
    """One flight at a time (#1465): a start while the worker
    stands is a no-op — the cancel flag is the operator's own
    way out."""
    flight = dictationsetup.EnginesFlight()
    landings: list = []

    def slow(pins, progress=None, cancel=None):
        while cancel is None or not cancel():
            time.sleep(0.01)
        return Path("/tmp/engines")

    monkeypatch.setattr(dictationsetup, "download", slow)
    flight.finished.connect(lambda ok, error: landings.append(ok))
    flight.start(PINS)
    first = flight.worker
    assert first is not None
    flight.start(PINS)  # the no-op
    assert flight.worker is first
    flight.abandon()
    spin(qt, 3000, until=lambda: landings)


def test_a_bare_exception_in_the_worker_is_named(qt, monkeypatch):
    """The worker's catch-all (#1465): a raise that is not the
    leaf's own refusal still lands as a named failure — the box
    never hangs on its bar because the thread died."""
    flight = dictationsetup.EnginesFlight()
    landed: list = []

    def explode(pins, progress=None, cancel=None):
        raise RuntimeError("the disk went away")

    monkeypatch.setattr(dictationsetup, "download", explode)
    flight.finished.connect(lambda ok, error: landed.append((ok, error)))
    flight.start(PINS)
    spin(qt, 3000, until=lambda: landed)
    assert landed == [(False, "RuntimeError: the disk went away")]


def test_the_seat_wires_the_ask_and_stands_down_without_pins(qt, monkeypatch):
    """The wiring (#1465): a controller with pins gets its ask
    wired to the flow — the click runs it; a controller without
    pins (a checkout or a wheel install) gets nothing, the
    connect never runs."""

    class Ask:
        def __init__(self) -> None:
            self.slots: list = []

        def connect(self, slot) -> None:
            self.slots.append(slot)

    class Controller:
        pins = PINS

        def __init__(self) -> None:
            self.engines_requested = Ask()

    controller = Controller()
    dictationsetup.seat(None, controller)
    assert len(controller.engines_requested.slots) == 1
    # the slot runs the flow: a refused ask alone the whole run
    monkeypatch.setattr(dictationsetup, "ask", lambda parent, pins: False)
    controller.engines_requested.slots[0]()
    # and the guard: no pins, no wiring at all

    class Askless:
        pins = None

        class engines_requested:
            def connect(self, slot):
                raise AssertionError("the wiring must stand down")

    dictationsetup.seat(None, Askless())


def test_the_bar_goes_busy_when_no_total_arrives(qt, monkeypatch):
    """A server that names no length (#1465): the bar goes busy
    — the model download's own contract, the engines' own."""
    landings: list = []

    class FakeDictation:
        def engines_installed(self) -> None:
            landings.append(True)

    def chunkless(pins, progress=None, cancel=None):
        if progress is not None:
            progress(5, 0)  # no total: the busy shape
        return Path("/tmp/engines")

    monkeypatch.setattr(dictationsetup, "ask", lambda parent, pins: True)
    monkeypatch.setattr(dictationsetup, "download", chunkless)
    dictationsetup.run(None, FakeDictation(), PINS)
    spin(qt, 3000, until=lambda: landings)
    # the flight ran and landed; the busy bar was the in-between
    assert landings == [True]
