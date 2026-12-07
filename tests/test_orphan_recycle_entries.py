"""Recycle-bin entries whose resource row is gone must still converge.

Deleting a knowledge base removes its ``knowledge_file`` /
``knowledge_directory`` rows. The entries that were recycled separately keep
pointing at those rows, so the bin can hold items that

* restore refuses (``owned_row`` answers ``404 Resource not found``),
* permanent delete refuses the same way, and
* ``maintenance_tick`` never looked at: its "row is missing" branch
  (``if not row: entry.state = 'purged'``) sits inside the query that selects
  ``expires_at <= now()``, and an orphan still has its full seven days to run.

Production ended up with such entries and the only way out was a manual
``DELETE FROM resource_entry`` (11 cleared by hand during the 2026-12-07
release, 5 left behind).

Now the tick sweeps the bin itself, a bounded window per cycle, and retires
what it finds with an audit record (``data['missing_resource']``) instead of
deleting the entry row. The interactions that used to dead-end were given
honest semantics: restoring one explains that the content is gone, and
permanently deleting one succeeds idempotently because that outcome is already
true.

These tests need the application, so the module belongs to the ``runtime``
layer in ``scripts/run_unit_tests.py``.
"""

import asyncio
import os
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]

# Importing the application runs migrations against DATA_DIR/DATABASE_URL, so
# point both at a throwaway directory instead of the developer's real data.
_RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-orphan-entries-')
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'orphan-recycle-entry-test'
os.environ['DATA_DIR'] = _RUNTIME_DIR
os.environ['DATABASE_URL'] = f"sqlite:///{Path(_RUNTIME_DIR) / 'webui.db'}"
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from open_webui.internal.db import get_async_db  # noqa: E402
from open_webui.main import app  # noqa: E402
from open_webui.models.knowledge import KnowledgeFile  # noqa: E402
from open_webui.models.notes import Note  # noqa: E402
from open_webui.models.resources import ResourceEntry  # noqa: E402
from open_webui.models.users import User  # noqa: E402
from open_webui.utils import resource_service as service  # noqa: E402
from open_webui.utils.auth import get_verified_user  # noqa: E402
from open_webui.utils.resource_visibility import (  # noqa: E402
    including_recycled,
    install_resource_visibility,
)

OWNER = SimpleNamespace(id='orphan-owner', role='admin', email='orphan@example.com', name='Owner')
MISSING = service.MISSING_RESOURCE


def _epoch() -> int:
    return int(time.time())


async def _seed_user():
    async with get_async_db() as db:
        if await db.get(User, OWNER.id):
            return
        stamp = _epoch()
        db.add(User(id=OWNER.id, email=OWNER.email, role='admin', name=OWNER.name,
                    last_active_at=stamp, created_at=stamp, updated_at=stamp))
        await db.commit()


def _seed_orphan(name: str, *, kind: str = 'knowledge_file', deleted_at: int | None = None,
                 expires_at: int | None = None) -> tuple[str, str]:
    """A recycled entry whose referenced row was never created (= lost)."""
    entry_id = f'entry-{name}'
    resource_id = f'ghost-{name}'
    stamp = deleted_at if deleted_at is not None else _epoch()
    expiry = expires_at if expires_at is not None else _epoch() + 6 * 86400

    async def seed():
        await _seed_user()
        async with get_async_db() as db:
            db.add(ResourceEntry(id=entry_id, type=kind, resource_id=resource_id,
                                 user_id=OWNER.id, state='recycled',
                                 title=f'Knowledge attachment · {name}', size_bytes=0,
                                 cutoff_at=0, deleted_at=stamp, expires_at=expiry,
                                 generation=1, data={'children': [], 'knowledge_write': True}))
            await db.commit()

    asyncio.run(seed())
    return entry_id, resource_id


def _read_entry(entry_id: str):
    async def read():
        with including_recycled():
            async with get_async_db() as db:
                return await db.get(ResourceEntry, entry_id, populate_existing=True)

    return asyncio.run(read())


class OrphanSweepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install_resource_visibility()
        asyncio.run(_seed_user())

    def setUp(self):
        # The cursor is process-local; a previous test must not skip an entry.
        service._orphan_cursor = None
        self.addCleanup(setattr, service, '_orphan_cursor', None)
        # Socket.IO is not connected here; event delivery is not under test.
        patcher = patch.object(service, 'resource_changed', lambda *a, **k: asyncio.sleep(0))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tick(self):
        asyncio.run(service.maintenance_tick())

    def test_a_recycled_entry_without_its_row_is_retired_with_an_audit_record(self):
        entry_id, _ = _seed_orphan('sweep-orphan')

        self.tick()

        entry = _read_entry(entry_id)
        self.assertEqual(entry.state, 'purged')
        audit = entry.data[MISSING]
        self.assertEqual(audit['reason'], MISSING)
        self.assertEqual(audit['previous_state'], 'recycled')
        self.assertEqual(audit['type'], 'knowledge_file')
        self.assertIn('detected_at', audit)

    def test_a_healthy_recycled_entry_is_left_alone(self):
        note_id, entry_id = 'note-healthy', 'entry-note-healthy'
        stamp = _epoch()

        async def seed():
            async with get_async_db() as db:
                with including_recycled():
                    db.add(Note(id=note_id, user_id=OWNER.id, title='Healthy note',
                                data={'content': {'md': 'body'}}, meta={}, folder_id=None,
                                created_at=stamp, updated_at=stamp))
                    db.add(ResourceEntry(id=entry_id, type='note', resource_id=note_id,
                                         user_id=OWNER.id, state='recycled', title='Healthy note',
                                         size_bytes=0, cutoff_at=0, deleted_at=stamp,
                                         expires_at=stamp + 6 * 86400, generation=1, data={}))
                    await db.commit()

        asyncio.run(seed())

        self.tick()

        entry = _read_entry(entry_id)
        self.assertEqual(entry.state, 'recycled', 'a restoreable entry must stay restorable')
        self.assertNotIn(MISSING, entry.data)
        with including_recycled():
            async def still_there():
                async with get_async_db() as db:
                    return await db.get(Note, note_id)

            self.assertIsNotNone(asyncio.run(still_there()))

    def test_an_expired_entry_with_its_row_is_purged_without_the_orphan_marker(self):
        note_id, entry_id = 'note-expired', 'entry-note-expired'
        stamp = _epoch()

        async def seed():
            async with get_async_db() as db:
                with including_recycled():
                    db.add(Note(id=note_id, user_id=OWNER.id, title='Expired note',
                                data={'content': {'md': 'body'}}, meta={}, folder_id=None,
                                created_at=stamp, updated_at=stamp))
                    db.add(ResourceEntry(id=entry_id, type='note', resource_id=note_id,
                                         user_id=OWNER.id, state='recycled', title='Expired note',
                                         size_bytes=0, cutoff_at=0, deleted_at=stamp - service.RETENTION,
                                         expires_at=stamp - 60, generation=1, data={}))
                    await db.commit()

        asyncio.run(seed())

        self.tick()

        entry = _read_entry(entry_id)
        self.assertEqual(entry.state, 'purged')
        self.assertNotIn(MISSING, entry.data, 'a real purge must not look like a retired orphan')

    def test_one_tick_sweeps_only_a_bounded_window(self):
        # Old ``deleted_at`` keeps these at the head of the sweep order, while a
        # future ``expires_at`` keeps the expiry branch out of the way.
        seeded = [_seed_orphan(f'bounded-{index}', deleted_at=1_000_000 + index,
                              expires_at=_epoch() + 6 * 86400) for index in range(3)]

        with patch.object(service, 'ORPHAN_SWEEP_LIMIT', 2):
            self.tick()
            states = [_read_entry(entry_id).state for entry_id, _ in seeded]
            self.assertEqual(states.count('purged'), 2,
                             'the sweep must stop at the per-tick budget')

            self.tick()

        states = [_read_entry(entry_id).state for entry_id, _ in seeded]
        self.assertEqual(states, ['purged', 'purged', 'purged'],
                         'the next tick must pick up what the window left behind')

    def test_the_tick_runs_the_sweep(self):
        sweep = AsyncMock(return_value=[])
        with patch.object(service, 'sweep_missing_entries', sweep):
            self.tick()
        sweep.assert_awaited()


class OrphanInteractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install_resource_visibility()
        asyncio.run(_seed_user())

    def setUp(self):
        service._orphan_cursor = None
        self.addCleanup(setattr, service, '_orphan_cursor', None)
        app.dependency_overrides[get_verified_user] = lambda: OWNER
        self.addCleanup(app.dependency_overrides.pop, get_verified_user, None)
        patcher = patch.object(service, 'resource_changed', lambda *a, **k: asyncio.sleep(0))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def test_preflight_says_the_entry_is_purgeable_but_not_restorable(self):
        entry_id, _ = _seed_orphan('preflight')

        restore = self.client.post('/api/v1/resources/preflight', json={
            'action': 'restore', 'items': [{'type': 'knowledge_file', 'id': entry_id}], 'options': {},
        })
        self.assertEqual(restore.status_code, 200, restore.text)
        item = restore.json()['items'][0]
        self.assertFalse(item['allowed'])
        self.assertEqual(item['reasons'], [MISSING])
        self.assertEqual(item['orphan'], MISSING)

        purge = self.client.post('/api/v1/resources/preflight', json={
            'action': 'purge', 'items': [{'type': 'knowledge_file', 'id': entry_id}], 'options': {},
        })
        self.assertEqual(purge.status_code, 200, purge.text)
        self.assertEqual(purge.json()['allowed'], 1)

    def test_restoring_an_orphan_explains_instead_of_saying_resource_not_found(self):
        entry_id, _ = _seed_orphan('restore')

        response = self.client.post('/api/v1/resources/restore',
                                    json={'ids': [entry_id], 'type': 'knowledge_file'})

        self.assertEqual(response.status_code, 409, response.text)
        detail = response.json()['detail']
        self.assertEqual(detail['reason'], MISSING)
        self.assertIn('delete it permanently', detail['message'])
        self.assertEqual(detail['items'][0]['reasons'], [MISSING])
        self.assertNotIn('Resource not found', response.text)
        # The refusal must not consume the entry: the tick retires it later.
        self.assertEqual(_read_entry(entry_id).state, 'recycled')

    def test_permanently_deleting_an_orphan_succeeds_and_records_why(self):
        entry_id, resource_id = _seed_orphan('purge')

        response = self.client.post('/api/v1/resources/delete', json={
            'ids': [entry_id], 'type': 'knowledge_file', 'permanent': True,
        })

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['deleted'], 1)
        self.assertTrue(body['results'][0]['success'])
        self.assertEqual(body['results'][0]['orphan'], MISSING)
        entry = _read_entry(entry_id)
        self.assertEqual(entry.state, 'purged')
        self.assertEqual(entry.resource_id, resource_id, 'the entry row is kept as the audit trail')
        self.assertEqual(entry.data[MISSING]['reason'], MISSING)

    def test_a_row_that_is_back_before_the_task_runs_is_not_retired(self):
        entry_id, _ = _seed_orphan('late-row')

        async def preview_and_submit():
            async with get_async_db() as db:
                preview = await service.make_preview(
                    db, OWNER, 'purge', [{'type': 'knowledge_file', 'id': entry_id}], {})
                task = await service.submit(db, OWNER, preview['id'], f'late-row-{uuid.uuid4()}')
                return task.id

        task_id = asyncio.run(preview_and_submit())

        async def read_task():
            async with get_async_db() as db:
                return await db.get(service.ResourceTask, task_id, populate_existing=True)

        # The row is back by the time the task runs (the parent was restored in
        # the meantime, say). Retiring the entry then would destroy live
        # content, so the item has to fail as stale and re-preview instead.
        with patch.object(service, 'missing_resource', AsyncMock(return_value=False)):
            asyncio.run(service.run_task(task_id))
        task = asyncio.run(read_task())

        self.assertEqual(_read_entry(entry_id).state, 'recycled',
                         'live content must never be retired by a stale preview')
        self.assertFalse(task.results[0]['success'])
        self.assertEqual(task.results[0]['reason'], service.STALE_PREVIEW_REASON)


if __name__ == '__main__':
    unittest.main()
