"""Native Google Gemini provider (Gemini 4 Neon, Gemini 4 Pro/Flash, Gemini 2.5/3).

Features:
- Async SSE streaming via `v1beta/models/{model}:streamGenerateContent?alt=sse`
- Thought summaries (`includeThoughts`) and reasoning effort (`thinkingLevel` / `thinkingBudget`)
- Exact `thoughtSignature` preservation across multi-turn function calling
- Multimodal inline images in both user messages and functionResponse tool results
- Optional explicit Context Caching (`cachedContents`) for large system prompts + tool definitions
"""
from __future__ import annotations

import hashlib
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

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"

# Approximate USD per 1M tokens (input, output, cached_input) for UI cost telemetry
_PRICING: list[tuple[str, tuple[float, float, float]]] = [
    ("gemini-4-neon", (3.0, 15.0, 0.75)),
    ("gemini-4-carbon", (4.0, 20.0, 1.0)),
    ("gemini-4-hydrogen", (0.5, 2.5, 0.125)),
    ("gemini-3.8-flash", (0.3, 1.5, 0.075)),
    ("gemini-3-pro", (2.0, 12.0, 0.5)),
    ("gemini-3-flash", (0.25, 1.25, 0.06)),
    ("gemini-2.5-pro", (1.25, 10.0, 0.31)),
    ("gemini-2.5-flash", (0.15, 0.60, 0.0375)),
]


def _estimate_cost(model: str, inp: int, out: int, cached: int) -> float:
    m = (model or "").lower()
    in_p, out_p, cache_p = (2.0, 10.0, 0.5)
    for prefix, rates in _PRICING:
        if prefix in m:
            in_p, out_p, cache_p = rates
            break
    billable_in = max(0, inp - cached)
    return (billable_in * in_p + cached * cache_p + out * out_p) / 1_000_000.0


def sanitize_gemini_schema(schema: Any) -> dict[str, Any]:
    """Convert standard JSON Schema into Gemini `functionDeclarations.parameters` OpenAPI subset."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    out: dict[str, Any] = {}
    t = schema.get("type")
    if isinstance(t, list):
        non_null = [x for x in t if x != "null"]
        out["type"] = non_null[0] if non_null else "string"
        if "null" in t:
            out["nullable"] = True
    elif isinstance(t, str):
        out["type"] = t
    if "description" in schema and schema["description"]:
        out["description"] = str(schema["description"])
    if "enum" in schema and isinstance(schema["enum"], list):
        out["enum"] = schema["enum"]
    if "items" in schema:
        out["items"] = sanitize_gemini_schema(schema["items"])
    if "properties" in schema and isinstance(schema["properties"], dict):
        out["properties"] = {k: sanitize_gemini_schema(v) for k, v in schema["properties"].items()}
    if "required" in schema and isinstance(schema["required"], list):
        props = out.get("properties") or {}
        req = [r for r in schema["required"] if r in props]
        if req:
            out["required"] = req
    if "type" not in out:
        if "properties" in out:
            out["type"] = "object"
        elif "items" in out:
            out["type"] = "array"
        else:
            out["type"] = "string"
    return out


def _thinking_config(cfg: ModelConfig) -> dict[str, Any] | None:
    eff = (cfg.effort or "").strip().lower()
    show = cfg.thinking_display == "summarized"
    if not eff and not show:
        return None
    tc: dict[str, Any] = {}
    if show:
        tc["includeThoughts"] = True
    if eff:
        m = (cfg.model or "").lower()
        if "2.5" in m:
            budgets = {"low": 2048, "medium": 8192, "high": 16384, "xhigh": 24576, "max": 32768}
            tc["thinkingBudget"] = budgets.get(eff, 8192)
        else:
            levels = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH", "xhigh": "HIGH", "max": "HIGH"}
            tc["thinkingLevel"] = levels.get(eff, "MEDIUM")
    return tc


def _messages_to_gemini(messages: list[Message]) -> list[dict[str, Any]]:
    """Map normalized messages to Gemini `contents` list, preserving thoughtSignatures and multimodal results."""
    contents: list[dict[str, Any]] = []
    for msg in messages:
        role = "model" if msg.role == "assistant" else "user"
        parts: list[dict[str, Any]] = []
        extra_images: list[dict[str, Any]] = []
        for blk in msg.content:
            if isinstance(blk, ThinkingBlock):
                # Replay thought parts only if signature is present; Gemini signs function calls / text directly
                if blk.signature:
                    parts.append({"thought": True, "text": blk.thinking, "thoughtSignature": blk.signature})
            elif isinstance(blk, TextBlock):
                if blk.text:
                    p: dict[str, Any] = {"text": blk.text}
                    if blk.thought_signature:
                        p["thoughtSignature"] = blk.thought_signature
                    parts.append(p)
            elif isinstance(blk, ImageBlock):
                parts.append({"inlineData": {"mimeType": blk.mime_type, "data": blk.data}})
            elif isinstance(blk, ToolCallBlock):
                p = {"functionCall": {"id": blk.id, "name": blk.name, "args": blk.arguments or {}}}
                if blk.thought_signature:
                    p["thoughtSignature"] = blk.thought_signature
                parts.append(p)
            elif isinstance(blk, ToolResultBlock):
                text_parts = [sub.text for sub in blk.content if isinstance(sub, TextBlock) and sub.text]
                img_parts = [sub for sub in blk.content if isinstance(sub, ImageBlock)]
                resp_obj: dict[str, Any] = {"result": "\n".join(text_parts) or ("error" if blk.is_error else "ok")}
                if blk.is_error:
                    resp_obj["is_error"] = True
                fr: dict[str, Any] = {"id": blk.tool_call_id, "name": blk.name, "response": resp_obj}
                if img_parts:
                    # Include images right next to the functionResponse in the same user turn for maximum model compat
                    for im in img_parts:
                        extra_images.append({"inlineData": {"mimeType": im.mime_type, "data": im.data}})
                parts.append({"functionResponse": fr})
        parts.extend(extra_images)
        if not parts:
            continue
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})
    return contents


class GeminiProvider(ModelProvider):
    """Direct async SSE streaming adapter for Google Gemini models (including Gemini 4 Neon)."""

    name = "gemini"

    def __init__(self, config: ModelConfig, client: httpx.AsyncClient | None = None):
        super().__init__(config)
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(connect=20.0, read=300.0, write=60.0, pool=20.0))
        self._cache_entry: tuple[str, str, float] | None = None   # (digest, cachedContent name, expires_at)

    def _api_key(self, cfg: ModelConfig) -> str:
        return cfg.api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""

    def _base_url(self, cfg: ModelConfig) -> str:
        return (cfg.base_url or os.environ.get("GEMINI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")

    def check_auth(self) -> dict[str, Any]:
        key = self._api_key(self.config)
        if key:
            return {"logged_in": True, "auth_method": "api_key", "provider": self.name, "error": None}
        return {"logged_in": False, "auth_method": "none", "provider": self.name,
                "error": "Set a Gemini API key in Settings (or GEMINI_API_KEY)"}

    async def _maybe_get_cache(self, cfg: ModelConfig, system: str, tool_decls: list[dict[str, Any]]) -> str | None:
        """Create/reuse an explicit Gemini CachedContent for large stable system + tool prefixes."""
        if not cfg.context_cache or len(system) < 14_000:
            return None
        key = self._api_key(cfg)
        sig_payload = json.dumps({"m": cfg.model, "s": system, "t": tool_decls}, sort_keys=True)
        digest = hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()[:24]
        now = time.monotonic()
        if self._cache_entry and self._cache_entry[0] == digest and self._cache_entry[2] > now + 60:
            return self._cache_entry[1]
        model_id = (cfg.model or "gemini-4-neon").removeprefix("models/")
        body: dict[str, Any] = {
            "model": f"models/{model_id}",
            "systemInstruction": {"parts": [{"text": system}]},
            "ttl": "1800s",
        }
        if tool_decls:
            body["tools"] = [{"functionDeclarations": tool_decls}]
        url = f"{self._base_url(cfg)}/v1beta/cachedContents"
        try:
            r = await self._client.post(url, headers={"x-goog-api-key": key, "content-type": "application/json"}, json=body, timeout=15.0)
            if r.status_code == 200:
                name = (r.json() or {}).get("name")
                if name:
                    self._cache_entry = (digest, name, now + 1740.0)
                    return name
        except Exception:  # noqa: BLE001 - caching is an optimization; never fail a turn if unsupported
            pass
        return None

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
            raise AuthError("Gemini API key is missing. Add it in Settings or set GEMINI_API_KEY.", status_code=401)

        tool_decls: list[dict[str, Any]] = []
        for t in tools:
            schema = sanitize_gemini_schema(t.input_schema)
            decl: dict[str, Any] = {"name": t.name, "description": t.description[:1024]}
            if schema.get("properties"):
                decl["parametersJsonSchema"] = schema
            tool_decls.append(decl)
        cached_name = await self._maybe_get_cache(cfg, system, tool_decls)

        payload: dict[str, Any] = {"contents": _messages_to_gemini(messages)}
        if cached_name:
            payload["cachedContent"] = cached_name
        else:
            if system:
                payload["systemInstruction"] = {"parts": [{"text": system}]}
            if tool_decls:
                payload["tools"] = [{"functionDeclarations": tool_decls}]
            elif cfg.web_search:
                payload["tools"] = [{"googleSearch": {}}]

        gen_cfg: dict[str, Any] = {"maxOutputTokens": int(cfg.max_tokens or 16384)}
        if cfg.temperature is not None:
            gen_cfg["temperature"] = float(cfg.temperature)
        tc = _thinking_config(cfg)
        if tc:
            gen_cfg["thinkingConfig"] = tc
        payload["generationConfig"] = gen_cfg

        model_id = (cfg.model or "gemini-4-neon").removeprefix("models/")
        url = f"{self._base_url(cfg)}/v1beta/models/{model_id}:streamGenerateContent?alt=sse"
        headers = {"x-goog-api-key": key, "content-type": "application/json", **cfg.extra_headers}

        blocks: list[ContentBlock] = []
        usage = Usage()
        stop_reason = "stop"

        async with self._client.stream("POST", url, headers=headers, json=payload) as resp:
            if resp.status_code >= 400:
                err_txt = (await resp.aread()).decode("utf-8", errors="replace")
                if resp.status_code in (401, 403) or "api_key_invalid" in err_txt.lower() or "api key not valid" in err_txt.lower():
                    raise AuthError(f"Gemini authentication failed ({resp.status_code}): {err_txt[:400]}", status_code=resp.status_code)
                raise ProviderError(
                    f"Gemini API error ({resp.status_code}): {err_txt[:500]}",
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

                um = chunk.get("usageMetadata")
                if isinstance(um, dict):
                    usage.input_tokens = int(um.get("promptTokenCount") or usage.input_tokens)
                    usage.output_tokens = int(um.get("candidatesTokenCount") or usage.output_tokens)
                    usage.cached_tokens = int(um.get("cachedContentTokenCount") or usage.cached_tokens)
                    usage.thinking_tokens = int(um.get("thoughtsTokenCount") or usage.thinking_tokens)

                cands = chunk.get("candidates") or []
                if not cands:
                    continue
                c0 = cands[0]
                if c0.get("finishReason"):
                    stop_reason = str(c0["finishReason"]).lower()
                parts = ((c0.get("content") or {}).get("parts")) or []
                for p in parts:
                    if not isinstance(p, dict):
                        continue
                    sig = p.get("thoughtSignature")
                    if p.get("thought") and "text" in p:
                        txt = str(p.get("text") or "")
                        if txt:
                            if blocks and isinstance(blocks[-1], ThinkingBlock):
                                blocks[-1].thinking += txt
                                if sig:
                                    blocks[-1].signature = sig
                            else:
                                blocks.append(ThinkingBlock(thinking=txt, signature=sig))
                            yield ProviderEvent(kind="thinking_delta", text=txt, thought_signature=sig)
                    elif "functionCall" in p:
                        fc = p["functionCall"] or {}
                        cid = str(fc.get("id") or f"gem_{uuid.uuid4().hex[:10]}")
                        fname = str(fc.get("name") or "")
                        fargs = dict(fc.get("args") or {})
                        yield ProviderEvent(kind="tool_start", tool_id=cid, tool_name=fname)
                        blocks.append(ToolCallBlock(id=cid, name=fname, arguments=fargs, thought_signature=sig))
                        yield ProviderEvent(kind="tool_call", tool_id=cid, tool_name=fname, tool_args=fargs, thought_signature=sig)
                    elif "text" in p:
                        txt = str(p.get("text") or "")
                        if txt or sig:
                            if blocks and isinstance(blocks[-1], TextBlock):
                                blocks[-1].text += txt
                                if sig:
                                    blocks[-1].thought_signature = sig
                            else:
                                blocks.append(TextBlock(text=txt, thought_signature=sig))
                            if txt:
                                yield ProviderEvent(kind="text_delta", text=txt, thought_signature=sig)

        usage.cost_usd = _estimate_cost(cfg.model, usage.input_tokens, usage.output_tokens + usage.thinking_tokens, usage.cached_tokens)
        msg = Message(role="assistant", content=blocks, timestamp=time.time())
        yield ProviderEvent(kind="message_done", message=msg, usage=usage, stop_reason=stop_reason)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
