"""Layer D: Authenticated encrypted laptop-to-phone communication layer."""

from antigravity_companion.comms.auth import (
    EMPTY_BODY_SHA256,
    AuthVerificationResult,
    build_auth_headers,
    build_pairing_payload,
    canonical_request_string,
    compute_hmac_signature,
    generate_credentials,
    generate_self_signed_cert,
    is_local_or_tailscale_host,
    verify_request_headers,
)
from antigravity_companion.comms.heartbeat import (
    ConnectionHealthState,
    HeartbeatSnapshot,
    HeartbeatTracker,
)
from antigravity_companion.comms.provider import CommsDispatchProvider
from antigravity_companion.comms.server import API_VERSION, WebSocketHub, create_app

__all__ = [
    "API_VERSION",
    "AuthVerificationResult",
    "CommsDispatchProvider",
    "ConnectionHealthState",
    "EMPTY_BODY_SHA256",
    "HeartbeatSnapshot",
    "HeartbeatTracker",
    "WebSocketHub",
    "build_auth_headers",
    "build_pairing_payload",
    "canonical_request_string",
    "compute_hmac_signature",
    "create_app",
    "generate_credentials",
    "generate_self_signed_cert",
    "is_local_or_tailscale_host",
    "verify_request_headers",
]
