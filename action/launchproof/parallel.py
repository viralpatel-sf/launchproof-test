"""Runs slow read-only calls at the same time, keeping their order."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable, TypeVar

Item = TypeVar("Item")
Result = TypeVar("Result")
WORKERS = 5  # low enough for Partner Central's request limits


def each(call: Callable[[Item], Result], items: Iterable[Item]) -> list[Result]:
    """Every result, or the first error."""
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        return list(pool.map(call, items))
