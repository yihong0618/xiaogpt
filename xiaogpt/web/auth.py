"""Authentication primitives for the xiaogpt Web management center.

Passwords are stored as salted scrypt hashes, sessions live only in memory and
login attempts are rate limited per client address.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from typing import Optional

SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SESSION_COOKIE = "xiaogpt_session"
CSRF_COOKIE = "xiaogpt_csrf"
SESSION_IDLE_SECONDS = 12 * 3600
SESSION_ABSOLUTE_SECONDS = 7 * 24 * 3600
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128


class PasswordError(ValueError):
    pass


def validate_password_strength(password: str) -> None:
    if not isinstance(password, str):
        raise PasswordError("密码格式无效")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise PasswordError(f"密码至少需要 {MIN_PASSWORD_LENGTH} 位")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise PasswordError("密码过长")
    if password.strip() != password or not password.strip():
        raise PasswordError("密码不能以空白开头/结尾或全为空白")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return "scrypt${}${}${}${}${}".format(
        SCRYPT_N,
        SCRYPT_R,
        SCRYPT_P,
        base64.urlsafe_b64encode(salt).decode("ascii"),
        base64.urlsafe_b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, stored: str) -> bool:
    if not stored or not isinstance(password, str):
        return False
    try:
        scheme, n_s, r_s, p_s, salt_b64, hash_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        n, r, p = int(n_s), int(r_s), int(p_s)
        # Bound parameters to avoid DoS from a tampered config file.
        if n < 2**12 or n > 2**20 or r < 1 or r > 32 or p < 1 or p > 16:
            return False
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(hash_b64.encode("ascii"))
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected)
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def generate_temp_password() -> str:
    return secrets.token_urlsafe(12)


class AuthManager:
    """Password verification and in-memory session management."""

    def __init__(
        self, password_hash: str = "", temporary_password: Optional[str] = None
    ):
        self._lock = threading.RLock()
        self.password_hash = password_hash or ""
        self._temp_hash = (
            hash_password(temporary_password) if temporary_password else ""
        )
        self._sessions: dict[str, dict[str, float]] = {}

    @property
    def configured(self) -> bool:
        return bool(self.password_hash)

    @property
    def password_is_temporary(self) -> bool:
        return not self.configured and bool(self._temp_hash)

    @property
    def can_login(self) -> bool:
        return bool(self.password_hash or self._temp_hash)

    def verify(self, password: str) -> bool:
        if not self.can_login:
            return False
        if self.password_hash and verify_password(password, self.password_hash):
            return True
        if self._temp_hash and verify_password(password, self._temp_hash):
            return True
        return False

    # -- sessions ----------------------------------------------------------
    def _prune(self, now: float) -> None:
        expired = [
            sid
            for sid, info in self._sessions.items()
            if now - info["last_seen"] > SESSION_IDLE_SECONDS
            or now - info["created"] > SESSION_ABSOLUTE_SECONDS
        ]
        for sid in expired:
            self._sessions.pop(sid, None)

    def create_session(self) -> str:
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            # Cap memory usage from abandoned sessions.
            if len(self._sessions) >= 64:
                oldest = min(
                    self._sessions, key=lambda s: self._sessions[s]["last_seen"]
                )
                self._sessions.pop(oldest, None)
            sid = secrets.token_urlsafe(32)
            self._sessions[sid] = {"created": now, "last_seen": now}
            return sid

    def validate_session(self, sid: Optional[str]) -> bool:
        if not sid:
            return False
        with self._lock:
            info = self._sessions.get(sid)
            if not info:
                return False
            now = time.monotonic()
            if (
                now - info["last_seen"] > SESSION_IDLE_SECONDS
                or now - info["created"] > SESSION_ABSOLUTE_SECONDS
            ):
                self._sessions.pop(sid, None)
                return False
            info["last_seen"] = now
            return True

    def revoke_session(self, sid: Optional[str]) -> None:
        if sid:
            with self._lock:
                self._sessions.pop(sid, None)

    def revoke_other_sessions(self, keep: Optional[str] = None) -> None:
        with self._lock:
            for sid in list(self._sessions):
                if sid != keep:
                    self._sessions.pop(sid, None)

    def change_password(self, old_password: Optional[str], new_password: str) -> None:
        validate_password_strength(new_password)
        with self._lock:
            if self.configured and not self.verify(old_password or ""):
                raise PasswordError("原密码不正确")
            elif not self.configured and self._temp_hash and old_password is not None:
                # Changing from a temporary password still requires knowing it.
                if old_password and not verify_password(old_password, self._temp_hash):
                    raise PasswordError("临时密码不正确")
            self.password_hash = hash_password(new_password)
            self._temp_hash = ""


class LoginRateLimiter:
    """Sliding window failure counter per client key."""

    def __init__(
        self, max_failures: int = 5, window_seconds: int = 300, max_keys: int = 1024
    ):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        items = [
            t for t in self._failures.get(key, []) if now - t < self.window_seconds
        ]
        if items:
            self._failures[key] = items
        else:
            self._failures.pop(key, None)
        return items

    def retry_after(self, key: str) -> int:
        with self._lock:
            now = time.monotonic()
            items = self._recent(key, now)
            if len(items) < self.max_failures:
                return 0
            return max(1, int(self.window_seconds - (now - items[0])) + 1)

    def record_failure(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            if len(self._failures) >= self.max_keys and key not in self._failures:
                # Drop the oldest key to keep memory bounded.
                oldest = min(self._failures, key=lambda k: max(self._failures[k]))
                self._failures.pop(oldest, None)
            items = self._recent(key, now)
            items.append(now)
            self._failures[key] = items

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
