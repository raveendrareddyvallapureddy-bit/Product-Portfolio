"""Passwords, sessions, invite tokens, CSRF and simple rate limits."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from collections import defaultdict, deque

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

SESSION_COOKIE = "rr_session"
CSRF_COOKIE = "rr_csrf"
SESSION_DAYS = 14
ROLES = ("viewer", "analyst", "admin")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$16384$8$1$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        # Same work either way, so timing doesn't reveal whether the account exists.
        hashlib.scrypt(password.encode(), salt=b"0" * 16, n=2**14, r=8, p=1, dklen=32)
        return False
    _, n, r, p, salt, digest = stored.split("$")
    test = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    return hmac.compare_digest(test, base64.b64decode(digest))


def password_problem(password: str) -> str | None:
    if len(password) < 12:
        return "Use at least 12 characters."
    if password.lower() == password or password.upper() == password or not any(c.isdigit() for c in password):
        return "Mix upper and lower case letters and at least one number."
    return None


class Sessions:
    def __init__(self, secret: str):
        self.signer = URLSafeTimedSerializer(secret, salt="rr-session")

    def issue(self, user_id: int, version: int) -> str:
        return self.signer.dumps({"u": user_id, "v": version})

    def read(self, token: str | None) -> tuple[int, int] | None:
        if not token:
            return None
        try:
            data = self.signer.loads(token, max_age=SESSION_DAYS * 86400)
        except (BadSignature, SignatureExpired):
            return None
        return int(data["u"]), int(data["v"])


def new_token() -> tuple[str, str]:
    """A random token for a link, and the hash that is stored. Only the hash is kept."""
    token = secrets.token_urlsafe(32)
    return token, token_hash(token)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def csrf_ok(cookie_value: str | None, form_value: str | None) -> bool:
    return bool(cookie_value) and bool(form_value) and hmac.compare_digest(cookie_value, form_value)


class Limiter:
    """Counts events per key in a sliding window. In memory: one process, fine for one small instance."""

    def __init__(self, limit: int, window_seconds: int):
        self.limit, self.window = limit, window_seconds
        self.events: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def hit(self, key: str) -> bool:
        """Record an event; False if the key is over its limit."""
        now = time.monotonic()
        with self.lock:
            q = self.events[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

    def clear(self, key: str) -> None:
        with self.lock:
            self.events.pop(key, None)
