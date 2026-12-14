"""TLS material for the single HTTPS+WSS listener (#8).

Two modes:

- operator-provided certificate (``MSKSD_TLS_CERT``/``MSKSD_TLS_KEY``)
  used verbatim;
- otherwise a self-signed CA + leaf generated into the state dir on
  first run and reused afterwards. The CA fingerprint is logged at
  startup so first-connect clients can pin it (trust-on-first-use:
  the daemon's own TOFU, like SSH's).

Both the HTTPS listener and the WSS event channel ride this one
certificate — one surface, one trust story.
"""

import datetime
import hashlib
import ipaddress
import os
import sys
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from ..spec.hosts import CA_CERT

CA_KEY = "msks-ca-key.pem"
LEAF_CERT = "msks-cert.pem"
LEAF_KEY = "msks-key.pem"
CERT_DAYS = 825
CA_DAYS = 3650


def fingerprint(cert_pem: bytes) -> str:
    """The SHA-256 fingerprint clients pin (TOFU)."""
    return hashlib.sha256(cert_pem).hexdigest()


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _write(path: Path, data: bytes, mode: int) -> None:
    """Create the file with its final mode — no default-umask window
    between write and chmod on private keys."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        # os.write may write partially (e.g. through virtio-backed
        # storage); loop like Path.write_bytes does.
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        # These files are load-bearing across hard power cuts (the
        # VMM can die without guest notice): flush the
        # data or the next boot reads a zero-length PEM and crash-loops.
        os.fsync(fd)
    finally:
        os.close(fd)


def generate_ca() -> tuple[bytes, bytes]:
    """A fresh self-signed CA (cert PEM, key PEM).

    Strict-verification clean: Python 3.14's default client context
    sets ``VERIFY_X509_STRICT``, which rejects a CA without a
    Subject Key Identifier — the first bare-host dev loop (#141)
    hit exactly that against certificates minted by older builds.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    subject = _name("msks CA")
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=CA_DAYS))
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=0), critical=True
        )
        # Strict-verification clean: VERIFY_X509_STRICT rejects a
        # path_length without KeyUsage keyCertSign (the second
        # strictness rung the #141 dev loop hit, after the missing
        # SKI/AKI pair).
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return cert.public_bytes(serialization.Encoding.PEM), key_pem


def generate_leaf(
    ca_cert_pem: bytes, ca_key_pem: bytes, host: str
) -> tuple[bytes, bytes]:
    """A leaf certificate for ``host`` signed by the CA PEMs."""
    ca_key = serialization.load_pem_private_key(ca_key_pem, password=None)
    # The CA this module mints is always an EC key (generate_ca's
    # SECP256R1); a PEM that parses into any other key type is not
    # a pair this module wrote, and the sign call below would only
    # fail more opaquely without the named refusal here.
    assert isinstance(ca_key, ec.EllipticCurvePrivateKey)
    ca_cert = x509.load_pem_x509_certificate(ca_cert_pem)
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    names: list[x509.GeneralName] = [x509.DNSName(host)]
    with _suppress_value_error():
        names.append(x509.IPAddress(ipaddress.ip_address(host)))
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("msks"))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=CERT_DAYS))
        .add_extension(
            x509.SubjectAlternativeName(names),
            critical=False,
        )
        # macOS SecTrust clients (Dart's HttpClient, Swift's
        # URLSession, Safari) reject a server leaf without
        # id-kp-serverAuth even when the CA is pinned with the
        # system roots disabled (#1517); OpenSSL, Python, and curl
        # accept the same certificate, so the failure only shows on
        # native macOS clients.
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        # Strict-verification clean (see generate_ca): the leaf needs
        # both key identifiers — its own SKI and the signer's AKI —
        # for Python 3.14 clients to accept the chain.
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
                ca_cert.extensions.get_extension_for_class(
                    x509.SubjectKeyIdentifier
                ).value
            ),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return cert.public_bytes(serialization.Encoding.PEM), key_pem


class _suppress_value_error:
    """Context manager absorbing IPAddress parse failures for hostnames."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type, exc, tb) -> bool:
        return exc_type is ValueError


LEAF_HOST = "msks-cert.host"


def load_or_generate(
    state_dir: Path, host: str, tls_cert: str | None, tls_key: str | None
) -> tuple[str, str, str | None]:
    """Resolve ``(cert_path, key_path, ca_fingerprint)`` for the listener.

    Operator-provided paths win as-is (no fingerprint — the operator's
    CA is the trust story); setting one without the other is an error,
    not a silent fallback to self-signed. Otherwise a CA + leaf are
    generated under ``state_dir`` once and reused, the leaf is
    regenerated whenever the host (or the CA beside it) changed, and
    the CA fingerprint is returned for startup logging (TOFU pinning).
    """
    if tls_cert or tls_key:
        if not (tls_cert and tls_key):
            raise ValueError(
                "MSKSD_TLS_CERT and MSKSD_TLS_KEY must be set together"
            )
        return tls_cert, tls_key, None
    return _self_signed(state_dir, host)


def _self_signed(state_dir: Path, host: str) -> tuple[str, str, str]:
    """The CA + leaf pair under ``state_dir``, generated as needed."""
    ca_cert = state_dir / CA_CERT
    ca_key = state_dir / CA_KEY
    replacing = ca_cert.exists() or ca_key.exists()
    if not _ca_usable(ca_cert, ca_key):
        # Missing, present but unreadable (a hard power cut between
        # create and fsync leaves zero-length PEMs), or a legacy pair
        # that cannot mint strict-clean leaves (no SKI — #148):
        # regenerate rather than crash-loop. Clients pinned to the
        # old fingerprint must re-pin — same procedure as any CA
        # rotation. A REPLACEMENT (files existed) is named on stderr
        # so the fingerprint change on the serial log has its cause
        # beside it; a first mint needs no explanation.
        if replacing:
            print(
                "msksd: replacing an unusable CA"
                " (unreadable, mismatched, or pre-strict-clean);"
                " clients must re-pin the new fingerprint",
                file=sys.stderr,
            )
        cert_pem, key_pem = generate_ca()
        _write(ca_cert, cert_pem, 0o644)
        _write(ca_key, key_pem, 0o600)
    ca_fingerprint = fingerprint(ca_cert.read_bytes())
    leaf_cert = state_dir / LEAF_CERT
    leaf_key = state_dir / LEAF_KEY
    leaf_host = state_dir / LEAF_HOST
    if leaf_stale(leaf_cert, leaf_key, leaf_host, host, ca_fingerprint):
        cert_pem, key_pem = generate_leaf(
            ca_cert.read_bytes(), ca_key.read_bytes(), host
        )
        _write(leaf_cert, cert_pem, 0o644)
        _write(leaf_key, key_pem, 0o600)
        _write(leaf_host, f"{host}\n{ca_fingerprint}\n".encode(), 0o644)
    return str(leaf_cert), str(leaf_key), ca_fingerprint


def _ca_usable(ca_cert: Path, ca_key: Path) -> bool:
    """Whether the CA pair exists, parses, and can mint strict-clean
    leaves; False when regeneration must run.

    A CA that parses but carries no Subject Key Identifier (any pair
    minted before #141's strict-clean change) cannot sign the leaf
    the current mint code builds an AKI for — the remint raises and
    the unit crash-loops (#148, observed live on a long-lived state
    disk after #146 changed the daemon's bind host). Such a CA is
    not usable: it is replaced wholesale, the same recovery as a
    missing pair.
    """
    if not ca_cert.is_file() or not ca_key.is_file():
        return False
    try:
        cert = x509.load_pem_x509_certificate(ca_cert.read_bytes())
        key = serialization.load_pem_private_key(
            ca_key.read_bytes(), password=None
        )
        cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
        cert_spki = cert.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        key_spki = key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    except (
        TypeError,
        ValueError,
        IndexError,
        UnsupportedAlgorithm,
        x509.ExtensionNotFound,
        x509.DuplicateExtension,
    ):
        return False
    # The pair must correspond: a crash between the two _write
    # calls leaves a new cert beside an old key — both parse, the
    # cert carries its SKI, and the mint path would sign a leaf
    # with the wrong key: a served-but-never-verifiable chain with
    # no crash to name it (#148 review finding). The Subject
    # Public Key Info bytes carry the comparison: equal DER is an
    # equal key, for every key type the loader can answer. An
    # encrypted key or an algorithm this build cannot answer is
    # the same verdict — unusable, replaced — as a torn PEM.
    return cert_spki == key_spki


def leaf_usable(leaf_cert: Path, leaf_key: Path) -> bool:
    """Whether the leaf pair can serve: both parse, the certificate
    carries serverAuth, and the key corresponds to the certificate.

    The three questions the #1517 remint needs answered together.
    A certificate without serverAuth fails macOS SecTrust clients.
    A torn PEM (ValueError), a duplicated extension
    (x509.DuplicateExtension), an encrypted key (TypeError), an
    unknown key algorithm (UnsupportedAlgorithm), or a missing
    ExtendedKeyUsage — shapes no mint produces, only a
    hand-corrupted state dir — makes the pair unusable. So does a
    key whose public key does not match the certificate's: a crash
    between the two leaf writes leaves a new certificate beside
    the old key while the record file still matches, and the
    listener would crash-loop on the broken pair at load time —
    remint instead, the same recovery a torn write gets.
    """
    try:
        leaf = x509.load_pem_x509_certificate(leaf_cert.read_bytes())
        usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
        key = serialization.load_pem_private_key(
            leaf_key.read_bytes(), password=None
        )
        cert_spki = leaf.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        key_spki = key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    except (
        TypeError,
        ValueError,
        UnsupportedAlgorithm,
        x509.ExtensionNotFound,
        x509.DuplicateExtension,
    ):
        return False
    if ExtendedKeyUsageOID.SERVER_AUTH not in usage.value:
        return False
    return cert_spki == key_spki


def leaf_stale(
    leaf_cert: Path,
    leaf_key: Path,
    leaf_host: Path,
    host: str,
    ca_fingerprint: str,
) -> bool:
    """Whether the leaf must be regenerated.

    Missing files, a host or CA change, or an unusable leaf pair
    (see leaf_usable) — macOS SecTrust clients reject a leaf
    without serverAuth even against a pinned CA, and the CA beside
    it stays usable, so only the leaf is reminted.
    """
    if not (
        leaf_cert.is_file() and leaf_key.is_file() and leaf_host.is_file()
    ):
        return True
    recorded = leaf_host.read_text().splitlines()
    if recorded != [host, ca_fingerprint]:
        return True
    return not leaf_usable(leaf_cert, leaf_key)
