"""Run model calls side by side. vLLM batches concurrent requests, so a few in flight use the GPU
far better than one at a time (the logs showed `Running: 1 reqs` and ~20 tokens/s)."""
from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

T = TypeVar("T")
R = TypeVar("R")


def concurrency() -> int:
    try:
        return max(1, min(32, int(os.environ.get("KENLY_QGEN_CONCURRENCY", "8"))))
    except ValueError:
        return 8


def pmap(fn: Callable[[T], R], items: Iterable[T], workers: int | None = None, on_done: Callable[[int], None] | None = None) -> list[R]:
    """Like map(fn, items), results in input order. `on_done(n)` is called with the count finished so far."""
    items = list(items)
    workers = workers or concurrency()
    if workers <= 1 or len(items) <= 1:
        out = []
        for i, x in enumerate(items):
            out.append(fn(x))
            if on_done:
                on_done(i + 1)
        return out
    results: list[R | None] = [None] * len(items)
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(fn, x): i for i, x in enumerate(items)}
        from concurrent.futures import as_completed

        for f in as_completed(futures):
            results[futures[f]] = f.result()
            done += 1
            if on_done:
                on_done(done)
    return results  # type: ignore[return-value]
