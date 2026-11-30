"""Exercise ASR gateway controls and transcription through the mounted app."""

import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import httpx
from aiohttp import web
from fastapi import HTTPException
from open_webui.main import app
from open_webui.routers import asr_gateway, audio
from open_webui.utils.auth import get_current_user
from open_webui.utils.recordings import ExistingASRAdapter


class AsrGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.admin = SimpleNamespace(id='asr-admin', role='admin')
        # Use the actual auth chain for anonymous requests and override authentication for signed-in cases.
        overrides = patch.dict(app.dependency_overrides, clear=True)
        overrides.start()
        self.addCleanup(overrides.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)
        env = patch.dict(os.environ, {'ASR_CONTROLLER_URL': '', 'ASR_CONTROLLER_TOKEN': ''})
        env.start()
        self.addCleanup(env.stop)
        self.calls = []
        self.status = 200
        self.payload = {'state': 'running', 'healthy': True, 'since': 1700000000.5}
        self.raw_body = None

    def sign_in(self, user):
        app.dependency_overrides[get_current_user] = lambda: user

    async def serve_controller(self):
        async def controller(request):
            self.calls.append((request.method, request.path, request.headers.get('Authorization')))
            if self.raw_body is not None:
                return web.Response(status=self.status, body=self.raw_body)
            return web.json_response(self.payload, status=self.status, headers={'Location': '/unexpected'})

        controller_app = web.Application()
        controller_app.router.add_route('*', '/{tail:.*}', controller)
        runner = web.AppRunner(controller_app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        host, port = runner.addresses[0]
        os.environ['ASR_CONTROLLER_URL'] = f'http://{host}:{port}/controller/'
        os.environ['ASR_CONTROLLER_TOKEN'] = 'controller-test-token'

    async def test_admin_only_and_unconfigured_contract(self):
        paths = [('GET', 'status'), ('POST', 'start'), ('POST', 'stop')]
        for method, endpoint in paths:
            anonymous = await self.client.request(method, f'/api/v1/asr/{endpoint}')
            self.assertEqual((anonymous.status_code, anonymous.json()), (401, {'detail': 'Not authenticated'}))
        self.sign_in(SimpleNamespace(id='asr-user', role='user'))
        for method, endpoint in paths:
            denied = await self.client.request(method, f'/api/v1/asr/{endpoint}')
            self.assertEqual(denied.status_code, 403)
        self.sign_in(self.admin)
        for partial in ({}, {'ASR_CONTROLLER_URL': 'http://controller.invalid'}, {'ASR_CONTROLLER_TOKEN': 'token'}):
            with patch.dict(os.environ, partial):
                response = await self.client.get('/api/v1/asr/status')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json(), {'configured': False, 'state': 'unknown', 'healthy': False, 'since': None}
                )
                for endpoint in ('start', 'stop'):
                    result = await self.client.post(f'/api/v1/asr/{endpoint}')
                    self.assertEqual(result.status_code, 503)

    async def test_controller_methods_deadlines_proxy_and_redirect(self):
        self.sign_in(self.admin)
        await self.serve_controller()
        self.payload.update(configured=False, extra='never returned')
        expected = {'configured': True, 'state': 'running', 'healthy': True, 'since': 1700000000.5}
        with (
            patch.dict(os.environ, {'HTTP_PROXY': 'http://127.0.0.1:1', 'NO_PROXY': ''}),
            patch.object(asr_gateway.aiohttp, 'ClientSession', wraps=aiohttp.ClientSession) as sessions,
        ):
            for method, endpoint in [('GET', 'status'), ('POST', 'start'), ('POST', 'stop')]:
                response = await self.client.request(method, f'/api/v1/asr/{endpoint}')
                self.assertEqual((response.status_code, response.json()), (200, expected))
            self.assertEqual([call.kwargs['timeout'].total for call in sessions.call_args_list], [5, 70, 70])
            self.assertTrue(all(call.kwargs['trust_env'] is False for call in sessions.call_args_list))
            self.status = 307
            response = await self.client.post('/api/v1/asr/start')
            self.assertEqual(response.status_code, 502)
        self.assertEqual(
            self.calls,
            [
                (method, f'/controller/{endpoint}', 'Bearer controller-test-token')
                for method, endpoint in (('GET', 'status'), ('POST', 'start'), ('POST', 'stop'), ('POST', 'start'))
            ],
        )

    async def test_start_preserves_controller_504_and_chinese_detail(self):
        self.sign_in(self.admin)
        await self.serve_controller()
        self.status = 504
        self.payload = {'state': 'starting', 'detail': '服务仍在启动中，请稍后查询。'}
        response = await self.client.post('/api/v1/asr/start')
        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.json(), self.payload)
        self.raw_body = b'not JSON'
        response = await self.client.post('/api/v1/asr/start')
        self.assertEqual(response.status_code, 504)
        self.assertIn('启动中', response.json()['detail'])

    async def test_controller_rejects_invalid_shapes_and_oversized_body(self):
        self.sign_in(self.admin)
        await self.serve_controller()
        for body in (
            b'[]',
            b'{"state":"running","healthy":"false","since":null}',
            b'{"state":3,"healthy":true,"since":null}',
            b'{"state":"running","healthy":true,"since":false}',
            b'{"state":"running","healthy":true,"since":NaN}',
            b'{"state":"running","healthy":true}',
            b'{"state":"running","healthy":true,"since":null}' + b' ' * 4096,
        ):
            with self.subTest(body=body[:80]):
                self.raw_body = body
                response = await self.client.get('/api/v1/asr/status')
                self.assertEqual(response.status_code, 502)

    @asynccontextmanager
    async def transcription_setup(self, base_url='http://macmini-asr:8978/v1', *, engine='openai'):
        self.sign_in(self.admin)
        config = {'audio.stt.engine': engine, 'audio.stt.openai.api_base_url': base_url}

        async def get_config(key, default=None):
            return config.get(key, default)

        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(audio, 'CACHE_DIR', Path(root)),
            patch.object(audio, 'BYPASS_PYDUB_PREPROCESSING', True),
            patch.object(audio.Config, 'get', side_effect=get_config),
            patch.object(audio, 'publish_event', new_callable=AsyncMock),
        ):
            yield

    async def upload_audio(self):
        return await self.client.post(
            '/api/v1/audio/transcriptions', files={'file': ('voice.wav', b'RIFF', 'audio/wav')}
        )

    async def test_stopped_gateway_returns_409_without_contacting_stt_or_starting(self):
        await self.serve_controller()
        self.payload = {'state': 'stopped', 'healthy': False, 'since': None}
        async with self.transcription_setup():
            with (
                patch.object(audio, 'media_http_session') as upstream,
                patch.object(asr_gateway.aiohttp, 'ClientSession', wraps=aiohttp.ClientSession) as sessions,
            ):
                response = await self.upload_audio()
            self.assertEqual(response.status_code, 409)
            self.assertIn('已停止', response.json()['detail'])
            upstream.assert_not_called()
            self.assertEqual(sessions.call_args.kwargs['timeout'].total, 2)
            self.assertEqual(self.calls, [('GET', '/controller/status', 'Bearer controller-test-token')])

    async def test_controller_failure_or_absence_falls_back_to_transcription(self):
        for configured in (True, False):
            if configured:
                await self.serve_controller()
            else:
                os.environ['ASR_CONTROLLER_TOKEN'] = ''
            self.status = 503
            self.calls.clear()
            result = SimpleNamespace(status=200, read=AsyncMock(), raise_for_status=Mock())
            result.json = AsyncMock(return_value={'text': 'transcript'})
            session = SimpleNamespace(post=AsyncMock(return_value=result))

            @asynccontextmanager
            async def upstream(_connection):
                yield session

            async with self.transcription_setup():
                with patch.object(audio, 'media_http_session', upstream):
                    response = await self.upload_audio()
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()['text'], 'transcript')
                    self.assertEqual(len(self.calls), int(configured))
                    self.assertEqual(
                        session.post.call_args.kwargs['url'], 'http://macmini-asr:8978/v1/audio/transcriptions'
                    )
                    session.post.side_effect = aiohttp.ServerDisconnectedError()
                    response = await self.upload_audio()
                    self.assertEqual(response.status_code, 502)
                    self.assertIn('语音转写服务暂不可用', response.json()['detail'])

    async def test_other_origins_and_selected_providers_skip_controller(self):
        await self.serve_controller()
        self.payload = {'state': 'stopped', 'healthy': False, 'since': None}
        for base_url in (
            'http://macmini-asr:8979/v1',
            'https://macmini-asr/v1',
            'http://macmini-asr.example:8978/v1',
            'http://macmini-asr:8978@other:8978/v1',
        ):
            async with self.transcription_setup(base_url):
                with patch.object(audio, 'media_http_session', side_effect=TimeoutError):
                    response = await self.upload_audio()
                self.assertEqual(response.status_code, 504)
                self.assertIn('may have been charged', response.json()['detail'])
        provider = SimpleNamespace(id='asr-provider', provider_id='openai')
        resolved = SimpleNamespace(connection=provider, model_metadata={})
        resolve = AsyncMock(return_value=resolved)
        job = SimpleNamespace(data={'language': None, 'config': {'model_ref': 'asr-provider:asr'}})
        for engine in ('provider', 'openai'):
            async with self.transcription_setup(engine=engine):
                with (
                    patch.object(audio, 'resolve_configured_media', resolve),
                    patch.object(audio, 'resolve_media_model', resolve),
                    patch.object(audio, 'get_media_api_connection', return_value=(provider, 'saved-key')),
                    patch.object(audio, 'provider_base_url', return_value='http://macmini-asr:8978/v1'),
                    patch.object(audio, 'media_http_session', side_effect=TimeoutError),
                ):
                    if engine == 'provider':
                        response = await self.upload_audio()
                        self.assertEqual(response.status_code, 504)
                    else:
                        with self.assertRaises(HTTPException) as error:
                            await ExistingASRAdapter().transcribe(None, 'voice.wav', job, self.admin)
                        self.assertEqual(error.exception.status_code, 504)
        self.assertEqual(resolve.await_count, 2)
        self.assertEqual(self.calls, [])
