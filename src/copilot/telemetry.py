"""Structured logs, Prometheus metrics, OpenTelemetry traces and Langfuse."""

from __future__ import annotations

import logging
from typing import Any

import structlog
from fastapi import FastAPI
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


def configure_logging(level: str) -> None:
    logging.basicConfig(level=level, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            _add_trace_id,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.dict_tracebacks,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level)),
        cache_logger_on_first_use=False,
    )


def _add_trace_id(_: Any, __: str, event: Any) -> Any:
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        event["trace_id"] = format(context.trace_id, "032x")
    return event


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
