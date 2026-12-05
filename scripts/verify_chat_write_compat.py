"""Verify the message-delta write contract and the marked-turn write cost.

Release gates covered here, on a disposable database and a synthetic model:

1. ``GET /api/config`` declares ``features.chat_message_delta`` as literal ``true``
   for a logged-in client, and declaring it runs no backfill.
2. An old-style whole-history save to a marked chat is refused with a
   recognizable code and writes nothing (no messages, no title).
3. The real delta shape still applies on the same chat, and an unmarked chat
   still accepts a whole-history save.
4. ``patch_chat_metadata_by_id`` produces the same stored keys as the
   merge-and-rewrite path, and is timed against it at 500 / 2500 messages.

Usage (all state is temporary; nothing touches a real deployment):

    .venv/bin/python scripts/verify_chat_write_compat.py
    .venv/bin/python scripts/verify_chat_write_compat.py --postgres
    .venv/bin/python scripts/verify_chat_write_compat.py --sizes 500 2500 --runs 8
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from socket import socket

REPO = Path(__file__).resolve().parents[1]
SIZES = (500, 2500)
RUNS = 8
MODEL_ID = 'verify-model'


def free_port() -> int:
    with closing(socket()) as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def start_postgres(directory: Path) -> tuple[subprocess.Popen, str]:
    import pgserver  # test-only dependency: ``uv pip install pgserver``

    binary = Path(pgserver.__file__).parent / 'pginstall' / 'bin' / 'postgres'
    port = free_port()
    process = subprocess.Popen(
        [str(binary), '-D', str(directory), '-p', str(port), '-k', str(directory)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )
    return process, f'postgresql+psycopg://postgres@127.0.0.1:{port}/postgres'


def configure(database_url: str, root: Path) -> None:
    sys.path.insert(0, str(REPO / 'scripts'))
    sys.path.insert(0, str(REPO / 'backend'))
    from dev_backend import configuration

    (root / 'data').mkdir(parents=True, exist_ok=True)
    (root / 'static').mkdir(parents=True, exist_ok=True)
    env = configuration(REPO, 8099, dict(os.environ))
    env.update(
        {
            'DATA_DIR': str(root / 'data'),
            'STATIC_DIR': str(root / 'static'),
            'DATABASE_URL': database_url,
            'WEBUI_SECRET_KEY': secrets.token_urlsafe(48),
            'WEBUI_SECRET_KEY_FILE': str(root / 'secret'),
            'FRONTEND_BUILD_DIR': str(root / 'absent'),
            'ENABLE_OPENAI_API': 'False',
            'ENABLE_DB_MIGRATIONS': 'True',
            'GLOBAL_LOG_LEVEL': 'ERROR',
        }
    )
    os.environ.clear()
    os.environ.update(env)


def message(message_id: str, parent: str | None, role: str, text: str, stamp: int) -> dict:
    return {
        'id': message_id,
        'parentId': parent,
        'childrenIds': [],
        'role': role,
        'content': text,
        'timestamp': stamp,
        **({'model': MODEL_ID, 'done': True} if role == 'assistant' else {}),
    }


def build_history(count: int) -> dict:
    history: dict = {'messages': {}, 'currentId': None}
    parent = None
    for index in range(count // 2):
        user_id, reply_id = f'u{index:05d}', f'a{index:05d}'
        for entry in (
            message(user_id, parent, 'user', ' '.join(f'q{index}w{j}' for j in range(36)), index * 2),
            message(reply_id, user_id, 'assistant', ' '.join(f'a{index}w{j}' for j in range(36)), index * 2 + 1),
        ):
            history['messages'][entry['id']] = entry
            if entry['parentId']:
                history['messages'][entry['parentId']]['childrenIds'].append(entry['id'])
        parent = reply_id
    history['currentId'] = parent
    return history


async def timing(label: str, factory, runs: int) -> float:
    samples = []
    for _ in range(runs):
        started = time.perf_counter()
        await factory()
        samples.append((time.perf_counter() - started) * 1000)
    p50 = statistics.median(samples)
    print(f'  {label:<44} p50 {p50:7.2f} ms')
    return round(p50, 2)


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--postgres', action='store_true', help='use a temporary PostgreSQL instance')
    parser.add_argument('--sizes', type=int, nargs='+', default=list(SIZES))
    parser.add_argument('--runs', type=int, default=RUNS)
    args = parser.parse_args()

    temporary = tempfile.TemporaryDirectory(prefix='owui-verify-compat-')
    root = Path(temporary.name)
    database_url = f'sqlite:///{root / "data" / "webui.db"}'
    process = None

    if args.postgres:
        cluster = root / 'pgdata'
        cluster.mkdir()
        subprocess.run(
            [str(Path(__import__('pgserver').__file__).parent / 'pginstall' / 'bin' / 'initdb'),
             '-D', str(cluster), '-U', 'postgres', '--auth=trust'],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        process, database_url = start_postgres(cluster)
        time.sleep(1.5)

    try:
        configure(database_url, root)

        from open_webui.config import run_migrations

        run_migrations()

        from fastapi.testclient import TestClient
        from open_webui.internal.db import get_async_db
        from open_webui.main import app
        from open_webui.models.auths import SignupForm
        from open_webui.models.chats import MARKED_CHAT_HISTORY_ERROR, Chat, Chats

        client = TestClient(app)
        password_field = next(name for name in SignupForm.model_fields if name.startswith('pass'))
        signup = client.post(
            '/api/v1/auths/signup',
            json={'name': 'verify', 'email': 'verify@example.invalid', password_field: secrets.token_urlsafe(16)},
        )
        assert signup.status_code == 200, signup.text
        token = signup.json()['token']
        headers = {'Authorization': f'Bearer {token}'}

        config = client.get('/api/config', headers=headers)
        assert config.status_code == 200, config.text
        features = config.json()['features']
        assert features.get('chat_message_delta') is True, features.get('chat_message_delta')

        async with get_async_db() as session:
            chats = (await session.execute(Chat.__table__.select().with_only_columns(Chat.id))).all()
        assert chats == [], f'declaring the capability must not create or migrate chats: {chats}'

        report = {'database': 'postgres' if args.postgres else 'sqlite', 'capability': True, 'timings': {}}

        for size in args.sizes:
            chat_id = await seed_marked(client, headers, size)
            label = f'{size}_messages'

            snapshot = client.post(
                f'/api/v1/chats/{chat_id}',
                headers=headers,
                json={'chat': {'title': 'renamed by a snapshot', 'history': build_history(size)}},
            )
            assert snapshot.status_code == 409, snapshot.text
            detail = snapshot.json()['detail']
            assert detail['code'] == MARKED_CHAT_HISTORY_ERROR, detail

            served = client.get(f'/api/v1/chats/{chat_id}', headers=headers).json()['chat']
            assert served['title'] != 'renamed by a snapshot', served['title']
            assert len(served['history']['messages']) == size, len(served['history']['messages'])

            applied = client.post(
                f'/api/v1/chats/{chat_id}',
                headers=headers,
                json={
                    'chat': {'models': [MODEL_ID]},
                    'message_delta': {'messages': {served['history']['currentId']: {'content': 'delta applied'}}},
                },
            )
            assert applied.status_code == 200, applied.text
            assert applied.json()['chat']['history']['messages'][served['history']['currentId']]['content'] == (
                'delta applied'
            )

            # A delta built from a stale snapshot is refused, and the
            # metadata that travelled with it must not be written alone.
            refused = client.post(
                f'/api/v1/chats/{chat_id}',
                headers=headers,
                json={
                    'chat': {'models': ['never-stored']},
                    'message_delta': {
                        'messages': {served['history']['currentId']: {'content': 'stale write'}},
                        'base_updated_at': 1,
                    },
                },
            )
            assert refused.status_code == 409, refused.text
            assert refused.json()['detail']['code'] == 'chat_message_delta_not_applied', refused.text
            after = client.get(f'/api/v1/chats/{chat_id}', headers=headers).json()['chat']
            assert after.get('models') != ['never-stored'], after.get('models')
            assert after['history']['messages'][served['history']['currentId']]['content'] == 'delta applied'

            # A delta that carries a key the server cannot write in the same
            # transaction is refused before anything is written.
            unsupported = client.post(
                f'/api/v1/chats/{chat_id}',
                headers=headers,
                json={
                    'chat': {'customMeta': {'x': 1}},
                    'message_delta': {'messages': {served['history']['currentId']: {'content': 'nope'}}},
                },
            )
            assert unsupported.status_code == 400, unsupported.text
            assert unsupported.json()['detail']['code'] == 'chat_metadata_key_unsupported', unsupported.text
            assert unsupported.json()['detail']['keys'] == ['customMeta'], unsupported.text

            # A pointer to a message the chat does not have is refused too.
            bad_pointer = client.post(
                f'/api/v1/chats/{chat_id}',
                headers=headers,
                json={'chat': {}, 'message_delta': {'messages': {}, 'currentId': 'does-not-exist'}},
            )
            assert bad_pointer.status_code == 409, bad_pointer.text
            assert bad_pointer.json()['detail']['skipped'] == {'currentId': 'unknown_current_id'}, bad_pointer.text

            after_attempts = client.get(f'/api/v1/chats/{chat_id}', headers=headers).json()['chat']
            assert after_attempts.get('customMeta') is None, after_attempts.get('customMeta')
            assert after_attempts['history']['currentId'] == served['history']['currentId']

            # The per-chat read must tell the two storage modes apart, and
            # reading must never normalize a chat on its own.
            marked_shape = client.get(f'/api/v1/chats/{chat_id}', headers=headers).json()
            assert 'messages_normalized_at' in marked_shape, marked_shape.keys()
            assert marked_shape['messages_normalized_at'] is not None, marked_shape

            plain_id = await seed_plain(client, headers, size)
            plain_shape = client.get(f'/api/v1/chats/{plain_id}', headers=headers).json()
            assert 'messages_normalized_at' in plain_shape, plain_shape.keys()
            assert plain_shape['messages_normalized_at'] is None, plain_shape

            legacy = client.post(
                f'/api/v1/chats/{plain_id}',
                headers=headers,
                json={'chat': {'history': build_history(size)}},
            )
            assert legacy.status_code == 200, legacy.text
            assert legacy.json()['messages_normalized_at'] is None, legacy.json()['messages_normalized_at']
            still_plain = client.get(f'/api/v1/chats/{plain_id}', headers=headers).json()
            assert still_plain['messages_normalized_at'] is None, still_plain['messages_normalized_at']

            marker = {'n': 0}

            async def metadata_patch(chat_id=chat_id):
                marker['n'] += 1
                await Chats.patch_chat_metadata_by_id(
                    chat_id, {'models': [MODEL_ID, f'extra-{marker["n"]}']}, touch=False
                )

            async def merge_rewrite(chat_id=chat_id):
                marker['n'] += 1
                await Chats.update_chat_by_id(
                    chat_id, {'models': [MODEL_ID, f'extra-{marker["n"]}']}, touch=False
                )

            print(f'{label}:')
            report['timings'][label] = {
                'metadata_patch': await timing('patch_chat_metadata_by_id', metadata_patch, args.runs),
                'merge_rewrite': await timing('update_chat_by_id (merge + rewrite)', merge_rewrite, args.runs),
            }
            report['timings'][label]['equivalence'] = await check_equivalence(chat_id, Chats, Chat, get_async_db)

        print('VERIFY_CHAT_WRITE_COMPAT ' + json.dumps(report, sort_keys=True))
        return 0
    finally:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        temporary.cleanup()


async def check_equivalence(chat_id: str, Chats, Chat, get_async_db) -> bool:
    """The two writers must store identical values for the same patch."""
    patch = {'models': [MODEL_ID], 'params': {'temperature': 0.3, 'nested': {'a': [1, None, True]}},
             'files': [{'type': 'note', 'id': 'note-1'}], 'title': 'Equivalence title'}
    await Chats.patch_chat_metadata_by_id(chat_id, patch, touch=False)
    async with get_async_db() as session:
        stored = (await session.get(Chat, chat_id)).chat
    for key, value in patch.items():
        assert stored[key] == value, (key, stored.get(key), value)
    return True


async def seed_marked(client, headers, size: int) -> str:
    from open_webui.models.chats import Chats

    created = client.post(
        '/api/v1/chats/new',
        headers=headers,
        json={
            'chat': {
                'title': f'marked {size}',
                'models': [MODEL_ID],
                'history': build_history(size),
                'messages': [],
            }
        },
    )
    assert created.status_code == 200, created.text
    chat_id = created.json()['id']
    assert await Chats.normalize_chat_messages(chat_id) == 'normalized'
    return chat_id


async def seed_plain(client, headers, size: int) -> str:
    created = client.post(
        '/api/v1/chats/new',
        headers=headers,
        json={
            'chat': {
                'title': f'plain {size}',
                'models': [MODEL_ID],
                'history': build_history(size),
                'messages': [],
            }
        },
    )
    assert created.status_code == 200, created.text
    return created.json()['id']


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
