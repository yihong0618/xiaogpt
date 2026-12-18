"""Runtime state, validation and operations behind the Web management UI."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import logging
import re
import secrets
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from xiaogpt.bot import Chatbot
from xiaogpt.config import Config, HARDWARE_COMMAND_DICT, normalize_thinking
from xiaogpt.config_store import (
    ConfigError,
    collect_secret_strings,
    is_sensitive_key,
    mask_secret,
    mask_secrets_in_dict,
    redact_text,
    to_plain,
)
from xiaogpt.mi_login import (
    MiLoginError,
    MiQrLoginSession,
    default_session_factory,
)
from xiaogpt.utils import validate_proxy

logger = logging.getLogger(__name__)

ALLOWED_TTS = {
    "mi",
    "mimo",
    "edge",
    "azure",
    "openai",
    "google",
    "baidu",
    "volc",
    "minimax",
    "fish",
}

HOT_KEYS = {
    "prompt",
    "keyword",
    "change_prompt_keyword",
    "start_conversation",
    "end_conversation",
    "mute_xiaoai",
    "stream",
    "verbose",
    "gpt_options",
    "thinking",
}
MODEL_KEYS = {"model", "api_key", "api_base", "api_format", "proxy"}
TTS_KEYS = {"tts", "tts_options", "volc_access_key", "volc_secret_key"}
RECONNECT_KEYS = {"hardware", "mi_did", "account", "password", "cookie"}
WEB_KEYS = {"host", "port", "enabled"}
TOKEN_KEYS = {
    "token_limit_daily",
    "token_limit_weekly",
    "token_limit_monthly",
    "token_limit_total",
}
EDITABLE_KEYS = HOT_KEYS | MODEL_KEYS | TTS_KEYS | RECONNECT_KEYS | TOKEN_KEYS

PROFILE_KEYS = (
    "model",
    "api_key",
    "api_base",
    "api_format",
    "gpt_options",
    "thinking",
    "proxy",
)
# Renew Xiaomi service tokens in the background with the stored passToken.
TOKEN_REFRESH_INTERVAL = 6 * 3600

MODEL_RE = re.compile(r"^[^\s:]+:[^\s]+$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Event bus and log capture
# ---------------------------------------------------------------------------
class EventBus:
    """Fan-out for SSE subscribers; thread-safe publish."""

    def __init__(self, max_queue: int = 100):
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.max_queue = max_queue
        self._subscribers: set[asyncio.Queue] = set()

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=self.max_queue)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def publish(self, event_type: str, data: dict) -> None:
        payload = {"type": event_type, "data": data, "ts": time.time()}
        loop = self.loop
        if loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        def _deliver() -> None:
            for queue in list(self._subscribers):
                try:
                    queue.put_nowait(payload)
                except asyncio.QueueFull:
                    # Slow client: drop oldest then enqueue latest.
                    try:
                        queue.get_nowait()
                        queue.put_nowait(payload)
                    except Exception:
                        pass

        if running is loop:
            _deliver()
        elif not loop.is_closed():
            loop.call_soon_threadsafe(_deliver)


class RedactingLogFilter(logging.Filter):
    """Redact secrets from log records before any handler formats them."""

    def __init__(self, runtime: "RuntimeState"):
        super().__init__()
        self.runtime = runtime

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = self.runtime.redact_text(record.getMessage())
            record.args = None
        except Exception:  # pragma: no cover - logging must not crash
            pass
        return True


class LogCaptureHandler(logging.Handler):
    """Collect runtime logs into a ring buffer and broadcast them via SSE."""

    def __init__(self, runtime: "RuntimeState"):
        super().__init__(level=logging.INFO)
        self.runtime = runtime
        self.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"
            )
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.runtime.redact_text(self.format(record))
            entry = {
                "time": time.time(),
                "level": record.levelname,
                "logger": record.name,
                "message": message[:4000],
            }
            self.runtime.logs.append(entry)
            self.runtime.events.publish("log", entry)
        except Exception:  # pragma: no cover - logging must not crash
            pass


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------
def _ensure_str(
    value: Any, field: str, max_len: int = 4000, allow_empty: bool = False
) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "invalid_field", f"{field} 必须是字符串")
    if CONTROL_RE.search(value):
        raise ApiError(400, "invalid_field", f"{field} 包含非法控制字符")
    if not allow_empty and not value.strip():
        raise ApiError(400, "invalid_field", f"{field} 不能为空")
    if len(value) > max_len:
        raise ApiError(400, "invalid_field", f"{field} 过长（最多 {max_len} 字符）")
    return value


def _ensure_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ApiError(400, "invalid_field", f"{field} 必须是布尔值")
    return value


def _ensure_options(value: Any, field: str) -> dict:
    if not isinstance(value, dict):
        raise ApiError(400, "invalid_field", f"{field} 必须是对象")
    for key in value:
        if not isinstance(key, str) or not key or len(key) > 64:
            raise ApiError(400, "invalid_field", f"{field} 的键不合法")
    import json

    try:
        serialized = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ApiError(
            400, "invalid_field", f"{field} 只能是 JSON 可序列化的值"
        ) from exc
    if len(serialized) > 8192:
        raise ApiError(400, "invalid_field", f"{field} 过大")
    return value


def _ensure_keywords(value: Any, field: str, max_items: int = 20) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value:
        raise ApiError(400, "invalid_field", f"{field} 至少需要 1 项")
    if len(value) > max_items:
        raise ApiError(400, "invalid_field", f"{field} 最多 {max_items} 项")
    result: list[str] = []
    for item in value:
        text = _ensure_str(item, field, max_len=32).strip()
        if not text:
            raise ApiError(400, "invalid_field", f"{field} 不能包含空项")
        if text in result:
            raise ApiError(400, "invalid_field", f"{field} 存在重复项：{text}")
        result.append(text)
    return result


def validate_model(value: Any) -> str:
    text = _ensure_str(value, "model", max_len=200).strip()
    if not MODEL_RE.match(text):
        raise ApiError(400, "invalid_field", "model 格式必须为 provider:model")
    return text


def validate_api_base(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    text = _ensure_str(value, "api_base", max_len=500).strip()
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ApiError(400, "invalid_field", "api_base 必须是 http(s) URL")
    if parsed.username or parsed.password:
        raise ApiError(400, "invalid_field", "api_base 不能包含用户名或密码")
    if any(ch in text for ch in ("\r", "\n", " ")):
        raise ApiError(400, "invalid_field", "api_base 不能包含空白字符")
    return text


def validate_proxy_value(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    text = _ensure_str(value, "proxy", max_len=500).strip()
    try:
        validate_proxy(text)
    except ValueError as exc:
        raise ApiError(400, "invalid_field", f"proxy 格式无效：{exc}") from exc
    return text


def validate_tts(value: Any) -> str:
    text = _ensure_str(value, "tts", max_len=32)
    if text not in ALLOWED_TTS:
        raise ApiError(400, "invalid_field", "tts 不是受支持的引擎")
    return text


def validate_thinking(value: Any) -> str:
    try:
        return normalize_thinking(value)
    except ValueError as exc:
        raise ApiError(
            400, "invalid_field", "thinking 只能是默认（空）、开启(on) 或关闭(off)"
        ) from exc


def validate_web_key(key: str, value: Any) -> Any:
    if key == "host":
        text = _ensure_str(value, "web.host", max_len=253).strip()
        if not re.match(r"^[A-Za-z0-9.\-:\[\]]+$", text):
            raise ApiError(400, "invalid_field", "web.host 格式无效")
        return text
    if key == "port":
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not (1 <= value <= 65535)
        ):
            raise ApiError(400, "invalid_field", "web.port 必须是 1-65535 的整数")
        return value
    if key == "enabled":
        return _ensure_bool(value, "web.enabled")
    raise ApiError(400, "invalid_field", f"不支持的 web 配置项：{key}")


# ---------------------------------------------------------------------------
# RuntimeState
# ---------------------------------------------------------------------------
class RuntimeState:
    def __init__(self, miboy: Any, store: Any, version: str = ""):
        self.miboy = miboy
        self.store = store
        self.config: Config = miboy.config
        self.version = version
        self.created_at = time.time()
        self.logs: deque[dict] = deque(maxlen=300)
        self.events = EventBus()
        self.auth = None  # set by server
        self._lock = asyncio.Lock()
        self._log_handler: Optional[LogCaptureHandler] = None
        self._log_filter: Optional[RedactingLogFilter] = None
        self.refresh_interval = TOKEN_REFRESH_INTERVAL
        self.token_refresh: dict[str, Any] = {
            "last_attempt_at": None,
            "last_success_at": None,
            "last_error": None,
        }
        self.quota_check_interval = 10.0
        self._quota_watch_task: Optional[asyncio.Task] = None
        self._refresh_task: Optional[asyncio.Task] = None
        self._qr_login: Optional[MiQrLoginSession] = None
        self.qr_session_factory: Optional[Any] = None  # test hook
        if hasattr(miboy, "add_listener"):
            miboy.add_listener(self._on_bot_event)

    # -- lifecycle ---------------------------------------------------------
    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self.events.set_loop(loop)

    def start_log_capture(self) -> None:
        if self._log_filter is None:
            self._log_filter = RedactingLogFilter(self)
            logger.addFilter(self._log_filter)
        if self._log_handler is None:
            self._log_handler = LogCaptureHandler(self)
            logger.addHandler(self._log_handler)

    def stop_log_capture(self) -> None:
        if self._log_handler is not None:
            logger.removeHandler(self._log_handler)
            self._log_handler = None
        if self._log_filter is not None:
            logger.removeFilter(self._log_filter)
            self._log_filter = None

    def _on_bot_event(self, event: str, data: dict) -> None:
        if event == "qa":
            self.events.publish("qa", data)
            return
        if event == "error":
            self.events.publish("error", data)
            return
        self.events.publish(event, data)
        if event == "usage":
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._rotate_exhausted_profile())
            except RuntimeError:
                pass

    async def start_background(self) -> None:
        """Start background jobs (periodic Xiaomi token renewal)."""
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._refresh_loop())
        if self._quota_watch_task is None or self._quota_watch_task.done():
            self._quota_watch_task = asyncio.create_task(self._quota_watch_loop())

    async def stop_background(self) -> None:
        watch, self._quota_watch_task = self._quota_watch_task, None
        if watch is not None:
            watch.cancel()
            try:
                await watch
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        task, self._refresh_task = self._refresh_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self._qr_login is not None:
            await self._qr_login.cancel()

    async def _quota_watch_loop(self) -> None:
        while True:
            await asyncio.sleep(max(2.0, float(self.quota_check_interval)))
            try:
                await self._rotate_exhausted_profile()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - watchdog must survive
                logger.debug("Quota watch iteration failed", exc_info=True)

    async def _rotate_exhausted_profile(self) -> None:
        """Switch to the next model profile when the active one hits its total limit."""
        bot = self.miboy
        cfg = self.config
        providers = list(getattr(cfg, "providers", []) or [])
        active_id = getattr(cfg, "active_provider", "") or ""
        if not providers or not active_id:
            return
        if getattr(bot, "quota_override", False):
            return
        try:
            active_idx = next(
                i for i, p in enumerate(providers) if p.get("id") == active_id
            )
        except StopIteration:
            return
        active = providers[active_idx]
        limit = int(active.get("token_limit") or 0)
        if limit <= 0 or self._model_usage_total(active.get("model", "")) < limit:
            # The active profile is usable again (limit raised / cleared).
            if (
                getattr(bot, "paused", False)
                and getattr(bot, "pause_reason", None) == "profile_quota"
            ):
                bot.paused = False
                bot.pause_reason = None
                bot.last_error = None
                emit = getattr(bot, "_emit", None)
                if callable(emit):
                    emit("resume", reason="quota_reset")
                    try:
                        emit("quota", **bot.usage_status())
                    except Exception:
                        pass
            return
        async with self._lock:
            providers = list(getattr(cfg, "providers", []) or [])
            try:
                active_idx = next(
                    i for i, p in enumerate(providers) if p.get("id") == active_id
                )
            except StopIteration:
                return
            active = providers[active_idx]
            if self._model_usage_total(active.get("model", "")) < int(
                active.get("token_limit") or 0
            ):
                return
            candidate = None
            for step in range(1, len(providers)):
                item = providers[(active_idx + step) % len(providers)]
                item_limit = int(item.get("token_limit") or 0)
                if item_limit > 0 and (
                    self._model_usage_total(item.get("model", "")) >= item_limit
                ):
                    continue
                candidate = item
                break
            if candidate is None:
                message = (
                    "所有模型配置的 Token 总量额度都已用完，已停止接管；"
                    "请提高某个配置的限额、新增配置，或在网页手动恢复接管"
                )
                if not (
                    getattr(bot, "paused", False)
                    and getattr(bot, "pause_reason", None) == "profile_quota"
                ):
                    bot.paused = True
                    bot.pause_reason = "profile_quota"
                    bot.last_error = message
                    emit = getattr(bot, "_emit", None)
                    if callable(emit):
                        emit("pause", reason="profile_quota", message=message)
                        try:
                            emit("quota", **bot.usage_status())
                        except Exception:
                            pass
                return
            snapshot = self._snapshot()
            old_provider = cfg.active_provider
            for key in PROFILE_KEYS:
                setattr(cfg, key, copy.deepcopy(candidate.get(key)))
            cfg.active_provider = candidate["id"]
            try:
                await self.miboy.reload_chatbot()
                self.store.save_config(cfg)
            except Exception as exc:  # noqa: BLE001
                self._restore(snapshot)
                cfg.active_provider = old_provider
                logger.warning("Auto model switch failed: %s", exc)
                return
            if hasattr(bot, "quota_override"):
                bot.quota_override = False
            if (
                getattr(bot, "paused", False)
                and getattr(bot, "pause_reason", None) == "profile_quota"
            ):
                bot.paused = False
                bot.pause_reason = None
                emit = getattr(bot, "_emit", None)
                if callable(emit):
                    emit("resume", reason="model_switch")
            bot.last_error = (
                f"当前模型额度已用完，已按顺序自动切换到：{candidate.get('name')}"
            )
            self.events.publish("providers", {})
            self.events.publish(
                "config",
                {
                    "modes": {"model": "swap"},
                    "auto_switched": candidate.get("id"),
                },
            )
            try:
                if hasattr(bot, "usage_status"):
                    self.events.publish("usage", **bot.usage_status())
            except Exception:
                pass

    async def _refresh_loop(self) -> None:
        interval = max(1, int(self.refresh_interval))
        while True:
            await asyncio.sleep(interval)
            token_path = getattr(self.miboy, "mi_token_home", None)
            if not token_path or not Path(token_path).is_file():
                continue
            try:
                await self.refresh_login(manual=False)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - already recorded in token_refresh
                logger.warning(
                    "Automatic Xiaomi token renewal failed: %s",
                    self.token_refresh.get("last_error"),
                )

    # -- Xiaomi account QR login & token renewal ---------------------------
    def _ensure_qr_session(self) -> MiQrLoginSession:
        if self._qr_login is None:
            factory = self.qr_session_factory or default_session_factory
            self._qr_login = MiQrLoginSession(session_factory=factory)
        return self._qr_login

    def _qr_public(self) -> dict:
        if self._qr_login is None:
            return {
                "status": "idle",
                "message": "",
                "error": "",
                "tips": "",
                "started_at": None,
                "expires_at": None,
            }
        state = self._qr_login.public_state()
        state["started_at"] = _iso(state.get("started_at"))
        state["expires_at"] = _iso(state.get("expires_at"))
        return state

    async def start_qr_login(self) -> dict:
        if not getattr(self.miboy, "mi_token_home", None):
            raise ApiError(409, "not_supported", "当前环境无法保存小米登录凭证")
        session = self._ensure_qr_session()
        try:
            await session.start(self._complete_qr_login)
        except MiLoginError as exc:
            state = self._qr_public()
            self.events.publish("qr_login", state)
            raise ApiError(502, "qr_login_failed", self._error_message(exc)) from exc
        state = self._qr_public()
        self.events.publish("qr_login", state)
        return state

    async def qr_login_state(self) -> dict:
        return self._qr_public()

    async def cancel_qr_login(self) -> dict:
        if self._qr_login is not None:
            await self._qr_login.cancel()
            state = self._qr_public()
            self.events.publish("qr_login", state)
        return self._qr_public()

    async def _complete_qr_login(self, payload: dict) -> dict:
        async with self._lock:
            apply = getattr(self.miboy, "apply_qr_login", None)
            if apply is None:
                raise MiLoginError("当前运行环境不支持扫码登录")
            try:
                info = await apply(payload)
            except Exception as exc:
                raise MiLoginError(
                    f"小米登录凭证保存失败：{self._error_message(exc)}"
                ) from exc
            info = info if isinstance(info, dict) else {}
            if getattr(self.miboy, "config", None) is self.config:
                try:
                    self.store.save_config(self.config)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Could not persist device config: %s", exc)
            message = self.redact_text(
                str(info.get("message") or "扫码登录成功，凭证将自动续期")
            )
            self.token_refresh["last_success_at"] = _iso(time.time())
            self.token_refresh["last_error"] = None
            self.events.publish("qr_login", self._qr_public())
            self.events.publish("reconnected", {})
            return {"message": message}

    async def logout_mi_account(self) -> dict:
        async with self._lock:
            if self._qr_login is not None:
                await self._qr_login.cancel()
            logout = getattr(self.miboy, "logout_mi_account", None)
            if logout is not None:
                await logout()
            else:
                token_path = getattr(self.miboy, "mi_token_home", None)
                if token_path is not None and Path(token_path).exists():
                    Path(token_path).unlink(missing_ok=True)
            cfg = self.config
            cfg.account = ""
            cfg.password = ""
            cfg.cookie = ""
            self.token_refresh["last_success_at"] = None
            self.token_refresh["last_error"] = None
            try:
                self.store.save_config(cfg)
            except Exception as exc:
                raise ApiError(
                    500, "save_failed", f"保存失败：{self._error_message(exc)}"
                ) from exc
            self.events.publish("account_logout", {})
            self.events.publish("config", {"modes": {"account": "reconnect"}})
            return {
                "logged_out": True,
                "status": self.status(),
                "config": self.config_public(),
            }

    async def refresh_login(self, manual: bool = True) -> dict:
        async with self._lock:
            token_path = getattr(self.miboy, "mi_token_home", None)
            if not token_path or not Path(token_path).is_file():
                if manual:
                    raise ApiError(
                        409, "not_logged_in", "小米账号尚未登录，请先扫码登录"
                    )
                return {"refreshed": False, "reason": "not_logged_in"}
            self.token_refresh["last_attempt_at"] = _iso(time.time())
            try:
                if hasattr(self.miboy, "refresh_login"):
                    result = await self.miboy.refresh_login()
                else:
                    await self.miboy.reconnect()
                    result = {"refreshed": True}
            except Exception as exc:
                message = self._error_message(exc)
                self.token_refresh["last_error"] = message
                self.events.publish("token_refresh", {"ok": False, "error": message})
                if manual:
                    raise ApiError(
                        400, "refresh_failed", f"自动续期失败：{message}"
                    ) from exc
                return {"refreshed": False, "error": message}
            self.token_refresh["last_success_at"] = _iso(time.time())
            self.token_refresh["last_error"] = None
            self.events.publish("token_refreshed", {})
            merged: dict[str, Any] = {
                "refreshed": True,
                "at": self.token_refresh["last_success_at"],
            }
            if isinstance(result, dict):
                merged.update({k: v for k, v in result.items() if k not in merged})
            return merged

    # -- redaction ---------------------------------------------------------
    def redact_text(self, text: str) -> str:
        try:
            secrets_values = collect_secret_strings(to_plain(self.config))
        except Exception:
            secrets_values = []
        # Also redact web/admin passwords if they somehow end up in text
        return redact_text(str(text), secrets_values)[:4000]

    def _error_message(self, exc: Exception) -> str:
        return self.redact_text(str(exc))[:400]

    # -- snapshots ---------------------------------------------------------
    def config_public(self) -> dict:
        raw = mask_secrets_in_dict(to_plain(self.config))
        web = raw.get("web")
        if not isinstance(web, dict):
            web = {}
            raw["web"] = web
        hash_value = str(self.config.web.get("password_hash") or "")
        web.pop("password_hash", None)
        web["password_configured"] = bool(hash_value)
        web["password_is_temporary"] = bool(
            getattr(self.auth, "password_is_temporary", False)
        )
        web.setdefault("enabled", True)
        web.setdefault("host", "127.0.0.1")
        web.setdefault("port", 9528)
        return raw

    def _masked_provider(self, profile: dict) -> dict:
        item = copy.deepcopy(profile)
        key = item.get("api_key") or ""
        item["api_key"] = (
            ("****" + key[-4:]) if len(key) > 4 else ("****" if key else "")
        )
        item["has_api_key"] = bool(key)
        limit = int(item.get("token_limit") or 0)
        usage = self._model_usage_total(item.get("model", ""))
        item["token_limit"] = limit
        item["usage_total"] = usage
        item["exhausted"] = bool(limit > 0 and usage >= limit)
        return item

    def _model_usage_total(self, model: str) -> int:
        try:
            usage = getattr(self.miboy, "usage", None)
            if usage is None:
                return 0
            return int(usage.summary(model or "", {})["used"]["total"])
        except Exception:
            return 0

    def providers_public(self) -> dict:
        return {
            "active_provider": self.config.active_provider or "",
            "providers": [self._masked_provider(p) for p in self.config.providers],
        }

    def _snapshot(self) -> dict:
        return copy.deepcopy(to_plain(self.config))

    def _restore(self, snapshot: dict) -> None:
        for field in dataclasses.fields(Config):
            if field.name in snapshot:
                setattr(self.config, field.name, snapshot[field.name])

    # -- status ------------------------------------------------------------
    def status(self) -> dict:
        bot = self.miboy
        refresh_quota = getattr(bot, "_refresh_quota_state", None)
        if callable(refresh_quota):
            try:
                refresh_quota()
            except Exception:
                logger.debug("Could not refresh quota state", exc_info=True)
        cfg = self.config
        token_path = getattr(bot, "mi_token_home", None)
        token_exists = bool(token_path and token_path.is_file())
        token_updated = None
        token_encrypted = False
        if token_exists:
            try:
                token_updated = _iso(token_path.stat().st_mtime)
                with open(token_path, "r", encoding="utf-8") as fh:
                    head = fh.read(16)
                token_encrypted = head.startswith("enc:v1:")
            except OSError:
                token_updated = None
        mina = getattr(bot, "mina_service", None)
        account = getattr(mina, "account", None) if mina is not None else None
        logged_in = bool(getattr(account, "token", None))
        reauth_required = bool(getattr(account, "reauth_required", False))
        account_token = getattr(account, "token", None) if account is not None else None
        user_id = ""
        token_device_id = ""
        if isinstance(account_token, dict):
            user_id = str(account_token.get("userId") or "")
            token_device_id = str(account_token.get("deviceId") or "")
        if not user_id:
            user_id = str(cfg.account or "")
        if not token_device_id:
            token_device_id = str(getattr(bot, "device_id", "") or "")
        web_cfg = cfg.web if isinstance(cfg.web, dict) else {}
        auth = self.auth
        return {
            "version": self.version,
            "started_at": _iso(getattr(bot, "started_at", self.created_at)),
            "uptime": int(time.time() - self.created_at),
            "paused": bool(getattr(bot, "paused", False)),
            "in_conversation": bool(getattr(bot, "in_conversation", False)),
            "hardware": cfg.hardware,
            "mi_did": cfg.mi_did,
            "device_id": getattr(bot, "device_id", ""),
            "model": cfg.model,
            "model_name": cfg.model.split(":", 1)[-1],
            "tts": cfg.tts,
            "keyword": list(cfg.keyword),
            "mute_xiaoai": bool(cfg.mute_xiaoai),
            "stream": bool(cfg.stream),
            "active_provider": cfg.active_provider or "",
            "providers_count": len(cfg.providers),
            "token": {
                "configured": token_exists,
                "updated_at": token_updated,
                "encrypted": token_encrypted,
                "reauth_required": reauth_required,
            },
            "auth": {
                "logged_in": logged_in,
                "reauth_required": reauth_required,
                "can_auto_renew": bool(getattr(account, "pass_token", None)),
                "last_refresh_at": self.token_refresh.get("last_success_at"),
                "last_refresh_error": self.token_refresh.get("last_error"),
                "refresh_interval_hours": round(self.refresh_interval / 3600, 1),
                "account": user_id,
                "device_id": token_device_id,
            },
            "logged_in": logged_in,
            "last_poll_at": _iso(getattr(bot, "last_poll_at", None)),
            "last_error": self.redact_text(getattr(bot, "last_error", None) or "")
            or None,
            "last_qa": getattr(bot, "last_qa", None),
            "qa_count": len(getattr(bot, "recent_qa", []) or []),
            "web": {
                "enabled": bool(web_cfg.get("enabled", True)),
                "host": web_cfg.get("host", "127.0.0.1"),
                "port": web_cfg.get("port", 9528),
                "auth_configured": (
                    bool(auth.configured)
                    if auth
                    else bool(web_cfg.get("password_hash"))
                ),
                "password_is_temporary": bool(
                    getattr(auth, "password_is_temporary", False)
                ),
            },
            "supported_tts": sorted(ALLOWED_TTS),
            "hardware_options": sorted(HARDWARE_COMMAND_DICT.keys()),
            "usage": (
                self.miboy.usage_status()
                if hasattr(self.miboy, "usage_status")
                else None
            ),
            "paused_reason": getattr(self.miboy, "pause_reason", None),
        }

    def recent_qa(self) -> list[dict]:
        return list(getattr(self.miboy, "recent_qa", []) or [])

    def logs_snapshot(self) -> list[dict]:
        return list(self.logs)

    # -- pause / resume / clear -------------------------------------------
    async def pause(self) -> dict:
        if hasattr(self.miboy, "pause"):
            self.miboy.pause()
        else:  # pragma: no cover - fake bots in tests
            self.miboy.paused = True
        self.events.publish("pause", {})
        return self.status()

    async def resume(self) -> dict:
        if hasattr(self.miboy, "resume"):
            self.miboy.resume()
        else:  # pragma: no cover
            self.miboy.paused = False
        self.events.publish("resume", {})
        return self.status()

    async def clear_session(self) -> dict:
        async with self._lock:
            if hasattr(self.miboy, "clear_history"):
                self.miboy.clear_history()
            recent = getattr(self.miboy, "recent_qa", None)
            if recent is not None:
                recent.clear()
            self.miboy.last_qa = None
        self.events.publish("session_cleared", {})
        return {"cleared": True}

    # -- patch / apply -----------------------------------------------------
    async def apply_patch(self, patch: Any) -> dict:
        if not isinstance(patch, dict):
            raise ApiError(400, "invalid_patch", "请求体必须是 JSON 对象")
        if not patch:
            return {
                "applied": [],
                "modes": {},
                "restart_required": [],
                "config": self.config_public(),
            }
        unknown = [key for key in patch if key not in EDITABLE_KEYS and key != "web"]
        if unknown:
            raise ApiError(
                400, "invalid_field", f"不支持的配置项：{', '.join(sorted(unknown))}"
            )
        patch = self._strip_masked_placeholders(patch, to_plain(self.config))
        if not patch:
            return {
                "applied": [],
                "modes": {},
                "restart_required": [],
                "config": self.config_public(),
            }
        async with self._lock:
            return await self._apply_patch_locked(patch)

    def _strip_masked_placeholders(
        self, patch: dict, current: Any, root: bool = True
    ) -> dict:
        """Treat echoed masked values ("****abcd") as "keep existing secret"."""
        result: dict[str, Any] = {}
        for key, value in patch.items():
            current_value = current.get(key) if isinstance(current, dict) else None
            if isinstance(value, dict) and isinstance(current_value, dict):
                cleaned = self._strip_masked_placeholders(
                    value, current_value, root=False
                )
                if value and not cleaned:
                    result[key] = copy.deepcopy(current_value)
                else:
                    result[key] = cleaned
            elif (
                isinstance(value, str)
                and isinstance(current_value, str)
                and current_value
                and is_sensitive_key(str(key))
                and value == mask_secret(current_value)
            ):
                if root:
                    # Top-level field: omit it entirely so the current value is kept.
                    continue
                # Nested dicts (tts_options / gpt_options) are replaced as a whole,
                # so keep the real stored value for this key.
                result[key] = copy.deepcopy(current_value)
            else:
                result[key] = value
        return result

    async def _apply_patch_locked(self, patch: dict) -> dict:
        cfg = self.config
        values = self._validate_patch(patch)
        modes: dict[str, str] = {}
        restart_required: list[str] = []

        # Surface 2: web host/port changes need a restart.
        web_changes: dict[str, Any] = {}
        if "web" in values:
            for key, val in values["web"].items():
                current = cfg.web.get(key)
                if current != val:
                    web_changes[key] = val
                    restart_required.append(f"web.{key}")

        # Cross-field keyword conflict check.
        proposed_keywords = values.get("keyword", list(cfg.keyword))
        proposed_change = values.get(
            "change_prompt_keyword", list(cfg.change_prompt_keyword)
        )
        proposed_start = values.get("start_conversation", cfg.start_conversation)
        proposed_end = values.get("end_conversation", cfg.end_conversation)
        all_phrases = (
            proposed_keywords + proposed_change + [proposed_start, proposed_end]
        )
        duplicates = sorted({p for p in all_phrases if all_phrases.count(p) > 1})
        if duplicates:
            raise ApiError(
                400, "keyword_conflict", f"唤醒词/口令存在重复：{', '.join(duplicates)}"
            )
        if proposed_start == proposed_end:
            raise ApiError(400, "keyword_conflict", "开始与结束对话口令不能相同")

        snapshot = self._snapshot()
        model_changed = False
        tts_changed = False
        reconnect_changed = False
        old_tts = (cfg.tts, copy.deepcopy(cfg.tts_options))

        try:
            for key, value in values.items():
                if key == "web":
                    continue
                setattr(cfg, key, value)
                if key in HOT_KEYS:
                    modes[key] = "hot"
                elif key in MODEL_KEYS:
                    modes[key] = "swap"
                    model_changed = True
                elif key in TTS_KEYS:
                    modes[key] = "swap"
                    tts_changed = True
                elif key in RECONNECT_KEYS:
                    modes[key] = "reconnect"
                    reconnect_changed = True
                elif key in TOKEN_KEYS:
                    modes[key] = "hot"

            # Direct model edits detach from the active named profile.
            if model_changed:
                cfg.active_provider = ""

            if web_changes:
                web = dict(cfg.web or {})
                web.update(web_changes)
                cfg.web = web
                for key in web_changes:
                    modes[f"web.{key}"] = "restart"

            # Apply model swap before other heavy work.
            if model_changed:
                try:
                    await self.miboy.reload_chatbot()
                except Exception as exc:
                    logger.warning("Model switch failed: %s", exc)
                    raise ApiError(
                        400,
                        "model_switch_failed",
                        f"模型切换失败：{self._error_message(exc)}",
                    ) from exc

            if tts_changed:
                try:
                    previous = (
                        old_tts if "tts" in values or "tts_options" in values else None
                    )
                    await self.miboy.reload_tts(previous)
                except Exception as exc:
                    logger.warning("TTS switch failed: %s", exc)
                    raise ApiError(
                        400,
                        "tts_switch_failed",
                        f"TTS 切换失败：{self._error_message(exc)}",
                    ) from exc

            if reconnect_changed:
                try:
                    await self.miboy.reconnect()
                except Exception as exc:
                    logger.warning("Reconnect failed: %s", exc)
                    raise ApiError(
                        400, "reconnect_failed", f"重连失败：{self._error_message(exc)}"
                    ) from exc

            try:
                self.store.save_config(cfg)
            except Exception as exc:
                logger.exception("Failed to save configuration")
                raise ApiError(
                    500, "save_failed", f"配置保存失败：{self._error_message(exc)}"
                ) from exc
        except Exception:
            # Roll back in-memory config and best-effort runtime objects.
            self._restore(snapshot)
            if model_changed:
                try:
                    await self.miboy.reload_chatbot()
                except Exception:
                    logger.exception(
                        "Rollback chatbot after failed config change failed"
                    )
            if tts_changed:
                try:
                    await self.miboy.reload_tts(
                        (cfg.tts, copy.deepcopy(cfg.tts_options))
                    )
                except Exception:
                    logger.exception("Rollback TTS after failed config change failed")
            raise

        refresh_quota = getattr(self.miboy, "_refresh_quota_state", None)
        if callable(refresh_quota):
            try:
                self.miboy.quota_override = False
                refresh_quota()
            except Exception:
                logger.debug("Could not refresh quota state after config save")
        self.events.publish(
            "config", {"modes": modes, "restart_required": restart_required}
        )
        return {
            "applied": list(modes.keys()),
            "modes": modes,
            "restart_required": restart_required,
            "config": self.config_public(),
        }

    def _validate_patch(self, patch: dict) -> dict:
        out: dict[str, Any] = {}
        for key, value in patch.items():
            if key == "prompt":
                out[key] = _ensure_str(value, "prompt", max_len=4000, allow_empty=True)
            elif key == "change_prompt_keyword":
                if isinstance(value, list) and not value:
                    out[key] = []
                else:
                    out[key] = _ensure_keywords(value, key)
            elif key == "keyword":
                out[key] = _ensure_keywords(value, key)
            elif key in ("start_conversation", "end_conversation"):
                out[key] = _ensure_str(value, key, max_len=32).strip()
            elif key in ("mute_xiaoai", "stream"):
                out[key] = _ensure_bool(value, key)
            elif key == "verbose":
                if (
                    isinstance(value, bool)
                    or not isinstance(value, int)
                    or not (0 <= value <= 3)
                ):
                    raise ApiError(400, "invalid_field", "verbose 必须是 0-3 的整数")
                out[key] = value
            elif key == "gpt_options":
                out[key] = _ensure_options(value, "gpt_options")
            elif key == "thinking":
                out[key] = validate_thinking(value)
            elif key in TOKEN_KEYS:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ApiError(400, "invalid_field", f"{key} 必须是非负整数")
                if isinstance(value, float) and not value.is_integer():
                    raise ApiError(400, "invalid_field", f"{key} 必须是非负整数")
                number = int(value)
                if number < 0 or number > 10**12:
                    raise ApiError(
                        400,
                        "invalid_field",
                        f"{key} 超出范围（0 表示不限，最大 10^12）",
                    )
                out[key] = number
            elif key == "model":
                out[key] = validate_model(value)
            elif key == "api_key":
                out[key] = _ensure_str(
                    value, "api_key", max_len=1000, allow_empty=True
                ).strip()
            elif key == "api_base":
                out[key] = validate_api_base(value)
            elif key == "api_format":
                if value is None or value == "":
                    out[key] = None
                else:
                    text = _ensure_str(value, "api_format", max_len=32).strip()
                    if not re.match(r"^[A-Za-z0-9_\-]+$", text):
                        raise ApiError(400, "invalid_field", "api_format 格式无效")
                    out[key] = text
            elif key == "proxy":
                out[key] = validate_proxy_value(value)
            elif key in ("volc_access_key", "volc_secret_key"):
                out[key] = _ensure_str(
                    value, key, max_len=500, allow_empty=True
                ).strip()
            elif key == "tts":
                out[key] = validate_tts(value)
            elif key == "tts_options":
                out[key] = _ensure_options(value, "tts_options")
            elif key == "hardware":
                out[key] = _ensure_str(value, key, max_len=128).strip()
            elif key in ("mi_did", "account"):
                out[key] = _ensure_str(
                    value, key, max_len=128, allow_empty=True
                ).strip()
            elif key in ("password", "cookie"):
                out[key] = _ensure_str(
                    value, key, max_len=4096, allow_empty=True
                ).strip()
            elif key == "web":
                if not isinstance(value, dict) or not value:
                    raise ApiError(400, "invalid_field", "web 必须是非空对象")
                web_out = {}
                for sub_key, sub_val in value.items():
                    if sub_key not in WEB_KEYS:
                        raise ApiError(
                            400, "invalid_field", f"不支持的 web 配置项：{sub_key}"
                        )
                    web_out[sub_key] = validate_web_key(sub_key, sub_val)
                out[key] = web_out
            else:  # pragma: no cover - guarded earlier
                raise ApiError(400, "invalid_field", f"不支持的配置项：{key}")
        return out

    # -- reload / restore / import ----------------------------------------
    async def reload_from_disk(self) -> dict:
        try:
            raw = self.store.load_raw()
        except (ConfigError, ValueError) as exc:
            raise ApiError(400, "config_invalid", self._error_message(exc)) from exc
        patch: dict[str, Any] = {}
        current = to_plain(self.config)
        for key in EDITABLE_KEYS:
            if key not in raw or raw[key] is None:
                continue
            value = raw[key]
            if key in ("keyword", "change_prompt_keyword"):
                if not isinstance(value, list):
                    value = [value]
                value = [item for item in value if item]
            if value != current.get(key):
                patch[key] = value
        providers = raw.get("providers")
        async with self._lock:
            result = await self._apply_patch_locked(patch) if patch else {"modes": {}}
            if isinstance(providers, list):
                self.config.providers = providers
                self.store.save_config(self.config)
        self.events.publish("reload", {})
        return result

    async def restore_backup(self) -> dict:
        async with self._lock:
            try:
                restored = self.store.restore_backup()
            except ConfigError as exc:
                raise ApiError(400, "restore_failed", self._error_message(exc)) from exc
            if not restored:
                raise ApiError(404, "no_backup", "没有可恢复的备份")
            try:
                new_config = self.store.build_config(None)
            except ConfigError as exc:
                raise ApiError(400, "restore_failed", str(exc)) from exc
            snapshot = self._snapshot()
            for field in dataclasses.fields(Config):
                setattr(
                    self.config,
                    field.name,
                    copy.deepcopy(getattr(new_config, field.name)),
                )
            try:
                await self.miboy.reload_chatbot()
                await self.miboy.reload_tts()
                self.store.save_config(self.config)
            except Exception as exc:
                self._restore(snapshot)
                raise ApiError(
                    400,
                    "restore_failed",
                    f"恢复后应用配置失败：{self._error_message(exc)}",
                ) from exc
        self.events.publish(
            "config", {"modes": {"backup": "restart"}, "restart_required": []}
        )
        return {"restored": True, "config": self.config_public()}

    def export_sanitized(self) -> dict:
        return self.store.export_sanitized(self.config)

    async def import_config(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ApiError(400, "invalid_patch", "导入内容必须是 JSON 对象")
        allowed = EDITABLE_KEYS | {"web"}
        patch = {key: value for key, value in payload.items() if key in allowed}
        for web_key in list(
            patch.get("web", {}) if isinstance(patch.get("web"), dict) else []
        ):
            if web_key == "password_hash":
                patch["web"].pop(web_key, None)
        result = await self.apply_patch(patch)
        providers = payload.get("providers")
        if isinstance(providers, list):
            validated = []
            for raw in providers:
                if not isinstance(raw, dict):
                    continue
                profile = self._normalize_profile(
                    raw, existing=None, allow_missing_secret=True
                )
                validated.append(profile)
            async with self._lock:
                self.config.providers = validated
                self.store.save_config(self.config)
            result["config"] = self.config_public()
        return result

    # -- manual actions ----------------------------------------------------
    async def ask(self, query: Any, speak: bool = False) -> dict:
        text = _ensure_str(query, "query", max_len=2000).strip()
        started = time.perf_counter()
        try:
            answer = await asyncio.wait_for(self.miboy.manual_ask(text), timeout=90)
        except asyncio.TimeoutError as exc:
            raise ApiError(504, "timeout", "模型请求超时") from exc
        except Exception as exc:
            raise ApiError(
                502, "ask_failed", f"模型请求失败：{self._error_message(exc)}"
            ) from exc
        elapsed = round(time.perf_counter() - started, 2)
        if speak and answer:
            await self._speak(answer)
        return {"answer": answer, "elapsed": elapsed, "spoke": bool(speak and answer)}

    async def say(self, text: Any) -> dict:
        content = _ensure_str(text, "text", max_len=500).strip()
        await self._speak(content)
        return {"spoken": True}

    async def _speak(self, text: str) -> None:
        if getattr(self.miboy, "mina_service", None) is None:
            raise ApiError(
                409, "device_not_ready", "小米设备尚未初始化完成，暂时无法播报"
            )
        try:
            await asyncio.wait_for(self.miboy.speak_text(text), timeout=120)
        except asyncio.TimeoutError as exc:
            raise ApiError(504, "timeout", "TTS 播报超时") from exc
        except Exception as exc:
            raise ApiError(
                502, "tts_failed", f"播报失败：{self._error_message(exc)}"
            ) from exc

    # -- provider profiles -------------------------------------------------
    def _normalize_profile(
        self,
        data: Any,
        existing: Optional[dict],
        allow_missing_secret: bool = False,
        partial: bool = False,
    ) -> dict:
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_field", "模型配置必须是对象")
        allowed = {
            "id",
            "name",
            "model",
            "api_key",
            "api_base",
            "api_format",
            "gpt_options",
            "thinking",
            "proxy",
            "token_limit",
        }
        unknown = set(data) - allowed
        if unknown:
            raise ApiError(
                400, "invalid_field", f"不支持的字段：{', '.join(sorted(unknown))}"
            )
        base = dict(existing or {})
        result = {
            "id": base.get("id") or secrets.token_hex(6),
            "name": base.get("name", ""),
            "model": base.get("model", ""),
            "api_key": base.get("api_key", ""),
            "api_base": base.get("api_base"),
            "api_format": base.get("api_format"),
            "gpt_options": copy.deepcopy(base.get("gpt_options") or {}),
            "thinking": normalize_thinking(base.get("thinking") or ""),
            "proxy": base.get("proxy"),
            "token_limit": int(base.get("token_limit") or 0),
        }
        if "token_limit" in data:
            raw_limit = data["token_limit"]
            if raw_limit in (None, ""):
                raw_limit = 0
            if isinstance(raw_limit, bool) or not isinstance(raw_limit, (int, float)):
                raise ApiError(400, "invalid_field", "token_limit 必须是非负整数")
            if isinstance(raw_limit, float) and not raw_limit.is_integer():
                raise ApiError(400, "invalid_field", "token_limit 必须是非负整数")
            limit_value = int(raw_limit)
            if limit_value < 0 or limit_value > 10**12:
                raise ApiError(
                    400, "invalid_field", "token_limit 超出范围（0 表示不限）"
                )
            result["token_limit"] = limit_value
        if "name" in data:
            result["name"] = _ensure_str(data["name"], "name", max_len=40).strip()
        elif not partial:
            raise ApiError(400, "invalid_field", "name 不能为空")
        if not result["name"]:
            raise ApiError(400, "invalid_field", "name 不能为空")
        if "model" in data:
            result["model"] = validate_model(data["model"])
        elif not partial:
            raise ApiError(400, "invalid_field", "model 不能为空")
        if "api_key" in data:
            if data["api_key"] is None:
                result["api_key"] = ""
            else:
                result["api_key"] = _ensure_str(
                    data["api_key"], "api_key", max_len=1000, allow_empty=True
                ).strip()
        elif not partial and not allow_missing_secret:
            result["api_key"] = ""
        if "api_base" in data:
            result["api_base"] = validate_api_base(data["api_base"])
        if "api_format" in data:
            if data["api_format"] in (None, ""):
                result["api_format"] = None
            else:
                text = _ensure_str(data["api_format"], "api_format", max_len=32).strip()
                if not re.match(r"^[A-Za-z0-9_\-]+$", text):
                    raise ApiError(400, "invalid_field", "api_format 格式无效")
                result["api_format"] = text
        if "gpt_options" in data:
            result["gpt_options"] = _ensure_options(data["gpt_options"], "gpt_options")
        if "thinking" in data:
            result["thinking"] = validate_thinking(data["thinking"])
        if "proxy" in data:
            result["proxy"] = validate_proxy_value(data["proxy"])
        if not result.get("api_key"):
            shared_key = self._shared_api_key_for(
                result.get("model", ""), result.get("api_base"), result.get("id")
            )
            if shared_key:
                result["api_key"] = shared_key
        return result

    def _shared_api_key_for(
        self, model: str, api_base: Any, exclude_id: str = ""
    ) -> str:
        """Find an existing API key from another profile on the same platform."""
        provider = str(model or "").split(":", 1)[0].strip().lower()
        if not provider:
            return ""
        base = str(api_base or "").strip().rstrip("/").lower()
        active_id = getattr(self.config, "active_provider", "") or ""
        matches = []
        for profile in getattr(self.config, "providers", []) or []:
            if profile.get("id") == exclude_id:
                continue
            key = str(profile.get("api_key") or "").strip()
            if not key:
                continue
            other_provider = (
                str(profile.get("model") or "").split(":", 1)[0].strip().lower()
            )
            if other_provider != provider:
                continue
            other_base = str(profile.get("api_base") or "").strip().rstrip("/").lower()
            if other_base != base:
                continue
            matches.append(profile)
        for profile in matches:
            if profile.get("id") == active_id:
                return str(profile.get("api_key") or "").strip()
        return str(matches[0].get("api_key") or "").strip() if matches else ""

    def _find_profile(self, profile_id: str) -> dict:
        for profile in self.config.providers:
            if profile.get("id") == profile_id:
                return profile
        raise ApiError(404, "not_found", "模型配置不存在")

    async def create_profile(self, data: Any) -> dict:
        profile = self._normalize_profile(data, existing=None)
        if any(p.get("name") == profile["name"] for p in self.config.providers):
            raise ApiError(409, "duplicate_name", "模型配置名称已存在")
        async with self._lock:
            self.config.providers.append(profile)
            self.store.save_config(self.config)
        self.events.publish("providers", {})
        return self._masked_provider(profile)

    async def update_profile(self, profile_id: str, data: Any) -> dict:
        async with self._lock:
            existing = self._find_profile(profile_id)
            updated = self._normalize_profile(data, existing=existing, partial=True)
            if any(
                p.get("name") == updated["name"] and p.get("id") != profile_id
                for p in self.config.providers
            ):
                raise ApiError(409, "duplicate_name", "模型配置名称已存在")
            is_active = self.config.active_provider == profile_id
            snapshot = self._snapshot()
            idx = self.config.providers.index(existing)
            self.config.providers[idx] = updated
            if is_active:
                for key in PROFILE_KEYS:
                    setattr(self.config, key, copy.deepcopy(updated.get(key)))
                try:
                    await self.miboy.reload_chatbot()
                except Exception as exc:
                    self._restore(snapshot)
                    raise ApiError(
                        400,
                        "model_switch_failed",
                        f"模型切换失败：{self._error_message(exc)}",
                    ) from exc
            try:
                self.store.save_config(self.config)
            except Exception as exc:
                self._restore(snapshot)
                raise ApiError(
                    500, "save_failed", f"保存失败：{self._error_message(exc)}"
                ) from exc
        self.events.publish("providers", {})
        return self._masked_provider(updated)

    async def reorder_profiles(self, data: Any) -> dict:
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_field", "请求体必须是对象")
        ids = data.get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise ApiError(400, "invalid_field", "ids 必须是配置 ID 列表")
        async with self._lock:
            current = [p.get("id") for p in self.config.providers]
            if len(ids) != len(current) or set(ids) != set(current):
                raise ApiError(400, "invalid_field", "排序列表与现有配置不匹配")
            by_id = {p.get("id"): p for p in self.config.providers}
            self.config.providers = [by_id[i] for i in ids]
            self.store.save_config(self.config)
        self.events.publish("providers", {})
        return self.providers_public()

    async def delete_profile(self, profile_id: str) -> dict:
        async with self._lock:
            existing = self._find_profile(profile_id)
            if self.config.active_provider == profile_id:
                raise ApiError(
                    409, "profile_active", "不能删除当前正在使用的模型配置，请先切换"
                )
            self.config.providers.remove(existing)
            self.store.save_config(self.config)
        self.events.publish("providers", {})
        return {"deleted": True, "id": profile_id}

    async def activate_profile(self, profile_id: str) -> dict:
        async with self._lock:
            profile = self._find_profile(profile_id)
            snapshot = self._snapshot()
            old_provider = self.config.active_provider
            for key in PROFILE_KEYS:
                setattr(self.config, key, copy.deepcopy(profile.get(key)))
            self.config.active_provider = profile_id
            try:
                await self.miboy.reload_chatbot()
                self.store.save_config(self.config)
            except Exception as exc:
                self._restore(snapshot)
                self.config.active_provider = old_provider
                raise ApiError(
                    400,
                    "model_switch_failed",
                    f"模型切换失败：{self._error_message(exc)}",
                ) from exc
            if hasattr(self.miboy, "quota_override"):
                self.miboy.quota_override = False
            if (
                getattr(self.miboy, "paused", False)
                and getattr(self.miboy, "pause_reason", None) == "profile_quota"
            ):
                self.miboy.paused = False
                self.miboy.pause_reason = None
                if hasattr(self.miboy, "_emit"):
                    self.miboy._emit("resume", reason="model_switch")
        self.events.publish("config", {"modes": {"model": "swap"}})
        return {"active_provider": profile_id, "config": self.config_public()}

    async def pin_profile(self, profile_id: str) -> dict:
        """Move a profile to the top of the list and make it the active one."""
        async with self._lock:
            profile = self._find_profile(profile_id)
            snapshot = self._snapshot()
            old_provider = self.config.active_provider
            others = [p for p in self.config.providers if p.get("id") != profile_id]
            self.config.providers = [profile] + others
            for key in PROFILE_KEYS:
                setattr(self.config, key, copy.deepcopy(profile.get(key)))
            self.config.active_provider = profile_id
            try:
                await self.miboy.reload_chatbot()
                self.store.save_config(self.config)
            except Exception as exc:
                self._restore(snapshot)
                self.config.active_provider = old_provider
                raise ApiError(
                    400,
                    "model_switch_failed",
                    f"模型切换失败：{self._error_message(exc)}",
                ) from exc
            if hasattr(self.miboy, "quota_override"):
                self.miboy.quota_override = False
            if (
                getattr(self.miboy, "paused", False)
                and getattr(self.miboy, "pause_reason", None) == "profile_quota"
            ):
                self.miboy.paused = False
                self.miboy.pause_reason = None
                if hasattr(self.miboy, "_emit"):
                    self.miboy._emit("resume", reason="model_switch")
        self.events.publish("providers", {})
        self.events.publish("config", {"modes": {"model": "swap"}})
        result = self.providers_public()
        result["config"] = self.config_public()
        return result

    async def test_profile(self, data: Any) -> dict:
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_field", "请求体必须是对象")
        base: Optional[dict] = None
        profile_id = data.get("id")
        if profile_id:
            try:
                base = self._find_profile(str(profile_id))
            except ApiError:
                base = None
        draft = {
            key: data[key]
            for key in (
                "model",
                "api_base",
                "api_format",
                "gpt_options",
                "thinking",
                "proxy",
            )
            if key in data
        }
        if "api_key" in data and data["api_key"] not in (None, ""):
            draft["api_key"] = data["api_key"]
        elif base and base.get("api_key"):
            draft["api_key"] = base["api_key"]
        # Fall back to current active model pieces when not provided.
        draft.setdefault("model", base.get("model") if base else self.config.model)
        draft.setdefault(
            "api_base", base.get("api_base") if base else self.config.api_base
        )
        draft.setdefault(
            "api_format", base.get("api_format") if base else self.config.api_format
        )
        draft.setdefault(
            "gpt_options", base.get("gpt_options") if base else self.config.gpt_options
        )
        draft.setdefault(
            "thinking", base.get("thinking", "") if base else self.config.thinking
        )
        draft["thinking"] = validate_thinking(draft.get("thinking"))
        draft.setdefault("proxy", base.get("proxy") if base else self.config.proxy)
        draft.setdefault(
            "api_key", base.get("api_key", "") if base else self.config.api_key
        )
        draft["model"] = validate_model(draft["model"])
        draft["api_base"] = validate_api_base(draft.get("api_base"))
        draft["proxy"] = validate_proxy_value(draft.get("proxy"))
        options = dict(_ensure_options(draft.get("gpt_options") or {}, "gpt_options"))
        thinking_on = draft["thinking"] == "on"
        if not thinking_on:
            options.setdefault("max_tokens", 8)

        test_config = copy.copy(self.config)
        for key in (
            "model",
            "api_key",
            "api_base",
            "api_format",
            "proxy",
            "gpt_options",
            "thinking",
        ):
            setattr(test_config, key, draft.get(key))
        started = time.perf_counter()
        try:
            bot = Chatbot(test_config)
        except Exception as exc:
            raise ApiError(
                400, "connection_failed", f"初始化失败：{self._error_message(exc)}"
            ) from exc
        try:
            reply = await asyncio.wait_for(
                bot.ask("ping", **options), timeout=60 if thinking_on else 30
            )
        except asyncio.TimeoutError as exc:
            raise ApiError(504, "timeout", "连接超时") from exc
        except Exception as exc:
            raise ApiError(
                400, "connection_failed", f"连接失败：{self._error_message(exc)}"
            ) from exc
        finally:
            try:
                await bot.close()
            except Exception:
                pass
        return {
            "ok": True,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "reply": self.redact_text(str(reply))[:200],
        }

    async def list_devices(self) -> list[dict]:
        mina = getattr(self.miboy, "mina_service", None)
        if mina is None:
            raise ApiError(
                409, "device_not_ready", "小米账号尚未登录，无法获取设备列表"
            )
        try:
            devices = await asyncio.wait_for(mina.device_list(), timeout=20)
        except Exception as exc:
            raise ApiError(
                502,
                "device_list_failed",
                f"获取设备列表失败：{self._error_message(exc)}",
            ) from exc
        result = []
        for item in devices or []:
            if not isinstance(item, dict):
                continue
            result.append(
                {
                    "name": item.get("name", ""),
                    "model": item.get("model", ""),
                    "hardware": item.get("hardware", ""),
                    "device_id": item.get("deviceID", ""),
                    "mi_did": item.get("miotDID", ""),
                }
            )
        return result
