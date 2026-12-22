"""Provider-agnostic async agent loop (`AgentEngine`) with streaming, tool dispatch, retries, and sub-agents."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from agent_sdk.providers import make_provider
from agent_sdk.providers.base import ModelProvider
from agent_sdk.session import SessionStore, compact_messages
from agent_sdk.tools import ToolRegistry
from agent_sdk.types import (
    AuthError,
    ContentBlock,
    ImageBlock,
    Message,
    ModelConfig,
    ProviderError,
    TextBlock,
    ToolCallBlock,
    TurnResult,
    Usage,
)

EmitFn = Callable[[dict[str, Any]], Awaitable[None]]


class AgentEngine:
    """Runs multi-turn tool-calling agent sessions against ANY `ModelProvider` (Gemini 4 Neon, Anthropic, OpenAI, Local)."""

    def __init__(
        self,
        provider: ModelProvider,
        registry: ToolRegistry,
        sessions: SessionStore,
        emit: EmitFn,
        *,
        system_prompt: str,
        session_id: str | None = None,
        max_turns: int = 60,
        max_retries: int = 2,
    ):
        self.provider = provider
        self.registry = registry
        self.sessions = sessions
        self.emit = emit
        self.system_prompt = system_prompt
        self.max_turns = max(1, int(max_turns))
        self.max_retries = max_retries
        self.session_id = session_id if (session_id and sessions.exists(session_id)) else sessions.new_id()
        self.messages: list[Message] = sessions.load(self.session_id)
        self._cancel = asyncio.Event()
        self._active_task: asyncio.Task | None = None

    def interrupt(self) -> None:
        self._cancel.set()
        if self._active_task and not self._active_task.done():
            self._active_task.cancel()

    async def close(self) -> None:
        self.interrupt()
        await self.provider.close()

    async def run_turn(
        self,
        prompt: str,
        *,
        images: list[tuple[str, str]] | None = None,
        system_override: str | None = None,
    ) -> TurnResult:
        """Execute one user request through as many tool-calling steps as needed until completion or `max_turns`."""
        self._cancel.clear()
        t0 = time.monotonic()
        total_usage = Usage()
        turns = 0
        final_text = ""

        blocks: list[ContentBlock] = [TextBlock(prompt)]
        for mime, b64 in images or []:
            blocks.append(ImageBlock(data=b64, mime_type=mime))
        user_msg = Message(role="user", content=blocks, timestamp=time.time())
        self.messages.append(user_msg)
        self.sessions.append(self.session_id, user_msg)

        sys_prompt = system_override if system_override is not None else self.system_prompt

        try:
            while turns < self.max_turns:
                if self._cancel.is_set():
                    return await self._finish("interrupted", final_text, turns, t0, total_usage)

                turns += 1
                tools = self.registry.all_tools()         # hot-reloads workspace @tool extensions every step!
                window = compact_messages(self.messages)

                assistant_msg, step_usage = await self._stream_with_retry(window, sys_prompt, tools)
                total_usage.add(step_usage)

                if assistant_msg is not None:
                    self.messages.append(assistant_msg)
                    self.sessions.append(self.session_id, assistant_msg)
                    txt = assistant_msg.plain_text()
                    if txt:
                        final_text = txt
                        await self.emit({"type": "text", "text": txt})

                tool_calls = [b for b in (assistant_msg.content if assistant_msg else []) if isinstance(b, ToolCallBlock)]
                if not tool_calls:
                    return await self._finish("success", final_text, turns, t0, total_usage)

                for tc in tool_calls:
                    await self.emit({"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.arguments})

                if self._cancel.is_set():
                    return await self._finish("interrupted", final_text, turns, t0, total_usage)

                results = await self.registry.execute_batch(tool_calls)
                for res in results:
                    await self.emit({
                        "type": "tool_result",
                        "id": res.tool_call_id,
                        "name": res.name,
                        "text": res.text,
                        "is_error": res.is_error,
                    })

                tool_msg = Message(role="user", content=list(results), timestamp=time.time())
                self.messages.append(tool_msg)
                self.sessions.append(self.session_id, tool_msg)

            return await self._finish("max_turns", final_text, turns, t0, total_usage)
        except asyncio.CancelledError:
            return await self._finish("interrupted", final_text, turns, t0, total_usage)
        except AuthError as e:
            await self.emit({"type": "agent_auth_required", "text": str(e)})
            return await self._finish("error", final_text, turns, t0, total_usage, error=str(e))
        except Exception as e:  # noqa: BLE001
            await self.emit({"type": "error", "text": f"{type(e).__name__}: {e}"})
            return await self._finish("error", final_text, turns, t0, total_usage, error=str(e))

    async def _stream_with_retry(
        self,
        messages: list[Message],
        system: str,
        tools: list,
    ) -> tuple[Message | None, Usage]:
        delay = 1.0
        for attempt in range(self.max_retries + 1):
            try:
                final_msg: Message | None = None
                usage = Usage()
                async for ev in self.provider.stream(messages, system=system, tools=tools):
                    if self._cancel.is_set():
                        raise asyncio.CancelledError()
                    if ev.kind == "text_delta" and ev.text:
                        await self.emit({"type": "delta", "text": ev.text})
                    elif ev.kind == "thinking_delta" and ev.text:
                        await self.emit({"type": "thinking", "text": ev.text})
                    elif ev.kind == "tool_start":
                        await self.emit({"type": "tool_start", "id": ev.tool_id, "name": ev.tool_name})
                    elif ev.kind == "message_done":
                        final_msg = ev.message
                        if ev.usage:
                            usage = ev.usage
                return final_msg, usage
            except ProviderError as e:
                if not e.retryable or attempt >= self.max_retries or self._cancel.is_set():
                    raise
                await asyncio.sleep(delay)
                delay *= 2.0
        return None, Usage()

    async def _finish(
        self,
        subtype: str,
        text: str,
        turns: int,
        t0: float,
        usage: Usage,
        error: str | None = None,
    ) -> TurnResult:
        dur_ms = int((time.monotonic() - t0) * 1000)
        await self.emit({
            "type": "result",
            "subtype": subtype,
            "cost": round(usage.cost_usd, 6),
            "duration_ms": dur_ms,
            "turns": turns,
            "session_id": self.session_id,
            "usage": {
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cached_tokens": usage.cached_tokens,
                "thinking_tokens": usage.thinking_tokens,
            },
            "provider": self.provider.name,
            "model": self.provider.config.model,
        })
        return TurnResult(
            text=text,
            turns=turns,
            duration_ms=dur_ms,
            usage=usage,
            session_id=self.session_id,
            subtype=subtype,
            error=error,
        )


async def query_once(config: ModelConfig, system: str, prompt: str) -> str:
    """Stateless one-shot completion on ANY configured provider (used by dream.py and specialist checkers)."""
    prov = make_provider(config)
    try:
        text, _ = await prov.complete_text(system, prompt, config=config)
        return text
    finally:
        await prov.close()


async def run_specialist(
    config: ModelConfig,
    registry: ToolRegistry,
    *,
    system: str,
    prompt: str,
    max_turns: int = 8,
    read_only_only: bool = True,
) -> tuple[str, Usage]:
    """Run an isolated specialist sub-agent (e.g., DFM/Interference auditor or CAM safety reviewer) without polluting chat."""
    sub_reg = ToolRegistry()
    for spec in registry.all_tools():
        if not read_only_only or spec.read_only:
            sub_reg.register(spec.name, spec.description, spec.input_schema, spec.handler, read_only=spec.read_only, source=spec.source)

    prov = make_provider(config)
    messages: list[Message] = [Message(role="user", content=[TextBlock(prompt)], timestamp=time.time())]
    total = Usage()
    final_text = ""
    try:
        for _ in range(max_turns):
            final_msg: Message | None = None
            async for ev in prov.stream(messages, system=system, tools=sub_reg.all_tools(), config=config):
                if ev.kind == "message_done":
                    final_msg = ev.message
                    if ev.usage:
                        total.add(ev.usage)
            if final_msg is None:
                break
            messages.append(final_msg)
            if final_msg.plain_text():
                final_text = final_msg.plain_text()
            tcalls = [b for b in final_msg.content if isinstance(b, ToolCallBlock)]
            if not tcalls:
                break
            results = await sub_reg.execute_batch(tcalls)
            messages.append(Message(role="user", content=list(results), timestamp=time.time()))
        return final_text, total
    finally:
        await prov.close()
