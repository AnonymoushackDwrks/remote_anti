"""Authentication, HMAC-SHA256 signing/verification, and TLS pairing helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import datetime as dt
import hashlib
import hmac
import ipaddress
from pathlib import Path
import secrets
import socket
import time
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

EMPTY_BODY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


@dataclass(frozen=True, slots=True)
class AuthVerificationResult:
    """Outcome of HTTP/WebSocket request authentication verification."""

    ok: bool
    error: str | None = None
    status_code: int = 200
    timestamp: int | None = None

    def __bool__(self) -> bool:
        return self.ok


def _coerce_body_bytes(body_bytes: bytes | bytearray | str | None) -> bytes:
    if body_bytes is None:
        return b""
    if isinstance(body_bytes, str):
        return body_bytes.encode("utf-8")
    return bytes(body_bytes)


def canonical_request_string(
    timestamp_sec: int | str,
    method: str,
    path: str,
    body_bytes: bytes | bytearray | str | None = b"",
) -> str:
    """Build the exact canonical signing string shared with Android AuthSigner.kt.

    Format: "{timestamp_sec}\\n{METHOD}\\n{path_without_query}\\n{body_sha256_hex}"
    """
    raw = _coerce_body_bytes(body_bytes)
    body_sha256_hex = hashlib.sha256(raw).hexdigest().lower() if raw else EMPTY_BODY_SHA256
    clean_path = (path or "/").split("?", 1)[0]
    if not clean_path.startswith("/"):
        clean_path = "/" + clean_path
    return f"{timestamp_sec}\n{method.upper()}\n{clean_path}\n{body_sha256_hex}"


def compute_hmac_signature(
    hmac_secret: str,
    timestamp_sec: int | str,
    method: str,
    path: str,
    body_bytes: bytes | bytearray | str | None = b"",
) -> str:
    """Compute lowercase hex HMAC-SHA256 signature for canonical request string."""
    canonical = canonical_request_string(timestamp_sec, method, path, body_bytes)
    return hmac.new(
        hmac_secret.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().lower()


def build_auth_headers(
    auth_token: str,
    hmac_secret: str,
    method: str,
    path: str,
    body_bytes: bytes | bytearray | str | None = b"",
    *,
    timestamp_sec: int | None = None,
) -> dict[str, str]:
    """Construct Authorization, X-Timestamp, and X-Signature headers."""
    ts = int(timestamp_sec if timestamp_sec is not None else time.time())
    sig = compute_hmac_signature(hmac_secret, ts, method, path, body_bytes)
    return {
        "Authorization": f"Bearer {auth_token}",
        "X-Timestamp": str(ts),
        "X-Signature": sig,
    }


def verify_request_headers(
    headers: Mapping[str, str],
    method: str,
    path: str,
    body_bytes: bytes | bytearray | str | None,
    auth_token: str,
    hmac_secret: str,
    *,
    now_sec: float | int | None = None,
    max_skew_sec: int = 300,
) -> AuthVerificationResult:
    """Verify Bearer token, timestamp skew, and HMAC-SHA256 signature in constant time."""
    if not auth_token or not hmac_secret:
        return AuthVerificationResult(
            ok=False,
            error="server_credentials_not_configured",
            status_code=503,
        )

    lowered = {str(k).lower(): str(v) for k, v in headers.items()}

    auth_header = lowered.get("authorization", "").strip()
    if not auth_header:
        return AuthVerificationResult(ok=False, error="missing_authorization", status_code=401)
    scheme, _, token_val = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token_val:
        return AuthVerificationResult(ok=False, error="invalid_authorization_scheme", status_code=401)
    if not hmac.compare_digest(token_val.strip(), auth_token):
        return AuthVerificationResult(ok=False, error="invalid_bearer_token", status_code=401)

    ts_raw = lowered.get("x-timestamp", "").strip()
    if not ts_raw:
        return AuthVerificationResult(ok=False, error="missing_timestamp", status_code=401)
    try:
        ts_val = int(ts_raw)
    except ValueError:
        return AuthVerificationResult(ok=False, error="invalid_timestamp", status_code=401)

    current_sec = int(now_sec if now_sec is not None else time.time())
    if abs(current_sec - ts_val) > max_skew_sec:
        return AuthVerificationResult(
            ok=False,
            error="timestamp_skew_exceeded",
            status_code=401,
            timestamp=ts_val,
        )

    sig_raw = lowered.get("x-signature", "").strip().lower()
    if not sig_raw:
        return AuthVerificationResult(
            ok=False,
            error="missing_signature",
            status_code=401,
            timestamp=ts_val,
        )

    expected_sig = compute_hmac_signature(hmac_secret, ts_val, method, path, body_bytes)
    if not hmac.compare_digest(sig_raw, expected_sig):
        return AuthVerificationResult(
            ok=False,
            error="invalid_signature",
            status_code=401,
            timestamp=ts_val,
        )

    return AuthVerificationResult(ok=True, status_code=200, timestamp=ts_val)


def generate_credentials() -> tuple[str, str]:
    """Generate cryptographically random (auth_token, hmac_secret)."""
    auth_token = secrets.token_urlsafe(32)
    hmac_secret = secrets.token_hex(32)
    return auth_token, hmac_secret


def is_local_or_tailscale_host(host: str) -> bool:
    """Return True if host is loopback, Tailscale CGNAT (100.64.0.0/10), or private LAN."""
    cleaned = (host or "").strip().lower()
    if cleaned in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return cleaned.endswith(".ts.net") or cleaned.endswith(".local")

    if ip.is_loopback or ip.is_private:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        tailscale_net = ipaddress.IPv4Network("100.64.0.0/10")
        if ip in tailscale_net:
            return True
    return False


def generate_self_signed_cert(
    certs_dir: Path,
    hostnames: Sequence[str] | None = None,
    *,
    days_valid: int = 825,
) -> tuple[Path, Path, str]:
    """Generate a self-signed TLS certificate & private key using cryptography.

    Returns (cert_path, key_path, lowercase_sha256_fingerprint_without_colons).
    """
    certs_dir = Path(certs_dir)
    certs_dir.mkdir(parents=True, exist_ok=True)

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Antigravity Companion"),
            x509.NameAttribute(NameOID.COMMON_NAME, "Antigravity Companion Local"),
        ]
    )

    san_entries: list[x509.GeneralName] = []
    seen_ips: set[str] = set()
    seen_dns: set[str] = set()

    candidates = ["127.0.0.1", "::1", "localhost", *(hostnames or ())]
    for item in candidates:
        entry = (item or "").strip()
        if not entry:
            continue
        try:
            ip_obj = ipaddress.ip_address(entry)
            ip_str = str(ip_obj)
            if ip_str not in seen_ips:
                seen_ips.add(ip_str)
                san_entries.append(x509.IPAddress(ip_obj))
        except ValueError:
            dns_lower = entry.lower()
            if dns_lower not in seen_dns:
                seen_dns.add(dns_lower)
                san_entries.append(x509.DNSName(entry))

    now_utc = dt.datetime.now(dt.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now_utc - dt.timedelta(minutes=5))
        .not_valid_after(now_utc + dt.timedelta(days=max(1, days_valid)))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
    )

    cert = builder.sign(private_key=private_key, algorithm=hashes.SHA256())
    cert_path = certs_dir / "server.crt"
    key_path = certs_dir / "server.key"

    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )

    fingerprint = cert.fingerprint(hashes.SHA256()).hex().lower()
    return cert_path, key_path, fingerprint


def build_pairing_payload(
    *,
    server_url: str,
    auth_token: str,
    hmac_secret: str,
    cert_sha256: str = "",
    device_name: str = "",
) -> dict[str, Any]:
    """Build the QR/JSON pairing payload consumed by Android SettingsFragment."""
    clean_url = server_url.strip().rstrip("/")
    clean_fp = cert_sha256.replace(":", "").strip().lower()
    clean_name = device_name.strip() or socket.gethostname()
    return {
        "server_url": clean_url,
        "auth_token": auth_token,
        "hmac_secret": hmac_secret,
        "cert_sha256": clean_fp,
        "device_name": clean_name,
    }
