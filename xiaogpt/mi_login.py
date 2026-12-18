"""Interactive Xiaomi account QR login (扫码登录) for the Web console.

The flow only talks to Xiaomi account endpoints:

1. ``longPolling/loginUrl`` returns the QR content, image URL and long-poll URL.
2. The QR image is fetched server side and handed to the browser as a data URL.
3. The long-poll endpoint holds until the user confirms on the phone, then
   returns the account's long-lived ``passToken`` which the caller exchanges for
   service tokens (see ``MiGPT.apply_qr_login``).

Nothing here logs tokens or URLs carrying tickets.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

import aiohttp
from miservice.miaccount import ACCOUNT_BASE

logger = logging.getLogger(__name__)

XIAOMI_JSON_PREFIX = "&&&START&&&"
QR_LOGIN_URL = f"{ACCOUNT_BASE}/longPolling/loginUrl"
QR_SID = "xiaomiio"
QR_QS = f"?sid={QR_SID}&_json=true"
QR_CALLBACK = "https://sts.api.io.mi.com/sts"
QR_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ALLOWED_HOST_SUFFIXES = ("xiaomi.com", "mi.com")
MAX_QR_IMAGE_BYTES = 1024 * 1024
MIN_QR_TIMEOUT = 30
MAX_QR_TIMEOUT = 600


class MiLoginError(Exception):
    """A QR login failure whose message is safe to show to the user."""


def parse_xiaomi_json(raw: bytes | str) -> dict[str, Any]:
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", errors="replace")
    else:
        text = raw
    text = text.lstrip("\ufeff \t\r\n")
    if text.startswith(XIAOMI_JSON_PREFIX):
        text = text[len(XIAOMI_JSON_PREFIX) :]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MiLoginError("小米账号接口返回了无法解析的数据") from exc
    if not isinstance(data, dict):
        raise MiLoginError("小米账号接口返回结构异常")
    return data


def ensure_xiaomi_url(url: Any) -> str:
    """Reject unexpected hosts so a malicious response cannot drive SSRF."""
    if not isinstance(url, str) or not url:
        raise MiLoginError("小米账号接口返回了空地址")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(
        host == suffix or host.endswith("." + suffix)
        for suffix in ALLOWED_HOST_SUFFIXES
    ):
        raise MiLoginError("小米账号接口返回了意外的地址")
    return url


@dataclass
class QrChallenge:
    login_url: str
    qr_url: str
    lp_url: str
    timeout: int
    tips: str = ""


def build_qr_login_params(now_ms: int) -> dict[str, str]:
    return {
        "_qrsize": "240",
        "qs": QR_QS,
        "callback": QR_CALLBACK,
        "_hasLogo": "false",
        "sid": QR_SID,
        "serviceParam": "",
        "_locale": "zh_CN",
        "_dc": str(now_ms),
    }


def _timeout(total: float) -> aiohttp.ClientTimeout:
    limited = max(1.0, float(total))
    return aiohttp.ClientTimeout(
        total=limited,
        connect=min(10.0, limited),
        sock_connect=min(10.0, limited),
        sock_read=min(30.0, limited),
    )


async def create_qr_challenge(
    session: aiohttp.ClientSession, *, now_ms: Optional[int] = None
) -> QrChallenge:
    params = build_qr_login_params(
        now_ms if now_ms is not None else int(time.time() * 1000)
    )
    try:
        async with session.get(
            QR_LOGIN_URL,
            params=params,
            headers={
                "Referer": f"{ACCOUNT_BASE}/",
                "Accept": "application/json, text/plain, */*",
            },
            timeout=_timeout(15),
        ) as response:
            if response.status != 200:
                raise MiLoginError(f"获取登录二维码失败：HTTP {response.status}")
            raw = await response.read()
    except MiLoginError:
        raise
    except asyncio.TimeoutError as exc:
        raise MiLoginError("获取登录二维码超时，请重试") from exc
    except aiohttp.ClientError as exc:
        raise MiLoginError("连接小米账号服务器失败，请检查网络") from exc

    data = parse_xiaomi_json(raw)
    if data.get("code") != 0:
        detail = data.get("description") or data.get("desc") or data.get("code")
        raise MiLoginError(f"获取登录二维码失败：{detail}")
    try:
        timeout = int(data.get("timeout") or 300)
    except (TypeError, ValueError):
        timeout = 300
    timeout = max(MIN_QR_TIMEOUT, min(MAX_QR_TIMEOUT, timeout))
    return QrChallenge(
        login_url=ensure_xiaomi_url(data.get("loginUrl")),
        qr_url=ensure_xiaomi_url(data.get("qr")),
        lp_url=ensure_xiaomi_url(data.get("lp")),
        timeout=timeout,
        tips=str(data.get("qrTips") or ""),
    )


async def fetch_qr_data_url(session: aiohttp.ClientSession, qr_url: str) -> str:
    qr_url = ensure_xiaomi_url(qr_url)
    try:
        async with session.get(
            qr_url,
            headers={"Referer": f"{ACCOUNT_BASE}/", "Accept": "image/*,*/*;q=0.8"},
            timeout=_timeout(15),
        ) as response:
            if response.status != 200:
                raise MiLoginError(f"获取二维码图片失败：HTTP {response.status}")
            content_type = (
                (response.headers.get("Content-Type") or "image/png")
                .split(";")[0]
                .strip()
                .lower()
            )
            if not content_type.startswith("image/"):
                raise MiLoginError("二维码图片格式异常")
            raw = await response.read()
    except MiLoginError:
        raise
    except asyncio.TimeoutError as exc:
        raise MiLoginError("获取二维码图片超时，请重试") from exc
    except aiohttp.ClientError as exc:
        raise MiLoginError("下载二维码图片失败，请检查网络") from exc

    if not raw or len(raw) > MAX_QR_IMAGE_BYTES:
        raise MiLoginError("二维码图片为空或过大")
    encoded = base64.b64encode(raw).decode("ascii")
    return f"data:{content_type};base64,{encoded}"


async def wait_for_confirmation(
    session: aiohttp.ClientSession,
    lp_url: str,
    *,
    timeout: float,
    poll_timeout: float = 30.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> dict[str, Any]:
    """Long-poll until the QR code is confirmed or the code expires."""
    lp_url = ensure_xiaomi_url(lp_url)
    deadline = clock() + timeout
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise MiLoginError("二维码已过期，请点击「扫码登录」刷新")
        wait = max(1.0, min(remaining, poll_timeout))
        try:
            async with session.get(
                lp_url,
                headers={"Referer": f"{ACCOUNT_BASE}/"},
                timeout=_timeout(wait),
            ) as response:
                status = response.status
                raw = await response.read() if status == 200 else b""
        except asyncio.TimeoutError:
            continue
        except aiohttp.ClientError as exc:
            raise MiLoginError("查询扫码状态失败，请检查网络后重试") from exc
        if status != 200:
            raise MiLoginError(f"查询扫码状态失败：HTTP {status}")
        data = parse_xiaomi_json(raw)
        code = data.get("code")
        if code == 0 and data.get("location"):
            return data
        if code in (0, None, 70016):
            await sleep(0.5)
            continue
        detail = data.get("description") or data.get("desc") or code
        raise MiLoginError(f"扫码登录失败：{detail}")


def default_session_factory() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        headers={"User-Agent": QR_USER_AGENT},
        timeout=aiohttp.ClientTimeout(total=None),
    )


class MiQrLoginSession:
    """Runs one QR login attempt in the background and exposes its state."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any] = default_session_factory,
        request_qr: Callable[..., Awaitable[QrChallenge]] = create_qr_challenge,
        fetch_qr: Callable[..., Awaitable[str]] = fetch_qr_data_url,
        wait_confirmation: Callable[..., Awaitable[dict[str, Any]]] = (
            wait_for_confirmation
        ),
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._session_factory = session_factory
        self._request_qr = request_qr
        self._fetch_qr = fetch_qr
        self._wait_confirmation = wait_confirmation
        self._wall_clock = wall_clock
        self._task: Optional[asyncio.Task] = None
        self._ready = asyncio.Event()
        self._on_confirmed: Optional[Callable[[dict], Awaitable[dict]]] = None
        self.status = "idle"
        self.message = ""
        self.error = ""
        self.qr_data_url = ""
        self.tips = ""
        self.started_at: Optional[float] = None
        self.expires_at: Optional[float] = None

    def public_state(self) -> dict[str, Any]:
        state: dict[str, Any] = {
            "status": self.status,
            "message": self.message,
            "error": self.error,
            "tips": self.tips,
            "started_at": self.started_at,
            "expires_at": self.expires_at,
        }
        if self.status in ("pending", "confirming"):
            if self.qr_data_url:
                state["qr"] = self.qr_data_url
            if self.expires_at:
                state["expires_in"] = max(0, int(self.expires_at - self._wall_clock()))
        return state

    async def start(
        self, on_confirmed: Callable[[dict], Awaitable[dict]]
    ) -> dict[str, Any]:
        await self.cancel()
        self._ready = asyncio.Event()
        self.status = "starting"
        self.message = "正在生成登录二维码…"
        self.error = ""
        self.qr_data_url = ""
        self.tips = ""
        self.started_at = self._wall_clock()
        self.expires_at = None
        self._on_confirmed = on_confirmed
        self._task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=20)
        except asyncio.TimeoutError as exc:
            await self.cancel()
            raise MiLoginError("获取登录二维码超时，请重试") from exc
        if self.status == "failed":
            raise MiLoginError(self.error or "获取登录二维码失败")
        return self.public_state()

    async def _run(self) -> None:
        try:
            async with self._session_factory() as session:
                challenge = await self._request_qr(session)
                self.qr_data_url = await self._fetch_qr(session, challenge.qr_url)
                self.tips = challenge.tips
                self.expires_at = self._wall_clock() + challenge.timeout
                self.status = "pending"
                self.message = "请使用小米 App 扫码，并在手机上确认登录"
                self._ready.set()
                payload = await self._wait_confirmation(
                    session, challenge.lp_url, timeout=challenge.timeout
                )
                if self.status == "cancelled":
                    return
                self.status = "confirming"
                self.message = "已确认，正在换取登录凭证…"
                callback = self._on_confirmed
                if callback is None:
                    raise MiLoginError("扫码登录已取消")
                result = await callback(payload)
                self.status = "success"
                self.message = str((result or {}).get("message") or "扫码登录成功")
                self.qr_data_url = ""
        except asyncio.CancelledError:
            if self.status not in ("success", "failed", "expired"):
                self.status = "cancelled"
                self.message = "已取消扫码登录"
                self.qr_data_url = ""
            raise
        except MiLoginError as exc:
            self.error = str(exc)
            self.status = "expired" if "过期" in self.error else "failed"
            self.message = self.error
            self.qr_data_url = ""
            logger.info("Mi QR login ended (%s): %s", self.status, self.error)
        except (
            Exception
        ) as exc:  # noqa: BLE001 - keep the UI alive on unexpected errors
            self.error = "扫码登录失败，请稍后重试"
            self.status = "failed"
            self.message = self.error
            self.qr_data_url = ""
            logger.error("Mi QR login failed: %s", type(exc).__name__)
        finally:
            self._on_confirmed = None
            self._ready.set()

    async def cancel(self) -> dict[str, Any]:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self.status in ("starting", "pending", "confirming"):
            self.status = "cancelled"
            self.message = "已取消扫码登录"
            self.qr_data_url = ""
        return self.public_state()
