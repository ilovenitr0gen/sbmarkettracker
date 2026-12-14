"""Password login for the web server: sessions and rate limiting of password guesses.

Sessions: a successful login creates a random 256-bit token, sent to the browser as an
HttpOnly, SameSite=Strict cookie. The server keeps sha256(token) -> expiry in memory, so
a restart logs everyone out. Sessions last SESSION_SECONDS from login (not sliding).

Rate limiting (only failed logins count):
  * per client IP: the first FREE_FAILURES failures are free; after the n-th failure with
    n >= FREE_FAILURES the IP is locked for min(2^(n - FREE_FAILURES), MAX_LOCK) seconds.
    A success resets the IP's count; an IP idle for IDLE_FORGET seconds is forgotten.
  * globally: at most GLOBAL_FAILURES failures per rolling GLOBAL_WINDOW seconds across
    all IPs; past that every login attempt is refused until the window slides.
A refused attempt is not checked against the password and does not count as a failure.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import deque

DEFAULT_PASSWORD = "greg"
COOKIE = "bt_session"
SESSION_SECONDS = 7 * 24 * 3600

FREE_FAILURES = 5
MAX_LOCK = 900
IDLE_FORGET = 24 * 3600
GLOBAL_FAILURES = 100
GLOBAL_WINDOW = 3600


def _h(s: str) -> bytes:
    return hashlib.sha256(s.encode()).digest()


class Auth:
    def __init__(self, password: str = DEFAULT_PASSWORD, clock=time.monotonic):
        self._pw = _h(password)
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[bytes, float] = {}        # sha256(token) -> expiry
        self._ips: dict[str, list[float]] = {}         # ip -> [failures, locked_until, last_seen]
        self._global: deque[float] = deque()           # times of recent failures

    # ---------------- sessions ----------------

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        key = _h(token)
        with self._lock:
            exp = self._sessions.get(key)
            if exp is None:
                return False
            if exp <= self._clock():
                del self._sessions[key]
                return False
            return True

    def logout(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._sessions.pop(_h(token), None)

    # ---------------- login ----------------

    def login(self, ip: str, password: str) -> tuple[str | None, int]:
        """Try a password from `ip`. Returns (token, 0) on success, (None, 0) on a wrong
        password, or (None, retry_after_seconds) if the attempt was refused unchecked."""
        now = self._clock()
        with self._lock:
            self._prune(now)
            wait = 0.0
            if len(self._global) >= GLOBAL_FAILURES:
                wait = self._global[0] + GLOBAL_WINDOW - now
            rec = self._ips.get(ip)
            if rec is not None:
                rec[2] = now
                wait = max(wait, rec[1] - now)
            if wait > 0:
                return None, max(1, int(wait + 0.999))
            ok = hmac.compare_digest(_h(password), self._pw)
            if ok:
                self._ips.pop(ip, None)
                token = secrets.token_urlsafe(32)
                self._sessions[_h(token)] = now + SESSION_SECONDS
                return token, 0
            rec = self._ips.setdefault(ip, [0, 0.0, now])
            rec[0] += 1
            if rec[0] >= FREE_FAILURES:
                rec[1] = now + min(2 ** (rec[0] - FREE_FAILURES), MAX_LOCK)
            self._global.append(now)
            return None, 0

    def _prune(self, now: float) -> None:
        while self._global and self._global[0] <= now - GLOBAL_WINDOW:
            self._global.popleft()
        for ip in [ip for ip, r in self._ips.items() if r[2] <= now - IDLE_FORGET and r[1] <= now]:
            del self._ips[ip]
        for k in [k for k, exp in self._sessions.items() if exp <= now]:
            del self._sessions[k]
