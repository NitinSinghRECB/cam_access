"""Authentication, signed session cookies, and login rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Mapping

SESSION_COOKIE_NAME = "camlink_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600


@dataclass
class RateLimitState:
    failures: list[float] = field(default_factory=list)
    locked_until: float = 0.0


class AuthManager:
    """Validates PINs, access tokens, and HMAC-signed session cookies."""

    def __init__(
        self,
        pin: str,
        access_token: str,
        session_secret: str,
        require_auth: bool = True,
        max_failures: int = 6,
        window_seconds: int = 120,
        lockout_seconds: int = 60,
    ) -> None:
        self.pin = pin
        self.access_token = access_token
        self.session_secret = session_secret.encode("utf-8")
        self.require_auth = require_auth
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.lockout_seconds = lockout_seconds
        self._attempts: dict[str, RateLimitState] = defaultdict(RateLimitState)
        self._invites: dict[str, dict[str, object]] = {}

    def create_invite(self, label: str = "Phone Camera") -> dict[str, object]:
        token = secrets.token_urlsafe(9)
        entry = {
            "id": token,
            "label": label[:60] or "Phone Camera",
            "created_at": int(time.time()),
        }
        self._invites[token] = entry
        return dict(entry)

    def list_invites(self) -> list[dict[str, object]]:
        return [dict(v) for v in self._invites.values()]

    def revoke_invite(self, token: str) -> bool:
        return self._invites.pop(token, None) is not None

    def verify_invite(self, token: str) -> bool:
        if not token:
            return False
        t = token.strip()
        if hmac.compare_digest(t, self.access_token):
            return True
        return any(hmac.compare_digest(t, k) for k in self._invites)

    def update_credentials(self, pin: str, access_token: str, session_secret: str) -> None:
        self.pin = pin
        self.access_token = access_token
        self.session_secret = session_secret.encode("utf-8")
        self._attempts.clear()

    def client_key_from_headers(self, peer_host: str | None, headers: Mapping[str, str]) -> str:
        """Identify remote client address for rate-limiting only (never for bypassing auth)."""
        for header in ("cf-connecting-ip", "x-real-ip", "x-forwarded-for"):
            val = headers.get(header)
            if val:
                return val.split(",", 1)[0].strip()
        return peer_host or "unknown"

    def is_locked_out(self, client_key: str) -> tuple[bool, int]:
        now = time.monotonic()
        state = self._attempts.get(client_key)
        if not state:
            return False, 0
        if state.locked_until > now:
            return True, max(1, int(state.locked_until - now))
        return False, 0

    def record_failure(self, client_key: str) -> tuple[bool, int]:
        now = time.monotonic()
        if len(self._attempts) > 2048:
            # Prune stale entries so memory remains bounded under scans.
            stale = [
                k
                for k, st in self._attempts.items()
                if st.locked_until < now and (not st.failures or now - st.failures[-1] > self.window_seconds)
            ]
            for k in stale:
                self._attempts.pop(k, None)

        state = self._attempts[client_key]
        state.failures = [t for t in state.failures if now - t <= self.window_seconds]
        state.failures.append(now)
        if len(state.failures) >= self.max_failures:
            state.locked_until = now + self.lockout_seconds
            state.failures.clear()
            return True, self.lockout_seconds
        return False, 0

    def clear_failures(self, client_key: str) -> None:
        self._attempts.pop(client_key, None)

    def verify_pin_or_token(self, secret_value: str) -> bool:
        if not secret_value:
            return False
        val = secret_value.strip()
        ok_pin = hmac.compare_digest(val, self.pin)
        ok_tok = hmac.compare_digest(val, self.access_token)
        return ok_pin or ok_tok

    def create_session_cookie(self) -> str:
        issued = str(int(time.time()))
        nonce = secrets.token_hex(12)
        payload = f"{issued}.{nonce}"
        sig = hmac.new(self.session_secret, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def verify_session_cookie(self, cookie_value: str | None) -> bool:
        if not cookie_value:
            return False
        parts = cookie_value.split(".")
        if len(parts) != 3:
            return False
        issued_str, nonce, sig = parts
        if not issued_str.isdigit() or not nonce or not sig:
            return False
        issued = int(issued_str)
        now = int(time.time())
        if issued > now + 60 or now - issued > SESSION_TTL_SECONDS:
            return False
        payload = f"{issued_str}.{nonce}"
        expected = hmac.new(self.session_secret, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)

    def is_request_authorized(
        self,
        cookies: Mapping[str, str],
        headers: Mapping[str, str],
        query_params: Mapping[str, str],
    ) -> bool:
        if not self.require_auth:
            return True
        if self.verify_session_cookie(cookies.get(SESSION_COOKIE_NAME)):
            return True
        query_key = query_params.get("key") or query_params.get("token")
        if query_key and self.verify_invite(query_key):
            return True
        header_key = headers.get("x-camlink-key", "")
        if header_key and self.verify_invite(header_key):
            return True
        auth_header = headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            bearer = auth_header[7:].strip()
            if self.verify_invite(bearer):
                return True
        return False
