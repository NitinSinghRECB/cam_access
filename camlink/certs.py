"""Dynamic multi-SAN TLS certificate management backed by a persistent local Root CA."""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import socket
from pathlib import Path
from typing import Iterable

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _generate_ec_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _write_key_and_cert(
    key: ec.EllipticCurvePrivateKey,
    cert: x509.Certificate,
    key_path: Path,
    cert_path: Path,
) -> None:
    key_bytes = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_bytes = cert.public_bytes(serialization.Encoding.PEM)
    key_path.write_bytes(key_bytes)
    cert_path.write_bytes(cert_bytes)


def _load_ca(ca_key_path: Path, ca_cert_path: Path) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate] | None:
    if not ca_key_path.exists() or not ca_cert_path.exists():
        return None
    try:
        key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
        cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
        if cert.not_valid_after_utc <= _utc_now() + dt.timedelta(days=30):
            return None
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            return None
        return key, cert
    except Exception:
        return None


def _create_ca(ca_key_path: Path, ca_cert_path: Path) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = _generate_ec_key()
    now = _utc_now()
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "CamLink Local Authority"),
            x509.NameAttribute(NameOID.COMMON_NAME, "CamLink Root CA"),
        ]
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=False,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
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
    _write_key_and_cert(key, cert, ca_key_path, ca_cert_path)
    return key, cert


def _normalize_sans(ips: Iterable[str], dns_names: Iterable[str]) -> tuple[list[str], list[str]]:
    clean_ips: set[str] = {"127.0.0.1", "::1"}
    for raw_ip in ips:
        if not raw_ip:
            continue
        candidate = raw_ip.split("%", 1)[0].strip()
        try:
            addr = ipaddress.ip_address(candidate)
            clean_ips.add(str(addr))
        except ValueError:
            continue

    clean_dns: set[str] = {"localhost"}
    try:
        hostname = socket.gethostname()
        if hostname:
            clean_dns.add(hostname)
            clean_dns.add(f"{hostname}.local")
    except OSError:
        pass

    for name in dns_names:
        cleaned = name.strip().lower()
        if cleaned and " " not in cleaned:
            clean_dns.add(cleaned)

    return sorted(clean_ips), sorted(clean_dns)


def ensure_certificates(
    certs_dir: Path,
    ip_addresses: Iterable[str] = (),
    dns_names: Iterable[str] = (),
) -> dict[str, Path]:
    """Ensure a Root CA and a multi-SAN server certificate covering all given IPs."""
    certs_dir = Path(certs_dir)
    certs_dir.mkdir(parents=True, exist_ok=True)

    ca_key_path = certs_dir / "ca.key"
    ca_cert_path = certs_dir / "ca.crt"
    server_key_path = certs_dir / "server.key"
    server_cert_path = certs_dir / "server.crt"
    san_meta_path = certs_dir / "server.sans.json"

    ca = _load_ca(ca_key_path, ca_cert_path)
    ca_regenerated = False
    if ca is None:
        ca = _create_ca(ca_key_path, ca_cert_path)
        ca_regenerated = True
    ca_key, ca_cert = ca

    norm_ips, norm_dns = _normalize_sans(ip_addresses, dns_names)
    desired_meta = {"ips": norm_ips, "dns": norm_dns}

    need_leaf = ca_regenerated or not server_key_path.exists() or not server_cert_path.exists()
    if not need_leaf and san_meta_path.exists():
        try:
            existing_meta = json.loads(san_meta_path.read_text(encoding="utf-8"))
            if existing_meta != desired_meta:
                need_leaf = True
        except Exception:
            need_leaf = True
    elif not san_meta_path.exists():
        need_leaf = True

    if not need_leaf:
        try:
            leaf = x509.load_pem_x509_certificate(server_cert_path.read_bytes())
            if leaf.not_valid_after_utc <= _utc_now() + dt.timedelta(days=14):
                need_leaf = True
        except Exception:
            need_leaf = True

    if need_leaf:
        leaf_key = _generate_ec_key()
        now = _utc_now()
        san_entries: list[x509.GeneralName] = [x509.DNSName(name) for name in norm_dns]
        san_entries.extend(x509.IPAddress(ipaddress.ip_address(ip)) for ip in norm_ips)

        common_name = norm_ips[0] if norm_ips else "localhost"
        for ip in norm_ips:
            if ip not in {"127.0.0.1", "::1"}:
                common_name = ip
                break

        leaf_subject = x509.Name(
            [
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "CamLink Server"),
                x509.NameAttribute(NameOID.COMMON_NAME, common_name),
            ]
        )

        # Keep leaf validity <= 365 days so modern browsers/iOS/Android accept it when CA is trusted.
        leaf_cert = (
            x509.CertificateBuilder()
            .subject_name(leaf_subject)
            .issuer_name(ca_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    key_encipherment=True,
                    key_cert_sign=False,
                    crl_sign=False,
                    content_commitment=False,
                    data_encipherment=False,
                    key_agreement=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                critical=False,
            )
            .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                critical=False,
            )
            .sign(ca_key, hashes.SHA256())
        )
        _write_key_and_cert(leaf_key, leaf_cert, server_key_path, server_cert_path)
        san_meta_path.write_text(json.dumps(desired_meta, indent=2), encoding="utf-8")

    return {
        "ca_key": ca_key_path,
        "ca_cert": ca_cert_path,
        "server_key": server_key_path,
        "server_cert": server_cert_path,
    }
