"""Shared fixtures. Integration tests use a throwaway database and Redis database 15."""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from urllib.parse import urlsplit, urlunsplit

# LiteLLM loads .env into os.environ on import unless this is set, and a developer's
# .env (a local model, say) would then reach every test. Set it before anything imports it.
os.environ["LITELLM_MODE"] = "PRODUCTION"

import httpx
import psycopg
import pytest
import uvicorn
from psycopg import sql
from redis.asyncio import Redis

from copilot.api.main import create_app
from copilot.config import ApiKey, Settings
from copilot.db import Pool, make_pool, migrate
from copilot.mcp_server import create_app as create_mcp_app
from copilot.security import hash_key
from copilot.seed import seed

ADMIN_DSN = os.getenv("TEST_DATABASE_URL", "postgresql://copilot:copilot@localhost:5432/copilot")
REDIS_URL = os.getenv("TEST_REDIS_URL", "redis://localhost:6379/15")

KEYS = {
    "ana": ("demo-shop", "analyst"),
    "omar": ("demo-shop", "approver"),
    "gus": ("other-shop", "approver"),
}


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "environment": "test",
        "redis_url": REDIS_URL,
        "rate_limit_per_minute": 10_000,
        "api_keys": [
            ApiKey(key_sha256=hash_key(f"{user}-key"), tenant=tenant, user=user, role=role)
            for user, (tenant, role) in KEYS.items()
        ],
    }
    return Settings(_env_file=None, **(values | overrides))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def serve(app: object) -> tuple[uvicorn.Server, threading.Thread, int]:
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("test server did not start")
        time.sleep(0.02)
    return server, thread, port


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    name = f"copilot_test_{os.getpid()}"
    try:
        admin = psycopg.connect(ADMIN_DSN, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        if os.getenv("CI"):
            raise  # in CI a missing database is a failure, never a skip
        pytest.skip(f"PostgreSQL is not available: {exc}")
    with admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        yield urlunsplit(urlsplit(ADMIN_DSN)._replace(path=f"/{name}"))
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture(scope="session")
async def settings(database_url: str) -> AsyncIterator[Settings]:
    base = make_settings(database_url=database_url)
    await migrate(base)
    await seed(base)
    redis = Redis.from_url(REDIS_URL)
    await redis.flushdb()
    server, thread, port = serve(create_mcp_app(base))
    yield base.model_copy(update={"mcp_url": f"http://127.0.0.1:{port}/mcp"})
    server.should_exit = True
    thread.join(timeout=10)
    await redis.flushdb()
    await redis.aclose()


@pytest.fixture(scope="session")
async def pool(settings: Settings) -> AsyncIterator[Pool]:
    pool = make_pool(settings)
    try:
        await pool.open(wait=True)
        yield pool
    finally:
        await pool.close()


@pytest.fixture(scope="session")
async def api(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    """The real API on a real port, talking to the real MCP server."""
    server, thread, port = serve(create_app(settings))
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
        yield client
    server.should_exit = True
    thread.join(timeout=10)


def auth(user: str) -> dict[str, str]:
    return {"X-API-Key": f"{user}-key"}
