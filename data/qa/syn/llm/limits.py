"""限流：per-key async 轮询池（沿用 ApiKeyPool 语义）+ 全局并发配额（可降档）。

设计 §4.2：「per-model token bucket（账号 RPM 沿用 ApiKeyPool 语义）+
全局并发配额，配额可被背压降档」「所有退避 / 间隔 / 轮询均为 async 挂起」。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

# 与 ApiKeyPool.record_result 一致的超载判定码
_OVERLOAD_CODES = {"429", "502", "503", "524", "APITimeoutError", "TimeoutError"}


@dataclass
class _Account:
    env_name: str
    value: str


class AsyncKeyPool:
    """多账号轮询 + per-account RPM 最小间隔 + 自适应并发（阻塞改 async）。

    语义对照 scripts/qa_runtime.py 的 ApiKeyPool：
    - round-robin 选择，per-account 最小请求间隔（RPM）；
    - 可选自适应并发：60s 窗口内 ≥3 次超载降 1 档（min(current-1, 80%)，
      30s 冷却），连续 20 次成功且距上次降档 ≥60s 升 1 档；
    - 结果记录供 telemetry / 证据使用。
    差异：全部等待为 asyncio 挂起，不占用线程。
    """

    def __init__(
        self,
        keys: Iterable[tuple[str, str]],
        *,
        requests_per_minute: float | None = None,
        initial_concurrency: int | None = None,
        minimum_concurrency: int | None = None,
        maximum_concurrency: int | None = None,
    ) -> None:
        distinct: list[_Account] = []
        seen: set[str] = set()
        for env_name, value in keys:
            if value and value not in seen:
                distinct.append(_Account(env_name, value))
                seen.add(value)
        if not distinct:
            raise ValueError("AsyncKeyPool cannot be empty")
        self._accounts = distinct
        if requests_per_minute is not None and requests_per_minute <= 0:
            raise ValueError("requests_per_minute must be positive")
        self._min_interval = (
            60.0 / requests_per_minute if requests_per_minute else 0.0
        )
        self._next_request_at = [0.0] * len(distinct)
        self._position = 0
        self._lock = asyncio.Lock()
        self._condition = asyncio.Condition(self._lock)
        if initial_concurrency is None:
            if minimum_concurrency is not None or maximum_concurrency is not None:
                raise ValueError(
                    "initial_concurrency is required when adaptive bounds are set"
                )
            self._adaptive = False
            self._min_c = [0] * len(distinct)
            self._max_c = [0] * len(distinct)
            self._limits = [0] * len(distinct)
        else:
            if not (0 < (minimum_concurrency or initial_concurrency) <= initial_concurrency):
                raise ValueError("adaptive concurrency must satisfy 0 < min <= initial")
            self._adaptive = True
            low = minimum_concurrency or initial_concurrency
            high = maximum_concurrency or initial_concurrency
            if not (low <= initial_concurrency <= high):
                raise ValueError("adaptive concurrency must satisfy min <= initial <= max")
            self._min_c = [low] * len(distinct)
            self._max_c = [high] * len(distinct)
            self._limits = [initial_concurrency] * len(distinct)
        self._in_flight = [0] * len(distinct)
        self._success_streak = [0] * len(distinct)
        now = time.monotonic()
        self._last_decrease_at = [now] * len(distinct)
        self._overload_window_at = [now] * len(distinct)
        self._overloads_in_window = [0] * len(distinct)

    @property
    def size(self) -> int:
        return len(self._accounts)

    @property
    def adaptive(self) -> bool:
        return self._adaptive

    def env_name_for(self, key: str) -> str:
        for account in self._accounts:
            if account.value == key:
                return account.env_name
        return "unknown"

    async def acquire(self) -> str:
        """占用一个账号槽位（RPM 间隔 + 自适应并发），等待期间 async 挂起。"""
        if not self._adaptive:
            key, delay = await self._reserve_round_robin()
        else:
            key, delay = await self._reserve_adaptive()
        if delay > 0:
            await asyncio.sleep(delay)
        return key

    async def _reserve_round_robin(self) -> tuple[str, float]:
        async with self._lock:
            index = self._position
            self._position = (self._position + 1) % len(self._accounts)
            delay = 0.0
            if self._min_interval:
                now = time.monotonic()
                scheduled = max(now, self._next_request_at[index])
                self._next_request_at[index] = scheduled + self._min_interval
                delay = scheduled - now
            return self._accounts[index].value, delay

    async def _reserve_adaptive(self) -> tuple[str, float]:
        async with self._condition:
            while True:
                count = len(self._accounts)
                index = next(
                    (
                        (self._position + offset) % count
                        for offset in range(count)
                        if self._in_flight[(self._position + offset) % count]
                        < self._limits[(self._position + offset) % count]
                    ),
                    None,
                )
                if index is not None:
                    break
                await self._condition.wait()
            self._position = (index + 1) % len(self._accounts)
            self._in_flight[index] += 1
            delay = 0.0
            if self._min_interval:
                now = time.monotonic()
                scheduled = max(now, self._next_request_at[index])
                self._next_request_at[index] = scheduled + self._min_interval
                delay = scheduled - now
            return self._accounts[index].value, delay

    def _index_of(self, key: str) -> int | None:
        for index, account in enumerate(self._accounts):
            if account.value == key:
                return index
        return None

    def record_success(self, key: str) -> None:
        if not self._adaptive:
            return
        index = self._index_of(key)
        if index is None:
            return
        now = time.monotonic()
        self._in_flight[index] = max(0, self._in_flight[index] - 1)
        if now - self._last_decrease_at[index] >= 60.0:
            self._success_streak[index] += 1
            if (
                self._success_streak[index] >= 20
                and self._limits[index] < self._max_c[index]
            ):
                self._limits[index] += 1
                self._success_streak[index] = 0
        self._notify()

    def record_failure(self, key: str, error_code: str | None) -> None:
        if not self._adaptive:
            return
        index = self._index_of(key)
        if index is None:
            return
        now = time.monotonic()
        self._in_flight[index] = max(0, self._in_flight[index] - 1)
        if now - self._overload_window_at[index] >= 60.0:
            self._overload_window_at[index] = now
            self._overloads_in_window[index] = 0
        if error_code in _OVERLOAD_CODES:
            self._overloads_in_window[index] += 1
        if (
            self._overloads_in_window[index] >= 3
            and now - self._last_decrease_at[index] >= 30.0
        ):
            current = self._limits[index]
            self._limits[index] = max(self._min_c[index], min(current - 1, int(current * 0.8)))
            self._last_decrease_at[index] = now
            self._success_streak[index] = 0
            self._overload_window_at[index] = now
            self._overloads_in_window[index] = 0
        self._notify()

    def release(self, key: str) -> None:
        """未发出 provider 请求时释放槽位（如参数校验失败）。"""
        if not self._adaptive:
            return
        index = self._index_of(key)
        if index is None:
            return
        self._in_flight[index] = max(0, self._in_flight[index] - 1)
        self._notify()

    def _notify(self) -> None:
        # record_* 由同步上下文调用（asyncio 单线程模型下安全），
        # 唤醒等待者需调度到循环中，避免「await 外操作 condition」报错。
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._notify_async())

    async def _notify_async(self) -> None:
        async with self._condition:
            self._condition.notify_all()

    def state(self) -> dict[str, dict[str, int]]:
        return {
            account.env_name: {
                "limit": self._limits[index],
                "in_flight": self._in_flight[index],
            }
            for index, account in enumerate(self._accounts)
        }


class _QuotaState:
    def __init__(self) -> None:
        self.in_flight = 0
        self.condition = asyncio.Condition()


class GlobalQuota:
    """全局并发配额：容量可被背压降档（设计 §4.2）。

    计数按事件循环分片（keyed by running loop）：P0 的调用方是线程池 +
    每线程事件循环，跨循环的原子信号量会把阻塞等待变成占线程，违背
    「等待让出 pod 负载」；分片后每个循环独立执行 capacity 上限。
    单循环消费者（P1 本地执行器 / 测试）拿到的是精确全局上限。
    """

    def __init__(self, capacity: int) -> None:
        if capacity < 1:
            raise ValueError("GlobalQuota capacity must be >= 1")
        self._capacity = capacity
        self._states: dict[asyncio.AbstractEventLoop, _QuotaState] = {}

    @property
    def capacity(self) -> int:
        return self._capacity

    def _state(self) -> _QuotaState:
        loop = asyncio.get_running_loop()
        state = self._states.get(loop)
        if state is None:
            state = _QuotaState()
            self._states[loop] = state
        return state

    async def acquire(self) -> None:
        state = self._state()
        async with state.condition:
            while state.in_flight >= self._capacity:
                await state.condition.wait()
            state.in_flight += 1

    async def release(self) -> None:
        state = self._state()
        async with state.condition:
            if state.in_flight > 0:
                state.in_flight -= 1
            state.condition.notify()

    def downgrade(self, capacity: int) -> None:
        """背压降档：收缩后续获取的上限。"""
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._capacity = capacity

    def upgrade(self, capacity: int) -> None:
        if capacity < self._capacity:
            raise ValueError("upgrade capacity must be >= current capacity")
        self._capacity = capacity
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        state = self._states.get(loop)
        if state is not None:
            loop.create_task(self._wake(state))

    @staticmethod
    async def _wake(state: _QuotaState) -> None:
        async with state.condition:
            state.condition.notify_all()

    async def __aenter__(self) -> "GlobalQuota":
        await self.acquire()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.release()
