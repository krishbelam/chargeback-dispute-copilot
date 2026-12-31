"""Connection pool and a small forward-only migration runner."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import structlog
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from pgvector.psycopg import register_vector_async
from psycopg import AsyncConnection, AsyncCursor
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from copilot.config import Settings, get_settings

log = structlog.get_logger(layer="db")
Pool = AsyncConnectionPool[AsyncConnection[DictRow]]
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
_MIGRATION_LOCK = 7_203_114


async def _configure(conn: AsyncConnection[Any]) -> None:
    await register_vector_async(conn)


class LoggedCursor(AsyncCursor[Any]):
    """Logs every statement at DEBUG: the SQL with placeholders, never the values."""

    async def execute(self, query: Any, params: Any = None, **kwargs: Any) -> Any:
        started, error = time.perf_counter(), None
        try:
            return await super().execute(query, params, **kwargs)
        except Exception as exc:
            error = type(exc).__name__
            raise
        finally:
            text = query if isinstance(query, str) else type(query).__name__
            if text:  # the pool's health check sends an empty statement
                log.debug(
                    "db_query",
                    sql=" ".join(text.split())[:120],
                    rows=self.rowcount,
                    ms=round((time.perf_counter() - started) * 1000, 1),
                    **({"error": error} if error else {}),
                )


def make_pool(settings: Settings, *, vector: bool = True, max_size: int = 10) -> Pool:
    """Autocommit matches what the LangGraph checkpointer needs."""
    return AsyncConnectionPool(
        settings.database_url.get_secret_value(),
        min_size=1,
        max_size=max_size,
        open=False,
        timeout=10,
        # Tells type checkers the connections return dict rows; kwargs does it at runtime.
        connection_class=AsyncConnection[DictRow],
        configure=_configure if vector else None,
        check=Pool.check_connection,
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "prepare_threshold": 0,
            "cursor_factory": LoggedCursor,
        },
    )


async def migrate(settings: Settings, directory: Path = MIGRATIONS) -> list[str]:
    """Apply pending SQL files, once each, even when several replicas start together."""
    files = {p.name: p.read_bytes() for p in sorted(directory.glob("*.sql"))}  # noqa: ASYNC240
    applied: list[str] = []
    async with await AsyncConnection[DictRow].connect(
        settings.database_url.get_secret_value(),
        autocommit=True,
        prepare_threshold=0,
        row_factory=dict_row,
    ) as conn:
        # A session lock, not a transaction: LangGraph's setup builds indexes concurrently.
        await conn.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK,))
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        rows = await (await conn.execute("SELECT name FROM schema_migrations")).fetchall()
        done = {row["name"] for row in rows}
        for name, sql in files.items():
            if name not in done:
                async with conn.transaction():
                    await conn.execute(sql, prepare=False)  # several statements in one file
                    await conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (name,))
                applied.append(name)
        await AsyncPostgresSaver(conn).setup()  # LangGraph versions its own tables
    log.info("migrations_applied", files=applied)
    return applied


if __name__ == "__main__":
    asyncio.run(migrate(get_settings()))
