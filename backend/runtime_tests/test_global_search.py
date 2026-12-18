"""Global workspace search coverage for knowledge bases and knowledge documents."""

import time
import unittest
import uuid
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from open_webui.internal.db import async_engine, get_async_db_context
from open_webui.models.access_grants import AccessGrant, AccessGrants
from open_webui.models.chats import Chat
from open_webui.models.files import File
from open_webui.models.folders import Folder
from open_webui.models.knowledge import Knowledge, KnowledgeFile
from open_webui.models.notes import Note, NoteForm, Notes
from open_webui.models.resources import ResourceEntry
from open_webui.routers import knowledge_documents, search
from open_webui.utils.auth import get_verified_user
from open_webui.utils.knowledge_import_lifecycle import META_KEY, file_id_for
from sqlalchemy import delete, event


class GlobalSearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = SimpleNamespace(id=f'search-owner-{uuid.uuid4()}', role='user', name='Owner')
        self.reader = SimpleNamespace(id=f'search-reader-{uuid.uuid4()}', role='user', name='Reader')
        self.other = SimpleNamespace(id=f'search-other-{uuid.uuid4()}', role='user', name='Other')
        self.current_user = self.owner
        self.knowledge_ids = []
        self.file_ids = []
        self.link_ids = []
        self.note_ids = []
        self.chat_ids = []
        self.folder_ids = []
        self.resource_entry_ids = []
        self.grant_ids = []
        self.user_ids = [self.owner.id, self.reader.id, self.other.id]

        self.app = FastAPI()
        self.app.include_router(search.router, prefix='/api/v1/search')
        self.app.include_router(knowledge_documents.router, prefix='/api/v1/knowledge')
        self.app.dependency_overrides[get_verified_user] = lambda: self.current_user
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test')
        self.addAsyncCleanup(self._cleanup)
        self.addAsyncCleanup(self.client.aclose)

        base = int(time.time())
        self.base = base
        self.kb1 = await self.add_knowledge(
            'Physics Handbook 量子力学',
            'Mechanics and resonance 波动研究 notes',
            self.owner,
            updated_at=base + 10,
        )
        self.kb2 = await self.add_knowledge(
            'Shared Duplicate Base',
            'A second readable base for the same physical file',
            self.owner,
            updated_at=base + 20,
        )
        self.private_kb = await self.add_knowledge(
            'Secret Private Base',
            'private-secret-description',
            self.other,
            updated_at=base + 5,
        )
        self.file1 = await self.add_file(
            'lab-guide.md',
            'The resonance frequency 谐振 is measured in the circuit lab. Context around resonance.',
            self.owner,
            updated_at=base + 11,
        )
        await self.link(self.kb1, self.file1, self.owner, updated_at=base + 11)
        self.duplicate_file = await self.add_file(
            'duplicate-guide.md',
            'shared duplicate token dedup-context',
            self.owner,
            updated_at=base + 12,
        )
        await self.link(self.kb1, self.duplicate_file, self.owner, updated_at=base + 12)
        await self.link(self.kb2, self.duplicate_file, self.owner, updated_at=base + 12)
        self.report_file = await self.add_file(
            'yearly-report.pdf',
            'Quarterly budget 预算 token with enough surrounding context for preview.',
            self.owner,
            updated_at=base + 9,
        )
        await self.link(self.kb1, self.report_file, self.owner, updated_at=base + 9)
        self.private_file = await self.add_file(
            'private-secret.md',
            'private-secret-token must never leak',
            self.other,
            updated_at=base + 2,
        )
        await self.link(self.private_kb, self.private_file, self.other, updated_at=base + 2)

        note = await Notes.insert_new_note(
            self.owner.id,
            NoteForm(
                title='Lecture recording transcript',
                data={'content': {'md': 'Recording transcript contains transcripttoken 录音转写上下文.'}},
            ),
        )
        self.note_ids.append(note.id)
        self.chat_id = str(uuid.uuid4())
        self.chat_ids.append(self.chat_id)
        async with get_async_db_context() as db:
            db.add(
                Chat(
                    id=self.chat_id,
                    user_id=self.owner.id,
                    title='Existing chat about quantum notes',
                    chat={},
                    created_at=base,
                    updated_at=base + 1,
                    archived=False,
                    pinned=False,
                    meta={},
                )
            )
            await db.commit()
        self.folder_id = str(uuid.uuid4())
        self.folder_ids.append(self.folder_id)
        async with get_async_db_context() as db:
            db.add(
                Folder(
                    id=self.folder_id,
                    user_id=self.owner.id,
                    name='Search Folder',
                    items={},
                    meta={},
                    data={},
                    created_at=base,
                    updated_at=base,
                )
            )
            await db.commit()

    async def _cleanup(self):
        from open_webui.utils.resource_visibility import including_recycled

        app = getattr(self, 'app', None)
        if app is not None:
            app.dependency_overrides.clear()
        with including_recycled():
            async with get_async_db_context() as db:
                if self.resource_entry_ids:
                    await db.execute(delete(ResourceEntry).where(ResourceEntry.id.in_(self.resource_entry_ids)))
                if self.link_ids:
                    await db.execute(delete(KnowledgeFile).where(KnowledgeFile.id.in_(self.link_ids)))
                if self.file_ids:
                    await db.execute(delete(File).where(File.id.in_(self.file_ids)))
                if self.knowledge_ids:
                    await db.execute(delete(Knowledge).where(Knowledge.id.in_(self.knowledge_ids)))
                if self.note_ids:
                    await db.execute(delete(Note).where(Note.id.in_(self.note_ids)))
                if self.chat_ids:
                    await db.execute(delete(Chat).where(Chat.id.in_(self.chat_ids)))
                if self.folder_ids:
                    await db.execute(delete(Folder).where(Folder.id.in_(self.folder_ids)))
                if self.grant_ids:
                    await db.execute(delete(AccessGrant).where(AccessGrant.id.in_(self.grant_ids)))
                await db.commit()

    async def add_knowledge(self, name, description, user, updated_at=None):
        kb_id = str(uuid.uuid4())
        now = updated_at or int(time.time())
        async with get_async_db_context() as db:
            db.add(
                Knowledge(
                    id=kb_id,
                    user_id=user.id,
                    name=name,
                    description=description,
                    meta={},
                    created_at=now,
                    updated_at=now,
                )
            )
            await db.commit()
        self.knowledge_ids.append(kb_id)
        return kb_id

    async def add_file(self, filename, content, user, updated_at=None, meta=None, data=None):
        file_id = str(uuid.uuid4())
        now = updated_at or int(time.time())
        async with get_async_db_context() as db:
            db.add(
                File(
                    id=file_id,
                    user_id=user.id,
                    hash=None,
                    filename=filename,
                    path=f'/nonexistent/{file_id}',
                    data=data if data is not None else {'status': 'completed', 'content': content},
                    meta=meta if meta is not None else {'name': filename, 'content_type': 'text/markdown'},
                    created_at=now,
                    updated_at=now,
                )
            )
            await db.commit()
        self.file_ids.append(file_id)
        return file_id

    async def link(self, knowledge_id, file_id, user, updated_at=None):
        link_id = str(uuid.uuid4())
        now = updated_at or int(time.time())
        async with get_async_db_context() as db:
            db.add(
                KnowledgeFile(
                    id=link_id,
                    knowledge_id=knowledge_id,
                    file_id=file_id,
                    directory_id=None,
                    user_id=user.id,
                    created_at=now,
                    updated_at=now,
                )
            )
            await db.commit()
        self.link_ids.append(link_id)
        return link_id

    async def mark_blocked(self, kind, resource_id, user, state='recycled'):
        entry_id = str(uuid.uuid4())
        now = int(time.time())
        async with get_async_db_context() as db:
            db.add(
                ResourceEntry(
                    id=entry_id,
                    type=kind,
                    resource_id=resource_id,
                    user_id=user.id,
                    state=state,
                    title='blocked',
                    size_bytes=0,
                    cutoff_at=0,
                    deleted_at=now,
                    expires_at=now + 86400,
                    generation=1,
                    data={},
                )
            )
            await db.commit()
        self.resource_entry_ids.append(entry_id)
        return entry_id

    async def clear_blocked(self, entry_id):
        async with get_async_db_context() as db:
            await db.execute(delete(ResourceEntry).where(ResourceEntry.id == entry_id))
            await db.commit()
        if entry_id in self.resource_entry_ids:
            self.resource_entry_ids.remove(entry_id)

    async def grant(self, knowledge_id, user, permission='read'):
        async with get_async_db_context() as db:
            grant = await AccessGrants.grant_access('knowledge', knowledge_id, 'user', user.id, permission, db=db)
            await db.commit()
        if grant and grant.id not in self.grant_ids:
            self.grant_ids.append(grant.id)
        return grant

    async def revoke_grants(self, knowledge_id):
        async with get_async_db_context() as db:
            await db.execute(
                delete(AccessGrant).where(
                    AccessGrant.resource_type == 'knowledge',
                    AccessGrant.resource_id == knowledge_id,
                )
            )
            await db.commit()

    async def search(self, user=None, **params):
        self.current_user = user or self.owner
        response = await self.client.get('/api/v1/search', params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def preview(self, knowledge_id, file_id, user=None):
        self.current_user = user or self.owner
        return await self.client.get(f'/api/v1/knowledge/{knowledge_id}/documents/{file_id}')

    async def test_knowledge_base_file_name_content_and_existing_types(self):
        result = await self.search(q='Physics')
        items = [item for item in result['items'] if item['kind'] == 'knowledge']
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item['id'], 'knowledge:' + self.kb1)
        self.assertEqual(item['title'], 'Physics Handbook 量子力学')
        self.assertEqual(item['context'], 'Personal knowledge')
        self.assertEqual(item['url'], '/workspace/knowledge/' + self.kb1)
        self.assertEqual(item['knowledge_id'], self.kb1)
        self.assertNotIn('file_id', item)
        self.assertFalse(item['shared'])
        self.assertIn('Physics', item['title'])

        result = await self.search(q='lab-guide')
        items = [item for item in result['items'] if item['kind'] == 'knowledge_file']
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item['id'], 'knowledge_file:' + self.file1)
        self.assertEqual(item['title'], 'lab-guide.md')
        self.assertEqual(item['context'], 'Physics Handbook 量子力学')
        self.assertEqual(item['url'], f'/workspace/knowledge/{self.kb1}?file={self.file1}')
        self.assertEqual(item['knowledge_id'], self.kb1)
        self.assertEqual(item['file_id'], self.file1)
        self.assertTrue(item['preview'].startswith('The resonance frequency'))

        result = await self.search(q='resonance')
        items = [item for item in result['items'] if item['kind'] == 'knowledge_file']
        self.assertEqual([item['id'] for item in items], ['knowledge_file:' + self.file1])
        self.assertIn('resonance', items[0]['snippet'].lower())
        self.assertIn('resonance', items[0]['preview'].lower())
        self.assertIn('谐振', items[0]['preview'])

        result = await self.search(q='budget')
        items = [item for item in result['items'] if item['kind'] == 'knowledge_file']
        self.assertEqual([item['id'] for item in items], ['knowledge_file:' + self.report_file])
        self.assertEqual(items[0]['title'], 'yearly-report.pdf')
        self.assertIn('budget', items[0]['snippet'].lower())
        self.assertIn('预算', items[0]['preview'])

        # Existing note/recording-transcript and chat search paths remain intact.
        result = await self.search(q='transcripttoken', kind='note')
        self.assertEqual([item['id'] for item in result['items']], ['note:' + self.note_ids[0]])
        result = await self.search(q='existing chat', kind='chat')
        self.assertEqual([item['id'] for item in result['items']], ['chat:' + self.chat_id])

        # Kind filters and scope keep the new kinds out when not applicable.
        result = await self.search(q='Physics', kind='knowledge_file')
        self.assertEqual([item['kind'] for item in result['items']], [])
        result = await self.search(q='Physics', kind='knowledge')
        self.assertEqual([item['kind'] for item in result['items']], ['knowledge'])
        result = await self.search(q='Physics', scope='folder:' + self.folder_id)
        self.assertEqual(result['items'], [])
        quick = await self.search(q='', kind='knowledge_file')
        self.assertIn('knowledge_file:' + self.file1, [item['id'] for item in quick['items']])

    async def test_duplicate_shared_file_dedupes_to_preferred_knowledge_base(self):
        result = await self.search(q='duplicate')
        items = [item for item in result['items'] if item['kind'] == 'knowledge_file']
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item['id'], 'knowledge_file:' + self.duplicate_file)
        self.assertEqual(item['file_id'], self.duplicate_file)
        # Both bases are owned by the caller; the most recently updated base wins.
        self.assertEqual(item['knowledge_id'], self.kb2)
        self.assertEqual(item['context'], 'Shared Duplicate Base')
        self.assertEqual(item['url'], f'/workspace/knowledge/{self.kb2}?file={self.duplicate_file}')
        self.assertFalse(item['shared'])

    async def test_permissions_revocation_recycle_and_preview(self):
        # Private knowledge and files are invisible to another user.
        for query in ('Physics', 'resonance', 'secret', 'budget'):
            result = await self.search(user=self.reader, q=query)
            self.assertNotIn('knowledge:' + self.kb1, [item['id'] for item in result['items']])
            self.assertNotIn('knowledge_file:' + self.file1, [item['id'] for item in result['items']])
            self.assertNotIn('knowledge_file:' + self.private_file, [item['id'] for item in result['items']])
            self.assertNotIn('knowledge:' + self.private_kb, [item['id'] for item in result['items']])

        # Grant read access: reader sees the shared base and can read its document preview.
        await self.grant(self.kb1, self.reader)
        result = await self.search(user=self.reader, q='resonance')
        items = [item for item in result['items'] if item['kind'] == 'knowledge_file']
        self.assertEqual([item['id'] for item in items], ['knowledge_file:' + self.file1])
        self.assertTrue(items[0]['shared'])
        self.assertEqual(items[0]['context'], 'Physics Handbook 量子力学')

        result = await self.search(user=self.reader, q='Physics')
        items = [item for item in result['items'] if item['kind'] == 'knowledge']
        self.assertEqual([item['id'] for item in items], ['knowledge:' + self.kb1])
        self.assertTrue(items[0]['shared'])
        self.assertEqual(items[0]['context'], 'Shared knowledge')
        shared_only = await self.search(user=self.reader, q='Physics', sharing='shared')
        self.assertIn('knowledge:' + self.kb1, [item['id'] for item in shared_only['items']])
        mine_only = await self.search(user=self.reader, q='Physics', sharing='mine')
        self.assertEqual(mine_only['items'], [])

        preview = await self.preview(self.kb1, self.file1, user=self.reader)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertIn('resonance', preview.json()['content'])
        self.assertEqual(preview.headers.get('cache-control'), 'private, no-store')

        # Revocation takes effect immediately for both search and preview.
        await self.revoke_grants(self.kb1)
        result = await self.search(user=self.reader, q='resonance')
        self.assertEqual(result['items'], [])
        result = await self.search(user=self.reader, q='Physics')
        self.assertEqual(result['items'], [])
        preview = await self.preview(self.kb1, self.file1, user=self.reader)
        self.assertIn(preview.status_code, (401, 403, 404))
        self.assertNotIn('resonance', preview.text)

        # Recycled knowledge base, file and link disappear from search and preview.
        kb_entry = await self.mark_blocked('knowledge', self.kb1, self.owner)
        result = await self.search(q='Physics')
        self.assertNotIn('knowledge:' + self.kb1, [item['id'] for item in result['items']])
        result = await self.search(q='resonance')
        self.assertEqual(result['items'], [])
        preview = await self.preview(self.kb1, self.file1)
        self.assertEqual(preview.status_code, 404)
        await self.clear_blocked(kb_entry)

        file_entry = await self.mark_blocked('file', self.file1, self.owner)
        result = await self.search(q='resonance')
        self.assertNotIn('knowledge_file:' + self.file1, [item['id'] for item in result['items']])
        preview = await self.preview(self.kb1, self.file1)
        self.assertEqual(preview.status_code, 404)
        await self.clear_blocked(file_entry)

        link_entry = await self.mark_blocked('knowledge_file', self.link_ids[0], self.owner)
        result = await self.search(q='resonance')
        self.assertNotIn('knowledge_file:' + self.file1, [item['id'] for item in result['items']])
        preview = await self.preview(self.kb1, self.file1)
        self.assertEqual(preview.status_code, 404)
        await self.clear_blocked(link_entry)

        # Restored content is searchable again.
        result = await self.search(q='resonance')
        self.assertEqual(
            [item['id'] for item in result['items'] if item['kind'] == 'knowledge_file'],
            ['knowledge_file:' + self.file1],
        )

    async def test_v2_managed_import_visibility_fails_closed(self):
        operation_id = str(uuid.uuid4())
        file_id = file_id_for(self.owner.id, self.kb1, operation_id)
        managed = {
            'version': 1,
            'owner_id': self.owner.id,
            'knowledge_id': self.kb1,
            'operation_id': operation_id,
            'state': 'completed',
            'target': {'primary_path': f'/nonexistent/{file_id}', 'storage_name': f'{file_id}.md'},
        }
        self.file_ids.append(file_id)
        now = self.base + 30
        async with get_async_db_context() as db:
            db.add(
                File(
                    id=file_id,
                    user_id=self.owner.id,
                    filename='managed-doc.md',
                    path=managed['target']['primary_path'],
                    data={'status': 'completed', 'content': 'managedtoken body'},
                    meta={META_KEY: managed, 'name': 'managed-doc.md'},
                    created_at=now,
                    updated_at=now,
                )
            )
            await db.commit()
        await self.link(self.kb1, file_id, self.owner, updated_at=now)

        result = await self.search(q='managedtoken')
        self.assertIn('knowledge_file:' + file_id, [item['id'] for item in result['items']])

        async with get_async_db_context() as db:
            row = await db.get(File, file_id)
            row.meta = {META_KEY: {**managed, 'state': 'reserved'}, 'name': 'managed-doc.md'}
            await db.commit()
        result = await self.search(q='managedtoken')
        self.assertNotIn('knowledge_file:' + file_id, [item['id'] for item in result['items']])

        # Invalid client-supplied marker also fails closed.
        async with get_async_db_context() as db:
            row = await db.get(File, file_id)
            row.meta = {META_KEY: {**managed, 'operation_id': str(uuid.uuid4())}, 'name': 'managed-doc.md'}
            await db.commit()
        result = await self.search(q='managedtoken')
        self.assertNotIn('knowledge_file:' + file_id, [item['id'] for item in result['items']])

    async def test_empty_query_quick_search_skips_content_scans_and_keeps_legacy_shape(self):
        statements = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(async_engine.sync_engine, 'before_cursor_execute', capture)
        try:
            result = await self.search(q='')
        finally:
            event.remove(async_engine.sync_engine, 'before_cursor_execute', capture)

        self.assertTrue(result['items'])
        sql = '\n'.join(statements).lower()
        self.assertNotIn('substr(file.data', sql)
        self.assertNotIn('json_each(recording.data', sql)
        self.assertNotIn('file.filename like', sql)
        self.assertLessEqual(len(statements), 30)

        # Existing frontend requests still receive the unchanged envelope and item fields.
        legacy = await self.search(q='existing chat', kind='chat')
        self.assertEqual([item['kind'] for item in legacy['items']], ['chat'])
        self.assertTrue({'items', 'has_more', 'scopes', 'kinds'} <= set(legacy))
        self.assertTrue(
            {'id', 'kind', 'title', 'context', 'snippet', 'preview', 'url', 'updated_at', 'shared', 'pinned'}
            <= set(legacy['items'][0])
        )

    async def test_pagination_is_stable_and_counts_unique_files(self):
        base = self.base + 100
        for index in range(25):
            file_id = await self.add_file(
                f'pagetoken-{index:02d}.md',
                'pagination body',
                self.owner,
                updated_at=base + index,
            )
            await self.link(self.kb1, file_id, self.owner, updated_at=base + index)
        # Same physical file linked to a second readable base must not duplicate pages.
        dup = await self.add_file('pagetoken-dup.md', 'pagination body', self.owner, updated_at=base + 99)
        await self.link(self.kb1, dup, self.owner, updated_at=base + 99)
        await self.link(self.kb2, dup, self.owner, updated_at=base + 99)

        page1 = await self.search(q='pagetoken', kind='knowledge_file', page=1)
        page2 = await self.search(q='pagetoken', kind='knowledge_file', page=2)
        ids1 = [item['id'] for item in page1['items']]
        ids2 = [item['id'] for item in page2['items']]
        self.assertEqual(len(ids1), 24)
        self.assertTrue(page1['has_more'])
        self.assertEqual(len(ids2), 2)
        self.assertFalse(page2['has_more'])
        self.assertFalse(set(ids1) & set(ids2))
        self.assertEqual(len(set(ids1 + ids2)), 26)
        self.assertEqual(ids1[0], 'knowledge_file:' + dup)
        # Stable order across repeated calls.
        again = await self.search(q='pagetoken', kind='knowledge_file', page=1)
        self.assertEqual([item['id'] for item in again['items']], ids1)


if __name__ == '__main__':
    unittest.main()
