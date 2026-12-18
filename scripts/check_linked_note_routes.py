"""Exercise workspace-loop link/snapshot/reverse-list routes over isolated ASGI.

Uses a disposable SQLite database and temporary data directory; no real user
data, network model calls, embedding services or vector databases are touched.
"""

import asyncio
import os
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from dev_backend import REPO_ROOT, configuration


async def check(root: Path):
    import httpx
    from open_webui.internal.db import async_engine, engine, get_async_db
    from open_webui.main import app
    from open_webui.models.access_grants import AccessGrants
    from open_webui.models.config import Config
    from open_webui.models.folders import FolderForm, Folders
    from open_webui.models.knowledge import KnowledgeForm, Knowledges
    from open_webui.models.notes import NoteForm, Notes
    from open_webui.models.resources import ResourceEntry
    from open_webui.utils.auth import get_verified_user
    from open_webui.utils.resource_visibility import install_resource_visibility
    from sqlalchemy import select
    import open_webui.routers.workspace_loop as workspace_loop

    install_resource_visibility()
    await Config.upsert(
        {
            'notes.enable': True,
            'rag.bypass_embedding_and_retrieval': True,
            'rag.embedding_engine': '',
            'user.permissions': {'features': {'notes': True}},
        }
    )

    owner = SimpleNamespace(id=str(uuid4()), role='user', name='Owner', email='owner@example.test')
    reader = SimpleNamespace(id=str(uuid4()), role='user', name='Reader', email='reader@example.test')
    other = SimpleNamespace(id=str(uuid4()), role='user', name='Other', email='other@example.test')

    uploads = root / 'data' / 'uploads'
    uploads.mkdir(exist_ok=True)

    original_process_file = workspace_loop.process_file
    original_vector_client = workspace_loop.ASYNC_VECTOR_DB_CLIENT

    async def fake_process_file(request, form_data, user=None, db=None):
        return None

    class FakeVectorClient:
        async def delete(self, **kwargs):
            return None

    workspace_loop.process_file = fake_process_file
    workspace_loop.ASYNC_VECTOR_DB_CLIENT = FakeVectorClient()

    kb = await Knowledges.insert_new_knowledge(
        owner.id, KnowledgeForm(name='Linked KB', description='Isolated fixture')
    )
    assert kb
    notes = []
    for index in range(3):
        note = await Notes.insert_new_note(
            owner.id,
            NoteForm(
                title=f'Linked note {index + 1}',
                data={'content': {'md': f'private body {index + 1}'}},
            ),
        )
        assert note
        notes.append(note)
    folder = await Folders.insert_new_folder(owner.id, FolderForm(name='Shared folder'))
    assert folder
    folder_note = await Notes.insert_new_note(
        owner.id,
        NoteForm(
            title='Folder note',
            data={'content': {'md': 'folder private body'}},
            folder_id=folder.id,
        ),
    )
    assert folder_note

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://fixture'
        ) as client:

            async def request(user, method, endpoint, body=None, expected=200):
                app.dependency_overrides[get_verified_user] = lambda u=user: u
                res = await client.request(method, endpoint, json=body)
                assert res.status_code == expected, (
                    user.name,
                    method,
                    endpoint,
                    res.status_code,
                    res.text[:300],
                )
                try:
                    return res.json()
                except Exception:
                    return res

            reverse_base = f'/api/v1/notes/knowledge/{kb.id}/linked-notes'

            # Existing link route works for the owner and is same-domain here.
            for note in [*notes, folder_note]:
                linked = await request(
                    owner,
                    'POST',
                    f'/api/v1/notes/{note.id}/knowledge/{kb.id}/link',
                )
                assert linked['ok'] and linked['mode'] == 'linked' and linked['state'] == 'linked', linked

            # Reverse list: paginated, newest first, no note body leakage.
            page_one = await request(owner, 'GET', f'{reverse_base}?limit=2&offset=0')
            assert page_one['total'] == 4 and len(page_one['items']) == 2, page_one
            assert page_one['has_more'] is True and page_one['mode'] == 'linked', page_one
            page_two = await request(owner, 'GET', f'{reverse_base}?limit=2&offset=2')
            assert len(page_two['items']) == 2 and page_two['has_more'] is False, page_two
            all_items = page_one['items'] + page_two['items']
            assert {item['note_id'] for item in all_items} == {
                notes[0].id,
                notes[1].id,
                notes[2].id,
                folder_note.id,
            }
            assert all(item['href'] == f'/notes/{item["note_id"]}' for item in all_items)
            assert 'private body' not in str(page_one) and 'folder private body' not in str(page_one)
            await request(owner, 'GET', f'{reverse_base}?limit=0', expected=422)

            # Existing per-note linked list/readiness routes still resolve.
            note_links = await request(owner, 'GET', f'/api/v1/notes/{notes[0].id}/knowledge/links')
            assert note_links['links'][0]['knowledge_id'] == kb.id, note_links
            readiness = await request(owner, 'GET', f'/api/v1/notes/{notes[0].id}/knowledge/readiness')
            assert any(
                item['knowledge_id'] == kb.id and item['state'] == 'linked'
                for item in readiness['links']
            ), readiness

            # Existing snapshot sync/readiness/delete routes are usable and keep
            # the independent snapshot separate from the explicit link.
            synced = await request(
                owner,
                'POST',
                f'/api/v1/notes/{notes[0].id}/knowledge/{kb.id}/sync',
                {'force': True},
            )
            assert synced['ok'] and synced['mode'] == 'snapshot' and synced['state'] == 'synced', synced
            readiness_after_sync = await request(
                owner, 'GET', f'/api/v1/notes/{notes[0].id}/knowledge/readiness'
            )
            snapshot = next(
                item for item in readiness_after_sync['snapshots'] if item['knowledge_id'] == kb.id
            )
            assert snapshot['mode'] == 'snapshot' and snapshot['state'] == 'synced', snapshot
            assert any(item['knowledge_id'] == kb.id for item in readiness_after_sync['links'])

            # Other users without base or note access are rejected everywhere.
            for method, endpoint, body, expected in (
                ('GET', reverse_base, None, 403),
                ('GET', f'/api/v1/notes/{notes[0].id}/knowledge/readiness', None, 403),
                ('GET', f'/api/v1/notes/{notes[0].id}/knowledge/links', None, 403),
                ('POST', f'/api/v1/notes/{notes[0].id}/knowledge/{kb.id}/link', None, 403),
                ('DELETE', f'/api/v1/notes/{notes[0].id}/knowledge/{kb.id}/link', None, 403),
                ('POST', f'/api/v1/notes/{notes[0].id}/knowledge/{kb.id}/sync', {'force': True}, 403),
                ('DELETE', f'/api/v1/notes/{notes[0].id}/knowledge/{kb.id}/snapshot', None, 403),
            ):
                await request(other, method, endpoint, body, expected=expected)

            # Sharing the base with reader does not expose the owner's private notes.
            await AccessGrants.set_access_grants(
                'knowledge',
                kb.id,
                [{'principal_type': 'user', 'principal_id': reader.id, 'permission': 'read'}],
            )
            hidden = await request(reader, 'GET', f'{reverse_base}?limit=100')
            assert hidden['total'] == 0 and hidden['items'] == [], hidden

            # A direct note read grant and a folder read grant both make only
            # those source notes visible to reader.
            await AccessGrants.set_access_grants(
                'note',
                notes[1].id,
                [{'principal_type': 'user', 'principal_id': reader.id, 'permission': 'read'}],
            )
            await AccessGrants.set_access_grants(
                'folder',
                folder.id,
                [{'principal_type': 'user', 'principal_id': reader.id, 'permission': 'read'}],
            )
            visible = await request(reader, 'GET', f'{reverse_base}?limit=100')
            assert {item['note_id'] for item in visible['items']} == {
                notes[1].id,
                folder_note.id,
            }, visible
            # Existing readiness now honors the same direct/folder read grants.
            await request(reader, 'GET', f'/api/v1/notes/{notes[1].id}/knowledge/readiness')
            await request(reader, 'GET', f'/api/v1/notes/{folder_note.id}/knowledge/readiness')
            # Reader still cannot mutate links/snapshots on a read-only note.
            await request(
                reader,
                'POST',
                f'/api/v1/notes/{notes[1].id}/knowledge/{kb.id}/link',
                expected=403,
            )
            await request(
                reader,
                'POST',
                f'/api/v1/notes/{notes[1].id}/knowledge/{kb.id}/sync',
                {'force': True},
                expected=403,
            )

            # Recycled notes disappear from both owner and reader lists.
            async with get_async_db() as db:
                db.add(
                    ResourceEntry(
                        id=str(uuid4()),
                        type='note',
                        resource_id=notes[1].id,
                        user_id=owner.id,
                        state='recycled',
                        title=notes[1].title,
                        size_bytes=0,
                        cutoff_at=0,
                        deleted_at=1,
                        expires_at=9999999999,
                        generation=1,
                        data={},
                    )
                )
                await db.commit()
            owner_recycled = await request(owner, 'GET', f'{reverse_base}?limit=100')
            assert notes[1].id not in {item['note_id'] for item in owner_recycled['items']}
            reader_recycled = await request(reader, 'GET', f'{reverse_base}?limit=100')
            assert notes[1].id not in {item['note_id'] for item in reader_recycled['items']}

            # Restoring the note makes it visible again (no lost link mapping).
            async with get_async_db() as db:
                entry = await db.scalar(
                    select(ResourceEntry).where(
                        ResourceEntry.type == 'note',
                        ResourceEntry.resource_id == notes[1].id,
                    )
                )
                assert entry is not None
                entry.state = 'active'
                await db.commit()
            restored = await request(reader, 'GET', f'{reverse_base}?limit=100')
            assert notes[1].id in {item['note_id'] for item in restored['items']}

            # A recycled knowledge base cannot be queried through the reverse API.
            async with get_async_db() as db:
                kb_entry = ResourceEntry(
                    id=str(uuid4()),
                    type='knowledge',
                    resource_id=kb.id,
                    user_id=owner.id,
                    state='recycled',
                    title=kb.name,
                    size_bytes=0,
                    cutoff_at=0,
                    deleted_at=1,
                    expires_at=9999999999,
                    generation=1,
                    data={},
                )
                db.add(kb_entry)
                await db.commit()
            await request(owner, 'GET', reverse_base, expected=404)
            async with get_async_db() as db:
                kb_entry = await db.scalar(
                    select(ResourceEntry).where(
                        ResourceEntry.type == 'knowledge',
                        ResourceEntry.resource_id == kb.id,
                    )
                )
                assert kb_entry is not None
                kb_entry.state = 'active'
                await db.commit()

            # Cross-domain link is rejected and snapshot copy needs confirmation.
            cross_note = await Notes.insert_new_note(
                owner.id,
                NoteForm(title='Cross note', data={'content': {'md': 'cross private'}}),
            )
            await request(
                owner,
                'POST',
                f'/api/v1/notes/{cross_note.id}/knowledge/{kb.id}/link',
                expected=409,
            )
            await request(
                owner,
                'POST',
                f'/api/v1/notes/{cross_note.id}/knowledge/{kb.id}/sync',
                {'force': True},
                expected=409,
            )
            cross_sync = await request(
                owner,
                'POST',
                f'/api/v1/notes/{cross_note.id}/knowledge/{kb.id}/sync',
                {'force': True, 'confirm_copy': True},
            )
            assert cross_sync['ok'] and cross_sync['confirmed_copy'] is True, cross_sync

            # Owner unlink removes the link only; the snapshot remains intact.
            unlinked = await request(
                owner, 'DELETE', f'/api/v1/notes/{notes[0].id}/knowledge/{kb.id}/link'
            )
            assert unlinked['removed_link'] is True, unlinked
            owner_after_unlink = await request(owner, 'GET', f'{reverse_base}?limit=100')
            assert notes[0].id not in {item['note_id'] for item in owner_after_unlink['items']}
            readiness_still_snapshot = await request(
                owner, 'GET', f'/api/v1/notes/{notes[0].id}/knowledge/readiness'
            )
            assert any(
                item['knowledge_id'] == kb.id and item['mode'] == 'snapshot'
                for item in readiness_still_snapshot['snapshots']
            )
            removed_snapshot = await request(
                owner,
                'DELETE',
                f'/api/v1/notes/{notes[0].id}/knowledge/{kb.id}/snapshot?remove_file=false',
            )
            assert removed_snapshot['file_id'] == synced['file_id'], removed_snapshot

            print(
                'PASS reverse linked notes pagination/permissions/folder/recycle + '
                'existing link/snapshot routes'
            )
    finally:
        app.dependency_overrides.clear()
        workspace_loop.process_file = original_process_file
        workspace_loop.ASYNC_VECTOR_DB_CLIENT = original_vector_client
        await async_engine.dispose()
        engine.dispose()


def main():
    with TemporaryDirectory(dir=REPO_ROOT, prefix='.workspace-loop-check-') as tmp:
        root = Path(tmp)
        env = configuration(REPO_ROOT, 8082, dict(os.environ))
        for subdir in ('data', 'static'):
            (root / subdir).mkdir()
        env.update(
            DATA_DIR=str(root / 'data'),
            STATIC_DIR=str(root / 'static'),
            DATABASE_URL=f'sqlite:///{root / "data" / "webui.db"}',
            WEBUI_SECRET_KEY=secrets.token_urlsafe(48),
            WEBUI_SECRET_KEY_FILE=str(root / 'secret'),
            FRONTEND_BUILD_DIR=str(root / 'absent'),
            OPEN_WEBUI_MINIMAL='true',
        )
        os.environ.clear()
        os.environ.update(env)
        sys.path.insert(0, str(REPO_ROOT / 'backend'))
        asyncio.run(check(root))


if __name__ == '__main__':
    main()
