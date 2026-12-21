"""Lifecycle tests for the versioned knowledge document library.

Covers the shared editor/MCP document contract, original-byte authority,
attachment resolution (site URLs, data:// ids, same-library relative paths,
external links, ambiguity), authorization boundaries, recycle protection,
idempotent updates, history/restore and the guards that stop the legacy
update/index chains from overwriting versioned documents.
"""

import asyncio
import base64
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
_RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-knowledge-documents-')
_UPLOAD_DIR = Path(_RUNTIME_DIR) / 'uploads'
_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'knowledge-documents-test'
os.environ['DATA_DIR'] = _RUNTIME_DIR
os.environ['DATABASE_URL'] = f"sqlite:///{Path(_RUNTIME_DIR) / 'webui.db'}"
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

import httpx  # noqa: E402
from open_webui.internal.db import get_async_db  # noqa: E402
from open_webui.main import app  # noqa: E402
from open_webui.models.access_grants import AccessGrant  # noqa: E402
from open_webui.models.files import File, FileForm, Files  # noqa: E402
from open_webui.models.index_jobs import Generation, Item, Job, Lease  # noqa: E402
from open_webui.models.knowledge import (  # noqa: E402
    Knowledge,
    KnowledgeDirectory,
    KnowledgeFile,
    KnowledgeForm,
    Knowledges,
)
from open_webui.models.knowledge_documents import (  # noqa: E402
    KnowledgeDocument,
    KnowledgeDocumentAttachment,
    KnowledgeDocumentIndex,
    KnowledgeDocumentUpdate,
    KnowledgeDocumentVersion,
)
from open_webui.models.resources import ResourceEntry, ResourceTask  # noqa: E402
from open_webui.models.users import User  # noqa: E402
from open_webui.routers import files as files_router  # noqa: E402
from open_webui.routers import retrieval as retrieval_router  # noqa: E402
from open_webui.utils import document_library as documents  # noqa: E402
from open_webui.utils import index_jobs as jobs  # noqa: E402
from open_webui.utils import resource_service  # noqa: E402
from open_webui.utils.auth import get_verified_user  # noqa: E402
from open_webui.utils.resource_visibility import including_recycled, install_resource_visibility  # noqa: E402
from sqlalchemy import delete, select, update  # noqa: E402
from starlette.requests import Request  # noqa: E402

PNG_BYTES = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nGQAAAAASUVORK5CYII='
)


class KnowledgeDocumentTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        install_resource_visibility()

    async def asyncSetUp(self):
        self.owner = SimpleNamespace(
            id=f'doc-owner-{uuid.uuid4()}', role='user', email='owner@example.invalid', name='Owner'
        )
        self.reader = SimpleNamespace(
            id=f'doc-reader-{uuid.uuid4()}', role='user', email='reader@example.invalid', name='Reader'
        )
        self.writer = SimpleNamespace(
            id=f'doc-writer-{uuid.uuid4()}', role='user', email='writer@example.invalid', name='Writer'
        )
        self.other = SimpleNamespace(
            id=f'doc-other-{uuid.uuid4()}', role='user', email='other@example.invalid', name='Other'
        )
        self.current_user = self.owner
        self.user_ids = [user.id for user in (self.owner, self.reader, self.writer, self.other)]
        self.knowledge_ids: list[str] = []
        self.file_ids: list[str] = []
        self.grant_ids: list[str] = []
        async with get_async_db() as db:
            now = int(time.time())
            for user in (self.owner, self.reader, self.writer, self.other):
                db.add(
                    User(
                        id=user.id,
                        email=user.email,
                        role=user.role,
                        name=user.name,
                        last_active_at=now,
                        created_at=now,
                        updated_at=now,
                    )
                )
            await db.commit()
        app.dependency_overrides[get_verified_user] = lambda: self.current_user
        self.addAsyncCleanup(self._cleanup)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')
        self.addAsyncCleanup(self.client.aclose)

    async def asyncTearDown(self):
        app.dependency_overrides.pop(get_verified_user, None)

    async def _cleanup(self):
        all_ids = self.knowledge_ids + self.file_ids
        with including_recycled():
            async with get_async_db() as db:
                await db.execute(delete(Item).where(Item.file_id.in_(self.file_ids)))
                await db.execute(delete(Job).where(Job.user_id.in_(self.user_ids)))
                await db.execute(delete(Generation).where(Generation.file_id.in_(self.file_ids)))
                for cls in (
                    KnowledgeDocumentUpdate,
                    KnowledgeDocumentIndex,
                    KnowledgeDocumentAttachment,
                    KnowledgeDocumentVersion,
                    KnowledgeDocument,
                ):
                    await db.execute(delete(cls).where(cls.file_id.in_(self.file_ids)))
                await db.execute(delete(KnowledgeFile).where(KnowledgeFile.knowledge_id.in_(self.knowledge_ids)))
                await db.execute(
                    delete(KnowledgeDirectory).where(KnowledgeDirectory.knowledge_id.in_(self.knowledge_ids))
                )
                await db.execute(delete(Knowledge).where(Knowledge.id.in_(self.knowledge_ids)))
                await db.execute(delete(File).where(File.id.in_(self.file_ids)))
                if all_ids:
                    await db.execute(delete(ResourceEntry).where(ResourceEntry.resource_id.in_(all_ids)))
                await db.execute(delete(ResourceTask).where(ResourceTask.user_id.in_(self.user_ids)))
                if self.grant_ids:
                    await db.execute(delete(AccessGrant).where(AccessGrant.id.in_(self.grant_ids)))
                await db.execute(delete(User).where(User.id.in_(self.user_ids)))
                await db.commit()

    async def request(self, method: str, path: str, body=None, user=None, expected=200):
        self.current_user = user or self.owner
        response = await self.client.request(method, path, json=body)
        self.assertEqual(
            response.status_code,
            expected,
            f'{method} {path} -> {response.status_code}: {response.text[:1000]}',
        )
        if response.headers.get('content-type', '').startswith('application/json') and response.content:
            return response.json()
        return response

    async def create_kb(self, owner=None, name='Document KB'):
        owner = owner or self.owner
        kb = await Knowledges.insert_new_knowledge(
            owner.id, KnowledgeForm(name=name, description='synthetic')
        )
        self.assertIsNotNone(kb)
        self.knowledge_ids.append(kb.id)
        return kb

    async def add_file(
        self,
        *,
        name,
        raw: bytes,
        indexed: str | None = None,
        mime='text/markdown',
        owner=None,
        kb_id=None,
        directory_id=None,
        link=True,
        write_original=True,
    ):
        owner = owner or self.owner
        file_id = str(uuid.uuid4())
        path = _UPLOAD_DIR / f'{file_id}_{name}'
        if write_original:
            path.write_bytes(raw)
        if indexed is None:
            indexed = raw.decode('utf-8') if mime.startswith('text/') else ''
        file = await Files.insert_new_file(
            owner.id,
            FileForm(
                id=file_id,
                filename=name,
                path=str(path),
                data={'content': indexed, 'status': 'completed'},
                meta={'name': name, 'content_type': mime, 'size': len(raw)},
            ),
        )
        self.assertIsNotNone(file)
        self.file_ids.append(file_id)
        if kb_id and link:
            linked = await Knowledges.add_file_to_knowledge_by_id(
                kb_id, file_id, owner.id, directory_id=directory_id
            )
            self.assertIsNotNone(linked)
        return file_id

    async def grant(self, kb_id: str, user_id: str, permission: str = 'read'):
        grant_id = str(uuid.uuid4())
        async with get_async_db() as db:
            db.add(
                AccessGrant(
                    id=grant_id,
                    resource_type='knowledge',
                    resource_id=kb_id,
                    principal_type='user',
                    principal_id=user_id,
                    permission=permission,
                    created_at=int(time.time()),
                )
            )
            await db.commit()
        self.grant_ids.append(grant_id)
        return grant_id

    def attachment_by_ref(self, payload: dict, ref: str) -> dict:
        matches = [item for item in payload['attachments'] if item['ref'] == ref]
        self.assertTrue(matches, f'attachment {ref!r} not found in {payload["attachments"]!r}')
        return matches[0]

    # ------------------------------------------------------------------
    # Contract, original authority, attachments, history and restore

    async def test_health_ignores_extracted_pdf_references_but_still_checks_originals(self):
        kb = await self.create_kb()
        base = f'/api/v1/knowledge/{kb.id}/documents'
        extracted = 'Equation [x](y) and ![chart](chart.png)'
        pdf = await self.add_file(
            name='paper.pdf', raw=b'%PDF-1.7', indexed=extracted, mime='application/pdf', kb_id=kb.id
        )
        missing = await self.add_file(
            name='missing.pdf', raw=b'', indexed=extracted, mime='application/pdf',
            kb_id=kb.id, write_original=False,
        )
        markdown = await self.add_file(
            name='paper.MD', raw=b'![chart](chart.png)', mime='text/plain', kb_id=kb.id
        )
        self.assertEqual((await self.request('GET', f'{base}/{pdf}'))['attachments'], [])
        report = await self.request('GET', f'{base}/health')
        self.assertEqual(report['total'], 2)
        self.assertEqual(
            {row['file_id']: [i['code'] for i in row['issues']] for row in report['items']},
            {missing: ['original_missing'], markdown: ['attachment_missing']},
        )

    async def test_document_contract_original_authority_attachments_history_restore(self):
        kb = await self.create_kb()
        docs_dir = await Knowledges.create_directory(kb.id, 'docs', self.owner.id)
        images_dir = await Knowledges.create_directory(kb.id, 'images', self.owner.id)
        self.assertIsNotNone(docs_dir)
        self.assertIsNotNone(images_dir)

        img_site = await self.add_file(name='site.png', raw=PNG_BYTES, mime='image/png', kb_id=kb.id)
        img_rel = await self.add_file(
            name='pic.png', raw=PNG_BYTES, mime='image/png', kb_id=kb.id, directory_id=images_dir.id
        )
        img_code = await self.add_file(name='code.png', raw=PNG_BYTES, mime='image/png', kb_id=kb.id)
        dup_one = await self.add_file(
            name='dup.png', raw=PNG_BYTES, mime='image/png', kb_id=kb.id, directory_id=docs_dir.id
        )
        dup_two = await self.add_file(
            name='dup.png', raw=PNG_BYTES, mime='image/png', kb_id=kb.id, directory_id=docs_dir.id
        )

        md = (
            '# 指南\n\n'
            f'![站内图片](/api/v1/files/{img_site}/content)\n\n'
            '![相对图片](../images/pic.png)\n\n'
            f'![数据图片](data://{img_rel})\n\n'
            '![外链](https://example.com/remote.png)\n\n'
            '![缺失](missing.png)\n\n'
            '![歧义](./dup.png)\n\n'
            '```md\n'
            f'![代码块](/api/v1/files/{img_code}/content)\n'
            '```\n'
        )
        doc_id = await self.add_file(
            name='guide.md',
            raw=md.encode('utf-8'),
            indexed='STALE INDEXED TEXT DIFFERENT FROM ORIGINAL',
            kb_id=kb.id,
            directory_id=docs_dir.id,
        )
        base = f'/api/v1/knowledge/{kb.id}/documents'
        route = f'{base}/{doc_id}'

        first = await self.request('GET', route)
        self.assertEqual(set(first), {'file_id', 'filename', 'content', 'version', 'attachments', 'index_state'})
        self.assertEqual(first['file_id'], doc_id)
        self.assertEqual(first['filename'], 'guide.md')
        self.assertEqual(first['content'], md, 'the original bytes must win over stale indexed text')
        self.assertIsInstance(first['version'], str)
        self.assertTrue(first['version'])

        self.assertEqual(self.attachment_by_ref(first, f'/api/v1/files/{img_site}/content')['status'], 'ready')
        site = self.attachment_by_ref(first, f'/api/v1/files/{img_site}/content')
        self.assertEqual((site['file_id'], site['alt']), (img_site, '站内图片'))
        rel = self.attachment_by_ref(first, '../images/pic.png')
        self.assertEqual((rel['file_id'], rel['status']), (img_rel, 'ready'))
        data_ref = self.attachment_by_ref(first, f'data://{img_rel}')
        self.assertEqual((data_ref['file_id'], data_ref['status']), (img_rel, 'ready'))
        ext = self.attachment_by_ref(first, 'https://example.com/remote.png')
        self.assertEqual((ext['file_id'], ext['status']), (None, 'external'))
        missing = self.attachment_by_ref(first, 'missing.png')
        self.assertEqual((missing['file_id'], missing['status']), (None, 'missing'))
        ambiguous = self.attachment_by_ref(first, './dup.png')
        self.assertEqual((ambiguous['file_id'], ambiguous['status']), (None, 'ambiguous'))
        self.assertNotIn(f'/api/v1/files/{img_code}/content', [item['ref'] for item in first['attachments']])
        # Deduplicated/ambiguous candidates are real rows linked in the same directory.
        self.assertTrue(dup_one and dup_two)

        versions_before = await self.request('GET', route + '/versions')
        self.assertIn(first['version'], [item['version'] for item in versions_before['items']])
        legacy_current = await self.request('GET', route + '/versions/' + first['version'])
        self.assertEqual(legacy_current['content'], md)

        # Health reports the document's missing/ambiguous refs and a missing original.
        lost_id = await self.add_file(
            name='lost.md', raw=b'# Lost original', kb_id=kb.id, write_original=False
        )
        report = await self.request('GET', f'{base}/health?limit=50&offset=0')
        self.assertGreaterEqual(report['total'], 1)
        by_id = {item['file_id']: item for item in report['items']}
        self.assertIn(doc_id, by_id)
        codes = {(issue['code'], issue['ref']) for issue in by_id[doc_id]['issues']}
        self.assertIn(('attachment_missing', 'missing.png'), codes)
        self.assertIn(('attachment_ambiguous', './dup.png'), codes)
        self.assertNotIn(('attachment_unavailable', 'https://example.com/remote.png'), codes)
        self.assertIn(lost_id, by_id)
        self.assertIn('original_missing', {issue['code'] for issue in by_id[lost_id]['issues']})
        page = await self.request('GET', f'{base}/health?limit=1&offset=0')
        self.assertLessEqual(len(page['items']), 1)
        self.assertEqual(page['total'], report['total'])

        # PUT: versioned edit, idempotency, conflict, original sync and old-route guard.
        new_content = md + '\n新版\n'
        update = {'content': new_content, 'expected_version': first['version'], 'request_id': str(uuid.uuid4())}
        edited = await self.request('PUT', route, update)
        self.assertNotEqual(edited['version'], first['version'])
        self.assertEqual(edited['content'], new_content)
        self.assertEqual(edited['attachments'][0]['file_id'], img_site)
        self.assertEqual((await self.request('PUT', route, update))['version'], edited['version'])
        await self.request(
            'PUT', route, {**update, 'content': 'tampered same request id'}, expected=409
        )
        await self.request(
            'PUT',
            route,
            {'content': 'stale edit', 'expected_version': first['version'], 'request_id': str(uuid.uuid4())},
            expected=409,
        )
        downloaded = await self.client.get(f'/api/v1/files/{doc_id}/content')
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.content, new_content.encode('utf-8'))

        history = await self.request('GET', route + '/versions')
        history_versions = [item['version'] for item in history['items']]
        self.assertIn(first['version'], history_versions)
        self.assertIn(edited['version'], history_versions)
        old = await self.request('GET', route + '/versions/' + first['version'])
        self.assertEqual(old['content'], md)
        self.assertEqual(old['version'], first['version'])

        # Legacy content-update route must refuse a managed document.
        await self.request(
            'POST', f'/api/v1/files/{doc_id}/data/content/update', {'content': 'legacy overwrite'}, expected=409
        )
        self.assertEqual((await self.request('GET', route))['content'], new_content)

        restored = await self.request(
            'PUT',
            route,
            {
                'content': old['content'],
                'expected_version': edited['version'],
                'request_id': str(uuid.uuid4()),
            },
        )
        self.assertEqual(restored['content'], md)
        self.assertEqual(restored['attachments'][0]['file_id'], img_site)
        self.assertEqual((await self.client.get(f'/api/v1/files/{doc_id}/content')).content, md.encode('utf-8'))

        # Legacy (non-managed) uploads still keep original bytes in sync on the old route.
        legacy_id = await self.add_file(
            name='legacy.md', raw=b'Legacy original', kb_id=kb.id, indexed='legacy indexed'
        )
        with patch.object(files_router, 'process_file', new=AsyncMock(return_value={'status': True})):
            await self.request(
                'POST',
                f'/api/v1/files/{legacy_id}/data/content/update',
                {'content': 'Legacy edited'},
            )
        self.assertEqual((await self.client.get(f'/api/v1/files/{legacy_id}/content')).content, b'Legacy edited')
        legacy_doc = await self.request('GET', f'{base}/{legacy_id}')
        self.assertEqual(legacy_doc['content'], 'Legacy edited')

    # ------------------------------------------------------------------
    # Shared permissions + no authorization expansion from attachments

    async def test_shared_access_attachment_authorization_and_health_scope(self):
        kb = await self.create_kb()
        hidden_kb = await self.create_kb(name='Private KB')
        await self.grant(kb.id, self.reader.id, 'read')
        await self.grant(kb.id, self.writer.id, 'write')

        shared_img = await self.add_file(name='shared.png', raw=PNG_BYTES, mime='image/png', kb_id=kb.id)
        private_file = await self.add_file(
            name='private.png', raw=PNG_BYTES, mime='image/png', kb_id=None, link=False
        )
        doc_id = await self.add_file(
            name='shared.md',
            raw=f'![shared](/api/v1/files/{shared_img}/content)\n'.encode(),
            kb_id=kb.id,
        )
        hidden_doc = await self.add_file(
            name='hidden.md', raw=b'![missing](missing.png)', kb_id=hidden_kb.id
        )
        base = f'/api/v1/knowledge/{kb.id}/documents'
        route = f'{base}/{doc_id}'

        self.assertEqual((await self.request('GET', route, user=self.reader))['attachments'][0]['status'], 'ready')
        await self.request('PUT', route, {
            'content': 'reader cannot write', 'expected_version': 'x', 'request_id': str(uuid.uuid4())
        }, user=self.reader, expected=403)
        await self.request('GET', route, user=self.other, expected=403)
        await self.request('GET', f'/api/v1/knowledge/{hidden_kb.id}/documents/health', user=self.reader, expected=403)
        self.assertEqual(
            set(await self.request('GET', route, user=self.reader, expected=200)),
            {'file_id', 'filename', 'content', 'version', 'attachments', 'index_state'},
        )

        # A shared writer can edit; a reference to a private file owned by the
        # owner must not expose that file or pin it with reference protection.
        current = await self.request('GET', route)
        refs_private = f'![private](/api/v1/files/{private_file}/content)\n'
        edited = await self.request('PUT', route, {
            'content': current['content'] + refs_private,
            'expected_version': current['version'],
            'request_id': str(uuid.uuid4()),
        }, user=self.writer)
        private_att = self.attachment_by_ref(edited, f'/api/v1/files/{private_file}/content')
        self.assertEqual((private_att['file_id'], private_att['status']), (None, 'unavailable'))
        await self.request('GET', f'/api/v1/files/{private_file}/content', user=self.writer, expected=404)
        await self.request('GET', f'/api/v1/files/{private_file}/content', user=self.reader, expected=404)
        async with get_async_db() as db:
            rows = (await db.scalars(
                select(KnowledgeDocumentAttachment).where(
                    KnowledgeDocumentAttachment.file_id == doc_id,
                    KnowledgeDocumentAttachment.knowledge_id == kb.id,
                    KnowledgeDocumentAttachment.ref == f'/api/v1/files/{private_file}/content',
                )
            )).all()
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0].target_file_id, 'unauthorized refs must not pin another user file')
            refs = await resource_service.references(db, private_file)
            self.assertNotIn(('knowledge_document', doc_id), refs)

        # The owner can still see their own private attachment when reading the doc.
        owner_view = await self.request('GET', route, user=self.owner)
        owner_private = self.attachment_by_ref(owner_view, f'/api/v1/files/{private_file}/content')
        self.assertEqual((owner_private['file_id'], owner_private['status']), (private_file, 'ready'))

        # Health is scoped to accessible knowledge bases only.
        hidden_report = await self.request('GET', f'/api/v1/knowledge/{hidden_kb.id}/documents/health', user=self.owner)
        self.assertTrue(any(item['file_id'] == hidden_doc for item in hidden_report['items']))
        shared_report = await self.request('GET', f'{base}/health?limit=50&offset=0', user=self.reader)
        self.assertTrue(all(item['file_id'] != hidden_doc for item in shared_report['items']))

    # ------------------------------------------------------------------
    # Recycle bin and reference protection

    async def test_attachment_reference_protection_and_recycle_restore(self):
        kb = await self.create_kb()
        image_id = await self.add_file(
            name='pin.png', raw=PNG_BYTES, mime='image/png', kb_id=None, link=False
        )
        md = f'![pin](/api/v1/files/{image_id}/content)\n'
        doc_id = await self.add_file(name='ref.md', raw=md.encode('utf-8'), kb_id=kb.id)
        base = f'/api/v1/knowledge/{kb.id}/documents'
        route = f'{base}/{doc_id}'

        first = await self.request('GET', route)
        self.assertEqual(self.attachment_by_ref(first, f'/api/v1/files/{image_id}/content')['status'], 'ready')
        # Persist the explicit relation.
        await self.request('PUT', route, {
            'content': md + '\n', 'expected_version': first['version'], 'request_id': str(uuid.uuid4())
        })

        async with get_async_db() as db:
            refs = await resource_service.references(db, image_id)
            self.assertIn(('knowledge_document', doc_id), refs)
            blocking = await resource_service.blocking_references(db, image_id)
            self.assertIn(('knowledge_document', doc_id), blocking)

        preview = await self.request('POST', '/api/v1/resources/preflight', {
            'action': 'recycle', 'items': [{'type': 'file', 'id': image_id}],
        })
        self.assertEqual(preview['allowed'], 0)
        self.assertIn('referenced', preview['items'][0]['reasons'])
        await self.request('DELETE', f'/api/v1/files/{image_id}', expected=409)

        # Removing the explicit reference releases the target file.
        current = await self.request('GET', route)
        released = await self.request('PUT', route, {
            'content': 'No more attachment.\n',
            'expected_version': current['version'],
            'request_id': str(uuid.uuid4()),
        })
        self.assertEqual(released['attachments'], [])
        async with get_async_db() as db:
            refs = await resource_service.references(db, image_id)
            self.assertNotIn(('knowledge_document', doc_id), refs)
        preview = await self.request('POST', '/api/v1/resources/preflight', {
            'action': 'recycle', 'items': [{'type': 'file', 'id': image_id}],
        })
        self.assertEqual(preview['allowed'], 1)
        await self.request('DELETE', f'/api/v1/files/{image_id}')

        # It is now in the recycle bin and can be restored; the relation can be
        # recreated when the doc references it again.
        bin_items = await self.request('GET', '/api/v1/resources/recycle-bin')
        entry = next(item for item in bin_items if item['original_id'] == image_id)
        self.assertEqual(entry['state'], 'recycled')
        await self.request('POST', '/api/v1/resources/restore', {'ids': [entry['id']], 'type': 'file'})
        current = await self.request('GET', route)
        restored = await self.request('PUT', route, {
            'content': md,
            'expected_version': current['version'],
            'request_id': str(uuid.uuid4()),
        })
        att = self.attachment_by_ref(restored, f'/api/v1/files/{image_id}/content')
        self.assertEqual((att['file_id'], att['status']), (image_id, 'ready'))

    # ------------------------------------------------------------------
    # Recoverable/fenced indexing and legacy chain write-back guards

    async def test_index_state_recovery_and_legacy_index_cannot_write_back(self):
        kb = await self.create_kb()
        doc_id = await self.add_file(name='indexed.md', raw=b'# Indexed original\n', kb_id=kb.id)
        base = f'/api/v1/knowledge/{kb.id}/documents'
        route = f'{base}/{doc_id}'

        first = await self.request('GET', route)
        self.assertEqual(first['index_state'], 'completed')
        updated = await self.request('PUT', route, {
            'content': '# Indexed v2\n',
            'expected_version': first['version'],
            'request_id': str(uuid.uuid4()),
        })
        self.assertEqual(updated['index_state'], 'pending')
        v2 = updated['version']

        # A later reindex records completion for the current version.
        self.assertTrue(await documents.record_document_index_state(doc_id, kb.id, v2, 'completed'))
        self.assertEqual((await self.request('GET', route))['index_state'], 'completed')
        # An old version's completion/failure is fenced and cannot overwrite v2 state.
        self.assertFalse(await documents.record_document_index_state(doc_id, kb.id, first['version'], 'failed', 'old'))
        self.assertEqual((await self.request('GET', route))['index_state'], 'completed')

        # New edit resets the index to pending; legacy direct content update is rejected.
        edited = await self.request('PUT', route, {
            'content': '# Indexed v3\n',
            'expected_version': v2,
            'request_id': str(uuid.uuid4()),
        })
        self.assertEqual(edited['index_state'], 'pending')
        v3 = edited['version']
        async with get_async_db() as db:
            doc = await db.get(KnowledgeDocument, doc_id)
            self.assertEqual(doc.current_version, v3)
        await self.request(
            'POST',
            '/api/v1/retrieval/process/file',
            {'file_id': doc_id, 'content': 'legacy injected text'},
            expected=409,
        )
        self.assertEqual((await self.request('GET', route))['content'], '# Indexed v3\n')

        # Simulate a stale background indexing job for v3 with a legacy projection
        # already corrupted: the reindex derives from the authoritative version,
        # updates index state, and never writes content/hash back to the File row.
        async with get_async_db() as db:
            file_row = await db.get(File, doc_id)
            file_row.data = {**(file_row.data or {}), 'content': 'STALE PROJECTION'}
            file_row.hash = 'STALE HASH'
            await db.commit()

        fake_request = Request(
            {
                'type': 'http',
                'method': 'POST',
                'path': '/',
                'headers': [],
                'query_string': b'',
                'app': app,
                'client': ('127.0.0.1', 1234),
            }
        )
        with patch.object(retrieval_router, 'save_docs_to_vector_db', new=AsyncMock(return_value=True)), patch.object(
            retrieval_router, 'publish_event', new=AsyncMock()
        ):
            async with get_async_db() as db:
                result = await retrieval_router.index_file(
                    fake_request,
                    retrieval_router.ProcessFileForm(file_id=doc_id, collection_name=kb.id),
                    self.owner,
                    db,
                )
        self.assertEqual(result['content'], '# Indexed v3\n')
        async with get_async_db() as db:
            file_row = await db.get(File, doc_id)
            self.assertEqual((file_row.data or {}).get('content'), 'STALE PROJECTION')
            self.assertEqual(file_row.hash, 'STALE HASH')
            index_row = await db.scalar(
                select(KnowledgeDocumentIndex).where(
                    KnowledgeDocumentIndex.file_id == doc_id,
                    KnowledgeDocumentIndex.knowledge_id == kb.id,
                )
            )
            self.assertIsNotNone(index_row)
            self.assertEqual((index_row.version, index_row.state), (v3, 'completed'))
        self.assertEqual((await self.request('GET', route))['content'], '# Indexed v3\n')

    async def job_fixture(self):
        kb = await self.create_kb()
        fid = await self.add_file(name='job.md', raw=b'first', kb_id=kb.id)
        return kb.id, fid, f'/api/v1/knowledge/{kb.id}'

    async def test_job_selection_and_account_scope(self):
        kid, fid, base = await self.job_fixture()
        path = base + '/reindex-jobs'
        for body in (
            {},
            {'file_ids': []},
            {'file_ids': [' ']},
            {'all_files': False},
            {'all_files': 1},
            {'file_ids': [fid], 'all_files': True},
            {'file_ids': [fid], 'all_files': False},
            {'all_files': True, 'x': 1},
        ):
            await self.request('POST', path, body, expected=422)
        other = await self.create_kb()
        foreign = await self.add_file(name='other.md', raw=b'other', kb_id=other.id)
        await self.request('POST', path, {'file_ids': [fid, foreign]}, expected=404)
        await self.request('GET', base + f'/files/{foreign}/index-status', expected=404)
        await self.grant(kid, self.reader.id)
        await self.request('POST', path, {'all_files': True}, user=self.reader, expected=403)
        a, b = await asyncio.gather(
            self.request('POST', path, {'file_ids': [fid, fid]}, expected=202),
            self.request('POST', path, {'all_files': True}, expected=202),
        )
        self.assertEqual(a, b)
        self.assertEqual(a, dict(job_id=a['job_id'], knowledge_id=kid, status='queued', total=1, completed=0, failed=0))
        await self.grant(kid, self.writer.id, 'write')
        await self.request('GET', path + '/' + a['job_id'], user=self.writer, expected=404)
        await self.request('GET', f'/api/v1/knowledge/{other.id}/reindex-jobs/{a["job_id"]}', expected=404)

    async def test_job_recovery_and_revoke(self):
        kid, fid, base = await self.job_fixture()
        grant = await self.grant(kid, self.writer.id, 'write')
        path = base + '/reindex-jobs'
        response = await self.request('POST', path, {'file_ids': [fid]}, user=self.writer, expected=202)
        job, item, token = await jobs.claim()
        self.assertIsNone(await jobs.claim())
        async with get_async_db() as db:
            await db.execute(update(Lease).values(until=0))
            await db.commit()
        resumed = await jobs.claim()
        self.assertEqual(resumed[1].attempts, 2)
        self.assertFalse(await jobs.finish(job, item, token, {}))
        async with get_async_db() as db:
            await db.execute(delete(AccessGrant).where(AccessGrant.id == grant))
            await db.commit()
        self.assertFalse(await jobs.finish(*resumed, {kid: ['old']}))
        await self.request('GET', path + '/' + response['job_id'], user=self.writer, expected=403)
        async with get_async_db() as db:
            self.assertIsNone(await db.get(Generation, (kid, fid)))
            self.assertEqual((await db.get(Job, job.job_id)).failed, 1)

    async def test_active_job_precedes_previous_file_result(self):
        kid, fid, base = await self.job_fixture()
        route = base + f'/files/{fid}/index-status'
        for previous, error, result in [('completed', ValueError('invalid'), 'failed'), ('failed', None, 'completed')]:
            await self.request('POST', base + '/reindex-jobs', {'file_ids': [fid]}, expected=202)
            expected = dict(knowledge_id=kid, file_id=fid, status='queued', index_state=previous)
            self.assertEqual(await self.request('GET', route), expected)
            work = await jobs.claim()
            self.assertEqual(await self.request('GET', route), {**expected, 'status': 'running'})
            await jobs.finish(*work, {}, error)
            self.assertEqual(await self.request('GET', route), {**expected, 'status': result, 'index_state': result})

    async def test_untracked_file_has_no_task_status(self):
        kid, fid, base = await self.job_fixture()
        for state in ('unknown', 'pending'):
            async with get_async_db() as db:
                file = await db.get(File, fid)
                file.data = {'status': state}
                await db.commit()
            self.assertEqual(
                await self.request('GET', base + f'/files/{fid}/index-status'),
                dict(knowledge_id=kid, file_id=fid, status=None, index_state=state),
            )

    async def test_job_state_projection_and_stale_save(self):
        kid, fid, base = await self.job_fixture()
        route = base + '/documents/' + fid

        async def edit(text):
            detail = await self.request('GET', route)
            return await self.request(
                'PUT', route, dict(content=text, expected_version=detail['version'], request_id=str(uuid.uuid4()))
            )

        saved = await edit('second')
        claimed = await jobs.claim()
        self.assertEqual(claimed[1].version, saved['version'])
        saved = await edit('third')
        self.assertFalse(await jobs.finish(*claimed, {kid: ['old']}))

        async def check(state):
            status = await self.request('GET', base + '/files/' + fid + '/index-status')
            self.assertEqual(
                status,
                dict(
                    file_id=fid,
                    knowledge_id=kid,
                    status='queued',  # The third version still has an outstanding item.
                    index_state=state,
                ),
            )
            self.assertEqual((await self.request('GET', base + '/files'))['items'][0]['index_state'], state)
            self.assertEqual((await self.request('GET', route))['index_state'], state)
            self.assertEqual((await self.request('GET', base))['files'][0]['index_state'], state)

        await check('pending')
        for state, legacy in [('completed', 'failed'), ('failed', 'completed')]:
            async with get_async_db() as db:
                f = await db.get(File, fid)
                f.meta = {**f.meta, 'index_state': {kid: {'state': legacy}}}
                await db.commit()
            await documents.record_document_index_state(fid, kid, saved['version'], state)
            await check(state)
        async with get_async_db() as db:
            await db.execute(delete(KnowledgeDocumentIndex).where(KnowledgeDocumentIndex.file_id == fid))
            await db.commit()
        await check('pending')

    async def test_job_partial_resume_and_light_status(self):
        from open_webui.internal.db import async_engine
        from sqlalchemy import event

        kid, fid, base = await self.job_fixture()
        await self.add_file(name='other.md', raw=b'other', kb_id=kid)
        statements = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement.lower())

        event.listen(async_engine.sync_engine, 'before_cursor_execute', capture)
        try:
            await self.grant(kid, self.reader.id)
            result = await self.request('GET', base + '/files/' + fid + '/index-status', user=self.reader)
            self.assertEqual(result['index_state'], 'completed')
            self.assertFalse(
                any(
                    'knowledge_document_version' in sql or ' file.data,' in sql or ' file.data as ' in sql
                    for sql in statements
                )
            )
            self.assertTrue(any('json_extract' in sql for sql in statements))
        finally:
            event.remove(async_engine.sync_engine, 'before_cursor_execute', capture)
        path = base + '/reindex-jobs'
        response = await self.request('POST', path, {'all_files': True}, expected=202)
        first = await jobs.claim()
        await jobs.finish(*first, {})
        second = await jobs.claim()
        self.assertNotEqual(first[1].file_id, second[1].file_id)
        async with get_async_db() as db:
            await db.execute(update(Lease).values(until=0))
            await db.commit()
        resumed = await jobs.claim()
        self.assertEqual(resumed[1].file_id, second[1].file_id)
        await jobs.finish(*resumed, {})
        result = await self.request('GET', path + '/' + response['job_id'])
        self.assertEqual(result, {**response, 'completed': 2, 'status': 'completed'})

    async def test_job_legacy_update_waits_for_worker(self):
        kid, fid, base = await self.job_fixture()
        with (
            patch.object(jobs, 'stage', new=AsyncMock()),
            patch('open_webui.routers.knowledge.publish_event', new=AsyncMock()),
        ):
            worker = asyncio.create_task(jobs.worker(app))
            try:
                result = await asyncio.wait_for(self.request('POST', base + '/file/update', {'file_id': fid}), 5)
                self.assertEqual(result['files'][0]['id'], fid)
                self.assertEqual(jobs.stage.await_count, 1)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_job_retry_budget(self):
        kid, fid, base = await self.job_fixture()
        job = await self.request('POST', base + '/reindex-jobs', {'all_files': True}, expected=202)
        for attempt in range(1, 4):
            work = await jobs.claim()
            self.assertEqual(work[1].attempts, attempt)
            await jobs.finish(*work, {}, TimeoutError())
            self.assertIsNone(await jobs.claim())
            async with get_async_db() as db:
                await db.execute(update(Item).values(available=0))
                await db.commit()
        result = await self.request('GET', base + '/reindex-jobs/' + job['job_id'])
        self.assertEqual(result, {**job, 'status': 'failed', 'failed': 1})

    async def test_job_cold_start_concurrent_reads_and_failure(self):
        from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT as vectors
        from open_webui.retrieval.vector.main import GetResult
        from open_webui.retrieval.vector.resource_guard import visible_page
        from open_webui.utils import service_dispatch
        from open_webui.retrieval import utils as rag

        kid, fid, base = await self.job_fixture()
        rows = [dict(id='old', metadata={'file_id': fid}, text='old')]

        def fetch(n):
            selected = rows[:n]
            return GetResult(
                ids=[[r['id'] for r in selected]],
                documents=[[r['text'] for r in selected]],
                metadatas=[[r['metadata'] for r in selected]],
            )

        def read():
            return visible_page(fetch, kid, set(), 1).documents[0]

        entered, release = asyncio.Event(), asyncio.Event()

        async def insert(collection, items):
            self.assertEqual(collection, kid)
            rows[:0] = items
            entered.set()
            await release.wait()
            if fail:
                raise ValueError('private backend error')

        config = await retrieval_router.Config.get_many(*retrieval_router.RETRIEVAL_CONFIG_KEYS.values())
        config.update(
            {
                'rag.embedding_engine': 'openai',
                'rag.embedding_model': 'fake',
                'rag.openai.api_base_url': 'http://fixture.invalid',
                'rag.bypass_embedding_and_retrieval': False,
                'rag.openai.api_key': '',
            }
        )
        with (
            patch.object(app.state, 'ef', None, create=True),
            patch.object(retrieval_router.Config, 'get_many', return_value=config),
            patch.object(vectors, 'has_collection', return_value=True),
            patch.object(vectors, 'query', return_value=fetch(1)),
            patch.object(vectors, 'verify_staged', return_value=True),
            patch.object(vectors, 'insert', side_effect=insert),
            patch.object(vectors, 'delete') as remove,
            patch.object(service_dispatch, 'ensure_ready') as ready,
            patch.object(rag, 'agenerate_openai_batch_embeddings', return_value=[[1.0]]),
        ):
            for fail in (True, False):
                entered.clear()
                release.clear()
                job = await self.request('POST', base + '/reindex-jobs', {'file_ids': [fid]}, expected=202)
                task = asyncio.create_task(jobs.run_one(app))
                try:
                    await asyncio.wait_for(entered.wait(), 4)
                    self.assertEqual(read(), ['old'])
                    self.assertIsNone(await jobs.claim())
                    result = await self.request('GET', base + '/reindex-jobs/' + job['job_id'])
                    self.assertEqual(result['status'], 'running')
                finally:
                    release.set()
                    await task
                result = await self.request('GET', base + '/reindex-jobs/' + job['job_id'])
                self.assertEqual(result['status'], 'failed' if fail else 'completed')
                self.assertEqual(read(), ['old' if fail else 'first'])
                self.assertEqual(remove.await_args.kwargs.get('ids'), None if fail else ['old'])
            self.assertEqual(ready.await_count, 2)
            self.assertEqual(visible_page(fetch, 'foreign', set(), 1).documents, [['old']])

    async def test_job_local_chroma_managed_and_shared(self):
        from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT as vectors
        from open_webui.retrieval.vector.dbs import chroma
        from open_webui.retrieval import utils as rag
        from open_webui.utils import service_dispatch

        kid, fid, base = await self.job_fixture()
        other = await self.create_kb()
        await Knowledges.add_file_to_knowledge_by_id(other.id, fid, self.owner.id)
        route = base + '/documents/' + fid
        version = (await self.request('GET', route))['version']
        await self.request('PUT', route, dict(content='replacement', expected_version=version, request_id='change'))
        config = await retrieval_router.Config.get_many(*retrieval_router.RETRIEVAL_CONFIG_KEYS.values())
        config.update(
            {
                'rag.embedding_engine': 'openai',
                'rag.embedding_model': 'fake',
                'rag.openai.api_base_url': 'http://fixture.invalid',
                'rag.bypass_embedding_and_retrieval': False,
                'rag.openai.api_key': '',
            }
        )
        with (
            patch.object(chroma, 'CHROMA_DATA_PATH', str(Path(_RUNTIME_DIR) / 'chroma-fixture')),
            patch.object(chroma, 'CHROMA_HTTP_HOST', ''),
            patch.object(chroma, 'USE_SLIM', False),
            patch.object(vectors, '_sync', chroma.ChromaClient()),
            patch.object(app.state, 'ef', None, create=True),
            patch.object(retrieval_router.Config, 'get_many', return_value=config),
            patch.object(service_dispatch, 'ensure_ready'),
            patch.object(rag, 'agenerate_openai_batch_embeddings', return_value=[[1.0, 0.0]]),
        ):
            for collection in (kid, other.id, 'file-' + fid):
                await vectors.insert(
                    collection,
                    [dict(id=str(uuid.uuid4()), text='previous', metadata={'file_id': fid}, vector=[0.0, 1.0])],
                )
            self.assertTrue(await jobs.run_one(app))
            states = [(await vectors.query(c, {'file_id': fid})).documents[0] for c in (kid, other.id)]
            self.assertCountEqual(states, [['previous'], ['replacement']])
            self.assertTrue(await jobs.run_one(app))
            for collection in (kid, other.id, 'file-' + fid):
                result = await vectors.search(collection, [[1.0, 0.0]], limit=1)
                self.assertEqual(result.documents, [['replacement']])
            self.assertFalse(await jobs.run_one(app))


if __name__ == '__main__':
    unittest.main()
