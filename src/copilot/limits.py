"""Redis-backed rate limits, token budgets and per-dispute locks."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from redis.asyncio import Redis
from redis.exceptions import LockError

from copilot.config import Settings
from copilot.security import Principal

log = structlog.get_logger(layer="redis")


class LimitExceeded(Exception):
    def __init__(self, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class DisputeBusy(Exception):
    """Another request is already running on this dispute."""


class Limits:
    def __init__(self, redis: Redis, settings: Settings) -> None:
        self._redis = redis
        self._settings = settings

    async def check(self, principal: Principal) -> None:
        now = int(time.time())
        key = f"rate:{principal.tenant}:{principal.user}:{now // 60}"
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, 120)
            count, _ = await pipe.execute()
        used = int(await self._redis.get(self._budget_key(principal.tenant, now)) or 0)
        log.debug("limits_checked", requests_this_minute=count, tokens_today=used)
        if count > self._settings.rate_limit_per_minute:
            log.info("limit_exceeded", limit="rate", requests_this_minute=count)
            raise LimitExceeded("rate limit exceeded", 60 - now % 60)
        if used >= self._settings.tenant_daily_token_budget:
            log.info("limit_exceeded", limit="daily_tokens", tokens_today=used)
            raise LimitExceeded("daily token budget exceeded", 86_400 - now % 86_400)

    async def record_tokens(self, tenant: str, tokens: int) -> None:
        if tokens <= 0:
            return
        key = self._budget_key(tenant, int(time.time()))
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incrby(key, tokens)
            pipe.expire(key, 2 * 86_400)
            await pipe.execute()
        log.debug("tokens_recorded", tenant=tenant, tokens=tokens)

    @asynccontextmanager
    async def dispute_lock(self, tenant: str, dispute_id: str) -> AsyncIterator[None]:
        """One operation at a time per dispute, across every API replica."""
        # The lock outlives the longest allowed run.
        timeout = self._settings.run_timeout_seconds + 30
        lock = self._redis.lock(f"lock:dispute:{tenant}:{dispute_id}", timeout=timeout)
        if not await lock.acquire(blocking=False):
            log.info("dispute_busy", dispute_id=dispute_id)
            raise DisputeBusy
        log.debug("dispute_locked", dispute_id=dispute_id, timeout=timeout)
        try:
            yield
        finally:
            try:
                await lock.release()
                log.debug("dispute_unlocked", dispute_id=dispute_id)
            except LockError:
                # It expired; another request may own it now.
                log.warning("dispute_lock_expired", dispute_id=dispute_id)

    @staticmethod
    def _budget_key(tenant: str, now: int) -> str:
        return f"budget:{tenant}:{now // 86_400}"
