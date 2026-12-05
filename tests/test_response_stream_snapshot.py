"""Tests for throttled, recoverable response stream snapshots."""

import ast
import asyncio
import importlib.util
import unittest
from contextlib import suppress
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]

_snapshot_spec = importlib.util.spec_from_file_location(
    'response_stream_snapshot_test', ROOT / 'backend/open_webui/utils/response_stream_snapshot.py'
)
_snapshot_module = importlib.util.module_from_spec(_snapshot_spec)
_snapshot_spec.loader.exec_module(_snapshot_module)
ResponseStreamSnapshotThrottle = _snapshot_module.ResponseStreamSnapshotThrottle

_tasks_source_path = ROOT / 'backend/open_webui/tasks.py'
_tasks_tree = ast.parse(_tasks_source_path.read_text())
_save_node = next(
    node for node in _tasks_tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'save_response_stream'
)
_tasks_globals = {
    'REDIS_RESPONSE_STREAMS_KEY': 'test:tasks:response_streams',
    'REDIS_RESPONSE_STREAM_TTL': 3600,
    'response_streams': {},
    'dumps_bytes': lambda value: b'json-snapshot',
    'suppress': suppress,
}
exec(
    compile(ast.Module(body=[_save_node], type_ignores=[]), str(_tasks_source_path), 'exec'),
    _tasks_globals,
)
REDIS_RESPONSE_STREAMS_KEY = _tasks_globals['REDIS_RESPONSE_STREAMS_KEY']
response_streams = _tasks_globals['response_streams']
save_response_stream = _tasks_globals['save_response_stream']


class ResponseStreamSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_snapshot_immediate_and_deltas_coalesce_to_latest(self):
        snapshots = []
        state = {'text': 'first'}

        async def persist():
            snapshots.append(state['text'])

        throttle = ResponseStreamSnapshotThrottle(persist, 0.04)
        await throttle.save()
        state['text'] = 'second'
        await throttle.save()
        state['text'] = 'latest'
        await throttle.save()
        await asyncio.sleep(0.06)
        self.assertEqual(snapshots, ['first', 'latest'])
        await throttle.close()

    async def test_slow_stream_timer_saves_latest_state_and_force_is_immediate(self):
        snapshots = []
        state = {'text': 'first'}

        async def persist():
            snapshots.append(state['text'])

        throttle = ResponseStreamSnapshotThrottle(persist, 0.04)
        await throttle.save()
        state['text'] = 'after-pause'
        await throttle.save()
        await asyncio.sleep(0.06)
        self.assertEqual(snapshots[-1], 'after-pause')
        state['text'] = 'terminal'
        await throttle.save(force=True)
        self.assertEqual(snapshots[-1], 'terminal')
        await throttle.close()

    async def test_close_cancels_sleeping_timer_without_late_write(self):
        writes = []
        throttle = ResponseStreamSnapshotThrottle(lambda: _append(writes), 0.05)
        await throttle.save()
        await throttle.save()
        await throttle.close()
        count = len(writes)
        await asyncio.sleep(0.07)
        self.assertEqual(len(writes), count)

    async def test_cancelled_force_save_while_timer_sleeps_propagates_cancel(self):
        writes = []
        throttle = ResponseStreamSnapshotThrottle(lambda: _append(writes), 0.01)
        await throttle.save()
        await throttle.save()
        await asyncio.sleep(0)  # let the timer enter its sleep
        force = asyncio.create_task(throttle.save(force=True))
        asyncio.get_running_loop().call_soon(force.cancel)
        with self.assertRaises(asyncio.CancelledError):
            await force
        self.assertEqual(writes, ['saved'])
        await throttle.close()

    async def test_close_waits_for_snapshot_already_writing(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        completed = []
        calls = 0

        async def persist():
            nonlocal calls
            calls += 1
            if calls == 1:
                completed.append('initial')
                return
            entered.set()
            await release.wait()
            completed.append('delayed')

        throttle = ResponseStreamSnapshotThrottle(persist, 0.01)
        await throttle.save()
        await throttle.save()
        await entered.wait()
        close_task = asyncio.create_task(throttle.close())
        await asyncio.sleep(0)
        close_task.cancel()
        close_task.cancel()  # repeated Stop must still wait for the write
        await asyncio.sleep(0)
        self.assertFalse(close_task.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await close_task
        self.assertEqual(completed, ['initial', 'delayed'])

    async def test_cancelled_force_save_waits_for_timer_and_propagates_cancel(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        writes = []

        async def persist():
            writes.append(len(writes) + 1)
            if len(writes) == 2:
                entered.set()
                await release.wait()

        throttle = ResponseStreamSnapshotThrottle(persist, 0.01)
        await throttle.save()  # first snapshot
        await throttle.save()  # schedules delayed snapshot
        await entered.wait()  # delayed callback is now in its write

        force_task = asyncio.create_task(throttle.save(force=True))
        await asyncio.sleep(0)
        force_task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(force_task.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await force_task
        self.assertEqual(writes, [1, 2])
        await throttle.close()

    async def test_zero_interval_preserves_one_write_per_update(self):
        snapshots = []
        throttle = ResponseStreamSnapshotThrottle(lambda: _append(snapshots), 0)
        await throttle.save()
        await throttle.save()
        await throttle.save()
        await throttle.close()
        self.assertEqual(snapshots, ['saved', 'saved', 'saved'])

    async def test_no_redis_uses_in_memory_fallback(self):
        task_id = 'snapshot-test-memory-fallback'
        response_streams.pop(task_id, None)
        await save_response_stream(None, task_id, 'chat-1', 'message-1', 'body', [{'type': 'message'}])
        self.assertEqual(
            response_streams[task_id],
            {
                'chat_id': 'chat-1',
                'message_id': 'message-1',
                'content': 'body',
                'output': [{'type': 'message'}],
            },
        )
        response_streams.pop(task_id, None)

    async def test_redis_snapshot_keeps_hash_shape_and_refreshes_ttl(self):
        redis = AsyncMock()
        await save_response_stream(redis, 'task-1', 'chat-1', 'message-1', 'body', [])
        redis.hset.assert_awaited_once()
        self.assertEqual(redis.hset.await_args.args[0], REDIS_RESPONSE_STREAMS_KEY)
        redis.hexpire.assert_awaited_once()
        self.assertEqual(redis.hexpire.await_args.args[0], REDIS_RESPONSE_STREAMS_KEY)


async def _append(items):
    items.append('saved')


if __name__ == '__main__':
    unittest.main()
