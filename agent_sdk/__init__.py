"""AgenticCAD Provider-Agnostic Agent SDK.

Supports Google Gemini (Gemini 4 Neon, Pro, Flash), Anthropic (Claude), OpenAI (GPT / o-series),
and any OpenAI-compatible endpoint (OpenRouter, Ollama, LM Studio, MLX, llama.cpp) using API keys,
with hot-reloaded tools, universal MCP, portable sessions, and CAD-aware context compaction.
"""
from agent_sdk.engine import AgentEngine, query_once, run_specialist
from agent_sdk.mcp_bridge import UniversalMCPClient
from agent_sdk.providers import DEFAULT_MODELS, MODEL_CATALOG, PROVIDERS, infer_provider, make_provider
from agent_sdk.providers.anthropic import AnthropicProvider
from agent_sdk.providers.base import ModelProvider
from agent_sdk.providers.gemini import GeminiProvider
from agent_sdk.providers.openai_compat import OpenAICompatProvider
from agent_sdk.session import SessionStore, compact_messages
from agent_sdk.tools import ToolRegistry, normalize_tool_result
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
    TurnResult,
    Usage,
)

__all__ = [
    "AgentEngine",
    "AnthropicProvider",
    "AuthError",
    "ContentBlock",
    "DEFAULT_MODELS",
    "GeminiProvider",
    "ImageBlock",
    "MODEL_CATALOG",
    "Message",
    "ModelConfig",
    "ModelProvider",
    "OpenAICompatProvider",
    "PROVIDERS",
    "ProviderError",
    "ProviderEvent",
    "SessionStore",
    "TextBlock",
    "ThinkingBlock",
    "ToolCallBlock",
    "ToolRegistry",
    "ToolResultBlock",
    "ToolSpec",
    "TurnResult",
    "UniversalMCPClient",
    "Usage",
    "compact_messages",
    "infer_provider",
    "make_provider",
    "normalize_tool_result",
    "query_once",
    "run_specialist",
]
