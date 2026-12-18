"""Helpers for protecting credentials at rest.

Sensitive values (model API keys, Xiaomi passwords/cookies, the persisted
``.mi.token`` file, ...) are encrypted with Fernet (AES-128-CBC + HMAC-SHA256)
before they touch the disk. The master key lives in its own file with strict
permissions; on Windows it is additionally wrapped with DPAPI so the key file
is only usable by the same Windows user account.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import getpass
import hashlib
import json
import logging
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

ENCRYPTED_PREFIX = "enc:v1:"
KEY_FILE_ENV = "XIAOGPT_KEY_FILE"
MASTER_KEY_ENV = "XIAOGPT_MASTER_KEY"
DEFAULT_KEY_FILE_NAME = ".xiaogpt.key"


# --------------------------------------------------------------------------
# File permissions
# --------------------------------------------------------------------------
def secure_permissions(path: str | os.PathLike[str], is_dir: bool = False) -> None:
    """Restrict a file/directory to the current user (best effort)."""
    path = Path(path)
    try:
        os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:  # pragma: no cover - chmod is a no-op on some filesystems
        pass

    if os.name == "nt":  # pragma: no cover - exercised on Windows manually
        user = os.environ.get("USERNAME") or getpass.getuser()
        domain = os.environ.get("USERDOMAIN")
        who = f"{domain}\\{user}" if domain else user
        flag = "(OI)(CI)(F)" if is_dir else "(F)"
        try:
            subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{who}:{flag}"],
                capture_output=True,
                timeout=10,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            logger.warning("Could not tighten ACL on %s", path)


def atomic_write_text(
    path: str | os.PathLike[str], text: str, mode: int = 0o600
) -> None:
    """Write text atomically, restrict permissions before moving into place."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_name, mode)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        secure_permissions(path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


# --------------------------------------------------------------------------
# Windows DPAPI wrapper (stdlib only, no pywin32 dependency)
# --------------------------------------------------------------------------
class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.c_void_p)]


def _dpapi_available() -> bool:
    return os.name == "nt"


def _dpapi_crypt(data: bytes, protect: bool) -> bytes:
    if os.name != "nt":  # pragma: no cover - platform guard
        raise OSError("DPAPI is only available on Windows")
    from ctypes import wintypes

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    buffer = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), ctypes.cast(buffer, ctypes.c_void_p))
    blob_out = _DataBlob()
    if protect:
        fn = crypt32.CryptProtectData
        fn.argtypes = [
            ctypes.POINTER(_DataBlob),
            wintypes.LPCWSTR,
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DataBlob),
        ]
        fn.restype = wintypes.BOOL
        # CRYPTPROTECT_UI_FORBIDDEN = 0x1
        ok = fn(
            ctypes.byref(blob_in),
            "xiaogpt master key",
            None,
            None,
            None,
            0x01,
            ctypes.byref(blob_out),
        )
    else:
        fn = crypt32.CryptUnprotectData
        fn.argtypes = [
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.POINTER(_DataBlob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_DataBlob),
        ]
        fn.restype = wintypes.BOOL
        ok = fn(
            ctypes.byref(blob_in), None, None, None, None, 0x01, ctypes.byref(blob_out)
        )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


# --------------------------------------------------------------------------
# Secret cipher
# --------------------------------------------------------------------------
def _normalize_master_key(raw: str) -> bytes:
    """Accept a Fernet key or arbitrary passphrase (hashed to 32 bytes)."""
    raw = raw.strip()
    try:
        Fernet(raw.encode("ascii"))
        return raw.encode("ascii")
    except Exception:
        digest = hashlib.sha256(raw.encode("utf-8")).digest()
        return base64.urlsafe_b64encode(digest)


class SecretCipher:
    """Encrypt/decrypt small secrets with a Fernet key stored separately."""

    def __init__(self, key_file: Optional[str | os.PathLike[str]] = None):
        env_key = os.environ.get(MASTER_KEY_ENV, "").strip()
        self.key_file = Path(key_file) if key_file else None
        self._lock = threading.Lock()
        if env_key:
            self._fernet = Fernet(_normalize_master_key(env_key))
            self._source = "env"
            return
        if self.key_file is None:
            self.key_file = default_key_file()
        self._fernet = Fernet(self._load_or_create_key())
        self._source = "file"

    # -- key file lifecycle ------------------------------------------------
    def _load_or_create_key(self) -> bytes:
        with self._lock:
            if self.key_file and self.key_file.exists():
                return self._read_key_file(self.key_file)
            key = Fernet.generate_key()
            self._write_key_file(key)
            return key

    def _read_key_file(self, path: Path) -> bytes:
        text = path.read_text(encoding="utf-8").strip()
        if text.startswith("dpapi:v1:"):
            if not _dpapi_available():
                raise ValueError(
                    f"{path} is protected with Windows DPAPI and can only be read on Windows"
                )
            blob = base64.b64decode(text[len("dpapi:v1:") :])
            plain = _dpapi_crypt(blob, protect=False)
            key = plain.decode("ascii").strip()
            Fernet(key.encode("ascii"))
            return key.encode("ascii")
        # Plain key file (POSIX or fallback). Validate it.
        try:
            Fernet(text.encode("ascii"))
        except Exception as exc:
            raise ValueError(f"Invalid master key file: {path}") from exc
        return text.encode("ascii")

    def _write_key_file(self, key: bytes) -> None:
        assert self.key_file is not None
        # Restrict our own key directory, but never touch the ACL of a shared
        # directory such as the user's home folder.
        parent = self.key_file.parent
        try:
            if parent and parent != Path.home():
                secure_permissions(parent, is_dir=True)
        except OSError:
            pass
        if _dpapi_available():
            try:
                blob = _dpapi_crypt(key, protect=True)
                content = "dpapi:v1:" + base64.b64encode(blob).decode("ascii")
                atomic_write_text(self.key_file, content + "\n")
                return
            except OSError as exc:  # pragma: no cover - fallback
                logger.warning(
                    "DPAPI unavailable (%s); storing key file with ACL only", exc
                )
        atomic_write_text(self.key_file, key.decode("ascii") + "\n")

    # -- encryption API ----------------------------------------------------
    def encrypt(self, plaintext: str) -> str:
        token = self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")
        return ENCRYPTED_PREFIX + token

    def decrypt(self, stored: str) -> str:
        if not is_encrypted(stored):
            raise ValueError("Value is not encrypted")
        token = stored[len(ENCRYPTED_PREFIX) :]
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError(
                "Could not decrypt secret; was the master key changed?"
            ) from exc

    def encrypt_optional(self, value: Any) -> Any:
        if value is None or value == "":
            return value
        return self.encrypt(str(value))

    def decrypt_optional(self, value: Any) -> Any:
        if isinstance(value, str) and is_encrypted(value):
            return self.decrypt(value)
        return value


def is_encrypted(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


def default_key_file() -> Path:
    env_path = os.environ.get(KEY_FILE_ENV, "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return default_config_dir() / DEFAULT_KEY_FILE_NAME


def default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "xiaogpt"
    return Path.home() / ".xiaogpt"


def default_config_path() -> Path:
    env_path = os.environ.get("XIAOGPT_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return default_config_dir() / "config.yaml"


def mask_secret(value: str, keep: int = 4) -> str:
    """Return a display-safe hint for a secret (never the plaintext)."""
    if not value:
        return ""
    if len(value) <= keep:
        return "****"
    return "****" + value[-keep:]


# --------------------------------------------------------------------------
# Encrypted replacement for miservice's plaintext MiTokenStore
# --------------------------------------------------------------------------
class EncryptedMiTokenStore:
    """Drop-in token store for ``MiAccount`` that encrypts ``.mi.token``.

    Legacy plaintext JSON token files are still readable and are immediately
    rewritten in encrypted form.
    """

    def __init__(self, token_path: str | os.PathLike[str], cipher: SecretCipher):
        self.token_path = Path(token_path)
        self.cipher = cipher

    async def load_token(self) -> Optional[dict]:
        if not self.token_path.is_file():
            return None
        try:
            text = await asyncio.to_thread(self.token_path.read_text, encoding="utf-8")
        except OSError as exc:
            logger.exception("Failed to read token file %s: %s", self.token_path, exc)
            return None
        text = text.strip()
        if not text:
            return None
        if text.startswith("{"):
            # Legacy plaintext token file: accept in memory and encrypt now.
            try:
                token = json.loads(text)
            except json.JSONDecodeError:
                logger.warning("Ignoring malformed token file %s", self.token_path)
                return None
            try:
                await self.save_token(token)
                logger.info("Encrypted legacy plaintext token file %s", self.token_path)
            except OSError:
                logger.exception("Could not encrypt legacy token file")
            return token
        if is_encrypted(text):
            try:
                return json.loads(self.cipher.decrypt(text))
            except (ValueError, json.JSONDecodeError):
                logger.exception("Could not decrypt token file %s", self.token_path)
                return None
        logger.warning("Unrecognized token file format: %s", self.token_path)
        return None

    async def save_token(self, token: Optional[dict] = None) -> None:
        if token:
            payload = self.cipher.encrypt(
                json.dumps(token, ensure_ascii=False, indent=2)
            )
            await asyncio.to_thread(atomic_write_text, self.token_path, payload + "\n")
        elif self.token_path.exists():
            # miservice calls ``save_token()`` with no argument when a service
            # token is rejected, which would also drop the long-lived passToken
            # and force a fresh QR login after restart. Keep the passToken-only
            # credentials so the next request can renew automatically.
            minimal: Optional[dict] = None
            existing = await self.load_token()
            if isinstance(existing, dict) and all(
                existing.get(key) for key in ("deviceId", "userId", "passToken")
            ):
                minimal = {
                    key: existing[key] for key in ("deviceId", "userId", "passToken")
                }
            if minimal is not None:
                payload = self.cipher.encrypt(
                    json.dumps(minimal, ensure_ascii=False, indent=2)
                )
                try:
                    await asyncio.to_thread(
                        atomic_write_text, self.token_path, payload + "\n"
                    )
                except OSError as exc:
                    logger.exception(
                        "Exception on trimming token %s: %s", self.token_path, exc
                    )
                return
            try:
                await asyncio.to_thread(self.token_path.unlink)
            except OSError as exc:
                logger.exception(
                    "Exception on removing token %s: %s", self.token_path, exc
                )

    async def clear_token(self) -> None:
        """Explicitly delete stored credentials (logout/re-login)."""
        if self.token_path.exists():
            try:
                await asyncio.to_thread(self.token_path.unlink)
            except OSError as exc:
                logger.exception(
                    "Exception on removing token %s: %s", self.token_path, exc
                )
