"""Web Push delivery: encrypt a small JSON message and hand it to the browser's push service.

This follows the standards directly (RFC 8291 payload encryption, RFC 8292 VAPID)
with two small libraries, http-ece and PyJWT, and async httpx for the request.

Safety: the endpoint is a URL sent by a client, and this server later POSTs to it.
Only the known browser push services are accepted, so it can't be used to reach
other hosts (SSRF).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
from urllib.parse import urlsplit

import http_ece
import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import config

logger = logging.getLogger(__name__)

# Chrome/Edge/Android, Firefox, Safari, Windows.
_PUSH_HOSTS = ("fcm.googleapis.com",)
_PUSH_HOST_SUFFIXES = (".push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")

OK, GONE, RETRY, FAILED = "ok", "gone", "retry", "failed"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _public_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def load_private_key(text: str) -> ec.EllipticCurvePrivateKey:
    """The VAPID private key as 32 raw bytes, base64url (what scripts/generate_vapid.py prints)."""
    raw = unb64url(text.strip())
    if len(raw) != 32:
        raise ValueError("VAPID_PRIVATE_KEY must be 32 bytes, base64url encoded")
    return ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())


class PushService:
    def __init__(self, private_key: str, subject: str):
        self._key = None
        self.subject = subject
        self.public_key = ""
        self._tokens: dict[str, tuple[float, str]] = {}
        if private_key:
            try:
                self._key = load_private_key(private_key)
                self.public_key = b64url(_public_bytes(self._key))
            except ValueError:
                # A typo here must not take the whole API down; alerts just stay off.
                logger.error("VAPID_PRIVATE_KEY is not valid, so leave alerts are off. "
                             "Run scripts/generate_vapid.py for a new one.")

    @property
    def enabled(self) -> bool:
        return self._key is not None

    def _vapid_token(self, origin: str) -> str:
        """One signed token per push service, reused (Apple asks for at most one an hour)."""
        now = time.time()
        cached = self._tokens.get(origin)
        if cached and cached[0] > now:
            return cached[1]
        token = jwt.encode({"aud": origin, "exp": int(now) + 12 * 3600, "sub": self.subject},
                           self._key, algorithm="ES256")
        self._tokens[origin] = (now + 6 * 3600, token)
        return token

    async def send(self, endpoint: str, p256dh: str, auth: str, message: dict, ttl: int) -> str:
        """Returns OK, GONE (delete this subscription), RETRY or FAILED."""
        parts = urlsplit(endpoint)
        body = http_ece.encrypt(
            json.dumps(message).encode(), salt=os.urandom(16),
            private_key=ec.generate_private_key(ec.SECP256R1()),
            dh=unb64url(p256dh), auth_secret=unb64url(auth), version="aes128gcm",
        )
        headers = {
            "Authorization": f"vapid t={self._vapid_token(f'{parts.scheme}://{parts.netloc}')}, k={self.public_key}",
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(max(0, int(ttl))),  # a stale "leave now" is worse than none
            "Urgency": "high",
        }
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                res = await client.post(endpoint, content=body, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Push to %s failed: %s", parts.hostname, type(exc).__name__)
            return RETRY
        if res.is_success:
            return OK
        if res.status_code in (404, 410):
            return GONE  # the browser unsubscribed or was uninstalled
        logger.warning("Push to %s returned %s: %s", parts.hostname, res.status_code, res.text[:200])
        return RETRY if res.status_code == 429 or res.status_code >= 500 else FAILED


def is_valid_subscription(endpoint: str, p256dh: str, auth: str) -> bool:
    parts = urlsplit(endpoint)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.port not in (None, 443):
        return False
    if host not in _PUSH_HOSTS and not host.endswith(_PUSH_HOST_SUFFIXES):
        return False
    try:
        point = unb64url(p256dh)
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
        return len(point) == 65 and len(unb64url(auth)) == 16
    except ValueError:
        return False


push = PushService(config.VAPID_PRIVATE_KEY, config.VAPID_SUBJECT)
