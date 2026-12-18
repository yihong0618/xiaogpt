"""Durable configuration storage with encrypted secrets.

``config.yaml`` only holds non-sensitive settings.  Anything that looks like a
credential is stripped from it and stored in ``secrets.yaml`` as Fernet
ciphertext (``enc:v1:...``).  The Web UI and CLI never see plaintext once it
has been saved.
"""

from __future__ import annotations

import copy
import dataclasses
import logging
import os
import re
import shutil
import threading
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

from xiaogpt.config import Config
from xiaogpt.security import (
    DEFAULT_KEY_FILE_NAME,
    ENCRYPTED_PREFIX,
    KEY_FILE_ENV,
    MASTER_KEY_ENV,
    SecretCipher,
    atomic_write_text,
    default_config_path,
    is_encrypted,
    mask_secret,
    secure_permissions,
)

logger = logging.getLogger(__name__)

# Keys whose values are encrypted at rest and never returned in plaintext.
SENSITIVE_KEY_NAMES = {
    "api_key",
    "password",
    "cookie",
    "volc_access_key",
    "volc_secret_key",
    "secret_key",
    "access_key",
    "access_token",
    "refresh_token",
    "id_token",
    "session_token",
    "client_secret",
    "app_secret",
    "private_key",
    "token",
    "secret",
    "key",
    "authorization",
    "pass_token",
    "pass_token_key",
    "servicetoken",
    "passtoken",
}
SENSITIVE_SUFFIXES = (
    "_password",
    "_api_key",
    "_secret_key",
    "_access_key",
    "_token",
    "_secret",
    "_private_key",
)
# Values that are identifiers rather than credentials.
NON_SENSITIVE_KEYS = {
    "password_hash",
    "web_password_hash",
    "voice_key",
    "fish_voice_key",
}
SECRETS_VERSION = 1

_CONFIG_PATH_KEYS = {"web", "providers", "active_provider"}


class ConfigError(Exception):
    """Raised when configuration files are invalid."""


def is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in NON_SENSITIVE_KEYS or lowered.endswith("_hash"):
        return False
    return lowered in SENSITIVE_KEY_NAMES or lowered.endswith(SENSITIVE_SUFFIXES)


def _join_path(path: Iterable[Any]) -> str:
    return ".".join(str(part) for part in path)


def _split_path(path: str) -> tuple[Any, ...]:
    return tuple(
        int(part) if part.isdigit() else part for part in path.split(".") if part != ""
    )


def _get_path(obj: Any, path: tuple[Any, ...]) -> Any:
    current = obj
    for part in path:
        if isinstance(current, list):
            current = current[int(part)]
        elif isinstance(current, dict):
            current = current[part]
        else:
            raise KeyError(path)
    return current


def _set_path(obj: Any, path: tuple[Any, ...], value: Any) -> None:
    current = obj
    for index, part in enumerate(path[:-1]):
        next_part = path[index + 1]
        if isinstance(current, list):
            idx = int(part)
            while len(current) <= idx:
                current.append({})
            if current[idx] is None:
                current[idx] = [] if isinstance(next_part, int) else {}
            current = current[idx]
            continue
        if part not in current or current[part] is None:
            current[part] = [] if isinstance(next_part, int) else {}
        current = current[part]
    last = path[-1]
    if isinstance(current, list):
        idx = int(last)
        while len(current) <= idx:
            current.append(None)
        current[idx] = value
    else:
        current[last] = value


def _delete_path(obj: Any, path: tuple[Any, ...]) -> None:
    current = obj
    for part in path[:-1]:
        if isinstance(current, list):
            current = current[int(part)]
        else:
            current = current[part]
    last = path[-1]
    if isinstance(current, list):
        current[int(last)] = None
    elif isinstance(current, dict):
        current.pop(last, None)


def iter_secret_values(obj: Any, prefix: tuple[Any, ...] = ()):
    """Yield ``(path_tuple, value)`` for every non-empty sensitive scalar."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            path = prefix + (key,)
            if is_sensitive_key(str(key)):
                if value is not None and value != "":
                    yield path, value
            else:
                yield from iter_secret_values(value, path)
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            yield from iter_secret_values(value, prefix + (index,))


def collect_secret_strings(obj: Any) -> list[str]:
    """Return plaintext secret strings (for log redaction)."""
    values: list[str] = []
    for _, value in iter_secret_values(obj):
        if isinstance(value, (str, int, float)):
            text = str(value)
            if len(text) >= 4:
                values.append(text)
    return sorted(set(values), key=len, reverse=True)


def to_plain(value: Any) -> Any:
    """Convert dataclass/tuples into plain YAML/JSON friendly objects."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return to_plain(dataclasses.asdict(value))
    if isinstance(value, dict):
        return {key: to_plain(val) for key, val in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_plain(item) for item in value]
    return value


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"无法读取配置文件 {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件格式错误（应为映射）：{path}")
    return data


def _write_backup(path: Path) -> None:
    if path.exists():
        backup = path.with_name(path.name + ".bak")
        try:
            shutil.copy2(path, backup)
            secure_permissions(backup)
        except OSError as exc:
            logger.warning("Could not back up %s: %s", path, exc)


class ConfigStore:
    """Read/write ``config.yaml`` plus encrypted ``secrets.yaml``."""

    def __init__(
        self,
        config_path: Optional[str | os.PathLike[str]] = None,
        cipher: Optional[SecretCipher] = None,
    ):
        self.config_path = (
            Path(config_path).expanduser() if config_path else default_config_path()
        )
        self.config_dir = self.config_path.parent
        self.secrets_path = self.config_dir / "secrets.yaml"
        self.backup_path = self.config_dir / (self.config_path.name + ".bak")
        self.secrets_backup_path = self.config_dir / (self.secrets_path.name + ".bak")

        if cipher is None:
            key_file = self._default_key_file()
            cipher = SecretCipher(key_file)
        self.cipher = cipher
        self._lock = threading.RLock()
        self._extra: dict[str, Any] = {}
        self._load_extra()

    # -- construction helpers ---------------------------------------------
    def _default_key_file(self) -> Optional[Path]:
        if os.environ.get(MASTER_KEY_ENV, "").strip():
            return None
        env_path = os.environ.get(KEY_FILE_ENV, "").strip()
        if env_path:
            return Path(env_path).expanduser()
        return self.config_dir / DEFAULT_KEY_FILE_NAME

    def _load_extra(self) -> None:
        """Remember unknown keys so round-tripping doesn't drop user fields."""
        if not self.config_path.exists():
            self._extra = {}
            return
        try:
            raw = _read_yaml(self.config_path)
        except ConfigError:
            self._extra = {}
            return
        known = set(Config.__dataclass_fields__)
        self._extra = {k: v for k, v in raw.items() if k not in known}

    # -- reading -----------------------------------------------------------
    def _decrypt_secrets(self, raw: dict) -> dict:
        if not self.secrets_path.exists():
            return raw
        doc = _read_yaml(self.secrets_path)
        entries = doc.get("secrets") or {}
        if not isinstance(entries, dict):
            raise ConfigError(f"secrets 文件格式错误：{self.secrets_path}")
        for path_str, stored in entries.items():
            if not isinstance(stored, str):
                raise ConfigError(f"secrets 条目不是字符串：{path_str}")
            if not is_encrypted(stored):
                raise ConfigError(
                    f"secrets 文件包含未加密内容：{path_str}。请检查文件权限并重新保存配置。"
                )
            path = _split_path(path_str)
            try:
                value = self.cipher.decrypt(stored)
            except ValueError as exc:
                raise ConfigError(
                    f"无法解密密钥 {path_str}：主密钥可能已更换或文件损坏"
                ) from exc
            # Only inject when the target still exists or the path is a top-level secret.
            try:
                _set_path(raw, path, value)
            except (KeyError, IndexError, TypeError):
                logger.warning("Ignoring orphaned secret entry: %s", path_str)
        return raw

    def load_raw(self) -> dict:
        """Load merged configuration with decrypted secrets (in memory only)."""
        with self._lock:
            raw = _read_yaml(self.config_path) if self.config_path.exists() else {}
            raw = self._decrypt_secrets(raw)
            return raw

    def load_public_raw(self) -> dict:
        """Return merged config with every secret value masked for the API."""
        raw = self.load_raw()
        return mask_secrets_in_dict(raw)

    def has_plaintext_secrets(self) -> bool:
        if not self.config_path.exists():
            return False
        raw = _read_yaml(self.config_path)
        return any(True for _ in iter_secret_values(raw))

    def migrate_legacy_secrets(self) -> bool:
        """Move plaintext secrets out of config.yaml into encrypted secrets.yaml."""
        with self._lock:
            if not self.has_plaintext_secrets():
                # Still tighten permissions if files exist.
                for path in (self.config_path, self.secrets_path):
                    if path.exists():
                        secure_permissions(path)
                return False
            raw = self.load_raw()
            _write_backup(self.config_path)
            if self.secrets_path.exists():
                _write_backup(self.secrets_path)
            self._write_split(raw, backup=False)
            logger.info(
                "Migrated plaintext secrets from %s to encrypted storage",
                self.config_path,
            )
            return True

    # -- writing -----------------------------------------------------------
    def _split(self, raw: dict) -> tuple[dict, dict[str, str]]:
        config_part = copy.deepcopy(raw)
        secrets_map: dict[str, str] = {}
        for path, value in list(iter_secret_values(raw)):
            secrets_map[_join_path(path)] = self.cipher.encrypt(str(value))
            _delete_path(config_part, path)
        _prune_empty_lists(config_part)
        return config_part, secrets_map

    def _write_split(self, raw: dict, backup: bool = True) -> None:
        config_part, secrets_map = self._split(raw)
        secrets_doc = {"version": SECRETS_VERSION, "secrets": secrets_map}
        config_text = yaml.safe_dump(config_part, allow_unicode=True, sort_keys=False)
        secrets_text = yaml.safe_dump(secrets_doc, allow_unicode=True, sort_keys=False)
        assert not any(
            True for _ in iter_secret_values(config_part)
        ), "secret leaked to config.yaml"
        if backup:
            _write_backup(self.config_path)
            _write_backup(self.secrets_path)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        try:
            if self.config_dir != Path.home():
                secure_permissions(self.config_dir, is_dir=True)
        except OSError:
            pass
        atomic_write_text(self.secrets_path, secrets_text)
        atomic_write_text(self.config_path, config_text)

    def save_config(self, config: Config) -> dict:
        """Persist a Config object and return the merged plaintext snapshot."""
        with self._lock:
            raw = to_plain(config)
            # Preserve unknown user keys that we never interpreted.
            for key, value in self._load_extra_from_disk().items():
                raw.setdefault(key, value)
            self._write_split(raw)
            return raw

    def _load_extra_from_disk(self) -> dict:
        if not self.config_path.exists():
            return dict(self._extra)
        try:
            return dict(self._extra)
        except Exception:  # pragma: no cover
            return {}

    def save_raw(self, raw: dict) -> None:
        with self._lock:
            self._write_split(raw)

    def export_sanitized(self, config: Optional[Config] = None) -> dict:
        """Export a config dict with every credential removed."""
        raw = to_plain(config) if config is not None else self.load_raw()
        raw = copy.deepcopy(raw)
        for path, _ in list(iter_secret_values(raw)):
            _delete_path(raw, path)
        web = raw.get("web")
        if isinstance(web, dict):
            web.pop("password_hash", None)
            web.pop("password", None)
        return raw

    def restore_backup(self) -> bool:
        """Restore config.yaml(.bak) and secrets.yaml(.bak) after validation."""
        with self._lock:
            if not self.backup_path.exists():
                return False
            try:
                config_doc = (
                    yaml.safe_load(self.backup_path.read_text(encoding="utf-8")) or {}
                )
                if not isinstance(config_doc, dict):
                    raise ConfigError("备份的配置格式错误")
                if self.secrets_backup_path.exists():
                    secrets_doc = (
                        yaml.safe_load(
                            self.secrets_backup_path.read_text(encoding="utf-8")
                        )
                        or {}
                    )
                    entries = secrets_doc.get("secrets") or {}
                    for path_str, stored in entries.items():
                        if not isinstance(stored, str) or not is_encrypted(stored):
                            raise ConfigError(f"备份的密钥条目未加密：{path_str}")
                        self.cipher.decrypt(stored)
                    secrets_text = self.secrets_backup_path.read_text(encoding="utf-8")
                else:
                    secrets_text = None
                config_text = self.backup_path.read_text(encoding="utf-8")
            except (OSError, yaml.YAMLError, ValueError, ConfigError) as exc:
                raise ConfigError(f"备份无法恢复：{exc}") from exc

            atomic_write_text(self.config_path, config_text)
            if secrets_text is not None:
                atomic_write_text(self.secrets_path, secrets_text)
            self._load_extra()
            return True

    # -- Config construction ----------------------------------------------
    def build_config(self, options: Any = None) -> Config:
        """Build a Config from YAML + argparse overrides (same precedence as before)."""
        raw = self.load_raw()
        data: dict[str, Any] = {}
        for key, value in raw.items():
            if value is None:
                continue
            if key == "keyword":
                if not isinstance(value, list):
                    value = [value]
                value = [kw for kw in value if kw]
            elif key == "openai_key":
                key = "api_key"
            elif key == "enable_edge_tts":
                key, value = "tts", "edge"
            if key in Config.__dataclass_fields__:
                data[key] = value
        if options is not None:
            for key, value in vars(options).items():
                if value is not None and key in Config.__dataclass_fields__:
                    data[key] = value
        if data.get("tts") == "volc":
            tts_options = dict(data.get("tts_options") or {})
            if data.get("volc_access_key"):
                tts_options.setdefault("access_key", data["volc_access_key"])
            if data.get("volc_secret_key"):
                tts_options.setdefault("secret_key", data["volc_secret_key"])
            data["tts_options"] = tts_options
        # Normalise web settings so consumers always get a complete dict.
        web = dict(data.get("web") or {})
        web.setdefault("enabled", True)
        web.setdefault("host", "127.0.0.1")
        web.setdefault("port", 9528)
        web.setdefault("password_hash", "")
        data["web"] = web
        try:
            return Config(**data)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"配置无效：{exc}") from exc


def _prune_empty_lists(obj: Any) -> None:
    """Drop list items that became ``None`` after secret removal."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(value, list):
                value[:] = [item for item in value if item is not None]
                for item in value:
                    _prune_empty_lists(item)
            elif isinstance(value, dict):
                _prune_empty_lists(value)


def mask_secrets_in_dict(raw: Any) -> Any:
    """Deep-copy config and mask every sensitive scalar."""
    result = copy.deepcopy(raw)
    _mask_in_place(result)
    return result


def _mask_in_place(obj: Any) -> None:
    if isinstance(obj, dict):
        for key, value in list(obj.items()):
            if is_sensitive_key(str(key)):
                if value:
                    obj[key] = mask_secret(str(value))
                # keep empty values empty
            else:
                _mask_in_place(value)
    elif isinstance(obj, list):
        for item in obj:
            _mask_in_place(item)


def redact_text(text: str, secrets_values: Iterable[str] = ()) -> str:
    """Remove credentials and token patterns from arbitrary text."""
    text = str(text)
    for value in secrets_values:
        if value and len(value) >= 4:
            text = text.replace(value, "***")
    patterns = [
        (r"(?i)(Bearer\s+)[A-Za-z0-9._\-~+/=]+", r"\1***"),
        (
            r"(?i)((?:passToken|serviceToken|userId|deviceId|api[_-]?key|password|cookie|token|secret)\s*[=:]\s*)[^\s,;&\"'}]+",
            r"\1***",
        ),
        (r"\bsk-[A-Za-z0-9_\-]{6,}", "sk-***"),
        (r"enc:v1:[A-Za-z0-9_\-=]+", "enc:v1:***"),
    ]
    for pattern, replacement in patterns:
        text = re.sub(pattern, replacement, text)
    return text
