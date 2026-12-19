"""Compare serial and bounded reconciliation using identical simulated provider work."""

import asyncio
from statistics import median
from time import perf_counter, sleep
from types import SimpleNamespace
from unittest.mock import patch

from pms.pms_worker import reconcile
from test_pms_live import property_context


DATASETS = ("financial_transactions", "payments", "guests")
PAGE_COUNT = 6
PAGE_LATENCY = 0.025


async def measure(limit):
    completed = []

    def sync(_prop, *, entities):
        for entity in entities:
            for _ in range(PAGE_COUNT):
                sleep(PAGE_LATENCY)
            completed.append(entity)
        return ()

    prop = property_context(provider="mews")
    capacity = asyncio.Semaphore(limit) if limit else None
    with patch("pms.pms_worker.cache", return_value=SimpleNamespace(sync=sync)), \
            patch("pms.pms_worker.asyncio.sleep", side_effect=asyncio.CancelledError):
        started = perf_counter()
        try:
            await reconcile(prop, DATASETS, capacity)
        except asyncio.CancelledError:
            pass
        elapsed = perf_counter() - started
    assert sorted(completed) == sorted(DATASETS)
    return elapsed * 1000


async def main():
    for limit in (None, 2):
        samples = [await measure(limit) for _ in range(7)]
        print(f"{'Serial' if limit is None else 'Concurrency 2'}: median {median(samples):.1f} ms")


if __name__ == "__main__":
    asyncio.run(main())
