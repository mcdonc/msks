"""TLS material: generation, operator-provided mode, TOFU fingerprint."""

import datetime
import ipaddress
import socket
import ssl
import threading
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from msks.server import tls
from msks.server.tls import (
    fingerprint,
    generate_ca,
    generate_leaf,
    load_or_generate,
)


def test_generate_ca_and_leaf_roundtrip() -> None:
    ca_cert, ca_key = generate_ca()
    leaf_cert, leaf_key = generate_leaf(ca_cert, ca_key, "localhost")
    assert ca_cert.startswith(b"-----BEGIN CERTIFICATE-----")
    assert b"BEGIN EC PRIVATE" in ca_key or b"PRIVATE KEY" in ca_key
    assert leaf_cert.startswith(b"-----BEGIN CERTIFICATE-----")
    assert fingerprint(leaf_cert) != fingerprint(ca_cert)


def test_generated_pair_verifies_under_strict_client(tmp_path: Path) -> None:
    """The minted CA + leaf pass Python 3.14's default client context.

    ``ssl.create_default_context()`` sets VERIFY_X509_STRICT there,
    which rejects a chain without Subject/Authority Key Identifiers —
    the exact failure the first bare-host dev loop hit (#141): curl
    accepted the pair, the msks client did not. The handshake below
    pins that the minted material can never regress behind the
    strictness clients actually run.
    """
    ca_cert, ca_key = generate_ca()
    leaf_cert, leaf_key = generate_leaf(ca_cert, ca_key, "127.0.0.1")
    ca = x509.load_pem_x509_certificate(ca_cert)
    leaf = x509.load_pem_x509_certificate(leaf_cert)
    caSKI = ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    leafSKI = leaf.extensions.get_extension_for_class(
        x509.SubjectKeyIdentifier
    )
    leafAKI = leaf.extensions.get_extension_for_class(
        x509.AuthorityKeyIdentifier
    )
    assert leafAKI.value.key_identifier == caSKI.value.digest
    assert leafSKI.value.digest != caSKI.value.digest
    # The pair as files: load_cert_chain wants paths, and the leaf's
    # SAN names 127.0.0.1, so check_hostname on the client matches
    # the very address the dev daemon serves.
    cert_file = tmp_path / "leaf.pem"
    key_file = tmp_path / "leaf-key.pem"
    cert_file.write_bytes(leaf_cert)
    key_file.write_bytes(leaf_key)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    client_ctx = ssl.create_default_context(cafile=None)
    # Explicit rather than trusting the interpreter's default: the
    # assertion must hold under strictness everywhere it can be set.
    client_ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    client_ctx.load_verify_locations(cadata=ca_cert.decode())
    client_ctx.check_hostname = True
    client, server = socket.socketpair()
    try:
        tls_server = server_ctx.wrap_socket(
            server, server_side=True, do_handshake_on_connect=False
        )
        tls_client = client_ctx.wrap_socket(
            client, do_handshake_on_connect=False, server_hostname="127.0.0.1"
        )
        handshake: list[BaseException] = []

        def run_server() -> None:
            try:
                tls_server.do_handshake()
            except BaseException as exc:  # noqa: BLE001 - recorded, not raised
                handshake.append(exc)

        thread = threading.Thread(target=run_server)
        thread.start()
        try:
            tls_client.do_handshake()  # raises SSLError on a rejected chain
        finally:
            thread.join(timeout=5)
        # A deadlocked server thread would pass the empty-`handshake`
        # assert below vacuously — it must have finished.
        assert not thread.is_alive(), "server handshake thread did not finish"
        assert not handshake, f"server handshake failed: {handshake}"
        peer_cert = tls_client.getpeercert()
        assert peer_cert is not None  # the handshake completed
        assert peer_cert["subject"]
    finally:
        client.close()
        server.close()


def test_generate_leaf_with_ip_host() -> None:
    ca_cert, ca_key = generate_ca()
    leaf_cert, _key = generate_leaf(ca_cert, ca_key, "127.0.0.1")
    assert fingerprint(leaf_cert)


def test_generated_leaf_carries_server_auth_eku() -> None:
    """The leaf's ExtendedKeyUsage names serverAuth (#1517).

    macOS SecTrust clients (Dart's HttpClient, URLSession, Safari)
    reject a server leaf without it even against a pinned CA; the
    mint pins the shape so it cannot regress.
    """
    ca_cert, ca_key = generate_ca()
    leaf_cert, _key = generate_leaf(ca_cert, ca_key, "localhost")
    leaf = x509.load_pem_x509_certificate(leaf_cert)
    usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
    assert list(usage.value) == [ExtendedKeyUsageOID.SERVER_AUTH]


def test_load_or_generate_operator_paths(tmp_path: Path) -> None:
    cert, key, fp = load_or_generate(tmp_path, "h", "/op/c.pem", "/op/k.pem")
    assert (cert, key, fp) == ("/op/c.pem", "/op/k.pem", None)


def test_load_or_generate_creates_and_reuses(tmp_path: Path) -> None:
    cert, key, fp = load_or_generate(tmp_path, "localhost", None, None)
    assert Path(cert).is_file()
    assert Path(key).is_file()
    assert fp is not None  # the generated CA carries a fingerprint
    assert len(fp) == 64
    first = Path(cert).read_bytes()
    cert2, _key2, fp2 = load_or_generate(tmp_path, "localhost", None, None)
    assert Path(cert2).read_bytes() == first
    assert fp2 == fp


def test_partial_operator_config_is_an_error(tmp_path: Path) -> None:
    # Only a cert path is given: a misconfiguration, not a silent
    # fallback to a different trust story.
    with pytest.raises(ValueError, match="together"):
        load_or_generate(tmp_path, "h", "/op/c.pem", None)


def test_leaf_regenerates_on_host_change(tmp_path: Path) -> None:
    cert, _key, _fp = load_or_generate(tmp_path, "alpha.local", None, None)
    first = Path(cert).read_bytes()
    cert2, _key2, _fp2 = load_or_generate(tmp_path, "beta.local", None, None)
    assert Path(cert2).read_bytes() != first


def test_leaf_regenerates_on_ca_change(tmp_path: Path) -> None:
    cert, _key, _fp = load_or_generate(tmp_path, "h", None, None)
    first = Path(cert).read_bytes()
    (tmp_path / "msks-ca.pem").unlink()
    (tmp_path / "msks-ca-key.pem").unlink()
    cert2, _key2, _fp2 = load_or_generate(tmp_path, "h", None, None)
    assert Path(cert2).read_bytes() != first
    assert _fp2 != _fp


def test_corrupt_ca_regenerates(tmp_path: Path) -> None:
    # A hard power cut between create and fsync leaves zero-length
    # PEMs; the daemon must regenerate the CA instead of crash-looping
    # on MalformedFraming (found live by the appliance e2e).
    (tmp_path / "msks-ca.pem").write_bytes(b"")
    (tmp_path / "msks-ca-key.pem").write_bytes(b"")
    cert, key, fp = tls.load_or_generate(tmp_path, "127.0.0.1", None, None)
    assert fp and Path(cert).is_file() and Path(key).is_file()


def test_truncated_ca_key_regenerates(tmp_path: Path) -> None:
    cert_pem, key_pem = tls.generate_ca()
    (tmp_path / "msks-ca.pem").write_bytes(cert_pem)
    (tmp_path / "msks-ca-key.pem").write_bytes(key_pem[:37])  # torn write
    _, _, fp = tls.load_or_generate(tmp_path, "127.0.0.1", None, None)
    assert fp


def test_ca_usable_rejects_garbage(tmp_path: Path) -> None:
    assert tls._ca_usable(tmp_path / "a", tmp_path / "b") is False
    (tmp_path / "a").write_bytes(b"not a pem")
    (tmp_path / "b").write_bytes(b"not a pem")
    assert tls._ca_usable(tmp_path / "a", tmp_path / "b") is False


def mint_legacy_ca() -> tuple[bytes, bytes]:
    """A self-signed CA shaped exactly like the pre-strict-clean mint.

    BasicConstraints(ca=True, path_length=0) and nothing else — no
    SKI (the pre-#141 generate_ca wrote exactly this). Parses fine,
    which is what made it toxic: the leaf-remint path reads the CA's
    SKI to build the new leaf's AKI and crashed against it (#148).
    """
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "msks CA")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=10))
        .add_extension(
            x509.BasicConstraints(ca=True, path_length=0), critical=True
        )
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return cert.public_bytes(serialization.Encoding.PEM), key_pem


def test_legacy_ca_is_replaced_wholesale(tmp_path: Path) -> None:
    """A no-SKI CA parses but cannot mint strict-clean leaves.

    The daemon used to crash-loop on the leaf remint against it
    (#148); now the whole pair is replaced and the next boot serves.
    """
    ca_pem, key_pem = mint_legacy_ca()
    (tmp_path / "msks-ca.pem").write_bytes(ca_pem)
    (tmp_path / "msks-ca-key.pem").write_bytes(key_pem)
    old_fp = fingerprint(ca_pem)
    cert, _key, fp = load_or_generate(tmp_path, "192.168.77.2", None, None)
    assert fp != old_fp
    new_ca = x509.load_pem_x509_certificate(
        (tmp_path / "msks-ca.pem").read_bytes()
    )
    new_ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    leaf = x509.load_pem_x509_certificate(Path(cert).read_bytes())
    leaf.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier)
    # Converged: a second resolve is a reuse, not another replacement.
    cert2, _key2, fp2 = load_or_generate(tmp_path, "192.168.77.2", None, None)
    assert fp2 == fp and Path(cert2) == Path(cert)


def test_ca_replacement_is_named_on_stderr(tmp_path, capsys) -> None:
    ca_pem, key_pem = mint_legacy_ca()  # ONE pair: cert and key correspond
    (tmp_path / "msks-ca.pem").write_bytes(ca_pem)
    (tmp_path / "msks-ca-key.pem").write_bytes(key_pem)
    load_or_generate(tmp_path, "h", None, None)
    err = capsys.readouterr().err
    assert "replacing an unusable CA" in err


def test_mismatched_ca_pair_is_replaced(tmp_path, capsys) -> None:
    """New cert beside an old key (a crash between the two writes).

    Both parse and the cert has its SKI; without the correspondence
    check the mint path signed a leaf with the wrong key and served
    a chain no client could verify — silently. Such a pair is
    unusable: replaced wholesale, named on stderr.
    """
    good_cert, _good_key = generate_ca()  # has SKI
    _other_cert, other_key = generate_ca()  # a DIFFERENT key
    (tmp_path / "msks-ca.pem").write_bytes(good_cert)
    (tmp_path / "msks-ca-key.pem").write_bytes(other_key)
    cert, _key, _fp = load_or_generate(tmp_path, "h", None, None)
    ca = x509.load_pem_x509_certificate(
        (tmp_path / "msks-ca.pem").read_bytes()
    )
    ca_key = serialization.load_pem_private_key(
        (tmp_path / "msks-ca-key.pem").read_bytes(), password=None
    )
    leaf = x509.load_pem_x509_certificate(Path(cert).read_bytes())
    # RSA key pairs (the CA's own algorithm): public_numbers is
    # the RSA member; the union's other arms never carry one.
    ca_numbers = ca.public_key().public_numbers()  # ty: ignore[unresolved-attribute]
    key_numbers = ca_key.public_key().public_numbers()  # ty: ignore[unresolved-attribute]
    assert ca_numbers == key_numbers
    leaf.verify_directly_issued_by(ca)
    assert "mismatched" in capsys.readouterr().err


def test_ca_usable_contract() -> None:
    """The three sides of usable: strict-clean yes, no-SKI no, wrong key no."""
    import tempfile

    from msks.server.tls import _ca_usable

    with tempfile.TemporaryDirectory() as d:
        state = Path(d)
        good_cert, good_key = generate_ca()
        (state / "msks-ca.pem").write_bytes(good_cert)
        (state / "msks-ca-key.pem").write_bytes(good_key)
        assert _ca_usable(state / "msks-ca.pem", state / "msks-ca-key.pem")
        legacy_cert, legacy_key = mint_legacy_ca()
        (state / "msks-ca.pem").write_bytes(legacy_cert)
        (state / "msks-ca-key.pem").write_bytes(legacy_key)
        assert not _ca_usable(state / "msks-ca.pem", state / "msks-ca-key.pem")
        (state / "msks-ca-key.pem").write_bytes(other_key := good_key)
        # a strict-clean cert beside a foreign strict-clean key
        _, foreign_key = generate_ca()
        (state / "msks-ca.pem").write_bytes(good_cert)
        (state / "msks-ca-key.pem").write_bytes(foreign_key)
        assert not _ca_usable(state / "msks-ca.pem", state / "msks-ca-key.pem")
        assert other_key == good_key  # the earlier rebind did not matter


def test_first_mint_prints_no_replacement_note(tmp_path, capsys) -> None:
    load_or_generate(tmp_path, "h", None, None)
    assert "replacing" not in capsys.readouterr().err


def test_strict_clean_ca_keeps_leaf_only_remint(tmp_path: Path) -> None:
    """A usable CA survives a host change: leaf-only, same CA fingerprint."""
    _cert, _key, fp = load_or_generate(tmp_path, "127.0.0.1", None, None)
    ca_bytes_before = (tmp_path / "msks-ca.pem").read_bytes()
    cert, _key2, fp2 = load_or_generate(tmp_path, "192.168.77.2", None, None)
    assert fp2 == fp
    assert (tmp_path / "msks-ca.pem").read_bytes() == ca_bytes_before
    leaf = x509.load_pem_x509_certificate(Path(cert).read_bytes())
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert x509.IPAddress(ipaddress.ip_address("192.168.77.2")) in san.value


def mint_leaf(
    ca_cert_pem: bytes,
    ca_key_pem: bytes,
    host: str,
    usage: x509.ExtendedKeyUsage | None = None,
) -> tuple[bytes, bytes]:
    """A leaf minted by hand with a chosen ExtendedKeyUsage.

    ``usage=None`` reproduces the pre-#1517 mint exactly (SAN, SKI,
    AKI, no EKU) — the shape macOS SecTrust clients reject even
    with the CA pinned, and the shape every pre-#1517 state disk
    carries. A ``usage`` value pins the other staleness arm: a
    leaf whose EKU lacks serverAuth parses but is still stale.
    Parses fine either way, which is what made the shape sticky:
    the record file matches, so only the leaf's own shape can
    name it stale.
    """
    ca_key = serialization.load_pem_private_key(ca_key_pem, password=None)
    assert isinstance(ca_key, ec.EllipticCurvePrivateKey)
    ca_cert = x509.load_pem_x509_certificate(ca_cert_pem)
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    names: list[x509.GeneralName] = [x509.DNSName(host)]
    with tls._suppress_value_error():
        names.append(x509.IPAddress(ipaddress.ip_address(host)))
    builder = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "msks")])
        )
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=tls.CERT_DAYS))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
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
    )
    if usage is not None:
        builder = builder.add_extension(usage, critical=False)
    cert = builder.sign(ca_key, hashes.SHA256())
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return cert.public_bytes(serialization.Encoding.PEM), key_pem


def seed_leaf_state(
    tmp_path: Path,
    ca_pem: bytes,
    ca_key_pem: bytes,
    leaf_pem: bytes,
    leaf_key_pem: bytes,
    host: str,
) -> str:
    """A state dir holding exactly the given CA and leaf pair, with
    the record file agreeing with both. Returns the CA fingerprint."""
    (tmp_path / "msks-ca.pem").write_bytes(ca_pem)
    (tmp_path / "msks-ca-key.pem").write_bytes(ca_key_pem)
    (tmp_path / tls.LEAF_CERT).write_bytes(leaf_pem)
    (tmp_path / tls.LEAF_KEY).write_bytes(leaf_key_pem)
    fp = fingerprint(ca_pem)
    (tmp_path / tls.LEAF_HOST).write_text(f"{host}\n{fp}\n")
    return fp


def assert_pair_matches(cert_path: str, key_path: str) -> None:
    """The key at ``key_path`` is the key of the cert at ``cert_path``."""
    leaf = x509.load_pem_x509_certificate(Path(cert_path).read_bytes())
    key = serialization.load_pem_private_key(
        Path(key_path).read_bytes(), password=None
    )
    assert key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ) == leaf.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def test_pre_eku_leaf_is_reminted_leaf_only(tmp_path: Path) -> None:
    """A leaf without serverAuth is reminted; the CA stays (#1517).

    Existing state disks carry such leaves, and their CA is usable,
    so the fix must reach them: the leaf is re-signed by the same
    CA key and clients keep their pinned fingerprint.
    """
    ca_pem, ca_key_pem = generate_ca()
    leaf_pem, leaf_key_pem = mint_leaf(ca_pem, ca_key_pem, "h")
    fp = seed_leaf_state(
        tmp_path, ca_pem, ca_key_pem, leaf_pem, leaf_key_pem, "h"
    )
    cert, _key, fp2 = load_or_generate(tmp_path, "h", None, None)
    assert fp2 == fp
    assert (tmp_path / "msks-ca.pem").read_bytes() == ca_pem
    assert Path(cert).read_bytes() != leaf_pem
    leaf = x509.load_pem_x509_certificate(Path(cert).read_bytes())
    usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
    assert ExtendedKeyUsageOID.SERVER_AUTH in usage.value
    # Converged: the next resolve reuses the reminted leaf.
    cert2, _key2, fp3 = load_or_generate(tmp_path, "h", None, None)
    assert fp3 == fp
    assert Path(cert2).read_bytes() == Path(cert).read_bytes()


def test_client_auth_only_leaf_is_reminted(tmp_path: Path) -> None:
    """A leaf whose EKU lacks serverAuth is stale, not fresh.

    The certificate parses and carries an ExtendedKeyUsage, so
    only the serverAuth membership check can catch it.
    """
    ca_pem, ca_key_pem = generate_ca()
    leaf_pem, leaf_key_pem = mint_leaf(
        ca_pem,
        ca_key_pem,
        "h",
        x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
    )
    fp = seed_leaf_state(
        tmp_path, ca_pem, ca_key_pem, leaf_pem, leaf_key_pem, "h"
    )
    cert, _key, fp2 = load_or_generate(tmp_path, "h", None, None)
    assert fp2 == fp  # leaf-only remint
    assert Path(cert).read_bytes() != leaf_pem
    leaf = x509.load_pem_x509_certificate(Path(cert).read_bytes())
    usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
    assert ExtendedKeyUsageOID.SERVER_AUTH in usage.value


def test_torn_leaf_regenerates(tmp_path: Path) -> None:
    """A truncated leaf PEM beside a fresh record is reminted.

    The record matches (host and fingerprint unchanged), so only
    the parse failure in the staleness check can catch the torn
    write — the same recovery a corrupt CA gets.
    """
    _cert, _key, fp = load_or_generate(tmp_path, "h", None, None)
    (tmp_path / tls.LEAF_CERT).write_bytes(b"-----BEGIN CERT")
    cert, _key2, fp2 = load_or_generate(tmp_path, "h", None, None)
    assert fp2 == fp
    leaf = x509.load_pem_x509_certificate(Path(cert).read_bytes())
    usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
    assert ExtendedKeyUsageOID.SERVER_AUTH in usage.value


def test_torn_leaf_key_regenerates(tmp_path: Path) -> None:
    """A truncated leaf key beside an intact cert is reminted.

    The cert half of the pair parses with its serverAuth intact;
    only the key-side parse failure names the pair stale. Before
    the pair check the record file agreed and the listener would
    have crash-looped on the broken half.
    """
    _cert, _key, fp = load_or_generate(tmp_path, "h", None, None)
    (tmp_path / tls.LEAF_KEY).write_bytes(b"-----BEGIN PRIVATE KEY")
    cert, key, fp2 = load_or_generate(tmp_path, "h", None, None)
    assert fp2 == fp
    assert_pair_matches(cert, key)


def test_missing_leaf_key_regenerates(tmp_path: Path) -> None:
    """A missing leaf key beside an intact cert is reminted."""
    cert, _key, fp = load_or_generate(tmp_path, "h", None, None)
    first = Path(cert).read_bytes()
    (tmp_path / tls.LEAF_KEY).unlink()
    cert2, _key2, fp2 = load_or_generate(tmp_path, "h", None, None)
    assert fp2 == fp
    assert Path(cert2).read_bytes() != first
    assert (tmp_path / tls.LEAF_KEY).is_file()


def test_crashed_remint_converges(tmp_path: Path) -> None:
    """A crash between the leaf writes leaves a mismatched pair.

    The #1517 remint runs while the record file still matches, so
    the record is not a journal for it: the new cert lands, the
    key write never does, and the old key stays beside the new
    cert. The pair check must catch exactly this and remint.
    """
    _cert, _key, fp = load_or_generate(tmp_path, "alpha", None, None)
    old_key = (tmp_path / tls.LEAF_KEY).read_bytes()
    load_or_generate(tmp_path, "beta", None, None)  # host-change remint
    # The crash: pair B's cert landed, pair A's key never left.
    (tmp_path / tls.LEAF_KEY).write_bytes(old_key)
    cert3, key3, fp3 = load_or_generate(tmp_path, "beta", None, None)
    assert fp3 == fp
    leaf = x509.load_pem_x509_certificate(Path(cert3).read_bytes())
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert x509.DNSName("beta") in san.value
    assert_pair_matches(cert3, key3)


# --- DER splicing: a certificate with every extension doubled ---


def der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def der_elem(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + der_len(len(content)) + content


def element(buf: bytes, i: int) -> tuple[int, bytes, bytes]:
    """(tag, element, content) of the DER TLV at ``i``."""
    tag = buf[i]
    j = i + 1
    ln = buf[j]
    k = j + 1
    if ln & 0x80:
        n = ln & 0x7F
        ln = int.from_bytes(buf[k : k + n], "big")
        k += n
    end = k + ln
    return tag, buf[i:end], buf[k:end]


def children(content: bytes) -> list[tuple[int, bytes, bytes]]:
    out, i = [], 0
    while i < len(content):
        tag, elem, inner = element(content, i)
        out.append((tag, elem, inner))
        i += len(elem)
    return out


def double_extensions(cert_pem: bytes) -> bytes:
    """The same certificate with every extension entry carried twice.

    A duplicated extension parses as a certificate but raises
    x509.DuplicateExtension on lookup — a shape no mint produces,
    only a hand-corrupted state dir. The signature goes stale (the
    bytes change); nothing in this module verifies signatures,
    only shapes.
    """
    der = x509.load_pem_x509_certificate(cert_pem).public_bytes(
        serialization.Encoding.DER
    )
    _t, _e, cert_content = element(der, 0)
    _t, tbs_elem, tbs_content = children(cert_content)[0]
    a3_tag, _e2, a3_content = children(tbs_content)[-1]
    assert a3_tag == 0xA3, hex(a3_tag)  # the [3] extensions wrapper
    _t, _e3, entries = element(a3_content, 0)
    doubled = b"".join(elem * 2 for _t, elem, _c in children(entries))
    prefix = b"".join(elem for _t, elem, _c in children(tbs_content)[:-1])
    tail = cert_content[len(tbs_elem) :]
    new_exts = der_elem(0xA3, der_elem(0x30, doubled))
    new_tbs = der_elem(0x30, prefix + new_exts)
    new_cert = der_elem(0x30, new_tbs + tail)
    return x509.load_der_x509_certificate(new_cert).public_bytes(
        serialization.Encoding.PEM
    )


def test_duplicate_extension_leaf_is_reminted(tmp_path: Path) -> None:
    """A hand-corrupted leaf with doubled extensions remints (#1517).

    The certificate parses, but the extension lookup raises
    x509.DuplicateExtension (not a ValueError) — the staleness
    catch must absorb it, or the daemon crash-loops on the same
    bytes it previously served.
    """
    ca_pem, ca_key_pem = generate_ca()
    leaf_pem, leaf_key_pem = mint_leaf(ca_pem, ca_key_pem, "h")
    doubled = double_extensions(leaf_pem)
    fp = seed_leaf_state(
        tmp_path,
        ca_pem,
        ca_key_pem,
        doubled,
        leaf_key_pem,
        "h",
    )
    cert, _key, fp2 = load_or_generate(tmp_path, "h", None, None)
    assert fp2 == fp  # leaf-only remint, the CA is usable
    assert Path(cert).read_bytes() != doubled
    leaf = x509.load_pem_x509_certificate(Path(cert).read_bytes())
    usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
    assert ExtendedKeyUsageOID.SERVER_AUTH in usage.value


def test_duplicate_extension_ca_is_replaced(tmp_path: Path) -> None:
    """A hand-corrupted CA with doubled extensions is replaced.

    Same shape, sibling seam: _ca_usable's lookup raises
    x509.DuplicateExtension, which its catch must absorb — the
    pair is replaced wholesale, like any unusable CA.
    """
    ca_pem, ca_key_pem = generate_ca()
    (tmp_path / "msks-ca.pem").write_bytes(double_extensions(ca_pem))
    (tmp_path / "msks-ca-key.pem").write_bytes(ca_key_pem)
    cert, _key, fp = load_or_generate(tmp_path, "h", None, None)
    assert fp != fingerprint(ca_pem)  # replaced, not reused
    new_ca = x509.load_pem_x509_certificate(
        (tmp_path / "msks-ca.pem").read_bytes()
    )
    leaf = x509.load_pem_x509_certificate(Path(cert).read_bytes())
    leaf.verify_directly_issued_by(new_ca)


def encrypted(key_pem: bytes) -> bytes:
    """The same private key, PEM-encrypted under a passphrase.

    Loading it with ``password=None`` raises TypeError — a shape
    no mint produces (ours writes bare PKCS8), only a hand-written
    state dir (#1517 review, round 2).
    """
    key = serialization.load_pem_private_key(key_pem, password=None)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(b"pw"),
    )


def unknown_key_algorithm(cert_pem: bytes) -> bytes:
    """The same certificate with its public-key algorithm renamed.

    The id-ecPublicKey OID is rewritten to an unregistered arc of
    the same DER length: the certificate parses, extension
    lookups answer, and only public_key() raises
    UnsupportedAlgorithm — the hand-corrupted shape the pair
    checks must absorb (#1517 review, round 2).
    """
    der = x509.load_pem_x509_certificate(cert_pem).public_bytes(
        serialization.Encoding.DER
    )
    real = bytes.fromhex("06072A8648CE3D0201")  # id-ecPublicKey
    # Exactly one occurrence: the SPKI algorithm. The signature
    # and curve OIDs encode differently.
    assert der.count(real) == 1
    junk = bytes.fromhex("06072A8648CE3D027F")
    return x509.load_der_x509_certificate(
        der.replace(real, junk)
    ).public_bytes(serialization.Encoding.PEM)


def test_encrypted_leaf_key_regenerates(tmp_path: Path) -> None:
    """An encrypted leaf key remints instead of raising TypeError."""
    cert, _key, fp = load_or_generate(tmp_path, "h", None, None)
    first = Path(cert).read_bytes()
    (tmp_path / tls.LEAF_KEY).write_bytes(
        encrypted((tmp_path / tls.LEAF_KEY).read_bytes())
    )
    cert2, key2, fp2 = load_or_generate(tmp_path, "h", None, None)
    assert fp2 == fp
    assert Path(cert2).read_bytes() != first
    assert b"ENCRYPTED" not in Path(key2).read_bytes()


def test_unknown_key_algorithm_leaf_is_reminted(tmp_path: Path) -> None:
    """A leaf whose key algorithm the build cannot answer remints.

    The certificate parses and its EKU answers, but public_key()
    raises UnsupportedAlgorithm — absorbed, not propagated.
    """
    ca_pem, ca_key_pem = generate_ca()
    leaf_pem, leaf_key_pem = mint_leaf(ca_pem, ca_key_pem, "h")
    fp = seed_leaf_state(
        tmp_path,
        ca_pem,
        ca_key_pem,
        unknown_key_algorithm(leaf_pem),
        leaf_key_pem,
        "h",
    )
    cert, key, fp2 = load_or_generate(tmp_path, "h", None, None)
    assert fp2 == fp  # leaf-only remint, the CA is usable
    assert_pair_matches(cert, key)


def test_encrypted_ca_key_is_replaced(tmp_path: Path) -> None:
    """An encrypted CA key names the pair unusable, replaced."""
    ca_pem, ca_key_pem = generate_ca()
    (tmp_path / "msks-ca.pem").write_bytes(ca_pem)
    (tmp_path / "msks-ca-key.pem").write_bytes(encrypted(ca_key_pem))
    cert, key, fp = load_or_generate(tmp_path, "h", None, None)
    assert fp != fingerprint(ca_pem)
    assert_pair_matches(cert, key)


def test_unknown_key_algorithm_ca_is_replaced(tmp_path: Path) -> None:
    """A CA whose key algorithm the build cannot answer is replaced."""
    ca_pem, ca_key_pem = generate_ca()
    (tmp_path / "msks-ca.pem").write_bytes(unknown_key_algorithm(ca_pem))
    (tmp_path / "msks-ca-key.pem").write_bytes(ca_key_pem)
    cert, key, fp = load_or_generate(tmp_path, "h", None, None)
    assert fp != fingerprint(ca_pem)
    new_ca = x509.load_pem_x509_certificate(
        (tmp_path / "msks-ca.pem").read_bytes()
    )
    leaf = x509.load_pem_x509_certificate(Path(cert).read_bytes())
    leaf.verify_directly_issued_by(new_ca)
    assert_pair_matches(cert, key)
