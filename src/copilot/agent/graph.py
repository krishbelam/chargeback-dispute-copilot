"""The dispute workflow.

    investigate <-> tools          the model chooses what to read
         |
       draft <-> verify            structured output, checked by code, corrected if needed
         |
       review                      pauses until a person approves, asks for changes or dismisses
         |
       submit                      only reachable through an approval

Only 'investigate' is agentic. The order of the other steps is fixed in code, because a payment
process must never depend on a model choosing to follow it.
"""

from __future__ import annotations

import asyncio
import operator
from typing import Annotated, Any, TypedDict

import structlog
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt

from copilot.agent.prompts import DRAFT, INVESTIGATE
from copilot.agent.tools import SUBMIT, ToolGateway, parse_result
from copilot.domain import Draft, Issue, render_letter, verify
from copilot.llm import case_block
from copilot.security import Principal
from copilot.telemetry import DRAFT_ISSUES

log = structlog.get_logger(layer="graph")
# After the limit the model may ask this many more times. Those calls are refused.
_GRACE_CALLS = 8


class CaseState(TypedDict, total=False):
    dispute: dict[str, Any]
    principal: dict[str, str]
    messages: Annotated[list[AnyMessage], add_messages]
    evidence: dict[str, dict[str, Any]]
    policies: dict[str, dict[str, Any]]
    tool_calls_used: int
    tokens: Annotated[int, operator.add]
    draft: dict[str, Any] | None
    issues: list[dict[str, str]]
    drafts_made: int
    first_draft_issues: int
    comment: str
    action: dict[str, str]
    submit_error: str
    submission: dict[str, Any]


def build_graph(
    llm: BaseChatModel,
    gateway: ToolGateway,
    checkpointer: BaseCheckpointSaver[Any],
    max_tool_calls: int,
    max_drafts: int,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    investigator = llm.bind_tools(gateway.read_tools)
    writer = llm.with_structured_output(Draft, method="json_schema", include_raw=True)

    async def investigate(state: CaseState) -> dict[str, Any]:
        messages = state.get("messages", [])
        opening: list[AnyMessage] = []
        if not messages:
            opening = [HumanMessage(case_block({"dispute": state["dispute"]}))]
        log.debug(
            "investigate_started",
            messages=len(messages),
            tool_calls_used=state.get("tool_calls_used", 0),
        )
        reply = await investigator.ainvoke([SystemMessage(INVESTIGATE), *messages, *opening])
        log.debug(
            "investigate_replied",
            wants_tools=[c["name"] for c in getattr(reply, "tool_calls", [])],
            stop_reason=_stop_reason(reply),
            tokens=_tokens(reply),
        )
        return {"messages": [*opening, reply], "tokens": _tokens(reply)}

    def after_investigate(state: CaseState) -> str:
        last = state["messages"][-1]
        calls = last.tool_calls if isinstance(last, AIMessage) else []
        # A reply that was cut off can hold incomplete calls, so none of them runs.
        cut_off = _stop_reason(last) in {"max_tokens", "refusal"}
        over = state.get("tool_calls_used", 0) >= max_tool_calls + _GRACE_CALLS
        route = "tools" if calls and not cut_off and not over else "draft"
        log.debug(
            "route_after_investigate",
            next=route,
            tool_calls=len(calls),
            cut_off=cut_off,
            over_limit=over,
        )
        return route

    async def tools(state: CaseState) -> dict[str, Any]:
        principal = Principal(**state["principal"])  # type: ignore[arg-type]
        used = state.get("tool_calls_used", 0)
        last = state["messages"][-1]
        calls = last.tool_calls if isinstance(last, AIMessage) else []

        async def run(position: int, call: Any) -> ToolMessage:
            if used + position >= max_tool_calls:
                text, ok = "tool limit reached: finish with the evidence you have", False
            else:
                text, ok = await gateway.call(
                    principal, state["dispute"]["id"], call["name"], call["args"]
                )
            status = "success" if ok else "error"
            log.debug("tool_result", tool=call["name"], args=call["args"], ok=ok, chars=len(text))
            return ToolMessage(text, name=call["name"], tool_call_id=call["id"], status=status)

        results = await asyncio.gather(*(run(i, call) for i, call in enumerate(calls)))
        evidence, policies = dict(state.get("evidence", {})), dict(state.get("policies", {}))
        for result in results:
            records, sections = parse_result(result.text)
            evidence |= records
            policies |= sections
        log.debug(
            "evidence_collected",
            new_evidence=sorted(evidence.keys() - state.get("evidence", {}).keys()),
            new_policies=sorted(policies.keys() - state.get("policies", {}).keys()),
            evidence_total=len(evidence),
            tool_calls_used=used + len(results),
        )
        return {
            "messages": results,
            "evidence": evidence,
            "policies": policies,
            "tool_calls_used": used + len(results),
        }

    async def draft(state: CaseState) -> dict[str, Any]:
        # A fresh request with only the evidence: shorter, cheaper, and the writer never sees
        # the investigator's opinion.
        case: dict[str, Any] = {
            "dispute": state["dispute"],
            "evidence": list(state.get("evidence", {}).values()),
            "playbook": list(state.get("policies", {}).values()),
        }
        if state.get("issues") or state.get("comment"):
            case["previous_draft"] = state.get("draft")
            case["verifier_issues"] = [i["message"] for i in state.get("issues", [])]
            case["reviewer_comment"] = state.get("comment", "")
        log.debug(
            "draft_started",
            attempt=state.get("drafts_made", 0) + 1,
            evidence=len(case["evidence"]),
            playbook=len(case["playbook"]),
            fixing_issues=len(case.get("verifier_issues", [])),
            has_reviewer_comment=bool(case.get("reviewer_comment")),
        )
        result: Any = await writer.ainvoke([SystemMessage(DRAFT), HumanMessage(case_block(case))])
        parsed = result["parsed"]
        log.debug(
            "draft_returned",
            decision=parsed.decision if isinstance(parsed, Draft) else None,
            claims=len(parsed.claims) if isinstance(parsed, Draft) else 0,
            tokens=_tokens(result["raw"]),
        )
        return {
            "draft": parsed.model_dump() if isinstance(parsed, Draft) else None,
            "drafts_made": state.get("drafts_made", 0) + 1,
            "tokens": _tokens(result["raw"]),
        }

    async def check(state: CaseState) -> dict[str, Any]:
        current = state.get("draft")
        if current is None:
            issues = [Issue(code="no_draft", message="the model returned no usable draft")]
        else:
            issues = verify(
                state["dispute"],
                Draft(**current),
                state.get("evidence", {}),
                state.get("policies", {}),
            )
        for issue in issues:
            DRAFT_ISSUES.labels(issue.code).inc()
        log.info("draft_verified", passed=not issues, issues=sorted({i.code for i in issues}))
        log.debug("draft_issues", issues=[f"{i.code}: {i.message}" for i in issues])
        found: dict[str, Any] = {"issues": [i.model_dump() for i in issues]}
        if "first_draft_issues" not in state:
            found["first_draft_issues"] = len(issues)
        return found

    def after_check(state: CaseState) -> str:
        route = "draft" if state["issues"] and state["drafts_made"] < max_drafts else "review"
        log.debug(
            "route_after_verify",
            next=route,
            issues=len(state["issues"]),
            drafts_made=state["drafts_made"],
            max_drafts=max_drafts,
        )
        return route

    async def review(state: CaseState) -> dict[str, Any]:
        # interrupt() re-runs this node on resume, so it must stay free of side effects.
        action = interrupt({"dispute_id": state["dispute"]["id"]})
        log.debug("review_resumed", action=action["action"], by=action["by"])
        update: dict[str, Any] = {"action": action, "submit_error": ""}
        if action["action"] == "revise":
            update |= {"comment": action["comment"], "drafts_made": 0}
        return update

    def after_review(state: CaseState) -> str:
        return {"approve": "submit", "revise": "draft"}.get(state["action"]["action"], END)

    async def submit(state: CaseState) -> dict[str, Any]:
        approved = Draft(**(state["draft"] or {}))
        evidence_ids = sorted({e for claim in approved.claims for e in claim.evidence_ids})
        args = {
            "decision": approved.decision,
            "letter": render_letter(state["dispute"], approved),
            "evidence_ids": evidence_ids,
        }
        principal = Principal(**state["principal"])  # type: ignore[arg-type]
        log.debug(
            "submit_started",
            decision=approved.decision,
            evidence_ids=evidence_ids,
            approved_by=state["action"]["by"],
        )
        text, ok = await gateway.call(
            principal, state["dispute"]["id"], SUBMIT, args, approved_by=state["action"]["by"]
        )
        log.info("submit_finished", ok=ok)
        log.debug("submit_result", result=text[:200])
        return {"submission": {"result": text}} if ok else {"submit_error": text}

    def after_submit(state: CaseState) -> str:
        # A failed submission returns to the reviewer. Submitting again is safe.
        return "review" if state.get("submit_error") else END

    graph = StateGraph(CaseState)
    for name, node in {
        "investigate": investigate,
        "tools": tools,
        "draft": draft,
        "verify": check,
        "review": review,
        "submit": submit,
    }.items():
        graph.add_node(name, node)
    graph.add_edge(START, "investigate")
    graph.add_conditional_edges("investigate", after_investigate, ["tools", "draft"])
    graph.add_edge("tools", "investigate")
    graph.add_edge("draft", "verify")
    graph.add_conditional_edges("verify", after_check, ["draft", "review"])
    graph.add_conditional_edges("review", after_review, ["submit", "draft", END])
    graph.add_conditional_edges("submit", after_submit, ["review", END])
    return graph.compile(checkpointer=checkpointer)


def _tokens(message: Any) -> int:
    usage = getattr(message, "usage_metadata", None)
    return int(usage["total_tokens"]) if usage else 0


def _stop_reason(message: AnyMessage) -> str | None:
    metadata = message.response_metadata
    if metadata.get("finish_reason") == "length":  # LiteLLM naming
        return "max_tokens"
    return metadata.get("stop_reason")
