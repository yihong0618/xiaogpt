#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import copy
import functools
import json
import logging
import os
import re
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional

import miservice
from aiohttp import ClientSession, ClientTimeout
from miservice import MiIOService, MiNAService, miio_command
from miservice.miaccount import ACCOUNT_BASE, UA_OTP
from rich import print
from rich.logging import RichHandler
from yarl import URL

from xiaogpt.bot import Chatbot
from xiaogpt.usage import UsageStore, limits_from_config
from xiaogpt.config import (
    COOKIE_TEMPLATE,
    LATEST_ASK_API,
    MI_ASK_SIMULATE_DATA,
    WAKEUP_KEYWORD,
    Config,
)
from xiaogpt.config_store import mask_secrets_in_dict, to_plain
from xiaogpt.security import EncryptedMiTokenStore, SecretCipher
from xiaogpt.tts import TTS, MiTTS, TetosFileTTS
from xiaogpt.tts.live import TetosLiveTTS
from xiaogpt.utils import detect_language, parse_cookie_string

EOF = object()
PASS_TOKEN_KEYS = ("deviceId", "userId", "passToken")


class MiAccount(miservice.MiAccount):
    """Log in again with the last passToken before falling back to the password.

    MiService drops the whole token when a request is rejected, so its relogin
    would start from a new deviceId and may ask for a verification code again.
    """

    pass_token: dict | None = None
    reauth_required: bool = False

    def request(self, url, method="GET", **kwargs):
        request = super().request(url, method, **kwargs)
        if (
            method == "GET"
            and (kwargs.get("headers") or {}).get("User-Agent") == UA_OTP
        ):
            return self._follow_phone_confirmation(request, kwargs)
        return request

    @asynccontextmanager
    async def _follow_phone_confirmation(self, request, kwargs):
        # Backport Yonsm/MiService#64 until a release includes the OTP redirect.
        async with request as response:
            yield response
            page = response.url
            if (
                str(page.origin()) != ACCOUNT_BASE
                or page.path != "/fe/service/verifyPhone"
                or not (confirm_url := page.query.get("confirmUrl"))
            ):
                return

        target = page.join(URL(confirm_url))
        if str(target.origin()) != ACCOUNT_BASE:
            raise ValueError("Unexpected Xiaomi phone confirmation URL")
        async with super().request(str(target), **kwargs) as confirmation:
            confirmation.raise_for_status()
            await confirmation.read()

    async def mi_request(self, sid, url, data, headers, relogin=True):
        await self._load_token()
        return await super().mi_request(sid, url, data, headers, relogin)

    async def login(self, sid):
        await self._load_token()
        if not self.token and self.pass_token:
            self.token = dict(self.pass_token)
        if self.token and self.token.get("passToken"):
            return await self._login_with_pass_token(sid)
        return await super().login(sid)

    async def _login_with_pass_token(self, sid: str) -> bool:
        """Renew a service token with passToken only (no password/captcha).

        Falling back to the password here would usually be blocked by captcha or
        two-step verification anyway, so a dead passToken asks for a fresh QR
        login instead of risking repeated failed password attempts.
        """
        token = dict(self.token or {})
        try:
            resp = await self._serviceLogin(f"serviceLogin?sid={sid}&_json=true")
            if resp.get("code") != 0:
                self.reauth_required = True
                self._login_error = (
                    "小米登录凭证已失效，请在「系统与安全」重新扫码登录"
                    f"（code {resp.get('code')}）"
                )
                self.token = None
                return False
            missing = [
                key
                for key in ("userId", "passToken", "location", "nonce", "ssecurity")
                if key not in resp
            ]
            if missing:
                raise ValueError(f"login response missing keys: {', '.join(missing)}")
            token["userId"] = resp["userId"]
            token["passToken"] = resp["passToken"]
            token[sid] = (
                resp["ssecurity"],
                await self._securityTokenService(
                    resp["location"], resp["nonce"], resp["ssecurity"]
                ),
            )
            self.token = token
            self._login_error = None
            self.reauth_required = False
            if all(key in token for key in PASS_TOKEN_KEYS):
                self.pass_token = {key: token[key] for key in PASS_TOKEN_KEYS}
            if self.token_store:
                await self.token_store.save_token(token)
            return True
        except Exception as exc:  # noqa: BLE001 - surface a friendly error instead
            self.reauth_required = True
            self._login_error = (
                "小米登录自动续期失败，请在「系统与安全」重新扫码登录"
                f"（{type(exc).__name__}）"
            )
            self.token = None
            return False

    async def _load_token(self):
        if self.token is None and self.token_store:
            self.token = await self.token_store.load_token()
        if self.token and all(k in self.token for k in PASS_TOKEN_KEYS):
            self.pass_token = {k: self.token[k] for k in PASS_TOKEN_KEYS}


class MiGPT:
    def __init__(self, config: Config, cipher: Optional[SecretCipher] = None):
        self.config = config

        self.mi_token_home = Path(
            os.getenv("XIAOGPT_MI_TOKEN_PATH", Path.home() / ".mi.token")
        )
        if cipher is None:
            cipher = SecretCipher()
        self.cipher = cipher
        self.last_timestamp = int(time.time() * 1000)  # timestamp last call mi speaker
        self.cookie_jar = None
        self.device_id = ""
        self.mina_service = None
        self.miio_service = None
        self.in_conversation = False
        self.paused = False
        self.pause_reason: Optional[str] = None
        self.quota_override = False
        usage_path = os.getenv("XIAOGPT_USAGE_PATH")
        if not usage_path:
            config_home = os.getenv("XDG_CONFIG_HOME") or str(Path.home() / ".config")
            usage_path = str(Path(config_home) / "xiaogpt" / "usage.json")
        self.usage = UsageStore(usage_path)
        self.started_at = time.time()
        self.last_poll_at: Optional[float] = None
        self.last_error: Optional[str] = None
        self.token_refreshed_at: Optional[float] = None
        self._auth_lock = asyncio.Lock()
        self.last_qa: Optional[dict] = None
        self.recent_qa: deque[dict] = deque(maxlen=50)
        self._listeners: list[Callable[[str, dict], None]] = []
        self.polling_event = asyncio.Event()
        self.last_record = asyncio.Queue(1)
        # setup logger
        self.log = logging.getLogger("xiaogpt")
        self.log.setLevel(logging.DEBUG if config.verbose else logging.INFO)
        self.log.addHandler(RichHandler())
        self.log.debug(mask_secrets_in_dict(to_plain(config)))
        self.mi_session = ClientSession()

    # -- runtime control hooks used by the Web management center -----------
    def add_listener(self, callback: Callable[[str, dict], None]) -> None:
        self._listeners.append(callback)

    def _emit(self, event: str, **data: Any) -> None:
        for callback in list(self._listeners):
            try:
                callback(event, data)
            except Exception:  # pragma: no cover - listener must never break runtime
                self.log.exception("Runtime event listener failed")

    def pause(self) -> None:
        if not self.paused:
            self.paused = True
            self.pause_reason = "manual"
            self._emit("pause", reason="manual")

    def resume(self) -> None:
        was_paused = self.paused
        override = self.pause_reason in ("quota", "profile_quota")
        if override:
            self.quota_override = True
        if was_paused:
            self.paused = False
            self.pause_reason = None
            self._emit("resume", reason="quota_manual" if override else "manual")
            if override:
                self._emit("quota", **self.usage_status())

    # -- token usage accounting / quotas -----------------------------------
    def usage_status(self) -> dict[str, Any]:
        try:
            summary = self.usage.summary(
                self.config.model,
                limits_from_config(self.config),
                override=self.quota_override,
            )
        except Exception as exc:  # noqa: BLE001 - status must never crash
            self.log.warning("Could not read token usage: %s", exc)
            summary = {
                "model": self.config.model,
                "used": {"daily": 0, "weekly": 0, "monthly": 0, "total": 0},
                "limits": limits_from_config(self.config),
                "blocked": False,
                "reason": None,
                "models": [],
            }
        summary["paused_for_quota"] = bool(
            self.paused and self.pause_reason in ("quota", "profile_quota")
        )
        summary["override"] = bool(self.quota_override)
        summary["paused_reason"] = self.pause_reason
        return summary

    def _record_usage(self, bot: Optional[Chatbot] = None) -> None:
        source = bot or self.__dict__.get("chatbot")
        if source is None:
            return
        usage = getattr(source, "last_usage", None)
        if not usage:
            return
        try:
            source.last_usage = None
            recorded = self.usage.record(
                self.config.model,
                input_tokens=usage.get("input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
                reasoning_tokens=usage.get("reasoning_tokens", 0),
                cached_tokens=usage.get("cached_tokens", 0),
            )
            if recorded:
                status = self.usage_status()
                self._emit("usage", **status)
        except Exception as exc:  # noqa: BLE001 - usage must never break chat
            self.log.warning("Could not record token usage: %s", exc)

    def _refresh_quota_state(self) -> None:
        try:
            summary = self.usage_status()
        except Exception:
            return
        blocked = bool(summary.get("blocked"))
        if self.quota_override and not blocked:
            # New day/week/month rolled over (or the limit was raised).
            self.quota_override = False
            summary = self.usage_status()
            blocked = bool(summary.get("blocked"))
        if blocked and not self.quota_override:
            if not (self.paused and self.pause_reason == "quota"):
                self.paused = True
                self.pause_reason = "quota"
                reason = summary.get("reason") or "Token 用量已达上限"
                self.last_error = (
                    f"已停止接管：{reason}。跨周期会自动恢复，也可在网页手动恢复接管。"
                )
                self._emit("pause", reason="quota", message=self.last_error)
                self._emit("quota", **summary)
            return
        if self.paused and self.pause_reason == "quota" and not blocked:
            self.paused = False
            self.pause_reason = None
            self.last_error = None
            self._emit("resume", reason="quota_reset")
            self._emit("quota", **summary)

    def _quota_allows(self) -> bool:
        self._refresh_quota_state()
        return not self.paused

    def record_error(self, message: str) -> None:
        """Expose the last runtime failure to the web console."""
        self.last_error = message
        self._emit("error", message=message)

    async def close(self):
        if "chatbot" in self.__dict__:
            await self.chatbot.close()
        await self._close_tts()
        await self.mi_session.close()

    async def _close_tts(self) -> None:
        tts = self.__dict__.pop("tts", None)
        if tts is not None:
            try:
                tts.close()
            except Exception:  # pragma: no cover - best effort cleanup
                self.log.exception("Error closing TTS")

    async def poll_latest_ask(self):
        async with ClientSession() as session:
            session._cookie_jar = self.cookie_jar
            log_polling = int(self.config.verbose) > 1
            # Skip historical records that existed before this process started;
            # otherwise a restart replays the previous question minutes later.
            try:
                timeout = ClientTimeout(total=10)
                prime = await session.get(
                    LATEST_ASK_API.format(
                        hardware=self.config.hardware,
                        timestamp=str(int(time.time() * 1000)),
                    ),
                    timeout=timeout,
                )
                prime_data = await prime.json()
                if d := prime_data.get("data"):
                    records = json.loads(d).get("records") or []
                    if records and records[0].get("time"):
                        self.last_timestamp = max(
                            self.last_timestamp, int(records[0]["time"])
                        )
            except Exception as exc:  # noqa: BLE001 - priming is best effort
                self.log.debug("Could not prime last timestamp: %s", exc)
            while True:
                self.last_poll_at = time.time()
                if log_polling:
                    self.log.debug(
                        "Listening new message, timestamp: %s", self.last_timestamp
                    )
                try:
                    new_record = await self.get_latest_ask_from_xiaoai(session)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - keep polling alive
                    self.last_error = f"poll failed: {exc}"
                    self.log.warning("Polling xiaoai failed: %s", exc)
                    new_record = None
                    await asyncio.sleep(2)
                start = time.perf_counter()
                if log_polling:
                    self.log.debug(
                        "Polling_event, timestamp: %s %s",
                        self.last_timestamp,
                        new_record,
                    )
                await self.polling_event.wait()
                if (
                    self.config.mute_xiaoai
                    and new_record
                    and self.need_ask_gpt(new_record)
                ):
                    await self.stop_if_xiaoai_is_playing()
                if (d := time.perf_counter() - start) < 1:
                    # sleep to avoid too many request
                    if log_polling:
                        self.log.debug(
                            "Sleep %f, timestamp: %s", d, self.last_timestamp
                        )
                    # if you want force mute xiaoai, comment this line below.
                    await asyncio.sleep(1 - d)

    async def init_all_data(self, refresh_token: bool = False):
        async with self._auth_lock:
            old_service = self.mina_service
            await self.login_miboy(refresh_token)
            if old_service is not None and self.mina_service is not old_service:
                # The cached TTS backend points at the previous service/account.
                await self._close_tts()
            await self._init_data_hardware()
            self.mi_session.cookie_jar.update_cookies(self.get_cookie())
            self.cookie_jar = self.mi_session.cookie_jar
            self.tts  # init tts

    async def login_miboy(self, refresh_token: bool = False):
        account = MiAccount(
            self.mi_session,
            self.config.account,
            self.config.password,
            EncryptedMiTokenStore(str(self.mi_token_home), self.cipher),
        )
        # MiService loads persisted tokens on first request and reauthenticates
        # only when they are missing or rejected by the service.
        if refresh_token:
            await account.login("micoapi")
        self.mina_service = MiNAService(account)
        self.miio_service = MiIOService(account)

    async def _init_data_hardware(self):
        if self.config.cookie:
            # if use cookie do not need init
            return
        hardware_data = await self.mina_service.device_list()
        # fix multi xiaoai problems we check did first
        # why we use this way to fix?
        # some videos and articles already in the Internet
        # we do not want to change old way, so we check if miotDID in `env` first
        # to set device id

        for h in hardware_data:
            if did := self.config.mi_did:
                if h.get("miotDID", "") == str(did):
                    self.device_id = h.get("deviceID")
                    break
                else:
                    continue
            if h.get("hardware", "") == self.config.hardware:
                self.device_id = h.get("deviceID")
                break
        else:
            raise Exception(
                f"we have no hardware: {self.config.hardware} please use `miservice mina` to check"
            )
        if not self.config.mi_did:
            devices = await self.miio_service.device_list()
            try:
                self.config.mi_did = next(
                    d["did"]
                    for d in devices
                    if d["model"].endswith(self.config.hardware.lower())
                )
            except StopIteration:
                raise Exception(
                    f"cannot find did for hardware: {self.config.hardware} "
                    "please set it via MI_DID env"
                )

    def get_cookie(self) -> dict[str, str]:
        if self.config.cookie:
            cookies = parse_cookie_string(self.config.cookie)
            # set attr from cookie fix #134
            self.device_id = cookies["deviceId"]
            return cookies
        else:
            # use the live token, the persisted one may be missing or stale
            token = self.mina_service.account.token
            cookie_string = COOKIE_TEMPLATE.format(
                device_id=self.device_id,
                service_token=token["micoapi"][1],
                user_id=token["userId"],
            )
            return parse_cookie_string(cookie_string)

    @functools.cached_property
    def chatbot(self) -> Chatbot:
        return Chatbot(self.config)

    async def simulate_xiaoai_question(self):
        data = MI_ASK_SIMULATE_DATA
        # Convert the data['data'] value from a string to a dictionary
        data_dict = json.loads(data["data"])
        # Get the first item in the records list
        record = data_dict["records"][0]
        # Replace the query and time values with user input
        record["query"] = input("Enter the new query: ")
        record["time"] = int(time.time() * 1000)
        # Convert the updated data_dict back to a string and update the data['data'] value
        data["data"] = json.dumps(data_dict)
        await asyncio.sleep(1)

        return data

    def need_ask_gpt(self, record):
        if not record or self.paused:
            return False
        query = record.get("query", "")
        return (
            self.in_conversation
            and not query.startswith(WAKEUP_KEYWORD)
            or query.lower().startswith(tuple(w.lower() for w in self.config.keyword))
        )

    def need_change_prompt(self, record):
        query = record.get("query", "")
        return query.startswith(tuple(self.config.change_prompt_keyword))

    def _change_prompt(self, new_prompt):
        new_prompt = re.sub(
            rf"^({'|'.join(self.config.change_prompt_keyword)})", "", new_prompt
        )
        new_prompt = "以下都" + new_prompt
        print(f"Prompt from {self.config.prompt} change to {new_prompt}")
        self.config.prompt = new_prompt

    async def get_latest_ask_from_xiaoai(self, session: ClientSession) -> dict | None:
        retries = 3
        for i in range(retries):
            try:
                timeout = ClientTimeout(total=15)
                r = await session.get(
                    LATEST_ASK_API.format(
                        hardware=self.config.hardware,
                        timestamp=str(int(time.time() * 1000)),
                    ),
                    timeout=timeout,
                )
            except Exception as e:
                self.last_error = f"get latest ask from xiaoai: {e}"
                self.log.warning(
                    "Execption when get latest ask from xiaoai: %s", str(e)
                )
                continue
            try:
                data = await r.json()
            except Exception:
                self.log.warning("get latest ask from xiaoai error, retry")
                if i == 1:
                    # tricky way to fix #282 #272 # if it is the third time we re init all data
                    print("Maybe outof date trying to re init it")
                    await self._retry()
            else:
                return self._get_last_query(data)
        return None

    async def _retry(self):
        # the conversation API may reject a serviceToken that mina still
        # accepts, so renew it with passToken instead of reusing it
        await self.init_all_data(refresh_token=True)

    def _get_last_query(self, data: dict) -> dict | None:
        if d := data.get("data"):
            records = json.loads(d).get("records")
            if not records:
                return None
            last_record = records[0]
            timestamp = last_record.get("time")
            if timestamp > self.last_timestamp:
                try:
                    self.last_record.put_nowait(last_record)
                    self.last_timestamp = timestamp
                    return last_record
                except asyncio.QueueFull:
                    pass
        return None

    async def do_tts(self, value):
        if not self.config.use_command:
            try:
                await self.mina_service.text_to_speech(self.device_id, value)
            except Exception:
                pass
        else:
            await miio_command(
                self.miio_service,
                self.config.mi_did,
                f"{self.config.tts_command} {value}",
            )

    @functools.cached_property
    def tts(self) -> TTS:
        return self._create_tts()

    def _create_tts(self) -> TTS:
        if self.config.tts == "mi":
            return MiTTS(self.mina_service, self.device_id, self.config)
        elif self.config.tts == "mimo":
            from xiaogpt.tts.mimo import MiMoTTS

            return MiMoTTS(self.mina_service, self.device_id, self.config)
        elif self.config.tts == "fish":
            return TetosLiveTTS(self.mina_service, self.device_id, self.config)
        else:
            return TetosFileTTS(self.mina_service, self.device_id, self.config)

    async def reload_tts(self, previous: Optional[tuple[str, dict]] = None) -> TTS:
        """Rebuild the TTS backend, rolling back to ``previous`` on failure."""
        old = self.__dict__.pop("tts", None)
        if old is not None:
            try:
                old.close()
            except Exception:
                self.log.exception("Error closing old TTS")
        try:
            new_tts = self.__dict__["tts"] = self._create_tts()
            return new_tts
        except Exception:
            if previous is not None:
                self.config.tts, self.config.tts_options = previous[0], copy.deepcopy(
                    previous[1]
                )
                try:
                    self.__dict__["tts"] = self._create_tts()
                except Exception:
                    self.__dict__.pop("tts", None)
                    self.log.exception("Could not restore previous TTS")
            raise

    async def reload_chatbot(self) -> Chatbot:
        """Build a new Chatbot with current config and swap it in atomically."""
        new_bot = Chatbot(self.config)
        old_bot = self.__dict__.get("chatbot")
        self.__dict__["chatbot"] = new_bot
        if old_bot is not None:
            try:
                await old_bot.close()
            except Exception:
                self.log.exception("Error closing old chatbot")
        return new_bot

    def clear_history(self) -> None:
        if "chatbot" in self.__dict__:
            self.chatbot.history.clear()

    async def manual_ask(self, query: str) -> str:
        """One-off question using a throwaway Chatbot (does not touch history)."""
        bot = Chatbot(self.config)
        try:
            answer = await bot.ask(query, **self.config.gpt_options)
            self._record_usage(bot)
            return answer or ""
        finally:
            try:
                await bot.close()
            except Exception:
                pass

    async def speak_text(self, text: str) -> None:
        """Synthesize and play arbitrary text immediately through current TTS."""
        lang = detect_language(text) + "-"

        async def one_chunk() -> AsyncIterator[str]:
            yield text

        await self.tts.synthesize(lang, one_chunk())

    async def reconnect(self) -> None:
        self.last_error = None
        await self.init_all_data(refresh_token=True)
        self._emit("reconnected")

    async def refresh_login(self) -> dict[str, Any]:
        """Renew all Xiaomi service tokens with the stored passToken."""
        await self.reconnect()
        self.token_refreshed_at = time.time()
        return {"refreshed": True}

    async def logout_mi_account(self) -> None:
        """Forget Xiaomi credentials locally (token file and in-memory tokens)."""
        token_store = EncryptedMiTokenStore(str(self.mi_token_home), self.cipher)
        await token_store.clear_token()
        seen: set[int] = set()
        for service in (self.mina_service, self.miio_service):
            account = getattr(service, "account", None) if service else None
            if account is None or id(account) in seen:
                continue
            seen.add(id(account))
            account.token = None
            account.pass_token = None
            account.reauth_required = False
        self.device_id = ""
        self.cookie_jar = None
        try:
            self.mi_session.cookie_jar.clear()
        except Exception:  # pragma: no cover - best effort
            pass
        await self._close_tts()
        self.last_error = "已退出小米账号登录，扫码登录后即可恢复接管"

    async def apply_qr_login(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Persist credentials from a QR login and reconnect the runtime.

        The long-lived passToken from the QR confirmation is exchanged for
        micoapi/xiaomiio service tokens and saved through the encrypted token
        store before any device initialisation is attempted.
        """
        user_id = str(payload.get("userId") or "").strip()
        pass_token = str(payload.get("passToken") or "").strip()
        if not user_id or not pass_token:
            raise ValueError("扫码登录返回的凭证不完整")
        token_store = EncryptedMiTokenStore(str(self.mi_token_home), self.cipher)
        existing = await token_store.load_token()
        device_id = ""
        if isinstance(existing, dict):
            device_id = str(existing.get("deviceId") or "")
        if not device_id:
            device_id = secrets.token_hex(8).upper()
        account = MiAccount(self.mi_session, "", "", token_store)
        account.token = {
            "deviceId": device_id,
            "userId": user_id,
            "passToken": pass_token,
        }
        account.pass_token = {key: account.token[key] for key in PASS_TOKEN_KEYS}
        for sid in ("micoapi", "xiaomiio"):
            ok = await account.login(sid)
            if not ok or not account.token:
                raise ValueError(
                    getattr(account, "_login_error", "") or "换取小米服务令牌失败"
                )
        try:
            if not self.config.hardware or not self.config.mi_did:
                try:
                    probe = MiNAService(account)
                    devices = await asyncio.wait_for(probe.device_list(), timeout=15)
                except Exception:  # noqa: BLE001 - auto-detection is best effort
                    devices = []
                xiaoai = [
                    d for d in devices if isinstance(d, dict) and d.get("hardware")
                ]
                if xiaoai:
                    picked = None
                    if self.config.mi_did:
                        picked = next(
                            (
                                d
                                for d in xiaoai
                                if str(d.get("miotDID", "")) == str(self.config.mi_did)
                            ),
                            None,
                        )
                    if picked is None and self.config.hardware:
                        picked = next(
                            (
                                d
                                for d in xiaoai
                                if d.get("hardware") == self.config.hardware
                            ),
                            None,
                        )
                    if picked is None:
                        picked = xiaoai[0]
                    if picked.get("hardware"):
                        self.config.hardware = str(picked["hardware"])
                    if picked.get("miotDID"):
                        self.config.mi_did = str(picked["miotDID"])
            await self.reconnect()
        except Exception as exc:  # noqa: BLE001 - credentials are already saved
            message = f"扫码登录成功，凭证已加密保存；但设备初始化失败：{exc}"[:300]
            self.last_error = message
            self._emit("error", message=message)
            return {"message": message, "reconnect_failed": True}
        self.token_refreshed_at = time.time()
        return {"message": "扫码登录成功，设备已重新连接，凭证将自动续期"}

    async def wait_for_tts_finish(self):
        while True:
            if not await self.get_if_xiaoai_is_playing():
                break
            await asyncio.sleep(1)

    @staticmethod
    def _normalize(message: str) -> str:
        message = message.strip().replace(" ", "--")
        message = message.replace("\n", "，")
        message = message.replace('"', "，")
        message = message.replace("*", "")
        return message

    async def ask_gpt(self, query: str) -> AsyncIterator[str]:
        if not self.config.stream:
            answer = await self.chatbot.ask(query, **self.config.gpt_options)
            message = self._normalize(answer) if answer else ""
            yield message
            return

        async def collect_stream(queue):
            async for message in self.chatbot.ask_stream(
                query, **self.config.gpt_options
            ):
                await queue.put(message)

        def done_callback(future):
            queue.put_nowait(EOF)
            if future.exception():
                self.log.error(future.exception())

        self.polling_event.set()
        queue = asyncio.Queue()
        is_eof = False
        task = asyncio.create_task(collect_stream(queue))
        task.add_done_callback(done_callback)
        while True:
            if is_eof or not self.last_record.empty():
                break
            message = await queue.get()
            if message is EOF:
                break
            while not queue.empty():
                if (next_msg := queue.get_nowait()) is EOF:
                    is_eof = True
                    break
                message += next_msg
            if message:
                yield self._normalize(message)
        self.polling_event.clear()
        task.cancel()

    async def get_if_xiaoai_is_playing(self):
        playing_info = await self.mina_service.player_get_status(self.device_id)
        return (playing_info or {}).get("status") == 1

    async def stop_if_xiaoai_is_playing(self):
        try:
            is_playing = await self.get_if_xiaoai_is_playing()
            if is_playing:
                self.log.debug("Muting xiaoai")
                # stop it
                await self.mina_service.player_pause(self.device_id)
        except Exception as exc:  # noqa: BLE001 - muting is best effort
            self.log.warning("Could not mute xiaoai: %s", exc)

    async def wakeup_xiaoai(self):
        try:
            return await miio_command(
                self.miio_service,
                self.config.mi_did,
                f"{self.config.wakeup_command} {WAKEUP_KEYWORD} 0",
            )
        except Exception as exc:  # noqa: BLE001 - throttling must not restart xiaogpt
            message = str(exc)
            if "client withdraw" in message:
                self.log.warning(
                    "Xiaomi throttled automatic wake-up; enable native continuous "
                    "dialogue in the XiaoAi speaker App (连续对话) for reliable "
                    "hands-free follow-ups: %s",
                    message,
                )
            else:
                self.log.warning("Could not wake up xiaoai for next round: %s", message)
            return None

    def _schedule_wakeup(self, delay: float = 0.3) -> None:
        """Keep XiaoAi listening after an answer without blocking the loop."""
        if not self.in_conversation:
            return
        task = getattr(self, "_wakeup_task", None)
        if task is not None and not task.done():
            return

        async def worker() -> None:
            await asyncio.sleep(delay)
            if not self.in_conversation:
                return
            for attempt in range(2):
                if attempt:
                    await asyncio.sleep(2)
                if not self.in_conversation:
                    return
                result = await self.wakeup_xiaoai()
                if result is not None:
                    return

        self._wakeup_task = asyncio.create_task(worker())

    def _conversation_command(self, query: str) -> Optional[str]:
        """Recognise start/end commands, including common spoken variants."""
        normalized = re.sub(r"[\s，。！？,.!?~～]+", "", query or "").lower()
        start_words = {
            self.config.start_conversation,
            "开始持续对话",
            "开始连续对话",
            "开启持续对话",
            "开启连续对话",
            "打开持续对话",
            "打开连续对话",
            "启动连续对话",
            "进入连续对话",
        }
        end_words = {
            self.config.end_conversation,
            "结束持续对话",
            "结束连续对话",
            "退出持续对话",
            "退出连续对话",
            "关闭持续对话",
            "关闭连续对话",
        }
        start_words = {re.sub(r"\s+", "", w).lower() for w in start_words if w}
        end_words = {re.sub(r"\s+", "", w).lower() for w in end_words if w}
        if normalized in start_words:
            return "start"
        if normalized in end_words:
            return "end"
        return None

    async def run_forever(self):
        await self.init_all_data()
        task = asyncio.create_task(self.poll_latest_ask())
        assert task is not None  # to keep the reference to task, do not remove this
        print(
            f"Running xiaogpt now, 用 [green]{'/'.join(self.config.keyword)}[/] 开头来提问"
        )
        print(f"或用 [green]{self.config.start_conversation}[/] 开始持续对话")
        while True:
            self.polling_event.set()
            new_record = await self.last_record.get()
            self.polling_event.clear()  # stop polling when processing the question
            query = new_record.get("query", "").strip()
            self._refresh_quota_state()
            if self.paused:
                self.log.debug("Takeover paused; ignoring query: %s", query)
                continue
            command = self._conversation_command(query)
            if command == "start":
                if not self.in_conversation:
                    print("开始对话")
                    self.in_conversation = True
                    self._emit("in_conversation", value=True)
                    await self.wakeup_xiaoai()
                await self.stop_if_xiaoai_is_playing()
                continue
            elif command == "end":
                if self.in_conversation:
                    print("结束对话")
                    self.in_conversation = False
                    self._emit("in_conversation", value=False)
                await self.stop_if_xiaoai_is_playing()
                continue

            # we can change prompt
            if self.need_change_prompt(new_record):
                print(new_record)
                self._change_prompt(new_record.get("query", ""))

            if not self.need_ask_gpt(new_record):
                self.log.debug("No new xiao ai record")
                continue

            # drop key words
            query = re.sub(rf"^({'|'.join(self.config.keyword)})", "", query)

            print("-" * 20)
            print("问题：" + query + "？")

            if self.config.mute_xiaoai:
                await self.stop_if_xiaoai_is_playing()
            else:
                # waiting for xiaoai speaker done
                await asyncio.sleep(8)
            # Fast mode: skip the "thinking..." prompt to cut latency; only
            # announce when reasoning mode may take a while.
            if getattr(self.config, "thinking", "") == "on":
                await self.do_tts(f"正在问{self.chatbot.name}请耐心等待")
            try:
                print(
                    "以下是小爱的回答：",
                    new_record.get("answers", [])[0].get("tts", {}).get("text"),
                )
            except IndexError:
                print("小爱没回")
            print(f"以下是 {self.chatbot.name} 的回答：", end="")
            started = time.perf_counter()
            answer_parts: list[str] = []

            async def _tee(source: AsyncIterator[str]) -> AsyncIterator[str]:
                async for chunk in source:
                    answer_parts.append(chunk)
                    yield chunk

            try:
                await self.speak(_tee(self.ask_gpt(query)))
            except Exception as e:
                self.last_error = f"ask failed: {e}"
                self._emit("error", message=self.last_error)
                print(f"{self.chatbot.name} 回答出错 {str(e)}")
            else:
                print("回答完毕")
                self._record_usage()
                entry = {
                    "time": time.time(),
                    "query": query,
                    "answer": "".join(answer_parts),
                    "elapsed": round(time.perf_counter() - started, 2),
                }
                self.last_qa = entry
                self.recent_qa.append(entry)
                self._emit("qa", **entry)
                self._refresh_quota_state()
            if self.in_conversation:
                print(f"继续对话，或用 `{self.config.end_conversation}` 结束对话")
                self._schedule_wakeup()

    async def speak(self, text_stream: AsyncIterator[str]) -> None:
        first_chunk = await text_stream.__anext__()
        # Detect the language from the first chunk
        # Add suffix '-' because tetos expects it to exist when selecting voices
        # however, the nation code is never used.
        lang = detect_language(first_chunk) + "-"

        async def gen():  # reconstruct the generator
            yield first_chunk
            async for text in text_stream:
                yield text

        await self.tts.synthesize(lang, gen())
