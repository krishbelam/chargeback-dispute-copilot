"""The flow logs: what each layer records, and what it must never record."""

import json
import logging
from uuid import uuid4

import pytest
import structlog
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from structlog.testing import capture_logs

from copilot.agent.tools import _trace_headers
from copilot.security import Principal
from copilot.telemetry import LlmLogger, configure_logging, traced

ANA = Principal(tenant="demo-shop", user="ana", role="analyst")


@pytest.fixture(autouse=True)
def debug_level():
    """Other tests start the app, which configures INFO; these tests read DEBUG lines."""
    structlog.reset_defaults()
    yield
    structlog.reset_defaults()


@traced("service")
async def answer(principal, dispute_id, letter):
    return "done"


@traced("service")
async def steps(principal, dispute_id):
    yield 1
    yield 2


@traced("repository")
async def broken(dispute_id):
    raise ValueError("no")


async def test_calls_log_ids_but_never_free_text():
    with capture_logs() as logs:
        assert await answer(ANA, "DSP-1", letter="4111 1111 1111 1111") == "done"
    started, finished = logs
    assert started["event"] == "call_started" and started["layer"] == "service"
    assert started["fn"] == "answer"
    assert (started["dispute_id"], started["user"]) == ("DSP-1", "ana")
    assert "letter" not in started and "4111" not in str(logs)
    assert finished["event"] == "call_finished" and "ms" in finished


async def test_streams_end_when_the_last_event_is_read():
    with capture_logs() as logs:
        assert [step async for step in steps(ANA, "DSP-2")] == [1, 2]
    assert [entry["event"] for entry in logs] == ["call_started", "call_finished"]


async def test_failures_are_logged_and_raised():
    with capture_logs() as logs, pytest.raises(ValueError):
        await broken("DSP-3")
    assert logs[-1]["event"] == "call_failed" and logs[-1]["error"] == "ValueError"


async def test_llm_calls_log_tokens_without_prompts():
    logger, run_id = LlmLogger(), uuid4()
    message = AIMessage(
        "secret answer",
        response_metadata={"model_name": "claude-opus-5-5", "stop_reason": "end_turn"},
        usage_metadata={"input_tokens": 12, "output_tokens": 3, "total_tokens": 15},
    )
    with capture_logs() as logs:
        await logger.on_chat_model_start({}, [[message]], run_id=run_id)
        await logger.on_llm_end(
            LLMResult(generations=[[ChatGeneration(message=message)]]), run_id=run_id
        )
    finished = logs[-1]
    assert finished["event"] == "llm_call_finished" and finished["layer"] == "llm"
    assert (finished["input_tokens"], finished["output_tokens"]) == (12, 3)
    assert finished["stop_reason"] == "end_turn"
    assert "secret" not in str(logs)


def test_request_and_run_ids_travel_to_the_mcp_server():
    structlog.contextvars.clear_contextvars()
    assert _trace_headers() == {}
    structlog.contextvars.bind_contextvars(request_id="abc", run_id=7, user="ana")
    try:
        assert _trace_headers() == {"X-Request-ID": "abc", "X-Run-ID": "7"}
    finally:
        structlog.contextvars.clear_contextvars()


def test_libraries_log_warnings_only_in_the_same_format(capsys):
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        configure_logging("DEBUG")
        library = logging.getLogger("some.library")
        library.debug("connect_tcp.started")
        library.warning("retrying")
    finally:
        root.handlers, root.level = saved
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert lines == [
        {
            "event": "retrying",
            "logger": "some.library",
            "level": "warning",
            "timestamp": lines[0]["timestamp"],
        }
    ]
