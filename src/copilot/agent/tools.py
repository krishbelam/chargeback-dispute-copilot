"""The only path from the agent to its tools: MCP with a signed token per call."""

from __future__ import annotations

import json
import time
from typing import Any

import structlog
from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient

from copilot.config import Settings
from copilot.security import Principal, action_digest, mint_tool_token
from copilot.telemetry import TOOL_CALLS

log = structlog.get_logger(layer="mcp-client")
SUBMIT = "submit_response"


class ToolGateway:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._tools: dict[str, BaseTool] = {}

    async def load(self) -> None:
        """Fetch tool schemas once. They stay fixed for the life of the process."""
        service = Principal(tenant="system", user="schema-loader", role="analyst")
        client = self._client(mint_tool_token(self._settings, service, "none"))
        self._tools = {tool.name: tool for tool in await client.get_tools()}
        log.debug("mcp_tools_loaded", tools=sorted(self._tools))
        if SUBMIT not in self._tools:
            raise RuntimeError("the MCP server does not offer the submit tool")

    @property
    def read_tools(self) -> list[BaseTool]:
        """What the model sees. Only tools explicitly marked read-only are ever offered to it."""
        safe = [t for t in self._tools.values() if (t.metadata or {}).get("readOnlyHint") is True]
        return sorted(safe, key=lambda t: t.name)

    async def call(
        self,
        principal: Principal,
        dispute_id: str,
        name: str,
        args: dict[str, Any],
        approved_by: str | None = None,
    ) -> tuple[str, bool]:
        """Run one tool and return (text, succeeded). It never raises."""
        allowed = {t.name for t in self.read_tools}
        if name not in allowed and not (name == SUBMIT and approved_by):
            log.debug("tool_refused", tool=name, reason="not offered to the model")
            return f"tool {name!r} is not available", False
        token = mint_tool_token(
            self._settings,
            principal,
            dispute_id,
            approved_action=action_digest(name, args) if approved_by else None,
            approved_by=approved_by,
        )
        started = time.perf_counter()
        try:
            async with self._client(token).session("disputes") as session:
                result = await session.call_tool(name, args)
            text = "\n".join(getattr(block, "text", "") for block in result.content)
            succeeded = not result.isError
        except Exception:
            log.exception("mcp_call_failed", tool=name)
            text, succeeded = "the tool service is unavailable", False
        TOOL_CALLS.labels(name, "ok" if succeeded else "error").inc()
        log.info(
            "mcp_call",
            tool=name,
            ok=succeeded,
            approved=bool(approved_by),
            ms=round((time.perf_counter() - started) * 1000),
        )
        return text, succeeded

    def _client(self, token: str) -> MultiServerMCPClient:
        return MultiServerMCPClient(
            {
                "disputes": {
                    "transport": "streamable_http",
                    "url": self._settings.mcp_url,
                    "headers": {"Authorization": f"Bearer {token}", **_trace_headers()},
                }
            }
        )


def _trace_headers() -> dict[str, str]:
    """Pass the request and run ids on, so MCP server logs join the same flow."""
    context = structlog.contextvars.get_contextvars()
    names = {"request_id": "X-Request-ID", "run_id": "X-Run-ID"}
    return {header: str(context[key]) for key, header in names.items() if key in context}


def parse_result(text: str) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Split a tool result into evidence records and playbook sections, keyed by id."""
    try:
        data = json.loads(text)
        records = {r["id"]: r for r in data.get("records", [])}
        sections = {s["source_id"]: s for s in data.get("sections", [])}
    except (ValueError, KeyError, TypeError, AttributeError):
        return {}, {}
    return records, sections
