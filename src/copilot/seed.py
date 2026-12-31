"""Load the playbooks and synthetic disputes. Every name and number here is generated."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import structlog
from psycopg.types.json import Jsonb

from copilot.config import Settings, get_settings
from copilot.db import make_pool
from copilot.embeddings import make_embedder
from copilot.retrieval import PLAYBOOKS, ingest
from copilot.scenarios import build_cases

log = structlog.get_logger()
TENANTS = {"demo-shop": 1, "eval-shop": 4, "other-shop": 1}  # tenant: copies of each scenario


async def seed(settings: Settings) -> None:
    """Replace the synthetic tenants, so dates and deadlines stay current on every run."""
    today = datetime.now(UTC).date()
    pool = make_pool(settings)
    try:
        await pool.open(wait=True)
        async with pool.connection() as conn, conn.transaction():
            for table in ("submissions", "runs", "audit_log", "records", "disputes"):
                await conn.execute(f"DELETE FROM {table} WHERE tenant = ANY(%s)", (list(TENANTS),))  # noqa: S608
            for tenant, copies in TENANTS.items():
                for case in build_cases(today, copies):
                    d = case.dispute
                    await conn.execute(
                        "INSERT INTO disputes (tenant, id, order_id, reason, amount, currency,"
                        " opened_on, respond_by, cardholder_claim)"
                        " VALUES (%s, %s, %s, %s, %s, 'USD', %s, %s, %s)",
                        (
                            tenant,
                            case.dispute_id,
                            d["order_id"],
                            d["reason"],
                            d["amount"],
                            d["opened_on"],
                            d["respond_by"],
                            d["cardholder_claim"],
                        ),
                    )
                    for index, (kind, data) in enumerate(case.records, 1):
                        record_id = f"{kind}:{d['order_id']}-{index}"
                        await conn.execute(
                            "INSERT INTO records (tenant, id, order_id, kind, data)"
                            " VALUES (%s, %s, %s, %s, %s)",
                            (tenant, record_id, d["order_id"], kind, Jsonb(data)),
                        )
        log.info("seed_complete", **await ingest(pool, make_embedder(settings), PLAYBOOKS))
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(seed(get_settings()))
