"""Application service: access rules, limits, audit and the workflow."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncGenerator
from typing import Any, Literal

import structlog
from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from psycopg.types.json import Jsonb
from redis.asyncio import Redis

from copilot import documents, repository
from copilot.agent.graph import build_graph
from copilot.agent.tools import ToolGateway
from copilot.config import Settings
from copilot.db import make_pool
from copilot.domain import Draft, render_letter
from copilot.guardrails import redact
from copilot.limits import Limits
from copilot.llm import make_llm
from copilot.security import AuthError, Principal
from copilot.telemetry import (
    LLM_TOKENS,
    REDACTIONS,
    REVIEWS,
    RUN_SECONDS,
    RUNS,
    LangfuseTracing,
    traced,
)

log = structlog.get_logger(layer="service")
Event = dict[str, Any]
Action = Literal["approve", "revise", "dismiss"]


class WrongState(Exception):
    """The dispute is not in a state that allows this operation."""


class CopilotService:
    def __init__(self, settings: Settings, llm: BaseChatModel | None = None) -> None:
        self.settings = settings
        self._llm = llm or make_llm(settings)
        self._pool = make_pool(settings)
        self._checkpoint_pool = make_pool(settings, vector=False)
        self._redis: Redis = Redis.from_url(settings.redis_url, socket_timeout=5)
        self._limits = Limits(self._redis, settings)
        self._gateway = ToolGateway(settings)
        self._tracing = LangfuseTracing(settings)
        self._graph: Any = None

    async def start(self) -> None:
        await self._pool.open(wait=True)
        await self._checkpoint_pool.open(wait=True)
        await self._gateway.load()
        log.debug(
            "service_started",
            llm_provider=self.settings.llm_provider,
            llm_model=self.settings.llm_model,
            model_tools=[t.name for t in self._gateway.read_tools],
        )
        self._graph = build_graph(
            self._llm,
            self._gateway,
            AsyncPostgresSaver(self._checkpoint_pool),
            self.settings.max_tool_calls,
            self.settings.max_drafts,
        )

    async def close(self) -> None:
        """Close every connection, even when one of them fails to close."""
        results = await asyncio.gather(
            self._pool.close(),
            self._checkpoint_pool.close(),
            self._redis.aclose(),
            asyncio.to_thread(self._tracing.shutdown),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                log.warning("close_failed", error=type(result).__name__)

    async def ready(self) -> None:
        async with asyncio.timeout(3), self._pool.connection() as conn:
            await conn.execute("SELECT 1")
            await self._redis.ping()

    @traced("service")
    async def list_disputes(self, principal: Principal) -> list[dict[str, Any]]:
        return await repository.list_disputes(self._pool, principal.tenant)

    @traced("service")
    async def get(self, principal: Principal, dispute_id: str) -> dict[str, Any]:
        """The dispute and the state of its latest analysis."""
        dispute = await repository.get_dispute(self._pool, principal.tenant, dispute_id)
        run = await self._latest_run(principal.tenant, dispute_id)
        if run is None:
            return {"dispute": dispute, "status": "new"}
        snapshot = await self._graph.aget_state(_config(run["id"]))
        return _view(dispute, run, snapshot)

    @traced("service")
    async def analyze(self, principal: Principal, dispute_id: str) -> AsyncGenerator[Event]:
        """Start a new analysis. Yields progress events, then one 'result' event."""
        await self._limits.check(principal)
        dispute = await repository.get_dispute(self._pool, principal.tenant, dispute_id)
        async with self._limits.dispute_lock(principal.tenant, dispute_id):
            if dispute["submitted_decision"]:
                raise WrongState("this dispute was already answered")
            async with self._pool.connection() as conn:
                cursor = await conn.execute(
                    "INSERT INTO runs (tenant, dispute_id, started_by) VALUES (%s, %s, %s)"
                    " RETURNING id, started_by",
                    (principal.tenant, dispute_id, principal.user),
                )
                run = await cursor.fetchone()
            assert run  # noqa: S101 - INSERT ... RETURNING always gives a row
            structlog.contextvars.bind_contextvars(dispute_id=dispute_id, run_id=run["id"])
            log.info("analysis_started", reason=dispute["reason"])
            await self._audit(principal, "analysis_started", dispute_id, {"run": run["id"]})
            claim, count = redact(dispute["cardholder_claim"])
            REDACTIONS.labels("dispute").inc(count)
            log.debug("claim_redacted", card_numbers=count)
            facts = {k: v for k, v in dispute.items() if k != "submitted_decision"}
            start = {
                "dispute": facts | {"cardholder_claim": claim},
                "principal": {
                    "tenant": principal.tenant,
                    "user": principal.user,
                    "role": principal.role,
                },
            }
            async for event in self._run(principal, dispute, dict(run), start):
                yield event

    @traced("service")
    async def review(
        self, principal: Principal, dispute_id: str, run_id: int, action: Action, comment: str = ""
    ) -> AsyncGenerator[Event]:
        """Approve, ask for changes or dismiss. run_id shows which draft the person looked at."""
        await self._limits.check(principal)
        await repository.get_dispute(self._pool, principal.tenant, dispute_id)
        async with self._limits.dispute_lock(principal.tenant, dispute_id):
            dispute = await repository.get_dispute(self._pool, principal.tenant, dispute_id)
            run = await self._latest_run(principal.tenant, dispute_id)
            if run is None or run["id"] != run_id:
                raise WrongState("this draft was replaced by a newer analysis")
            structlog.contextvars.bind_contextvars(dispute_id=dispute_id, run_id=run_id)
            view = _view(dispute, run, await self._graph.aget_state(_config(run_id)))
            log.info(
                "review_received",
                action=action,
                user=principal.user,
                role=principal.role,
                status=view["status"],
            )
            if view["status"] != "awaiting_review":
                raise WrongState("nothing is waiting for a review")
            if action == "approve":
                if principal.role != "approver":
                    raise AuthError("only an approver can approve")
                if principal.user == run["started_by"]:
                    raise AuthError("the person who started the analysis cannot approve it")
                if not view["can_approve"]:
                    raise WrongState("this draft has open issues or needs more information")
            log.debug("review_allowed", action=action)
            comment, count = redact(comment)
            REDACTIONS.labels("comment").inc(count)
            REVIEWS.labels(action).inc()
            await self._audit(
                principal,
                action,
                dispute_id,
                {"run": run_id, "draft": view["draft"], "comment": comment},
            )
            if action != "dismiss":
                self._tracing.score(f"run-{run_id}", int(action == "approve"), comment or None)
            command: Command[Any] = Command(
                resume={"action": action, "by": principal.user, "comment": comment}
            )
            async for event in self._run(principal, dispute, run, command):
                yield event

    @traced("service")
    async def add_document(
        self, principal: Principal, dispute_id: str, content: bytes
    ) -> dict[str, Any]:
        await self._limits.check(principal)
        dispute = await repository.get_dispute(self._pool, principal.tenant, dispute_id)
        if dispute["submitted_decision"]:
            raise WrongState("this dispute was already answered")
        log.debug("document_received", dispute_id=dispute_id, size=len(content))
        fields = await documents.extract(self.settings, self._llm, content)
        printed = fields["order_reference"].strip().upper()
        # Code decides this, so a document from another order cannot pass as evidence unnoticed.
        fields["matches_order"] = printed == dispute["order_id"].upper()
        log.info(
            "document_read",
            dispute_id=dispute_id,
            document_type=fields["document_type"],
            matches_order=fields["matches_order"],
        )
        digest = hashlib.sha256(content).hexdigest()[:12]
        record_id = f"document:{dispute['order_id']}-{digest}"
        await repository.add_record(
            self._pool, principal.tenant, dispute["order_id"], record_id, "document", fields
        )
        await self._audit(principal, "document_added", dispute_id, {"record": record_id})
        return {"id": record_id, "kind": "document", **fields}

    async def _run(
        self, principal: Principal, dispute: dict[str, Any], run: dict[str, Any], graph_input: Any
    ) -> AsyncGenerator[Event]:
        config = _config(run["id"]) | {
            "recursion_limit": 60,
            "callbacks": self._tracing.callbacks(),
            "metadata": {
                "langfuse_session_id": f"run-{run['id']}",
                "langfuse_user_id": f"{principal.tenant}:{principal.user}",
            },
        }
        started = time.perf_counter()
        status = "error"
        before = await self._tokens(config)
        log.debug("graph_run_started", resume=isinstance(graph_input, Command))
        yield {"type": "started", "run_id": run["id"]}
        try:
            async with asyncio.timeout(self.settings.run_timeout_seconds):
                async for update in self._graph.astream(
                    graph_input, config, stream_mode="updates", durability="sync"
                ):
                    for step in update:
                        if not step.startswith("__"):
                            log.info("graph_step_done", step=step)
                            yield {"type": "step", "step": step}
                        elif step == "__interrupt__":
                            log.info("graph_paused_for_review")
                snapshot = await self._graph.aget_state(config)
            fresh = await repository.get_dispute(self._pool, principal.tenant, dispute["id"])
            view = _view(fresh, run, snapshot)
            status = view["status"]
            yield {"type": "result", **view}
        finally:
            seconds = time.perf_counter() - started
            spent = max(await self._tokens(config) - before, 0)
            RUNS.labels(status).inc()
            RUN_SECONDS.observe(seconds)
            LLM_TOKENS.labels("total").inc(spent)
            await self._limits.record_tokens(principal.tenant, spent)
            log.info(
                "run_finished",
                run_id=run["id"],
                dispute_id=dispute["id"],
                tenant=principal.tenant,
                status=status,
                tokens=spent,
                seconds=round(seconds, 3),
            )

    async def _tokens(self, config: Any) -> int:
        return int((await self._graph.aget_state(config)).values.get("tokens", 0))

    async def _latest_run(self, tenant: str, dispute_id: str) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT id, started_by FROM runs WHERE tenant = %s AND dispute_id = %s"
                " ORDER BY id DESC LIMIT 1",
                (tenant, dispute_id),
            )
            return await cursor.fetchone()

    async def _audit(
        self, principal: Principal, event: str, dispute_id: str, detail: dict[str, Any]
    ) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO audit_log (tenant, actor, event, dispute_id, detail)"
                " VALUES (%s, %s, %s, %s, %s)",
                (principal.tenant, principal.user, event, dispute_id, Jsonb(detail)),
            )


def _config(run_id: int) -> dict[str, Any]:
    return {"configurable": {"thread_id": f"run-{run_id}"}}


def _view(dispute: dict[str, Any], run: dict[str, Any], snapshot: Any) -> dict[str, Any]:
    values = snapshot.values
    draft = values.get("draft")
    issues = values.get("issues", [])
    if values.get("submission"):
        status = "submitted"
    elif snapshot.interrupts:
        status = "awaiting_review"
    elif values.get("action", {}).get("action") == "dismiss":
        status = "dismissed"
    else:
        status = "interrupted"  # the run crashed or timed out: analyze again
    submission = values.get("submission") or {}
    return {
        "dispute": dispute,
        "status": status,
        "run_id": run["id"],
        "started_by": run["started_by"],
        "draft": draft,
        "letter": render_letter(dispute, Draft(**draft)) if draft else None,
        "issues": issues,
        "can_approve": bool(draft) and not issues and draft["decision"] != "need_info",
        "evidence": list(values.get("evidence", {}).values()),
        "playbook": list(values.get("policies", {}).values()),
        "submission": json.loads(submission["result"]) if submission else None,
        "submit_error": values.get("submit_error") or None,
        "stats": {
            "tokens": values.get("tokens", 0),
            "tool_calls": values.get("tool_calls_used", 0),
            "first_draft_issues": values.get("first_draft_issues"),
        },
    }
