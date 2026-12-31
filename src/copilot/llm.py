"""Chat model providers: Claude directly, anything LiteLLM supports, or an offline baseline."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda

from copilot.config import Settings
from copilot.domain import CORE_EVIDENCE, Claim, Draft
from copilot.telemetry import LlmLogger, adopt_library_loggers


def make_llm(settings: Settings) -> BaseChatModel:
    if settings.llm_provider == "anthropic":
        return _anthropic(settings)
    if settings.llm_provider == "litellm":
        import litellm
        from langchain_litellm import ChatLiteLLM

        # LiteLLM print()s help banners on errors; llm_call_failed already reports them.
        litellm.suppress_debug_info = True
        adopt_library_loggers("LiteLLM", "LiteLLM Router", "LiteLLM Proxy")

        return ChatLiteLLM(
            model=settings.llm_model,
            api_base=settings.litellm_api_base,
            api_key=key.get_secret_value() if (key := settings.litellm_api_key) else None,
            max_tokens=settings.llm_max_tokens,
            request_timeout=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            callbacks=[LlmLogger()],
        )
    return ChecklistModel(callbacks=[LlmLogger()])


def _anthropic(settings: Settings) -> BaseChatModel:
    from langchain_anthropic import ChatAnthropic

    # Caches the stable prefix: tools, system prompt and earlier messages.
    extra: dict[str, Any] = {"cache_control": {"type": "ephemeral"}}
    betas: list[str] | None = None
    if settings.llm_refusal_fallback:
        # If a safety classifier declines, the API retries on another Claude model.
        extra["fallbacks"] = "default"
        betas = ["server-side-fallback-2026-07-01"]
    assert settings.anthropic_api_key  # noqa: S101 - Settings already checked it
    return ChatAnthropic(
        model_name=settings.llm_model,
        api_key=settings.anthropic_api_key,
        max_tokens_to_sample=settings.llm_max_tokens,
        thinking={"type": "adaptive"},
        output_config={"effort": settings.llm_effort},
        timeout=settings.llm_timeout_seconds,
        max_retries=settings.llm_max_retries,
        stop=None,
        betas=betas,
        model_kwargs=extra,
        callbacks=[LlmLogger()],
    )


def case_block(case: dict[str, Any]) -> str:
    """Escape '<' so that text inside the case can never close the block."""
    body = json.dumps(case, ensure_ascii=False, default=str).replace("<", "\\u003c")
    return f"<case>\n{body}\n</case>"


class ChecklistModel(BaseChatModel):
    """Offline baseline, not an LLM: contest whenever the core record for the reason exists.

    It never reads what the records say. That makes it free and repeatable for CI, and an honest
    baseline: a real model is only worth its cost if it beats this checklist in the evaluation.
    """

    @property
    def _llm_type(self) -> str:
        return "checklist"

    def bind_tools(self, tools: Sequence[Any], **_: Any) -> Runnable[Any, AIMessage]:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        if any(isinstance(m, ToolMessage) for m in messages):
            message = AIMessage("The evidence is collected.")
        else:
            reason = _read_case(messages)["dispute"]["reason"]
            names = (
                "get_order_details",
                "get_payment_checks",
                "get_delivery",
                "get_refunds",
                "get_messages",
                "get_documents",
            )
            calls: list[tuple[str, dict[str, str]]] = [(name, {}) for name in names]
            query = f"{reason.replace('_', ' ')}: evidence that wins"
            calls.append(("search_playbook", {"query": query}))
            message = AIMessage(
                "",
                tool_calls=[{"name": n, "args": a, "id": f"call_{uuid4().hex}"} for n, a in calls],
            )
        return ChatResult(generations=[ChatGeneration(message=message)])

    def with_structured_output(
        self, schema: Any, *, include_raw: bool = False, **_: Any
    ) -> Runnable[Any, Any]:
        def draft(messages: Any) -> dict[str, Any]:
            parsed = _checklist_draft(_read_case(messages))
            return {"raw": AIMessage(""), "parsed": parsed, "parsing_error": None}

        return RunnableLambda(draft)


def _read_case(messages: list[BaseMessage]) -> dict[str, Any]:
    text = next(m.text for m in reversed(messages) if isinstance(m, HumanMessage))
    case: dict[str, Any] = json.loads(text.split("<case>")[1].split("</case>")[0])
    return case


def _checklist_draft(case: dict[str, Any]) -> Draft:
    reason = case["dispute"]["reason"]
    core = [r for r in case["evidence"] if r["kind"] in CORE_EVIDENCE[reason]]
    policies = [p["source_id"] for p in case["playbook"][:1]]
    if not core:
        return Draft(
            decision="accept",
            rationale="Checklist baseline: the core record for this reason does not exist.",
            claims=[],
            policy_ids=policies,
            missing=[],
        )
    claims = [
        Claim(
            text=f"The merchant holds a {r['kind'].replace('_', ' ')} record.",
            evidence_ids=[r["id"]],
        )
        for r in core
    ]
    return Draft(
        decision="contest",
        rationale="Checklist baseline: the core record exists. Its content was not assessed.",
        claims=claims,
        policy_ids=policies,
        missing=[],
    )
