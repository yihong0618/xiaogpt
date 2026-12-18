"""HTTP API handlers for the xiaogpt Web management center."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from typing import Any

from aiohttp import web

from xiaogpt.web.auth import (
    CSRF_COOKIE,
    SESSION_ABSOLUTE_SECONDS,
    SESSION_COOKIE,
    AuthManager,
    LoginRateLimiter,
    PasswordError,
)
from xiaogpt.web.state import ApiError, RuntimeState

RUNTIME_KEY = web.AppKey("runtime", RuntimeState)
AUTH_KEY = web.AppKey("auth", AuthManager)
LIMITER_KEY = web.AppKey("login_limiter", LoginRateLimiter)
SESSION_ID_KEY = web.AppKey("session_id", str)


def ok(data: Any, status: int = 200) -> web.Response:
    return web.json_response(
        {"ok": True, "data": data},
        status=status,
        dumps=lambda obj: json.dumps(obj, ensure_ascii=False),
    )


def fail(code: str, message: str, status: int = 400, **extra: Any) -> web.Response:
    body = {"ok": False, "error": {"code": code, "message": message, **extra}}
    return web.json_response(
        body,
        status=status,
        dumps=lambda obj: json.dumps(obj, ensure_ascii=False),
    )


async def read_json(request: web.Request) -> dict:
    content_type = (request.content_type or "").lower()
    if content_type != "application/json":
        raise ApiError(415, "unsupported_media_type", "请求体必须是 application/json")
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        raise ApiError(400, "invalid_json", "请求体不是合法的 JSON") from exc
    if not isinstance(payload, dict):
        raise ApiError(400, "invalid_json", "请求体必须是 JSON 对象")
    return payload


def _runtime(request: web.Request) -> RuntimeState:
    return request.app[RUNTIME_KEY]


def _auth(request: web.Request) -> AuthManager:
    return request.app[AUTH_KEY]


def _limiter(request: web.Request) -> LoginRateLimiter:
    return request.app[LIMITER_KEY]


def _client_key(request: web.Request) -> str:
    # Direct peer address only; never trust X-Forwarded-For.
    return request.remote or "unknown"


def _set_session_cookie(response: web.Response, request: web.Request, sid: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        sid,
        max_age=SESSION_ABSOLUTE_SECONDS,
        httponly=True,
        samesite="Strict",
        path="/",
        secure=request.secure,
    )


async def auth_status(request: web.Request) -> web.Response:
    auth = _auth(request)
    sid = request.cookies.get(SESSION_COOKIE)
    authenticated = auth.validate_session(sid)
    return ok(
        {
            "authenticated": authenticated,
            "password_configured": auth.configured,
            "password_is_temporary": auth.password_is_temporary,
            "can_login": auth.can_login,
            "csrf_token": request.cookies.get(CSRF_COOKIE, ""),
        }
    )


async def auth_login(request: web.Request) -> web.Response:
    auth = _auth(request)
    limiter = _limiter(request)
    key = _client_key(request)
    retry_after = limiter.retry_after(key)
    if retry_after:
        response = fail("rate_limited", "登录尝试过于频繁，请稍后再试", 429)
        response.headers["Retry-After"] = str(retry_after)
        return response
    payload = await read_json(request)
    password = payload.get("password")
    if not isinstance(password, str) or not password:
        raise ApiError(400, "invalid_field", "请输入密码")
    if len(password) > 256:
        raise ApiError(400, "invalid_field", "密码过长")
    if not auth.verify(password):
        limiter.record_failure(key)
        await asyncio.sleep(0.3)
        raise ApiError(401, "invalid_credentials", "密码不正确")
    limiter.reset(key)
    old_sid = request.cookies.get(SESSION_COOKIE)
    auth.revoke_session(old_sid)
    sid = auth.create_session()
    response = ok(
        {"authenticated": True, "password_is_temporary": auth.password_is_temporary}
    )
    _set_session_cookie(response, request, sid)
    return response


async def auth_logout(request: web.Request) -> web.Response:
    auth = _auth(request)
    auth.revoke_session(request.get(SESSION_ID_KEY))
    response = ok({"authenticated": False})
    response.del_cookie(SESSION_COOKIE, path="/")
    return response


async def auth_change_password(request: web.Request) -> web.Response:
    auth = _auth(request)
    runtime = _runtime(request)
    payload = await read_json(request)
    old_password = payload.get("old_password")
    new_password = payload.get("new_password")
    if old_password is not None and not isinstance(old_password, str):
        raise ApiError(400, "invalid_field", "old_password 格式无效")
    if not isinstance(new_password, str):
        raise ApiError(400, "invalid_field", "new_password 格式无效")
    try:
        auth.change_password(old_password, new_password)
    except PasswordError as exc:
        raise ApiError(400, "weak_password", str(exc)) from exc
    async with runtime._lock:
        web_cfg = dict(runtime.config.web or {})
        web_cfg["password_hash"] = auth.password_hash
        runtime.config.web = web_cfg
        try:
            runtime.store.save_config(runtime.config)
        except Exception as exc:
            raise ApiError(
                500, "save_failed", f"保存失败：{runtime._error_message(exc)}"
            ) from exc
    auth.revoke_other_sessions(request.get(SESSION_ID_KEY))
    runtime.events.publish("password_changed", {})
    return ok({"changed": True})


async def status(request: web.Request) -> web.Response:
    return ok(_runtime(request).status())


async def get_config(request: web.Request) -> web.Response:
    return ok(_runtime(request).config_public())


async def patch_config(request: web.Request) -> web.Response:
    payload = await read_json(request)
    result = await _runtime(request).apply_patch(payload)
    return ok(result)


async def providers_list(request: web.Request) -> web.Response:
    return ok(_runtime(request).providers_public())


async def provider_create(request: web.Request) -> web.Response:
    payload = await read_json(request)
    profile = await _runtime(request).create_profile(payload)
    return ok(profile, status=201)


async def provider_update(request: web.Request) -> web.Response:
    payload = await read_json(request)
    profile = await _runtime(request).update_profile(
        request.match_info["profile_id"], payload
    )
    return ok(profile)


async def provider_delete(request: web.Request) -> web.Response:
    result = await _runtime(request).delete_profile(request.match_info["profile_id"])
    return ok(result)


async def provider_reorder(request: web.Request) -> web.Response:
    payload = await read_json(request)
    result = await _runtime(request).reorder_profiles(payload)
    return ok(result)


async def provider_activate(request: web.Request) -> web.Response:
    result = await _runtime(request).activate_profile(request.match_info["profile_id"])
    return ok(result)


async def provider_pin(request: web.Request) -> web.Response:
    result = await _runtime(request).pin_profile(request.match_info["profile_id"])
    return ok(result)


async def provider_test(request: web.Request) -> web.Response:
    payload = await read_json(request)
    result = await _runtime(request).test_profile(payload)
    return ok(result)


async def runtime_pause(request: web.Request) -> web.Response:
    return ok(await _runtime(request).pause())


async def runtime_resume(request: web.Request) -> web.Response:
    return ok(await _runtime(request).resume())


async def runtime_reload(request: web.Request) -> web.Response:
    return ok(await _runtime(request).reload_from_disk())


async def manual_ask(request: web.Request) -> web.Response:
    payload = await read_json(request)
    speak = payload.get("speak", False)
    if not isinstance(speak, bool):
        raise ApiError(400, "invalid_field", "speak 必须是布尔值")
    result = await _runtime(request).ask(payload.get("query"), speak=speak)
    return ok(result)


async def tts_say(request: web.Request) -> web.Response:
    payload = await read_json(request)
    result = await _runtime(request).say(payload.get("text"))
    return ok(result)


async def account_qr_state(request: web.Request) -> web.Response:
    return ok(await _runtime(request).qr_login_state())


async def account_qr_start(request: web.Request) -> web.Response:
    return ok(await _runtime(request).start_qr_login())


async def account_qr_cancel(request: web.Request) -> web.Response:
    return ok(await _runtime(request).cancel_qr_login())


async def account_refresh(request: web.Request) -> web.Response:
    return ok(await _runtime(request).refresh_login(manual=True))


async def account_logout(request: web.Request) -> web.Response:
    return ok(await _runtime(request).logout_mi_account())


async def session_get(request: web.Request) -> web.Response:
    runtime = _runtime(request)
    bot = runtime.miboy
    history = []
    chatbot = getattr(bot, "__dict__", {}).get("chatbot")
    if chatbot is not None:
        for message in getattr(chatbot, "history", []) or []:
            if isinstance(message, dict):
                history.append(
                    {
                        "role": message.get("role", ""),
                        "content": str(message.get("content", ""))[:2000],
                    }
                )
            else:
                history.append(
                    {
                        "role": getattr(message, "role", ""),
                        "content": str(getattr(message, "content", ""))[:2000],
                    }
                )
    return ok({"recent": runtime.recent_qa(), "history": history})


async def session_delete(request: web.Request) -> web.Response:
    result = await _runtime(request).clear_session()
    return ok(result)


async def events(request: web.Request) -> web.StreamResponse:
    runtime = _runtime(request)
    response = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
    await response.prepare(request)
    queue = runtime.events.subscribe()
    try:
        initial = {
            "type": "logs",
            "data": {"logs": runtime.logs_snapshot()},
            "ts": time.time(),
        }
        await response.write(
            f"data: {json.dumps(initial, ensure_ascii=False)}\n\n".encode("utf-8")
        )
        while True:
            try:
                payload = await asyncio.wait_for(queue.get(), timeout=15)
                await response.write(
                    f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode(
                        "utf-8"
                    )
                )
            except asyncio.TimeoutError:
                await response.write(b": ping\n\n")
    except (
        asyncio.CancelledError,
        ConnectionResetError,
        BrokenPipeError,
        RuntimeError,
    ):
        pass
    finally:
        runtime.events.unsubscribe(queue)
    return response


async def backup_export(request: web.Request) -> web.Response:
    return ok(_runtime(request).export_sanitized())


async def backup_import(request: web.Request) -> web.Response:
    payload = await read_json(request)
    return ok(await _runtime(request).import_config(payload))


async def backup_restore(request: web.Request) -> web.Response:
    return ok(await _runtime(request).restore_backup())


async def devices(request: web.Request) -> web.Response:
    return ok(await _runtime(request).list_devices())


async def index(_: web.Request) -> web.StreamResponse:
    raise web.HTTPFound("/static/index.html")


async def favicon(_: web.Request) -> web.Response:
    return web.Response(status=204)


def setup_routes(app: web.Application) -> None:
    app.router.add_get("/", index)
    app.router.add_get("/favicon.ico", favicon)

    # Authentication (public subset is enforced in middleware)
    app.router.add_get("/api/auth/status", auth_status)
    app.router.add_post("/api/auth/login", auth_login)
    app.router.add_post("/api/auth/logout", auth_logout)
    app.router.add_post("/api/auth/password", auth_change_password)

    # Runtime & configuration
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/config", get_config)
    app.router.add_patch("/api/config", patch_config)
    app.router.add_post("/api/runtime/pause", runtime_pause)
    app.router.add_post("/api/runtime/resume", runtime_resume)
    app.router.add_post("/api/runtime/reload", runtime_reload)
    app.router.add_post("/api/ask", manual_ask)
    app.router.add_post("/api/tts/say", tts_say)
    app.router.add_get("/api/account/qr", account_qr_state)
    app.router.add_post("/api/account/qr", account_qr_start)
    app.router.add_delete("/api/account/qr", account_qr_cancel)
    app.router.add_post("/api/account/refresh", account_refresh)
    app.router.add_post("/api/account/logout", account_logout)
    app.router.add_get("/api/session", session_get)
    app.router.add_delete("/api/session", session_delete)
    app.router.add_get("/api/events", events)
    app.router.add_get("/api/backup/export", backup_export)
    app.router.add_post("/api/backup/import", backup_import)
    app.router.add_post("/api/backup/restore", backup_restore)
    app.router.add_get("/api/devices", devices)

    # Model profiles
    app.router.add_get("/api/providers", providers_list)
    app.router.add_post("/api/providers", provider_create)
    app.router.add_post("/api/providers/test", provider_test)
    app.router.add_post("/api/providers/reorder", provider_reorder)
    app.router.add_put("/api/providers/{profile_id}", provider_update)
    app.router.add_delete("/api/providers/{profile_id}", provider_delete)
    app.router.add_post("/api/providers/{profile_id}/activate", provider_activate)
    app.router.add_post("/api/providers/{profile_id}/pin", provider_pin)
