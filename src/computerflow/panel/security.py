"""Loopback authentication, Host/Origin checks, CSRF protection, and URL-token rejection."""

from __future__ import annotations

import hmac
import secrets
import time
from urllib.parse import parse_qs

_PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_FORBIDDEN_QUERY_KEYS = frozenset(
    {"token", "session", "auth", "key", "csrf", "code", "handoff", "api_key"}
)


class PanelAuth:
    def __init__(self, host: str = "127.0.0.1", port: int = 47832):
        self.host = host
        self.port = port
        self.session_token = secrets.token_urlsafe(32)
        self.csrf_token = secrets.token_urlsafe(32)
        raw_code = "".join(secrets.choice(_PAIRING_ALPHABET) for _ in range(8))
        self.pairing_code = f"{raw_code[:4]}-{raw_code[4:]}"
        self._handoffs: dict[str, float] = {}

    def bind(self, host: str, port: int) -> None:
        self.host = host
        self.port = port

    @property
    def base_url(self) -> str:
        formatted_host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{formatted_host}:{self.port}"

    @property
    def ws_url(self) -> str:
        formatted_host = f"[{self.host}]" if ":" in self.host else self.host
        return f"ws://{formatted_host}:{self.port}"

    def allowed_hosts(self) -> set[str]:
        formatted_host = f"[{self.host}]" if ":" in self.host else self.host
        return {f"{formatted_host}:{self.port}"}

    def allowed_origins(self) -> set[str]:
        return {self.base_url}

    def create_handoff(self, ttl_seconds: float = 60.0) -> str:
        now = time.monotonic()
        expired = [k for k, exp in self._handoffs.items() if exp <= now]
        for key in expired:
            self._handoffs.pop(key, None)
        while len(self._handoffs) >= 16:
            oldest = next(iter(self._handoffs))
            self._handoffs.pop(oldest, None)
        token = secrets.token_urlsafe(32)
        self._handoffs[token] = now + ttl_seconds
        return token

    def consume_handoff(self, token: str) -> bool:
        now = time.monotonic()
        matched: str | None = None
        for key, exp in list(self._handoffs.items()):
            if exp <= now:
                self._handoffs.pop(key, None)
                continue
            if hmac.compare_digest(key, token):
                matched = key
        if matched is not None:
            self._handoffs.pop(matched, None)
            return True
        return False

    def authenticate_credential(self, credential: str) -> bool:
        cleaned = credential.strip()
        if not cleaned:
            return False
        if hmac.compare_digest(cleaned, self.session_token):
            return True
        normalized_code = cleaned.upper()
        if "-" not in normalized_code and len(normalized_code) == 8:
            normalized_code = f"{normalized_code[:4]}-{normalized_code[4:]}"
        return hmac.compare_digest(normalized_code, self.pairing_code)

    def validate_host(self, headers: dict[str, str]) -> bool:
        host = headers.get("host", "").strip().lower()
        return host in self.allowed_hosts()

    def validate_origin(
        self, headers: dict[str, str], *, required: bool, allow_null: bool = False
    ) -> bool:
        origin = headers.get("origin")
        if origin is None:
            return not required
        cleaned = origin.strip().lower()
        if allow_null and cleaned == "null":
            return True
        return cleaned in self.allowed_origins()

    @staticmethod
    def query_has_forbidden_tokens(query_string: str) -> bool:
        if not query_string:
            return False
        parsed = parse_qs(query_string, keep_blank_values=True)
        return any(key.casefold() in _FORBIDDEN_QUERY_KEYS for key in parsed)

    def is_authenticated(self, headers: dict[str, str]) -> bool:
        raw_cookie = headers.get("cookie", "")
        if not raw_cookie:
            return False
        for part in raw_cookie.split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name == "cf_session" and hmac.compare_digest(value, self.session_token):
                return True
        return False

    def validate_csrf(self, headers: dict[str, str]) -> bool:
        token = headers.get("x-computerflow-csrf", "").strip()
        return bool(token) and hmac.compare_digest(token, self.csrf_token)

    def session_cookie_header(self) -> str:
        return f"cf_session={self.session_token}; HttpOnly; SameSite=Strict; Path=/"

    @staticmethod
    def clear_cookie_header() -> str:
        return "cf_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"

    def security_headers(self, *, content_type: str, no_store: bool = True) -> dict[str, str]:
        headers = {
            "Content-Type": content_type,
            "Content-Security-Policy": (
                "default-src 'self'; "
                "script-src 'self'; "
                "style-src 'self'; "
                "img-src 'self' data:; "
                f"connect-src 'self' {self.base_url} {self.ws_url}; "
                "frame-ancestors 'none'; "
                "base-uri 'self'; "
                "form-action 'self'"
            ),
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        }
        if no_store:
            headers["Cache-Control"] = "no-store"
        return headers
