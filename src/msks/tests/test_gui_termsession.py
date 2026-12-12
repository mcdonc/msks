"""The PTY session behind a terminal tab (#951): a child on a
pseudo-terminal, driven against PTY fakes — no daemon, no Qt, no
libghostty-vt. The argv composition is pinned against the TUI's
own builder; the lifecycle arms (spawn, resize, exit, hang up)
run against real short-lived children on real pseudo-terminals.
"""

from __future__ import annotations

import errno
import fcntl
import os
import signal
import sys
import textwrap
import time

import pytest
from msks.client.gui import termsession as ts

#: A child that announces itself and then waits for its parent to
#: hang up: the stand-in for the ssh child a tab really spawns.
SLEEPER = textwrap.dedent(
    """
    import sys, time
    print("ready", flush=True)
    time.sleep(30)
    """
)

#: A child that answers whether SIGPIPE survived the exec: the
#: parent process ignores it, and a terminal's children must not.
#: A CPython child would re-ignore it at its own startup, so the
#: probe is sh — a shell keeps a signal ignored on entry and can
#: never reset it itself, which makes the inherited state plain.
#: POSIX-mode sh (bash on both CI platforms) prints
#: ``trap -- '' PIPE`` for an inherited ignore; the restored
#: default prints the bare default or nothing at all.
PIPED = "trap -p PIPE; echo probe-done"

#: The SIGINT twin of the PIPED probe (#1504): the parent ignores
#: the signal the way a shell's background-command setup does, and
#: a terminal's child must not keep the ignore — the pty's line
#: discipline delivers ^C as SIGINT, and an ignored SIGINT can
#: never interrupt the child. POSIX-mode sh prints
#: ``trap -- '' INT`` for an inherited ignore; the restored
#: default prints nothing at all.
INTERRUPTIBLE = "trap -p INT; echo probe-done"

#: A child that reads its terminal size and prints it: the
#: resize pin reads the child's own view of the window.
SIZER = textwrap.dedent(
    """
    import fcntl, struct, sys, termios
    for _ in sys.stdin:
        packed = bytearray(8)
        fcntl.ioctl(0, termios.TIOCGWINSZ, packed)
        rows, cols, _, _ = struct.unpack("HHHH", packed)
        print(f"{rows} {cols}", flush=True)
    """
)


def spawn(code: str, **kwargs) -> ts.PtySession:
    """One session on a Python child running ``code``."""
    return ts.PtySession([sys.executable, "-c", code], **kwargs)


def drain_until(
    session: ts.PtySession, needle: bytes, budget: float = 5.0
) -> bytes:
    """Drain in a loop until ``needle`` shows up or the budget
    runs out — a PTY child announces itself on its own schedule."""
    deadline = time.monotonic() + budget
    seen = b""
    while time.monotonic() < deadline:
        got = session.drain()
        if got:
            seen += got
            if needle in seen:
                return seen
        time.sleep(0.02)
    pytest.fail(f"{needle!r} never arrived; saw {seen!r}")


def test_a_session_spawns_and_exposes_the_master() -> None:
    """The spawn (#951): the child runs on a fresh pseudo-terminal
    whose master fd comes back non-blocking — the fd the tab's
    QSocketNotifier will watch — and the child sees the terminal
    type the emulator answers."""
    session = ts.PtySession(
        [
            sys.executable,
            "-c",
            "import os; print(os.environ['TERM'], os.isatty(0))",
        ]
    )
    try:
        assert session.child_pid is not None
        assert session.master_fd is not None  # the pty stands
        flags = fcntl.fcntl(session.master_fd, fcntl.F_GETFL)
        assert flags & os.O_NONBLOCK
        out = drain_until(session, b"256color True")
        assert b"xterm-256color True" in out
    finally:
        session.close()


def test_the_child_carries_the_terminal_advertisement() -> None:
    """The session's advertisement (#1302): the child sees TERM —
    the xterm-256color vocabulary the emulator answers — beside
    the emulator's name and the color-depth claim, with pi's
    image answer pinned to none because the painter draws no
    images. The ssh child forwards the names into the workspace
    (:data:`msks.client.ssh.FORWARDED_ENV`), so the programs
    inside feature-detect the terminal they render through."""
    session = ts.PtySession(
        [
            sys.executable,
            "-c",
            "import os; print(os.environ['TERM'], os.isatty(0)); "
            "print(os.environ['TERM_PROGRAM']); "
            "print(os.environ['COLORTERM']); "
            "print(os.environ['PI_IMAGE_PROTOCOL'])",
        ]
    )
    try:
        out = drain_until(session, b"none")
        assert out.split() == [
            b"xterm-256color",
            b"True",
            b"ghostty",
            b"truecolor",
            b"none",
        ]
    finally:
        session.close()


def test_the_advertisement_names_are_the_forwarded_names() -> None:
    """The names the session advertises (#1302) are the names the
    ssh child forwards into the workspace
    (:data:`msks.client.ssh.FORWARDED_ENV`): a name forwarded but
    never set crosses as nothing, and a name set but never
    forwarded stays inside the child. The names read off the
    module's own string constants, TERM excepted — it crosses
    through the pty request on its own — and the child-env test
    above pins the values."""
    from msks.client.ssh import FORWARDED_ENV

    advertised = {
        name
        for name, value in vars(ts).items()
        if isinstance(value, str) and name.isupper() and name != "TERM"
    }
    assert advertised == set(FORWARDED_ENV)


def test_the_exec_failure_answers_127() -> None:
    """A child that cannot exec (#951): a missing binary, an
    empty argv, and a NUL inside the argv all answer the
    conventional 127 through the observable drain."""
    for argv in (["/no/such/binary"], [], ["bad\x00argv"]):
        session = ts.PtySession(argv)
        try:
            deadline = time.monotonic() + 5.0
            while not session.exited and time.monotonic() < deadline:
                session.drain()
                time.sleep(0.02)
            session.reap()
            assert session.exit_status == 127
        finally:
            session.close()


def test_a_resize_reaches_the_child() -> None:
    """A resize (#951): TIOCSWINSZ on the master is the child's
    own view of its window — the sizer child reads the grid it
    was spawned with, then reads it again after a resize."""
    session = spawn(SIZER, cols=80, rows=24)
    try:
        session.write(b"\n")
        drain_until(session, b"24 80")
        session.resize(120, 40, 10, 20)
        session.write(b"\n")
        drain_until(session, b"40 120")
    finally:
        session.close()


def test_the_child_regains_default_sigpipe() -> None:
    """The child's dispositions (#951): CPython runs SIGPIPE
    ignored and the setting survives exec — the session restores
    the default the way real terminals do, or a pipeline's
    reader loses its EPIPE."""
    session = ts.PtySession(["sh", "-c", PIPED])
    try:
        out = drain_until(session, b"probe-done")
        assert b"'' PIPE" not in out  # no ignored disposition left
    finally:
        session.close()


def test_the_child_regains_default_sigint() -> None:
    """The child's dispositions (#1504): a parent that runs SIGINT
    ignored hands the ignore to every child it execs, and the
    setting survives exec — the session restores the default the
    way real terminals do, or the pty's ^C never interrupts the
    child. The background pre-flight suite ran exactly this shape:
    bash starts background commands with SIGINT ignored."""
    was = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        session = ts.PtySession(["sh", "-c", INTERRUPTIBLE])
        try:
            out = drain_until(session, b"probe-done")
            assert b"'' INT" not in out  # no ignored disposition left
        finally:
            session.close()
    finally:
        signal.signal(signal.SIGINT, was)


def test_a_resize_after_close_answers_nothing() -> None:
    """The closed-session arms (#951): resize and write after
    close answer nothing, and drain reports the child gone."""
    session = spawn(SLEEPER)
    drain_until(session, b"ready")
    session.close()
    assert session.master_fd is None
    session.resize(80, 24, 10, 20)
    session.write(b"x")
    assert session.drain() is None
    assert session.read_available() is None  # standalone-safe too
    assert session.exited is False  # close() reaped it instead
    session.close()  # idempotent: both fds and child already gone


def reap_until(session, want: int) -> None:
    """Poll :meth:`PtySession.reap` until the child answers the
    status it died with: the slave's fds can close before the
    kernel makes the child waitable, so one non-blocking reap
    may read no status while the exit is already marked (#951,
    the CI race this closes)."""
    deadline = time.monotonic() + 5.0
    while session.exit_status is None and time.monotonic() < deadline:
        session.reap()
        time.sleep(0.02)
    assert session.exit_status == want


def test_the_child_exit_is_visible() -> None:
    """The exit's visibility (#951): a child that quits on its
    own delivers its last output, EOF marks the session exited,
    and the exit status reads back — plain exit, signaled death,
    and a hang up that traps HUP all answer their own codes."""
    session = ts.PtySession(
        [sys.executable, "-c", 'print("bye", flush=True); raise SystemExit(7)']
    )
    out = drain_until(session, b"bye")
    assert b"bye" in out
    deadline = time.monotonic() + 5.0
    while not session.exited and time.monotonic() < deadline:
        session.drain()
        time.sleep(0.02)
    assert session.exited
    reap_until(session, 7)
    # The end released the master: an explicit close is now a
    # no-op, not an fd leak.
    assert session.master_fd is None
    session.close()

    killed = ts.PtySession(
        [
            sys.executable,
            "-c",
            "import os, signal; os.kill(os.getpid(), signal.SIGTERM)",
        ]
    )
    try:
        deadline = time.monotonic() + 5.0
        while not killed.exited and time.monotonic() < deadline:
            killed.drain()
            time.sleep(0.02)
        reap_until(killed, 128 + signal.SIGTERM)
    finally:
        killed.close()


def test_an_eio_read_marks_the_session_exited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linux's kernel answers EIO, not a clean EOF, once the
    slave side closes (#951): the OSError arm delivers the
    finished word whatever the host's own kernel answers —
    darwin's empty read is the arm beside it, and each host's
    kernel reaches only one of the two. The fake makes the Linux
    arm deterministic everywhere (#1038)."""
    session = ts.PtySession([sys.executable, "-c", SLEEPER])
    try:
        out = drain_until(session, b"ready")
        assert b"ready" in out

        def eio(fd: int, count: int) -> bytes:
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(ts.os, "read", eio)
        data, finished = session.read_once()
        assert finished is True and data is None
        assert session.exited
    finally:
        session.close()


def test_a_hup_trapping_child_is_killed_after_grace() -> None:
    """The hang-up escalation (#951): closing the master SIGHUPs
    the child's group; a child that ignores HUP gets the grace
    period and then SIGKILL — the close returns, and the status
    answers the signal."""
    code = textwrap.dedent(
        """
        import signal, time
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        print("ready", flush=True)
        time.sleep(30)
        """
    )
    session = spawn(code)
    drain_until(session, b"ready")
    started = time.monotonic()
    session.close(grace=0.3)
    assert time.monotonic() - started < 10.0
    assert session.child_pid is None
    assert session.exit_status == 128 + signal.SIGKILL


def test_a_child_that_exits_within_grace_is_waited() -> None:
    """The grace loop's good arm (#951): a child that answers the
    HUP inside the grace period is reaped there — no kill, no
    signal status, and the plain exit code stands."""
    code = textwrap.dedent(
        """
        import signal, time
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        print("ready", flush=True)
        time.sleep(0.1)
        """
    )
    session = spawn(code)
    drain_until(session, b"ready")
    session.close(grace=5.0)
    assert session.exit_status in (0, 128 + signal.SIGHUP)


def test_reap_answers_when_the_child_was_collected_elsewhere() -> None:
    """The reap's defensive arm (#951): a child another waitpid
    already collected — the session still holds its pid — answers
    ChildProcessError, and the session drops the pid instead of
    raising."""
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)  # collected: the pid is gone for good
    session = spawn(SLEEPER)
    drain_until(session, b"ready")
    held = session.child_pid
    session.close(grace=0.3)
    assert session.child_pid is None
    session.child_pid = pid  # a pid that is no longer ours
    session.reap()
    assert session.child_pid is None
    assert held is not None


def test_write_swallows_a_dead_master() -> None:
    """The write's refusal arm (#951): a master closed behind the
    session's back answers EBADF, and the write swallows it and
    returns — the same arm a full kernel buffer's EAGAIN takes,
    pinned here where it does not depend on buffer timing."""
    session = spawn(SLEEPER)
    drain_until(session, b"ready")
    assert session.master_fd is not None  # the pty stands
    os.close(session.master_fd)  # behind the session's back
    session.write(b"gone")  # swallowed, never raised
    session.master_fd = None  # close() must not close it twice
    session.close()
    assert session.exited is False


def test_write_never_blocks_the_gui() -> None:
    """The write's best-effort contract (#951): a megabyte into a
    child that reads nothing returns promptly — whatever the
    kernel took, the write drops the rest instead of blocking
    the GUI thread. How much the buffer takes is the platform's
    business; the return is the contract."""
    session = spawn(SLEEPER)
    drain_until(session, b"ready")
    try:
        started = time.monotonic()
        session.write(b"x" * (1 << 20))
        assert time.monotonic() - started < 5.0
        assert session.exited is False
    finally:
        session.close()


def test_the_initial_geometry_is_set_on_spawn() -> None:
    """The spawn's geometry (#951): the cols/rows/cell pair the
    constructor takes reaches the child's window through the same
    TIOCSWINSZ path a resize takes — pixels included, for the
    programs that want them."""
    code = textwrap.dedent(
        """
        import fcntl, struct, termios
        packed = bytearray(8)
        fcntl.ioctl(0, termios.TIOCGWINSZ, packed)
        rows, cols, xp, yp = struct.unpack("HHHH", packed)
        print(f"{rows} {cols} {xp} {yp}", flush=True)
        """
    )
    session = ts.PtySession(
        [sys.executable, "-c", code],
        cols=100,
        rows=50,
        cell_width=8,
        cell_height=16,
    )
    try:
        out = drain_until(session, b"50 100 800 800")
        assert b"50 100 800 800" in out
    finally:
        session.close()


def test_drain_after_the_child_gone_stays_none() -> None:
    """The drain's post-exit arm (#951): once EOF marked the
    session exited, drain keeps answering None — the tab's
    notifier stops here."""
    session = ts.PtySession([sys.executable, "-c", "print('x', flush=True)"])
    try:
        deadline = time.monotonic() + 5.0
        while not session.exited and time.monotonic() < deadline:
            session.drain()
            time.sleep(0.02)
        assert session.drain() is None
    finally:
        session.close()


def test_a_module_free_of_qt_and_msks_imports() -> None:
    """The session's purity (#951): the module imports nothing
    from PySide6 and nothing from msks — the tab integration
    composes the ssh argv; the session only runs it."""
    import ast

    source = ts.__file__
    tree = ast.parse(open(source).read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # A relative import (level > 0) is an msks import by
            # definition, whatever name it carries.
            if node.level > 0:
                imported.add("msks")
            elif node.module:
                imported.add(node.module.split(".")[0])
    assert not imported & {"PySide6", "msks"}
