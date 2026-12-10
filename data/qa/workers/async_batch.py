from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from typing import TypeVar

T = TypeVar("T")
R = TypeVar("R")


async def batch_run(
    func: Callable[[T], Awaitable[R]],
    items: Iterable[T],
    concurrency: int = 32,
    *,
    return_exceptions: bool = False,
) -> list[R | BaseException]:
    if concurrency < 1:
        raise ValueError("concurrency must be at least 1")
    semaphore = asyncio.Semaphore(concurrency)

    async def worker(item: T) -> R:
        async with semaphore:
            return await func(item)

    return await asyncio.gather(
        *(worker(item) for item in items),
        return_exceptions=return_exceptions,
    )

