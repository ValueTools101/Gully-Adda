"""Website login: one shared family password, a signed session cookie, CSRF
tokens on every form, and a lockout after repeated wrong passwords."""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request

from ..config import get_settings

MAX_FAILURES = 5
LOCK_SECONDS = 15 * 60
SESSION_DAYS = 30
_PLACEHOLDERS = {"", "change-me"}


def web_configured() -> str | None:
    """Returns a problem description, or None if login can work."""
    s = get_settings()
    if s.family_web_password in _PLACEHOLDERS:
        return "FAMILY_WEB_PASSWORD is not set on the server."
    if s.session_secret in _PLACEHOLDERS or len(s.session_secret) < 16:
        return "SESSION_SECRET is not set on the server (16+ characters)."
    return None


@dataclass
class _Attempts:
    failures: int = 0
    locked_until: float = 0.0


class LoginGuard:
    """In-memory, per client address. Behind a reverse proxy every visitor
    shares one address, so a lockout then applies to everyone, which is the
    safe direction for a family site."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._by_client: dict[str, _Attempts] = {}
        self._lock = threading.Lock()

    def locked_for(self, client: str) -> float:
        with self._lock:
            a = self._by_client.get(client)
            return max(0.0, a.locked_until - self._clock()) if a else 0.0

    def check(self, client: str, password: str) -> bool:
        if self.locked_for(client) > 0:
            return False
        ok = hmac.compare_digest(password.encode(), get_settings().family_web_password.encode())
        with self._lock:
            a = self._by_client.setdefault(client, _Attempts())
            if ok:
                self._by_client.pop(client, None)
            else:
                a.failures += 1
                if a.failures >= MAX_FAILURES:
                    a.locked_until = self._clock() + LOCK_SECONDS
                    a.failures = 0
        return ok


guard = LoginGuard()


def client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def is_logged_in(request: Request) -> bool:
    return bool(request.session.get("auth"))


def log_in(request: Request) -> None:
    request.session.clear()
    request.session["auth"] = True
    request.session["csrf"] = secrets.token_urlsafe(24)


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = request.session["csrf"] = secrets.token_urlsafe(24)
    return tok


def check_csrf(request: Request, token: str | None) -> None:
    expected = request.session.get("csrf")
    if not expected or not token or not hmac.compare_digest(expected, token):
        raise HTTPException(403, "form expired, reload the page and try again")
