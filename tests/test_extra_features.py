import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from xiaogpt.bot import apply_thinking_mode
from xiaogpt.config import normalize_thinking
from xiaogpt.mi_login import MiLoginError, ensure_xiaomi_url, parse_xiaomi_json
from xiaogpt.security import EncryptedMiTokenStore, SecretCipher


class ThinkingModeTests(unittest.TestCase):
    def test_normalize_thinking(self):
        self.assertEqual(normalize_thinking(None), "")
        self.assertEqual(normalize_thinking("default"), "")
        self.assertEqual(normalize_thinking("none"), "off")
        self.assertEqual(normalize_thinking(True), "on")
        self.assertEqual(normalize_thinking("off"), "off")
        self.assertEqual(normalize_thinking("disable"), "off")
        with self.assertRaises(ValueError):
            normalize_thinking("maybe")

    def test_openai_official_non_reasoning_is_untouched(self):
        options = {"temperature": 0.7}
        self.assertEqual(
            apply_thinking_mode(
                options, thinking="on", model="openai:gpt-4o-mini", api_base=None
            ),
            options,
        )
        self.assertEqual(
            apply_thinking_mode(
                options, thinking="off", model="openai:gpt-4o-mini", api_base=None
            ),
            options,
        )

    def test_generic_provider_reasoning_effort(self):
        self.assertEqual(
            apply_thinking_mode(
                {}, thinking="on", model="deepseek:deepseek-chat", api_base=None
            ),
            {"reasoning_effort": "medium"},
        )
        self.assertEqual(
            apply_thinking_mode(
                {"reasoning_effort": "high"},
                thinking="off",
                model="deepseek:deepseek-reasoner",
                api_base=None,
            ),
            {"reasoning_effort": "none"},
        )

    def test_dashscope_uses_enable_thinking(self):
        result = apply_thinking_mode(
            {},
            thinking="off",
            model="qwen:qwen-plus",
            api_base="https://dashscope.aliyuncs.com/compatible-mode/v1",
        )
        self.assertEqual(result, {"extra_body": {"enable_thinking": False}})
        self.assertNotIn("reasoning_effort", result)


class MiLoginHelpersTests(unittest.TestCase):
    def test_parse_prefix_and_invalid(self):
        self.assertEqual(parse_xiaomi_json('&&&START&&&{"code":0}'), {"code": 0})
        with self.assertRaises(MiLoginError):
            parse_xiaomi_json("not-json")

    def test_ensure_xiaomi_url(self):
        self.assertEqual(
            ensure_xiaomi_url("https://account.xiaomi.com/a.png"),
            "https://account.xiaomi.com/a.png",
        )
        for bad in (
            "http://account.xiaomi.com/a.png",
            "https://evil.com/a.png",
            "https://xiaomi.com.evil.com/a.png",
            "",
        ):
            with self.assertRaises(MiLoginError):
                ensure_xiaomi_url(bad)


class TokenStoreRetentionTests(unittest.TestCase):
    def test_save_none_keeps_minimal_pass_token(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cipher = SecretCipher(key_file=tmp_path / ".key")
            store = EncryptedMiTokenStore(tmp_path / ".mi.token", cipher)
            token = {
                "deviceId": "dev",
                "userId": "123",
                "passToken": "pt-value",
                "micoapi": {"ssecurity": "s", "serviceToken": "t"},
            }
            asyncio.run(store.save_token(token))
            asyncio.run(store.save_token(None))
            raw = (tmp_path / ".mi.token").read_text(encoding="utf-8")
            self.assertNotIn("pt-value", raw)
            loaded = asyncio.run(store.load_token())
            self.assertEqual(
                loaded,
                {"deviceId": "dev", "userId": "123", "passToken": "pt-value"},
            )
            asyncio.run(store.clear_token())
            self.assertFalse((tmp_path / ".mi.token").exists())


if __name__ == "__main__":
    unittest.main()
