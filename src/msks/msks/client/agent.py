"""A transient ssh-agent serving one workspace identity.

``msks ssh`` stages the workspace's private key in memory and hands
ssh an agent socket (``-o IdentityAgent=...``). The OpenSSH client
closes every inherited descriptor at startup, so a key passed as an
fd (``-i /proc/self/fd/<n>``) never survives to authentication —
but ssh opens the agent socket itself, after that cleanup. This
module is that agent: it speaks the ssh-agent wire protocol
(draft-miller-ssh-agent) for exactly two operations — list the
identity, and sign with it — and refuses everything else.

The key material never becomes a file. The socket lives in a
mode-0700 temporary directory and is removed with it; the private
half stays a Python object in process memory.

The module also speaks the protocol from the other side (#490):
when the operator's own agent — the one ``SSH_AUTH_SOCK`` names —
holds the workspace's key, the session adopts it
(:func:`adopt`) instead of staging anything, and the identities
it lists (:func:`listed_lines`, the question ``ssh-add -L`` asks)
are how the match is decided — on key material, never on file
paths.
"""

import base64
import os
import shutil
import socket
import socketserver
import struct
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
)

#: Protocol message types this agent answers (draft-miller-ssh-agent).
REQUEST_IDENTITIES = 11
IDENTITIES_ANSWER = 12
SIGN_REQUEST = 13
SIGN_RESPONSE = 14
FAILURE = 5

#: The sign-request flag bits that select an RSA digest (all other
#: flags are none this agent needs to honor: constrained signing and
#: extension-awareness are refused as FAILURE above).
RSA_SHA2_256 = 2
RSA_SHA2_512 = 4

#: One protocol message is at most this long; a bigger length field is
#: a broken peer, and the connection closes instead of allocating.
MAX_MESSAGE = 1 << 16

#: The ECDSA curves the agent signs, by their wire names — the
#: three NIST curves OpenSSH clients offer (P-256/384/521; the
#: operator's own key may carry any of them — the guest's sshd
#: stays the authority, so the agent follows OpenSSH's existing
#: set).
CURVE_NAMES = {
    ec.SECP256R1: "ecdsa-sha2-nistp256",
    ec.SECP384R1: "ecdsa-sha2-nistp384",
    ec.SECP521R1: "ecdsa-sha2-nistp521",
}


def wire_string(data: bytes) -> bytes:
    """One ssh wire ``string``: length-prefixed bytes."""
    return struct.pack(">I", len(data)) + data


def frame(payload: bytes) -> bytes:
    """One agent protocol frame: length-prefixed payload."""
    return wire_string(payload)


class Reader:
    """Sequential reads over one message payload."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.offset = 0

    def uint32(self) -> int:
        """The next uint32; raises ValueError past the payload's end."""
        if self.offset + 4 > len(self.payload):
            raise ValueError("uint32 past end")
        (value,) = struct.unpack_from(">I", self.payload, self.offset)
        self.offset += 4
        return value

    def string(self) -> bytes:
        """The next wire ``string``."""
        length = self.uint32()
        if self.offset + length > len(self.payload):
            raise ValueError("string past end")
        data = self.payload[self.offset : self.offset + length]
        self.offset += length
        return data


def load_private(pem: str):
    """The private key object from its OpenSSH-format PEM half."""
    return serialization.load_ssh_private_key(pem.encode(), password=None)


def signable(private) -> bool:
    """Whether the agent can stage this private half — the check
    the operator-identity resolution uses, so a key that loads but
    cannot sign (a curve or type this agent has no signer for)
    declines to the next resolution rung instead of planting a
    workspace the sugar commands then cannot enter."""
    if isinstance(private, (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey)):
        return True
    return (
        isinstance(private, ec.EllipticCurvePrivateKey)
        and type(private.curve) in CURVE_NAMES
    )


def public_parts(private) -> tuple[bytes, str]:
    """(wire blob, algorithm name) of the private key's public half.

    The blob is what the agent's identity listing carries — the
    base64-decoded body of the authorized_keys line, with the key
    type embedded as its first string.
    """
    line = (
        private.public_key()
        .public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )
        .decode()
    )
    algo, encoded = line.split()[:2]
    return base64.b64decode(encoded), algo


def mpint(value: int) -> bytes:
    """One ssh wire ``mpint``: two's complement, negative-able —
    every value this agent signs is positive, so a leading zero byte
    keeps the high bit clear."""
    data = value.to_bytes((value.bit_length() + 8) // 8, "big")
    return wire_string(data)


def signature(algo: str, sig: bytes) -> bytes:
    """The signature blob a sign response carries: the algorithm
    name and the raw signature, each a wire string."""
    return wire_string(algo.encode()) + wire_string(sig)


def sign(private, challenge: bytes, flags: int) -> bytes | None:
    """Sign ``challenge`` and return the algorithm-tagged blob, or
    None when the request's flag bits ask for a signature this
    agent refuses to make: an unpinned RSA digest (SHA-1), or an
    invalid combination. Answering either wrong would send the
    client a signature its server rejects with no agent-side
    clue."""
    if isinstance(private, ed25519.Ed25519PrivateKey):
        return signature("ssh-ed25519", private.sign(challenge))
    if isinstance(private, ec.EllipticCurvePrivateKey):
        return ecdsa_signature(private, challenge)
    return rsa_signature(private, challenge, flags)


def ecdsa_signature(private, challenge: bytes) -> bytes:
    """The ECDSA signature blob: r and s as mpints under the curve's
    algorithm name."""
    raw = private.sign(challenge, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(raw)
    algo = CURVE_NAMES.get(type(private.curve))
    if algo is None:
        raise ValueError("unsupported ECDSA curve")
    return signature(algo, mpint(r) + mpint(s))


def rsa_signature(private, challenge: bytes, flags: int) -> bytes | None:
    """The RSA signature blob: PKCS#1 v1.5 under the digest the
    flag bits name. RFC 9987: no sha2 bit asks for SHA-1 (ssh-rsa)
    and both bits at once is no valid request — refused rather than
    mis-answered."""
    if flags == RSA_SHA2_256:
        digest, algo = hashes.SHA256(), "rsa-sha2-256"
    elif flags == RSA_SHA2_512:
        digest, algo = hashes.SHA512(), "rsa-sha2-512"
    else:
        return None
    sig = private.sign(challenge, padding.PKCS1v15(), digest)
    return signature(algo, sig)


class AgentServer(socketserver.ThreadingUnixStreamServer):
    """The agent: one identity, two answers, nothing else."""

    daemon_threads = True

    #: The public half's path, written beside the socket by
    #: :func:`serve` (ssh names the identity with ``-i`` under
    #: IdentitiesOnly; :class:`Adopted` carries the same name for
    #: the operator's agent).
    identity_path: str

    def __init__(self, socket_path: str, private, comment: str) -> None:
        self.private = private
        self.comment = comment
        self.blob, self.algo = public_parts(private)
        super().__init__(socket_path, AgentHandler)

    def dispatch(self, payload: bytes) -> bytes:
        """One request payload to its response payload."""
        try:
            return self.respond(payload)
        except ValueError, IndexError, TypeError:
            return struct.pack("B", FAILURE)

    def respond(self, payload: bytes) -> bytes:
        kind = payload[0]
        if kind == REQUEST_IDENTITIES:
            return self.identities()
        if kind == SIGN_REQUEST:
            return self.sign_response(payload)
        # A session-bind extension probe or anything unknown: ssh
        # treats a FAILURE answer as "the agent cannot" and moves on.
        return struct.pack("B", FAILURE)

    def identities(self) -> bytes:
        """The one identity this agent serves, with its comment."""
        body = wire_string(self.blob) + wire_string(self.comment.encode())
        return struct.pack(">BI", IDENTITIES_ANSWER, 1) + body

    def sign_response(self, payload: bytes) -> bytes:
        """Sign the challenge, but only for the served identity."""
        reader = Reader(payload)
        reader.offset = 1
        blob = reader.string()
        challenge = reader.string()
        flags = reader.uint32()
        if blob != self.blob:
            return struct.pack("B", FAILURE)
        sig = sign(self.private, challenge, flags)
        if sig is None:
            return struct.pack("B", FAILURE)
        return struct.pack("B", SIGN_RESPONSE) + wire_string(sig)


class AgentHandler(socketserver.BaseRequestHandler):
    """One agent connection: read frames, answer frames, until EOF."""

    def handle(self) -> None:
        try:
            self.exchange()
        except OSError:
            # The peer vanished mid-frame or between request and
            # reply (killed ssh, a reset forwarded-agent channel):
            # the connection ends — it is not an error to report.
            return

    def exchange(self) -> None:
        """Frames in, frames out, until the peer's EOF."""
        # The handler serves the one agent that owns it (its class
        # is the handler AgentServer's own super() call binds).
        assert isinstance(self.server, AgentServer)
        while True:
            payload = self.receive()
            if payload is None:
                return
            self.request.sendall(frame(self.server.dispatch(payload)))

    def receive(self) -> bytes | None:
        """One request payload, or None when the connection ends —
        EOF, a short read, or a length field past the ceiling."""
        header = self.read_exact(4)
        if header is None:
            return None
        (length,) = struct.unpack(">I", header)
        if not 1 <= length <= MAX_MESSAGE:
            return None
        return self.read_exact(length)

    def read_exact(self, count: int) -> bytes | None:
        """Exactly ``count`` bytes, or None on EOF/short read."""
        data = b""
        while len(data) < count:
            chunk = self.request.recv(count - len(data))
            if not chunk:
                return None
            data += chunk
        return data


@contextmanager
def serve(private, comment: str):
    """The served agent: a ``.socket_path`` holder for the duration.

    The server runs on its own thread (ssh is a blocking child), in a
    mode-0700 temporary directory that goes away with the socket.
    """
    directory = tempfile.mkdtemp(prefix="msks-agent-")
    server = None
    try:
        socket_path = str(Path(directory) / "agent.sock")
        server = AgentServer(socket_path, private, comment)
        os.chmod(socket_path, 0o600)
        # The public half as a file, so ssh can NAME the identity (-i
        # identity.pub) under IdentitiesOnly: ssh matches the agent's
        # listed key against this pubkey and signs through the socket —
        # the private half stays agent-resident. Public material is all
        # this file holds.
        server.identity_path = str(Path(directory) / "identity.pub")
        Path(server.identity_path).write_text(
            private.public_key()
            .public_bytes(
                encoding=serialization.Encoding.OpenSSH,
                format=serialization.PublicFormat.OpenSSH,
            )
            .decode()
            + "\n"
        )
    except BaseException:
        # A failure before the socket exists (a bind past the
        # AF_UNIX limit, a denied TMPDIR) cleans the tempdir and
        # raises its own error (#710) — the close only runs for a
        # server that was built, never as an UnboundLocalError
        # over the real refusal.
        if server is not None:
            server.server_close()
        shutil.rmtree(directory, ignore_errors=True)
        raise
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        shutil.rmtree(directory, ignore_errors=True)


def socket_mode(path: str) -> int:
    """The socket's permission bits (the 0600 forced at bind)."""
    return os.stat(path).st_mode & 0o777


#: How long the identity listing waits on the operator's agent
#: (#490): a live agent answers in milliseconds, and a wedged one
#: must decline the rung rather than hold the session's pre-flight
#: open.
LIST_TIMEOUT_S = 5.0


def listed_lines(path: str) -> list[str] | None:
    """The public lines of the identities the agent at ``path``
    lists — the question ``ssh-add -L`` asks, asked over the wire
    so no binary need be on PATH — or None when no live agent
    answers there (nothing listening on the socket, a wedged one
    past :data:`LIST_TIMEOUT_S`, an answer this parser refuses).

    Each line carries the algorithm and the base64 key body, the
    authorized_keys form, so callers compare on key material.
    """
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(LIST_TIMEOUT_S)
            sock.connect(path)
            sock.sendall(frame(struct.pack("B", REQUEST_IDENTITIES)))
            body = answer_payload(sock)
        if body is None or not body or body[0] != IDENTITIES_ANSWER:
            return None
        return identity_lines(body)
    except OSError, ValueError:
        return None


def answer_payload(sock: socket.socket) -> bytes | None:
    """One answer payload from the agent, or None on a short read
    or a length field past the message ceiling."""
    header = read_exact(sock, 4)
    if header is None:
        return None
    (length,) = struct.unpack(">I", header)
    if not 1 <= length <= MAX_MESSAGE:
        return None
    return read_exact(sock, length)


def read_exact(sock: socket.socket, count: int) -> bytes | None:
    """Exactly ``count`` bytes from the socket, or None on EOF or
    a short read — the client-side twin of the handler's own."""
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def identity_lines(body: bytes) -> list[str]:
    """The public lines of an IDENTITIES_ANSWER payload: one per
    listed identity, its embedded algorithm name and its blob as
    base64 — the form ``ssh-add -L`` prints and authorized_keys
    carries. The comment rides in the answer and stays out: it is
    provenance, not identity, the same rule a served line's
    comment follows. Every read goes through :class:`Reader`, so a
    short or lying body is the module's own ValueError — an answer
    this parser refuses, never a crash on untrusted input."""
    reader = Reader(body)
    reader.offset = 1
    count = reader.uint32()
    lines = []
    for _ in range(count):
        blob = reader.string()
        reader.string()
        algo = Reader(blob).string().decode()
        lines.append(f"{algo} {base64.b64encode(blob).decode()}")
    return lines


class Adopted:
    """An operator's agent adopted for one session (#490): the
    socket ssh signs through (``server_address`` — the attribute
    name the served transient agent carries, so the session paths
    treat the two holders alike) and the public half written where
    ssh names it (``identity_path``)."""

    def __init__(self, socket_path: str, identity_path: str) -> None:
        self.server_address = socket_path
        self.identity_path = identity_path


@contextmanager
def adopt(socket_path: str, line: str):
    """The adopted agent holder (#490): the operator's own agent,
    with the session's public half as a file so ssh can name the
    identity (``-i``, public material only) — the private half
    stays with the agent, and the mode-0700 temporary directory
    goes away with the session."""
    directory = tempfile.mkdtemp(prefix="msks-agent-")
    try:
        identity_path = str(Path(directory) / "identity.pub")
        Path(identity_path).write_text(
            line.rstrip("\n") + "\n", encoding="utf-8"
        )
        yield Adopted(socket_path, identity_path)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def environment_agent() -> str | None:
    """The agent socket the operator's environment names, when it
    names one and it exists.

    The one resolver for the operator's agent: ssh-session
    agent forwarding (:mod:`msks.client.ssh`) consults it, and the
    identity rung (#490) dials it for the listing.
    """
    path = os.environ.get("SSH_AUTH_SOCK", "")
    if path and os.path.exists(path):
        return path
    return None
