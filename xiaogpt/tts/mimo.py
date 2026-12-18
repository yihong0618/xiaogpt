"""Xiaomi MiMo TTS (OpenAI-compatible) backend.

This is separate from the built-in ``mi`` engine: ``mi`` asks the XiaoAi
speaker itself to read text through MinaService, while ``mimo`` calls the
Xiaomi MiMo API (mimo-v2.5-tts / voicedesign / voiceclone) to synthesize an
audio file with a custom/xiaomi voice and then plays that file on the speaker.
"""

from __future__ import annotations

import asyncio
import base64
import io
import tempfile
import wave
from pathlib import Path
from typing import AsyncIterator

import aiohttp
from miservice import MiNAService

from xiaogpt.config import Config
from xiaogpt.tts.base import TTS, logger
from xiaogpt.tts.file import TetosFileTTS
from xiaogpt.utils import calculate_tts_elapse

DEFAULT_MIMO_API_BASE = "https://api.xiaomimimo.com/v1/chat/completions"
DEFAULT_MIMO_MODEL = "mimo-v2.5-tts"
DEFAULT_MIMO_VOICE = "mimo_default"


class MiMoTTS(TetosFileTTS):
    def __init__(self, mina_service: MiNAService, device_id: str, config: Config) -> None:
        # Skip TetosFileTTS.__init__ because MiMo is not a tetos provider.
        TTS.__init__(self, mina_service, device_id, config)
        options = config.tts_options if isinstance(config.tts_options, dict) else {}
        self.api_key = str(options.get("api_key") or "").strip()
        if not self.api_key:
            raise ValueError("小米 MiMo TTS 需要填写 API Key（在 mimo.mi.com 开放平台获取）")
        self.model = str(options.get("model") or DEFAULT_MIMO_MODEL).strip()
        self.voice = str(options.get("voice") or DEFAULT_MIMO_VOICE).strip()
        self.style = str(
            options.get("style")
            or options.get("instruction")
            or options.get("prompt")
            or ""
        ).strip()
        if self.model == "mimo-v2.5-tts-voicedesign" and not self.style:
            raise ValueError("音色设计模型（voicedesign）需要填写风格描述 style")
        self.dirname = tempfile.TemporaryDirectory(prefix="xiaogpt-mimo-")
        self._start_http_server()
        self.api_base = str(
            options.get("api_base") or DEFAULT_MIMO_API_BASE
        ).strip()
        try:
            self.timeout = float(options.get("timeout") or 60)
        except (TypeError, ValueError):
            self.timeout = 60.0

    async def _fetch_audio(self, text: str) -> bytes:
        messages = []
        if self.style:
            messages.append({"role": "user", "content": self.style})
        messages.append({"role": "assistant", "content": text})
        audio_opts = {"format": "wav"}
        if self.model != "mimo-v2.5-tts-voicedesign":
            audio_opts["voice"] = self.voice
        payload = {
            "model": self.model,
            "messages": messages,
            "audio": audio_opts,
        }
        headers = {
            "api-key": self.api_key,
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        proxy = self.config.proxy or None
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                self.api_base, json=payload, headers=headers, proxy=proxy
            ) as resp:
                raw = await resp.text()
                if resp.status >= 400:
                    raise RuntimeError(
                        f"MiMo TTS HTTP {resp.status}: {raw[:200]}"
                    )
                try:
                    data = await resp.json(content_type=None)
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(f"MiMo TTS 返回无法解析：{exc}") from exc
        try:
            audio_b64 = data["choices"][0]["message"]["audio"]["data"]
        except (KeyError, IndexError, TypeError) as exc:
            detail = str(data)[:200]
            raise RuntimeError(f"MiMo TTS 返回缺少音频数据：{detail}") from exc
        try:
            return base64.b64decode(audio_b64)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"MiMo TTS 音频解码失败：{exc}") from exc

    @staticmethod
    def _wav_duration(content: bytes) -> float | None:
        try:
            with wave.open(io.BytesIO(content), "rb") as wav:
                rate = wav.getframerate() or 0
                if rate:
                    return wav.getnframes() / float(rate)
        except Exception:
            return None
        return None

    async def make_audio_file(self, lang: str, text: str) -> tuple[Path, float]:
        content = await self._fetch_audio(text)
        output = tempfile.NamedTemporaryFile(
            suffix=".wav", mode="wb", delete=False, dir=self.dirname.name
        )
        try:
            output.write(content)
        finally:
            output.close()
        duration = self._wav_duration(content)
        if not duration:
            duration = max(1.0, float(calculate_tts_elapse(text)))
        return Path(output.name), duration

    async def synthesize(self, lang: str, text_stream: AsyncIterator[str]) -> None:
        queue: asyncio.Queue[tuple[str, float]] = asyncio.Queue()
        finished = asyncio.Event()

        async def worker() -> None:
            try:
                async for text in text_stream:
                    path, duration = await self.make_audio_file(lang, text)
                    url = f"http://{self.hostname}:{self.port}/{path.name}"
                    await queue.put((url, duration))
            except Exception as exc:  # noqa: BLE001
                logger.error("MiMo TTS synthesis failed: %s", exc)
                await queue.put(("", 0.0))
            finally:
                finished.set()

        task = asyncio.create_task(worker())
        while True:
            try:
                url, duration = queue.get_nowait()
            except asyncio.QueueEmpty:
                if finished.is_set():
                    break
                await asyncio.sleep(0.05)
                continue
            if not url:
                continue
            logger.debug("Playing MiMo URL %s (%s seconds)", url, duration)
            await asyncio.gather(
                self.mina_service.play_by_url(self.device_id, url, _type=1),
                self.wait_for_duration(duration),
            )
        await task