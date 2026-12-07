"""Expiry purges must not be stranded by a task that stopped on a stale preview.

``maintenance_tick`` keys a purge task by ``expiry:<entry_id>:<generation>`` and
used to read any task that was not ``failed``/``partial`` as "already handled":

    if old_task:
        if old_task.state in ('failed', 'partial') and old_task.updated_at < now() - 60:
            ...
        continue

Two things went wrong with that.

* A terminal state is not proof of success. Production carried 49 expired
  ``file`` entries whose purge task sat in ``state='completed'`` with
  ``results=[{'success': false, 'reason': 'resource_changed_preview_again'}]``;
  the tick skipped them every 30 seconds for a month, and only deleting the task
  rows cleared the entries.
* Even the retry that did exist replayed the stored payload, which carries the
  ``impact_version`` the preview was computed with. Once a re-index (or another
  member's edit) changed that hash, the replayed item could never match again:
  one entry collected 8140 attempts without ever being purged.

The queue now recognises the one failure a fresh preview can fix
(``resource_changed_preview_again``), recomputes the item version at retry time
and spaces attempts out with backoff. The same reason is retried inside a single
delete request, because a user pressing delete while indexing settles used to get
a 409 and had to click again 10-12 seconds later.

These tests need the application (SQLAlchemy/FastAPI), so this module belongs to
the ``runtime`` layer in ``scripts/run_unit_tests.py``.
"""

import asyncio
import inspect
import os
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

# Importing the application runs migrations against DATA_DIR/DATABASE_URL, so
# point both at a throwaway directory instead of the developer's real data.
_RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-recycle-task-retry-')
# The CI container exports WEBUI_SECRET_KEY as an empty string, which
# setdefault would leave in place; env.py rejects that when auth is on.
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'recycle-task-retry-test'
os.environ['DATA_DIR'] = _RUNTIME_DIR
os.environ['DATABASE_URL'] = f"sqlite:///{Path(_RUNTIME_DIR) / 'webui.db'}"
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

from sqlalchemy import select  # noqa: E402
# Importing the app runs the migrations that create the tables in DATA_DIR.
from open_webui.main import app  # noqa: F401,E402
from open_webui.internal.db import get_async_db  # noqa: E402
from open_webui.models.files import File  # noqa: E402
from open_webui.models.notes import Note  # noqa: E402
from open_webui.models.resources import ResourceEntry, ResourceTask  # noqa: E402
from open_webui.models.users import User  # noqa: E402
from open_webui.utils import resource_service as service  # noqa: E402
from open_webui.utils.resource_visibility import including_recycled  # noqa: E402
from fastapi import HTTPException  # noqa: E402

OWNER = SimpleNamespace(id='retry-owner', role='admin', email='retry@example.com', name='Owner')
STALE = service.STALE_PREVIEW_REASON


def _epoch() -> int:
    return int(time.time())


async def _seed_user():
    async with get_async_db() as db:
        existing = await db.get(User, OWNER.id)
        if existing:
            return
        stamp = _epoch()
        db.add(User(id=OWNER.id, email=OWNER.email, role='admin', name=OWNER.name,
                    last_active_at=stamp, created_at=stamp, updated_at=stamp))
        await db.commit()


def _seed_note(note_id: str, *, generation: int = 1) -> str:
    """A recycled, already expired note with a lifecycle entry."""
    entry_id = f'entry-{note_id}'
    stamp = _epoch()

    async def seed():
        await _seed_user()
        # The recycled visibility guard is installed by other runtime modules;
        # seeding a recycled row has to opt in explicitly.
        with including_recycled():
            async with get_async_db() as db:
                db.add(Note(id=note_id, user_id=OWNER.id, title='Stale purge note',
                            data={'content': {'md': 'body'}}, meta={}, folder_id=None,
                            created_at=stamp, updated_at=stamp))
                db.add(ResourceEntry(id=entry_id, type='note', resource_id=note_id,
                                     user_id=OWNER.id, state='recycled', title='Stale purge note',
                                     size_bytes=0, cutoff_at=0,
                                     deleted_at=stamp - service.RETENTION,
                                     expires_at=stamp - 120, generation=generation, data={}))
                await db.commit()

    asyncio.run(seed())
    return entry_id


def _seed_task(entry_id: str, note_id: str, *, state: str, results: list,
               updated_at: int, attempts: int = 8140, generation: int = 1) -> str:
    task_id = f'task-{uuid.uuid4()}'

    async def seed():
        async with get_async_db() as db:
            db.add(ResourceTask(
                id=task_id, user_id=OWNER.id, key=f'expiry:{entry_id}:{generation}',
                action='purge', state=state, created_at=updated_at - 60,
                updated_at=updated_at, lease_until=0, lease_token=None, attempts=attempts,
                # The version is deliberately the one the preview was computed
                # with: replaying it can never match, which is the trap.
                payload={'items': [{'type': 'note', 'id': note_id, 'allowed': True,
                                    'reasons': [], 'entry_id': entry_id, 'version': 'stale-preview'}],
                         'options': {}},
                results=results,
            ))
            await db.commit()

    asyncio.run(seed())
    return task_id


def _stale_results(note_id: str) -> list:
    return [{'type': 'note', 'id': note_id, 'success': False, 'reason': STALE}]


def _read(entry_id: str, note_id: str, task_id: str | None = None):
    async def read():
        with including_recycled():
            async with get_async_db() as db:
                entry = await db.get(ResourceEntry, entry_id, populate_existing=True)
                note = await db.get(Note, note_id)
                task = await db.get(ResourceTask, task_id) if task_id else None
                tasks = list((await db.scalars(select(ResourceTask).where(
                    ResourceTask.key == f'expiry:{entry_id}:1'))).all())
            return entry, note, task, tasks

    return asyncio.run(read())


class ExpiryPurgeRetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(_seed_user())

    def setUp(self):
        # Socket.IO is not connected in a unit test; the task only defers its
        # refresh event, which is irrelevant here.
        patcher = patch.object(service, 'resource_changed', lambda *a, **k: asyncio.sleep(0))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tick(self):
        asyncio.run(service.maintenance_tick())

    def test_a_completed_task_holding_a_stale_preview_failure_purges_the_entry(self):
        note_id = 'note-completed-failure'
        entry_id = _seed_note(note_id)
        task_id = _seed_task(entry_id, note_id, state='completed',
                             results=_stale_results(note_id), updated_at=_epoch() - 3600)

        self.tick()

        entry, note, task, tasks = _read(entry_id, note_id, task_id)
        self.assertIsNone(note, 'the expired entry should have been purged')
        self.assertEqual(entry.state, 'purged')
        # Re-armed rather than replaced: one key, one task row.
        self.assertEqual(len(tasks), 1)
        self.assertEqual(task.payload.get('retries'), 1)
        self.assertTrue(task.results and task.results[0]['success'])

    def test_a_task_whose_purge_succeeded_is_never_rebuilt(self):
        note_id = 'note-completed-success'
        entry_id = _seed_note(note_id)
        succeeded_at = _epoch() - 30
        task_id = _seed_task(entry_id, note_id, state='completed', attempts=1,
                             results=[{'type': 'note', 'id': note_id, 'success': True}],
                             updated_at=succeeded_at)

        self.tick()

        _, _, task, tasks = _read(entry_id, note_id, task_id)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(task.state, 'completed')
        self.assertEqual(task.updated_at, succeeded_at)
        self.assertIsNone(task.payload.get('retries'))

    def test_backoff_holds_a_task_that_just_failed(self):
        note_id = 'note-backoff'
        entry_id = _seed_note(note_id)
        task_id = _seed_task(entry_id, note_id, state='failed', attempts=1,
                             results=_stale_results(note_id), updated_at=_epoch() - 5)

        self.tick()

        entry, note, task, _ = _read(entry_id, note_id, task_id)
        self.assertEqual(task.state, 'failed', 'a task inside the backoff window must be left alone')
        self.assertIsNotNone(note)
        self.assertEqual(entry.state, 'recycled')

        async def age():
            async with get_async_db() as db:
                row = await db.get(ResourceTask, task_id)
                row.updated_at = _epoch() - (service.PURGE_RETRY_BASE + 5)
                await db.commit()

        asyncio.run(age())
        self.tick()

        entry, note, task, _ = _read(entry_id, note_id, task_id)
        self.assertIsNone(note, 'past the backoff the entry should be retried and purged')
        self.assertEqual(entry.state, 'purged')

    def test_a_retained_attachment_waits_for_its_parent(self):
        """A file entry whose content is still referenced is not retried."""
        file_id, entry_id = 'file-referenced', 'entry-file-referenced'
        stamp = _epoch()

        async def seed():
            async with get_async_db() as db:
                db.add(File(id=file_id, user_id=OWNER.id, hash='h', filename='report.pdf',
                            path=None, data={}, meta={}, created_at=stamp, updated_at=stamp))
                db.add(ResourceEntry(id=entry_id, type='file', resource_id=file_id,
                                     user_id=OWNER.id, state='recycled', title='report.pdf',
                                     size_bytes=0, cutoff_at=0, deleted_at=stamp - service.RETENTION,
                                     expires_at=stamp - 120, generation=1, data={}))
                await db.commit()

        asyncio.run(seed())
        task_id = _seed_task(entry_id, file_id, state='completed',
                             results=[{'type': 'file', 'id': file_id, 'success': False, 'reason': STALE}],
                             updated_at=_epoch() - 3600)

        async def still_referenced(db, resource_id, exclude=()):
            return [('knowledge', 'kb-1')]

        with patch.object(service, 'references', still_referenced):
            self.tick()

        entry, _, task, tasks = _read(entry_id, file_id, task_id)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(task.state, 'completed')
        self.assertIsNone(task.payload.get('retries'))
        self.assertEqual(entry.state, 'recycled')


class DeleteRequestRetryTests(unittest.TestCase):
    """A stale preview is recomputed inside the same delete request."""

    @classmethod
    def setUpClass(cls):
        asyncio.run(_seed_user())

    def setUp(self):
        patcher = patch.object(service, 'resource_changed', lambda *a, **k: asyncio.sleep(0))
        patcher.start()
        self.addCleanup(patcher.stop)
        # Keep the test fast: same shape as production (0.5/1/2/4/7s), just in
        # milliseconds, and a budget large enough that no retry is cut short.
        self.delays = (0.01,) * len(service.PREVIEW_RETRY_DELAYS)
        delays = patch.object(service, 'PREVIEW_RETRY_DELAYS', self.delays)
        delays.start()
        self.addCleanup(delays.stop)
        budget = patch.object(service, 'PREVIEW_RETRY_BUDGET', 5.0)
        budget.start()
        self.addCleanup(budget.stop)

    def _seed_active_note(self, note_id: str):
        stamp = _epoch()

        async def seed():
            async with get_async_db() as db:
                db.add(Note(id=note_id, user_id=OWNER.id, title='Concurrently edited',
                            data={'content': {'md': 'body'}}, meta={}, folder_id=None,
                            created_at=stamp, updated_at=stamp))
                await db.commit()

        asyncio.run(seed())

    def _entry(self, note_id: str):
        async def read():
            with including_recycled():
                async with get_async_db() as db:
                    return await db.scalar(select(ResourceEntry).where(
                        ResourceEntry.resource_id == note_id, ResourceEntry.type == 'note'))

        return asyncio.run(read())

    def test_a_stale_preview_is_retried_inside_the_delete(self):
        note_id = 'note-delete-stale-once'
        self._seed_active_note(note_id)
        real_submit = service.submit
        edits = {'count': 0}

        async def submit_then_edit(db, user, preview_id, key):
            task = await real_submit(db, user, preview_id, key)
            if edits['count'] == 0:
                # Somebody saves the note (or an indexer touches it) between
                # preview and execution: ``stamp(row)`` changes, the queued
                # item no longer matches and the task fails with 409.
                edits['count'] += 1
                row = await db.get(Note, note_id)
                row.updated_at = _epoch() + 5
                await db.commit()
            return task

        with patch.object(service, 'submit', submit_then_edit):
            self.assertTrue(asyncio.run(service.legacy_delete(OWNER, 'note', note_id)))

        self.assertEqual(edits['count'], 1)
        entry = self._entry(note_id)
        self.assertIsNotNone(entry, 'the delete never produced a lifecycle entry')
        self.assertEqual(entry.state, 'recycled')

    def test_a_preview_that_never_settles_still_answers_409(self):
        note_id = 'note-delete-never-settles'
        self._seed_active_note(note_id)
        calls = {'count': 0}

        async def drifting_version(db, row, kind, entry, user_id):
            calls['count'] += 1
            return f'version-{calls["count"]}', []

        started = time.monotonic()
        with patch.object(service, 'impact_version', drifting_version):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(service.legacy_delete(OWNER, 'note', note_id))
        elapsed = time.monotonic() - started

        self.assertEqual(caught.exception.status_code, 409)
        self.assertTrue(service.stale_preview_error(caught.exception), caught.exception.detail)
        # The original attempt plus every scheduled retry, then it gives up.
        # Each cycle hashes twice: once for the preview, once when it executes.
        self.assertEqual(calls['count'], 2 * (len(self.delays) + 1))
        # The whole delay sequence has to be usable inside the budget, or the
        # last retries (the ones a 10-12s index needs) would never run.
        self.assertLessEqual(sum(self.delays), 5.0)
        self.assertLess(elapsed, 5.0 + 1.0)
        self.assertIsNone(self._entry(note_id), 'a failed delete must not recycle the note')

    def test_the_budget_stops_further_retries_once_spent(self):
        note_id = 'note-delete-budget-spent'
        self._seed_active_note(note_id)
        calls = {'count': 0}

        async def drifting_version(db, row, kind, entry, user_id):
            calls['count'] += 1
            return f'version-{calls["count"]}', []

        with patch.object(service, 'PREVIEW_RETRY_BUDGET', 0.0):
            with patch.object(service, 'impact_version', drifting_version):
                with self.assertRaises(HTTPException) as caught:
                    asyncio.run(service.legacy_delete(OWNER, 'note', note_id))

        self.assertEqual(caught.exception.status_code, 409)
        # One preview plus one execution, no retry: the budget was gone already.
        self.assertEqual(calls['count'], 2)


class RetryClassificationTests(unittest.TestCase):
    """Only a uniformly stale failure is retried; anything else keeps its 409."""

    def test_a_uniform_stale_failure_is_retryable(self):
        exc = HTTPException(409, {'results': [{'type': 'note', 'id': 'n', 'success': False,
                                               'reason': STALE}]})
        self.assertTrue(service.stale_preview_error(exc))

    def test_a_partial_delete_is_not_retried(self):
        # One item was already recycled; a re-preview would flag it
        # 'already_recycled' and the retry would fail on protection instead.
        exc = HTTPException(409, {'results': [
            {'type': 'note', 'id': 'a', 'success': True},
            {'type': 'note', 'id': 'b', 'success': False, 'reason': STALE},
        ]})
        self.assertFalse(service.stale_preview_error(exc))

    def test_another_failure_reason_is_not_retried(self):
        exc = HTTPException(409, {'results': [{'type': 'note', 'id': 'n', 'success': False,
                                               'reason': 'not_in_recycle_bin'}]})
        self.assertFalse(service.stale_preview_error(exc))
        self.assertFalse(service.stale_preview_error(HTTPException(403, STALE)))


class RetryWiringGuardTests(unittest.TestCase):
    """The rebase guard: the retry policy is wired into every delete path."""

    def test_the_expiry_queue_keeps_the_retry_path(self):
        self.assertIn('retry_stranded_purge(', inspect.getsource(service.maintenance_tick))

    def test_every_delete_entrypoint_retries_a_stale_preview(self):
        for name in ('legacy_delete', 'legacy_delete_many', 'knowledge_cleanup'):
            self.assertIn('retry_stale_preview(', inspect.getsource(getattr(service, name)), name)

    def test_the_resources_delete_route_retries_a_stale_preview(self):
        source = (ROOT / 'backend/open_webui/routers/resources.py').read_text()
        self.assertIn('retry_stale_preview(', source)

    def test_the_budget_covers_the_whole_delay_sequence(self):
        """A 10-12s index has to fit: the last retries are the ones that work."""
        delays = service.PREVIEW_RETRY_DELAYS
        self.assertEqual(delays, tuple(sorted(delays)), 'delays must not decrease')
        self.assertLessEqual(sum(delays), service.PREVIEW_RETRY_BUDGET)
        self.assertGreaterEqual(service.PREVIEW_RETRY_BUDGET, 15.0)
        self.assertGreaterEqual(sum(delays), 10.0)


if __name__ == '__main__':
    unittest.main()