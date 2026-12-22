"""Tests for the provider-agnostic Agent SDK (Gemini 4 Neon, Anthropic, OpenAI, OpenAI-compatible, hot tools, compaction)."""
from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

import agent_sdk
from agent import CadAgent
from agent_sdk.providers.anthropic import AnthropicProvider
from agent_sdk.providers.gemini import GeminiProvider, sanitize_gemini_schema
from agent_sdk.providers.openai_compat import OpenAICompatProvider
from agent_sdk.session import SessionStore, compact_messages
from agent_sdk.tools import ToolRegistry
from agent_sdk.types import (
    AuthError,
    ImageBlock,
    Message,
    ModelConfig,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
)
from tests.test_agent_ops import Recorder


def _sse_bytes(chunks: list[dict[str, Any] | str]) -> bytes:
    lines: list[str] = []
    for c in chunks:
        if isinstance(c, str):
            lines.append(f"data: {c}\n\n")
        else:
            lines.append(f"data: {json.dumps(c)}\n\n")
    return "".join(lines).encode("utf-8")


# --------------------------------------------------------------------------- Gemini 4 Neon
async def test_gemini_4_neon_streaming_thought_signature_and_vision_tool_loop(tmp_path: Path):
    """Gemini 4 Neon streams thinking + tool call with thoughtSignature, replays the exact signature + JPEG screenshot."""
    captured_requests: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_requests.append({"url": str(req.url), "headers": dict(req.headers), "body": body})
        if len(captured_requests) == 1:
            return httpx.Response(200, content=_sse_bytes([
                {"candidates": [{"content": {"role": "model", "parts": [
                    {"thought": True, "text": "Need to inspect and render the part."},
                    {"functionCall": {"id": "fc_1", "name": "take_shot", "args": {"view": "iso"}},
                     "thoughtSignature": "SIG_NEON_XYZ_123"},
                ]}}], "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 40, "thoughtsTokenCount": 25}},
            ]))
        return httpx.Response(200, content=_sse_bytes([
            {"candidates": [{"content": {"role": "model", "parts": [{"text": "Looks "}]}}]},
            {"candidates": [{"content": {"role": "model", "parts": [{"text": "clean and exact!"}]}, "finishReason": "STOP"}],
             "usageMetadata": {"promptTokenCount": 700, "candidatesTokenCount": 12, "cachedContentTokenCount": 400}},
        ]))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = ModelConfig(provider="gemini", model="gemini-4-neon", api_key="test-gem-key",
                      effort="high", thinking_display="summarized", context_cache=False)
    prov = GeminiProvider(cfg, client=client)

    reg = ToolRegistry()
    fake_jpg = base64.b64encode(b"\xff\xd8\xff\xd9").decode()

    async def take_shot(args: dict[str, Any]) -> dict[str, Any]:
        return {"content": [
            {"type": "image", "data": fake_jpg, "mimeType": "image/jpeg"},
            {"type": "text", "text": f"rendered {args.get('view')}"},
        ]}

    reg.register("take_shot", "Render view", {"type": "object", "properties": {"view": {"type": "string"}}, "required": ["view"]}, take_shot)
    rec = Recorder()
    eng = agent_sdk.AgentEngine(prov, reg, SessionStore(tmp_path), rec.emit, system_prompt="CAD copilot")
    res = await eng.run_turn("Check the iso view")
    await eng.close()

    assert res.subtype == "success" and res.turns == 2 and res.text == "Looks clean and exact!"
    assert "gemini-4-neon:streamGenerateContent?alt=sse" in captured_requests[0]["url"]
    assert captured_requests[0]["headers"]["x-goog-api-key"] == "test-gem-key"
    assert captured_requests[0]["body"]["generationConfig"]["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "HIGH"}

    # Verify turn 2 replayed exact thoughtSignature AND inline JPEG image back to Gemini 4 Neon
    turn2_contents = captured_requests[1]["body"]["contents"]
    model_parts = [p for c in turn2_contents if c["role"] == "model" for p in c["parts"]]
    assert any(p.get("thoughtSignature") == "SIG_NEON_XYZ_123" and "functionCall" in p for p in model_parts)
    user_parts = [p for c in turn2_contents if c["role"] == "user" for p in c["parts"]]
    assert any(p.get("inlineData", {}).get("data") == fake_jpg for p in user_parts)
    assert any(e["type"] == "thinking" and "inspect" in e["text"] for e in rec.events)
    assert any(e["type"] == "tool_result" and e["name"] == "take_shot" for e in rec.events)


async def test_gemini_auth_error_and_schema_sanitizer(tmp_path: Path):
    clean = sanitize_gemini_schema({
        "type": "object", "$schema": "http://json-schema.org/draft-07/schema#", "additionalProperties": False,
        "properties": {"body": {"type": ["string", "null"]}, "pts": {"type": "array", "items": {"type": "number"}}},
        "required": ["body", "missing_key"],
    })
    assert "$schema" not in clean and "additionalProperties" not in clean
    assert clean["properties"]["body"] == {"type": "string", "nullable": True}
    assert clean["required"] == ["body"]

    def bad_auth(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text='{"error": {"message": "API key not valid"}}')

    client = httpx.AsyncClient(transport=httpx.MockTransport(bad_auth))
    prov = GeminiProvider(ModelConfig(provider="gemini", model="gemini-4-neon", api_key="bad", context_cache=False), client=client)
    with pytest.raises(AuthError):
        async for _ in prov.stream([Message(role="user", content=[TextBlock("hi")])], system="", tools=[]):
            pass
    await prov.close()


# --------------------------------------------------------------------------- Anthropic Direct
async def test_anthropic_direct_streaming_thinking_and_tools(tmp_path: Path):
    seen: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content.decode("utf-8")))
        if len(seen) == 1:
            return httpx.Response(200, content=_sse_bytes([
                {"type": "message_start", "message": {"usage": {"input_tokens": 300, "cache_read_input_tokens": 120}}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Check radius"}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "ANT_SIG_1"}},
                {"type": "content_block_stop", "index": 0},
                {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "tu_1", "name": "ping", "input": {}}},
                {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"x": '}},
                {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '42}'}},
                {"type": "content_block_stop", "index": 1},
                {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 55}},
            ]))
        return httpx.Response(200, content=_sse_bytes([
            {"type": "message_start", "message": {"usage": {"input_tokens": 350}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Done: 42"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 8}},
        ]))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = ModelConfig(provider="anthropic", model="claude-sonnet-4-6", api_key="sk-ant-test", effort="medium", thinking_display="summarized")
    prov = AnthropicProvider(cfg, client=client)
    reg = ToolRegistry()
    reg.register("ping", "Ping", {"type": "object", "properties": {"x": {"type": "integer"}}},
                 lambda a: asyncio.sleep(0, result={"content": [{"type": "text", "text": f"pong {a['x']}"}]}))
    rec = Recorder()
    eng = agent_sdk.AgentEngine(prov, reg, SessionStore(tmp_path), rec.emit, system_prompt="CAD")
    res = await eng.run_turn("ping 42")
    await eng.close()

    assert res.subtype == "success" and res.text == "Done: 42" and res.usage.cached_tokens == 120
    assert seen[0]["system"][0]["cache_control"] == {"type": "ephemeral"}
    # Turn 2 replays thinking block with its signature intact
    asst_blocks = seen[1]["messages"][1]["content"]
    assert any(b.get("type") == "thinking" and b.get("signature") == "ANT_SIG_1" for b in asst_blocks)


# --------------------------------------------------------------------------- OpenAI / Local MLX
async def test_local_mlx_openai_compat_tool_loop_no_api_key(tmp_path: Path):
    calls: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append({"url": str(req.url), "body": json.loads(req.content.decode("utf-8"))})
        if len(calls) == 1:
            return httpx.Response(200, content=_sse_bytes([
                {"choices": [{"delta": {"reasoning_content": "Local M4 Pro check"}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "echo", "arguments": '{"msg":'}}]}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"hello"}'}}]}, "finish_reason": "tool_calls"}]},
                "[DONE]",
            ]))
        return httpx.Response(200, content=_sse_bytes([
            {"choices": [{"delta": {"content": "Local echoed hello"}, "finish_reason": "stop"}]},
            "[DONE]",
        ]))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = ModelConfig(provider="local", model="mlx-community/Qwen2.5-Coder-32B-Instruct-4bit", base_url="http://127.0.0.1:8080/v1")
    prov = OpenAICompatProvider(cfg, client=client)
    assert prov.check_auth()["logged_in"] is True
    reg = ToolRegistry()
    reg.register("echo", "Echo", {"type": "object", "properties": {"msg": {"type": "string"}}},
                 lambda a: asyncio.sleep(0, result={"content": [{"type": "text", "text": a["msg"]}]}))
    rec = Recorder()
    eng = agent_sdk.AgentEngine(prov, reg, SessionStore(tmp_path), rec.emit, system_prompt="CAD")
    res = await eng.run_turn("say hello")
    await eng.close()

    assert res.subtype == "success" and res.text == "Local echoed hello"
    assert calls[0]["url"] == "http://127.0.0.1:8080/v1/chat/completions"
    assert any(e["type"] == "thinking" and "Local M4 Pro" in e["text"] for e in rec.events)


# --------------------------------------------------------------------------- Compaction, parallel read-only, hot reload & CadAgent E2E
async def test_compaction_prunes_stale_images_and_parallel_read_only_tools(tmp_path: Path):
    msgs = [
        Message(role="user", content=[TextBlock(f"turn {i}"), ImageBlock(data="AAAA" * 100)])
        for i in range(6)
    ]
    comp = compact_messages(msgs, max_images=2)
    remaining_imgs = sum(1 for m in comp for b in m.content if isinstance(b, ImageBlock))
    assert remaining_imgs == 2

    # Parallel read-only execution test
    running = 0
    peak = 0

    async def slow_read(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.03)
        running -= 1
        return {"content": [{"type": "text", "text": str(args["n"])}]}

    reg = ToolRegistry()
    reg.register("inspect_model", "Read", {"type": "object", "properties": {}}, slow_read, read_only=True)
    out = await reg.execute_batch([
        ToolCallBlock(id="1", name="inspect_model", arguments={"n": 1}),
        ToolCallBlock(id="2", name="inspect_model", arguments={"n": 2}),
        ToolCallBlock(id="3", name="inspect_model", arguments={"n": 3}),
    ])
    assert peak == 3 and [r.text for r in out] == ["1", "2", "3"]


async def test_cadagent_end_to_end_with_gemini_4_neon_and_hot_extension_reload(tmp_path: Path, monkeypatch):
    """CadAgent uses Gemini 4 Neon via agent_sdk, builds a real B-rep box, hot-reloads an extension tool with no restart,
    and exposes limit_feeds_from_sim."""
    monkeypatch.delenv("AGENTICCAD_NO_AGENT", raising=False)
    ws = tmp_path / "ws"
    for sub in ("exports", "history", "designs", "imports", "images", "drawings"):
        (ws / sub).mkdir(parents=True)
    rec = Recorder()

    async def shot(spec):
        from PIL import Image
        buf = io.BytesIO(); Image.new("RGB", (2, 2), "white").save(buf, "JPEG")
        return base64.b64encode(buf.getvalue()).decode()

    ag = CadAgent(ws, rec.emit, shot)
    ag.quality = "draft"
    ag.save_settings({"provider": "gemini", "model": "gemini-4-neon", "api_keys": {"gemini": "test-key"}})
    assert ag.resolved_provider() == "gemini"
    assert ag.public_settings()["api_keys_set"]["gemini"] is True
    assert "api_keys" not in ag.public_settings()

    turn_n = {"k": 0}

    def fake_gemini(req: httpx.Request) -> httpx.Response:
        if "cachedContents" in str(req.url):
            return httpx.Response(200, json={"name": "cachedContents/test_cache_1"})
        turn_n["k"] += 1
        body = json.loads(req.content.decode("utf-8"))
        if "cachedContent" not in body:
            decl_names = {d["name"] for t in (body.get("tools") or []) for d in t.get("functionDeclarations", [])}
            assert "limit_feeds_from_sim" in decl_names
        if turn_n["k"] == 1:
            return httpx.Response(200, content=_sse_bytes([
                {"candidates": [{"content": {"role": "model", "parts": [
                    {"functionCall": {"id": "b1", "name": "build_model", "args": {"code": "result = Box(30, 20, 10)"}}}
                ]}}]},
            ]))
        return httpx.Response(200, content=_sse_bytes([
            {"candidates": [{"content": {"role": "model", "parts": [{"text": "Built 30x20x10 box."}]}}]},
        ]))

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(fake_gemini))
    monkeypatch.setattr(agent_sdk, "make_provider", lambda cfg: GeminiProvider(cfg, client=mock_client))

    await ag.chat("Make a 30x20x10 box")
    assert ag._registry is not None and "limit_feeds_from_sim" in {t.name for t in ag._registry.all_tools()}
    assert ag.model is not None and len(ag.model.bodies) == 1
    assert abs(ag.model.volume - 6000.0) < 1e-2
    assert ag.session_id and ag._sessions.exists(ag.session_id)
    assert len(ag.chat_history()) == 2

    # Hot-reload: save a new workspace @tool extension and verify it appears immediately without restarting the agent!
    ext_dir = ws / "extensions"
    ext_dir.mkdir(exist_ok=True)
    (ext_dir / "hot_check.py").write_text('@tool("volume_check", "Check volume")\ndef volume_check(ctx):\n    return f"vol={ctx.model.volume:.0f}"\n')
    assert ag._registry is not None
    live_names = {t.name for t in ag._registry.all_tools()}
    assert "ext_volume_check" in live_names

    await ag.stop()
    await mock_client.aclose()
