"""SQL for disputes, evidence and submissions. The tenant always comes from verified identity."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from psycopg.types.json import Jsonb

from copilot.db import Pool
from copilot.telemetry import traced


class NotFound(Exception):
    pass


class Rejected(Exception):
    """A business rule does not allow this submission."""


_DISPUTE = """
SELECT d.id, d.order_id, d.reason, d.amount::text, d.currency, d.opened_on::text,
       d.respond_by::text, d.respond_by - current_date AS days_left, d.cardholder_claim,
       s.decision AS submitted_decision
FROM disputes d LEFT JOIN submissions s ON s.tenant = d.tenant AND s.dispute_id = d.id
WHERE d.tenant = %(tenant)s
"""


async def _rows(pool: Pool, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        return [dict(r) for r in await (await conn.execute(sql, params)).fetchall()]


@traced("repository")
async def list_disputes(pool: Pool, tenant: str) -> list[dict[str, Any]]:
    sql = _DISPUTE + " ORDER BY s.decision IS NOT NULL, d.respond_by, d.id LIMIT 200"
    return await _rows(pool, sql, {"tenant": tenant})


@traced("repository")
async def get_dispute(pool: Pool, tenant: str, dispute_id: str) -> dict[str, Any]:
    rows = await _rows(pool, _DISPUTE + " AND d.id = %(id)s", {"tenant": tenant, "id": dispute_id})
    if not rows:
        raise NotFound("dispute not found")
    return rows[0]


@traced("repository")
async def get_records(
    pool: Pool, tenant: str, dispute_id: str, kinds: list[str]
) -> list[dict[str, Any]]:
    """Records of the order behind this dispute, and of no other order."""
    rows = await _rows(
        pool,
        "SELECT r.id, r.kind, r.data FROM records r JOIN disputes d"
        " ON d.tenant = r.tenant AND d.order_id = r.order_id"
        " WHERE d.tenant = %(tenant)s AND d.id = %(id)s AND r.kind = ANY(%(kinds)s)"
        " ORDER BY r.id",
        {"tenant": tenant, "id": dispute_id, "kinds": kinds},
    )
    return [{"id": r["id"], "kind": r["kind"], **r["data"]} for r in rows]


@traced("repository")
async def add_record(
    pool: Pool, tenant: str, order_id: str, record_id: str, kind: str, data: dict[str, Any]
) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO records (tenant, id, order_id, kind, data) VALUES (%s, %s, %s, %s, %s)"
            " ON CONFLICT (tenant, id) DO NOTHING",
            (tenant, record_id, order_id, kind, Jsonb(data)),
        )


@traced("repository")
async def submit(
    pool: Pool,
    tenant: str,
    dispute_id: str,
    *,
    decision: str,
    letter: str,
    evidence_ids: list[str],
    prepared_by: str,
    approved_by: str,
) -> dict[str, Any]:
    """Record the answer once. Repeating the same answer returns the first result."""
    dispute = await get_dispute(pool, tenant, dispute_id)
    content = json.dumps([decision, letter, evidence_ids])
    digest = hashlib.sha256(content.encode()).hexdigest()
    params = {
        "tenant": tenant,
        "id": dispute_id,
        "decision": decision,
        "letter": letter,
        "evidence": evidence_ids,
        "digest": digest,
        "prepared": prepared_by,
        "approved": approved_by,
    }
    find = (
        "SELECT id, decision, content_hash FROM submissions"
        " WHERE tenant = %(tenant)s AND dispute_id = %(id)s"
    )
    rows = await _rows(pool, find, params)
    if not rows:
        if dispute["days_left"] < 0:
            raise Rejected(f"the response deadline {dispute['respond_by']} has passed")
        if approved_by == prepared_by:
            raise Rejected("the approver must not be the person who prepared the response")
        await _rows(
            pool,
            "INSERT INTO submissions (tenant, dispute_id, decision, letter, evidence_ids,"
            " content_hash, prepared_by, approved_by) VALUES (%(tenant)s, %(id)s, %(decision)s,"
            " %(letter)s, %(evidence)s, %(digest)s, %(prepared)s, %(approved)s)"
            " ON CONFLICT (tenant, dispute_id) DO NOTHING RETURNING id",
            params,
        )
        rows = await _rows(pool, find, params)
    if rows[0]["content_hash"] != digest:
        raise Rejected("this dispute was already answered with a different response")
    return {
        "submission": f"SUB-{rows[0]['id']:05d}",
        "decision": rows[0]["decision"],
        "status": "submitted",
    }
