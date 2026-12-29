"""
Fair sharing of worker slots and compile turns between languages.

Rule: when a slot frees up, it goes to the waiting language with the fewest jobs
running; ties go to the job that has waited longest. A busy language can use
every slot while the others are idle, but it can never hold up another language
that has nothing running: that one is next in line.

State lives in Redis because the slots are spread over several worker processes.
Every entry has a lease that its owner keeps renewing, so whatever a crashed
worker held is given back after LEASE_SECONDS.
"""

import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager

from config.limits import COMPILE_CONCURRENCY
from jobqueue.job import queue_key_for_language
from jobqueue.redis_client import get_redis
from observability import metrics

log = logging.getLogger(__name__)

LEASE_SECONDS = 30
RENEW_SECONDS = 10
COMPILE_WAIT_TIMEOUT_SECONDS = 120

# Tokens are "<language>:<uuid>", which lets the scripts count by language.
RUNNING_KEY = "exec:fair:running"            # zset: token -> lease expiry
COMPILE_LEASES_KEY = "exec:fair:compile:leases"    # zset: token -> lease expiry (holders and waiters)
COMPILE_HOLDERS_KEY = "exec:fair:compile:holders"  # set: tokens compiling now
COMPILE_WAITERS_KEY = "exec:fair:compile:waiters"  # zset: token -> arrival number
COMPILE_ARRIVALS_KEY = "exec:fair:compile:arrivals"
COMPILE_GRANT_PREFIX = "exec:fair:compile:grant:"

_LUA_COMMON = """
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local function count_by_language(tokens)
    local counts = {}
    for _, token in ipairs(tokens) do
        local language = string.match(token, '^[^:]+')
        counts[language] = (counts[language] or 0) + 1
    end
    return counts
end
"""

# KEYS: running, then one queue per language.
# ARGV: lease seconds, claim id, then the languages in the same order as the queues.
# "enqueued_at" is the last field enqueue() writes, so it is read from the end of
# the job instead of decoding the whole payload.
_LUA_CLAIM = _LUA_COMMON + """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
local running = count_by_language(redis.call('ZRANGE', KEYS[1], 0, -1))
local best, best_running, best_since
for i = 2, #KEYS do
    local job = redis.call('LINDEX', KEYS[i], -1)
    if job then
        local count = running[ARGV[i + 1]] or 0
        local since = tonumber(string.match(job, '"enqueued_at": ([%d%.]+)}$')) or 0
        if not best or count < best_running or (count == best_running and since < best_since) then
            best, best_running, best_since = i, count, since
        end
    end
end
if not best then
    return false
end
local token = ARGV[best + 1] .. ':' .. ARGV[2]
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[1]), token)
return {token, redis.call('RPOP', KEYS[best])}
"""

_LUA_RENEW = _LUA_COMMON + """
return redis.call('ZADD', KEYS[1], now + tonumber(ARGV[1]), ARGV[2])
"""

# Hands free compile turns to waiters. A granted waiter is woken through its own list.
# KEYS: leases, holders, waiters, arrivals. ARGV: action, token, limit, lease seconds, grant prefix.
_LUA_COMPILE = _LUA_COMMON + """
local leases, holders, waiters, arrivals = KEYS[1], KEYS[2], KEYS[3], KEYS[4]
local action, token, limit, lease, prefix = ARGV[1], ARGV[2], tonumber(ARGV[3]), tonumber(ARGV[4]), ARGV[5]

local function forget(gone)
    redis.call('ZREM', leases, gone)
    redis.call('SREM', holders, gone)
    redis.call('ZREM', waiters, gone)
end

if action == 'enter' then
    redis.call('ZADD', leases, now + lease, token)
    redis.call('ZADD', waiters, redis.call('INCR', arrivals), token)
elseif action == 'leave' then
    forget(token)
    redis.call('DEL', prefix .. token)
end

for _, gone in ipairs(redis.call('ZRANGEBYSCORE', leases, '-inf', now)) do
    forget(gone)
end

local held = redis.call('SMEMBERS', holders)
local compiling = count_by_language(held)
local free = limit - #held
while free > 0 do
    local best, best_language, best_count
    -- Oldest first, so on a tie the first one found has waited longest.
    for _, waiting in ipairs(redis.call('ZRANGE', waiters, 0, -1)) do
        local language = string.match(waiting, '^[^:]+')
        local count = compiling[language] or 0
        if not best or count < best_count then
            best, best_language, best_count = waiting, language, count
        end
    end
    if not best then
        break
    end
    redis.call('ZREM', waiters, best)
    redis.call('SADD', holders, best)
    redis.call('LPUSH', prefix .. best, '1')
    redis.call('EXPIRE', prefix .. best, 300)
    compiling[best_language] = best_count + 1
    free = free - 1
end
return 1
"""


async def _keep_lease(key: str, token: str) -> None:
    while True:
        await asyncio.sleep(RENEW_SECONDS)
        try:
            await get_redis().eval(_LUA_RENEW, 1, key, LEASE_SECONDS, token)
        except Exception:
            log.warning("Could not renew lease", extra={"operation": "renew_lease"}, exc_info=True)


async def _stop(task: asyncio.Task) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# ---------------------------------------------------------------------------
# Worker slots
# ---------------------------------------------------------------------------

async def _claim(languages: tuple[str, ...]) -> tuple[str, str] | None:
    keys = [queue_key_for_language(language) for language in languages]
    claimed = await get_redis().eval(
        _LUA_CLAIM, 1 + len(keys), RUNNING_KEY, *keys, LEASE_SECONDS, uuid.uuid4().hex, *languages
    )
    return (claimed[0], claimed[1]) if claimed else None


async def next_job(languages: tuple[str, ...], timeout: int) -> tuple[str, str] | None:
    """
    The next job by the fair-share rule, as (token, job JSON), or None if nothing
    arrives within *timeout* seconds. Run the job inside `running(token)`.
    """
    claimed = await _claim(languages)
    if claimed:
        return claimed

    # Nothing is waiting, so there is no choice to make: take whatever comes first.
    r = get_redis()
    item = await r.brpop([queue_key_for_language(language) for language in languages], timeout=timeout)
    if item is None:
        return None
    queue_key, job_data = item
    language = next(l for l in languages if queue_key_for_language(l) == queue_key)
    token = f"{language}:{uuid.uuid4().hex}"
    try:
        await r.eval(_LUA_RENEW, 1, RUNNING_KEY, LEASE_SECONDS, token)
    except Exception:
        # The job is already off the queue: run it uncounted rather than lose it.
        log.warning("Could not record running job", extra={"operation": "claim"}, exc_info=True)
    return token, job_data


@asynccontextmanager
async def running(token: str):
    """Counts the job as running for its language until the block ends."""
    renewal = asyncio.create_task(_keep_lease(RUNNING_KEY, token))
    try:
        yield
    finally:
        await _stop(renewal)
        try:
            await get_redis().zrem(RUNNING_KEY, token)
        except Exception:
            log.warning("Could not release slot; its lease will expire", extra={"operation": "release"}, exc_info=True)


# ---------------------------------------------------------------------------
# Compile turns
# ---------------------------------------------------------------------------

async def _compile_turns(action: str, token: str) -> None:
    await get_redis().eval(
        _LUA_COMPILE,
        4, COMPILE_LEASES_KEY, COMPILE_HOLDERS_KEY, COMPILE_WAITERS_KEY, COMPILE_ARRIVALS_KEY,
        action, token, COMPILE_CONCURRENCY, LEASE_SECONDS, COMPILE_GRANT_PREFIX,
    )


@asynccontextmanager
async def compile_turn(language: str):
    """Limits compilers running at once to COMPILE_CONCURRENCY, shared fairly between languages."""
    token = f"{language}:{uuid.uuid4().hex}"
    started = time.perf_counter()
    renewal = asyncio.create_task(_keep_lease(COMPILE_LEASES_KEY, token))
    try:
        await _compile_turns("enter", token)
        while not await get_redis().blpop(COMPILE_GRANT_PREFIX + token, timeout=5):
            if time.perf_counter() - started > COMPILE_WAIT_TIMEOUT_SECONDS:
                metrics.semaphore_wait_duration_seconds.labels("compile_semaphore", "timeout").observe(
                    time.perf_counter() - started
                )
                raise RuntimeError(f"Timed out waiting to compile after {COMPILE_WAIT_TIMEOUT_SECONDS}s")
            # Picks up turns held by a crashed worker once their leases expire.
            await _compile_turns("check", token)
        metrics.semaphore_wait_duration_seconds.labels("compile_semaphore", "success").observe(
            time.perf_counter() - started
        )
        yield
    finally:
        await _stop(renewal)
        try:
            await _compile_turns("leave", token)
        except Exception:
            log.warning("Could not release compile turn; its lease will expire", extra={"operation": "release"}, exc_info=True)
