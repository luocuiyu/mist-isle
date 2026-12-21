"""Run blocking work on daemon threads so a long HTTP poll never blocks shutdown.

`asyncio.to_thread` uses the loop's default executor; `asyncio.run` waits for that
executor to finish on shutdown, so a 35 s weagent long-poll (or a slow model call)
made `systemctl --user restart mist_isle` hang for ~30 s. Daemon threads are not
waited for, so the service stops as soon as the coroutines are cancelled.
"""

from __future__ import annotations

import asyncio
import threading


def run_daemon(fn, *args, **kwargs):
    """Awaitable running fn(*args, **kwargs) in a daemon thread; result/exception go to the Future."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def resolve(setter, value):
        if not fut.done():
            setter(value)

    def worker():
        try:
            result = fn(*args, **kwargs)
        except BaseException as e:  # noqa: BLE001
            try:
                loop.call_soon_threadsafe(resolve, fut.set_exception, e)
            except RuntimeError:
                pass
            return
        try:
            loop.call_soon_threadsafe(resolve, fut.set_result, result)
        except RuntimeError:
            pass

    threading.Thread(target=worker, daemon=True, name="mist_isle-io").start()
    return fut
