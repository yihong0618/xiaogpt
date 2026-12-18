"""aiohttp Web server bootstrap for the xiaogpt management center."""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import secrets
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from aiohttp import web

from xiaogpt.web.api import (
    AUTH_KEY,
    LIMITER_KEY,
    RUNTIME_KEY,
    SESSION_ID_KEY,
    fail,
    setup_routes,
)
from xiaogpt.web.auth import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    AuthManager,
    LoginRateLimiter,
    PasswordError,
    generate_temp_password,
    hash_password,
    validate_password_strength,
)
from xiaogpt.web.state import ApiError, RuntimeState

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'self'"
)
CSRF_COOKIE_MAX_AGE = 7 * 24 * 3600
PUBLIC_API = {
    ("GET", "/api/auth/status"),
    ("POST", "/api/auth/login"),
}


def is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_web_settings(
    runtime: RuntimeState,
    host_override: Optional[str] = None,
    port_override: Optional[int] = None,
) -> tuple[str, int]:
    web_cfg = runtime.config.web if isinstance(runtime.config.web, dict) else {}
    host = (
        host_override
        or os.environ.get("XIAOGPT_WEB_HOST")
        or web_cfg.get("host")
        or "127.0.0.1"
    )
    port_raw: object = (
        port_override
        if port_override is not None
        else os.environ.get("XIAOGPT_WEB_PORT") or web_cfg.get("port") or 9528
    )
    host = str(host).strip()
    if not host or any(ch.isspace() for ch in host):
        raise ValueError("Web 监听地址无效")
    try:
        port = int(str(port_raw))
    except (TypeError, ValueError) as exc:
        raise ValueError("Web 端口必须是整数") from exc
    if not 1 <= port <= 65535:
        raise ValueError("Web 端口必须在 1-65535 之间")
    return host, port


def prepare_auth(
    runtime: RuntimeState, host: str
) -> tuple[Optional[AuthManager], Optional[str], Optional[str]]:
    """Create the AuthManager.

    Returns (auth, temporary_password, error). When no password hash is stored:
    - XIAOGPT_WEB_PASSWORD env var is hashed and persisted (only the hash);
    - on loopback a random temporary password is generated (never persisted);
    - on non-loopback startup is refused.
    """
    web_cfg = runtime.config.web if isinstance(runtime.config.web, dict) else {}
    stored_hash = str(web_cfg.get("password_hash") or "")
    if stored_hash:
        return AuthManager(stored_hash), None, None

    env_password = os.environ.get("XIAOGPT_WEB_PASSWORD", "")
    if env_password:
        try:
            validate_password_strength(env_password)
        except PasswordError as exc:
            return None, None, f"环境变量 XIAOGPT_WEB_PASSWORD 不符合要求：{exc}"
        new_hash = hash_password(env_password)
        auth = AuthManager(new_hash)
        runtime.config.web = {**web_cfg, "password_hash": new_hash}
        try:
            runtime.store.save_config(runtime.config)
        except Exception as exc:
            logger.warning("Failed to persist Web password hash: %s", exc)
        return auth, None, None

    if is_loopback_host(host):
        temp = generate_temp_password()
        return AuthManager("", temp), temp, None

    return (
        None,
        None,
        "Web 监听地址不是本机回环地址，必须先在本地设置管理员密码："
        "python -m xiaogpt --set-web-password，或设置环境变量 XIAOGPT_WEB_PASSWORD",
    )


def _apply_security_headers(request: web.Request, response: web.StreamResponse) -> None:
    headers = response.headers
    headers["Content-Security-Policy"] = CSP
    headers["X-Content-Type-Options"] = "nosniff"
    headers["X-Frame-Options"] = "DENY"
    headers["Referrer-Policy"] = "no-referrer"
    headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.path.startswith("/api/"):
        headers["Cache-Control"] = "no-store"
        headers.setdefault("Pragma", "no-cache")
    elif request.path.endswith("index.html") or request.path == "/":
        headers["Cache-Control"] = "no-cache"


def _host_matches(origin: str, request: web.Request) -> bool:
    try:
        parsed = urlparse(origin)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    return parsed.netloc.lower() == (request.host or "").lower()


@web.middleware
async def security_middleware(request: web.Request, handler):
    auth: AuthManager = request.app[AUTH_KEY]
    runtime: RuntimeState = request.app[RUNTIME_KEY]
    is_api = request.path.startswith("/api/")

    try:
        if is_api:
            mutating = request.method not in ("GET", "HEAD", "OPTIONS")
            if mutating:
                origin = request.headers.get("Origin")
                if origin and not _host_matches(origin, request):
                    raise ApiError(403, "bad_origin", "请求来源校验失败")
                if request.headers.get("X-Xiaogpt-Request") != "1":
                    raise ApiError(403, "missing_header", "缺少必要的请求标识")
                cookie_token = request.cookies.get(CSRF_COOKIE, "")
                header_token = request.headers.get("X-Xiaogpt-CSRF", "")
                if (
                    not cookie_token
                    or not header_token
                    or not hmac.compare_digest(cookie_token, header_token)
                ):
                    raise ApiError(
                        403, "csrf_failed", "CSRF 校验失败，请刷新页面后重试"
                    )

            if (request.method, request.path) not in PUBLIC_API:
                sid = request.cookies.get(SESSION_COOKIE)
                if not auth.validate_session(sid):
                    raise ApiError(401, "unauthorized", "请先登录")
                request[SESSION_ID_KEY] = sid

        response = await handler(request)
    except ApiError as exc:
        response = fail(exc.code, runtime.redact_text(exc.message)[:400], exc.status)
    except web.HTTPException as exc:
        if is_api:
            response = fail("http_error", exc.reason or "请求失败", exc.status)
        else:
            raise
    except Exception as exc:  # pragma: no cover - defensive last line
        logger.exception("Unhandled error on %s %s", request.method, request.path)
        if is_api:
            response = fail("internal_error", "服务器内部错误", 500)
        else:
            raise exc

    # Issue a CSRF cookie to browser clients on safe GET responses.
    if request.method == "GET" and not request.cookies.get(CSRF_COOKIE):
        token = secrets.token_urlsafe(24)
        response.set_cookie(
            CSRF_COOKIE,
            token,
            max_age=CSRF_COOKIE_MAX_AGE,
            httponly=False,
            samesite="Strict",
            path="/",
            secure=request.secure,
        )

    _apply_security_headers(request, response)
    return response


async def _on_startup(app: web.Application) -> None:
    import asyncio

    runtime: RuntimeState = app[RUNTIME_KEY]
    runtime.attach_loop(asyncio.get_running_loop())
    runtime.start_log_capture()
    await runtime.start_background()


async def _on_cleanup(app: web.Application) -> None:
    runtime: RuntimeState = app[RUNTIME_KEY]
    await runtime.stop_background()
    runtime.stop_log_capture()


def create_app(runtime: RuntimeState, auth: AuthManager) -> web.Application:
    runtime.auth = auth
    app = web.Application(
        middlewares=[security_middleware],
        client_max_size=1024 * 1024,
    )
    app[RUNTIME_KEY] = runtime
    app[AUTH_KEY] = auth
    app[LIMITER_KEY] = LoginRateLimiter()
    setup_routes(app)
    if STATIC_DIR.is_dir():
        app.router.add_static("/static", str(STATIC_DIR), show_index=False)
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app


async def start_web_server(
    runtime: RuntimeState, host: str, port: int, auth: AuthManager
) -> web.AppRunner:
    app = create_app(runtime, auth)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        site = web.TCPSite(runner, host=host, port=port)
        await site.start()
    except Exception:
        await runner.cleanup()
        raise
    return runner


def print_temp_password_hint(password: str) -> None:
    """Print the temporary password to the console only (never to logs)."""
    stream = sys.stderr
    print(
        "\n[xiaogpt] 未设置 Web 管理员密码，已生成临时登录密码（仅本次进程有效，不会写入磁盘）：\n"
        f"          临时密码：{password}\n"
        "          登录后请在「系统设置」中修改为固定密码。\n",
        file=stream,
        flush=True,
    )
