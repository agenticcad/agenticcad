"""Provider registry, model catalog, and factory (pure HTTP API-key & OpenAI-compatible SDK)."""
from __future__ import annotations

import httpx

from agent_sdk.providers.anthropic import AnthropicProvider
from agent_sdk.providers.base import ModelProvider
from agent_sdk.providers.gemini import GeminiProvider
from agent_sdk.providers.openai_compat import OpenAICompatProvider
from agent_sdk.types import ModelConfig

MODEL_CATALOG: dict[str, list[dict[str, str]]] = {
    "gemini": [
        {"id": "gemini-4-neon", "label": "Gemini 4 Neon"},
        {"id": "gemini-4-carbon", "label": "Gemini 4 Carbon"},
        {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen"},
        {"id": "gemini-3.8-flash", "label": "Gemini 3.8 Flash"},
        {"id": "gemini-2.5-pro", "label": "Gemini 2.5 Pro"},
        {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash"},
    ],
    "anthropic": [
        {"id": "claude-opus-4-6", "label": "Claude Opus 4.6"},
        {"id": "claude-sonnet-4-6", "label": "Claude Sonnet 4.6"},
        {"id": "claude-haiku-4-5", "label": "Claude Haiku 4.5"},
    ],
    "openai": [
        {"id": "gpt-5", "label": "GPT-5"},
        {"id": "gpt-5-mini", "label": "GPT-5 mini"},
        {"id": "gpt-4.1", "label": "GPT-4.1"},
        {"id": "o3", "label": "o3"},
        {"id": "o4-mini", "label": "o4-mini"},
    ],
    "openai_compat": [
        {"id": "local-model", "label": "Custom / OpenAI-compatible model"},
        {"id": "mlx-community/Qwen2.5-Coder-32B-Instruct-4bit", "label": "Local MLX · Qwen2.5-Coder 32B"},
        {"id": "gemma-4-27b-it", "label": "Local · Gemma 4 27B"},
    ],
}

DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-4-neon",
    "anthropic": "claude-sonnet-4-6",
    "openai": "gpt-5",
    "openai_compat": "local-model",
    "local": "local-model",
}

PROVIDERS = ("gemini", "anthropic", "openai", "openai_compat")


def normalize_provider(name: str) -> str:
    p = (name or "").strip().lower()
    if p in ("local", "custom", "openrouter", "ollama"):
        return "openai_compat"
    if p == "claude_cli":
        return "anthropic"
    return p


def infer_provider(model: str, explicit: str = "") -> str:
    """Resolve provider from explicit setting or model ID prefix (defaults to Gemini)."""
    p = normalize_provider(explicit)
    if p in PROVIDERS:
        return p
    m = (model or "").strip().lower()
    if not m or m.startswith(("gemini", "models/gemini")):
        return "gemini"
    if m.startswith("claude"):
        return "anthropic"
    if m.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    if m.startswith(("mlx", "gemma", "qwen", "llama", "deepseek", "local")):
        return "openai_compat"
    return "gemini"


def make_provider(config: ModelConfig, client: httpx.AsyncClient | None = None) -> ModelProvider:
    p = infer_provider(config.model, config.provider)
    model = (config.model or "").strip() or DEFAULT_MODELS.get(p, "gemini-4-neon")
    cfg = ModelConfig(
        provider=p,
        model=model,
        api_key=config.api_key,
        base_url=config.base_url,
        effort=config.effort,
        thinking_display=config.thinking_display,
        max_tokens=config.max_tokens,
        temperature=config.temperature,
        web_search=config.web_search,
        context_cache=config.context_cache,
        extra_headers=dict(config.extra_headers),
    )
    if p == "gemini":
        return GeminiProvider(cfg, client=client)
    if p == "anthropic":
        return AnthropicProvider(cfg, client=client)
    if p == "openai_compat" or p == "openai":
        return OpenAICompatProvider(cfg, client=client)
    raise ValueError(f"Unknown provider: {p!r}")
