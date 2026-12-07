"""Regression guards for deleting a whole knowledge base.

A shared knowledge base (one with an ``access_grant``) could not be deleted at
all: ``protections`` answered ``shared_confirmation_required`` for every base,
and neither ``DELETE /api/v1/knowledge/{id}/delete`` nor the legacy
``POST /api/v1/resources/delete`` body carried a way to confirm. In real data
six of seven bases are shared, so "delete a knowledge base" was a dead path.

The rule now matches the directory one: an empty base removes nothing from its
members and needs no confirmation; a base that still holds documents needs an
explicit ``confirm_shared``, and then it is recycled like any other resource
(the recycle bin lists it and a restore still works).

These tests need the application, so the module belongs to the ``runtime``
layer in ``scripts/run_unit_tests.py``.
"""

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

_RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-knowledge-base-delete-')
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'knowledge-base-delete-test'
os.environ['DATA_DIR'] = _RUNTIME_DIR
os.environ['DATABASE_URL'] = f"sqlite:///{Path(_RUNTIME_DIR) / 'webui.db'}"
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

from sqlalchemy import select  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from open_webui.internal.db import get_async_db  # noqa: E402
from open_webui.main import app  # noqa: E402
from open_webui.models.access_grants import AccessGrant  # noqa: E402
from open_webui.models.files import File  # noqa: E402
from open_webui.models.knowledge import Knowledge, KnowledgeFile  # noqa: E402
from open_webui.models.resources import ResourceEntry  # noqa: E402
from open_webui.models.users import User  # noqa: E402
from open_webui.routers import knowledge as knowledge_router  # noqa: E402
from open_webui.routers import resources as resources_router  # noqa: E402
from open_webui.utils.auth import get_verified_user  # noqa: E402
from open_webui.utils.resource_visibility import install_resource_visibility  # noqa: E402

OWNER = SimpleNamespace(id='kb-delete-owner', role='admin', email='kb-delete@example.com', name='Owner')

EMPTY_SHARED = 'kb-empty-shared'
FULL_SHARED = 'kb-full-shared'
FULL_SHARED_ROUTE = 'kb-full-shared-resources'
OPEN_FULL = 'kb-open-full'
UNTOUCHED = 'kb-untouched'


def _epoch() -> int:
    return int(time.time())


async def _seed_knowledge(db, knowledge_id: str, *, shared: bool, documents: int = 0):
    now = _epoch()
    db.add(Knowledge(id=knowledge_id, user_id=OWNER.id, name=knowledge_id, description='',
                     meta={}, created_at=now, updated_at=now))
    if shared:
        db.add(AccessGrant(id=f'grant-{knowledge_id}', resource_type='knowledge', resource_id=knowledge_id,
                           principal_type='user', principal_id='reader', permission='read', created_at=now))
    for index in range(documents):
        file_id = f'{knowledge_id}-file-{index}'
        db.add(File(id=file_id, user_id=OWNER.id, hash='h', filename=f'{file_id}.md', path=None,
                    data={}, meta={}, created_at=now, updated_at=now))
        db.add(KnowledgeFile(id=f'{knowledge_id}-link-{index}', knowledge_id=knowledge_id, file_id=file_id,
                             directory_id=None, user_id=OWNER.id, created_at=now, updated_at=now))


async def _seed():
    async with get_async_db() as db:
        db.add(User(id=OWNER.id, email=OWNER.email, role='admin', name=OWNER.name,
                    last_active_at=_epoch(), created_at=_epoch(), updated_at=_epoch()))
        await _seed_knowledge(db, EMPTY_SHARED, shared=True)
        await _seed_knowledge(db, FULL_SHARED, shared=True, documents=2)
        await _seed_knowledge(db, FULL_SHARED_ROUTE, shared=True, documents=1)
        await _seed_knowledge(db, OPEN_FULL, shared=False, documents=1)
        await _seed_knowledge(db, UNTOUCHED, shared=True, documents=1)
        await db.commit()


async def _entries(resource_ids):
    async with get_async_db() as db:
        rows = (await db.scalars(select(ResourceEntry).where(
            ResourceEntry.resource_id.in_(list(resource_ids)),
        ))).all()
        return rows


class KnowledgeBaseDeleteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install_resource_visibility()
        asyncio.run(_seed())

    def setUp(self):
        app.dependency_overrides[get_verified_user] = lambda: OWNER
        self.addCleanup(app.dependency_overrides.pop, get_verified_user, None)
        patcher = patch.object(knowledge_router, 'publish_event', lambda *a, **k: asyncio.sleep(0))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def listed(self) -> set[str]:
        response = self.client.get('/api/v1/knowledge/')
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        items = body['items'] if isinstance(body, dict) else body
        return {item['id'] for item in items}

    def recycle_bin(self) -> list[dict]:
        response = self.client.get('/api/v1/resources/recycle-bin')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_an_empty_shared_knowledge_base_is_deleted_without_confirmation(self):
        self.assertIn(EMPTY_SHARED, self.listed())

        response = self.client.delete(f'/api/v1/knowledge/{EMPTY_SHARED}/delete')

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(EMPTY_SHARED, self.listed())
        recycled = [item for item in self.recycle_bin() if item['original_id'] == EMPTY_SHARED]
        self.assertEqual([item['type'] for item in recycled], ['knowledge'])
        self.assertEqual(recycled[0]['state'], 'recycled')

    def test_a_shared_knowledge_base_with_documents_needs_confirmation(self):
        blocked = self.client.delete(f'/api/v1/knowledge/{FULL_SHARED}/delete')

        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertIn('shared_confirmation_required', blocked.json()['detail']['items'][0]['reasons'])
        self.assertIn(FULL_SHARED, self.listed())
        self.assertEqual(asyncio.run(_entries([FULL_SHARED])), [])

    def test_the_confirmation_recycles_a_shared_knowledge_base_with_its_documents(self):
        response = self.client.delete(f'/api/v1/knowledge/{FULL_SHARED}/delete?confirm_shared=true')

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(FULL_SHARED, self.listed())
        recycled = {item['original_id']: item for item in self.recycle_bin()}
        self.assertIn(FULL_SHARED, recycled)
        self.assertEqual(recycled[FULL_SHARED]['type'], 'knowledge')
        # Attachments are recycled with the base, not silently dropped.
        entries = asyncio.run(_entries([FULL_SHARED, f'{FULL_SHARED}-file-0', f'{FULL_SHARED}-file-1']))
        self.assertEqual(
            sorted((row.type, row.state) for row in entries),
            [('file', 'recycled'), ('file', 'recycled'), ('knowledge', 'recycled')],
            'the base and both attachments must be retained in the recycle bin',
        )

    def test_an_unshared_knowledge_base_with_documents_is_deleted_directly(self):
        response = self.client.delete(f'/api/v1/knowledge/{OPEN_FULL}/delete')

        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(OPEN_FULL, self.listed())

    def test_the_legacy_resources_route_accepts_the_confirmation(self):
        payload = {'ids': [FULL_SHARED_ROUTE], 'type': 'knowledge'}
        blocked = self.client.post('/api/v1/resources/delete', json=payload)
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertIn(FULL_SHARED_ROUTE, self.listed())

        confirmed = self.client.post('/api/v1/resources/delete', json={**payload, 'confirm_shared': True})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertNotIn(FULL_SHARED_ROUTE, self.listed())

    def test_an_unrelated_shared_base_stays_listed(self):
        self.assertIn(UNTOUCHED, self.listed())


if __name__ == '__main__':
    unittest.main()