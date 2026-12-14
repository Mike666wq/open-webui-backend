"""A recycled file attached to a knowledge base must still converge.

Production ended up with seven recycled ``file`` entries that could never be
purged. Each one had been cascaded into the bin when its owning entry was
recycled — either a detached ``knowledge_file`` link or a whole knowledge base
— and that owner keeps its ``knowledge_file`` row for seven days so a restore
can put the file back. ``purge`` asked the conservative ``references()`` (which
counts every row, recycled or not) and answered ``409 referenced``; the expiry
queue re-armed the same task after every backoff, forever. Worse, the impact
preview for ``purge`` never checked references at all, so it answered
``allowed=true`` and execution then refused.

The rules now:

* ``blocking_references`` only counts a knowledge reference while the side
  that could restore the file is live, restorable (unexpired recycle entry) or
  being purged. An expired/purged link no longer protects anything; the file
  purge removes the association row together with the file.
* ``purge_protections`` is the single check used by the preview, the expiry
  queue and ``purge`` itself, so preview and execution agree.
* The expiry batch purges a parent entry before its retained attachment, and a
  still-protected file is left alone instead of being retried every backoff.
  Once the protecting side disappears, ``retry_stranded_purge`` re-arms the
  parked task.

These tests need the application (SQLAlchemy/FastAPI), so this module belongs
to the ``runtime`` layer in ``scripts/run_unit_tests.py``.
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
_RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-recycle-knowledge-file-')
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'recycle-knowledge-file-test'
os.environ['DATA_DIR'] = _RUNTIME_DIR
os.environ['DATABASE_URL'] = f"sqlite:///{Path(_RUNTIME_DIR) / 'webui.db'}"
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

from fastapi import HTTPException  # noqa: E402
from open_webui.internal.db import get_async_db  # noqa: E402

# Importing the app runs the migrations that create the tables in DATA_DIR.
from open_webui.main import app  # noqa: F401,E402
from open_webui.models.files import File  # noqa: E402
from open_webui.models.knowledge import Knowledge, KnowledgeFile  # noqa: E402
from open_webui.models.resources import ResourceEntry, ResourceTask  # noqa: E402
from open_webui.models.users import User  # noqa: E402
from open_webui.retrieval.vector import async_client as async_vector_client  # noqa: E402
from open_webui.storage.provider import Storage  # noqa: E402
from open_webui.utils import resource_service as service  # noqa: E402
from open_webui.utils.resource_visibility import (  # noqa: E402
    including_recycled,
    install_resource_visibility,
)
from sqlalchemy import select  # noqa: E402

OWNER = SimpleNamespace(id='rkfp-owner', role='admin', email='rkfp@example.com', name='Owner')


def _epoch() -> int:
    return int(time.time())


class FakeVectorDB:
    def __init__(self, collections=()):
        self.collections = set(collections)
        self.deleted_collections = []

    async def has_collection(self, collection_name):
        return collection_name in self.collections

    async def delete_collection(self, collection_name):
        self.collections.discard(collection_name)
        self.deleted_collections.append(collection_name)

    async def delete(self, collection_name, filter=None):
        self.deleted_collections.append((collection_name, filter))


async def _seed_user():
    async with get_async_db() as db:
        if await db.get(User, OWNER.id):
            return
        stamp = _epoch()
        db.add(User(id=OWNER.id, email=OWNER.email, role='admin', name=OWNER.name,
                    last_active_at=stamp, created_at=stamp, updated_at=stamp))
        await db.commit()


def _seed_file(db, file_id: str, *, path: str | None = 'stored/file.txt') -> None:
    stamp = _epoch()
    db.add(File(id=file_id, user_id=OWNER.id, hash=f'h-{file_id}', filename=f'{file_id}.pdf',
                path=path, data={'status': 'completed'}, meta={'size': 42},
                created_at=stamp, updated_at=stamp))


def _seed_knowledge(db, knowledge_id: str) -> None:
    stamp = _epoch()
    db.add(Knowledge(id=knowledge_id, user_id=OWNER.id, name=knowledge_id, description='',
                     meta={}, created_at=stamp, updated_at=stamp))


def _seed_link(db, link_id: str, knowledge_id: str, file_id: str) -> None:
    stamp = _epoch()
    db.add(KnowledgeFile(id=link_id, knowledge_id=knowledge_id, file_id=file_id, directory_id=None,
                         user_id=OWNER.id, created_at=stamp, updated_at=stamp))


def _seed_entry(db, entry_id: str, kind: str, resource_id: str, *, state: str = 'recycled',
                deleted_at: int | None = None, expires_at: int | None = None,
                generation: int = 1, data: dict | None = None) -> None:
    stamp = _epoch()
    db.add(ResourceEntry(
        id=entry_id, type=kind, resource_id=resource_id, user_id=OWNER.id, state=state,
        title=resource_id, size_bytes=0, cutoff_at=0,
        deleted_at=stamp - service.RETENTION if deleted_at is None else deleted_at,
        expires_at=stamp - 120 if expires_at is None else expires_at,
        generation=generation, data=data or {},
    ))


def _seed_task(db, task_id: str, key: str, item: dict, *, state: str = 'failed',
               results: list | None = None, updated_at: int | None = None,
               attempts: int = 1) -> None:
    db.add(ResourceTask(
        id=task_id, user_id=OWNER.id, key=key, action='purge', state=state,
        created_at=_epoch() - 7200, updated_at=updated_at if updated_at is not None else _epoch() - 3600,
        lease_until=0, lease_token=None, attempts=attempts,
        payload={'items': [item], 'options': {}}, results=results or [],
    ))


def _read_entry(entry_id: str):
    async def read():
        with including_recycled():
            async with get_async_db() as db:
                return await db.get(ResourceEntry, entry_id, populate_existing=True)
    return asyncio.run(read())


def _row_exists(model, row_id: str) -> bool:
    async def read():
        with including_recycled():
            async with get_async_db() as db:
                return await db.get(model, row_id) is not None
    return asyncio.run(read())


def _run(action: str, items: list, options: dict | None = None):
    """preview -> submit -> run_task, the way the routes do it."""
    async def run():
        async with get_async_db() as db:
            preview = await service.make_preview(db, OWNER, action, items, options or {})
            if not preview['allowed']:
                return preview
            task = await service.submit(db, OWNER, preview['id'], f'key-{uuid.uuid4()}')
            task_id = task.id
        await service.run_task(task_id)
        async with get_async_db() as db:
            task = await db.get(ResourceTask, task_id, populate_existing=True)
            return {**service.task_response(task), 'preview': preview}
    return asyncio.run(run())


def _tick():
    asyncio.run(service.maintenance_tick())


class RecycleBinTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install_resource_visibility()
        asyncio.run(_seed_user())

    def setUp(self):
        patcher = patch.object(service, 'resource_changed', lambda *a, **k: asyncio.sleep(0))
        patcher.start()
        self.addCleanup(patcher.stop)

    def seed(self, statements):
        """Run a seeding callback against a fresh session."""
        async def apply():
            async with get_async_db() as db:
                statements(db)
                await db.commit()
        asyncio.run(apply())


class LiveReferenceTests(RecycleBinTestCase):
    """A file still referenced by a live knowledge base stays protected."""

    def test_an_expired_file_under_a_live_knowledge_base_is_not_queued_for_purge(self):
        file_id, kb_id, link_id, entry_id = 'live-file', 'live-kb', 'live-link', 'entry-live-file'
        self.seed(lambda db: (
            _seed_file(db, file_id), _seed_knowledge(db, kb_id), _seed_link(db, link_id, kb_id, file_id),
            _seed_entry(db, entry_id, 'file', file_id),
        ))

        _tick()
        _tick()

        entry = _read_entry(entry_id)
        self.assertEqual(entry.state, 'recycled', 'a live reference must keep the file')
        self.assertTrue(_row_exists(File, file_id))

        async def tasks():
            async with get_async_db() as db:
                return list((await db.scalars(select(ResourceTask).where(
                    ResourceTask.key == f'expiry:{entry_id}:1'))).all())
        self.assertEqual(asyncio.run(tasks()), [], 'no purge task should be created while protected')

    def test_a_failed_reference_purge_is_not_rearmed_while_the_reference_lives(self):
        file_id, kb_id, link_id = 'stuck-file', 'stuck-kb', 'stuck-link'
        entry_id, task_id = 'entry-stuck-file', 'task-stuck-file'
        item = {'type': 'file', 'id': file_id, 'allowed': True, 'reasons': [],
                'entry_id': entry_id, 'version': 'v1'}

        def seed(db):
            _seed_file(db, file_id)
            _seed_knowledge(db, kb_id)
            _seed_link(db, link_id, kb_id, file_id)
            _seed_entry(db, entry_id, 'file', file_id, state='purging',
                        data={'purge_task': task_id, 'children': []})
            _seed_task(db, task_id, f'expiry:{entry_id}:1', item,
                       results=[{'type': 'file', 'id': file_id, 'success': False, 'reason': 'referenced'}])
        self.seed(seed)

        _tick()
        _tick()

        async def read():
            async with get_async_db() as db:
                return await db.get(ResourceTask, task_id, populate_existing=True)
        task = asyncio.run(read())
        self.assertEqual(task.state, 'failed')
        self.assertEqual(task.attempts, 1, 'the parked task must not be replayed on every tick')
        self.assertIsNone(task.payload.get('retries'))
        self.assertEqual(_read_entry(entry_id).state, 'purging')
        self.assertTrue(_row_exists(File, file_id))


class KnowledgeOwnerExpiredTests(RecycleBinTestCase):
    """Once the owning entry expired, its file purges with its vectors/object."""

    def test_a_recycled_knowledge_base_lets_its_expired_file_purge(self):
        """Production shape B: KB recycled as a unit, file cascaded as its child."""
        file_id, kb_id, link_id = 'kbchild-file', 'kbchild-kb', 'kbchild-link'
        kb_entry, file_entry = 'entry-kbchild-kb', 'entry-kbchild-file'
        path = 'stored/kbchild.pdf'

        def seed(db):
            _seed_file(db, file_id, path=path)
            _seed_knowledge(db, kb_id)
            _seed_link(db, link_id, kb_id, file_id)
            _seed_entry(db, kb_entry, 'knowledge', kb_id, data={'children': [
                {'id': file_entry, 'generation': 1}]})
            _seed_entry(db, file_entry, 'file', file_id, data={'parent': kb_entry})
        self.seed(seed)

        fake = FakeVectorDB({f'file-{file_id}', kb_id})
        deleted_paths = []
        with patch.object(async_vector_client, 'ASYNC_VECTOR_DB_CLIENT', fake), \
             patch.object(Storage, 'delete_file', lambda p: deleted_paths.append(p)):
            _tick()

        self.assertEqual(_read_entry(kb_entry).state, 'purged')
        self.assertEqual(_read_entry(file_entry).state, 'purged')
        self.assertFalse(_row_exists(Knowledge, kb_id))
        self.assertFalse(_row_exists(KnowledgeFile, link_id))
        self.assertFalse(_row_exists(File, file_id))
        self.assertIn(kb_id, fake.deleted_collections)
        self.assertIn(f'file-{file_id}', fake.deleted_collections)
        self.assertEqual(deleted_paths, [path])

    def test_a_detached_link_that_expired_lets_its_file_purge(self):
        """Production shape A: knowledge kept, link detached and expired."""
        file_id, kb_id, link_id = 'detached-file', 'detached-kb', 'detached-link'
        link_entry, file_entry = 'entry-detached-link', 'entry-detached-file'
        path = 'stored/detached.pdf'

        def seed(db):
            _seed_file(db, file_id, path=path)
            _seed_knowledge(db, kb_id)
            _seed_link(db, link_id, kb_id, file_id)
            _seed_entry(db, link_entry, 'knowledge_file', link_id, data={'children': [
                {'id': file_entry, 'generation': 1}]})
            _seed_entry(db, file_entry, 'file', file_id, data={'parent': link_entry})
        self.seed(seed)

        fake = FakeVectorDB({f'file-{file_id}'})
        deleted_paths = []
        with patch.object(async_vector_client, 'ASYNC_VECTOR_DB_CLIENT', fake), \
             patch.object(Storage, 'delete_file', lambda p: deleted_paths.append(p)):
            _tick()

        self.assertEqual(_read_entry(link_entry).state, 'purged')
        self.assertEqual(_read_entry(file_entry).state, 'purged')
        self.assertFalse(_row_exists(KnowledgeFile, link_id))
        self.assertFalse(_row_exists(File, file_id))
        self.assertTrue(_row_exists(Knowledge, kb_id), 'the live knowledge base itself stays')
        self.assertIn(f'file-{file_id}', fake.deleted_collections)
        self.assertEqual(deleted_paths, [path])


class PreviewMatchesExecutionTests(RecycleBinTestCase):
    def test_preview_blocks_a_referenced_file_and_purge_agrees(self):
        file_id, kb_id, link_id, entry_id = 'blocked-file', 'blocked-kb', 'blocked-link', 'entry-blocked-file'

        def seed(db):
            _seed_file(db, file_id)
            _seed_knowledge(db, kb_id)
            _seed_link(db, link_id, kb_id, file_id)
            _seed_entry(db, entry_id, 'file', file_id, expires_at=_epoch() + 3600)
        self.seed(seed)

        async def preview_and_execute():
            async with get_async_db() as db:
                preview = await service.make_preview(
                    db, OWNER, 'purge', [{'type': 'file', 'id': file_id}], {})
                entry = await db.get(ResourceEntry, entry_id)
                with including_recycled():
                    row = await db.get(File, file_id)
                    with self.assertRaises(HTTPException) as caught:
                        await service.purge(db, row, 'file', entry, lambda steps: asyncio.sleep(0))
                return preview, caught.exception
        preview, error = asyncio.run(preview_and_execute())
        self.assertFalse(preview['allowed'], preview)
        self.assertIn('referenced', preview['items'][0]['reasons'])
        self.assertEqual(error.status_code, 409)
        self.assertEqual(error.detail, 'referenced')

    def test_an_expired_link_previews_as_allowed_and_executes(self):
        file_id, kb_id, link_id = 'allowed-file', 'allowed-kb', 'allowed-link'
        link_entry, file_entry = 'entry-allowed-link', 'entry-allowed-file'
        path = 'stored/allowed.pdf'

        def seed(db):
            _seed_file(db, file_id, path=path)
            _seed_knowledge(db, kb_id)
            _seed_link(db, link_id, kb_id, file_id)
            _seed_entry(db, link_entry, 'knowledge_file', link_id)
            _seed_entry(db, file_entry, 'file', file_id, data={'parent': link_entry})
        self.seed(seed)

        fake = FakeVectorDB({f'file-{file_id}'})
        deleted_paths = []
        with patch.object(async_vector_client, 'ASYNC_VECTOR_DB_CLIENT', fake), \
             patch.object(Storage, 'delete_file', lambda p: deleted_paths.append(p)):
            task = _run('purge', [{'type': 'file', 'id': file_id}])

        self.assertTrue(task['preview']['allowed'], task['preview'])
        self.assertEqual(task['state'], 'completed', task)
        self.assertTrue(task['results'][0]['success'], task)
        self.assertTrue(task['results'][0]['vector_removed'])
        self.assertEqual(_read_entry(file_entry).state, 'purged')
        self.assertFalse(_row_exists(File, file_id))
        self.assertIn(f'file-{file_id}', fake.deleted_collections)
        self.assertEqual(deleted_paths, [path])


class RestoreStillWorksTests(RecycleBinTestCase):
    def test_a_recycled_knowledge_base_restores_its_file(self):
        file_id, kb_id, link_id = 'restorekb-file', 'restorekb-kb', 'restorekb-link'
        self.seed(lambda db: (
            _seed_file(db, file_id), _seed_knowledge(db, kb_id), _seed_link(db, link_id, kb_id, file_id),
        ))

        recycled = _run('recycle', [{'type': 'knowledge', 'id': kb_id}], {'include_shared': True})
        self.assertEqual(recycled['state'], 'completed', recycled)

        async def entries():
            async with get_async_db() as db:
                return list((await db.scalars(select(ResourceEntry).where(
                    ResourceEntry.resource_id.in_([kb_id, file_id])))).all())
        kb_entry, file_entry = sorted(asyncio.run(entries()), key=lambda e: e.type)
        self.assertEqual(file_entry.state, 'recycled', 'the attachment is cascaded with its base')

        # A restorable parent protects the file: purge preview must say so.
        async def preview_purge():
            async with get_async_db() as db:
                return await service.make_preview(
                    db, OWNER, 'purge', [{'type': 'file', 'id': file_id}], {})
        preview = asyncio.run(preview_purge())
        self.assertFalse(preview['allowed'], preview)
        self.assertIn('referenced', preview['items'][0]['reasons'])

        restored = _run('restore', [{'type': 'knowledge', 'id': kb_id}])
        self.assertEqual(restored['state'], 'completed', restored)
        self.assertEqual(_read_entry(kb_entry.id).state, 'active')
        self.assertEqual(_read_entry(file_entry.id).state, 'active')
        self.assertTrue(_row_exists(File, file_id))
        self.assertTrue(_row_exists(KnowledgeFile, link_id))

    def test_a_detached_link_restores_its_file(self):
        file_id, kb_id, link_id = 'restorelink-file', 'restorelink-kb', 'restorelink-link'
        self.seed(lambda db: (
            _seed_file(db, file_id), _seed_knowledge(db, kb_id), _seed_link(db, link_id, kb_id, file_id),
        ))

        recycled = _run('recycle', [{'type': 'knowledge_file', 'id': link_id}])
        self.assertEqual(recycled['state'], 'completed', recycled)

        async def entries():
            async with get_async_db() as db:
                return list((await db.scalars(select(ResourceEntry).where(
                    ResourceEntry.resource_id.in_([link_id, file_id])))).all())
        link_entry, file_entry = sorted(asyncio.run(entries()), key=lambda e: e.type)
        self.assertEqual(link_entry.state, 'recycled')
        self.assertEqual(file_entry.state, 'recycled')

        async def preview_purge():
            async with get_async_db() as db:
                return await service.make_preview(
                    db, OWNER, 'purge', [{'type': 'file', 'id': file_id}], {})
        preview = asyncio.run(preview_purge())
        self.assertFalse(preview['allowed'], preview)

        restored = _run('restore', [{'type': 'knowledge_file', 'id': link_id}])
        self.assertEqual(restored['state'], 'completed', restored)
        self.assertEqual(_read_entry(link_entry.id).state, 'active')
        self.assertEqual(_read_entry(file_entry.id).state, 'active')
        self.assertTrue(_row_exists(File, file_id))
        self.assertTrue(_row_exists(KnowledgeFile, link_id))


class BackoffAndTerminalStateTests(RecycleBinTestCase):
    def test_a_parked_reference_failure_resumes_once_the_reference_is_purged(self):
        file_id, kb_id, link_id = 'parked-file', 'parked-kb', 'parked-link'
        entry_id, task_id = 'entry-parked-file', 'task-parked-file'
        item = {'type': 'file', 'id': file_id, 'allowed': True, 'reasons': [],
                'entry_id': entry_id, 'version': 'stale-version'}

        def seed(db):
            _seed_file(db, file_id)
            _seed_knowledge(db, kb_id)
            _seed_link(db, link_id, kb_id, file_id)
            _seed_entry(db, entry_id, 'file', file_id)
            _seed_task(db, task_id, f'expiry:{entry_id}:1', item, state='failed',
                       results=[{'type': 'file', 'id': file_id, 'success': False, 'reason': 'referenced'}])
        self.seed(seed)

        _tick()
        _tick()

        async def read_task():
            async with get_async_db() as db:
                return await db.get(ResourceTask, task_id, populate_existing=True)
        task = asyncio.run(read_task())
        self.assertEqual(task.state, 'failed', 'a live reference parks the task terminally')
        self.assertEqual(task.attempts, 1, 'no retry while the reference is live')
        self.assertEqual(_read_entry(entry_id).state, 'recycled')

        # The reference goes away (its owner was purged): the parked task is
        # re-armed with a fresh version and the file is purged. Same task row.
        async def unlink():
            with including_recycled():
                async with get_async_db() as db:
                    link = await db.get(KnowledgeFile, link_id)
                    await db.delete(link)
                    await db.commit()
        asyncio.run(unlink())

        fake = FakeVectorDB({f'file-{file_id}'})
        with patch.object(async_vector_client, 'ASYNC_VECTOR_DB_CLIENT', fake), \
             patch.object(Storage, 'delete_file', lambda p: None):
            _tick()

        task = asyncio.run(read_task())
        self.assertEqual(task.state, 'completed', task.results)
        self.assertEqual(_read_entry(entry_id).state, 'purged')
        self.assertFalse(_row_exists(File, file_id))

        async def tasks():
            async with get_async_db() as db:
                return list((await db.scalars(select(ResourceTask).where(
                    ResourceTask.key == f'expiry:{entry_id}:1'))).all())
        self.assertEqual(len(asyncio.run(tasks())), 1, 're-armed in place, never duplicated')


class PurgeWiringGuardTests(unittest.TestCase):
    """The same reference check is wired into preview, tick and purge."""

    def test_preview_uses_the_shared_purge_check(self):
        self.assertIn('purge_protections(', inspect.getsource(service.make_preview))

    def test_purge_uses_the_shared_purge_check(self):
        self.assertIn('purge_protections(', inspect.getsource(service.purge))

    def test_expiry_queue_orders_parents_and_skips_protected_files(self):
        source = inspect.getsource(service.maintenance_tick)
        self.assertIn('purge_protections(', source)
        self.assertIn('blocking_references(', source)
        self.assertIn('_parent_depth', source)

    def test_the_retry_path_consults_blocking_references(self):
        source = inspect.getsource(service.retry_stranded_purge)
        self.assertIn('blocking_references(', source)
        self.assertIn('reference_blocked_failures(', source)

    def test_the_runtime_layer_registers_this_module(self):
        runner = (ROOT / 'scripts/run_unit_tests.py').read_text()
        self.assertIn("'test_recycle_knowledge_file_purge'", runner)


if __name__ == '__main__':
    unittest.main()
