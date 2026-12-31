"""FastAPI application."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

import structlog
from fastapi import Depends, FastAPI, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from langchain_core.language_models import BaseChatModel
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, model_validator

from copilot import __version__
from copilot.config import Settings, get_settings
from copilot.documents import MAX_BYTES, BadDocument
from copilot.domain import Draft, Issue
from copilot.limits import DisputeBusy, LimitExceeded
from copilot.repository import NotFound
from copilot.security import AuthError, Principal, authenticate
from copilot.service import CopilotService, Event, WrongState
from copilot.telemetry import configure_logging, configure_tracing

log = structlog.get_logger(layer="api")
QUIET_PATHS = {"/healthz", "/readyz", "/metrics", "/"}


class ReviewRequest(BaseModel):
    run_id: int
    action: Literal["approve", "revise", "dismiss"]
    comment: str = Field(default="", max_length=1_000)

    @model_validator(mode="after")
    def _revise_needs_a_comment(self) -> ReviewRequest:
        if self.action == "revise" and not self.comment.strip():
            raise ValueError("a revision needs a comment")
        return self


class Dispute(BaseModel):
    id: str
    order_id: str
    reason: str
    amount: str
    currency: str
    opened_on: date
    respond_by: date
    days_left: int
    cardholder_claim: str
    submitted_decision: str | None


class Case(BaseModel):
    status: Literal["new", "awaiting_review", "submitted", "dismissed", "interrupted"]
    dispute: Dispute
    run_id: int | None = None
    started_by: str | None = None
    draft: Draft | None = None
    letter: str | None = None
    issues: list[Issue] = []
    can_approve: bool = False
    evidence: list[dict[str, Any]] = []
    playbook: list[dict[str, Any]] = []
    submission: dict[str, Any] | None = None
    submit_error: str | None = None
    stats: dict[str, int | None] = {}


async def current_principal(
    request: Request, x_api_key: Annotated[str | None, Header()] = None
) -> Principal:
    # async, so the bound user and tenant stay in this request's logging context
    try:
        principal = authenticate(x_api_key, request.app.state.service.settings.api_keys)
    except AuthError as exc:
        log.info("auth_failed")
        raise HTTPException(401, "invalid API key") from exc
    structlog.contextvars.bind_contextvars(tenant=principal.tenant, user=principal.user)
    request.state.principal = principal
    log.debug("auth_ok", role=principal.role)
    return principal


def current_service(request: Request) -> CopilotService:
    service: CopilotService = request.app.state.service
    return service


User = Annotated[Principal, Depends(current_principal)]
Service = Annotated[CopilotService, Depends(current_service)]


async def _final(events: AsyncGenerator[Event]) -> Case:
    return Case(**[event async for event in events][-1])


def _sse(event: Event) -> str:
    return f"event: {event['type']}\ndata: {json.dumps(event, default=str)}\n\n"


def create_app(settings: Settings | None = None, llm: BaseChatModel | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        service = CopilotService(settings, llm)
        app.state.service = service
        try:
            await service.start()
            yield
        finally:
            await service.close()

    app = FastAPI(title="Chargeback Dispute Copilot", version=__version__, lifespan=lifespan)
    configure_tracing(app, settings)

    @app.middleware("http")
    async def request_context(request: Request, call_next: Any) -> Response:
        request_id = uuid4().hex
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)
        started = time.perf_counter()
        log.debug("request_started", method=request.method, path=request.url.path)
        response: Response = await call_next(request)
        route = request.scope.get("route")
        principal = getattr(request.state, "principal", None)
        # Probes and scrapes arrive every few seconds; they would bury the real traffic.
        quiet = request.url.path in QUIET_PATHS
        (log.debug if quiet else log.info)(
            "request_finished",
            method=request.method,
            path=request.url.path,
            endpoint=getattr(route, "name", None),
            status=response.status_code,
            ms=round((time.perf_counter() - started) * 1000),
            **({"tenant": principal.tenant, "user": principal.user} if principal else {}),
        )
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    def error(status: int, detail: str, headers: dict[str, str] | None = None) -> JSONResponse:
        log.info("request_rejected", status=status, reason=detail)
        return JSONResponse({"detail": detail}, status, headers)

    @app.exception_handler(LimitExceeded)
    async def _limit(_: Request, exc: LimitExceeded) -> JSONResponse:
        return error(429, str(exc), {"Retry-After": str(exc.retry_after)})

    @app.exception_handler(NotFound)
    async def _missing(_: Request, __: NotFound) -> JSONResponse:
        return error(404, "dispute not found")

    @app.exception_handler(DisputeBusy)
    async def _busy(_: Request, __: DisputeBusy) -> JSONResponse:
        return error(409, "another request is running on this dispute")

    @app.exception_handler(WrongState)
    async def _state(_: Request, exc: WrongState) -> JSONResponse:
        return error(409, str(exc))

    @app.exception_handler(BadDocument)
    async def _document(_: Request, exc: BadDocument) -> JSONResponse:
        return error(422, str(exc))

    @app.exception_handler(AuthError)
    async def _forbidden(_: Request, exc: AuthError) -> JSONResponse:
        return error(403, str(exc))

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.error("request_failed", exc_info=exc)
        return error(500, "internal error")

    @app.get("/v1/disputes")
    async def list_disputes(user: User, service: Service) -> list[Dispute]:
        return [Dispute(**d) for d in await service.list_disputes(user)]

    @app.get("/v1/disputes/{dispute_id}")
    async def get_dispute(dispute_id: str, user: User, service: Service) -> Case:
        return Case(**await service.get(user, dispute_id))

    @app.post("/v1/disputes/{dispute_id}/analyze")
    async def analyze(dispute_id: str, user: User, service: Service) -> Case:
        return await _final(service.analyze(user, dispute_id))

    @app.post("/v1/disputes/{dispute_id}/analyze/stream")
    async def analyze_stream(dispute_id: str, user: User, service: Service) -> StreamingResponse:
        """The same as analyze, with progress as server-sent events."""
        events = service.analyze(user, dispute_id)
        first = await anext(events)  # raises 4xx errors before the 200 status is sent

        async def stream() -> AsyncIterator[str]:
            yield _sse(first)
            try:
                # aclosing releases the dispute lock if the client disconnects.
                async with aclosing(events):
                    async for event in events:
                        yield _sse(event)
            except Exception:
                log.exception("stream_failed")
                yield _sse({"type": "error", "detail": "internal error"})

        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)

    @app.post("/v1/disputes/{dispute_id}/review")
    async def review(dispute_id: str, body: ReviewRequest, user: User, service: Service) -> Case:
        return await _final(
            service.review(user, dispute_id, body.run_id, body.action, body.comment)
        )

    @app.post("/v1/disputes/{dispute_id}/documents", status_code=201)
    async def add_document(
        dispute_id: str, file: UploadFile, user: User, service: Service
    ) -> dict[str, Any]:
        content = await file.read(MAX_BYTES + 1)
        return await service.add_document(user, dispute_id, content)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        """Liveness: no dependencies, so a database outage does not restart healthy pods."""
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz(service: Service) -> JSONResponse:
        try:
            await service.ready()
        except Exception:
            log.warning("not_ready", exc_info=True)
            return error(503, "not ready")
        return JSONResponse({"status": "ready"})

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/", include_in_schema=False)
    async def ui() -> FileResponse:
        return FileResponse(Path(__file__).with_name("ui.html"))

    return app
