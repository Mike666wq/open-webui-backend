"""Global search integration for private completed recordings and transcript notes."""

import time
import unittest
import uuid
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from open_webui.internal.db import get_async_db_context
from open_webui.models.access_grants import AccessGrant, AccessGrants
from open_webui.models.notes import Note, normalize_pages
from open_webui.models.recordings import Recording
from open_webui.models.resources import ResourceEntry
from open_webui.routers import recordings as recordings_router
from open_webui.routers import search as search_router
from open_webui.utils.auth import get_verified_user
from sqlalchemy import delete


class RecordingSearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = SimpleNamespace(id=f'rec-search-owner-{uuid.uuid4()}', role='user', name='Owner')
        self.reader = SimpleNamespace(id=f'rec-search-reader-{uuid.uuid4()}', role='user', name='Reader')
        self.other = SimpleNamespace(id=f'rec-search-other-{uuid.uuid4()}', role='user', name='Other')
        self.current_user = self.owner
        self.recording_ids = []
        self.note_ids = []
        self.entry_ids = []
        self.grant_ids = []
        self.base = int(time.time())

        self.app = FastAPI()
        self.app.include_router(search_router.router, prefix='/api/v1/search')
        self.app.include_router(recordings_router.router, prefix='/api/v1/recordings')
        self.app.dependency_overrides[get_verified_user] = lambda: self.current_user
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://test')
        self.addAsyncCleanup(self._cleanup)
        self.addAsyncCleanup(self.client.aclose)

    async def _cleanup(self):
        from open_webui.utils.resource_visibility import including_recycled

        app = getattr(self, 'app', None)
        if app is not None:
            app.dependency_overrides.clear()
        with including_recycled():
            async with get_async_db_context() as db:
                if self.entry_ids:
                    await db.execute(delete(ResourceEntry).where(ResourceEntry.id.in_(self.entry_ids)))
                if self.recording_ids:
                    await db.execute(delete(Recording).where(Recording.id.in_(self.recording_ids)))
                if self.note_ids:
                    await db.execute(delete(Note).where(Note.id.in_(self.note_ids)))
                if self.grant_ids:
                    await db.execute(delete(AccessGrant).where(AccessGrant.id.in_(self.grant_ids)))
                await db.commit()

    async def add_recording(
        self,
        title,
        transcript,
        user=None,
        *,
        state='completed',
        updated_at=None,
        with_note=True,
        note_title=None,
        note_content=None,
    ):
        owner = user or self.owner
        recording_id = str(uuid.uuid4())
        note_id = str(uuid.uuid4())
        now = updated_at or self.base
        async with get_async_db_context() as db:
            db.add(
                Recording(
                    id=recording_id,
                    user_id=owner.id,
                    request_key=str(uuid.uuid4()),
                    title=title,
                    state=state,
                    created_at=now,
                    updated_at=now,
                    duration=10,
                    size_bytes=100,
                    source_present=1,
                    lease_until=0,
                    summary_until=0,
                    note_id=note_id,
                    data={
                        'chunks': [{'text': transcript, 'segments': []}] if transcript else [],
                        'speaker_names': {},
                        'summary_note_ids': [],
                    },
                )
            )
            if with_note:
                note_text = transcript if note_content is None else note_content
                title_text = note_title or title
                db.add(
                    Note(
                        id=note_id,
                        user_id=owner.id,
                        title=title_text,
                        data=normalize_pages({'content': {'md': note_text}}, title_text),
                        meta={'recording_id': recording_id, 'recording_kind': 'transcript'},
                        created_at=now * 1_000_000_000 + 1000,
                        updated_at=now * 1_000_000_000 + 1000,
                    )
                )
            await db.commit()
        self.recording_ids.append(recording_id)
        if with_note:
            self.note_ids.append(note_id)
        return recording_id, note_id if with_note else None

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
        self.entry_ids.append(entry_id)
        return entry_id

    async def clear_blocked(self, entry_id):
        async with get_async_db_context() as db:
            await db.execute(delete(ResourceEntry).where(ResourceEntry.id == entry_id))
            await db.commit()
        if entry_id in self.entry_ids:
            self.entry_ids.remove(entry_id)

    async def grant_note(self, note_id, user, permission='read'):
        async with get_async_db_context() as db:
            grant = await AccessGrants.grant_access('note', note_id, 'user', user.id, permission, db=db)
            await db.commit()
        if grant and grant.id not in self.grant_ids:
            self.grant_ids.append(grant.id)
        return grant

    async def search(self, user=None, **params):
        self.current_user = user or self.owner
        response = await self.client.get('/api/v1/search', params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_completed_recording_is_searchable_and_replaces_transcript_note(self):
        recording_id, note_id = await self.add_recording(
            'Physics Lecture Recording',
            'The raw transcript mentions resonance and circuit analysis.',
            updated_at=self.base + 10,
        )
        independent_note = Note(
            id=str(uuid.uuid4()),
            user_id=self.owner.id,
            title='Unrelated resonance note',
            data=normalize_pages(
                {'content': {'md': 'A normal note mentions resonance too.'}}, 'Unrelated resonance note'
            ),
            meta={},
            created_at=(self.base + 11) * 1_000_000_000,
            updated_at=(self.base + 11) * 1_000_000_000,
        )
        async with get_async_db_context() as db:
            db.add(independent_note)
            await db.commit()
        self.note_ids.append(independent_note.id)

        result = await self.search(q='Physics Lecture')
        items = result['items']
        self.assertEqual([item['id'] for item in items if item['kind'] == 'recording'], ['recording:' + recording_id])
        self.assertNotIn('note:' + note_id, [item['id'] for item in items])
        item = next(item for item in items if item['kind'] == 'recording')
        self.assertEqual(item['title'], 'Physics Lecture Recording')
        self.assertEqual(item['context'], 'Personal recording')
        self.assertEqual(item['url'], '/notes/recordings?id=' + recording_id)
        self.assertEqual(item['recording_id'], recording_id)
        self.assertFalse(item['shared'])
        self.assertIn('resonance', item['preview'])

        result = await self.search(q='resonance')
        ids = [item['id'] for item in result['items']]
        self.assertIn('recording:' + recording_id, ids)
        self.assertIn('note:' + independent_note.id, ids)
        self.assertNotIn('note:' + note_id, ids)
        self.assertEqual(len(ids), len(set(ids)))
        recording_item = next(item for item in result['items'] if item['kind'] == 'recording')
        self.assertIn('resonance', recording_item['snippet'].lower())
        self.assertIn('resonance', recording_item['preview'].lower())

        # Explicit note search keeps the transcript note available.
        result = await self.search(q='resonance', kind='note')
        ids = [item['id'] for item in result['items']]
        self.assertIn('note:' + note_id, ids)
        self.assertNotIn('recording:' + recording_id, ids)
        result = await self.search(q='resonance', kind='recording')
        self.assertEqual([item['id'] for item in result['items']], ['recording:' + recording_id])

        # Recording detail endpoint is the preview source and remains owner-only.
        self.current_user = self.owner
        detail = await self.client.get(f'/api/v1/recordings/{recording_id}')
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertIn('resonance', detail.json()['text'])
        self.current_user = self.other
        denied = await self.client.get(f'/api/v1/recordings/{recording_id}')
        self.assertEqual(denied.status_code, 404)

    async def test_edited_or_renamed_transcript_note_does_not_hide_notes_or_recordings(self):
        recording_id, note_id = await self.add_recording(
            'Original Title Token',
            'originalraw transcript token',
            updated_at=self.base + 20,
        )
        async with get_async_db_context() as db:
            note = await db.get(Note, note_id)
            note.title = 'Edited Notes Title'
            note.data = normalize_pages({'content': {'md': 'editedonlytoken custom summary.'}}, note.title)
            note.updated_at = (self.base + 21) * 1_000_000_000
            await db.commit()

        result = await self.search(q='Original Title')
        self.assertEqual(
            [item['id'] for item in result['items'] if item['kind'] == 'recording'], ['recording:' + recording_id]
        )
        self.assertNotIn('note:' + note_id, [item['id'] for item in result['items']])

        result = await self.search(q='originalraw')
        self.assertEqual([item['id'] for item in result['items']], ['recording:' + recording_id])

        result = await self.search(q='editedonlytoken')
        self.assertEqual([item['id'] for item in result['items']], ['note:' + note_id])

    async def test_note_recycle_and_recording_delete_fallback(self):
        recording_id, note_id = await self.add_recording(
            'Recycled Note Recording',
            'recyclenote transcript token',
            updated_at=self.base + 30,
        )
        entry = await self.mark_blocked('note', note_id, self.owner)
        result = await self.search(q='recyclenote')
        self.assertEqual([item['id'] for item in result['items']], ['recording:' + recording_id])
        result = await self.search(q='recyclenote', kind='note')
        self.assertEqual(result['items'], [])
        await self.clear_blocked(entry)

        # If the recording itself is blocked, the visible transcript note remains searchable.
        entry = await self.mark_blocked('recording', recording_id, self.owner)
        result = await self.search(q='recyclenote')
        self.assertEqual([item['id'] for item in result['items']], ['note:' + note_id])
        await self.clear_blocked(entry)

        # A failed/deleted recording is not returned; an independent transcript without a note is.
        failed_id, _ = await self.add_recording(
            'Failed recording token', 'failedtoken body', state='failed', with_note=False
        )
        standalone_id, _ = await self.add_recording(
            'Standalone Transcript Recording',
            'standalonetoken raw body',
            with_note=False,
        )
        result = await self.search(q='failedtoken')
        self.assertEqual(result['items'], [])
        result = await self.search(q='standalonetoken')
        self.assertEqual([item['id'] for item in result['items']], ['recording:' + standalone_id])
        self.assertNotIn('recording:' + failed_id, [item['id'] for item in result['items']])

        async with get_async_db_context() as db:
            await db.execute(delete(Recording).where(Recording.id == recording_id))
            await db.commit()
            self.recording_ids.remove(recording_id)
        result = await self.search(q='recyclenote')
        self.assertEqual([item['id'] for item in result['items']], ['note:' + note_id])

    async def test_recording_permissions_and_shared_note_do_not_leak_recording(self):
        recording_id, note_id = await self.add_recording(
            'Private Recording Title',
            'private recording token',
            updated_at=self.base + 40,
        )
        self.assertEqual((await self.search(user=self.other, q='Private Recording'))['items'], [])
        self.assertEqual((await self.search(user=self.other, q='private recording token'))['items'], [])

        await self.grant_note(note_id, self.reader)
        shared = await self.search(user=self.reader, q='private recording token')
        self.assertEqual([item['id'] for item in shared['items']], ['note:' + note_id])
        self.assertEqual(shared['items'][0]['kind'], 'note')
        self.assertNotIn('recording:' + recording_id, [item['id'] for item in shared['items']])

        owner_result = await self.search(q='private recording token')
        self.assertEqual([item['id'] for item in owner_result['items']], ['recording:' + recording_id])

        self.current_user = self.reader
        denied = await self.client.get(f'/api/v1/recordings/{recording_id}')
        self.assertEqual(denied.status_code, 404)

        async with get_async_db_context() as db:
            await db.execute(
                delete(AccessGrant).where(
                    AccessGrant.resource_type == 'note',
                    AccessGrant.resource_id == note_id,
                )
            )
            await db.commit()
        self.assertEqual((await self.search(user=self.reader, q='private recording token'))['items'], [])

    async def test_recording_pagination_and_deduplication(self):
        base = self.base + 100
        note_ids = []
        for index in range(25):
            recording_id, note_id = await self.add_recording(
                f'RecPage title {index:02d}',
                'recpage transcript body',
                updated_at=base + index,
            )
            note_ids.append(note_id)
        extra_id, _ = await self.add_recording(
            'RecPage no note', 'recpage body without note', with_note=False, updated_at=base + 99
        )
        failed_id, _ = await self.add_recording(
            'RecPage failed', 'recpage failed body', state='failed', with_note=False
        )

        page1 = await self.search(q='recpage', kind='recording', page=1)
        page2 = await self.search(q='recpage', kind='recording', page=2)
        ids1 = [item['id'] for item in page1['items']]
        ids2 = [item['id'] for item in page2['items']]
        self.assertEqual(len(ids1), 24)
        self.assertTrue(page1['has_more'])
        self.assertEqual(len(ids2), 2)
        self.assertFalse(page2['has_more'])
        self.assertFalse(set(ids1) & set(ids2))
        self.assertEqual(len(set(ids1 + ids2)), 26)
        self.assertEqual(ids1[0], 'recording:' + extra_id)
        self.assertNotIn('recording:' + failed_id, ids1 + ids2)

        all_page1 = await self.search(q='recpage', kind='all', page=1)
        all_page2 = await self.search(q='recpage', kind='all', page=2)
        all_ids1 = [item['id'] for item in all_page1['items']]
        all_ids2 = [item['id'] for item in all_page2['items']]
        self.assertTrue(all(item.startswith('recording:') for item in all_ids1 + all_ids2))
        self.assertEqual(len(set(all_ids1 + all_ids2)), 26)
        self.assertFalse(set(all_ids1 + all_ids2) & {'note:' + note_id for note_id in note_ids})
        self.assertEqual(
            [item['id'] for item in (await self.search(q='recpage', kind='recording', page=1))['items']], ids1
        )


if __name__ == '__main__':
    unittest.main()
