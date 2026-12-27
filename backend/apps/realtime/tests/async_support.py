"""Use a local pipe for asyncio thread wakeups in restricted POSIX test runners."""

import asyncio
import os
from contextlib import suppress


class _PipeWakeupLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__()
        self._pipe_reader, self._pipe_writer = os.pipe()
        os.set_blocking(self._pipe_reader, False)
        os.set_blocking(self._pipe_writer, False)
        self.add_reader(self._pipe_reader, self._drain_wakeup_pipe)

    def _drain_wakeup_pipe(self):
        with suppress(BlockingIOError):
            os.read(self._pipe_reader, 4096)

    def _write_to_self(self):
        with suppress(BlockingIOError):
            os.write(self._pipe_writer, b"\0")

    def close(self):
        if not self.is_closed():
            self.remove_reader(self._pipe_reader)
            os.close(self._pipe_reader)
            os.close(self._pipe_writer)
        super().close()


def run_stream_test(awaitable):
    loop_factory = _PipeWakeupLoop if os.name == "posix" else None
    return asyncio.run(awaitable, loop_factory=loop_factory)
