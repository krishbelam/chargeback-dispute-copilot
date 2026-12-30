"""Whole system over HTTP: API, workflow, MCP server, PostgreSQL and Redis. Only the LLM is replaced."""

import asyncio
import json

import pytest

from scripts.make_samples import write_pdf
from tests.conftest import auth

pytestmark = pytest.mark.integration


async def analyze(api, dispute, user="ana"):
    response = await api.post(f"/v1/disputes/{dispute}/analyze", headers=auth(user))
    assert response.status_code == 200, response.text
    return response.json()


async def review(api, dispute, run_id, action, user="omar", comment=""):
    body = {"run_id": run_id, "action": action, "comment": comment}
    return await api.post(f"/v1/disputes/{dispute}/review", json=body, headers=auth(user))


async def count(pool, dispute):
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT count(*) AS n FROM submissions WHERE tenant = 'demo-shop' AND dispute_id = %s",
            (dispute,),
        )
        return (await cursor.fetchone())["n"]


async def test_operational_endpoints(api):
    for path in ("/healthz", "/readyz", "/metrics", "/"):
        assert (await api.get(path)).status_code == 200, path


async def test_api_key_is_required(api):
    assert (await api.get("/v1/disputes")).status_code == 401


async def test_list_and_first_view(api):
    disputes = (await api.get("/v1/disputes", headers=auth("ana"))).json()
    assert len(disputes) == 16
    view = (await api.get("/v1/disputes/DSP-1009", headers=auth("ana"))).json()
    assert view["status"] == "new"


async def test_full_flow_with_two_people(api, pool):
    case = await analyze(api, "DSP-1009")
    assert case["status"] == "awaiting_review"
    assert case["draft"]["decision"] == "contest"
    assert case["can_approve"]
    assert "refund:ORD-1009" in case["letter"]
    run = case["run_id"]

    assert (await review(api, "DSP-1009", run, "approve", user="ana")).status_code == 403
    assert (
        await review(api, "DSP-1009", run, "approve", user="gus")
    ).status_code == 409  # own copy, no run
    assert (await review(api, "DSP-1009", run + 999, "approve")).status_code == 409
    assert (await review(api, "DSP-1009", run, "revise")).status_code == 422  # comment missing
    assert await count(pool, "DSP-1009") == 0

    revised = (await review(api, "DSP-1009", run, "revise", comment="shorter")).json()
    assert revised["status"] == "awaiting_review"

    sent = (await review(api, "DSP-1009", run, "approve")).json()
    assert sent["status"] == "submitted"
    assert sent["submission"]["submission"].startswith("SUB-")
    assert await count(pool, "DSP-1009") == 1
    again = await api.post("/v1/disputes/DSP-1009/analyze", headers=auth("ana"))
    assert again.status_code == 409

    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT event, actor FROM audit_log WHERE tenant = 'demo-shop' AND dispute_id = 'DSP-1009' ORDER BY id"
        )
        trail = [(r["event"], r["actor"]) for r in await cursor.fetchall()]
    assert trail == [("analysis_started", "ana"), ("revise", "omar"), ("approve", "omar")]


async def test_nobody_approves_their_own_analysis(api):
    case = await analyze(api, "DSP-1011", user="omar")
    response = await review(api, "DSP-1011", case["run_id"], "approve", user="omar")
    assert response.status_code == 403


async def test_simultaneous_approvals_send_once(api, pool):
    case = await analyze(api, "DSP-1013")
    responses = await asyncio.gather(
        *(review(api, "DSP-1013", case["run_id"], "approve") for _ in range(5))
    )
    assert sorted(r.status_code for r in responses) == [200, 409, 409, 409, 409]
    assert await count(pool, "DSP-1013") == 1


async def test_an_old_draft_cannot_be_approved(api):
    old = await analyze(api, "DSP-1006")
    new = await analyze(api, "DSP-1006")
    assert (await review(api, "DSP-1006", old["run_id"], "approve")).status_code == 409
    dismissed = await review(api, "DSP-1006", new["run_id"], "dismiss")
    assert dismissed.json()["status"] == "dismissed"


async def test_tenants_are_separate(api):
    await analyze(api, "DSP-1008")
    other = (await api.get("/v1/disputes/DSP-1008", headers=auth("gus"))).json()
    assert other["status"] == "new"
    assert (await api.get("/v1/disputes/DSP-9999", headers=auth("ana"))).status_code == 404


async def test_uploaded_document_becomes_evidence(api, tmp_path):
    path = tmp_path / "pod.pdf"
    url = "/v1/disputes/DSP-1004/documents"
    for order, matches in (("ORD-1004", True), ("ORD-9999", False)):
        write_pdf(path, "Proof of delivery", [f"Order: {order}", "Signed by: A. Example"])
        files = {"file": ("x.pdf", path.read_bytes())}
        response = await api.post(url, files=files, headers=auth("ana"))
        assert response.status_code == 201, response.text
        assert response.json()["matches_order"] is matches
    kinds = [e["kind"] for e in (await analyze(api, "DSP-1004"))["evidence"]]
    assert kinds.count("document") == 2
    bad = await api.post(url, files={"file": ("x.pdf", b"not a pdf")}, headers=auth("ana"))
    assert bad.status_code == 422


async def test_streaming_events(api):
    url = "/v1/disputes/DSP-1010/analyze/stream"
    async with api.stream("POST", url, headers=auth("ana")) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        lines = [line async for line in response.aiter_lines()]
    events = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
    steps = [e.get("step") for e in events if e["type"] == "step"]
    assert steps == ["investigate", "tools", "investigate", "draft", "verify"]
    assert events[0]["type"] == "started"
    assert events[-1]["type"] == "result"
    missing = await api.post("/v1/disputes/NOPE/analyze/stream", headers=auth("ana"))
    assert missing.status_code == 404
