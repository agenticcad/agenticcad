"""OpenAI and OpenAI-compatible provider (OpenAI GPT-5/o-series, OpenRouter, Local MLX / llama.cpp / Ollama)."""
from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, AsyncIterator

import httpx

from agent_sdk.providers.base import ModelProvider
from agent_sdk.types import (
    AuthError,
    ContentBlock,
    ImageBlock,
    Message,
    ModelConfig,
    ProviderError,
    ProviderEvent,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
    Usage,
)

DEFAULT_OPENAI_URL = "https://api.openai.com/v1"
DEFAULT_LOCAL_URL = "http://127.0.0.1:8080/v1"


def _messages_to_openai(messages: list[Message], system: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if system:
        out.append({"role": "system", "content": system})
    for msg in messages:
        if msg.role == "assistant":
            texts = [b.text for b in msg.content if isinstance(b, TextBlock) and b.text]
            tcalls = [
                {
                    "id": b.id,
                    "type": "function",
                    "function": {"name": b.name, "arguments": json.dumps(b.arguments or {})},
                }
                for b in msg.content if isinstance(b, ToolCallBlock)
            ]
            entry: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) if texts else None}
            if tcalls:
                entry["tool_calls"] = tcalls
            if entry["content"] is not None or tcalls:
                out.append(entry)
        else:
            tool_results = [b for b in msg.content if isinstance(b, ToolResultBlock)]
            if tool_results:
                pending_imgs: list[ImageBlock] = []
                for tr in tool_results:
                    texts = [s.text for s in tr.content if isinstance(s, TextBlock) and s.text]
                    imgs = [s for s in tr.content if isinstance(s, ImageBlock)]
                    pending_imgs.extend(imgs)
                    out.append({
                        "role": "tool",
                        "tool_call_id": tr.tool_call_id,
                        "content": "\n".join(texts) or ("error" if tr.is_error else "ok"),
                    })
                if pending_imgs:
                    parts: list[dict[str, Any]] = [{"type": "text", "text": "[Tool returned image(s) attached below]"}]
                    for im in pending_imgs:
                        parts.append({"type": "image_url", "image_url": {"url": f"data:{im.mime_type};base64,{im.data}"}})
                    out.append({"role": "user", "content": parts})
                continue

            parts = []
            has_img = any(isinstance(b, ImageBlock) for b in msg.content)
            for b in msg.content:
                if isinstance(b, TextBlock) and b.text:
                    parts.append({"type": "text", "text": b.text})
                elif isinstance(b, ImageBlock):
                    parts.append({"type": "image_url", "image_url": {"url": f"data:{b.mime_type};base64,{b.data}"}})
            if not parts:
                continue
            if not has_img:
                out.append({"role": "user", "content": "\n\n".join(p["text"] for p in parts)})
            else:
                out.append({"role": "user", "content": parts})
    return out


class OpenAICompatProvider(ModelProvider):
    """Works with OpenAI cloud, OpenRouter, and local Apple Silicon servers (mlx_lm.server, llama-server, Ollama)."""

    def __init__(self, config: ModelConfig, client: httpx.AsyncClient | None = None):
        super().__init__(config)
        self.name = config.provider or "openai"
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(connect=15.0, read=300.0, write=60.0, pool=20.0))

    @property
    def is_compat(self) -> bool:
        return self.config.provider in ("local", "openai_compat")

    @property
    def is_local_url(self) -> bool:
        url = self._base_url(self.config).lower()
        return any(h in url for h in ("127.0.0.1", "localhost", "0.0.0.0", "[::1]"))

    def _api_key(self, cfg: ModelConfig) -> str:
        if cfg.api_key:
            return cfg.api_key
        if cfg.provider in ("local", "openai_compat"):
            return os.environ.get("OPENAI_COMPAT_API_KEY") or os.environ.get("OPENROUTER_API_KEY") or ("local" if self.is_local_url else "")
        return os.environ.get("OPENAI_API_KEY") or ""

    def _base_url(self, cfg: ModelConfig) -> str:
        if cfg.base_url:
            return cfg.base_url.rstrip("/")
        if cfg.provider in ("local", "openai_compat"):
            return (os.environ.get("AGENTICCAD_LOCAL_URL") or os.environ.get("OPENAI_BASE_URL") or DEFAULT_LOCAL_URL).rstrip("/")
        return (os.environ.get("OPENAI_BASE_URL") or DEFAULT_OPENAI_URL).rstrip("/")

    def check_auth(self) -> dict[str, Any]:
        if self.is_compat and self.is_local_url:
            return {"logged_in": True, "auth_method": "local", "provider": self.name, "error": None}
        if self._api_key(self.config):
            return {"logged_in": True, "auth_method": "api_key", "provider": self.name, "error": None}
        if self.is_compat:
            return {"logged_in": False, "auth_method": "none", "provider": self.name,
                    "error": "Set an API key (or use a localhost Base URL) in Settings"}
        return {"logged_in": False, "auth_method": "none", "provider": self.name,
                "error": "Set an OpenAI API key in Settings (or OPENAI_API_KEY)"}

    async def stream(
        self,
        messages: list[Message],
        *,
        system: str,
        tools: list[ToolSpec],
        config: ModelConfig | None = None,
    ) -> AsyncIterator[ProviderEvent]:
        cfg = config or self.config
        key = self._api_key(cfg)
        if not key and not (self.is_compat and self.is_local_url):
            raise AuthError(f"{self.name} API key is missing. Add it in Settings.", status_code=401)

        payload: dict[str, Any] = {
            "model": cfg.model,
            "stream": True,
            "messages": _messages_to_openai(messages, system),
            "max_tokens": int(cfg.max_tokens or 16384),
        }
        if not (self.is_compat and self.is_local_url):
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description[:1024],
                        "parameters": t.input_schema or {"type": "object", "properties": {}},
                    },
                }
                for t in tools
            ]
        if cfg.temperature is not None:
            payload["temperature"] = float(cfg.temperature)
        if cfg.effort and not self.is_compat:
            emap = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
            payload["reasoning_effort"] = emap.get(cfg.effort.lower(), "medium")

        headers = {"content-type": "application/json", **cfg.extra_headers}
        if key:
            headers["authorization"] = f"Bearer {key}"
        url = f"{self._base_url(cfg)}/chat/completions"

        text_acc = ""
        think_acc = ""
        tc_acc: dict[int, dict[str, str]] = {}
        started_tc: set[int] = set()
        usage = Usage()
        stop_reason = "stop"

        async with self._client.stream("POST", url, headers=headers, json=payload) as resp:
            if resp.status_code >= 400:
                err_txt = (await resp.aread()).decode("utf-8", errors="replace")
                if resp.status_code in (401, 403):
                    raise AuthError(f"{self.name} authentication failed ({resp.status_code}): {err_txt[:400]}", status_code=resp.status_code)
                raise ProviderError(
                    f"{self.name} API error ({resp.status_code}): {err_txt[:500]}",
                    status_code=resp.status_code,
                    retryable=resp.status_code in (429, 500, 502, 503, 504),
                )

            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    chunk = json.loads(raw)
                except ValueError:
                    continue
                u = chunk.get("usage")
                if isinstance(u, dict):
                    usage.input_tokens = int(u.get("prompt_tokens") or usage.input_tokens)
                    usage.output_tokens = int(u.get("completion_tokens") or usage.output_tokens)
                    details = u.get("prompt_tokens_details") or {}
                    usage.cached_tokens = int(details.get("cached_tokens") or usage.cached_tokens)

                choices = chunk.get("choices") or []
                if not choices:
                    continue
                c0 = choices[0]
                if c0.get("finish_reason"):
                    stop_reason = str(c0["finish_reason"])
                d = c0.get("delta") or {}
                rc = d.get("reasoning_content") or d.get("reasoning")
                if rc:
                    think_acc += str(rc)
                    yield ProviderEvent(kind="thinking_delta", text=str(rc))
                if d.get("content"):
                    t = str(d["content"])
                    text_acc += t
                    yield ProviderEvent(kind="text_delta", text=t)
                for tc in d.get("tool_calls") or []:
                    idx = int(tc.get("index") or 0)
                    slot = tc_acc.setdefault(idx, {"id": "", "name": "", "args": ""})
                    if tc.get("id"):
                        slot["id"] = str(tc["id"])
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        slot["args"] += str(fn["arguments"])
                    if idx not in started_tc and slot["name"]:
                        started_tc.add(idx)
                        if not slot["id"]:
                            slot["id"] = f"oai_{uuid.uuid4().hex[:10]}"
                        yield ProviderEvent(kind="tool_start", tool_id=slot["id"], tool_name=slot["name"])

        blocks: list[ContentBlock] = []
        if think_acc:
            blocks.append(ThinkingBlock(thinking=think_acc))
        if text_acc:
            blocks.append(TextBlock(text=text_acc))
        for idx in sorted(tc_acc):
            slot = tc_acc[idx]
            tid = slot["id"] or f"oai_{uuid.uuid4().hex[:10]}"
            try:
                args = json.loads(slot["args"]) if slot["args"].strip() else {}
            except ValueError:
                args = {}
            blocks.append(ToolCallBlock(id=tid, name=slot["name"], arguments=args))
            yield ProviderEvent(kind="tool_call", tool_id=tid, tool_name=slot["name"], tool_args=args)

        msg = Message(role="assistant", content=blocks, timestamp=time.time())
        yield ProviderEvent(kind="message_done", message=msg, usage=usage, stop_reason=stop_reason)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
