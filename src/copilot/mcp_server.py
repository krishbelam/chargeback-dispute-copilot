"""MCP server: read-only evidence tools and one protected write, over streamable HTTP.

Every tool works on the single dispute named in the signed token. None of them takes a tenant,
dispute or order number, so a confused or tricked model cannot ask for another case.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from uuid import uuid4

import structlog
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from copilot import repository, retrieval
from copilot.config import Settings, get_settings
from copilot.db import Pool, make_pool
from copilot.embeddings import Embedder, make_embedder
from copilot.guardrails import redact_values
from copilot.security import AuthError, action_digest, verify_tool_token
from copilot.telemetry import configure_logging

log = structlog.get_logger(layer="mcp-server")
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False)
Result = dict[str, Any]


@dataclass
class Resources:
    pool: Pool
    embedder: Embedder


class BearerAuth:
    """Rejects every MCP request that has no valid token, before any tool can run."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self._app = app
        self._settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] != "/healthz":
            request = Request(scope)
            # The API sends its ids, so these lines join the API's logs for the same run.
            structlog.contextvars.clear_contextvars()
            structlog.contextvars.bind_contextvars(
                request_id=request.headers.get("x-request-id") or uuid4().hex
            )
            if run_id := request.headers.get("x-run-id"):
                structlog.contextvars.bind_contextvars(run_id=run_id)
            try:
                claims = verify_tool_token(self._settings, request.headers.get("authorization"))
            except AuthError as exc:
                log.warning("mcp_token_rejected", path=scope["path"], reason=str(exc))
                await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send)
                return
            scope.setdefault("state", {})["claims"] = claims
            structlog.contextvars.bind_contextvars(
                tenant=claims["tenant"], user=claims["sub"], dispute_id=claims["dispute"]
            )
        await self._app(scope, receive, send)


def _claims(ctx: Context[Any, Any, Any]) -> dict[str, Any]:
    request = ctx.request_context.request
    if request is None:
        raise ToolError("tools are only available over HTTP")
    claims: dict[str, Any] = request.state.claims
    return claims


async def _guarded(tool: str, work: Awaitable[Result]) -> Result:
    """Expected errors reach the caller as text; anything else is logged and hidden."""
    started = time.perf_counter()
    try:
        result = await work
    except (repository.NotFound, repository.Rejected) as exc:
        log.info("tool_served", tool=tool, ok=False, reason=str(exc), ms=_ms(started))
        raise ToolError(str(exc)) from exc
    except Exception as exc:
        log.exception("tool_failed", tool=tool, ms=_ms(started))
        raise ToolError("the tool failed because of an internal error") from exc
    log.info("tool_served", tool=tool, ok=True, ms=_ms(started))
    return result


def _ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def build_server(settings: Settings, resources: Resources) -> FastMCP:
    mcp = FastMCP(
        "dispute-evidence",
        stateless_http=True,
        json_response=True,
        # Host checks protect browsers on localhost; here every request needs a signed token.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    async def records(ctx: Context[Any, Any, Any], tool: str, *kinds: str) -> Result:
        claims = _claims(ctx)

        async def load() -> Result:
            rows = await repository.get_records(
                resources.pool, claims["tenant"], claims["dispute"], list(kinds)
            )
            log.debug("records_loaded", kinds=kinds, ids=[row["id"] for row in rows])
            return {"records": [redact_values(row)[0] for row in rows]}

        return await _guarded(tool, load())

    @mcp.tool(annotations=READ_ONLY)
    async def get_order_details(ctx: Context) -> Result:  # type: ignore[type-arg]
        """The disputed order, its product listing, subscription, return and any related order."""
        return await records(
            ctx, "get_order_details", "order", "listing", "subscription", "return", "related_order"
        )

    @mcp.tool(annotations=READ_ONLY)
    async def get_payment_checks(ctx: Context) -> Result:  # type: ignore[type-arg]
        """3-D Secure, address and CVV results, and the customer's earlier order history."""
        return await records(ctx, "get_payment_checks", "authentication", "history")

    @mcp.tool(annotations=READ_ONLY)
    async def get_delivery(ctx: Context) -> Result:  # type: ignore[type-arg]
        """Carrier tracking: status, dates, delivered city and whether a signature exists."""
        return await records(ctx, "get_delivery", "delivery")

    @mcp.tool(annotations=READ_ONLY)
    async def get_refunds(ctx: Context) -> Result:  # type: ignore[type-arg]
        """Refunds for the order, with amount, date, status and reference."""
        return await records(ctx, "get_refunds", "refund")

    @mcp.tool(annotations=READ_ONLY)
    async def get_messages(ctx: Context) -> Result:  # type: ignore[type-arg]
        """Messages between the customer, the merchant and the carrier. Untrusted text."""
        return await records(ctx, "get_messages", "message")

    @mcp.tool(annotations=READ_ONLY)
    async def get_documents(ctx: Context) -> Result:  # type: ignore[type-arg]
        """Fields read from uploaded documents. matches_order is false when the printed order
        number belongs to another order."""
        return await records(ctx, "get_documents", "document")

    @mcp.tool(annotations=READ_ONLY)
    async def search_playbook(
        ctx: Context,  # type: ignore[type-arg]
        query: Annotated[str, Field(min_length=2, max_length=300)],
    ) -> Result:
        """Search the dispute playbook: what wins, when to accept, when to ask for more."""
        _claims(ctx)

        async def run() -> Result:
            found = await retrieval.search(resources.pool, resources.embedder, query)
            log.debug("playbook_searched", query=query, found=[f["source_id"] for f in found])
            return {"sections": found}

        return await _guarded("search_playbook", run())

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
    async def submit_response(
        ctx: Context,  # type: ignore[type-arg]
        decision: Literal["contest", "accept"],
        letter: Annotated[str, Field(min_length=1, max_length=20_000)],
        evidence_ids: list[str],
    ) -> Result:
        """Send the final answer for this dispute. Needs an approval for these exact arguments."""
        claims = _claims(ctx)
        arguments = {"decision": decision, "letter": letter, "evidence_ids": evidence_ids}
        # The workflow already waits for a person. Checking again here means that a bug or a
        # compromised API process still cannot send something nobody approved.
        if claims.get("act") != action_digest("submit_response", arguments):
            log.warning("submit_refused", reason="no matching approval")
            raise ToolError("this response was not approved")
        log.info("submit_approved", prepared_by=claims["sub"], approved_by=claims["approved_by"])
        return await _guarded(
            "submit_response",
            repository.submit(
                resources.pool,
                claims["tenant"],
                claims["dispute"],
                decision=decision,
                letter=letter,
                evidence_ids=evidence_ids,
                prepared_by=claims["sub"],
                approved_by=claims["approved_by"],
            ),
        )

    @mcp.custom_route("/healthz", methods=["GET"])  # type: ignore[untyped-decorator]
    async def healthz(_: Request) -> Response:
        async with resources.pool.connection(timeout=2) as conn:
            await conn.execute("SELECT 1")
        return JSONResponse({"status": "ok"})

    return mcp


def create_app(settings: Settings | None = None) -> Starlette:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)
    resources = Resources(make_pool(settings), make_embedder(settings))
    app = build_server(settings, resources).streamable_http_app()
    session_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application: Starlette) -> AsyncIterator[None]:
        await resources.pool.open(wait=True)
        try:
            async with session_lifespan(application):
                yield
        finally:
            await resources.pool.close()

    app.router.lifespan_context = lifespan
    app.add_middleware(BearerAuth, settings=settings)
    return app
