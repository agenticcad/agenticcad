"""Dynamic, hot-reloadable ToolRegistry with parallel read-only dispatch."""
from __future__ import annotations

import asyncio
from typing import Any, Callable

from agent_sdk.types import ImageBlock, TextBlock, ToolCallBlock, ToolHandler, ToolResultBlock, ToolSpec


READ_ONLY_TOOLS = frozenset({
    "inspect_model", "get_code", "get_cam_code", "get_parameters", "measure", "mass_properties",
    "check_interference", "check_motion", "cam_context", "feeds_speeds", "get_machine_code",
    "get_fixture_code", "machine_status", "machine_runs", "slicer_info",
})


class ToolRegistry:
    """Holds built-in CAD/CAM tools, dynamic extension tools (zero-restart), and external MCP tools."""

    def __init__(self) -> None:
        self._static: dict[str, ToolSpec] = {}
        self._dynamic_providers: list[Callable[[], list[ToolSpec]]] = []

    def register(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        handler: ToolHandler,
        *,
        read_only: bool | None = None,
        source: str = "builtin",
    ) -> ToolSpec:
        spec = ToolSpec(
            name=name,
            description=description,
            input_schema=input_schema or {"type": "object", "properties": {}},
            handler=handler,
            read_only=(name in READ_ONLY_TOOLS) if read_only is None else read_only,
            source=source,
        )
        self._static[name] = spec
        return spec

    def add_dynamic_provider(self, provider: Callable[[], list[ToolSpec]]) -> None:
        """Register a callback invoked before every LLM step (e.g., workspace @tool extensions, live MCP servers)."""
        self._dynamic_providers.append(provider)

    def all_tools(self) -> list[ToolSpec]:
        merged = dict(self._static)
        for prov in self._dynamic_providers:
            try:
                for spec in prov():
                    if spec.name not in merged:
                        merged[spec.name] = spec
            except Exception:  # noqa: BLE001 - a broken extension/MCP source must never break core tools
                continue
        return list(merged.values())

    def get(self, name: str) -> ToolSpec | None:
        if name in self._static:
            return self._static[name]
        for prov in self._dynamic_providers:
            try:
                for spec in prov():
                    if spec.name == name:
                        return spec
            except Exception:  # noqa: BLE001
                continue
        return None

    async def execute_one(self, call: ToolCallBlock) -> ToolResultBlock:
        spec = self.get(call.name)
        if spec is None:
            return ToolResultBlock(
                tool_call_id=call.id,
                name=call.name,
                content=[TextBlock(f"Unknown tool '{call.name}'.")],
                is_error=True,
            )
        try:
            raw = await spec.handler(call.arguments or {})
            return normalize_tool_result(call.id, call.name, raw)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            return ToolResultBlock(
                tool_call_id=call.id,
                name=call.name,
                content=[TextBlock(f"Tool '{call.name}' failed: {type(e).__name__}: {e}")],
                is_error=True,
            )

    async def execute_batch(self, calls: list[ToolCallBlock]) -> list[ToolResultBlock]:
        """Run batches where all calls are read-only concurrently; otherwise preserve deterministic sequential order."""
        if len(calls) <= 1:
            return [await self.execute_one(c) for c in calls]
        specs = [self.get(c.name) for c in calls]
        if all(s is not None and s.read_only for s in specs):
            return list(await asyncio.gather(*(self.execute_one(c) for c in calls)))
        out: list[ToolResultBlock] = []
        for c in calls:
            out.append(await self.execute_one(c))
        return out


def normalize_tool_result(call_id: str, name: str, raw: Any) -> ToolResultBlock:
    """Convert AgenticCAD's MCP-style `{content: [{type: text|image, ...}], is_error?}` dict into ToolResultBlock."""
    if isinstance(raw, ToolResultBlock):
        return raw
    if isinstance(raw, str):
        return ToolResultBlock(tool_call_id=call_id, name=name, content=[TextBlock(raw)], is_error=False)
    if not isinstance(raw, dict):
        return ToolResultBlock(tool_call_id=call_id, name=name, content=[TextBlock(str(raw))], is_error=False)
    blocks: list[TextBlock | ImageBlock] = []
    for item in raw.get("content") or []:
        if isinstance(item, dict):
            t = item.get("type")
            if t == "text":
                blocks.append(TextBlock(str(item.get("text") or "")))
            elif t == "image":
                blocks.append(ImageBlock(
                    data=str(item.get("data") or ""),
                    mime_type=str(item.get("mimeType") or item.get("mime_type") or "image/jpeg"),
                ))
        elif isinstance(item, str):
            blocks.append(TextBlock(item))
    if not blocks:
        blocks.append(TextBlock(""))
    return ToolResultBlock(
        tool_call_id=call_id,
        name=name,
        content=blocks,
        is_error=bool(raw.get("is_error")),
    )
