"""Guard: every background loop and the visibility filter must be wired up.

The 0.13.5 rebase dropped one block from ``main.py``'s lifespan:
``install_resource_visibility()`` and the ``asyncio.create_task`` calls that
started ``recording_worker``, ``resource_worker`` and
``call_retention_worker``. Each loss was invisible until its queue backed up:

* a queued recording was never claimed (transcription simply never happened);
* nothing called ``maintenance_tick``, so no recycle-bin entry was ever purged
  after its seven-day retention and abandoned ``preview`` task rows piled up;
* provider-call receipts never expired.

The guard lists all four startup points plus the shutdown cancels, and one tick
of ``maintenance_tick`` is exercised end to end: an expired entry is purged, a
still-referenced file is kept, an unexpired entry is untouched, an abandoned
preview is dropped. The module needs the application, so it belongs to the
``runtime`` layer in ``scripts/run_unit_tests.py``.
"""

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

_RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-resource-worker-')
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'resource-worker-startup-test'
os.environ['DATA_DIR'] = _RUNTIME_DIR
os.environ['DATABASE_URL'] = f"sqlite:///{Path(_RUNTIME_DIR) / 'webui.db'}"
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

from sqlalchemy import select  # noqa: E402
from open_webui.internal.db import get_async_db  # noqa: E402
from open_webui.models.files import File  # noqa: E402
from open_webui.models.knowledge import Knowledge, KnowledgeFile  # noqa: E402
from open_webui.models.resources import ResourceEntry, ResourceTask  # noqa: E402
from open_webui.models.users import User  # noqa: E402
from open_webui.utils.resource_service import maintenance_tick, resource_worker  # noqa: E402
from open_webui.utils.resource_visibility import including_recycled, install_resource_visibility  # noqa: E402

OWNER = 'worker-owner'
DAY = 86400


class _NoVectors:
    """Stand-in for the vector client: nothing is indexed in this test."""

    def __init__(self):
        self.deleted = []

    async def has_collection(self, collection_name=None):
        return False

    async def delete(self, collection_name=None, filter=None):  # noqa: A002
        self.deleted.append(collection_name)

    async def delete_collection(self, collection_name=None):
        self.deleted.append(collection_name)


def _epoch() -> int:
    return int(time.time())


async def _seed_user(db):
    db.add(User(id=OWNER, email='resource-worker-owner@example.com', role='admin', name='Owner',
                last_active_at=_epoch(), created_at=_epoch(), updated_at=_epoch()))


async def _seed_recycled_file(db, file_id: str, *, expired: bool, knowledge_id: str | None = None):
    now = _epoch()
    db.add(File(id=file_id, user_id=OWNER, hash='h', filename=f'{file_id}.png',
                path=f'/tmp/{file_id}.png', data={}, meta={}, created_at=now, updated_at=now))
    db.add(ResourceEntry(
        id=f'entry-{file_id}', type='file', resource_id=file_id, user_id=OWNER,
        state='recycled', title=f'{file_id}.png', size_bytes=1024,
        deleted_at=now - 8 * DAY, expires_at=now - DAY if expired else now + 7 * DAY,
        generation=1, data={},
    ))
    if knowledge_id:
        db.add(Knowledge(id=knowledge_id, user_id=OWNER, name='KB', description='', meta={},
                         created_at=now, updated_at=now))
        db.add(KnowledgeFile(id=f'link-{file_id}', knowledge_id=knowledge_id, file_id=file_id,
                             directory_id=None, user_id=OWNER, created_at=now, updated_at=now))


class ResourceWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install_resource_visibility()

    def setUp(self):
        self.vectors = _NoVectors()
        for patcher in (
            patch('open_webui.retrieval.vector.async_client.ASYNC_VECTOR_DB_CLIENT', self.vectors),
            patch('open_webui.storage.provider.Storage.delete_file', lambda path: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tick(self):
        asyncio.run(maintenance_tick())

    async def _entry_and_file(self, file_id):
        # A recycled row is hidden from ordinary queries by design.
        with including_recycled():
            async with get_async_db() as db:
                entry = await db.scalar(select(ResourceEntry).where(ResourceEntry.resource_id == file_id))
                row = await db.get(File, file_id)
                return (entry.state if entry else None), bool(row)

    def test_an_expired_recycle_entry_is_purged(self):
        file_id = 'expired-1'

        async def seed():
            async with get_async_db() as db:
                if not await db.get(User, OWNER):
                    await _seed_user(db)
                await _seed_recycled_file(db, file_id, expired=True)
                await db.commit()

        asyncio.run(seed())
        self.assertEqual(asyncio.run(self._entry_and_file(file_id)), ('recycled', True))

        self.tick()

        self.assertEqual(asyncio.run(self._entry_and_file(file_id)), ('purged', False))

    def test_a_referenced_file_survives_the_expiry_purge(self):
        file_id = 'expired-referenced'

        async def seed():
            async with get_async_db() as db:
                await _seed_recycled_file(db, file_id, expired=True, knowledge_id='kb-keeps-it')
                await db.commit()

        asyncio.run(seed())
        self.tick()

        state, exists = asyncio.run(self._entry_and_file(file_id))
        self.assertNotEqual(state, 'purged')
        self.assertTrue(exists, 'a file a knowledge base still links must not be deleted')

    def test_an_unexpired_entry_is_left_alone(self):
        file_id = 'still-in-bin'

        async def seed():
            async with get_async_db() as db:
                await _seed_recycled_file(db, file_id, expired=False)
                await db.commit()

        asyncio.run(seed())
        self.tick()

        self.assertEqual(asyncio.run(self._entry_and_file(file_id)), ('recycled', True))

    def test_the_started_worker_purges_without_being_asked(self):
        """The loop itself, not just one direct tick: this is what the lifespan runs."""
        file_id = 'worker-loop-expired'

        async def seed():
            async with get_async_db() as db:
                await _seed_recycled_file(db, file_id, expired=True)
                await db.commit()

        asyncio.run(seed())

        async def start_and_wait():
            task = asyncio.create_task(resource_worker())
            try:
                for _ in range(50):
                    await asyncio.sleep(0.2)
                    state, exists = await self._entry_and_file(file_id)
                    if state == 'purged':
                        return state, exists
                return await self._entry_and_file(file_id)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        self.assertEqual(asyncio.run(start_and_wait()), ('purged', False))

    def test_an_abandoned_preview_is_dropped(self):
        preview_id = 'stale-preview'

        async def seed():
            async with get_async_db() as db:
                db.add(ResourceTask(
                    id=preview_id, user_id=OWNER, key='preview-key', action='recycle',
                    state='preview', created_at=_epoch() - 2 * DAY, updated_at=_epoch() - 2 * DAY,
                    lease_until=0, attempts=0, results=[], payload={'items': [], 'options': {}},
                ))
                await db.commit()

        asyncio.run(seed())
        self.tick()

        async def remains():
            async with get_async_db() as db:
                return await db.get(ResourceTask, preview_id)

        self.assertIsNone(asyncio.run(remains()), 'a preview older than a day must be dropped')


class LifespanStartupTests(unittest.TestCase):
    """The rebase dropped this whole block once; the guard lists every line of it."""

    def lifespan_body(self) -> str:
        source = (ROOT / 'backend/open_webui/main.py').read_text()
        lifespan = source.split('async def lifespan(app: FastAPI):', 1)[1]
        # The function runs until the application object is created.
        return lifespan.split('\napp = FastAPI(', 1)[0]

    def test_the_lifespan_installs_the_recycled_visibility_guard(self):
        self.assertIn('install_resource_visibility()', self.lifespan_body())

    def test_the_lifespan_starts_every_background_worker(self):
        body = self.lifespan_body()
        for expected in (
            'app.state.recording_worker = asyncio.create_task(recording_worker(app))',
            'app.state.resource_worker = asyncio.create_task(resource_worker())',
            'app.state.provider_call_retention = asyncio.create_task(call_retention_worker())',
        ):
            with self.subTest(worker=expected):
                self.assertIn(expected, body)

    def test_shutdown_cancels_every_background_worker(self):
        body = self.lifespan_body()
        for name in ('recording_worker', 'resource_worker', 'provider_call_retention'):
            with self.subTest(worker=name):
                self.assertIn(f"'{name}'", body.split('SYSTEM_SHUTDOWN_STARTED', 1)[1])


if __name__ == '__main__':
    unittest.main()