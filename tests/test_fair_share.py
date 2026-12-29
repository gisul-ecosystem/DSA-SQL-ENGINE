"""
Tests for jobqueue/fair_share.py against a real Redis. They delete the engine's
keys, so point them at a throwaway Redis:

    TEST_REDIS_URL=redis://localhost:6379/0 python -m unittest tests.test_fair_share -v
"""

import asyncio
import json
import os
import unittest
from unittest import mock

if os.getenv("TEST_REDIS_URL"):
    os.environ["REDIS_URL"] = os.environ["TEST_REDIS_URL"]

from jobqueue import fair_share, redis_client
from jobqueue.job import LANGUAGE_QUEUES, enqueue


@unittest.skipUnless(os.getenv("TEST_REDIS_URL"), "set TEST_REDIS_URL to a throwaway Redis")
class FairShareTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        redis_client._redis = None  # each test has its own event loop
        self.redis = redis_client.get_redis()
        await self._clear()

    async def asyncTearDown(self):
        await self._clear()
        await self.redis.aclose()
        redis_client._redis = None

    async def _clear(self):
        keys = [key async for key in self.redis.scan_iter("exec:*")]
        if keys:
            await self.redis.delete(*keys)

    async def _add(self, *languages):
        for language in languages:
            # A payload that contains the text the scheduler looks for must not confuse it.
            await enqueue({"language": language, "source_code": '"enqueued_at": 1.0}'})

    async def _claim(self, timeout=1):
        claimed = await fair_share.next_job(LANGUAGE_QUEUES, timeout=timeout)
        return claimed and claimed[0]

    async def _claim_languages(self, count):
        return [(await self._claim()).split(":")[0] for _ in range(count)]

    # Worker slots

    async def test_idle_language_goes_before_a_busy_one(self):
        await self._add(*["python"] * 5, "csharp")
        self.assertEqual(await self._claim_languages(3), ["python", "csharp", "python"])

    async def test_ties_go_to_the_oldest_job(self):
        await self._add("csharp", "cpp", "python")
        self.assertEqual(await self._claim_languages(3), ["csharp", "cpp", "python"])

    async def test_one_language_can_use_every_slot(self):
        await self._add(*["java"] * 16)
        self.assertEqual(await self._claim_languages(16), ["java"] * 16)

    async def test_three_busy_languages_split_the_slots(self):
        for language in ("python", "java", "cpp"):
            await self._add(*[language] * 20)
        claimed = await self._claim_languages(16)
        self.assertEqual(sorted(claimed.count(l) for l in ("python", "java", "cpp")), [5, 5, 6])

    async def test_new_language_gets_the_next_free_slot(self):
        await self._add(*["python"] * 20)
        tokens = [await self._claim() for _ in range(16)]
        await self._add("csharp")
        async with fair_share.running(tokens[0]):
            pass  # one Python job finishes
        self.assertEqual(await self._claim_languages(1), ["csharp"])

    async def test_no_job_is_claimed_twice_or_lost(self):
        await self._add(*["python", "cpp", "csharp"] * 20)
        seen = []

        async def slot():
            while claimed := await fair_share.next_job(LANGUAGE_QUEUES, timeout=1):
                async with fair_share.running(claimed[0]):
                    seen.append(json.loads(claimed[1])["job_id"])
                    await asyncio.sleep(0.005)

        await asyncio.gather(*(slot() for _ in range(16)))
        self.assertEqual(len(seen), 60)
        self.assertEqual(len(set(seen)), 60)
        self.assertEqual(await self.redis.zcard(fair_share.RUNNING_KEY), 0)

    async def test_idle_worker_picks_up_a_new_job_at_once(self):
        waiting = asyncio.create_task(self._claim(timeout=5))
        await asyncio.sleep(0.2)
        await self._add("rust")
        token = await asyncio.wait_for(waiting, timeout=1)
        self.assertTrue(token.startswith("rust:"))
        self.assertEqual(await self.redis.zcard(fair_share.RUNNING_KEY), 1)

    async def test_empty_queue_returns_none(self):
        self.assertIsNone(await self._claim(timeout=1))

    async def test_crashed_worker_stops_counting(self):
        with mock.patch.object(fair_share, "LEASE_SECONDS", 0.3):
            await self._add("csharp")
            await self._claim()  # never released
        await self._add("python")
        await self._claim()
        await asyncio.sleep(0.4)
        await self._add("python", "csharp")
        self.assertEqual(await self._claim_languages(1), ["csharp"])

    async def test_long_job_keeps_its_lease(self):
        with mock.patch.multiple(fair_share, LEASE_SECONDS=0.4, RENEW_SECONDS=0.1):
            await self._add("java")
            async with fair_share.running(await self._claim()):
                await asyncio.sleep(0.9)
                await self._add("java", "cpp")
                self.assertEqual(await self._claim_languages(1), ["cpp"])

    # Compile turns

    async def test_compile_limit_and_fair_order(self):
        order, active, peak = [], 0, 0

        async def compile_one(language):
            nonlocal active, peak
            async with fair_share.compile_turn(language):
                order.append(language)
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.1)
                active -= 1

        with mock.patch.object(fair_share, "COMPILE_CONCURRENCY", 3):
            jobs = []
            for language in ["cpp"] * 8 + ["csharp"]:
                jobs.append(asyncio.create_task(compile_one(language)))
                await asyncio.sleep(0.005)
            await asyncio.gather(*jobs)

        self.assertEqual(peak, 3)
        self.assertEqual(len(order), 9)
        self.assertEqual(order[3], "csharp")  # first turn after the three already compiling
        for key in (fair_share.COMPILE_HOLDERS_KEY, fair_share.COMPILE_WAITERS_KEY, fair_share.COMPILE_LEASES_KEY):
            self.assertFalse(await self.redis.exists(key))

    async def test_compile_error_and_cancellation_release_the_turn(self):
        with mock.patch.object(fair_share, "COMPILE_CONCURRENCY", 1):
            with self.assertRaises(ValueError):
                async with fair_share.compile_turn("java"):
                    raise ValueError("does not compile")

            async def hold():
                async with fair_share.compile_turn("java"):
                    await asyncio.sleep(30)

            holder = asyncio.create_task(hold())
            await asyncio.sleep(0.1)
            waiter = asyncio.create_task(hold())
            await asyncio.sleep(0.1)
            for task in (waiter, holder):
                task.cancel()
            await asyncio.gather(holder, waiter, return_exceptions=True)
            async with asyncio.timeout(1):
                async with fair_share.compile_turn("go"):
                    pass

    async def test_crashed_compile_turn_is_given_back(self):
        with mock.patch.multiple(fair_share, COMPILE_CONCURRENCY=1, LEASE_SECONDS=0.3):
            await fair_share._compile_turns("enter", "cpp:crashed")
        with mock.patch.multiple(fair_share, COMPILE_CONCURRENCY=1):
            async with asyncio.timeout(8):
                async with fair_share.compile_turn("java"):
                    pass


if __name__ == "__main__":
    unittest.main()
