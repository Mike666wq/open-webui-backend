"""Runtime tests for the unified model-connection changes.

Covers:
* embedding is a first-class provider purpose and resolves to a real endpoint;
* instance purposes (embedding / transcription) skip per-user AccessGrants for
  listing and for the call path, while chat keeps its original rule;
* the service dispatch registry stores lifecycle fields only and never writes
  back rag.* / audio.stt.*, so saving a card cannot undo an assignment;
* legacy registry entries are still read, and provider endpoints take priority.
"""

import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
_RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-unified-models-')
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'unified-model-connections-test-secret'
os.environ['DATA_DIR'] = _RUNTIME_DIR
os.environ['DATABASE_URL'] = f'sqlite:///{Path(_RUNTIME_DIR) / "webui.db"}'
os.environ.pop('SERVICE_DISPATCH_MCP_URL', None)
os.environ.pop('SERVICE_DISPATCH_MCP_TOKEN', None)
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

import httpx  # noqa: E402
from open_webui.main import app  # noqa: E402
from open_webui.models.config import Config  # noqa: E402
from open_webui.retrieval import utils as retrieval_utils  # noqa: E402
from open_webui.utils import media_assignment, service_dispatch  # noqa: E402
from open_webui.utils.auth import get_current_user  # noqa: E402

ADMIN = SimpleNamespace(id='umi-admin', role='admin', email='umi-admin@example.invalid', name='umi-admin')
USER = SimpleNamespace(id='umi-user', role='user', email='umi-user@example.invalid', name='umi-user')
EMBEDDING_BASE = 'http://192.168.31.200:18082/v1'
ASR_BASE = 'http://192.168.31.200:18081/v1'
EMBEDDING_MODEL = 'text-embedding-qwen3-embedding-0.6b'
ASR_MODEL = 'qwen3-asr-1.7b'

TRACKED_KEYS = (
    'rag.embedding_engine',
    'rag.embedding_model',
    'rag.embedding_provider_connection_id',
    'rag.openai.api_base_url',
    'rag.openai.api_key',
    'rag.embedding._assignment_fingerprint',
    'rag.embedding._previous',
    'audio.stt.engine',
    'audio.stt.model',
    'audio.stt.provider_connection_id',
    'audio.stt.openai.api_base_url',
    'audio.stt.openai.api_key',
    'audio.stt._assignment_fingerprint',
    'audio.stt._previous',
    service_dispatch.REGISTRY_KEY,
    service_dispatch.MCP_TOKEN_KEY,
)


class UnifiedModelConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(
            os.environ,
            {'SERVICE_DISPATCH_MCP_URL': '', 'SERVICE_DISPATCH_MCP_TOKEN': ''},
        )
        self.env.start()
        self.addCleanup(self.env.stop)

        self.overrides = patch.dict(app.dependency_overrides, clear=True)
        self.overrides.start()
        self.addCleanup(self.overrides.stop)

        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)

        self._originals = {key: await Config.get(key) for key in TRACKED_KEYS}
        self.addAsyncCleanup(self._restore_config)

        await Config.upsert(
            {
                'rag.embedding_engine': 'openai',
                'rag.embedding_model': 'legacy-embedding-model',
                'rag.embedding_provider_connection_id': '',
                'rag.openai.api_base_url': EMBEDDING_BASE,
                'rag.openai.api_key': 'legacy-embed-key',
                'rag.embedding._assignment_fingerprint': '',
                'rag.embedding._previous': None,
                'audio.stt.engine': 'openai',
                'audio.stt.model': 'legacy-asr-model',
                'audio.stt.provider_connection_id': '',
                'audio.stt.openai.api_base_url': ASR_BASE,
                'audio.stt.openai.api_key': 'legacy-asr-key',
                'audio.stt._assignment_fingerprint': '',
                'audio.stt._previous': None,
                service_dispatch.REGISTRY_KEY: service_dispatch.default_services(),
                service_dispatch.MCP_TOKEN_KEY: 'test-hub-token',
            }
        )
        service_dispatch.invalidate_cache()
        self._connections = []

    async def _restore_config(self):
        if getattr(self, '_originals', None):
            await Config.upsert(self._originals)
        service_dispatch.invalidate_cache()

    def sign_in(self, user):
        app.dependency_overrides[get_current_user] = lambda: user

    async def _delete_connections(self):
        self.sign_in(ADMIN)
        for connection_id in self._connections:
            try:
                await self.client.delete(f'/api/v1/providers/connections/{connection_id}')
            except Exception:
                pass

    async def asyncTearDown(self):
        await self._delete_connections()
        service_dispatch.invalidate_cache()

    async def _create_connection(self, *, name, base_url, model, purpose, adapter, visibility='shared'):
        self.sign_in(ADMIN)
        payload = {
            'provider_template': 'custom',
            'provider_id': 'custom',
            'name': name,
            'auth_type': 'api_key',
            'visibility': visibility,
            'api_key': 'windows-local',
            'config': {'base_url': base_url},
            'model_selections': [
                {
                    'upstream_id': model,
                    'display_name': model,
                    'uses': {purpose: adapter},
                    'source': 'manual',
                }
            ],
        }
        response = await self.client.post('/api/v1/providers/connections', json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self._connections.append(data['id'])
        return data

    def _stable(self, connection_id, model):
        return f'provider:{connection_id}:{model}'

    async def test_embedding_assignment_resolves_and_drives_retrieval(self):
        connection = await self._create_connection(
            name=f'unified-embed-{uuid.uuid4().hex[:6]}',
            base_url=EMBEDDING_BASE,
            model=EMBEDDING_MODEL,
            purpose='embedding',
            adapter='openai-embedding',
        )
        stable = self._stable(connection['id'], EMBEDDING_MODEL)

        # An ordinary user (no AccessGrant) still sees the instance embedding
        # model in the purpose listing.
        self.sign_in(USER)
        listed = await self.client.get('/api/v1/providers/models?purpose=embedding')
        self.assertEqual(listed.status_code, 200, listed.text)
        ids = {item['id'] for item in listed.json()['data']}
        self.assertIn(stable, ids)

        # Assignment is admin-only and instance-scoped.
        self.sign_in(ADMIN)
        assigned = await self.client.put(
            '/api/v1/providers/media-assignment/embedding',
            json={'connection_id': connection['id'], 'model_id': stable},
        )
        self.assertEqual(assigned.status_code, 200, assigned.text)
        body = assigned.json()
        self.assertEqual(body['mode'], 'provider')
        self.assertTrue(body['ready'])
        self.assertEqual(body['adapter'], 'openai-embedding')
        self.assertEqual(body['upstream_model'], EMBEDDING_MODEL)
        self.assertEqual(await Config.get('rag.embedding_engine'), 'provider')
        self.assertEqual(await Config.get('rag.embedding_provider_connection_id'), connection['id'])
        self.assertEqual(await Config.get('rag.embedding_model'), stable)
        # Legacy fallback fields are untouched for revert.
        self.assertEqual(await Config.get('rag.openai.api_base_url'), EMBEDDING_BASE)
        self.assertEqual(await Config.get('rag.openai.api_key'), 'legacy-embed-key')

        target = await media_assignment.resolve_media_target(media_assignment.EMBEDDING, USER)
        self.assertEqual(target.mode, 'provider')
        self.assertEqual(target.adapter, 'openai-embedding')
        self.assertEqual(target.base_url, EMBEDDING_BASE)
        self.assertEqual(target.endpoint, f'{EMBEDDING_BASE}/embeddings')
        self.assertEqual(target.upstream_model, EMBEDDING_MODEL)
        self.assertEqual(target.api_key, 'windows-local')

        # The retrieval path resolves at call time from the provider target.
        generate = AsyncMock(return_value=[[0.1, 0.2]])
        ensure = AsyncMock(return_value=None)
        with (
            patch.object(service_dispatch, 'ensure_ready', ensure),
            patch.object(retrieval_utils, 'agenerate_openai_batch_embeddings', generate),
        ):
            result = await retrieval_utils.generate_embeddings(
                engine='provider', model='', text='hello', url='', key=''
            )
        self.assertEqual(result, [0.1, 0.2])
        ensure.assert_awaited_once_with('embedding', base_url=EMBEDDING_BASE)
        call = generate.await_args
        self.assertEqual(call.args[0], EMBEDDING_MODEL)
        self.assertEqual(call.args[2], EMBEDDING_BASE)
        self.assertEqual(call.args[3], 'windows-local')
        self.assertEqual(call.kwargs.get('endpoint'), f'{EMBEDDING_BASE}/embeddings')

        # Revert restores the legacy block and clears the instance pointer.
        reverted = await self.client.delete('/api/v1/providers/media-assignment/embedding')
        self.assertEqual(reverted.status_code, 200, reverted.text)
        self.assertEqual(reverted.json()['mode'], 'legacy')
        self.assertEqual(await Config.get('rag.embedding_engine'), 'openai')
        self.assertEqual(await Config.get('rag.embedding_model'), 'legacy-embedding-model')
        self.assertEqual(await Config.get('rag.embedding_provider_connection_id'), '')

    async def test_transcription_assignment_skips_grants_and_service_save_keeps_it(self):
        connection = await self._create_connection(
            name=f'unified-asr-{uuid.uuid4().hex[:6]}',
            base_url=ASR_BASE,
            model=ASR_MODEL,
            purpose='transcription',
            adapter='openai-transcription',
        )
        stable = self._stable(connection['id'], ASR_MODEL)

        # Ordinary user sees the transcription model without a per-user grant.
        self.sign_in(USER)
        listed = await self.client.get('/api/v1/providers/models?purpose=transcription')
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertIn(stable, {item['id'] for item in listed.json()['data']})

        # A stale pointer from the legacy block is ignored while engine != provider.
        await Config.upsert({'audio.stt.provider_connection_id': 'stale-missing-connection'})
        state = await media_assignment.assignment_state(media_assignment.TRANSCRIPTION)
        self.assertEqual(state['mode'], 'legacy')
        self.assertEqual(state['connection_id'], '')
        legacy_target = await media_assignment.resolve_media_target(media_assignment.TRANSCRIPTION, USER)
        self.assertEqual(legacy_target.mode, 'legacy')
        self.assertEqual(legacy_target.base_url, ASR_BASE)
        self.assertIsNone(legacy_target.connection)

        self.sign_in(ADMIN)
        assigned = await self.client.put(
            '/api/v1/providers/media-assignment/transcription',
            json={'connection_id': connection['id'], 'model_id': stable},
        )
        self.assertEqual(assigned.status_code, 200, assigned.text)
        self.assertEqual(assigned.json()['mode'], 'provider')
        self.assertEqual(await Config.get('audio.stt.engine'), 'provider')
        self.assertEqual(await Config.get('audio.stt.model'), stable)
        self.assertEqual(await Config.get('audio.stt.provider_connection_id'), connection['id'])

        target = await media_assignment.resolve_media_target(media_assignment.TRANSCRIPTION, USER)
        self.assertEqual(target.mode, 'provider')
        self.assertEqual(target.base_url, ASR_BASE)
        self.assertEqual(target.endpoint, f'{ASR_BASE}/audio/transcriptions')
        self.assertEqual(target.upstream_model, ASR_MODEL)
        self.assertEqual(target.api_key, 'windows-local')

        # Recording transcription: the ordinary user passes authorize/references
        # for the instance default without a per-user grant.
        from open_webui.utils import recordings as recordings_service

        with (
            patch.object(recordings_service.shutil, 'which', return_value='/usr/bin/ffmpeg'),
            patch.object(recordings_service, 'has_permission', new=AsyncMock(return_value=True)),
            patch.object(recordings_service, 'check_notes_access', new=AsyncMock(return_value=None)),
        ):
            await recordings_service.authorize(USER, stt=True)
            await recordings_service.authorize(USER, stt=True, model_ref=stable)
            refs = await recordings_service.references(stable, USER)
            refs_default = await recordings_service.references(None, USER)
        self.assertEqual(refs['engine'], 'provider')
        self.assertEqual(refs['model_ref'], stable)
        self.assertEqual(refs['provider_connection_id'], connection['id'])
        self.assertEqual(refs_default['engine'], 'provider')
        self.assertEqual(refs_default['model'], stable)

        # Service dispatch resolves the provider endpoint and never writes back:
        # saving a card must leave the assignment exactly as it was.
        config = await self.client.get('/api/v1/services/config')
        self.assertEqual(config.status_code, 200, config.text)
        services = {item['id']: item for item in config.json()['services']}
        asr = services['asr']
        self.assertEqual(asr['provided_by']['source'], 'provider')
        self.assertEqual(asr['provided_by']['connection_id'], connection['id'])
        self.assertEqual(asr['provided_by']['model'], ASR_MODEL)
        self.assertEqual(asr['base_url'], ASR_BASE)
        self.assertEqual(asr['model'], ASR_MODEL)

        saved = await self.client.put(
            '/api/v1/services/config',
            json={
                'services': [
                    {
                        'id': 'asr',
                        'base_url': 'http://evil:1/v1',
                        'model': 'evil-model',
                        'api_key': 'evil-key',
                        'idle_seconds': 300,
                    }
                ]
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(await Config.get('audio.stt.engine'), 'provider')
        self.assertEqual(await Config.get('audio.stt.model'), stable)
        self.assertEqual(await Config.get('audio.stt.provider_connection_id'), connection['id'])
        self.assertEqual(await Config.get('audio.stt.openai.api_base_url'), ASR_BASE)
        target_after = await media_assignment.resolve_media_target(media_assignment.TRANSCRIPTION, USER)
        self.assertEqual(target_after.mode, 'provider')
        self.assertEqual(target_after.base_url, ASR_BASE)
        registry = await Config.get(service_dispatch.REGISTRY_KEY)
        entry = next(item for item in registry if item['id'] == 'asr')
        self.assertEqual(
            set(entry), {'id', 'name', 'kind', 'mcp_model', 'idle_seconds', 'auto_start'}
        )
        self.assertEqual(entry['idle_seconds'], 300)

    async def test_ensure_ready_matches_resolved_provider_endpoint(self):
        connection = await self._create_connection(
            name=f'unified-ensure-{uuid.uuid4().hex[:6]}',
            base_url='http://192.168.31.200:18090/v1',
            model=EMBEDDING_MODEL,
            purpose='embedding',
            adapter='openai-embedding',
        )
        self.sign_in(ADMIN)
        assigned = await self.client.put(
            '/api/v1/providers/media-assignment/embedding',
            json={'connection_id': connection['id'], 'model_id': self._stable(connection['id'], EMBEDDING_MODEL)},
        )
        self.assertEqual(assigned.status_code, 200, assigned.text)
        service_dispatch.invalidate_cache()

        calls = []

        async def fake_call(self, base_name, arguments, *, timeout=10.0):
            calls.append((base_name, arguments))
            return {
                'state': 'ready',
                'loaded': True,
                'active': 0,
                'pid': 1,
                'model': 'embedding',
                'pending': 0,
            }

        with patch.object(service_dispatch.MCPHub, 'call_tool', fake_call):
            await service_dispatch.ensure_ready('embedding', base_url='http://wrong-host:1/v1')
            self.assertEqual(calls, [])
            await service_dispatch.ensure_ready('embedding', base_url='http://192.168.31.200:18090/v1')
        self.assertEqual(calls, [('model_status', {'model': 'embedding'})])

    async def test_private_connection_is_not_listed_or_assignable_for_instance_purpose(self):
        connection = await self._create_connection(
            name=f'unified-private-{uuid.uuid4().hex[:6]}',
            base_url=EMBEDDING_BASE,
            model=EMBEDDING_MODEL,
            purpose='embedding',
            adapter='openai-embedding',
            visibility='private',
        )
        stable = self._stable(connection['id'], EMBEDDING_MODEL)
        self.sign_in(USER)
        listed = await self.client.get('/api/v1/providers/models?purpose=embedding')
        self.assertNotIn(stable, {item['id'] for item in listed.json()['data']})

        self.sign_in(ADMIN)
        assigned = await self.client.put(
            '/api/v1/providers/media-assignment/embedding',
            json={'connection_id': connection['id'], 'model_id': stable},
        )
        self.assertEqual(assigned.status_code, 400)
        self.assertIn(media_assignment.ASSIGNMENT_ERROR_PRIVATE, assigned.text)


if __name__ == '__main__':
    unittest.main()
