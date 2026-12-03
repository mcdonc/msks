"""The suite's resolver guard (#1342): the contract the conftest
fixture pins — a name the hosts file cannot answer is refused at
once, and the daemon's real port is never dialed by the unit
suite. The guard exists because the version-skew probe's lookup
of a fake host (``daemon``, ``lab``) blocks its executor thread
until the host's resolver gives up: 3.6-8s per lookup on a dev
host with nscd, a cost the connect timeout cannot cancel. These
tests run under the guard (it is autouse), so each asserts the
shape the whole suite relies on: names fail fast with the
resolver's own error, port 8660 fails with the guard's named
refusal, and every other address resolves as before.
"""

import asyncio
import socket

import pytest


def test_a_fake_host_is_refused_at_once() -> None:
    with pytest.raises(socket.gaierror, match="Name or service not known"):
        socket.getaddrinfo("lab", 8661)


def test_the_daemon_port_is_never_dialed() -> None:
    """The operator's daemon serves 8660 for real: the unit suite
    neither listens there nor connects to it, and the guard is the
    enforcement — a resolution for the port fails with the reason
    in the error, whatever the address."""
    with pytest.raises(socket.gaierror, match="the unit suite never dials"):
        socket.getaddrinfo("127.0.0.1", 8660)


def test_other_addresses_resolve_as_before() -> None:
    """The guard passes traffic that is not the daemon's port
    through to the real resolver: the suite's own local servers
    (``localhost``, loopback, a port of their own) keep
    working."""
    assert socket.getaddrinfo("127.0.0.1", 0)
    assert socket.getaddrinfo("localhost", 0)


async def test_the_event_loops_path_is_guarded_too() -> None:
    """The probe resolves through the running loop's executor
    (asyncio, via anyio): the guard holds on that path as well,
    the one the client actually takes."""
    loop = asyncio.get_running_loop()
    with pytest.raises(socket.gaierror, match="Name or service not known"):
        await loop.getaddrinfo("daemon", 8661)
