"""Profile chat-turn route and marked-history model calls with the synthetic bench."""

from __future__ import annotations

from collections import defaultdict
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from statistics import median
from time import perf_counter
import json
import os

import bench_chat_latency as benchmark

_original_benchmark_run = benchmark.run_benchmark


async def profile(runs: int):
    import httpx
    from open_webui.models.chats import Chats
    from open_webui.models.chat_messages import ChatMessages

    message_count = benchmark.HISTORY_MESSAGE_COUNT
    target_prefix = f'history_{message_count}_messages '
    active = ContextVar('chat_turn_profile', default=None)
    ancestors = ContextVar('chat_turn_profile_ancestors', default=())
    samples = defaultdict(list)
    patches = []
    original_request = httpx.AsyncClient.request

    async def timed_request(client, method, path, **kwargs):
        body = kwargs.get('json') or {}
        prompt = (body.get('user_message') or {}).get('content', '')
        if path != '/api/chat/completions' or not prompt.startswith(target_prefix):
            return await original_request(client, method, path, **kwargs)
        record = defaultdict(float)
        token = active.set(record)
        started = perf_counter()
        try:
            return await original_request(client, method, path, **kwargs)
        finally:
            active.reset(token)
            record['entire_http_request'] = (perf_counter() - started) * 1000
            for name, elapsed in record.items():
                samples[name].append(elapsed)

    def wrap(target, name):
        if not hasattr(target, name):
            return
        original = getattr(target, name)
        patches.append((target, name, original))

        @wraps(original)
        async def timed(*args, **kwargs):
            record = active.get()
            if record is None:
                return await original(*args, **kwargs)
            hierarchy = ancestors.get()
            token = ancestors.set((*hierarchy, name))
            started = perf_counter()
            try:
                return await original(*args, **kwargs)
            finally:
                ancestors.reset(token)
                record['>'.join((*hierarchy, name))] += (perf_counter() - started) * 1000

        setattr(target, name, timed)

    for name in (
        'get_accessible_chat_by_id',
        'get_chat_by_id',
        'hydrate_normalized_history',
        'insert_chat_turn',
        '_chat_scalars',
        '_insert_marked_chat_turn',
        'update_chat_by_id',
        'update_chat_variables_by_id',
    ):
        wrap(Chats, name)
    for name in ('get_messages_map_by_chat_id', 'get_children_ids_by_parents'):
        wrap(ChatMessages, name)

    httpx.AsyncClient.request = timed_request
    try:
        report = await _original_benchmark_run(runs)
    finally:
        httpx.AsyncClient.request = original_request
        for target, name, original in reversed(patches):
            setattr(target, name, original)

    print(
        'TURN_PROFILE '
        + json.dumps(
            {key: {'calls': len(values), 'p50_ms': round(median(values), 2)} for key, values in sorted(samples.items())},
            sort_keys=True,
        ),
        flush=True,
    )
    return report


benchmark.run_benchmark = profile
raise SystemExit(benchmark.main())
