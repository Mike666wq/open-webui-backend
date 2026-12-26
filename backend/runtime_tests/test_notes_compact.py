import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import FastAPI
from open_webui.internal.db import async_engine, get_async_db_context
from open_webui.models.access_grants import AccessGrant
from open_webui.models.notes import Note, PinnedNote, _compact_preview_columns, normalize_pages
from open_webui.models.users import User
from open_webui.routers import notes
from open_webui.utils.auth import get_verified_user
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql


class CompactNotesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reader, self.owner = str(uuid4()), str(uuid4())
        app = FastAPI()
        app.include_router(notes.router, prefix='/api/v1/notes')
        app.dependency_overrides[get_verified_user] = lambda: SimpleNamespace(id=self.reader, role='user')
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')
        self.addAsyncCleanup(self.client.aclose)
        self.enterContext(patch.object(notes.Config, 'get', return_value=True))
        self.permission = self.enterContext(patch.object(notes, 'has_permission', return_value=True))
        async with get_async_db_context() as db:
            for uid in (self.reader, self.owner):
                db.add(User(id=uid, email=f'{uid}@example.org', name=uid, last_active_at=1, created_at=1, updated_at=1))
            await db.commit()

    def note(self, timestamp, data, owner=None):
        return Note(
            id=str(uuid4()), user_id=owner or self.reader, title=str(timestamp), data=data,
            created_at=1, updated_at=timestamp,
        )

    async def listing(self, **params):
        response = await self.client.get('/api/v1/notes/', params=params)
        self.assertEqual(response.status_code, 200, response.text[:200])
        return response.json()

    async def test_summary_visibility_and_cost(self):
        text = '中文😀' * 500
        data = normalize_pages({'content': {'md': text, 'html': 'large' * 20000}})
        data['pages'].append({'id': 'child', 'title': 'Child', 'content': {'md': 'other'}})
        shared = self.note(3, normalize_pages(data), self.owner)
        own = self.note(2, {'content': {'md': 'legacy'}})
        async with get_async_db_context() as db:
            db.add_all([shared, own, self.note(4, {}, self.owner)])
            await db.flush()
            db.add(AccessGrant(
                id=str(uuid4()), resource_type='note', resource_id=shared.id, principal_type='user',
                principal_id=self.reader, permission='read', created_at=1,
            ))
            db.add(PinnedNote(id=str(uuid4()), user_id=self.reader, note_id=shared.id, created_at=1))
            db.add(PinnedNote(id=str(uuid4()), user_id=self.owner, note_id=own.id, created_at=1))
            await db.commit()

        statements = []

        def record(conn, cursor, statement, *args):
            statements.append(statement)

        event.listen(async_engine.sync_engine, 'before_cursor_execute', record)
        try:
            full = await self.listing()
            full_count = len(statements)
            statements.clear()
            with patch('open_webui.models.notes.normalize_pages', side_effect=AssertionError('loaded full note')):
                compact = await self.listing(compact=True)
            self.assertLess(len(statements), full_count)
            self.assertFalse(any('note.meta' in sql or 'profile_image_url' in sql for sql in statements))
        finally:
            event.remove(async_engine.sync_engine, 'before_cursor_execute', record)
        self.assertEqual(full, await self.listing(compact=False))
        self.assertIn('write_access', full[0])
        self.assertIn('user', full[0])
        self.assertEqual([row['id'] for row in compact], [shared.id, own.id])
        self.assertEqual([row['is_pinned'] for row in compact], [True, False])
        self.assertEqual(compact[0]['data'], {'content': {'md': text[:1000]}})
        self.assertEqual(compact[1]['data'], {'content': {'md': 'legacy'}})
        for item, original in zip(compact, full, strict=True):
            self.assertEqual(set(item), {'id', 'title', 'updated_at', 'is_pinned', 'data'})
            self.assertEqual(item, {**{k: original[k] for k in item}, 'data': {'content': original['data']['content']}})

    async def test_legacy_fallback_and_pagination(self):
        data = {'pages': [
            {'id': 'child', 'title': 'Child', 'content': {'md': 'other'}},
            {'id': 'main', 'title': 'Main', 'content': {'md': 'main'}},
        ]}
        async with get_async_db_context() as db:
            db.add_all([self.note(i, None) for i in range(58)])
            db.add(self.note(59, {'content': {'md': 'body'}, 'files': [{'id': 'file1', 'name': 'doc'}]}))
            db.add_all([self.note(60, data), self.note(61, {'content': {'md': {'x': 1}}})])
            await db.commit()
        first = await self.listing(compact=True, page=1)
        second = await self.listing(compact=True, page=2)
        self.assertEqual((len(first), len(second)), (60, 1))
        self.assertEqual(first + second, await self.listing(compact=True))
        self.assertEqual(first[1]['data']['content']['md'], 'main')
        self.assertEqual(second[0]['data']['content']['md'], '')
        self.assertIn('[doc]', first[2]['data']['content']['md'])
        self.assertEqual(
            [r['data']['content'] for r in first], [r['data']['content'] for r in await self.listing(page=1)]
        )

    async def test_feature_permission(self):
        self.permission.return_value = False
        response = await self.client.get('/api/v1/notes/?compact=true')
        self.assertEqual(response.status_code, 401)

    def test_postgres_projection(self):
        sql = str(select(*_compact_preview_columns('postgresql')).compile(dialect=postgresql.dialect()))
        self.assertIn('#>>', sql)
        self.assertIn('substr(', sql)
        self.assertNotIn('json_extract', sql.lower())
