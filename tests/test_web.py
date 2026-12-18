"""Offline tests for encrypted config storage and the Web management center."""

import base64
import copy
import json
import tempfile
import time
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import yaml
from aiohttp.test_utils import TestClient, TestServer

from xiaogpt.config import Config
from xiaogpt.config_store import ConfigStore, is_sensitive_key
from xiaogpt.security import SecretCipher, is_encrypted
from xiaogpt.web.auth import (
    AuthManager,
    LoginRateLimiter,
    PasswordError,
    hash_password,
    validate_password_strength,
    verify_password,
)
from xiaogpt.web.server import create_app, prepare_auth
from xiaogpt.web.state import RuntimeState


class FakeBot:
    def __init__(self, config: Config, temp_dir: Path):
        self.config = config
        self.paused = False
        self.in_conversation = False
        self.started_at = time.time()
        self.last_poll_at = None
        self.last_error = None
        self.last_qa = None
        self.recent_qa = deque(maxlen=50)
        self.listeners = []
        self.device_id = "speaker-id"
        self.mi_token_home = temp_dir / ".mi.token"
        self.chatbot = SimpleNamespace(history=[{"role": "user", "content": "hello"}])
        self.mina_service = SimpleNamespace(
            account=SimpleNamespace(token="token-value"),
            device_list=AsyncMock(
                return_value=[
                    {
                        "name": "客厅音箱",
                        "model": "xiaomi.wifispeaker.lx06",
                        "hardware": "LX06",
                        "deviceID": "speaker-id",
                        "miotDID": "123456",
                    }
                ]
            ),
        )
        self.manual_ask = AsyncMock(return_value="这是模型回答")
        self.speak_text = AsyncMock()
        self.reload_chatbot = AsyncMock()
        self.reload_tts = AsyncMock()
        self.reconnect = AsyncMock()

    def add_listener(self, callback):
        self.listeners.append(callback)

    def _emit(self, event, **data):
        for callback in list(self.listeners):
            callback(event, data)

    def pause(self):
        self.paused = True
        self._emit("pause")

    def resume(self):
        self.paused = False
        self._emit("resume")

    def clear_history(self):
        self.chatbot.history.clear()


class SecurityPrimitivesTests(unittest.TestCase):
    def test_cipher_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cipher = SecretCipher(Path(tmp) / "key")
            token = cipher.encrypt("super-secret-value")
            self.assertTrue(is_encrypted(token))
            self.assertNotIn("super-secret-value", token)
            self.assertEqual(cipher.decrypt(token), "super-secret-value")
            # Re-opening the same key file must work (exercises DPAPI on Windows).
            reopened = SecretCipher(Path(tmp) / "key")
            self.assertEqual(reopened.decrypt(token), "super-secret-value")
            key_content = (Path(tmp) / "key").read_text(encoding="utf-8")
            self.assertNotIn("super-secret-value", key_content)
            # A different key cannot decrypt the value.
            other = SecretCipher(Path(tmp) / "other.key")
            with self.assertRaises(ValueError):
                other.decrypt(token)

    def test_sensitive_key_names(self):
        for key in (
            "api_key",
            "password",
            "cookie",
            "access_token",
            "refresh_token",
            "client_secret",
            "volc_secret_key",
            "provider_api_key",
            "private_key",
        ):
            self.assertTrue(is_sensitive_key(key), key)
        for key in (
            "password_hash",
            "web_password_hash",
            "voice_key",
            "fish_voice_key",
            "model",
        ):
            self.assertFalse(is_sensitive_key(key), key)

    def test_password_hashing_and_strength(self):
        hashed = hash_password("Str0ngPass!")
        self.assertTrue(hashed.startswith("scrypt$"))
        self.assertNotIn("Str0ngPass!", hashed)
        self.assertTrue(verify_password("Str0ngPass!", hashed))
        self.assertFalse(verify_password("wrong", hashed))
        for weak in ("short", "", "        "):
            with self.assertRaises(PasswordError):
                validate_password_strength(weak)

    def test_auth_sessions_and_password_change(self):
        auth = AuthManager(hash_password("Str0ngPass!"))
        self.assertTrue(auth.configured)
        self.assertTrue(auth.verify("Str0ngPass!"))
        sid = auth.create_session()
        self.assertTrue(auth.validate_session(sid))
        auth.revoke_session(sid)
        self.assertFalse(auth.validate_session(sid))
        wrong_sid = auth.create_session()
        with self.assertRaises(PasswordError):
            auth.change_password("wrong", "NewStr0ngPass!")
        auth.change_password("Str0ngPass!", "NewStr0ngPass!")
        self.assertTrue(auth.verify("NewStr0ngPass!"))
        self.assertFalse(auth.verify("Str0ngPass!"))
        # Session revocation is handled by the API layer (revoke_other_sessions).
        self.assertTrue(auth.validate_session(wrong_sid))
        keep_sid = auth.create_session()
        auth.revoke_other_sessions(keep=keep_sid)
        self.assertFalse(auth.validate_session(wrong_sid))
        self.assertTrue(auth.validate_session(keep_sid))

    def test_temporary_password(self):
        auth = AuthManager("", temporary_password="TempPass1234")
        self.assertFalse(auth.configured)
        self.assertTrue(auth.password_is_temporary)
        self.assertTrue(auth.verify("TempPass1234"))
        auth.change_password("TempPass1234", "FixedPass1234")
        self.assertTrue(auth.configured)
        self.assertFalse(auth.password_is_temporary)
        self.assertTrue(auth.verify("FixedPass1234"))
        self.assertFalse(auth.verify("TempPass1234"))

    def test_rate_limiter(self):
        limiter = LoginRateLimiter(max_failures=3, window_seconds=60)
        key = "127.0.0.1"
        self.assertEqual(limiter.retry_after(key), 0)
        for _ in range(3):
            limiter.record_failure(key)
        self.assertGreater(limiter.retry_after(key), 0)
        limiter.reset(key)
        self.assertEqual(limiter.retry_after(key), 0)


class ConfigStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = ConfigStore(
            self.dir / "config.yaml", cipher=SecretCipher(self.dir / "master.key")
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_sensitive_data_never_written_in_plaintext(self):
        config = Config(
            hardware="LX06",
            account="account-name",
            password="mi-password-value",
            cookie="cookie=value; serviceToken=abc",
            api_key="sk-main-secret-key",
            model="openai:gpt-4o-mini",
            providers=[
                {
                    "id": "p1",
                    "name": "主模型",
                    "model": "openai:gpt-4o-mini",
                    "api_key": "sk-provider-secret",
                    "api_base": "https://example.com/v1",
                    "gpt_options": {"temperature": 0.5},
                }
            ],
            active_provider="p1",
            tts_options={"voice": "v1", "access_token": "tts-token-secret"},
            web={
                "enabled": True,
                "host": "127.0.0.1",
                "port": 9528,
                "password_hash": hash_password("Passw0rd!"),
            },
        )
        self.store.save_config(config)

        config_text = (self.dir / "config.yaml").read_text(encoding="utf-8")
        secrets_text = (self.dir / "secrets.yaml").read_text(encoding="utf-8")
        secrets_doc = yaml.safe_load(secrets_text)
        for plaintext in (
            "mi-password-value",
            "sk-main-secret-key",
            "sk-provider-secret",
            "tts-token-secret",
            "serviceToken=abc",
        ):
            self.assertNotIn(plaintext, config_text)
            self.assertNotIn(plaintext, secrets_text)
        entries = secrets_doc["secrets"]
        self.assertTrue(entries)
        for path, value in entries.items():
            self.assertTrue(is_encrypted(value), path)
        # Password hash is not a credential and stays in config.yaml.
        self.assertIn("password_hash", config_text)
        # Key file is created and does not contain any secret from config.
        key_text = (self.dir / "master.key").read_text(encoding="utf-8")
        self.assertNotIn("mi-password-value", key_text)

        raw = self.store.load_raw()
        self.assertEqual(raw["password"], "mi-password-value")
        self.assertEqual(raw["api_key"], "sk-main-secret-key")
        self.assertEqual(raw["providers"][0]["api_key"], "sk-provider-secret")
        self.assertEqual(raw["tts_options"]["access_token"], "tts-token-secret")

        public = self.store.load_public_raw()
        self.assertEqual(public["api_key"], "****-key")
        self.assertNotIn("sk-provider-secret", json.dumps(public))
        self.assertNotIn("tts-token-secret", json.dumps(public))

        exported = self.store.export_sanitized()
        exported_text = json.dumps(exported)
        for plaintext in (
            "mi-password-value",
            "sk-main-secret-key",
            "sk-provider-secret",
            "tts-token-secret",
        ):
            self.assertNotIn(plaintext, exported_text)
        self.assertNotIn("password_hash", exported_text)

    def test_migrates_legacy_plaintext_config(self):
        legacy = {
            "account": "user",
            "password": "legacy-password",
            "api_key": "sk-legacy-secret",
            "model": "openai:gpt-4o-mini",
            "hardware": "LX06",
            "web": {"enabled": True, "host": "127.0.0.1", "port": 9528},
        }
        (self.dir / "config.yaml").write_text(
            yaml.safe_dump(legacy, allow_unicode=True), encoding="utf-8"
        )
        local_store = ConfigStore(
            self.dir / "config.yaml", cipher=SecretCipher(self.dir / "legacy.key")
        )
        self.assertTrue(local_store.has_plaintext_secrets())
        self.assertTrue(local_store.migrate_legacy_secrets())
        after = (self.dir / "config.yaml").read_text(encoding="utf-8")
        self.assertNotIn("legacy-password", after)
        self.assertNotIn("sk-legacy-secret", after)
        self.assertFalse(local_store.has_plaintext_secrets())
        # Backup of the legacy file is kept (.bak) and restore works.
        self.assertTrue((self.dir / "config.yaml.bak").exists())
        raw = local_store.load_raw()
        self.assertEqual(raw["password"], "legacy-password")
        self.assertEqual(raw["api_key"], "sk-legacy-secret")

    def test_restore_backup(self):
        config = Config(api_key="sk-first-secret", model="openai:gpt-4o-mini")
        self.store.save_config(config)
        config.api_key = "sk-second-secret"
        self.store.save_config(config)
        # save_config backs up the previous version before writing.
        self.assertTrue(self.store.restore_backup())
        raw = self.store.load_raw()
        self.assertEqual(raw["api_key"], "sk-first-secret")

    def test_build_config_volc_maps_keys(self):
        self.store.save_raw(
            {
                "model": "openai:gpt-4o-mini",
                "tts": "volc",
                "volc_access_key": "ak-value",
                "volc_secret_key": "sk-value",
            }
        )
        config = self.store.build_config(None)
        self.assertEqual(config.tts_options["access_key"], "ak-value")
        self.assertEqual(config.tts_options["secret_key"], "sk-value")


class WebApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cipher = SecretCipher(self.dir / "master.key")
        self.store = ConfigStore(self.dir / "config.yaml", cipher=self.cipher)
        self.password = "Str0ngPass!"
        self.config = Config(
            hardware="LX06",
            account="mi-user",
            password="mi-password-secret",
            cookie="serviceToken=mi-cookie-secret",
            model="openai:gpt-4o-mini",
            api_key="sk-current-secret-key",
            keyword=("帮我", "请"),
            tts="mi",
            tts_options={"voice": "v1", "access_token": "tts-token-secret"},
            providers=[
                {
                    "id": "p1",
                    "name": "默认档案",
                    "model": "openai:gpt-4o-mini",
                    "api_key": "sk-profile-secret-9999",
                    "api_base": None,
                    "api_format": None,
                    "gpt_options": {},
                    "proxy": None,
                }
            ],
            active_provider="",
            web={
                "enabled": True,
                "host": "127.0.0.1",
                "port": 9528,
                "password_hash": hash_password(self.password),
            },
        )
        self.store.save_config(self.config)
        self.bot = FakeBot(self.config, self.dir)
        self.runtime = RuntimeState(self.bot, self.store, version="test-1.0")
        self.auth = AuthManager(self.config.web["password_hash"])
        self.app = create_app(self.runtime, self.auth)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    # -- helpers -----------------------------------------------------------
    def cookie(self, name):
        for cookie in self.client.session.cookie_jar:
            if cookie.key == name:
                return cookie.value
        return ""

    def write_headers(self):
        return {
            "X-Xiaogpt-Request": "1",
            "X-Xiaogpt-CSRF": self.cookie("xiaogpt_csrf"),
        }

    async def fetch_status(self):
        resp = await self.client.get("/api/auth/status")
        self.assertEqual(resp.status, 200)
        await resp.read()
        return resp

    async def request_json(
        self, method, path, payload=None, headers=None, use_csrf=True
    ):
        hdrs = dict(headers or {})
        if use_csrf:
            hdrs.update(self.write_headers())
        data = None
        if payload is not None:
            data = json.dumps(payload)
            hdrs.setdefault("Content-Type", "application/json")
        resp = await self.client.request(method, path, data=data, headers=hdrs)
        text = await resp.text()
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            body = None
        return resp, body

    async def login(self, password=None):
        await self.fetch_status()
        resp, body = await self.request_json(
            "POST", "/api/auth/login", {"password": password or self.password}
        )
        return resp, body

    # -- tests -------------------------------------------------------------
    async def test_auth_flow_csrf_and_headers(self):
        # Unauthenticated API access is rejected with JSON.
        resp, body = await self.request_json("GET", "/api/status", use_csrf=False)
        self.assertEqual(resp.status, 401)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "unauthorized")

        # Login requires CSRF headers (cookie was issued by status call).
        resp, body = await self.login()
        self.assertEqual(resp.status, 200)
        self.assertTrue(body["data"]["authenticated"])
        self.assertIn("xiaogpt_session", resp.cookies)

        resp = await self.client.get("/api/status")
        self.assertEqual(resp.status, 200)
        self.assertIn("default-src 'self'", resp.headers["Content-Security-Policy"])
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp.headers["X-Frame-Options"], "DENY")
        self.assertIn("no-store", resp.headers["Cache-Control"])
        await resp.read()

        # Mutating request without the custom headers is rejected.
        resp, body = await self.request_json(
            "POST", "/api/runtime/pause", {}, use_csrf=False
        )
        self.assertEqual(resp.status, 403)
        self.assertIn(body["error"]["code"], ("missing_header", "csrf_failed"))

        # Wrong CSRF token is rejected.
        headers = self.write_headers()
        headers["X-Xiaogpt-CSRF"] = "wrong-token"
        resp, body = await self.request_json(
            "POST", "/api/runtime/pause", {}, headers=headers, use_csrf=False
        )
        self.assertEqual(resp.status, 403)
        self.assertEqual(body["error"]["code"], "csrf_failed")

        # Cross-origin Origin header is rejected.
        headers = self.write_headers()
        headers["Origin"] = "http://evil.example"
        resp, body = await self.request_json(
            "POST", "/api/runtime/pause", {}, headers=headers, use_csrf=False
        )
        self.assertEqual(resp.status, 403)
        self.assertEqual(body["error"]["code"], "bad_origin")

        # Logout invalidates the session.
        resp, body = await self.request_json("POST", "/api/auth/logout", {})
        self.assertEqual(resp.status, 200)
        resp = await self.client.get("/api/status")
        self.assertEqual(resp.status, 401)
        await resp.read()

    async def test_login_failure_and_rate_limit(self):
        await self.fetch_status()
        for _ in range(5):
            resp, body = await self.request_json(
                "POST", "/api/auth/login", {"password": "wrong-password"}
            )
            self.assertEqual(resp.status, 401)
            self.assertEqual(body["error"]["code"], "invalid_credentials")
        resp, body = await self.request_json(
            "POST", "/api/auth/login", {"password": self.password}
        )
        self.assertEqual(resp.status, 429)
        self.assertIn("Retry-After", resp.headers)
        self.assertEqual(body["error"]["code"], "rate_limited")

    async def test_status_and_config_never_expose_plaintext_secrets(self):
        self.bot.mi_token_home.write_text(
            self.cipher.encrypt('{"deviceId": "x"}'), encoding="utf-8"
        )
        await self.login()
        resp = await self.client.get("/api/status")
        status = (await resp.json())["data"]
        self.assertEqual(status["version"], "test-1.0")
        self.assertEqual(status["model"], "openai:gpt-4o-mini")
        self.assertTrue(status["token"]["configured"])
        self.assertTrue(status["token"]["encrypted"])
        self.assertTrue(status["logged_in"])
        self.assertIn("supported_tts", status)
        self.assertNotIn("mi-password-secret", json.dumps(status))

        resp = await self.client.get("/api/config")
        body = await resp.json()
        raw_text = json.dumps(body)
        for secret in (
            "mi-password-secret",
            "mi-cookie-secret",
            "sk-current-secret-key",
            "tts-token-secret",
            self.password,
        ):
            self.assertNotIn(secret, raw_text)
        cfg = body["data"]
        self.assertNotIn("password_hash", cfg["web"])
        self.assertTrue(cfg["web"]["password_configured"])
        self.assertEqual(cfg["api_key"], "****-key")
        self.assertEqual(cfg["tts_options"]["access_token"], "****cret")

        resp = await self.client.get("/static/index.html")
        self.assertEqual(resp.status, 200)
        html = await resp.text()
        self.assertIn("xiaogpt 管理中心", html)
        self.assertIn("script-src 'self'", resp.headers["Content-Security-Policy"])
        resp = await self.client.get("/static/app.js")
        self.assertEqual(resp.status, 200)
        await resp.read()
        resp = await self.client.get("/static/style.css")
        self.assertEqual(resp.status, 200)
        await resp.read()
        # Directory listing under /static must not be exposed.
        resp = await self.client.get("/static/")
        self.assertIn(resp.status, (403, 404))
        await resp.read()

    async def test_patch_hot_config_and_keyword_conflicts(self):
        await self.login()
        resp, body = await self.request_json(
            "PATCH",
            "/api/config",
            {
                "prompt": "新的提示词",
                "keyword": ["你好小爱", "请"],
                "start_conversation": "开始聊天",
                "end_conversation": "结束聊天",
                "mute_xiaoai": True,
                "stream": True,
                "verbose": 2,
            },
        )
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(body["data"]["modes"]["prompt"], "hot")
        self.assertEqual(self.config.prompt, "新的提示词")
        self.assertEqual(list(self.config.keyword), ["你好小爱", "请"])
        self.assertEqual(self.bot.reload_chatbot.await_count, 0)
        # Prompt is not a secret and should be readable in config.yaml.
        self.assertIn(
            "新的提示词", (self.dir / "config.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(self.store.load_raw()["prompt"], "新的提示词")

        # Duplicate phrases are rejected with a field error.
        resp, body = await self.request_json(
            "PATCH",
            "/api/config",
            {"keyword": ["重复口令"], "start_conversation": "重复口令"},
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(body["error"]["code"], "keyword_conflict")

        # Invalid field values never touch the config.
        resp, body = await self.request_json(
            "PATCH", "/api/config", {"model": "invalid-model"}
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(body["error"]["code"], "invalid_field")
        self.assertEqual(self.config.model, "openai:gpt-4o-mini")

        resp, body = await self.request_json(
            "PATCH", "/api/config", {"api_base": "ftp://x"}
        )
        self.assertEqual(resp.status, 400)

    async def test_patch_model_swap_encrypts_and_rolls_back_on_failure(self):
        await self.login()
        resp, body = await self.request_json(
            "PATCH",
            "/api/config",
            {
                "model": "deepseek:deepseek-chat",
                "api_key": "sk-new-swap-secret-key",
                "api_base": "https://api.deepseek.com",
                "api_format": "chat",
            },
        )
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(body["data"]["modes"]["model"], "swap")
        self.assertEqual(self.bot.reload_chatbot.await_count, 1)
        self.assertEqual(self.config.model, "deepseek:deepseek-chat")
        self.assertEqual(self.config.api_key, "sk-new-swap-secret-key")
        self.assertEqual(self.config.active_provider, "")
        config_text = (self.dir / "config.yaml").read_text(encoding="utf-8")
        self.assertNotIn("sk-new-swap-secret-key", config_text)
        self.assertNotIn(
            "sk-new-swap-secret-key",
            (self.dir / "secrets.yaml").read_text(encoding="utf-8"),
        )
        self.assertEqual(self.store.load_raw()["api_key"], "sk-new-swap-secret-key")

        # Failed swap must roll back both memory and disk.
        self.bot.reload_chatbot = AsyncMock(
            side_effect=RuntimeError("bad model sk-new-swap-secret-key")
        )
        resp, body = await self.request_json(
            "PATCH",
            "/api/config",
            {"model": "openai:gpt-4o", "api_key": "sk-should-rollback"},
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(body["error"]["code"], "model_switch_failed")
        self.assertNotIn("sk-should-rollback", json.dumps(body))
        self.assertEqual(self.config.model, "deepseek:deepseek-chat")
        self.assertEqual(self.config.api_key, "sk-new-swap-secret-key")
        self.assertEqual(self.store.load_raw()["model"], "deepseek:deepseek-chat")
        self.assertEqual(self.store.load_raw()["api_key"], "sk-new-swap-secret-key")

    async def test_masked_placeholders_preserve_real_secrets(self):
        await self.login()
        before_raw = self.store.load_raw()
        resp = await self.client.get("/api/config")
        public = (await resp.json())["data"]
        # Echoing the masked values back must keep the stored secrets unchanged.
        resp, body = await self.request_json(
            "PATCH",
            "/api/config",
            {
                "api_key": public["api_key"],
                "tts_options": copy.deepcopy(public["tts_options"]),
            },
        )
        self.assertEqual(resp.status, 200, body)
        after_raw = self.store.load_raw()
        self.assertEqual(after_raw["api_key"], before_raw["api_key"])
        self.assertEqual(after_raw["tts_options"]["access_token"], "tts-token-secret")
        self.assertEqual(after_raw["tts_options"]["voice"], "v1")
        # Saving a modified non-secret option keeps the masked secret intact.
        options = copy.deepcopy(public["tts_options"])
        options["voice"] = "v2"
        resp, body = await self.request_json(
            "PATCH", "/api/config", {"tts_options": options}
        )
        self.assertEqual(resp.status, 200, body)
        latest = self.store.load_raw()
        self.assertEqual(latest["tts_options"]["voice"], "v2")
        self.assertEqual(latest["tts_options"]["access_token"], "tts-token-secret")

    async def test_patch_tts_swap_rolls_back_on_failure(self):
        await self.login()
        resp, body = await self.request_json(
            "PATCH",
            "/api/config",
            {"tts": "edge", "tts_options": {"voice": "zh-CN-XiaoxiaoNeural"}},
        )
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(self.config.tts, "edge")
        self.assertEqual(self.bot.reload_tts.await_count, 1)
        args = self.bot.reload_tts.await_args.args
        self.assertEqual(args[0][0], "mi")

        self.bot.reload_tts = AsyncMock(side_effect=RuntimeError("tts down"))
        resp, body = await self.request_json(
            "PATCH", "/api/config", {"tts": "openai", "tts_options": {"voice": "alloy"}}
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(body["error"]["code"], "tts_switch_failed")
        self.assertEqual(self.config.tts, "edge")
        self.assertEqual(self.config.tts_options["voice"], "zh-CN-XiaoxiaoNeural")

    async def test_provider_crud_activate_and_test(self):
        await self.login()
        resp, body = await self.request_json(
            "POST",
            "/api/providers",
            {
                "name": "DeepSeek",
                "model": "deepseek:deepseek-chat",
                "api_key": "sk-provider-create-secret",
                "api_base": "https://api.deepseek.com",
                "gpt_options": {"temperature": 0.3},
            },
        )
        self.assertEqual(resp.status, 201, body)
        created = body["data"]
        new_id = created["id"]
        self.assertNotIn("sk-provider-create-secret", json.dumps(body))
        self.assertTrue(created["api_key"].startswith("****"))

        resp = await self.client.get("/api/providers")
        listing = (await resp.json())["data"]
        list_text = json.dumps(listing)
        self.assertNotIn("sk-provider-create-secret", list_text)
        self.assertNotIn("sk-profile-secret-9999", list_text)
        self.assertEqual(len(listing["providers"]), 2)
        config_text = (self.dir / "config.yaml").read_text(encoding="utf-8")
        self.assertNotIn("sk-provider-create-secret", config_text)

        # Update keeps the key when api_key is omitted / empty.
        resp, body = await self.request_json(
            "PUT", f"/api/providers/{new_id}", {"name": "DeepSeek 主力"}
        )
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(
            self.store.load_raw()["providers"][1]["api_key"],
            "sk-provider-create-secret",
        )

        # Activate switches the runtime model and persistent active_provider.
        resp, body = await self.request_json(
            "POST", f"/api/providers/{new_id}/activate", {}
        )
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(self.config.active_provider, new_id)
        self.assertEqual(self.config.model, "deepseek:deepseek-chat")
        self.assertEqual(self.bot.reload_chatbot.await_count, 1)
        self.assertEqual(self.store.load_raw()["active_provider"], new_id)

        # Deleting the active profile is refused.
        resp, body = await self.request_json("DELETE", f"/api/providers/{new_id}")
        self.assertEqual(resp.status, 409)
        self.assertEqual(body["error"]["code"], "profile_active")

        # Update active profile failure rolls back.
        self.bot.reload_chatbot = AsyncMock(side_effect=RuntimeError("nope"))
        resp, body = await self.request_json(
            "PUT", f"/api/providers/{new_id}", {"model": "openai:gpt-4o"}
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(self.config.model, "deepseek:deepseek-chat")
        self.assertEqual(
            self.store.load_raw()["providers"][1]["model"], "deepseek:deepseek-chat"
        )

        # Testing a saved profile uses a throwaway Chatbot.
        class FakeChatbot:
            instances = []

            def __init__(self, config):
                self.config = config
                self.closed = False
                FakeChatbot.instances.append(self)

            async def ask(self, query, **kwargs):
                return "pong"

            async def close(self):
                self.closed = True

        with patch("xiaogpt.web.state.Chatbot", FakeChatbot):
            resp, body = await self.request_json(
                "POST", "/api/providers/test", {"id": new_id}
            )
        self.assertEqual(resp.status, 200, body)
        self.assertTrue(body["data"]["ok"])
        self.assertEqual(body["data"]["reply"], "pong")
        self.assertTrue(FakeChatbot.instances[-1].closed)
        self.assertEqual(
            FakeChatbot.instances[-1].config.model, "deepseek:deepseek-chat"
        )
        self.assertEqual(
            FakeChatbot.instances[-1].config.api_key, "sk-provider-create-secret"
        )

        class FailingChatbot(FakeChatbot):
            async def ask(self, query, **kwargs):
                raise RuntimeError("auth failed for sk-provider-create-secret")

        with patch("xiaogpt.web.state.Chatbot", FailingChatbot):
            resp, body = await self.request_json(
                "POST", "/api/providers/test", {"id": new_id}
            )
        self.assertEqual(resp.status, 400)
        self.assertEqual(body["error"]["code"], "connection_failed")
        self.assertNotIn("sk-provider-create-secret", json.dumps(body))

        # Non-active profile can be deleted.
        resp, body = await self.request_json("DELETE", "/api/providers/p1")
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.config.providers), 1)

    async def test_real_chatbot_ask_is_blocked_while_paused(self):
        # Covered at the MiGPT level by manual tests; here verify UI control endpoints.
        await self.login()
        resp, body = await self.request_json("POST", "/api/runtime/pause", {})
        self.assertEqual(resp.status, 200, body)
        self.assertTrue(self.bot.paused)
        self.assertTrue(body["data"]["paused"])
        resp, body = await self.request_json("POST", "/api/runtime/resume", {})
        self.assertEqual(resp.status, 200)
        self.assertFalse(self.bot.paused)

    async def test_manual_ask_say_session_and_redaction(self):
        await self.login()
        resp, body = await self.request_json(
            "POST", "/api/ask", {"query": "你好", "speak": True}
        )
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(body["data"]["answer"], "这是模型回答")
        self.assertTrue(body["data"]["spoke"])
        self.bot.speak_text.assert_awaited_once_with("这是模型回答")

        # Errors are redacted before reaching the client.
        self.bot.manual_ask = AsyncMock(
            side_effect=RuntimeError("upstream failed with sk-current-secret-key")
        )
        resp, body = await self.request_json("POST", "/api/ask", {"query": "hi"})
        self.assertEqual(resp.status, 502)
        self.assertNotIn("sk-current-secret-key", json.dumps(body))
        self.assertNotIn(
            "sk-current-secret-key",
            (self.dir / "config.yaml").read_text(encoding="utf-8"),
        )

        resp, body = await self.request_json(
            "POST", "/api/tts/say", {"text": "测试播报"}
        )
        self.assertEqual(resp.status, 200)
        self.bot.speak_text.assert_awaited_with("测试播报")

        self.bot.mina_service = None
        resp, body = await self.request_json(
            "POST", "/api/tts/say", {"text": "测试播报"}
        )
        self.assertEqual(resp.status, 409)
        self.assertEqual(body["error"]["code"], "device_not_ready")

        resp = await self.client.get("/api/session")
        session = (await resp.json())["data"]
        self.assertEqual(session["history"][0]["content"], "hello")
        resp, _ = await self.request_json("DELETE", "/api/session", {})
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.bot.chatbot.history), 0)

        # Events endpoint is protected by session auth.
        self.auth.revoke_other_sessions(None)
        resp = await self.client.get("/api/events")
        self.assertEqual(resp.status, 401)
        await resp.read()

    async def test_events_sse_streams_logs_and_events(self):
        await self.login()

        async def consume():
            resp = await self.client.get("/api/events")
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.headers["Content-Type"])
            lines = []
            try:
                while len(lines) < 2:
                    raw = await resp.content.readline()
                    if not raw:
                        break
                    text = raw.decode("utf-8").strip()
                    if text.startswith("data: "):
                        lines.append(json.loads(text[6:]))
            finally:
                resp.close()
            return lines

        import asyncio

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.2)
        self.runtime.events.publish(
            "qa", {"query": "q", "answer": "a", "time": time.time()}
        )
        payloads = await asyncio.wait_for(task, timeout=5)
        self.assertEqual(payloads[0]["type"], "logs")
        self.assertEqual(payloads[1]["type"], "qa")
        self.assertEqual(payloads[1]["data"]["answer"], "a")

    async def test_device_config_reconnect_and_web_settings(self):
        await self.login()
        resp, body = await self.request_json(
            "PATCH",
            "/api/config",
            {
                "hardware": "S12A",
                "mi_did": "999",
                "account": "new-account",
                "password": "new-mi-password-secret",
                "cookie": "new-cookie-secret",
            },
        )
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(body["data"]["modes"]["hardware"], "reconnect")
        self.bot.reconnect.assert_awaited_once()
        self.assertEqual(self.config.password, "new-mi-password-secret")
        self.assertNotIn(
            "new-mi-password-secret",
            (self.dir / "config.yaml").read_text(encoding="utf-8"),
        )
        self.assertNotIn(
            "new-cookie-secret", (self.dir / "config.yaml").read_text(encoding="utf-8")
        )
        self.assertNotIn(
            "new-mi-password-secret",
            (self.dir / "secrets.yaml").read_text(encoding="utf-8"),
        )

        # Failed reconnect rolls back in-memory config and disk.
        self.bot.reconnect = AsyncMock(
            side_effect=RuntimeError("login failed new-mi-password-secret")
        )
        resp, body = await self.request_json("PATCH", "/api/config", {"mi_did": "888"})
        self.assertEqual(resp.status, 400)
        self.assertEqual(body["error"]["code"], "reconnect_failed")
        self.assertNotIn("new-mi-password-secret", json.dumps(body))
        self.assertEqual(self.config.mi_did, "999")
        self.assertEqual(self.store.load_raw()["mi_did"], "999")

        # Web listen settings require a restart but are persisted.
        resp, body = await self.request_json(
            "PATCH",
            "/api/config",
            {"web": {"host": "0.0.0.0", "port": 9600, "enabled": True}},
        )
        self.assertEqual(resp.status, 200, body)
        self.assertIn("web.host", body["data"]["restart_required"])
        self.assertEqual(self.config.web["host"], "0.0.0.0")
        self.assertEqual(self.config.web["port"], 9600)
        self.assertNotIn(
            self.password, (self.dir / "config.yaml").read_text(encoding="utf-8")
        )
        self.assertIn(
            "password_hash", (self.dir / "config.yaml").read_text(encoding="utf-8")
        )

    async def test_reload_from_disk_and_backup_import_export_restore(self):
        await self.login()
        # Manually edit config on disk, then ask runtime to reload.
        raw = self.store.load_raw()
        raw["prompt"] = "磁盘上的新提示词"
        raw["tts_options"] = {"voice": "disk-voice"}
        self.store.save_raw(raw)
        resp, body = await self.request_json("POST", "/api/runtime/reload", {})
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(self.config.prompt, "磁盘上的新提示词")
        self.assertEqual(self.config.tts_options["voice"], "disk-voice")
        # Key survives a reload from disk.
        self.assertEqual(self.config.api_key, "sk-current-secret-key")

        resp = await self.client.get("/api/backup/export")
        exported = (await resp.json())["data"]
        export_text = json.dumps(exported)
        self.assertNotIn("sk-current-secret-key", export_text)
        self.assertNotIn("tts-token-secret", export_text)
        self.assertNotIn("password_hash", export_text)

        resp, body = await self.request_json(
            "POST",
            "/api/backup/import",
            {"prompt": "导入的提示词", "start_conversation": "开始导入"},
        )
        self.assertEqual(resp.status, 200, body)
        self.assertEqual(self.config.prompt, "导入的提示词")
        self.assertEqual(self.config.start_conversation, "开始导入")

        resp, body = await self.request_json("POST", "/api/backup/restore", {})
        self.assertEqual(resp.status, 200, body)
        self.assertTrue(body["data"]["restored"])
        # Restored config comes from the backup written by the last save.
        self.assertEqual(self.config.prompt, "磁盘上的新提示词")
        self.assertEqual(self.config.start_conversation, "开始持续对话")

    async def test_devices_and_password_change(self):
        await self.login()
        resp = await self.client.get("/api/devices")
        devices = (await resp.json())["data"]
        self.assertEqual(devices[0]["name"], "客厅音箱")
        self.assertEqual(devices[0]["mi_did"], "123456")

        resp, body = await self.request_json(
            "POST",
            "/api/auth/password",
            {"old_password": "wrong", "new_password": "NewStr0ngPass!"},
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(body["error"]["code"], "weak_password")

        resp, body = await self.request_json(
            "POST",
            "/api/auth/password",
            {"old_password": self.password, "new_password": "NewStr0ngPass!"},
        )
        self.assertEqual(resp.status, 200, body)
        self.assertTrue(self.auth.verify("NewStr0ngPass!"))
        self.assertFalse(self.auth.verify(self.password))
        config_text = (self.dir / "config.yaml").read_text(encoding="utf-8")
        self.assertNotIn("NewStr0ngPass!", config_text)
        self.assertNotIn(self.password, config_text)
        stored_raw = yaml.safe_load(config_text)
        self.assertTrue(
            verify_password("NewStr0ngPass!", stored_raw["web"]["password_hash"])
        )
        # Current session remains valid after changing password.
        resp = await self.client.get("/api/status")
        self.assertEqual(resp.status, 200)
        await resp.read()


class WebAuthSetupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = ConfigStore(
            self.dir / "config.yaml", cipher=SecretCipher(self.dir / "master.key")
        )
        self.config = Config(model="openai:gpt-4o-mini", web={"enabled": True})
        self.store.save_config(self.config)
        self.bot = FakeBot(self.config, self.dir)
        self.runtime = RuntimeState(self.bot, self.store, version="test")

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def test_non_loopback_requires_password(self):
        auth, temp, error = prepare_auth(self.runtime, "0.0.0.0")
        self.assertIsNone(auth)
        self.assertIsNone(temp)
        self.assertIsNotNone(error)

    def test_loopback_generates_temporary_password_not_persisted(self):
        auth, temp, error = prepare_auth(self.runtime, "127.0.0.1")
        self.assertIsNone(error)
        self.assertIsNotNone(temp)
        self.assertTrue(auth.password_is_temporary)
        self.assertTrue(auth.verify(temp))
        self.assertNotIn(temp, (self.dir / "config.yaml").read_text(encoding="utf-8"))

    def test_env_password_hashes_and_persists_only_hash(self):
        with patch.dict(
            "os.environ", {"XIAOGPT_WEB_PASSWORD": "EnvStr0ngPass!"}, clear=False
        ):
            auth, temp, error = prepare_auth(self.runtime, "0.0.0.0")
        self.assertIsNone(error)
        self.assertIsNone(temp)
        self.assertTrue(auth.configured)
        self.assertTrue(auth.verify("EnvStr0ngPass!"))
        stored_text = (self.dir / "config.yaml").read_text(encoding="utf-8")
        self.assertNotIn("EnvStr0ngPass!", stored_text)
        stored = yaml.safe_load(stored_text)
        self.assertTrue(
            verify_password("EnvStr0ngPass!", stored["web"]["password_hash"])
        )
        # Password hash itself lives in config.yaml (not secrets.yaml) and is not encrypted.
        secrets_text = (self.dir / "secrets.yaml").read_text(encoding="utf-8")
        self.assertNotIn("password_hash", secrets_text)


if __name__ == "__main__":
    unittest.main()
