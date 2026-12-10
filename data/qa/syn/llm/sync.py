"""从同步 / 线程上下文驱动 async 调用面。

P0 双轨期脚本仍是 ThreadPoolExecutor 模型：每个工作线程一个复用的事件
循环（thread-local），让 async 限流/退避真正挂起而不是占线程。
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Coroutine

_local = threading.local()


def thread_loop() -> asyncio.AbstractEventLoop:
    """当前线程的事件循环（每个线程一个，懒创建并复用）。"""
    loop = getattr(_local, "loop", None)
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        _local.loop = loop
    return loop


def run_coro(coro: Coroutine[Any, Any, Any]) -> Any:
    """在调用线程的事件循环里跑完协程并返回结果。

    与 asyncio.run 的差异：循环常驻复用（AsyncKeyPool / GlobalQuota 的
    per-loop 状态得以保留），且可嵌套于非主线程。
    """
    loop = thread_loop()
    return loop.run_until_complete(coro)
