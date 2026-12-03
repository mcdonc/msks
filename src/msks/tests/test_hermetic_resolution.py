"""The suite's socket guards (#1342): the contract the conftest
fixture pins — a name the hosts file cannot answer is refused at
once, and the daemon's real port is never bound or connected by
the unit suite.

The name guard exists because the version-skew probe's lookup of
a fake host (``daemon``, ``lab``) blocks its executor thread
until the host's resolver gives up: 3.6-8s per lookup on a dev
host with nscd, a cost the connect timeout cannot cancel. The
port guard exists because the operator's daemon serves 8660 for
real: the unit suite must never listen on it or connect to it,
and the guard is the enforcement.

Which test carries which pin: the port tests fail without the
fixture (the refusal's message is the guard's own), while the
name tests pass without it on a host whose resolver also refuses
the fake names — only slower, and instantly on a host whose
resolver fails fast. The name guard's pin is the suite's own
runtime, not a red test; the load-bearing pins here are the port
ones.
"""

import asyncio
import socket

import pytest


def test_a_fake_host_is_refused_at_once() -> None:
    with pytest.raises(socket.gaierror, match="Name or service not known"):
        socket.getaddrinfo("lab", 8661)


def test_the_daemon_port_is_never_connected() -> None:
    """A dial to the port is refused before it reaches the
    network, whatever the address form — the numeric literal
    never consults the resolver, so the refusal must sit at the
    socket itself."""
    with pytest.raises(
        ConnectionRefusedError, match="the unit suite never touches"
    ):
        socket.create_connection(("127.0.0.1", 8660), timeout=0.3)


def test_the_daemon_port_is_never_listened_on() -> None:
    """A listen on the port is refused the same way: the unit
    suite never takes the operator's port, in either direction."""
    with pytest.raises(OSError, match="the unit suite never touches"):
        server = socket.socket()
        try:
            server.bind(("127.0.0.1", 8660))
        finally:
            server.close()


def test_other_addresses_resolve_and_connect_as_before() -> None:
    """The guards pass traffic that is not the daemon's port
    through to the real resolver and the real socket: the suite's
    own local servers (``localhost``, loopback, a port of their
    own) keep working."""
    assert socket.getaddrinfo("127.0.0.1", 0)
    assert socket.getaddrinfo("localhost", 0)
    server = socket.socket()
    try:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            pass
    finally:
        server.close()


async def test_the_event_loops_resolution_is_guarded() -> None:
    """The probe resolves through the running loop's executor
    (asyncio, via anyio): the name guard holds on that path, the
    one the client's probe actually takes."""
    loop = asyncio.get_running_loop()
    with pytest.raises(socket.gaierror, match="Name or service not known"):
        await loop.getaddrinfo("daemon", 8661)


async def test_the_event_loops_dial_is_guarded() -> None:
    """The client's dial path (httpx, via anyio, lands on the
    loop's create_connection): a numeric-literal dial never
    consults the resolver, and the port guard holds there — the
    enforcement the whole suite leans on."""
    with pytest.raises(OSError, match="the unit suite never touches"):
        await asyncio.open_connection("127.0.0.1", 8660)
