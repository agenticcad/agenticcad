"""Abstract ModelProvider interface for AgenticCAD's generic Agent SDK."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, AsyncIterator

from agent_sdk.types import Message, ModelConfig, ProviderEvent, ToolSpec, Usage


class ModelProvider(ABC):
    """Unified async streaming interface implemented by Gemini, Anthropic, OpenAI/Local, and Claude CLI."""

    name: str = "base"

    def __init__(self, config: ModelConfig):
        self.config = config

    @abstractmethod
    async def stream(
        self,
        messages: list[Message],
        *,
        system: str,
        tools: list[ToolSpec],
        config: ModelConfig | None = None,
    ) -> AsyncIterator[ProviderEvent]:
        """Yield ProviderEvent items ending with kind='message_done' carrying the complete assistant Message and Usage."""
        raise NotImplementedError
        yield  # pragma: no cover

    async def complete_text(self, system: str, prompt: str, config: ModelConfig | None = None) -> tuple[str, Usage]:
        """Convenience one-shot text completion with no tools (used by dream.py, compactors, and specialist checks)."""
        from agent_sdk.types import TextBlock

        cfg = config or self.config
        chunks: list[str] = []
        usage = Usage()
        async for ev in self.stream([Message(role="user", content=[TextBlock(prompt)])], system=system, tools=[], config=cfg):
            if ev.kind == "text_delta" and ev.text:
                chunks.append(ev.text)
            elif ev.kind == "message_done":
                if ev.usage:
                    usage = ev.usage
                if not chunks and ev.message:
                    chunks.append(ev.message.plain_text())
        return "".join(chunks), usage

    def check_auth(self) -> dict[str, Any]:
        """Return {logged_in, auth_method, provider, error}."""
        if self.config.api_key:
            return {"logged_in": True, "auth_method": "api_key", "provider": self.name, "error": None}
        return {"logged_in": False, "auth_method": "none", "provider": self.name, "error": f"{self.name} API key is not configured"}

    async def close(self) -> None:
        return None
