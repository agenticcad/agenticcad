"""Native Anthropic Direct Messages API provider (no external Claude Code CLI required)."""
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

DEFAULT_BASE_URL = "https://api.anthropic.com"

_PRICING: list[tuple[str, tuple[float, float, float]]] = [
    ("opus", (15.0, 75.0, 1.5)),
    ("sonnet", (3.0, 15.0, 0.3)),
    ("haiku", (0.8, 4.0, 0.08)),
]


def _estimate_cost(model: str, inp: int, out: int, cached: int) -> float:
    m = (model or "").lower()
    in_p, out_p, cache_p = (3.0, 15.0, 0.3)
    for k, rates in _PRICING:
        if k in m:
            in_p, out_p, cache_p = rates
            break
    return (inp * in_p + cached * cache_p + out * out_p) / 1_000_000.0


def _messages_to_anthropic(messages: list[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for msg in messages:
        role = "assistant" if msg.role == "assistant" else "user"
        blocks: list[dict[str, Any]] = []
        for blk in msg.content:
            if isinstance(blk, ThinkingBlock):
                if blk.signature:
                    blocks.append({"type": "thinking", "thinking": blk.thinking, "signature": blk.signature})
            elif isinstance(blk, TextBlock):
                if blk.text:
                    blocks.append({"type": "text", "text": blk.text})
            elif isinstance(blk, ImageBlock):
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": blk.mime_type, "data": blk.data}})
            elif isinstance(blk, ToolCallBlock):
                blocks.append({"type": "tool_use", "id": blk.id, "name": blk.name, "input": blk.arguments or {}})
            elif isinstance(blk, ToolResultBlock):
                sub: list[dict[str, Any]] = []
                for item in blk.content:
                    if isinstance(item, TextBlock):
                        sub.append({"type": "text", "text": item.text})
                    elif isinstance(item, ImageBlock):
                        sub.append({"type": "image", "source": {"type": "base64", "media_type": item.mime_type, "data": item.data}})
                blocks.append({
                    "type": "tool_result",
                    "tool_use_id": blk.tool_call_id,
                    "content": sub or [{"type": "text", "text": ""}],
                    **({"is_error": True} if blk.is_error else {}),
                })
        if not blocks:
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})
    return out


class AnthropicProvider(ModelProvider):
    """Direct Anthropic Messages API SSE streaming adapter with prompt caching and thinking."""

    name = "anthropic"

    def __init__(self, config: ModelConfig, client: httpx.AsyncClient | None = None):
        super().__init__(config)
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(connect=20.0, read=300.0, write=60.0, pool=20.0))

    def _api_key(self, cfg: ModelConfig) -> str:
        return cfg.api_key or os.environ.get("ANTHROPIC_API_KEY") or ""

    def _base_url(self, cfg: ModelConfig) -> str:
        return (cfg.base_url or os.environ.get("ANTHROPIC_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")

    def check_auth(self) -> dict[str, Any]:
        if self._api_key(self.config):
            return {"logged_in": True, "auth_method": "api_key", "provider": self.name, "error": None}
        return {"logged_in": False, "auth_method": "none", "provider": self.name,
                "error": "Set an Anthropic API key in Settings (or ANTHROPIC_API_KEY)"}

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
        if not key:
            raise AuthError("Anthropic API key is missing. Add it in Settings or set ANTHROPIC_API_KEY.", status_code=401)

        payload: dict[str, Any] = {
            "model": cfg.model,
            "max_tokens": int(cfg.max_tokens or 16384),
            "stream": True,
            "messages": _messages_to_anthropic(messages),
        }
        if system:
            sys_blk: dict[str, Any] = {"type": "text", "text": system}
            if cfg.context_cache:
                sys_blk["cache_control"] = {"type": "ephemeral"}
            payload["system"] = [sys_blk]
        if tools:
            t_list = [
                {"name": t.name, "description": t.description, "input_schema": t.input_schema or {"type": "object", "properties": {}}}
                for t in tools
            ]
            if cfg.context_cache:
                t_list[-1]["cache_control"] = {"type": "ephemeral"}
            payload["tools"] = t_list
        if cfg.temperature is not None and not (cfg.effort or cfg.thinking_display == "summarized"):
            payload["temperature"] = float(cfg.temperature)
        if cfg.effort or cfg.thinking_display == "summarized":
            budgets = {"low": 2048, "medium": 6144, "high": 12288, "xhigh": 20480, "max": 28672}
            budget = budgets.get((cfg.effort or "medium").lower(), 6144)
            payload["thinking"] = {"type": "enabled", "budget_tokens": min(budget, max(1024, payload["max_tokens"] - 1024))}

        headers = {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
            **cfg.extra_headers,
        }
        url = f"{self._base_url(cfg)}/v1/messages"

        blocks: list[ContentBlock] = []
        active: dict[int, dict[str, Any]] = {}
        usage = Usage()
        stop_reason = "end_turn"

        async with self._client.stream("POST", url, headers=headers, json=payload) as resp:
            if resp.status_code >= 400:
                err_txt = (await resp.aread()).decode("utf-8", errors="replace")
                if resp.status_code in (401, 403) or "authentication_error" in err_txt.lower():
                    raise AuthError(f"Anthropic authentication failed ({resp.status_code}): {err_txt[:400]}", status_code=resp.status_code)
                raise ProviderError(
                    f"Anthropic API error ({resp.status_code}): {err_txt[:500]}",
                    status_code=resp.status_code,
                    retryable=resp.status_code in (429, 500, 502, 503, 529),
                )

            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                et = ev.get("type")
                if et == "message_start":
                    u = (ev.get("message") or {}).get("usage") or {}
                    usage.input_tokens = int(u.get("input_tokens") or 0)
                    usage.cached_tokens = int(u.get("cache_read_input_tokens") or 0)
                elif et == "content_block_start":
                    idx = int(ev.get("index") or 0)
                    cb = ev.get("content_block") or {}
                    bt = cb.get("type")
                    if bt == "text":
                        active[idx] = {"type": "text", "text": str(cb.get("text") or "")}
                    elif bt == "thinking":
                        active[idx] = {"type": "thinking", "thinking": str(cb.get("thinking") or ""), "signature": cb.get("signature")}
                    elif bt == "tool_use":
                        tid = str(cb.get("id") or f"ant_{uuid.uuid4().hex[:10]}")
                        tname = str(cb.get("name") or "")
                        active[idx] = {"type": "tool_use", "id": tid, "name": tname, "json": "", "input": cb.get("input")}
                        yield ProviderEvent(kind="tool_start", tool_id=tid, tool_name=tname)
                elif et == "content_block_delta":
                    idx = int(ev.get("index") or 0)
                    d = ev.get("delta") or {}
                    dt = d.get("type")
                    cur = active.get(idx)
                    if cur is None:
                        continue
                    if dt == "text_delta":
                        t = str(d.get("text") or "")
                        cur["text"] += t
                        if t:
                            yield ProviderEvent(kind="text_delta", text=t)
                    elif dt == "thinking_delta":
                        t = str(d.get("thinking") or "")
                        cur["thinking"] += t
                        if t:
                            yield ProviderEvent(kind="thinking_delta", text=t)
                    elif dt == "signature_delta":
                        cur["signature"] = (cur.get("signature") or "") + str(d.get("signature") or "")
                    elif dt == "input_json_delta":
                        cur["json"] += str(d.get("partial_json") or "")
                elif et == "content_block_stop":
                    idx = int(ev.get("index") or 0)
                    cur = active.pop(idx, None)
                    if cur is None:
                        continue
                    if cur["type"] == "text":
                        blocks.append(TextBlock(text=cur["text"]))
                    elif cur["type"] == "thinking":
                        blocks.append(ThinkingBlock(thinking=cur["thinking"], signature=cur.get("signature")))
                    elif cur["type"] == "tool_use":
                        args: dict[str, Any] = {}
                        if cur["json"].strip():
                            try:
                                args = json.loads(cur["json"])
                            except ValueError:
                                args = {}
                        elif isinstance(cur.get("input"), dict):
                            args = dict(cur["input"])
                        blocks.append(ToolCallBlock(id=cur["id"], name=cur["name"], arguments=args))
                        yield ProviderEvent(kind="tool_call", tool_id=cur["id"], tool_name=cur["name"], tool_args=args)
                elif et == "message_delta":
                    d = ev.get("delta") or {}
                    if d.get("stop_reason"):
                        stop_reason = str(d["stop_reason"])
                    u = ev.get("usage") or {}
                    if u.get("output_tokens") is not None:
                        usage.output_tokens = int(u["output_tokens"])
                elif et == "error":
                    eobj = ev.get("error") or {}
                    raise ProviderError(f"Anthropic stream error: {eobj.get('message') or ev}")

        usage.cost_usd = _estimate_cost(cfg.model, usage.input_tokens, usage.output_tokens, usage.cached_tokens)
        msg = Message(role="assistant", content=blocks, timestamp=time.time())
        yield ProviderEvent(kind="message_done", message=msg, usage=usage, stop_reason=stop_reason)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
