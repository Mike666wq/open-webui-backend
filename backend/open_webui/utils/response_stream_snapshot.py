"""Bound response stream snapshots without changing their read shape."""

import asyncio
import logging
import time

log = logging.getLogger(__name__)


class ResponseStreamSnapshotThrottle:
    """Coalesce growing-stream snapshots while retaining recoverable state.

    The first snapshot is immediate. Further delta-triggered writes coalesce
    behind a timer, which persists the latest state even if the stream pauses.
    Lifecycle boundaries call ``save(force=True)`` and ``close()`` before the
    stream is cleared, preventing a delayed write from reviving a removed task.
    """

    def __init__(self, callback, interval_seconds: float):
        self.callback = callback
        self.interval_seconds = max(0.0, interval_seconds)
        self.last_saved_at = None
        self.timer = None
        self.timer_writing = False
        self.closed = False
        self.lock = asyncio.Lock()

    async def _flush(self):
        async with self.lock:
            if self.closed:
                return
            await self.callback()
            self.last_saved_at = time.monotonic()

    async def _delayed_flush(self, delay: float):
        try:
            await asyncio.sleep(delay)
            # From this point a Redis command may be in flight; close/force
            # waits for it to finish instead of cancelling it mid-write.
            self.timer_writing = True
            await self._flush()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('Failed to save delayed response stream snapshot')
        finally:
            self.timer_writing = False
            if self.timer is asyncio.current_task():
                self.timer = None

    async def _wait_task_uncancellable(self, task: asyncio.Task) -> bool:
        """Wait for task completion without forwarding or swallowing cancel."""
        parent_cancelled = False
        while not task.done():
            try:
                # asyncio.wait observes completion without awaiting the child's
                # result, so a cancelled child cannot masquerade as parent cancel.
                await asyncio.wait({task})
            except asyncio.CancelledError:
                parent_cancelled = True
        return parent_cancelled

    async def _cancel_timer(self):
        timer = self.timer
        if not timer or timer is asyncio.current_task():
            return
        parent_cancelled = False
        if self.timer_writing:
            # Shield the child; request cancellation must not cancel an in-flight
            # Redis write. Defer propagation until that write has completed.
            try:
                await asyncio.shield(timer)
            except asyncio.CancelledError:
                parent_cancelled = asyncio.current_task().cancelling() > 0
                parent_cancelled |= await self._wait_task_uncancellable(timer)
        else:
            self.timer = None
            timer.cancel()
            parent_cancelled = await self._wait_task_uncancellable(timer)
        if parent_cancelled:
            raise asyncio.CancelledError

    async def save(self, force: bool = False):
        if self.closed:
            return
        now = time.monotonic()
        if force or self.interval_seconds == 0 or self.last_saved_at is None:
            await self._cancel_timer()
            await self._flush()
            return

        remaining = self.interval_seconds - (now - self.last_saved_at)
        if remaining <= 0:
            await self._cancel_timer()
            await self._flush()
        elif self.timer is None:
            self.timer = asyncio.create_task(self._delayed_flush(remaining))

    async def close(self):
        self.closed = True
        parent_cancelled = False
        try:
            await self._cancel_timer()
        except asyncio.CancelledError:
            parent_cancelled = True

        # Also wait for a force snapshot already in its callback. Defer any
        # repeated Stop/cancel until the in-flight write has completed.
        async def wait_for_callback():
            async with self.lock:
                pass

        barrier = asyncio.create_task(wait_for_callback())
        parent_cancelled |= await self._wait_task_uncancellable(barrier)
        if parent_cancelled:
            raise asyncio.CancelledError
