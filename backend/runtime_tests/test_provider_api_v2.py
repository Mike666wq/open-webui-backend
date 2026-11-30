"""Provider template catalog and curated whitelist endpoints."""

import errno
import socket
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import httpx
from aiohttp import web
from aiohttp.client_reqrep import ConnectionKey
from aiohttp.test_utils import TestServer
from fastapi import FastAPI, HTTPException
from open_webui.internal.db import get_async_db_context
from open_webui.models.provider_connections import (
    ProviderConnection,
    ProviderModel,
    new_provider_connection,
)
from open_webui.routers import providers as api
from open_webui.utils import provider_http, providers
from open_webui.utils.auth import get_admin_user, get_verified_user
from sqlalchemy import delete


class ProviderApiV2Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.user = SimpleNamespace(id='api-owner', role='admin')
        self.connection = new_provider_connection(
            provider_id='deepseek',
            name='Synthetic',
            auth_type='api_key',
            owner_id=self.user.id,
            visibility='private',
            config={'_registry_version': 2},
            credential=providers.encrypt_credential('synthetic'),
            status='connected',
            models=[],
            is_active=True,
            protocol='openai-compatible',
            provider_template='deepseek',
        )
        async with get_async_db_context() as db:
            await db.execute(delete(ProviderConnection).where(ProviderConnection.owner_id == self.user.id))
            await db.execute(delete(ProviderModel).where(ProviderModel.connection_id == self.connection.id))
            db.add(self.connection)
            await db.commit()
        self.app = FastAPI()
        self.app.include_router(api.router, prefix='/providers')
        self.app.dependency_overrides[get_verified_user] = lambda: self.user
        self.app.dependency_overrides[get_admin_user] = lambda: self.user
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url='http://fixture')
        self.addAsyncCleanup(self.client.aclose)
        self.request_json = providers._request_json
        self.remote = patch.object(
            providers,
            '_request_json',
            new=AsyncMock(return_value={'data': [{'id': 'deepseek-chat'}, {'id': 'deepseek-reasoner'}]}),
        )
        self.mock = self.remote.start()
        self.addCleanup(self.remote.stop)

    async def test_catalog_lists_the_templates_by_group(self):
        response = await self.client.get('/providers')
        payload = response.json()
        self.assertEqual(payload['object'], 'list')
        ids = {entry['id'] for entry in payload['data']}
        for expected in ('openai', 'chatgpt', 'minimax', 'deepseek', 'siliconflow', 'bailian', 'custom'):
            self.assertIn(expected, ids)
        self.assertEqual([group['id'] for group in payload['groups']], ['official', 'cn', 'gateway', 'other'])
        minimax = next(entry for entry in payload['data'] if entry['id'] == 'minimax')
        self.assertEqual(minimax['protocol'], 'openai-compatible')
        self.assertEqual(minimax['group'], 'cn')
        self.assertTrue(minimax['supported'])

    async def test_unsupported_templates_are_listed_but_refused(self):
        payload = (await self.client.get('/providers')).json()
        anthropic = next(entry for entry in payload['data'] if entry['id'] == 'anthropic')
        self.assertFalse(anthropic['supported'])
        self.assertTrue(anthropic['unsupported_reason'])
        response = await self.client.post(
            '/providers/connections',
            json={'provider_template': 'anthropic', 'name': 'Anthropic', 'api_key': 'sk-test'},
        )
        self.assertEqual(response.status_code, 400)

    async def test_unknown_template_is_refused(self):
        response = await self.client.post(
            '/providers/connections',
            json={'provider_template': 'not-a-provider', 'name': 'Nope', 'api_key': 'sk-test'},
        )
        self.assertEqual(response.status_code, 400)

    async def test_fetch_returns_candidates_without_touching_the_whitelist(self):
        response = await self.client.post(f'/providers/connections/{self.connection.id}/models/fetch')
        payload = response.json()
        self.assertEqual(payload['error'], None)
        self.assertEqual(
            sorted(candidate['upstream_id'] for candidate in payload['candidates']),
            ['deepseek-chat', 'deepseek-reasoner'],
        )
        listed = (await self.client.get(f'/providers/connections/{self.connection.id}/models')).json()
        self.assertEqual(listed['data'], [])

    async def test_fetch_reports_the_failure_with_its_category(self):
        self.mock.side_effect = providers.provider_http_error(401)
        response = await self.client.post(f'/providers/connections/{self.connection.id}/models/fetch')
        payload = response.json()
        self.assertEqual(payload['candidates'], [])
        self.assertEqual(payload['error']['category'], 'authentication')
        self.assertEqual(payload['error']['status'], 401)

    async def test_a_failed_verification_keeps_the_taxonomy_in_the_response(self):
        """A2: the browser needs the stage, the reason and the action."""
        self.mock.side_effect = providers.provider_http_error(403, stage='catalog')
        response = await self.client.post(
            f'/providers/connections/{self.connection.id}/verify',
        )
        payload = response.json()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(payload['error']['category'], 'authentication')
        self.assertEqual(payload['error']['reason'], 'insufficient_permissions')
        self.assertEqual(payload['error']['suggested_action'], 'check_permissions')
        self.assertEqual(payload['error']['stage'], 'catalog')
        self.assertTrue(payload['detail'])

    async def test_the_wizard_verification_keeps_the_taxonomy_in_the_response(self):
        """The add-provider wizard needs the same fields as the saved connection."""
        self.mock.side_effect = providers.provider_http_error(403, stage='catalog')
        response = await self.client.post(
            '/providers/connections/verify',
            json={
                'provider_template': 'deepseek',
                'name': 'Synthetic',
                'auth_type': 'api_key',
                'api_key': 'synthetic-key',
                'config': {'base_url': 'https://api.deepseek.com/v1'},
            },
        )
        payload = response.json()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(payload['error']['category'], 'authentication')
        self.assertEqual(payload['error']['reason'], 'insufficient_permissions')
        self.assertEqual(payload['error']['suggested_action'], 'check_permissions')

    async def test_wizard_checks_shared_catalog_once_and_reports_its_scope(self):
        response = await self.client.post(
            '/providers/connections/verify',
            json={'provider_template': 'openai', 'name': 'Synthetic', 'api_key': 'sk-test'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body['ok'])
        self.assertEqual(body['status'], 'connected')
        self.assertEqual([m['upstream_id'] for m in body['models']], ['deepseek-chat', 'deepseek-reasoner'])
        self.assertEqual(body['services']['transcription'], {'status': 'connected', 'scope': 'catalog'})
        self.mock.assert_awaited_once()

    async def test_catalog_failures_have_specific_safe_diagnostics(self):
        form = {'provider_template': 'openai', 'name': 'Synthetic', 'api_key': 'sk-test'}
        cases = [
            (providers.ProviderRequestError('upstream', 404, upstream_status=404), None, 'catalog_unsupported', 404),
            (providers.ProviderRequestError('upstream', 405, upstream_status=405), None, 'catalog_unsupported', 405),
            (
                providers.ProviderRequestError('provider_network', 502, reason='invalid_response'),
                None, 'catalog_malformed', None,
            ),
            (None, {'error': 'private-upstream-body'}, 'catalog_malformed', None),
            (None, {'data': [{'id': ''}]}, 'catalog_malformed', None),
            (None, {'data': []}, 'catalog_empty', None),
        ]
        for failure, payload, reason, upstream_status in cases:
            with self.subTest(reason=reason, upstream_status=upstream_status):
                with patch.object(
                    providers, 'provider_request_json', new=AsyncMock(side_effect=failure, return_value=payload)
                ) as remote:
                    with patch.object(providers, '_request_json', wraps=self.request_json):
                        response = await self.client.post('/providers/connections/verify', json=form)
                self.assertEqual(response.status_code, 502, response.text)
                self.assertNotIn('private-upstream-body', response.text)
                self.assertNotIn(form['api_key'], response.text)
                body = response.json()
                self.assertFalse(body['ok'])
                self.assertEqual(body['status'], 'failed')
                self.assertEqual(body['models'], [])
                error = body['services']['chat']['error']
                self.assertEqual(body['error'], error)
                self.assertEqual(body['services']['transcription']['error'], error)
                self.assertEqual(error['stage'], 'catalog')
                self.assertEqual(error['reason'], reason)
                self.assertEqual(error['upstream_status'], upstream_status)
                self.assertFalse(error['retryable'])
                self.assertEqual(body['detail'], error['hint'])
                remote.assert_awaited_once()

    async def test_media_only_uses_head_on_the_resolved_endpoint(self):
        received = []

        async def media(request):
            received.append((request.method, request.path, dict(request.headers), await request.read()))
            status = 405 if request.path.endswith('/audio/transcriptions') else 307
            return web.Response(status=status, headers={'Location': '/redirected'})

        app = web.Application()
        app.router.add_route('*', '/{tail:.*}', media)
        async with TestServer(app) as server:
            origin = str(server.make_url('/')).rstrip('/')
            form = {
                'provider_template': 'openai',
                'name': 'Synthetic',
                'api_key': 'sk-test',
                'config': {
                    'base_url': f'{origin}/v1',
                    'custom_headers': {'Cookie': 'private-cookie', 'X-API-Key': 'private-header'},
                    'services': {
                        'transcription': {'enabled': True},
                        'speech': {'enabled': True, 'endpoint': {'kind': 'endpoint_url', 'url': f'{origin}/tts'}},
                    },
                },
            }
            with patch.dict('os.environ', {'APP_ALLOWED_PRIVATE_ORIGINS': '', 'PROVIDER_ALLOWED_IP_RANGES': ''}):
                blocked = await self.client.post('/providers/connections/verify', json=form)
            self.assertEqual(blocked.status_code, 502, blocked.text)
            self.assertEqual(blocked.json()['error']['reason'], 'address_blocked')
            self.assertEqual(received, [])
            with patch.dict('os.environ', {'APP_ALLOWED_PRIVATE_ORIGINS': origin}):
                response = await self.client.post('/providers/connections/verify', json=form)

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body['ok'])
        self.assertEqual((body['status'], body['scope'], body['models']), ('reachable', 'reachability', []))
        for purpose in ('transcription', 'speech'):
            self.assertEqual(body['services'][purpose], {'status': 'reachable', 'scope': 'reachability'})
        self.assertEqual([(method, path) for method, path, _, _ in received], [
            ('HEAD', '/v1/audio/transcriptions'), ('HEAD', '/tts'),
        ])
        for _, _, headers, raw in received:
            self.assertTrue({'authorization', 'cookie', 'x-api-key'}.isdisjoint(key.lower() for key in headers))
            self.assertEqual(raw, b'')
        self.mock.assert_not_awaited()

    async def test_media_only_reports_structured_transport_failures(self):
        host = 'media.example.com'
        key = ConnectionKey(
            host, 443, is_ssl=True, ssl=None, proxy=None, proxy_auth=None,
            proxy_headers_hash=None, server_hostname=None,
        )
        form = {
            'provider_template': 'openai', 'name': 'Synthetic', 'api_key': 'sk-test',
            'config': {'base_url': f'https://{host}/v1', 'services': {'transcription': {'enabled': True}}},
        }
        cases = (
            (aiohttp.ClientConnectorError(key, OSError(errno.ECONNREFUSED, 'refused')),
             'connection_refused', '目标端口拒绝连接'),
            (aiohttp.ClientConnectorDNSError(key, socket.gaierror(socket.EAI_NONAME, 'missing')),
             'dns_failure', '无法解析'),
            (TimeoutError(), 'timeout', '超时'),
        )
        for failure, reason, hint in cases:
            with self.subTest(reason=reason), patch.object(provider_http.ProviderTCPConnector, 'connect',
                                                          side_effect=failure):
                response = await self.client.post('/providers/connections/verify', json=form)
                self.assertEqual(response.status_code, 502, response.text)
                body = response.json()
                self.assertFalse(body['ok'])
                self.assertEqual((body['status'], body['scope']), ('failed', 'reachability'))
                error = body['error']
                self.assertEqual(body['services']['transcription'], {
                    'status': 'failed', 'scope': 'reachability', 'error': error,
                })
                self.assertEqual(error['category'], 'connection')
                self.assertEqual(error['stage'], 'reachability')
                self.assertEqual(error['reason'], reason)
                self.assertIn(hint, error['hint'])
        self.mock.assert_not_awaited()

    async def test_mixed_draft_checks_a_media_endpoint_without_a_catalog(self):
        endpoint = 'https://media.example.com/transcribe'
        form = {
            'provider_template': 'openai', 'name': 'Synthetic', 'api_key': 'sk-test',
            'config': {'services': {
                'chat': {'enabled': True},
                'transcription': {'enabled': True, 'endpoint': {'kind': 'endpoint_url', 'url': endpoint}},
            }},
        }
        with patch.object(api, 'probe_provider_endpoint', new_callable=AsyncMock) as probe:
            response = await self.client.post('/providers/connections/verify', json=form)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body['status'], body['scope']), ('connected', 'catalog'))
        self.assertEqual(body['services']['transcription'], {'status': 'reachable', 'scope': 'reachability'})
        self.mock.assert_awaited_once()
        probe.assert_awaited_once_with(endpoint)

    async def test_mixed_draft_checks_chat_catalog_without_probing_media_presets(self):
        form = {
            'provider_template': 'minimax', 'name': 'Synthetic', 'api_key': 'sk-test',
            'config': {'services': {'chat': {'enabled': True}, 'transcription': {'enabled': True}}},
        }
        with patch.object(api, 'probe_provider_endpoint', new_callable=AsyncMock) as probe:
            response = await self.client.post('/providers/connections/verify', json=form)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body['status'], body['scope']), ('connected', 'catalog'))
        self.assertEqual(body['services']['transcription']['status'], 'not_applicable')
        self.assertEqual([m['upstream_id'] for m in body['services']['transcription']['models']], ['asr-1.0'])
        self.mock.assert_awaited_once()
        probe.assert_not_awaited()

    async def test_media_only_preset_and_manual_models_still_skip_remote_catalog(self):
        for template, adapter, selections in (
            ('minimax', 'minimax-transcription', []),
            ('openai', 'openai-transcription', [
                {'upstream_id': 'manual-asr', 'uses': {'transcription': 'openai-transcription'}, 'source': 'manual'},
            ]),
        ):
            with self.subTest(template=template):
                form = {
                    'provider_template': template,
                    'name': 'Synthetic',
                    'api_key': 'sk-test',
                    'config': {'services': {'transcription': {'enabled': True, 'adapter': adapter}}},
                    'model_selections': selections,
                }
                with patch.object(api, 'probe_provider_endpoint', new_callable=AsyncMock) as probe:
                    response = await self.client.post('/providers/connections/verify', json=form)
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertTrue(body['ok'])
                self.assertEqual(body['status'], 'reachable')
                self.assertEqual(body['services']['transcription'], {'status': 'reachable', 'scope': 'reachability'})
                probe.assert_awaited_once()
                saved = await self.client.post('/providers/connections', json=form)
                self.assertEqual(saved.status_code, 200, saved.text)
                if template == 'minimax':
                    fetched = await self.client.post(f"/providers/connections/{saved.json()['id']}/models/fetch")
                    self.assertEqual(fetched.status_code, 200, fetched.text)
                    self.assertEqual(fetched.json()['status'], 'not_applicable')
                    self.assertEqual([model['upstream_id'] for model in fetched.json()['candidates']], ['asr-1.0'])
        self.mock.assert_not_awaited()

    async def test_saved_transcription_catalog_failure_preserves_manual_candidates(self):
        form = {
            'provider_template': 'openai',
            'name': 'Synthetic',
            'api_key': 'sk-test',
            'config': {'model_ids': ['manual-asr'], 'services': {'transcription': {'enabled': True}}},
        }
        saved = await self.client.post('/providers/connections', json=form)
        self.assertEqual(saved.status_code, 200, saved.text)
        connection_id = saved.json()['id']
        self.mock.return_value = {'data': []}
        response = await self.client.post(f'/providers/connections/{connection_id}/models/fetch')
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['status'], 'manual')
        self.assertEqual(body['error']['reason'], 'catalog_empty')
        self.assertEqual([model['upstream_id'] for model in body['candidates']], ['manual-asr'])
        async with get_async_db_context() as db:
            connection = await db.get(ProviderConnection, connection_id)
            snapshot = await providers.catalog_snapshot(connection, self.user.id, db)
            self.assertEqual(connection.status, 'configured')
            self.assertEqual(snapshot['error']['reason'], 'catalog_empty')
        self.mock.assert_awaited_once()

    async def test_saved_http_transcription_catalog_keeps_network_diagnostics_and_manual_selection(self):
        url = 'http://provider.example/v1'
        saved = await self.client.post('/providers/connections', json={
            'provider_template': 'openai',
            'name': 'Synthetic',
            'api_key': 'sk-test',
            'config': {'base_url': url, 'services': {'transcription': {'enabled': True}}},
            'model_selections': [{
                'upstream_id': 'manual-asr',
                'display_name': 'Manual ASR',
                'uses': {'transcription': 'openai-transcription'},
                'source': 'manual',
            }],
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        connection_id = saved.json()['id']
        failure = providers.ProviderRequestError('connection', 502, reason='timeout', detail='private-upstream-body')
        with (
            patch.object(providers, '_request_json', wraps=self.request_json),
            patch.object(providers, 'provider_request_json', side_effect=failure) as remote,
        ):
            response = await self.client.post(f'/providers/connections/{connection_id}/models/fetch')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('private-upstream-body', response.text)
        self.assertNotIn('sk-test', response.text)
        body = response.json()
        self.assertEqual(body['status'], 'manual')
        self.assertEqual(body['error']['category'], 'connection')
        self.assertEqual(body['error']['reason'], 'timeout')
        self.assertEqual(body['error']['stage'], 'catalog')
        self.assertEqual(body['candidates'][0]['display_name'], 'Manual ASR')
        remote.assert_awaited_once()
        self.assertEqual(remote.await_args.args, (f'{url}/models',))
        self.assertEqual(remote.await_args.kwargs['method'], 'GET')

    async def test_a_validation_failure_is_not_dressed_up_as_a_provider_error(self):
        response = await self.client.post(
            '/providers/connections/verify',
            json={'provider_template': 'deepseek', 'name': 'Synthetic'},
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('error', response.json())

    async def test_added_models_become_the_whitelist(self):
        await self.client.post(f'/providers/connections/{self.connection.id}/models/fetch')
        response = await self.client.post(
            f'/providers/connections/{self.connection.id}/models',
            json={'upstream_ids': ['deepseek-chat']},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['added'], ['deepseek-chat'])
        listed = (await self.client.get(f'/providers/connections/{self.connection.id}/models')).json()
        self.assertEqual([model['upstream_id'] for model in listed['data']], ['deepseek-chat'])
        self.assertEqual(listed['data'][0]['uses'], {'chat': 'openai-chat'})

    async def test_a_model_can_be_renamed_and_switched_off(self):
        await self.client.post(
            f'/providers/connections/{self.connection.id}/models',
            json={'upstream_ids': ['deepseek-chat']},
        )
        response = await self.client.put(
            f'/providers/connections/{self.connection.id}/models/deepseek-chat',
            json={'display_name': 'DeepSeek Chat', 'enabled': False},
        )
        self.assertEqual(response.status_code, 200)
        listed = (await self.client.get(f'/providers/connections/{self.connection.id}/models')).json()
        self.assertEqual(listed['data'][0]['name'], 'DeepSeek Chat')
        self.assertFalse(listed['data'][0]['enabled'])

    async def test_a_model_can_be_removed_from_the_whitelist(self):
        await self.client.post(
            f'/providers/connections/{self.connection.id}/models',
            json={'upstream_ids': ['deepseek-chat']},
        )
        response = await self.client.delete(f'/providers/connections/{self.connection.id}/models/deepseek-chat')
        self.assertEqual(response.status_code, 200)
        listed = (await self.client.get(f'/providers/connections/{self.connection.id}/models')).json()
        self.assertEqual(listed['data'], [])

    async def test_updating_an_unknown_model_is_rejected(self):
        response = await self.client.put(
            f'/providers/connections/{self.connection.id}/models/not-added',
            json={'enabled': False},
        )
        self.assertEqual(response.status_code, 404)

    async def test_the_provider_switch_hides_and_restores_the_models(self):
        await self.client.post(
            f'/providers/connections/{self.connection.id}/models',
            json={'upstream_ids': ['deepseek-chat']},
        )
        response = await self.client.put(
            f'/providers/connections/{self.connection.id}/enabled', json={'enabled': False}
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['is_enabled'])
        self.assertEqual((await self.client.get('/providers/models')).json()['data'], [])

        response = await self.client.put(f'/providers/connections/{self.connection.id}/enabled', json={'enabled': True})
        self.assertTrue(response.json()['is_enabled'])
        listed = (await self.client.get('/providers/models')).json()['data']
        self.assertEqual([model['upstream_id'] for model in listed], ['deepseek-chat'])

    async def test_a_cached_catalog_authentication_error_does_not_take_the_models_offline(self):
        """A3: the catalog and the inference path fail for different reasons."""
        await self.client.post(
            f'/providers/connections/{self.connection.id}/models',
            json={'upstream_ids': ['deepseek-chat']},
        )
        async with get_async_db_context() as db:
            stored = await db.get(ProviderConnection, self.connection.id)
            await providers.write_snapshot(
                stored,
                self.user.id,
                {
                    'fingerprint': providers.catalog_fingerprint(stored),
                    'models': [],
                    'error': {
                        'category': 'authentication',
                        'status': 401,
                        'http_status': 401,
                        'upstream_status': 401,
                        'retryable': False,
                        'at': 0,
                        'hint': '厂商拒绝了当前凭据',
                        'reason': 'invalid_credentials',
                        'suggested_action': 'replace_key',
                    },
                    'updated_at': 0,
                    'generation': 'stale-generation',
                },
                db,
            )
            await db.commit()

        listed = (await self.client.get('/providers/models')).json()['data']
        self.assertEqual([model['upstream_id'] for model in listed], ['deepseek-chat'])

    async def test_the_real_request_still_authenticates_after_a_catalog_error(self):
        """A3: the cached error must not switch the authentication check off."""
        await self.client.post(
            f'/providers/connections/{self.connection.id}/models',
            json={'upstream_ids': ['deepseek-chat']},
        )
        model_id = providers.stable_model_id(self.connection.id, 'deepseek-chat')
        upstream = SimpleNamespace(status=401, release=lambda: None)
        session = SimpleNamespace(close=AsyncMock())
        with patch.object(
            providers, '_post_provider_request', new=AsyncMock(return_value=(upstream, session))
        ):
            with self.assertRaises(HTTPException) as ctx:
                await providers.provider_chat_completion(
                    model_id, {'messages': [{'role': 'user', 'content': 'hi'}]}, self.user
                )
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(ctx.exception.provider_category, 'authentication')
        self.assertEqual(ctx.exception.provider_suggested_action, 'replace_key')

    async def test_a_disabled_model_stays_rejected_after_a_catalog_error(self):
        """A3: disabling a model still wins over a stale catalog error."""
        await self.client.post(
            f'/providers/connections/{self.connection.id}/models',
            json={'upstream_ids': ['deepseek-chat']},
        )
        await self.client.put(
            f'/providers/connections/{self.connection.id}/models/deepseek-chat',
            json={'enabled': False},
        )
        listed = (await self.client.get('/providers/models')).json()['data']
        self.assertEqual(listed, [])

    async def test_a_failed_fetch_keeps_the_curated_whitelist_untouched(self):
        """A4: a catalog failure must not rename, re-purpose or disable a model."""
        await self.client.post(
            f'/providers/connections/{self.connection.id}/models',
            json={'upstream_ids': ['deepseek-chat']},
        )
        await self.client.put(
            f'/providers/connections/{self.connection.id}/models/deepseek-chat',
            json={'display_name': 'DeepSeek Chat', 'uses': {'chat': 'openai-chat'}, 'enabled': False},
        )
        before = (await self.client.get(f'/providers/connections/{self.connection.id}/models')).json()['data']

        self.mock.side_effect = RuntimeError('upstream is unreachable')
        response = await self.client.post(f'/providers/connections/{self.connection.id}/models/fetch')
        # The failure is reported in the payload; the endpoint itself still answers.
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.json()['error'])
        self.assertEqual(response.json()['candidates'], [])
        self.mock.side_effect = None

        after = (await self.client.get(f'/providers/connections/{self.connection.id}/models')).json()['data']
        self.assertEqual(after, before)
        self.assertEqual(after[0]['id'], f'provider:{self.connection.id}:deepseek-chat')
        self.assertEqual(after[0]['name'], 'DeepSeek Chat')
        self.assertEqual(after[0]['uses'], {'chat': 'openai-chat'})
        self.assertFalse(after[0]['enabled'])

    async def test_editing_the_credential_keeps_the_models_of_an_unmigrated_connection(self):
        """A legacy connection must still be able to move its models into the whitelist."""
        legacy = new_provider_connection(
            provider_id='deepseek',
            name='Legacy',
            auth_type='api_key',
            owner_id=self.user.id,
            visibility='private',
            config={},
            credential=providers.encrypt_credential('synthetic'),
            status='configured',
            models=[{'id': 'legacy-model', 'upstream_id': 'legacy-model', 'name': 'Legacy model'}],
            is_active=True,
            protocol='openai-compatible',
            provider_template='deepseek',
        )
        async with get_async_db_context() as db:
            db.add(legacy)
            await db.commit()
        response = await self.client.patch(
            f'/providers/connections/{legacy.id}',
            json={'api_key': 'rotated'},
        )
        self.assertEqual(response.status_code, 200)
        async with get_async_db_context() as db:
            stored = await db.get(ProviderConnection, legacy.id)
            self.assertEqual([model['upstream_id'] for model in stored.models], ['legacy-model'])
        listed = (await self.client.get(f'/providers/connections/{legacy.id}/models')).json()
        self.assertEqual([model['upstream_id'] for model in listed['data']], ['legacy-model'])

    async def test_editing_the_credential_keeps_the_curated_whitelist(self):
        await self.client.post(
            f'/providers/connections/{self.connection.id}/models',
            json={'upstream_ids': ['deepseek-chat']},
        )
        response = await self.client.patch(
            f'/providers/connections/{self.connection.id}',
            json={'api_key': 'rotated'},
        )
        self.assertEqual(response.status_code, 200)
        listed = (await self.client.get(f'/providers/connections/{self.connection.id}/models')).json()
        self.assertEqual([model['upstream_id'] for model in listed['data']], ['deepseek-chat'])
