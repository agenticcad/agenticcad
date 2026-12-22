"""Core normalized types for AgenticCAD's provider-agnostic Agent SDK."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


class ProviderError(Exception):
    """Base error from an LLM provider."""

    def __init__(self, message: str, status_code: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class AuthError(ProviderError):
    """Authentication / missing or invalid API key error."""


# --------------------------------------------------------------------------- Content blocks
@dataclass
class TextBlock:
    text: str
    thought_signature: str | None = None
    type: str = "text"

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"type": "text", "text": self.text}
        if self.thought_signature:
            d["thought_signature"] = self.thought_signature
        return d


@dataclass
class ThinkingBlock:
    thinking: str
    signature: str | None = None
    type: str = "thinking"

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"type": "thinking", "thinking": self.thinking}
        if self.signature:
            d["signature"] = self.signature
        return d


@dataclass
class ImageBlock:
    data: str                     # base64-encoded image bytes
    mime_type: str = "image/jpeg"
    name: str | None = None
    type: str = "image"

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"type": "image", "data": self.data, "mime_type": self.mime_type}
        if self.name:
            d["name"] = self.name
        return d


@dataclass
class ToolCallBlock:
    id: str
    name: str
    arguments: dict[str, Any]
    thought_signature: str | None = None
    type: str = "tool_call"

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"type": "tool_call", "id": self.id, "name": self.name, "arguments": self.arguments}
        if self.thought_signature:
            d["thought_signature"] = self.thought_signature
        return d


@dataclass
class ToolResultBlock:
    tool_call_id: str
    name: str
    content: list[TextBlock | ImageBlock]
    is_error: bool = False
    type: str = "tool_result"

    @property
    def text(self) -> str:
        parts = []
        for b in self.content:
            if isinstance(b, TextBlock):
                parts.append(b.text)
            elif isinstance(b, ImageBlock):
                parts.append("[image]")
        return "\n".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "tool_result",
            "tool_call_id": self.tool_call_id,
            "name": self.name,
            "is_error": self.is_error,
            "content": [b.to_dict() for b in self.content],
        }


ContentBlock = TextBlock | ThinkingBlock | ImageBlock | ToolCallBlock | ToolResultBlock


def block_from_dict(d: dict[str, Any]) -> ContentBlock:
    t = d.get("type")
    if t == "text":
        return TextBlock(text=str(d.get("text") or ""), thought_signature=d.get("thought_signature"))
    if t == "thinking":
        return ThinkingBlock(thinking=str(d.get("thinking") or ""), signature=d.get("signature"))
    if t == "image":
        return ImageBlock(data=str(d.get("data") or ""), mime_type=str(d.get("mime_type") or "image/jpeg"), name=d.get("name"))
    if t == "tool_call":
        return ToolCallBlock(
            id=str(d.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
            name=str(d.get("name") or ""),
            arguments=dict(d.get("arguments") or {}),
            thought_signature=d.get("thought_signature"),
        )
    if t == "tool_result":
        items = [block_from_dict(c) for c in (d.get("content") or []) if isinstance(c, dict)]
        clean = [c for c in items if isinstance(c, (TextBlock, ImageBlock))]
        return ToolResultBlock(
            tool_call_id=str(d.get("tool_call_id") or ""),
            name=str(d.get("name") or ""),
            content=clean,
            is_error=bool(d.get("is_error")),
        )
    return TextBlock(text=str(d))


@dataclass
class Message:
    role: str                     # "user" | "assistant" | "tool"
    content: list[ContentBlock]
    timestamp: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"role": self.role, "timestamp": self.timestamp, "content": [b.to_dict() for b in self.content]}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Message":
        raw = d.get("content") or []
        if isinstance(raw, str):
            blocks: list[ContentBlock] = [TextBlock(raw)]
        else:
            blocks = [block_from_dict(b) for b in raw if isinstance(b, dict)]
        return cls(role=str(d.get("role") or "user"), content=blocks, timestamp=float(d.get("timestamp") or 0.0))

    def plain_text(self) -> str:
        return "\n\n".join(b.text for b in self.content if isinstance(b, TextBlock) and b.text).strip()


# --------------------------------------------------------------------------- Tools & Models
ToolHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolHandler
    read_only: bool = False       # read-only tools may run concurrently in a single assistant step
    source: str = "builtin"       # "builtin" | "extension" | "mcp:<server>"


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    thinking_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cached_tokens += other.cached_tokens
        self.thinking_tokens += other.thinking_tokens
        self.cost_usd += other.cost_usd


@dataclass
class ModelConfig:
    provider: str                 # "gemini" | "anthropic" | "openai" | "openai_compat" | "local"
    model: str
    api_key: str = ""
    base_url: str = ""
    effort: str = ""              # "" | "low" | "medium" | "high" | "xhigh" | "max"
    thinking_display: str = "omitted"   # "omitted" | "summarized"
    max_tokens: int = 16384
    temperature: float | None = None
    web_search: bool = False
    context_cache: bool = True
    extra_headers: dict[str, str] = field(default_factory=dict)


@dataclass
class ProviderEvent:
    """Single normalized streaming event yielded by ModelProvider.stream()."""
    kind: str                     # text_delta | thinking_delta | tool_start | tool_call | message_done
    text: str = ""
    tool_id: str = ""
    tool_name: str = ""
    tool_args: dict[str, Any] | None = None
    thought_signature: str | None = None
    message: Message | None = None
    usage: Usage | None = None
    stop_reason: str = ""


@dataclass
class TurnResult:
    text: str
    turns: int
    duration_ms: int
    usage: Usage
    session_id: str
    subtype: str = "success"      # success | max_turns | interrupted | error
    error: str | None = None
