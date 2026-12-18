from __future__ import annotations

from typing import Any, AsyncIterator
from urllib.parse import urlparse

import httpx2
import republic
from republic.events import TextDelta
from rich import print

import xiaogpt.providers  # noqa: F401  register extra providers
from xiaogpt.config import Config
from xiaogpt.utils import split_sentences

# Keep the latest 5 rounds of conversation
MAX_HISTORY_MESSAGES = 10

REASONING_EFFORT_LEVELS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
OPENAI_REASONING_PREFIXES = ("o1", "o3", "o4", "gpt-5", "gpt-6", "codex")


def _api_base_host(api_base: str | None) -> str:
    if not api_base:
        return ""
    try:
        return (urlparse(api_base).hostname or "").lower()
    except ValueError:
        return ""


def _is_dashscope(host: str) -> bool:
    return host.endswith(".aliyuncs.com") or "dashscope" in host


def _is_openai_official(provider: str, host: str) -> bool:
    return provider == "openai" and (not host or host.endswith("openai.com"))


def apply_thinking_mode(
    options: dict[str, Any],
    *,
    thinking: str,
    model: str,
    api_base: str | None = None,
) -> dict[str, Any]:
    """Translate the simple thinking toggle into provider request options.

    ``thinking`` is "", "on" or "off". Providers expose different switches:

    * DashScope (Qwen) compatible-mode: ``enable_thinking`` in ``extra_body``.
    * Doubao/Ark and most OpenAI-compatible reasoning models: ``reasoning_effort``
      (republic maps it to ``thinking.type`` for Doubao and to the native field
      for DeepSeek, Anthropic, OpenAI reasoning models, ...).
    * OpenAI official non-reasoning models do not accept ``reasoning_effort``,
      so the toggle is a no-op for them (they are already fast by default).
    """
    merged = dict(options)
    mode = str(thinking or "").strip().lower()
    if mode not in ("on", "off"):
        return merged
    want = mode == "on"
    provider = str(model or "").split(":", 1)[0].strip().lower()
    model_name = str(model or "").partition(":")[2].strip().lower()
    host = _api_base_host(api_base)

    if _is_dashscope(host):
        extra = dict(merged.get("extra_body") or {})
        extra["enable_thinking"] = want
        merged["extra_body"] = extra
        return merged

    if _is_openai_official(provider, host) and not model_name.startswith(
        OPENAI_REASONING_PREFIXES
    ):
        return merged

    if want:
        current = str(merged.get("reasoning_effort") or "").strip().lower()
        if current not in REASONING_EFFORT_LEVELS or current == "none":
            merged["reasoning_effort"] = "medium"
    else:
        merged["reasoning_effort"] = "none"
    return merged


def _usage_dict(usage: Any) -> dict[str, int]:
    if usage is None:
        return {}
    return {
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
        "reasoning_tokens": int(getattr(usage, "reasoning_tokens", 0) or 0),
        "cached_tokens": int(getattr(usage, "cached_tokens", 0) or 0),
    }


class Chatbot:
    """A chat bot backed by Republic, which talks to any supported LLM provider."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.name = config.model.split(":", 1)[1]
        self.history: list[republic.Message] = []
        self._http_client = (
            httpx2.AsyncClient(proxy=config.proxy, timeout=600)
            if config.proxy
            else None
        )
        self.last_usage: dict[str, int] | None = None
        self.model = republic.get_model(
            config.model,
            api_key=config.api_key or None,
            api_base=config.api_base or None,
            api_format=config.api_format or None,
            http_client=self._http_client,
        )

    def _chat_options(self, options: dict[str, Any]) -> dict[str, Any]:
        return apply_thinking_mode(
            options,
            thinking=getattr(self.config, "thinking", ""),
            model=self.config.model,
            api_base=self.config.api_base,
        )

    def _messages(self, query: str) -> list[republic.Message]:
        messages = list(self.history)
        if self.config.prompt:
            messages.insert(0, republic.system(self.config.prompt))
        messages.append(republic.user(query))
        return messages

    def _add_history(self, query: str, answer: republic.Message) -> None:
        self.history.extend([republic.user(query), answer])
        del self.history[:-MAX_HISTORY_MESSAGES]

    async def ask(self, query: str, **options: Any) -> str:
        options = self._chat_options(options)
        response = await self.model.chat(self._messages(query), **options)
        self._add_history(query, response.message)
        self.last_usage = _usage_dict(response.token_usage)
        print(response.text)
        return response.text

    async def ask_stream(self, query: str, **options: Any) -> AsyncIterator[str]:
        options = self._chat_options(options)
        async with self.model.stream(self._messages(query), **options) as stream:

            async def text_gen() -> AsyncIterator[str]:
                async for event in stream:
                    if isinstance(event, TextDelta):
                        print(event.chunk, end="")
                        yield event.chunk

            try:
                async for sentence in split_sentences(text_gen()):
                    yield sentence
            finally:
                print()
            if stream.response is not None:
                self.last_usage = _usage_dict(stream.response.token_usage)
        self._add_history(query, stream.response.message)

    async def close(self) -> None:
        await self.model.provider.close()
        if self._http_client is not None:
            await self._http_client.aclose()
