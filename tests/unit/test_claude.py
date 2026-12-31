"""Checks the exact HTTP requests sent to Claude, without calling the paid API."""

import json

import pytest
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

from copilot.documents import BadDocument, extract
from copilot.domain import Draft
from copilot.llm import make_llm
from evals.run import add_faithfulness, ragas_judge
from scripts.make_samples import write_pdf
from tests.conftest import make_settings

# Current Claude models answer 400 to sampling settings and to forced tool use.
FORBIDDEN = {"temperature", "top_p", "top_k", "tool_choice"}


@tool
def get_delivery() -> str:
    """Get delivery."""
    return ""


@pytest.fixture
def settings():
    return make_settings(llm_provider="anthropic", anthropic_api_key="test-key")


async def test_investigator_request(claude, settings):
    llm = make_llm(settings).bind_tools([get_delivery])
    history = [SystemMessage("system"), HumanMessage("hi")]
    reply = await llm.ainvoke(history)
    assert reply.tool_calls[0]["name"] == "get_delivery"
    _, headers, body = claude.requests[0]
    assert body["model"] == "claude-opus-5-6"
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {"effort": "medium"}
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in headers["anthropic-beta"]
    assert not FORBIDDEN & body.keys()

    await llm.ainvoke([*history, reply, ToolMessage("ok", tool_call_id="tu_1")])
    replayed = claude.requests[1][2]["messages"][1]["content"]
    assert replayed[0] == {"type": "thinking", "thinking": "", "signature": "sig"}


async def test_writer_uses_structured_output_and_keeps_the_effort(claude, settings):
    answer = {"decision": "accept", "rationale": "r", "claims": [], "policy_ids": [], "missing": []}
    claude.replies = [json.dumps(answer), "not json"]
    writer = make_llm(settings).with_structured_output(
        Draft, method="json_schema", include_raw=True
    )
    result = await writer.ainvoke("case")
    assert result["parsed"] == Draft(**answer)
    body = claude.requests[0][2]
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert not FORBIDDEN & body.keys()
    broken = await writer.ainvoke("case")
    assert broken["parsed"] is None, "bad output must not raise: the verifier asks for a new draft"


async def test_documents_are_sent_as_files(claude, settings, tmp_path):
    fields = {
        "document_type": "receipt",
        "order_reference": "ORD-1",
        "date": "",
        "amount": "",
        "city": "",
        "signed_by": "",
        "summary": "s",
    }
    write_pdf(tmp_path / "a.pdf", "Receipt", ["Order: ORD-1"])
    pdf, png = (tmp_path / "a.pdf").read_bytes(), b"\x89PNG\r\n\x1a\n" + b"0" * 20
    claude.replies = [json.dumps(fields), json.dumps(fields), "cannot read this"]
    for content, block_type, media in (
        (pdf, "document", "application/pdf"),
        (png, "image", "image/png"),
    ):
        assert (await extract(settings, make_llm(settings), content))["order_reference"] == "ORD-1"
        block = claude.requests[-1][2]["messages"][0]["content"][0]
        assert block["type"] == block_type
        assert (block["source"]["type"], block["source"]["media_type"]) == ("base64", media)
    with pytest.raises(BadDocument):
        await extract(settings, make_llm(settings), png)


async def test_ragas_runs_with_safe_requests(claude, settings):
    judge = ragas_judge(settings, "claude-sonnet-5-6")
    claude.replies = [
        '{"statements": ["It was delivered."]}',
        '{"statements": [{"statement": "It was delivered.", "reason": "r", "verdict": 1}]}',
    ]
    row = {
        "question": "q",
        "response": "It was delivered.",
        "contexts": ["delivered"],
        "scores": {},
    }
    await add_faithfulness([row], judge)
    assert row["scores"] == {"faithfulness": 1.0}
    assert len(claude.requests) == 2
    assert all(not FORBIDDEN & body.keys() for _, _, body in claude.requests)


async def test_litellm_provider_returns_a_message():
    llm = make_llm(make_settings(llm_provider="litellm", llm_model="ollama/llama3.1"))
    llm.model_kwargs = {"mock_response": "pong"}
    assert (await llm.ainvoke("ping")).text == "pong"


def test_litellm_provider_uses_the_configured_key():
    settings = make_settings(
        llm_provider="litellm",
        llm_model="openrouter/anthropic/claude-haiku-5.5",
        litellm_api_key="sk-or-test",
    )
    assert make_llm(settings).api_key == "sk-or-test"
