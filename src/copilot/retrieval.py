"""Chunking, idempotent ingestion and hybrid search over pgvector + full text."""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import structlog

from copilot.config import get_settings
from copilot.db import Pool, make_pool
from copilot.embeddings import Embedder, make_embedder
from copilot.telemetry import traced

log = structlog.get_logger(layer="retrieval")
PLAYBOOKS = Path(__file__).resolve().parents[2] / "playbooks"

# Reciprocal rank fusion: a chunk's score is the sum of 1/(60 + rank) over both rankings.
_HYBRID_SQL = """
WITH semantic AS (
    SELECT source_id, row_number() OVER (ORDER BY embedding <=> %(vector)s) AS rank
    FROM playbook_chunks WHERE embedding_model = %(model)s
    ORDER BY embedding <=> %(vector)s LIMIT 20
), terms AS (
    SELECT to_tsquery('english', %(terms)s) AS query
), lexical AS (
    SELECT source_id, row_number() OVER (ORDER BY ts_rank_cd(search, query) DESC, source_id) AS rank
    FROM playbook_chunks, terms WHERE search @@ query
    ORDER BY rank LIMIT 20
)
SELECT c.source_id, c.title, c.content,
       (coalesce(1.0 / (60 + s.rank), 0) + coalesce(1.0 / (60 + l.rank), 0))::float8 AS score
FROM semantic s FULL JOIN lexical l USING (source_id)
JOIN playbook_chunks c USING (source_id)
ORDER BY score DESC, c.source_id LIMIT %(limit)s
"""


@dataclass(frozen=True, slots=True)
class Chunk:
    source_id: str
    title: str
    content: str


def chunk_markdown(name: str, text: str) -> list[Chunk]:
    """One chunk per '##' section, so each citation points at a section a person can open."""
    title_match = re.search(r"^# (.+)$", text, re.M)
    title = title_match.group(1).strip() if title_match else name
    chunks = []
    for section in re.split(r"^## ", text, flags=re.M)[1:]:
        heading, _, body = section.partition("\n")
        slug = re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-")
        chunks.append(Chunk(f"policy:{name}#{slug}", f"{title}: {heading.strip()}", body.strip()))
    return chunks


async def ingest(pool: Pool, embedder: Embedder, directory: Path) -> dict[str, int]:
    """Embed only what changed, and remove chunks whose source is gone."""
    chunks = [
        chunk
        for path in sorted(directory.glob("*.md"))  # noqa: ASYNC240
        for chunk in chunk_markdown(path.stem, path.read_text(encoding="utf-8"))
    ]
    hashes = {
        c.source_id: hashlib.sha256(f"{c.title}\n{c.content}".encode()).hexdigest() for c in chunks
    }
    async with pool.connection() as conn, conn.transaction():
        rows = await (
            await conn.execute(
                "SELECT source_id, content_hash, embedding_model FROM playbook_chunks"
            )
        ).fetchall()
        current = {r["source_id"]: (r["content_hash"], r["embedding_model"]) for r in rows}
        changed = [
            c for c in chunks if current.get(c.source_id) != (hashes[c.source_id], embedder.name)
        ]
        vectors = await embedder.embed([f"{c.title}\n{c.content}" for c in changed])
        for chunk, vector in zip(changed, vectors, strict=True):
            await conn.execute(
                "INSERT INTO playbook_chunks"
                " (source_id, title, content, content_hash, embedding_model, embedding)"
                " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (source_id) DO UPDATE SET"
                " title = excluded.title, content = excluded.content,"
                " content_hash = excluded.content_hash,"
                " embedding_model = excluded.embedding_model, embedding = excluded.embedding",
                (
                    chunk.source_id,
                    chunk.title,
                    chunk.content,
                    hashes[chunk.source_id],
                    embedder.name,
                    np.array(vector, dtype=np.float32),
                ),
            )
        removed = await conn.execute(
            "DELETE FROM playbook_chunks WHERE NOT source_id = ANY(%s)", (list(hashes),)
        )
    return {
        "embedded": len(changed),
        "unchanged": len(chunks) - len(changed),
        "removed": removed.rowcount,
    }


@traced("retrieval")
async def search(
    pool: Pool, embedder: Embedder, query: str, limit: int = 4
) -> list[dict[str, Any]]:
    vector = (await embedder.embed([query]))[0]
    words = dict.fromkeys(re.findall(r"[a-z0-9]+", query.lower()))
    async with pool.connection() as conn:
        cursor = await conn.execute(
            _HYBRID_SQL,
            {
                "vector": np.array(vector, dtype=np.float32),
                "model": embedder.name,
                "terms": " | ".join(words),
                "limit": limit,
            },
        )
        return [dict(row) for row in await cursor.fetchall()]


async def _main() -> None:
    """Load the playbooks into a migrated database, without any demo data."""
    settings = get_settings()
    pool = make_pool(settings)
    try:
        await pool.open(wait=True)
        log.info("playbooks_ingested", **await ingest(pool, make_embedder(settings), PLAYBOOKS))
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(_main())
