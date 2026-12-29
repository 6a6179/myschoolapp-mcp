"""Run independent school requests at the same time."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

T = TypeVar("T")

# Enough for one request per class; gentle on the school's server.
MAX_WORKERS = 6


def parallel(*calls: Callable[[], T]) -> list[T]:
    """Results in call order. The first exception, in call order, is raised."""
    if len(calls) < 2:
        return [call() for call in calls]
    with ThreadPoolExecutor(min(MAX_WORKERS, len(calls))) as pool:
        return [f.result() for f in [pool.submit(call) for call in calls]]
