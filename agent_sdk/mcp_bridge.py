"""Universal MCP client bridge (stdio / streamable-http / sse) exposing external MCP tools to ANY LLM provider."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

from agent_sdk.types import ToolSpec


@dataclass
class _ConnectedServer:
    name: str
    status: str = "disconnected"
    info: str = ""
    error: str = ""
    session: Any = None
    tools: list[ToolSpec] = field(default_factory=list)


class UniversalMCPClient:
    """Connects user-configured external MCP servers (Settings ▸ MCP servers) for all AgentEngine providers."""

    def __init__(self) -> None:
        self._stack: AsyncExitStack | None = None
        self._servers: dict[str, _ConnectedServer] = {}

    async def connect_all(self, configs: dict[str, dict[str, Any]], timeout: float = 12.0) -> None:
        await self.close()
        if not configs:
            return
        self._stack = AsyncExitStack()
        for name, cfg in configs.items():
            if not isinstance(cfg, dict) or not cfg.get("enabled", True) or name == "cad":
                continue
            srv = _ConnectedServer(name=name)
            self._servers[name] = srv
            try:
                await asyncio.wait_for(self._connect_one(srv, cfg), timeout=timeout)
            except Exception as e:  # noqa: BLE001
                srv.status = "failed"
                srv.error = f"{type(e).__name__}: {e}"

    async def _connect_one(self, srv: _ConnectedServer, cfg: dict[str, Any]) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.sse import sse_client
        from mcp.client.stdio import stdio_client
        from mcp.client.streamable_http import streamable_http_client

        assert self._stack is not None
        kind = (cfg.get("type") or ("http" if cfg.get("url") else "stdio")).lower()
        if kind == "stdio":
            params = StdioServerParameters(
                command=str(cfg["command"]),
                args=[str(a) for a in (cfg.get("args") or [])],
                env={str(k): str(v) for k, v in (cfg.get("env") or {}).items()} or None,
            )
            read_s, write_s = await self._stack.enter_async_context(stdio_client(params))
        elif kind == "sse":
            read_s, write_s = await self._stack.enter_async_context(
                sse_client(url=str(cfg["url"]), headers=dict(cfg.get("headers") or {}) or None)
            )
        else:
            import httpx
            http_client = await self._stack.enter_async_context(
                httpx.AsyncClient(headers=dict(cfg.get("headers") or {}) or None, timeout=30.0)
            )
            res = await self._stack.enter_async_context(streamable_http_client(url=str(cfg["url"]), http_client=http_client))
            read_s, write_s = res[0], res[1]

        session = await self._stack.enter_async_context(ClientSession(read_s, write_s))
        init = await session.initialize()
        srv.session = session
        srv.status = "connected"
        srv.info = getattr(getattr(init, "serverInfo", None), "name", "") or srv.name

        listed = await session.list_tools()
        tools: list[ToolSpec] = []
        for t in getattr(listed, "tools", []) or []:
            tname = f"mcp__{srv.name}__{t.name}"
            raw_name = t.name

            async def _call(args: dict[str, Any], _sess=session, _rn=raw_name) -> dict[str, Any]:
                out = await _sess.call_tool(_rn, arguments=args or {})
                content: list[dict[str, Any]] = []
                for blk in getattr(out, "content", []) or []:
                    btype = getattr(blk, "type", None)
                    if btype == "text":
                        content.append({"type": "text", "text": getattr(blk, "text", "")})
                    elif btype == "image":
                        content.append({
                            "type": "image",
                            "data": getattr(blk, "data", ""),
                            "mimeType": getattr(blk, "mimeType", "image/png"),
                        })
                    else:
                        content.append({"type": "text", "text": str(blk)})
                return {"content": content or [{"type": "text", "text": ""}], "is_error": bool(getattr(out, "isError", False))}

            tools.append(ToolSpec(
                name=tname,
                description=getattr(t, "description", "") or f"MCP tool {raw_name} from {srv.name}",
                input_schema=getattr(t, "inputSchema", None) or {"type": "object", "properties": {}},
                handler=_call,
                read_only=False,
                source=f"mcp:{srv.name}",
            ))
        srv.tools = tools

    def tools(self) -> list[ToolSpec]:
        out: list[ToolSpec] = []
        for s in self._servers.values():
            if s.status == "connected":
                out.extend(s.tools)
        return out

    tool_specs = tools

    def status_list(self) -> list[dict[str, Any]]:
        return [
            {"name": s.name, "status": s.status, "info": s.info, "error": s.error or None, "tools": len(s.tools)}
            for s in self._servers.values()
        ]

    status = status_list

    async def close(self) -> None:
        self._servers.clear()
        if self._stack is not None:
            st, self._stack = self._stack, None
            try:
                await st.aclose()
            except Exception:  # noqa: BLE001
                pass
