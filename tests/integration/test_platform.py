"""Database, Redis and the MCP server. The server must protect itself, whatever the agent does."""

import asyncio
import json

import httpx
import pytest
from redis.asyncio import Redis

from copilot import repository, retrieval
from copilot.agent.tools import ToolGateway
from copilot.db import migrate
from copilot.embeddings import HashEmbedder
from copilot.limits import DisputeBusy, LimitExceeded, Limits
from copilot.security import Principal, action_digest
from tests.conftest import REDIS_URL

pytestmark = pytest.mark.integration
ANA = Principal("demo-shop", "ana", "analyst")
ANSWER = {"decision": "accept", "letter": "The merchant accepts.", "evidence_ids": []}


@pytest.fixture
async def gateway(settings):
    gateway = ToolGateway(settings)
    await gateway.load()
    return gateway


async def test_migrations_are_idempotent_and_safe_in_parallel(settings):
    assert await asyncio.gather(*(migrate(settings) for _ in range(3))) == [[], [], []]


async def test_ingest_embeds_only_changes_and_removes_stale_chunks(pool, tmp_path):
    embedder = HashEmbedder()
    assert (await retrieval.ingest(pool, embedder, retrieval.PLAYBOOKS))["embedded"] == 0
    for path in retrieval.PLAYBOOKS.glob("*.md"):
        (tmp_path / path.name).write_bytes(path.read_bytes())
    with (tmp_path / "fraud.md").open("a") as file:
        file.write("\n## Extra\nnew section\n")
    assert (await retrieval.ingest(pool, embedder, tmp_path))["embedded"] == 1
    assert (await retrieval.ingest(pool, embedder, retrieval.PLAYBOOKS))["removed"] == 1


@pytest.mark.parametrize("query", ["the", "!!!", "'; DROP TABLE disputes; --", "a & | ! ()"])
async def test_search_survives_odd_queries(pool, query):
    assert isinstance(await retrieval.search(pool, HashEmbedder(), query), list)


async def test_search_finds_the_right_playbook(pool):
    found = await retrieval.search(pool, HashEmbedder(), "refund credit not processed failed")
    assert found[0]["source_id"].startswith("policy:credit-not-processed")


async def test_rate_limit_and_budget(settings):
    redis = Redis.from_url(REDIS_URL)
    tight = settings.model_copy(
        update={"rate_limit_per_minute": 2, "tenant_daily_token_budget": 50}
    )
    limits = Limits(redis, tight)
    # Six calls exceed two per minute even when a minute boundary falls in between.
    with pytest.raises(LimitExceeded, match="rate limit"):
        for _ in range(6):
            await limits.check(Principal("limits", "u", "analyst"))
    await limits.record_tokens("limits", 50)
    with pytest.raises(LimitExceeded, match="budget"):
        await limits.check(Principal("limits", "someone-else", "analyst"))
    await limits.check(Principal("another", "u", "analyst"))
    async with limits.dispute_lock("t", "d"):
        async with limits.dispute_lock("other-tenant", "d"):
            pass
        with pytest.raises(DisputeBusy):
            async with limits.dispute_lock("t", "d"):
                pass
    await redis.aclose()


async def test_mcp_needs_a_token(settings):
    async with httpx.AsyncClient() as client:
        assert (await client.post(settings.mcp_url, json={})).status_code == 401
        health = await client.get(settings.mcp_url.replace("/mcp", "/healthz"))
    assert health.status_code == 200


async def test_the_model_never_sees_the_write_tool_or_an_id_argument(gateway):
    names = {t.name for t in gateway.read_tools}
    assert len(names) == 7
    assert "submit_response" not in names
    arguments = {name for tool in gateway.read_tools for name in tool.args}
    assert arguments == {"query"}


async def test_tools_return_only_this_dispute_of_this_tenant(gateway):
    text, ok = await gateway.call(ANA, "DSP-1001", "get_order_details", {})
    assert ok
    assert {r["order_id"] for r in json.loads(text)["records"]} == {"ORD-1001"}
    stranger = Principal("nobody", "x", "analyst")
    assert (
        json.loads((await gateway.call(stranger, "DSP-1001", "get_delivery", {}))[0])["records"]
        == []
    )


async def test_submit_without_approval_is_refused_twice(gateway, monkeypatch):
    text, ok = await gateway.call(ANA, "DSP-1002", "submit_response", ANSWER)
    assert not ok
    assert "not available" in text  # the client refuses
    monkeypatch.setattr(
        "copilot.agent.tools.action_digest",
        lambda n, a: action_digest(n, a | {"decision": "contest"}),
    )
    text, ok = await gateway.call(ANA, "DSP-1002", "submit_response", ANSWER, "omar")
    assert not ok
    assert "not approved" in text  # and so does the server, for any changed argument


async def test_submission_rules(gateway, pool):
    send = gateway.call
    text, ok = await send(ANA, "DSP-1003", "submit_response", ANSWER, "ana")
    assert not ok
    assert "must not be the person" in text

    first = await send(ANA, "DSP-1003", "submit_response", ANSWER, "omar")
    assert first[1]
    assert await send(ANA, "DSP-1003", "submit_response", ANSWER, "omar") == first  # safe retry
    changed = ANSWER | {"letter": "Something else."}
    text, ok = await send(ANA, "DSP-1003", "submit_response", changed, "omar")
    assert not ok
    assert "different response" in text

    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE disputes SET respond_by = current_date - 1 WHERE tenant = 'demo-shop' AND id = 'DSP-1005'"
        )
    text, ok = await send(ANA, "DSP-1005", "submit_response", ANSWER, "omar")
    assert not ok
    assert "deadline" in text


async def test_parallel_submissions_create_one_row(pool):
    async def go(letter):
        try:
            await repository.submit(
                pool,
                "demo-shop",
                "DSP-1007",
                decision="accept",
                letter=letter,
                evidence_ids=[],
                prepared_by="ana",
                approved_by="omar",
            )
            return "sent"
        except repository.Rejected:
            return "rejected"

    results = await asyncio.gather(*(go(f"letter {i}") for i in range(6)))
    assert sorted(results) == ["rejected"] * 5 + ["sent"]


async def test_unreachable_server_becomes_a_tool_error(gateway, settings):
    gateway._settings = settings.model_copy(update={"mcp_url": "http://127.0.0.1:9/mcp"})
    assert await gateway.call(ANA, "DSP-1001", "get_refunds", {}) == (
        "the tool service is unavailable",
        False,
    )
