"""Local CA and server certificate for the cache proxy's HTTPS interception.

Only Wendy's main CLI processes trust this CA: ``cache_proxy.cli_env`` points
their ``NODE_EXTRA_CA_CERTS`` at ``ca.pem``. Nothing system-wide does. Keys are
written 0600, root-owned, under the container's ``/run/wendy-cache-proxy/`` (not
the shared data volume), so a container restart makes a fresh CA; the leaf is
renewed automatically before it expires. Interception was approved by the owner
on 2026-10-21, scoped to api.anthropic.com only.

``cryptography`` is imported lazily: it reaches the image through ``mcp``, and a
missing package should turn the proxy off (CLI goes direct), not crash Wendy.
"""
from __future__ import annotations

import datetime as dt
import os
import ssl
from pathlib import Path

CA_DAYS = 3650
LEAF_DAYS = 397
RENEW_BEFORE_DAYS = 30
CA_NAME = "Wendy cache proxy local CA"


def _write(path: Path, data: bytes, mode: int) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.chmod(tmp, mode)
    tmp.replace(path)


def ensure_certs(directory: Path, hosts: tuple[str, ...]) -> tuple[Path, Path, Path]:
    """Create (or renew) the CA and a leaf for ``hosts``; returns (ca.pem, leaf.pem, leaf.key)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    directory.mkdir(parents=True, exist_ok=True)
    # 0711: the CLI runs as uid 1000 and must read ca.pem; it can traverse but
    # not list the directory, and the 0600 root-owned keys stay unreadable.
    os.chmod(directory, 0o711)
    ca_pem, ca_key_path = directory / "ca.pem", directory / "ca.key"
    leaf_pem, leaf_key_path = directory / "leaf.pem", directory / "leaf.key"
    now = dt.datetime.now(dt.UTC)
    pem = serialization.Encoding.PEM
    no_crypt = serialization.NoEncryption()

    if ca_pem.exists() and ca_key_path.exists():
        ca_cert = x509.load_pem_x509_certificate(ca_pem.read_bytes())
        ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
    else:
        ca_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_NAME)])
        ca_cert = (
            x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=CA_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                         content_commitment=False, key_encipherment=False, data_encipherment=False,
                                         key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        _write(ca_key_path, ca_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, no_crypt), 0o600)
        _write(ca_pem, ca_cert.public_bytes(pem), 0o644)
        leaf_pem.unlink(missing_ok=True)

    if leaf_pem.exists() and leaf_key_path.exists():
        leaf = x509.load_pem_x509_certificate(leaf_pem.read_bytes())
        try:
            sans = set(leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
                       .get_values_for_type(x509.DNSName))
        except x509.ExtensionNotFound:
            sans = set()
        fresh = (leaf.not_valid_after_utc - now > dt.timedelta(days=RENEW_BEFORE_DAYS)
                 and sans == set(hosts) and leaf.issuer == ca_cert.subject)
        if fresh:
            return ca_pem, leaf_pem, leaf_key_path

    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hosts[0])]))
        .issuer_name(ca_cert.subject).public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=LEAF_DAYS))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(h) for h in hosts]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=False, key_cert_sign=False,
                                     crl_sign=False, content_commitment=False, data_encipherment=False,
                                     key_agreement=True, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    _write(leaf_key_path, leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, no_crypt), 0o600)
    _write(leaf_pem, leaf.public_bytes(pem) + ca_cert.public_bytes(pem), 0o644)
    return ca_pem, leaf_pem, leaf_key_path


def server_context(leaf_pem: Path, leaf_key: Path) -> ssl.SSLContext:
    """TLS server side for intercepted tunnels; HTTP/1.1 only, so the stream inside is plain HTTP."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(leaf_pem), str(leaf_key))
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx
