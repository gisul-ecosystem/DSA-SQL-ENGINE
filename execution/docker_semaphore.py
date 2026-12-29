"""
Cross-process semaphore for limiting simultaneous container starts.

Uses a Redis list as a counting semaphore shared across all worker processes:
- BRPOP to acquire a slot (blocks if none available)
- LPUSH to release a slot

Compile turns are shared between languages instead: see jobqueue/fair_share.py.
"""

import logging
import time
from contextlib import asynccontextmanager

from jobqueue.redis_client import get_redis
from config.limits import DOCKER_RUN_CONCURRENCY
from observability import metrics

log = logging.getLogger(__name__)

_RUN_KEY = "docker_run_semaphore"
_ACQUIRE_TIMEOUT = 120  # seconds


def _make_semaphore(key: str, concurrency: int):
    """Factory that returns a context-manager using a named Redis semaphore."""

    @asynccontextmanager
    async def _semaphore():
        r = get_redis()

        # Checked on every acquire, not once per process: Redis runs without
        # persistence, so after a Redis restart the slots are gone and must be
        # recreated, or every job would wait _ACQUIRE_TIMEOUT and fail.
        if await r.setnx(f"{key}:init", "1"):
            await r.delete(key)
            await r.rpush(key, *["t"] * concurrency)
            log.info("%s: initialized with %d slots", key, concurrency)

        started = time.perf_counter()
        result = await r.brpop(key, timeout=_ACQUIRE_TIMEOUT)
        if result is None:
            metrics.semaphore_wait_duration_seconds.labels(key, "timeout").observe(
                time.perf_counter() - started
            )
            raise RuntimeError(f"Timed out waiting for {key} slot after {_ACQUIRE_TIMEOUT}s")
        metrics.semaphore_wait_duration_seconds.labels(key, "success").observe(
            time.perf_counter() - started
        )

        try:
            yield
        finally:
            await r.lpush(key, "t")

    return _semaphore


docker_run_semaphore = _make_semaphore(_RUN_KEY, DOCKER_RUN_CONCURRENCY)
