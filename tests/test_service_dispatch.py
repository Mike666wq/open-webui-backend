"""Runtime tests for the service dispatch registry, API and on-demand start hook."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
_RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-service-dispatch-')
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'service-dispatch-test-secret'
os.environ['DATA_DIR'] = _RUNTIME_DIR
os.environ['DATABASE_URL'] = f'sqlite:///{Path(_RUNTIME_DIR) / "webui.db"}'
os.environ.pop('SERVICE_DISPATCH_MCP_URL', None)
os.environ.pop('SERVICE_DISPATCH_MCP_TOKEN', None)
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

import httpx  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from open_webui.main import app  # noqa: E402
from open_webui.models.config import Config  # noqa: E402
from open_webui.retrieval import utils as retrieval_utils  # noqa: E402
from open_webui.utils import service_dispatch  # noqa: E402
from open_webui.utils.auth import get_current_user  # noqa: E402

ADMIN = SimpleNamespace(id='svc-admin', role='admin')
USER = SimpleNamespace(id='svc-user', role='user')
EMBEDDING_URL = 'http://192.168.31.200:18082/v1'
ASR_URL = 'http://192.168.31.200:18081/v1'


def ready_state(model: str = 'embedding') -> dict:
    return {
        'state': 'ready',
        'loaded': True,
        'active': 0,
        'pid': 123,
        'ram_mib': 512.0,
        'model': model,
        'pending': 0,
        'idle_seconds': 3600,
        'idle_remaining_seconds': 3500,
    }


class ServiceDispatchBase(unittest.IsolatedAsyncioTestCase):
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

        await Config.upsert(
            {
                service_dispatch.MCP_URL_KEY: service_dispatch.DEFAULT_MCP_URL,
                service_dispatch.MCP_TOKEN_KEY: 'test-hub-token',
                service_dispatch.REGISTRY_KEY: service_dispatch.default_services(),
                service_dispatch.START_TIMEOUT_KEY: 90,
                # Legacy fallback endpoints (the registry itself stores no URL).
                'rag.embedding_engine': 'openai',
                'rag.embedding_model': 'text-embedding-test',
                'rag.openai.api_base_url': EMBEDDING_URL,
                'rag.openai.api_key': 'sk-embed-legacy-1234',
                'audio.stt.engine': 'openai',
                'audio.stt.model': 'qwen3-asr-1.7b',
                'audio.stt.openai.api_base_url': ASR_URL,
                'audio.stt.openai.api_key': 'sk-asr-legacy-5678',
            }
        )
        service_dispatch.invalidate_cache()

        self.probes = AsyncMock(return_value={'reachable': True, 'status_code': 200, 'error': None})
        self.probe_patch = patch.object(service_dispatch, 'probe_endpoint', self.probes)
        self.probe_patch.start()
        self.addCleanup(self.probe_patch.stop)

    def sign_in(self, user):
        app.dependency_overrides[get_current_user] = lambda: user


class ServiceApiTests(ServiceDispatchBase):
    async def test_routes_are_registered_and_admin_only(self):
        routes = {(method, route.path) for route in app.routes for method in getattr(route, 'methods', set())}
        expected = {
            ('GET', '/api/v1/services/status'),
            ('GET', '/api/v1/services/config'),
            ('PUT', '/api/v1/services/config'),
            ('PUT', '/api/v1/services/{service_id}/config'),
            ('POST', '/api/v1/services/{service_id}/start'),
            ('POST', '/api/v1/services/{service_id}/stop'),
            ('POST', '/api/v1/services/{service_id}/restart'),
        }
        self.assertTrue(expected.issubset(routes), expected - routes)

        anonymous = await self.client.get('/api/v1/services/status')
        self.assertEqual(anonymous.status_code, 401)
        self.sign_in(USER)
        denied = await self.client.get('/api/v1/services/config')
        self.assertEqual(denied.status_code, 401)

    async def test_status_normalizes_mcp_status_and_probes(self):
        self.sign_in(ADMIN)
        case = self

        async def fake_call(hub, base_name, arguments, *, timeout=10.0):
            case.assertEqual(base_name, 'models_status')
            return {
                'golden': {'state': 'offline', 'loaded': False},
                'embedding': {
                    'state': 'ready',
                    'loaded': True,
                    'active': 0,
                    'pid': 10,
                    'ram_mib': 816.3,
                    'model': 'text-embedding-test',
                    'pending': 0,
                    'idle_seconds': 3600,
                    'idle_remaining_seconds': 3550,
                },
                'asr': {
                    'state': 'offline',
                    'loaded': False,
                    'active': 0,
                    'pid': None,
                    'ram_mib': 0,
                    'model': 'qwen3-asr-1.7b',
                    'pending': 0,
                    'idle_seconds': 180,
                    'idle_remaining_seconds': None,
                },
            }

        with patch.object(service_dispatch.MCPHub, 'call_tool', fake_call):
            response = await self.client.get('/api/v1/services/status')
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['mcp'], {'configured': True, 'reachable': True, 'error': None})
        services = {item['id']: item for item in body['services']}
        self.assertEqual(services['embedding']['status']['mcp_state'], 'ready')
        self.assertTrue(services['embedding']['status']['ready'])
        self.assertEqual(services['embedding']['status']['idle_remaining_seconds'], 3550)
        self.assertEqual(services['embedding']['status']['model'], 'text-embedding-test')
        self.assertEqual(services['asr']['status']['mcp_state'], 'offline')
        self.assertFalse(services['asr']['status']['ready'])
        self.assertTrue(services['asr']['endpoint']['reachable'])
        self.assertEqual(self.probes.await_count, 2)

    async def test_status_reports_mcp_errors(self):
        self.sign_in(ADMIN)

        async def fake_call(self, base_name, arguments, *, timeout=10.0):
            raise service_dispatch.McpError('MCP 鉴权失败，请检查访问令牌。', status=401)

        with patch.object(service_dispatch.MCPHub, 'call_tool', fake_call):
            response = await self.client.get('/api/v1/services/status')
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body['mcp']['reachable'])
        self.assertIn('鉴权失败', body['mcp']['error'])
        self.assertIsNone(body['services'][0]['status'])

    async def test_service_config_saves_lifecycle_only_and_never_writes_back(self):
        self.sign_in(ADMIN)
        calls = []

        async def fake_call(self, base_name, arguments, *, timeout=10.0):
            calls.append((base_name, arguments))
            return {'state': 'ready', 'loaded': True}

        with patch.object(service_dispatch.MCPHub, 'call_tool', fake_call):
            response = await self.client.put(
                '/api/v1/services/embedding/config',
                json={
                    'base_url': 'http://submitted-host:1/v1/',
                    'api_key': 'sk-submitted-secret-9999',
                    'model': 'submitted-model',
                    'idle_seconds': 1800,
                },
            )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        service = body['service']
        # Read-only fields are the resolved legacy values, not the submitted ones.
        self.assertEqual(service['base_url'], EMBEDDING_URL)
        self.assertEqual(service['model'], 'text-embedding-test')
        self.assertEqual(service['provided_by']['source'], 'legacy')
        self.assertTrue(service['api_key_configured'])
        self.assertEqual(service['api_key_masked'], '****1234')
        self.assertNotIn('sk-submitted-secret-9999', response.text)
        self.assertEqual(body['applied'], {})
        self.assertEqual(body['mcp_sync']['applied'], True)
        self.assertEqual(calls, [('model_configure', {'model': 'embedding', 'idle_seconds': 1800})])

        # The registry stores lifecycle fields only.
        registry = await Config.get(service_dispatch.REGISTRY_KEY)
        entry = next(item for item in registry if item['id'] == 'embedding')
        self.assertEqual(
            set(entry), {'id', 'name', 'kind', 'mcp_model', 'idle_seconds', 'auto_start'}
        )
        self.assertEqual(entry['idle_seconds'], 1800)
        self.assertNotIn('legacy-embed', str(registry))
        self.assertNotIn('sk-submitted-secret-9999', str(registry))

        # rag.* is never written back by saving a service card.
        self.assertEqual(await Config.get('rag.openai.api_base_url'), EMBEDDING_URL)
        self.assertEqual(await Config.get('rag.openai.api_key'), 'sk-embed-legacy-1234')
        self.assertEqual(await Config.get('rag.embedding_model'), 'text-embedding-test')
        self.assertEqual(await Config.get('rag.embedding_engine'), 'openai')
        self.assertIsNone(await Config.get('rag.embedding_provider_connection_id') or None)

    async def test_bulk_config_updates_mcp_and_asr_without_leaking_token(self):
        self.sign_in(ADMIN)

        async def fake_call(self, base_name, arguments, *, timeout=10.0):
            return {'state': 'ready', 'loaded': True}

        with patch.object(service_dispatch.MCPHub, 'call_tool', fake_call):
            response = await self.client.put(
                '/api/v1/services/config',
                json={
                    'mcp': {'url': 'http://192.168.31.60:3425/mcp/magpie/hub', 'token': 'super-secret-token-9876'},
                    'services': [
                        {'id': 'asr', 'base_url': 'http://submitted-asr:2/v1', 'model': 'submitted-asr-model'},
                    ],
                },
            )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['mcp']['token_masked'], '****9876')
        self.assertNotIn('super-secret-token-9876', response.text)
        asr = next(item for item in body['services'] if item['id'] == 'asr')
        self.assertEqual(asr['model'], 'qwen3-asr-1.7b')
        self.assertEqual(asr['base_url'], ASR_URL)
        self.assertEqual(asr['provided_by']['source'], 'legacy')
        self.assertEqual(body['applied'], {})
        self.assertEqual(await Config.get('audio.stt.openai.api_base_url'), ASR_URL)
        self.assertEqual(await Config.get('audio.stt.model'), 'qwen3-asr-1.7b')
        self.assertEqual(await Config.get('audio.stt.engine'), 'openai')
        self.assertEqual(await Config.get(service_dispatch.MCP_TOKEN_KEY), 'super-secret-token-9876')

        config_response = await self.client.get('/api/v1/services/config')
        self.assertEqual(config_response.status_code, 200)
        self.assertNotIn('super-secret-token', config_response.text)

    async def test_legacy_registry_is_read_then_rewritten_as_v2(self):
        self.sign_in(ADMIN)
        await Config.upsert(
            {
                service_dispatch.REGISTRY_KEY: [
                    {
                        'id': 'embedding',
                        'kind': 'embedding',
                        'base_url': 'http://legacy-embed:9999/v1/',
                        'api_key': 'legacy-embed-key-4321',
                        'model': 'legacy-embed-model',
                        'mcp_model': 'embedding',
                        'idle_seconds': 3600,
                        'auto_start': True,
                    },
                    {
                        'id': 'asr',
                        'kind': 'asr',
                        'base_url': 'http://legacy-asr:8888/v1',
                        'api_key': '',
                        'model': 'legacy-asr-model',
                        'mcp_model': 'asr',
                        'idle_seconds': 180,
                        'auto_start': True,
                    },
                ]
            }
        )
        service_dispatch.invalidate_cache()
        config_response = await self.client.get('/api/v1/services/config')
        self.assertEqual(config_response.status_code, 200)
        services = {item['id']: item for item in config_response.json()['services']}
        self.assertEqual(services['embedding']['base_url'], 'http://legacy-embed:9999/v1')
        self.assertEqual(services['embedding']['model'], 'legacy-embed-model')
        self.assertTrue(services['embedding']['api_key_configured'])
        self.assertEqual(services['embedding']['provided_by']['source'], 'legacy')

        async def fake_call(self, base_name, arguments, *, timeout=10.0):
            return {'state': 'ready', 'loaded': True}

        with patch.object(service_dispatch.MCPHub, 'call_tool', fake_call):
            saved = await self.client.put('/api/v1/services/embedding/config', json={'idle_seconds': 120})
        self.assertEqual(saved.status_code, 200)
        registry = await Config.get(service_dispatch.REGISTRY_KEY)
        for entry in registry:
            self.assertNotIn('base_url', entry)
            self.assertNotIn('api_key', entry)
            self.assertNotIn('model', entry)
        # Without the legacy registry URL the old rag.* key is the fallback.
        refreshed = await self.client.get('/api/v1/services/config')
        services = {item['id']: item for item in refreshed.json()['services']}
        self.assertEqual(services['embedding']['base_url'], EMBEDDING_URL)
        self.assertEqual(services['embedding']['model'], 'text-embedding-test')

    async def test_config_validation_rejects_bad_values(self):
        self.sign_in(ADMIN)
        # base_url is no longer a writable registry field: it is ignored.
        ignored = await self.client.put('/api/v1/services/asr/config', json={'base_url': 'ftp://bad'})
        self.assertEqual(ignored.status_code, 200)
        registry = await Config.get(service_dispatch.REGISTRY_KEY)
        self.assertFalse(any('base_url' in item for item in registry))
        bad_idle = await self.client.put('/api/v1/services/asr/config', json={'idle_seconds': 10})
        self.assertEqual(bad_idle.status_code, 400)
        unknown = await self.client.put('/api/v1/services/nope/config', json={'mcp_model': 'x'})
        self.assertEqual(unknown.status_code, 404)
        bad_mcp = await self.client.put('/api/v1/services/config', json={'mcp': {'url': 'ftp://bad'}})
        self.assertEqual(bad_mcp.status_code, 400)

    async def test_manual_actions_map_to_mcp_tools(self):
        self.sign_in(ADMIN)
        calls = []

        async def fake_call(self, base_name, arguments, *, timeout=10.0):
            calls.append((base_name, arguments))
            return ready_state('asr')

        with patch.object(service_dispatch.MCPHub, 'call_tool', fake_call):
            for action, tool in (('start', 'model_start'), ('stop', 'model_stop'), ('restart', 'model_restart')):
                response = await self.client.post(f'/api/v1/services/asr/{action}')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['service_id'], 'asr')
                self.assertEqual(response.json()['action'], action)
        self.assertEqual(
            calls,
            [
                ('model_start', {'model': 'asr'}),
                ('model_stop', {'model': 'asr'}),
                ('model_restart', {'model': 'asr'}),
            ],
        )

    async def test_manual_action_error_mapping(self):
        self.sign_in(ADMIN)
        unknown = await self.client.post('/api/v1/services/nope/start')
        self.assertEqual(unknown.status_code, 404)

        await Config.upsert({service_dispatch.MCP_TOKEN_KEY: ''})
        service_dispatch.invalidate_cache()
        unconfigured = await self.client.post('/api/v1/services/asr/start')
        self.assertEqual(unconfigured.status_code, 503)

        await Config.upsert({service_dispatch.MCP_TOKEN_KEY: 'test-hub-token'})
        service_dispatch.invalidate_cache()

        async def busy_call(self, base_name, arguments, *, timeout=10.0):
            raise service_dispatch.McpError('模型正在处理请求（busy），无法卸载')

        with patch.object(service_dispatch.MCPHub, 'call_tool', busy_call):
            busy = await self.client.post('/api/v1/services/asr/stop')
        self.assertEqual(busy.status_code, 409)

        async def timeout_call(self, base_name, arguments, *, timeout=10.0):
            raise service_dispatch.McpTimeout('MCP 请求超时（130 秒）')

        with patch.object(service_dispatch.MCPHub, 'call_tool', timeout_call):
            timed_out = await self.client.post('/api/v1/services/asr/start')
        self.assertEqual(timed_out.status_code, 504)
        self.assertIn('超时', timed_out.json()['detail'])


class EnsureReadyTests(ServiceDispatchBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.poll_patch = patch.object(service_dispatch, 'POLL_INTERVAL', 0.01)
        self.poll_patch.start()
        self.addCleanup(self.poll_patch.stop)

    async def test_ensure_ready_starts_offline_model_and_caches(self):
        calls = []
        statuses = iter(
            [
                {'state': 'offline', 'loaded': False},
                {'state': 'starting', 'loaded': False},
                {'state': 'ready', 'loaded': True},
            ]
        )

        async def fake_call(self, base_name, arguments, *, timeout=10.0):
            calls.append((base_name, arguments))
            if base_name == 'model_start':
                return {'state': 'starting', 'loaded': False}
            return next(statuses)

        with patch.object(service_dispatch.MCPHub, 'call_tool', fake_call):
            await service_dispatch.ensure_ready('embedding', base_url=EMBEDDING_URL + '/')
            count = len(calls)
            await service_dispatch.ensure_ready('embedding', base_url=EMBEDDING_URL)
        self.assertEqual(
            calls,
            [
                ('model_status', {'model': 'embedding'}),
                ('model_start', {'model': 'embedding'}),
                ('model_status', {'model': 'embedding'}),
                ('model_status', {'model': 'embedding'}),
            ],
        )
        self.assertEqual(count, len(calls))  # second call used the ready cache

    async def test_ensure_ready_timeout_raises_readable_504(self):
        await Config.upsert({service_dispatch.START_TIMEOUT_KEY: 1})
        service_dispatch.invalidate_cache()

        async def fake_call(self, base_name, arguments, *, timeout=10.0):
            if base_name == 'model_start':
                return {'state': 'starting', 'loaded': False}
            return {'state': 'starting', 'loaded': False}

        with patch.object(service_dispatch.MCPHub, 'call_tool', fake_call):
            with self.assertRaises(HTTPException) as caught:
                await service_dispatch.ensure_ready('asr', base_url=ASR_URL)
        self.assertEqual(caught.exception.status_code, 504)
        self.assertIn('启动超时', caught.exception.detail)

    async def test_ensure_ready_degrades_when_unconfigured_or_mcp_unreachable(self):
        async def exploding_call(self, base_name, arguments, *, timeout=10.0):
            raise AssertionError('MCP should not be called')

        # Unconfigured token → no MCP call.
        await Config.upsert({service_dispatch.MCP_TOKEN_KEY: ''})
        service_dispatch.invalidate_cache()
        with patch.object(service_dispatch.MCPHub, 'call_tool', exploding_call):
            await service_dispatch.ensure_ready('embedding', base_url=EMBEDDING_URL)

        # Unreachable MCP → degrade silently and allow the request through.
        await Config.upsert({service_dispatch.MCP_TOKEN_KEY: 'test-hub-token'})
        service_dispatch.invalidate_cache()

        async def unreachable_call(self, base_name, arguments, *, timeout=10.0):
            raise service_dispatch.McpError('MCP 服务不可达（ClientConnectorError）')

        with patch.object(service_dispatch.MCPHub, 'call_tool', unreachable_call):
            await service_dispatch.ensure_ready('embedding', base_url=EMBEDDING_URL)

        # Different base_url does not match the registered service.
        service_dispatch.invalidate_cache()
        with patch.object(service_dispatch.MCPHub, 'call_tool', exploding_call):
            await service_dispatch.ensure_ready('embedding', base_url='http://other-host:9999/v1')

    async def test_ensure_ready_ignores_mismatched_base_url_and_supports_kind(self):
        calls = []

        async def fake_call(self, base_name, arguments, *, timeout=10.0):
            calls.append((base_name, arguments))
            return ready_state('embedding')

        service_dispatch.invalidate_cache()
        with patch.object(service_dispatch.MCPHub, 'call_tool', fake_call):
            await service_dispatch.ensure_ready('embedding', base_url=ASR_URL)
        self.assertEqual(calls, [])

        with patch.object(service_dispatch.MCPHub, 'call_tool', fake_call):
            await service_dispatch.ensure_ready('embedding', base_url=EMBEDDING_URL)
        self.assertEqual(calls, [('model_status', {'model': 'embedding'})])

    async def test_retrieval_embeddings_calls_ensure_ready_before_request(self):
        ensure = AsyncMock(return_value=None)
        generate = AsyncMock(return_value=[[0.1, 0.2]])
        with (
            patch.object(service_dispatch, 'ensure_ready', ensure),
            patch.object(retrieval_utils, 'agenerate_openai_batch_embeddings', generate),
        ):
            result = await retrieval_utils.generate_embeddings(
                engine='openai', model='text-embedding-test', text='hello', url=EMBEDDING_URL, key='k'
            )
        self.assertEqual(result, [0.1, 0.2])
        ensure.assert_awaited_once_with('embedding', base_url=EMBEDDING_URL)
        generate.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
