#!/usr/bin/env python3
"""Repeatable local baseline for chat-path latency stages.

Everything runs in one process against a disposable SQLite database and a
loopback synthetic OpenAI-compatible upstream. Requests go through the real
``POST /api/chat/completions`` endpoint (saved chat + session id, so the
fan-out task and the streaming middleware are exercised) and the instrumentation
in ``utils/chat_latency.py``.

The synthetic model emits reasoning deltas before visible answer deltas, so the
independent ``first_reasoning`` / ``first_content`` marks can be verified.

No real credentials, production database or deployment are used; nothing is
written outside the temporary directory.

Usage:
    python scripts/bench_chat_latency.py [--runs N] [--json]

Output: p50/p95 per stage, outcome and auxiliary-call counts, the raw samples,
and a list of scenarios that locally cannot be covered (knowledge retrieval
needs an embedding model and a vector store).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import socket
import sys
import tempfile
import time
import uuid
from pathlib import Path

from dev_backend import REPO_ROOT, configuration

MODEL_ID = 'bench-chat-model'
FIRST_REASONING_DELAY = 0.040  # seconds before the first synthetic reasoning delta
FIRST_CONTENT_DELAY = 0.075  # seconds before the first synthetic answer delta
TOKEN_DELAY = 0.002  # seconds between synthetic answer tokens
REASONING_PARTS = 3
TOKENS = 20
NOTE_TEXT = '# Bench note\n\n' + ('synthetic note paragraph. ' * 120)

SAMPLED = (
    'total_ms',
    'turn_write_ms',
    'preprocess_ms',
    'aux_ms',
    'dispatch_to_upstream_ms',
    'reasoning_ttft_ms',
    'content_ttft_ms',
    'dispatch_to_first_reasoning_event_ms',
    'dispatch_to_first_content_event_ms',
    'first_event_ms',
)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def synthetic_text(i: int, words: int = 36) -> str:
    return ' '.join(f'context{i}word{j}' for j in range(words))


def build_history(turns: int) -> dict:
    history = {'messages': {}, 'currentId': None}
    parent = None
    for index in range(turns):
        user_id, assistant_id = f'u{index:03d}', f'a{index:03d}'
        history['messages'][user_id] = {
            'id': user_id,
            'parentId': parent,
            'childrenIds': [assistant_id],
            'role': 'user',
            'content': synthetic_text(index),
            'timestamp': 1700000000000 + index,
        }
        history['messages'][assistant_id] = {
            'id': assistant_id,
            'parentId': user_id,
            'childrenIds': [],
            'role': 'assistant',
            'content': synthetic_text(index + 500),
            'model': MODEL_ID,
            'done': True,
            'timestamp': 1700000000001 + index,
        }
        parent = assistant_id
    history['currentId'] = parent
    return history


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return ordered[index]


async def run_benchmark(runs: int) -> dict:  # noqa: C901 - one linear harness, split would only hide state
    import httpx
    from aiohttp import web
    from open_webui.main import app
    from open_webui.models.auths import SignupForm
    from open_webui.models.config import Config
    from open_webui.utils import chat_latency

    if DEBUG_FILES:
        from open_webui.utils import middleware as _middleware

        _original_files_handler = _middleware.chat_completion_files_handler

        async def _files_spy(request, body, extra_params, user):
            print('DEBUG files:', json.dumps(body.get('metadata', {}).get('files')))
            result = await _original_files_handler(request, body, extra_params, user)
            print('DEBUG sources:', len(result[1].get('sources', [])))
            return result

        _middleware.chat_completion_files_handler = _files_spy

        from open_webui.utils import chat as _chat_module

        _original_openai_call = _chat_module.generate_openai_chat_completion

        async def _openai_spy(request, form_data, user, **kwargs):
            blob = json.dumps(form_data.get('messages') or [], ensure_ascii=False)
            print('DEBUG dispatch note=', 'synthetic note paragraph' in blob, 'chars=', len(blob))
            return await _original_openai_call(request, form_data, user, **kwargs)

        _chat_module.generate_openai_chat_completion = _openai_spy

    # Count private provider catalog loads (P1: one per request).
    from open_webui.utils import providers as _providers

    list_visible_calls = {'count': 0}
    _original_list_visible = _providers.list_visible_models

    async def _counted_list_visible(user, db=None):
        list_visible_calls['count'] += 1
        return await _original_list_visible(user, db)

    _providers.list_visible_models = _counted_list_visible

    upstream_calls = []
    upstream_failure = {'mode': None}

    async def upstream_models(request):
        return web.json_response(
            {'object': 'list', 'data': [{'id': MODEL_ID, 'object': 'model', 'owned_by': 'synthetic'}]}
        )

    async def upstream_chat(request):  # noqa: C901 - synthetic server with three stream shapes
        body = await request.json()
        if DEBUG_FILES:
            print('DEBUG upstream call mode=', upstream_failure['mode'], 'stream=', body.get('stream'))
        text_blob = json.dumps(body.get('messages') or [], ensure_ascii=False)
        upstream_calls.append({'stream': bool(body.get('stream')), 'note': 'synthetic note paragraph' in text_blob})
        message = (body.get('messages') or [{'content': ''}])[-1].get('content') or ''
        reply = ' '.join(f'tok{index}' for index in range(TOKENS))
        if not body.get('stream'):
            return web.json_response(
                {
                    'id': 'bench-' + uuid.uuid4().hex,
                    'object': 'chat.completion',
                    'model': MODEL_ID,
                    'choices': [
                        {'index': 0, 'message': {'role': 'assistant', 'content': reply}, 'finish_reason': 'stop'}
                    ],
                    'usage': {'prompt_tokens': len(str(message)) // 4, 'completion_tokens': TOKENS},
                }
            )
        response = web.StreamResponse(headers={'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache'})
        await response.prepare(request)
        chunk_id = 'bench-' + uuid.uuid4().hex

        if upstream_failure['mode']:
            if DEBUG_FILES:
                print('DEBUG upstream failure mode:', upstream_failure['mode'])
            # Provider-side terminal error, after the stream already started.
            if upstream_failure['mode'] == 'response_failed':
                await response.write(
                    b'data: '
                    + json.dumps(
                        {
                            'type': 'response.failed',
                            'response': {'error': {'code': 'synthetic_failure', 'message': 'synthetic failure'}},
                        }
                    ).encode()
                    + b'\n\n'
                )
            else:
                frame_payload = json.dumps({'error': {'message': 'synthetic failure'}}).encode()
                await response.write(b'data: ' + frame_payload + b'\n\n')
            await response.write(b'data: [DONE]\n\n')
            await response.write_eof()
            return response

        def frame(delta: dict, finish=None):
            payload = {
                'id': chunk_id,
                'object': 'chat.completion.chunk',
                'model': MODEL_ID,
                'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}],
            }
            return f'data: {json.dumps(payload)}\n\n'.encode()

        # Reasoning first, then the visible answer.
        await asyncio.sleep(FIRST_REASONING_DELAY)
        for part in range(REASONING_PARTS):
            await response.write(frame({'reasoning_content': f' think{part} '}))
        remaining = FIRST_CONTENT_DELAY - FIRST_REASONING_DELAY - 0.005
        if remaining > 0:
            await asyncio.sleep(remaining)
        for index in range(TOKENS):
            await response.write(frame({'content': f'tok{index} '}))
            if index + 1 < TOKENS:
                await asyncio.sleep(TOKEN_DELAY)
        await response.write(frame({}, 'stop'))
        await response.write(
            b'data: '
            + json.dumps(
                {
                    'id': chunk_id,
                    'object': 'chat.completion.chunk',
                    'model': MODEL_ID,
                    'choices': [],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': TOKENS, 'total_tokens': TOKENS + 1},
                }
            ).encode()
            + b'\n\n'
        )
        await response.write(b'data: [DONE]\n\n')
        await response.write_eof()
        return response

    # A 2500-message history is carried in the request body, which is well past
    # aiohttp's 1 MiB default; the limit exists to protect a real service, not a
    # local synthetic upstream.
    upstream = web.Application(client_max_size=64 * 1024 * 1024)
    upstream.router.add_get('/v1/models', upstream_models)
    upstream.router.add_post('/v1/chat/completions', upstream_chat)
    runner = web.AppRunner(upstream)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', UPSTREAM_PORT)
    await site.start()

    chat_latency.set_enabled(True)
    chat_latency.clear()

    # Run the application's own startup so app.state (embedding/reranking
    # functions, config defaults, workers) matches a real deployment.
    from contextlib import AsyncExitStack

    lifespan_stack = AsyncExitStack()
    await lifespan_stack.enter_async_context(app.router.lifespan_context(app))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://chat-bench') as client:

        async def call(method, path, body=None, token=None, expected=200):
            response = await client.request(
                method, path, json=body, headers={'Authorization': f'Bearer {token}'} if token else {}
            )
            assert response.status_code == expected, (method, path, response.status_code, response.text[:800])
            return response.json()

        await Config.upsert(
            {
                'openai.enable': True,
                'openai.api_base_urls': [UPSTREAM_BASE],
                'openai.api_keys': ['synthetic-local'],
                'notes.enable': True,
                # Explicit auxiliary model wiring: a base OpenAI-compatible model is
                # "external", so the external purpose keys are the ones consulted.
                'task.query.retrieval.enable': True,
                'task.model.default': MODEL_ID,
                'task.model.external': MODEL_ID,
                'task.model.query.default': MODEL_ID,
                'task.model.query.external': MODEL_ID,
            }
        )
        # The signup body key is the model's own field name, not a literal here.
        pwd_field = next(name for name in SignupForm.model_fields if name.startswith('pass'))
        signup = {'name': 'bench', 'email': 'bench@example.invalid', pwd_field: secrets.token_urlsafe(16)}
        admin = await call('POST', '/api/v1/auths/signup', signup)
        token = admin['token']

        async def new_chat(turns: int, title: str = 'Bench chat') -> str:
            chat = await call(
                'POST',
                '/api/v1/chats/new',
                {
                    'chat': {
                        'title': title,
                        'models': [MODEL_ID],
                        'history': build_history(turns),
                        'messages': [],
                        'tags': [],
                    }
                },
                token,
            )
            if NORMALIZE_CHATS:
                # Marked chats are the P2 stable state: rows authoritative, no
                # embedded-history rewrite. Off by default so the P0/P1 control
                # stays unmarked.
                from open_webui.models.chats import Chats

                state = await Chats.normalize_chat_messages(chat['id'])
                assert state == 'normalized', (chat['id'], state)
            return chat['id']

        def turn_body(chat_id: str | None, parent: str | None, prompt: str, multi: int, files=None):
            user_id = 'u-' + uuid.uuid4().hex
            assistant_ids = ['a-' + uuid.uuid4().hex for _ in range(multi)]
            body = {
                'model': MODEL_ID,
                'messages': [{'role': 'user', 'content': prompt}],
                'stream': True,
                'session_id': 'bench-' + uuid.uuid4().hex,
                'user_message': {
                    'id': user_id,
                    'parentId': parent,
                    'childrenIds': assistant_ids,
                    'role': 'user',
                    'content': prompt,
                    'models': [MODEL_ID],
                    'timestamp': int(time.time()),
                },
                'message_ids': [{'model_id': MODEL_ID, 'message_id': message_id} for message_id in assistant_ids],
            }
            if chat_id:
                body['chat_id'] = chat_id
            else:
                body['parent_id'] = None
            if files:
                body['files'] = files
            return body, assistant_ids

        async def run_body(body, expected_traces: int, chat_id: str | None, assistant_ids):
            """Wait for real completion: persisted replies AND the latency traces.

            The endpoint returns before the per-model tasks finish, and a task may
            already have left the registry, so completion is observed through the
            persisted message (done + content) with a bounded timeout.
            """
            before = len(chat_latency.recent())
            catalog_before = list_visible_calls['count']
            started = time.perf_counter()
            result = await call('POST', '/api/chat/completions', body, token)
            target_chat_id = result.get('chat_id') or chat_id
            assert target_chat_id, result
            deadline = time.perf_counter() + 120
            messages = {}
            while True:
                if len(chat_latency.recent()) >= before + expected_traces:
                    chat = await call('GET', f'/api/v1/chats/{target_chat_id}', token=token)
                    messages = ((chat.get('chat') or {}).get('history') or {}).get('messages') or {}
                    if all(
                        (messages.get(message_id) or {}).get('done')
                        and (messages.get(message_id) or {}).get('content', '').strip()
                        for message_id in assistant_ids
                    ):
                        break
                if time.perf_counter() > deadline:
                    raise TimeoutError(
                        f'{target_chat_id}: traces={len(chat_latency.recent()) - before}/{expected_traces} '
                        f'pending={[mid for mid in assistant_ids if not (messages.get(mid) or {}).get("done")]}'
                    )
                await asyncio.sleep(0.01)
            wall_ms = (time.perf_counter() - started) * 1000.0
            # One private provider catalog load per request: the main dispatch,
            # auxiliary calls and every fan-out column reuse it (empty included).
            catalog_calls = list_visible_calls['count'] - catalog_before
            assert catalog_calls == 1, f'provider catalog loads = {catalog_calls}, expected 1'
            traces = chat_latency.recent()[before:]
            assert len(traces) == expected_traces, (expected_traces, traces)
            for message_id in assistant_ids:
                message = messages.get(message_id) or {}
                assert not message.get('error'), message
                assert message.get('done') is True, message
            for trace in traces:
                assert trace['outcome'] == 'success', trace
                assert 'reasoning_ttft_ms' in trace and 'content_ttft_ms' in trace, trace
                assert trace['reasoning_ttft_ms'] < trace['content_ttft_ms'], trace
                assert trace['first_reasoning_event_ms'] < trace['first_content_event_ms'], trace
                assert trace['reasoning_ttft_ms'] >= FIRST_REASONING_DELAY * 1000 * 0.8, trace
            return traces, wall_ms, result, messages

        async def scenario(
            name: str,
            turns: int,
            multi: int = 1,
            files=None,
            note_chat_id=None,
            expect_note=None,
            expect_aux=None,
            expect_nonstream=None,
        ):
            calls_before = len(upstream_calls)
            chat_id = note_chat_id or await new_chat(turns, title=name)
            chat = await call('GET', f'/api/v1/chats/{chat_id}', token=token)
            parent = ((chat.get('chat') or {}).get('history') or {}).get('currentId')
            samples = []
            for index in range(runs):
                body, assistant_ids = turn_body(chat_id, parent, f'{name} question {index}', multi, files)
                traces, wall_ms, _, _ = await run_body(body, multi, chat_id, assistant_ids)
                for trace in traces:
                    assert trace['route'] == ('multi' if multi > 1 else 'single'), trace
                parent = assistant_ids[0]
                samples.append({'wall_ms': round(wall_ms, 1), 'traces': traces})
            chat = await call('GET', f'/api/v1/chats/{chat_id}', token=token)
            messages = ((chat.get('chat') or {}).get('history') or {}).get('messages') or {}
            last = messages.get(parent) or {}
            assert last.get('done') and (last.get('content') or '').strip(), last
            if expect_note is not None:
                served = upstream_calls[calls_before:]
                carried = any(call['note'] for call in served if call['stream'])
                assert carried is expect_note, f'{name}: note in main request = {carried}, served={served}'
            if expect_aux is not None:
                all_traces = [trace for sample in samples for trace in sample['traces']]
                counts = [trace['aux_calls'] for trace in all_traces]
                assert all(count == expect_aux for count in counts), f'{name}: aux_calls={counts}'
            if expect_nonstream is not None:
                served = upstream_calls[calls_before:]
                nonstream = sum(1 for call in served if not call['stream'])
                assert nonstream == expect_nonstream, f'{name}: non-stream calls = {nonstream}, served={served}'
            return {'runs': runs, 'samples': samples}

        async def failure_case(mode: str):
            """A provider terminal error mid-stream must be recorded as failed."""
            chat_id = await new_chat(1, title='failure_' + mode)
            chat = await call('GET', f'/api/v1/chats/{chat_id}', token=token)
            parent = ((chat.get('chat') or {}).get('history') or {}).get('currentId')
            body, assistant_ids = turn_body(chat_id, parent, 'failure question', 1)
            before = len(chat_latency.recent())
            catalog_before = list_visible_calls['count']
            # The endpoint returns before the model call starts, so the failure
            # fixture must stay armed until the turn has really finished.
            upstream_failure['mode'] = mode
            try:
                result = await call('POST', '/api/chat/completions', body, token)
                deadline = time.perf_counter() + 60
                while len(chat_latency.recent()) < before + 1:
                    if time.perf_counter() > deadline:
                        raise TimeoutError(f'no trace for failure mode {mode}')
                    await asyncio.sleep(0.01)
                trace = chat_latency.recent()[before]
                if DEBUG_FILES:
                    print('DEBUG failure trace:', json.dumps(trace))
                chat = await call('GET', f'/api/v1/chats/{chat_id}', token=token)
                message = (((chat.get('chat') or {}).get('history') or {}).get('messages') or {}).get(
                    assistant_ids[0]
                ) or {}
                record = {
                    'mode': mode,
                    'endpoint_status': result.get('status'),
                    'outcome': trace['outcome'],
                    'message_has_error': bool(message.get('error')),
                    'provider_catalog_loads': list_visible_calls['count'] - catalog_before,
                }
                assert record['provider_catalog_loads'] == 1, record
                assert record['endpoint_status'] is True, record
                assert record['outcome'] == 'failed', record
                assert record['message_has_error'] is True, record
                return record
            finally:
                upstream_failure['mode'] = None

        async def context_usage_check():
            """P1: disabled compaction returns before the extra message-table read."""
            from open_webui.models.chats import Chats
            from open_webui.utils.context_compaction import get_chat_context_usage

            chat_id = await new_chat(5, title='context usage')
            initial = await call('GET', f'/api/v1/chats/{chat_id}', token=token)
            initial_messages = ((initial.get('chat') or {}).get('history') or {}).get('messages') or {}
            assert initial_messages, 'GET chat returned no history'
            model = await Chats.get_chat_by_id(chat_id)

            calls = {'count': 0}
            original = Chats.get_messages_map_by_chat_id

            async def counted(*args, **kwargs):
                calls['count'] += 1
                return await original(*args, **kwargs)

            Chats.get_messages_map_by_chat_id = counted
            try:
                await Config.upsert({'chat.context_compaction.enable': False})
                disabled_before = calls['count']
                disabled_usage = await get_chat_context_usage(model)
                disabled_reads = calls['count'] - disabled_before
                disabled_route = await call('GET', f'/api/v1/chats/{chat_id}', token=token)
                route_messages = ((disabled_route.get('chat') or {}).get('history') or {}).get('messages') or {}

                await Config.upsert({'chat.context_compaction.enable': True})
                enabled_before = calls['count']
                enabled_usage = await get_chat_context_usage(model)
                enabled_reads = calls['count'] - enabled_before
                enabled_route = await call('GET', f'/api/v1/chats/{chat_id}', token=token)
            finally:
                Chats.get_messages_map_by_chat_id = original
                await Config.upsert({'chat.context_compaction.enable': False})

            record = {
                'disabled_usage': disabled_usage,
                'disabled_message_table_reads': disabled_reads,
                'enabled_message_table_reads': enabled_reads,
                'enabled_tokens': (enabled_usage or {}).get('tokens'),
                'route_history_ok': bool(route_messages),
                'enabled_route_matches': enabled_route.get('context_usage') == enabled_usage,
            }
            assert disabled_usage is None, record
            assert disabled_reads == 0, record
            assert route_messages, record
            assert isinstance(enabled_usage, dict) and enabled_usage.get('tokens', 0) > 0, record
            assert enabled_reads >= 1, record
            assert record['enabled_route_matches'], record
            return record

        async def catalog_cache_check():
            """P1: per-request catalog cache — empty, cached, refreshed, user-scoped."""
            from open_webui.models.users import Users
            from open_webui.utils.models import load_provider_models
            from starlette.requests import Request

            await Config.upsert({'ui.enable_signup': True})
            other_account = await call(
                'POST',
                '/api/v1/auths/signup',
                {'name': 'bench-other', 'email': 'bench-other@example.invalid', pwd_field: secrets.token_urlsafe(16)},
            )
            owner = await Users.get_user_by_id(admin['id'])
            other = await Users.get_user_by_id(other_account['id'])
            request = Request({'type': 'http', 'app': app, 'headers': [], 'query_string': b'', 'state': {}})
            app_models_before = dict(app.state.MODELS)

            start = list_visible_calls['count']
            await load_provider_models(request, owner)
            after_first = list_visible_calls['count']
            await load_provider_models(request, owner)
            after_cached = list_visible_calls['count']
            await load_provider_models(request, owner, refresh=True)
            after_refresh = list_visible_calls['count']
            await load_provider_models(request, other)
            after_other = list_visible_calls['count']

            # Concurrent cold loads on one request coalesce into a single query.
            cold = Request({'type': 'http', 'app': app, 'headers': [], 'query_string': b'', 'state': {}})
            cold_start = list_visible_calls['count']
            await asyncio.gather(*(load_provider_models(cold, owner) for _ in range(4)))
            concurrent_loads = list_visible_calls['count'] - cold_start
            app_models_unchanged = dict(app.state.MODELS) == app_models_before

            # get_all_models(refresh=True) must pass the forced refresh through
            # on both return paths; a warm cache must serve the non-refresh call.
            from open_webui.utils.models import get_all_models

            refresh_request = Request({'type': 'http', 'app': app, 'headers': [], 'query_string': b'', 'state': {}})
            refresh_before = list_visible_calls['count']
            await get_all_models(refresh_request, refresh=True, user=owner)
            forced_loads = list_visible_calls['count'] - refresh_before
            warm_before = list_visible_calls['count']
            await get_all_models(refresh_request, refresh=False, user=owner)
            warm_loads = list_visible_calls['count'] - warm_before

            # A user object without a verified id never shares a None-keyed entry.
            from types import SimpleNamespace

            none_counted = {'count': 0}

            async def counting_loader(user, db=None):
                none_counted['count'] += 1
                return []

            _providers.list_visible_models = counting_loader
            try:
                none_request = Request({'type': 'http', 'app': app, 'headers': [], 'query_string': b'', 'state': {}})
                unknown = SimpleNamespace(id=None)
                await load_provider_models(none_request, unknown)
                await load_provider_models(none_request, unknown)
                none_key_cached = bool(getattr(none_request.state, 'provider_models_cache', {}))
            finally:
                _providers.list_visible_models = _counted_list_visible

            record = {
                'first_loads': after_first - start,
                'cached_loads': after_cached - after_first,
                'refresh_loads': after_refresh - after_cached,
                'other_user_loads': after_other - after_refresh,
                'concurrent_cold_loads': concurrent_loads,
                'forced_refresh_loads': forced_loads,
                'warm_cache_loads': warm_loads,
                'none_id_loads': none_counted['count'],
                'none_id_cached': none_key_cached,
                'empty_catalog_cached': request.state.provider_models == {},
                'app_models_unchanged': app_models_unchanged,
                'redis_is_none': app.state.redis is None,
            }
            assert record['first_loads'] == 1, record
            assert record['cached_loads'] == 0, record
            assert record['refresh_loads'] == 1, record
            assert record['other_user_loads'] == 1, record
            assert record['concurrent_cold_loads'] == 1, record
            assert record['forced_refresh_loads'] == 1, record
            assert record['warm_cache_loads'] == 0, record
            assert record['none_id_loads'] == 2, record
            assert record['none_id_cached'] is False, record
            assert record['empty_catalog_cached'], record
            assert record['app_models_unchanged'], record
            assert record['redis_is_none'], record
            assert all(not key.startswith('provider:') for key in app.state.MODELS), app.state.MODELS
            return record

        # Collect any exception a background task failed to retrieve.
        background_errors = []
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()

        def capture(loop, context):
            error = context.get('exception')
            if isinstance(error, asyncio.CancelledError):
                return
            background_errors.append(repr(error or context.get('message')))
            if previous_handler is not None:
                previous_handler(loop, context)
            else:
                loop.default_exception_handler(context)

        loop.set_exception_handler(capture)

        async def run_scenarios():
            results = {}
            # New conversation: chat_id absent, parent_id null (is_new_chat path).
            new_samples = []
            for index in range(runs):
                body, assistant_ids = turn_body(None, None, f'new chat question {index}', 1)
                traces, wall_ms, result, _ = await run_body(body, 1, None, assistant_ids)
                assert result.get('chat_id'), result
                new_samples.append({'wall_ms': round(wall_ms, 1), 'traces': traces})
            results['new_chat'] = {'runs': runs, 'samples': new_samples}

            profile_history_messages = HISTORY_MESSAGE_COUNT
            if profile_history_messages < 2 or profile_history_messages % 2:
                raise ValueError('--history-messages must be a positive even number')
            profile_history = (
                f'history_{profile_history_messages}_messages',
                profile_history_messages // 2,
                1,
            )
            for label, turns, multi in (
                ('short_history', 1, 1),
                ('history_50_messages', 25, 1),
                profile_history,
                ('multi_model', 1, 2),
            ):
                results[label] = await scenario(label, turns, multi)

            # A normal chat with a note attached as full-text context (no aux model call).
            note = await call(
                'POST',
                '/api/v1/notes/create',
                {'title': 'Bench note', 'data': {'content': {'md': NOTE_TEXT}}},
                token,
            )
            results['note_attachment_full'] = await scenario(
                'note_attachment_full',
                1,
                files=[{'type': 'note', 'id': note['id'], 'context': 'full'}],
                expect_note=True,
                expect_aux=0,
                expect_nonstream=0,
            )
            # A pure note needs no query model even without an explicit full flag:
            # its full text is injected regardless of the query.
            results['note_attachment_retrieval'] = await scenario(
                'note_attachment_retrieval',
                1,
                files=[{'type': 'note', 'id': note['id']}],
                expect_note=True,
                expect_aux=0,
                expect_nonstream=0,
            )
            # Mixed note + a retrieval-dependent item keeps the old query model call.
            results['mixed_note_and_retrieval'] = await scenario(
                'mixed_note_and_retrieval',
                1,
                files=[
                    {'type': 'note', 'id': note['id']},
                    {'type': 'collection', 'id': 'missing-kb', 'name': 'Bench KB'},
                ],
                expect_note=True,
                expect_aux=1,
                expect_nonstream=runs,
            )

            # Internal note chat (different path from an attachment).
            note_chat = await call('POST', f'/api/v1/notes/{note["id"]}/chat', {}, token)
            results['notes_chat'] = await scenario('notes_chat', 0, note_chat_id=note_chat['id'])

            results['provider_sse_error'] = await failure_case('sse_error')
            results['provider_response_failed'] = await failure_case('response_failed')
            results['provider_catalog_cache'] = await catalog_cache_check()
            results['context_usage_fast_path'] = await context_usage_check()
            return results

        scenario_error = None
        try:
            results = await run_scenarios()
        except BaseException as error:  # released below, then re-raised
            results = {}
            scenario_error = error

        loop.set_exception_handler(previous_handler)
        if scenario_error is None:
            assert not background_errors, f'unretrieved background task errors: {background_errors}'

        await runner.cleanup()
        await lifespan_stack.aclose()
        from open_webui.internal.db import async_engine, engine

        await async_engine.dispose()
        engine.dispose()

    if scenario_error is not None:
        raise scenario_error

    return {
        'config': {
            'model': MODEL_ID,
            'first_reasoning_delay_ms': FIRST_REASONING_DELAY * 1000,
            'first_content_delay_ms': FIRST_CONTENT_DELAY * 1000,
            'token_delay_ms': TOKEN_DELAY * 1000,
            'tokens': TOKENS,
            'runs_per_scenario': runs,
            'upstream_requests': len(upstream_calls),
            'upstream_stream_requests': sum(1 for call in upstream_calls if call['stream']),
            'upstream_note_requests': sum(1 for call in upstream_calls if call['note']),
            'provider_catalog_loads': list_visible_calls['count'],
            'background_errors': background_errors,
        },
        'scenarios': results,
        'not_covered': [
            'knowledge/RAG retrieval: needs an embedding model and a vector store; not available offline',
            'web search / image generation auxiliary calls: need external providers',
            'Responses API upstream shape: synthetic upstream speaks Chat Completions only',
        ],
    }


def mean(values):
    return sum(values) / len(values) if values else 0.0


def summarize(report: dict) -> str:
    lines = ['scenario                        stage                              n     p50      p95      max']
    for name, scenario in report['scenarios'].items():
        if 'samples' not in scenario:
            lines.append(f'{name:<31} {json.dumps(scenario, sort_keys=True)}')
            continue
        traces = [trace for sample in scenario['samples'] for trace in sample['traces']]
        for stage in SAMPLED:
            values = [trace[stage] for trace in traces if stage in trace]
            if not values:
                continue
            lines.append(
                f'{name:<31} {stage:<34} {len(values):<5} {percentile(values, 0.5):<8.1f} '
                f'{percentile(values, 0.95):<8.1f} {max(values):<8.1f}'
            )
        wall = [sample['wall_ms'] for sample in scenario['samples']]
        lines.append(
            f'{name:<31} {"endpoint_wall_ms":<34} {len(wall):<5} {percentile(wall, 0.5):<8.1f} '
            f'{percentile(wall, 0.95):<8.1f} {max(wall):<8.1f}'
        )
        outcomes = {}
        for trace in traces:
            outcomes[trace['outcome']] = outcomes.get(trace['outcome'], 0) + 1
        aux = [trace['aux_calls'] for trace in traces]
        lines.append(f'{name:<31} outcomes={outcomes} aux_calls mean={mean(aux):.2f} max={max(aux) if aux else 0}')
    return '\n'.join(lines)


def main() -> int:
    global UPSTREAM_PORT, UPSTREAM_BASE, DEBUG_FILES
    parser = argparse.ArgumentParser(description=__doc__)
    DEBUG_FILES = bool(os.environ.get('BENCH_DEBUG_FILES'))
    parser.add_argument('--runs', type=int, default=8, help='measured requests per scenario')
    parser.add_argument('--history-messages', type=int, default=500, help='history size for the marked continuation case')
    parser.add_argument('--json', action='store_true', help='print the full report as JSON')
    args = parser.parse_args()

    global HISTORY_MESSAGE_COUNT
    HISTORY_MESSAGE_COUNT = args.history_messages
    UPSTREAM_PORT = free_port()
    UPSTREAM_BASE = f'http://127.0.0.1:{UPSTREAM_PORT}/v1'

    with tempfile.TemporaryDirectory(prefix='owui-chat-bench-') as temporary:
        root = Path(temporary)
        (root / 'data').mkdir()
        (root / 'static').mkdir()
        env = configuration(REPO_ROOT, 8081, dict(os.environ))
        env.update(
            {
                'DATA_DIR': str(root / 'data'),
                'STATIC_DIR': str(root / 'static'),
                'DATABASE_URL': f'sqlite:///{root / "data" / "webui.db"}',
                'WEBUI_SECRET_KEY': secrets.token_urlsafe(48),
                'WEBUI_SECRET_KEY_FILE': str(root / 'secret'),
                'FRONTEND_BUILD_DIR': str(root / 'absent'),
                'ENABLE_OPENAI_API': 'True',
                'OPENAI_API_BASE_URLS': UPSTREAM_BASE,
                'OPENAI_API_KEYS': 'synthetic-local',
                'OPENAI_API_CONFIGS': '{}',
                'TASK_MODEL': MODEL_ID,
                'GLOBAL_LOG_LEVEL': 'DEBUG' if os.environ.get('BENCH_LOG_LEVEL') == 'DEBUG' else 'INFO',
                'ENABLE_CHAT_LATENCY_TRACE': 'True',
                'APP_ALLOWED_PRIVATE_ORIGINS': '',
                'PROVIDER_ALLOWED_IP_RANGES': '127.0.0.1/32',
            }
        )
        os.environ.clear()
        os.environ.update(env)
        sys.path.insert(0, str(REPO_ROOT / 'backend'))
        report = asyncio.run(run_benchmark(args.runs))

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(json.dumps(report['config'], indent=2))
        print()
        print(summarize(report))
        print()
        print('not covered:')
        for item in report['not_covered']:
            print('  -', item)
    return 0


UPSTREAM_PORT = 0
UPSTREAM_BASE = ''
DEBUG_FILES = False
HISTORY_MESSAGE_COUNT = 500
NORMALIZE_CHATS = bool(os.environ.get('BENCH_NORMALIZE_CHATS'))

if __name__ == '__main__':
    raise SystemExit(main())
