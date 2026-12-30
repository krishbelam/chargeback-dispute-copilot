"""Workflow control with a scripted model and a fake tool gateway."""

import json
from types import SimpleNamespace

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from copilot.agent.graph import build_graph
from copilot.domain import Draft

CONFIG = {"configurable": {"thread_id": "t"}, "recursion_limit": 60}
START = {
    "dispute": {
        "id": "DSP-1",
        "order_id": "ORD-1",
        "reason": "not_received",
        "amount": "10.00",
        "currency": "USD",
    },
    "principal": {"tenant": "demo-shop", "user": "ana", "role": "analyst"},
}
RESULT = {
    "records": [{"id": "delivery:1", "kind": "delivery", "delivered_on": "2026-02-10"}],
    "sections": [{"source_id": "policy:p#s", "content": "c"}],
}


def make_draft(day="2026-02-10"):
    claim = {"text": f"Delivered on {day}.", "evidence_ids": ["delivery:1"]}
    return Draft(
        decision="contest", rationale="r", claims=[claim], policy_ids=["policy:p#s"], missing=[]
    )


GOOD, BAD = make_draft(), make_draft("2026-02-11")


class ScriptedModel(BaseChatModel):
    replies: list
    drafts: list
    asked: list = []  # noqa: RUF012 - pydantic copies it per instance

    @property
    def _llm_type(self):
        return "scripted"

    def bind_tools(self, tools, **_):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **_):
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return ChatResult(
            generations=[ChatGeneration(message=reply.model_copy(update={"id": None}))]
        )

    def with_structured_output(self, schema, **_):
        def write(messages):
            self.asked.append(json.loads(messages[-1].text.split("<case>")[1].split("</case>")[0]))
            parsed = self.drafts.pop(0) if len(self.drafts) > 1 else self.drafts[0]
            return {"raw": AIMessage(""), "parsed": parsed, "parsing_error": None}

        return RunnableLambda(write)


class FakeGateway:
    read_tools = ()

    def __init__(self, submit_results=()):
        self.calls = []
        self.submit_results = list(submit_results)

    async def call(self, principal, dispute_id, name, args, approved_by=None):
        self.calls.append(SimpleNamespace(name=name, args=args, by=approved_by))
        if name == "submit_response":
            return self.submit_results.pop(0)
        return json.dumps(RESULT), True


def reads(count=1, **metadata):
    calls = [{"name": "read", "args": {}, "id": f"c{i}"} for i in range(count)]
    return AIMessage("", tool_calls=calls, response_metadata=metadata)


DONE = AIMessage("done")
SENT = ('{"submission": "SUB-1"}', True)


READ_THEN_DONE = (reads(), DONE)


def make(replies=READ_THEN_DONE, drafts=(GOOD,), submits=(SENT,), limit=16):
    model = ScriptedModel(replies=list(replies), drafts=list(drafts))
    gateway = FakeGateway(submits)
    return build_graph(model, gateway, InMemorySaver(), limit, 3), model, gateway


def act(action, comment=""):
    return Command(resume={"action": action, "by": "omar", "comment": comment})


async def test_nothing_is_sent_before_approval():
    graph, _, gateway = make()
    await graph.ainvoke(START, CONFIG)
    snapshot = await graph.aget_state(CONFIG)
    assert snapshot.interrupts
    assert snapshot.values["issues"] == []
    assert [c.name for c in gateway.calls] == ["read"]

    state = await graph.ainvoke(act("approve"), CONFIG)
    assert state["submission"]
    sent = gateway.calls[-1]
    assert (sent.name, sent.by, sent.args["evidence_ids"]) == (
        "submit_response",
        "omar",
        ["delivery:1"],
    )
    assert "Delivered on 2026-02-10." in sent.args["letter"]


async def test_verifier_sends_a_bad_draft_back_with_the_reason():
    graph, model, _ = make(drafts=[BAD, GOOD])
    state = await graph.ainvoke(START, CONFIG)
    assert state["issues"] == []
    assert state["first_draft_issues"] == 1
    assert "2026-02-11" in model.asked[1]["verifier_issues"][0]
    assert "verifier_issues" not in model.asked[0]


@pytest.mark.parametrize("stubborn", [BAD, None])
async def test_corrections_stop_after_the_limit(stubborn):
    graph, model, _ = make(drafts=[stubborn])
    state = await graph.ainvoke(START, CONFIG)
    assert len(model.asked) == 3
    assert state["issues"], "a person must see what is still wrong"


async def test_reviewer_comment_reaches_the_writer_and_needs_a_new_review():
    graph, model, gateway = make()
    await graph.ainvoke(START, CONFIG)
    await graph.ainvoke(act("revise", "mention the date"), CONFIG)
    assert model.asked[1]["reviewer_comment"] == "mention the date"
    assert model.asked[1]["previous_draft"]["decision"] == "contest"
    assert (await graph.aget_state(CONFIG)).interrupts
    assert all(c.name == "read" for c in gateway.calls)


async def test_dismiss_ends_without_sending():
    graph, _, gateway = make()
    await graph.ainvoke(START, CONFIG)
    await graph.ainvoke(act("dismiss"), CONFIG)
    assert (await graph.aget_state(CONFIG)).next == ()
    assert [c.name for c in gateway.calls] == ["read"]


async def test_failed_submission_returns_to_the_reviewer_and_can_be_retried():
    graph, _, _ = make(submits=[("the tool service is unavailable", False), SENT])
    await graph.ainvoke(START, CONFIG)
    state = await graph.ainvoke(act("approve"), CONFIG)
    assert state["submit_error"] == "the tool service is unavailable"
    assert (await graph.aget_state(CONFIG)).interrupts
    state = await graph.ainvoke(act("approve"), CONFIG)
    assert state["submission"]
    assert state["submit_error"] == ""


async def test_tool_limit_stops_a_looping_model():
    graph, _, gateway = make(replies=[reads()], limit=3)
    state = await graph.ainvoke(START, CONFIG)
    assert len(gateway.calls) == 3
    assert state["draft"], "the evidence found so far is still used"


@pytest.mark.parametrize("reason", ["max_tokens", "refusal"])
async def test_cut_off_tool_calls_do_not_run(reason):
    graph, _, gateway = make(replies=[reads(stop_reason=reason)])
    await graph.ainvoke(START, CONFIG)
    assert gateway.calls == []
