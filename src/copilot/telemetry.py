"""Structured logs, Prometheus metrics, OpenTelemetry traces and Langfuse."""

from __future__ import annotations

import functools
import inspect
import logging
import time
from collections.abc import Callable
from typing import Any, TypeVar
from uuid import UUID

import structlog
from fastapi import FastAPI
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.outputs import LLMResult
from opentelemetry import trace
from prometheus_client import Counter, Histogram

from copilot.config import Settings

RUNS = Counter("copilot_runs_total", "Dispute workflow runs", ["status"])
RUN_SECONDS = Histogram(
    "copilot_run_seconds",
    "Workflow latency",
    buckets=(0.25, 0.5, 1, 2, 5, 10, 20, 40, 80, 160, 300),
)
LLM_TOKENS = Counter("copilot_llm_tokens_total", "LLM tokens", ["kind"])
TOOL_CALLS = Counter("copilot_tool_calls_total", "Tool calls", ["tool", "status"])
DRAFT_ISSUES = Counter(
    "copilot_draft_issues_total", "Problems found by the draft verifier", ["code"]
)
REVIEWS = Counter("copilot_reviews_total", "Human review actions", ["action"])
REDACTIONS = Counter("copilot_redactions_total", "Card numbers and secrets removed", ["source"])


# Libraries log through the standard logging module. LOG_LEVEL is for this app's own flow;
# libraries (LiteLLM, the MCP SDK, httpx, psycopg, ...) report warnings and errors only.
LIBRARY_LOG_LEVEL = logging.WARNING


def configure_logging(level: str, fmt: str = "json") -> None:
    """JSON for log collectors; "console" prints aligned, readable lines for local debugging."""
    renderer: Any = (
        structlog.dev.ConsoleRenderer() if fmt == "console" else structlog.processors.JSONRenderer()
    )
    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        _add_trace_id,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    structlog.configure(
        processors=[*shared, structlog.processors.dict_tracebacks, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level)),
        cache_logger_on_first_use=False,
    )
    # Library lines get the same format and ids as ours, plus "logger" naming the library.
    handler = logging.StreamHandler()
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=[*shared, structlog.stdlib.add_logger_name],
            processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
        )
    )
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(LIBRARY_LOG_LEVEL)


def adopt_library_loggers(*names: str) -> None:
    """Some libraries add their own console handler on import; route them through ours."""
    for name in names:
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True


def _add_trace_id(_: Any, __: str, event: Any) -> Any:
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        event["trace_id"] = format(context.trace_id, "032x")
    return event


F = TypeVar("F", bound=Callable[..., Any])
# Only these arguments reach the log: ids and choices, never claims, letters or files.
_LOGGED_ARGS = {"dispute_id", "run_id", "action", "kinds", "order_id", "record_id", "kind"}


def traced(layer: str) -> Callable[[F], F]:
    """DEBUG lines when a call starts and ends, so the logs show the path through the layers."""

    def decorate(func: F) -> F:
        log = structlog.get_logger(layer=layer)
        name = func.__qualname__
        signature = inspect.signature(func)

        def details(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
            bound = signature.bind_partial(*args, **kwargs).arguments
            found = {k: v for k, v in bound.items() if k in _LOGGED_ARGS}
            principal = bound.get("principal")
            if principal is not None:
                found["user"] = principal.user
            return found

        def finished(started: float, error: BaseException | None) -> None:
            ms = round((time.perf_counter() - started) * 1000)
            if error is None:
                log.debug("call_finished", fn=name, ms=ms)
            else:
                log.debug("call_failed", fn=name, ms=ms, error=type(error).__name__)

        if inspect.isasyncgenfunction(func):

            @functools.wraps(func)
            async def stream(*args: Any, **kwargs: Any) -> Any:
                log.debug("call_started", fn=name, **details(args, kwargs))
                started, error = time.perf_counter(), None
                try:
                    async for item in func(*args, **kwargs):
                        yield item
                except BaseException as exc:
                    error = exc
                    raise
                finally:
                    finished(started, error)

            return stream  # type: ignore[return-value]

        @functools.wraps(func)
        async def call(*args: Any, **kwargs: Any) -> Any:
            log.debug("call_started", fn=name, **details(args, kwargs))
            started, error = time.perf_counter(), None
            try:
                return await func(*args, **kwargs)
            except BaseException as exc:
                error = exc
                raise
            finally:
                finished(started, error)

        return call  # type: ignore[return-value]

    return decorate


class LlmLogger(AsyncCallbackHandler):
    """DEBUG lines for every model call: duration, tokens and why it stopped. No prompt text."""

    def __init__(self) -> None:
        self._log = structlog.get_logger(layer="llm")
        self._started: dict[UUID, float] = {}

    async def on_chat_model_start(
        self, serialized: dict[str, Any], messages: list[list[Any]], *, run_id: UUID, **_: Any
    ) -> None:
        self._started[run_id] = time.perf_counter()
        self._log.debug("llm_call_started", messages=sum(len(m) for m in messages))

    async def on_llm_end(self, response: LLMResult, *, run_id: UUID, **_: Any) -> None:
        started = self._started.pop(run_id, time.perf_counter())
        message = getattr(response.generations[0][0], "message", None)
        usage = getattr(message, "usage_metadata", None) or {}
        metadata = getattr(message, "response_metadata", None) or {}
        found = {
            "model": metadata.get("model_name") or metadata.get("model"),
            "stop_reason": metadata.get("stop_reason") or metadata.get("finish_reason"),
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
        }
        ms = round((time.perf_counter() - started) * 1000)
        self._log.debug(
            "llm_call_finished", ms=ms, **{k: v for k, v in found.items() if v is not None}
        )

    async def on_llm_error(self, error: BaseException, *, run_id: UUID, **_: Any) -> None:
        started = self._started.pop(run_id, time.perf_counter())
        ms = round((time.perf_counter() - started) * 1000)
        self._log.warning("llm_call_failed", ms=ms, error=type(error).__name__)


def configure_tracing(app: FastAPI, settings: Settings) -> None:
    if not settings.otel_exporter_otlp_endpoint:
        return
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": "dispute-copilot"}))
    endpoint = settings.otel_exporter_otlp_endpoint.rstrip("/") + "/v1/traces"
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)
    FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz,metrics")


class LangfuseTracing:
    """Optional LLM tracing. Does nothing until both Langfuse keys are set."""

    def __init__(self, settings: Settings) -> None:
        self.client: Any = None
        if settings.langfuse_enabled:
            from langfuse import Langfuse

            assert settings.langfuse_public_key and settings.langfuse_secret_key
            self.client = Langfuse(
                public_key=settings.langfuse_public_key.get_secret_value(),
                secret_key=settings.langfuse_secret_key.get_secret_value(),
                base_url=settings.langfuse_base_url,
                environment=settings.environment,
            )

    def callbacks(self) -> list[Any]:
        if self.client is None:
            return []
        from langfuse.langchain import CallbackHandler

        return [CallbackHandler()]

    def score(self, session_id: str, value: int, comment: str | None) -> None:
        if self.client is not None:
            self.client.create_score(
                name="human_review", value=float(value), session_id=session_id, comment=comment
            )

    def shutdown(self) -> None:
        if self.client is not None:
            self.client.shutdown()
