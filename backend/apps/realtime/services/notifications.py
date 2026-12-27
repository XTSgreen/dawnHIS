"""每个 ASGI 事件循环共享一条 PostgreSQL LISTEN 连接。"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from django.db import connection

logger = logging.getLogger(__name__)
NOTIFY_CHANNEL = "dawn_his_realtime"
_listeners = {}


async def listen_notify():
    import psycopg
    from psycopg import sql

    params = connection.get_connection_params()
    for key in ("cursor_factory", "context"):
        params.pop(key, None)
    params["autocommit"] = True
    params.setdefault("connect_timeout", 5)
    async with await psycopg.AsyncConnection.connect(**params) as listener:
        await listener.execute(sql.SQL("LISTEN {}").format(sql.Identifier(NOTIFY_CHANNEL)))
        # LISTEN 提交后立即补拉，覆盖连接建立和重连窗口。
        yield
        async for _notification in listener.notifies():
            yield


class _Listener:
    def __init__(self):
        self.subscribers: set[asyncio.Event] = set()
        self.ready = False
        self.task = asyncio.create_task(self.run())

    def wake_subscribers(self):
        for wakeup in self.subscribers:
            wakeup.set()

    async def run(self):
        import psycopg

        while True:
            try:
                async for _ in listen_notify():
                    self.ready = True
                    self.wake_subscribers()
            except (psycopg.Error, OSError) as exc:
                logger.warning("Realtime LISTEN disconnected (%s)", type(exc).__name__)
            finally:
                self.ready = False
                self.wake_subscribers()
            await asyncio.sleep(1)


@asynccontextmanager
async def subscribe():
    if connection.vendor != "postgresql":
        yield None, None
        return

    loop = asyncio.get_running_loop()
    listener = _listeners.get(loop)
    if listener is None:
        listener = _listeners[loop] = _Listener()
    wakeup = asyncio.Event()
    listener.subscribers.add(wakeup)
    try:
        yield listener, wakeup
    finally:
        listener.subscribers.remove(wakeup)
        if not listener.subscribers:
            del _listeners[loop]
            listener.task.cancel()
            await asyncio.gather(listener.task, return_exceptions=True)
