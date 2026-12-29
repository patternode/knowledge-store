"""Run one lake read over many keys at once.

A read from S3 is a network round trip, so a loop that reads one object per document waits for each in
turn. The results come back in the order of the items, and the first error is raised.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor

WORKERS = 16


def fan_out[T, R](fn: Callable[[T], R], items: Iterable[T], workers: int = WORKERS) -> list[R]:
    items = list(items)
    if len(items) < 2:
        return [fn(i) for i in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        return list(pool.map(fn, items))


def together(*reads: Callable[[], object]) -> list:
    """Run independent reads at once, each a call with no arguments, and return their results in order."""
    return fan_out(lambda read: read(), reads)
