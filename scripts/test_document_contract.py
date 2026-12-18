"""Exercise the document API used by the web editor and MCP against a disposable SQLite DB."""

import asyncio
import base64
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
    from open_webui.internal.db import async_engine, engine
    from open_webui.main import app
    from open_webui.models.files import FileForm, Files
    from open_webui.models.knowledge import KnowledgeForm, Knowledges
    from open_webui.utils.auth import get_verified_user
    from open_webui.utils.resource_visibility import install_resource_visibility

    install_resource_visibility()
    user = SimpleNamespace(id=str(uuid4()), role='user', name='Author')
    app.dependency_overrides[get_verified_user] = lambda: user
    uploads = root / 'data' / 'uploads'
    uploads.mkdir(exist_ok=True)
    kb = await Knowledges.insert_new_knowledge(user.id, KnowledgeForm(name='Fixture', description='Test'))

    async def add(name, raw, indexed, mime='text/markdown'):
        fid = str(uuid4())
        path = uploads / f'{fid}_{name}'
        path.write_bytes(raw)
        f = await Files.insert_new_file(user.id, FileForm(
            id=fid, filename=name, path=str(path), data={'content': indexed, 'status': 'completed'},
            meta={'name': name, 'content_type': mime, 'size': len(raw)},
        ))
        assert f and await Knowledges.add_file_to_knowledge_by_id(kb.id, f.id, user.id)
        return fid

    image_id = await add('diagram.png', base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nGQAAAAASUVORK5CYII='
    ), '', 'image/png')
    url = f'/api/v1/files/{image_id}/content'
    md = f'# 案例\n\n![插图]({url})\n\n```md\n![示例](not-an-asset.png)\n```\n'
    fid = await add('demo.md', md.encode(), '案例\n插图')
    broken = await add('broken.md', b'![absent](no-such-file.png)', 'absent')
    base = f'/api/v1/knowledge/{kb.id}/documents'
    route = f'{base}/{fid}'
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
            async def request(method, endpoint, body=None, expected=200):
                res = await client.request(method, endpoint, json=body)
                assert res.status_code == expected, (method, endpoint, res.status_code, res.text[:256])
                return res.json()

            from open_webui.models.notes import Notes, NoteForm
            page = await Notes.insert_new_note(user.id, NoteForm(title='Reading', data={'content': {'md': md}}))
            reading = '/api/v1/reading-progress'
            file_progress = f'{reading}/file/{fid}'
            note_progress = f'{reading}/note/{page.id}?page_id=main'
            empty = {'progress': None, 'updated_at': 0}
            initial = {'progress': 0.42, 'expected_updated_at': 0}
            assert await request('GET', file_progress) == empty
            await request('GET', file_progress + '?page_id=main', expected=422)
            await request('PUT', file_progress, dict(initial, progress=1.01), expected=422)
            await request('PUT', file_progress, dict(initial, content='private'), expected=422)
            current = await request('PUT', file_progress, initial)
            assert current['progress'] == 0.42 and current['updated_at'] > 0
            await request('PUT', file_progress, initial, expected=409)
            newer = dict(progress=0.72, expected_updated_at=current['updated_at'])
            responses = await asyncio.gather(*(client.put(file_progress, json=newer) for _ in range(2)))
            assert sorted(r.status_code for r in responses) == [200, 409]
            latest = await request('GET', file_progress)
            assert latest['updated_at'] > current['updated_at'] and latest['progress'] == 0.72
            assert await request('GET', note_progress) == empty
            await request('GET', f'{reading}/note/{page.id}?page_id=gone', expected=404)
            assert (await request('PUT', note_progress, initial))['progress'] == 0.42
            stranger = SimpleNamespace(id=str(uuid4()), role='user', name='Other')
            app.dependency_overrides[get_verified_user] = lambda: stranger
            await request('GET', file_progress, expected=404)
            await request('PUT', file_progress, initial, expected=404)
            stranger.role = 'admin'
            assert await request('GET', file_progress) == empty
            app.dependency_overrides[get_verified_user] = lambda: user
            print('PASS reading: two writers, note page, file access and personal isolation')
            shared = uploads / f'{fid}_demo.md'
            other = await Files.insert_new_file(user.id, FileForm(
                id=str(uuid4()), filename='legacy.md', path=str(shared),
                data={'content': md}, meta={'name': 'legacy.md', 'content_type': 'text/markdown'},
            ))
            assert other
            await request('POST', f'/api/v1/files/{fid}/data/content/update', {'content': 'unsafe'}, expected=409)
            assert shared.read_bytes() == md.encode()
            first = await request('GET', route)
            assert first['content'] == md and first['filename'] == 'demo.md', first
            assert [(r['file_id'], r['status']) for r in first['attachments']] == [(image_id, 'ready')], first
            report = await request('GET', f'{base}/health?limit=50&offset=0')
            assert any(item['file_id'] == broken and item['issues'] for item in report['items']), report
            update = {'content': md + '\n新版\n', 'expected_version': first['version'], 'request_id': str(uuid4())}
            edited = await request('PUT', route, update)
            assert edited['version'] != first['version'] and edited['content'] == update['content'], edited
            assert shared.read_bytes() == md.encode()
            assert (await Files.get_file_by_id(other.id)).path == str(shared)
            assert (await Files.get_file_by_id(fid)).path != str(shared)
            print('PASS shared legacy path isolated on first edit')
            assert (await request('PUT', route, update))['version'] == edited['version']
            await request('PUT', route, dict(update, request_id=str(uuid4()), content='stale edit'), expected=409)
            assert (await request('GET', route))['content'] == update['content']
            src = await client.get(f'/api/v1/files/{fid}/content')
            assert src.status_code == 200 and src.content == update['content'].encode(), src.status_code
            assert any(r['version'] == first['version'] for r in (await request('GET', route + '/versions'))['items'])
            old = await request('GET', route + '/versions/' + first['version'])
            assert old['content'] == md
            restored = await request('PUT', route, dict(update, request_id=str(uuid4()),
                                                        expected_version=edited['version'], content=old['content']))
            assert restored['content'] == md and restored['attachments'][0]['file_id'] == image_id
            print('PASS original bytes, images, missing refs, idempotency, stale edit, download, history, restore')
    finally:
        app.dependency_overrides.clear()
        await async_engine.dispose()
        engine.dispose()


def main():
    with TemporaryDirectory(dir=REPO_ROOT, prefix='.document-check-') as tmp:
        root = Path(tmp)
        env = configuration(REPO_ROOT, 8081, dict(os.environ))
        for subdir in ('data', 'static'):
            (root / subdir).mkdir()
        env.update(DATA_DIR=str(root / 'data'), STATIC_DIR=str(root / 'static'),
                   DATABASE_URL=f'sqlite:///{root / "data" / "webui.db"}',
                   WEBUI_SECRET_KEY=secrets.token_urlsafe(48), WEBUI_SECRET_KEY_FILE=str(root / 'secret'),
                   FRONTEND_BUILD_DIR=str(root / 'absent'), OPEN_WEBUI_MINIMAL='true')
        os.environ.clear()
        os.environ.update(env)
        sys.path.insert(0, str(REPO_ROOT / 'backend'))
        asyncio.run(check(root))


if __name__ == '__main__':
    main()
