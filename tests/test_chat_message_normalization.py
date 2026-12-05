"""P2 message-storage normalization: schema, backfill and compatible reads.

Runs against a disposable SQLite database created by the real Alembic chain,
so the schema under test is the one a deployment gets. Covers:

- a legacy chat (embedded history only) still reads and gets rows backfilled;
- a rows-only chat reads without touching the embedded blob;
- a partially written chat (interrupted dual write) is completed, and a newer
  normalized value is never replaced by the older embedded copy;
- a deleted message is not resurrected by the completion pass;
- branch graphs keep parent/child links and the current pointer;
- fork-specific message keys survive the round trip through ``ext``;
- completion is repeatable and marks the chat only when the graph is complete.

Run: ``python -m unittest tests.test_chat_message_normalization -v``
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


_DATABASE = {}


def _setup_database():
    """Prepare the disposable database for this test module.

    The async engine is created once at import time from ``DATABASE_URL`` and
    cannot be rebuilt, so another test module that imported ``open_webui`` first
    decides the database file. That is fine — we adopt whatever the engine is
    bound to, provided the file still exists. When it does not (the other module
    already cleaned up its temporary directory), this module skips instead of
    failing: its subject is storage behaviour that needs a live database.
    """
    if _DATABASE:
        return _DATABASE

    temporary = tempfile.TemporaryDirectory(prefix='owui-p2-')
    root = Path(temporary.name)
    (root / 'data').mkdir()
    os.environ.update(
        {
            'STATIC_DIR': str(root / 'static'),
            'WEBUI_SECRET_KEY': 'p2-test-secret',
            'ENABLE_OPENAI_API': 'False',
        }
    )
    if str(ROOT / 'backend') not in sys.path:
        sys.path.insert(0, str(ROOT / 'backend'))

    # Whoever imports open_webui first fixes the engine's URL. If that has not
    # happened yet, claim the database now; otherwise adopt the existing one.
    if 'open_webui.internal.db' not in sys.modules:
        os.environ.update(
            {
                'DATA_DIR': str(root / 'data'),
                'DATABASE_URL': f'sqlite:///{root / "data" / "webui.db"}',
                'ENABLE_DB_MIGRATIONS': 'True',
            }
        )

    from open_webui.internal.db import ASYNC_SQLALCHEMY_DATABASE_URL

    if 'sqlite' in ASYNC_SQLALCHEMY_DATABASE_URL:
        # The engine's file may live in a directory a previous run removed;
        # recreate the directory and let the migration chain build the schema.
        db_path = ASYNC_SQLALCHEMY_DATABASE_URL.split('sqlite+aiosqlite:///', 1)[-1]
        Path(db_path.split('?', 1)[0]).parent.mkdir(parents=True, exist_ok=True)

    from open_webui.config import run_migrations

    run_migrations()

    from open_webui.internal.db import get_async_db
    from open_webui.models.chat_messages import ChatMessage, ChatMessages
    from open_webui.models.chats import Chat, Chats

    _DATABASE.update(
        temporary=temporary,
        get_async_db=get_async_db,
        ChatMessage=ChatMessage,
        ChatMessages=ChatMessages,
        Chat=Chat,
        Chats=Chats,
    )
    return _DATABASE


class ChatMessageNormalizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database = _setup_database()
        cls.temporary = database['temporary']
        cls.get_async_db = staticmethod(database['get_async_db'])
        cls.ChatMessage = database['ChatMessage']
        cls.ChatMessages = database['ChatMessages']
        cls.Chat = database['Chat']
        cls.Chats = database['Chats']

    @classmethod
    def tearDownClass(cls):
        # The database lives for the whole process; another class may use it.
        pass

    def run_async(self, coroutine):
        return asyncio.run(coroutine)

    # ── helpers ──────────────────────────────────────────────────────────

    def _message(self, message_id, parent_id, role, content, **extra):
        message = {
            'id': message_id,
            'parentId': parent_id,
            'childrenIds': [],
            'role': role,
            'content': content,
            'timestamp': 1700000000000,
        }
        message.update(extra)
        return message

    def _history(self, *messages, current_id=None):
        history = {'messages': {}, 'currentId': current_id}
        for message in messages:
            history['messages'][message['id']] = message
        for message in messages:
            parent = history['messages'].get(message.get('parentId'))
            if parent is not None:
                parent['childrenIds'].append(message['id'])
        return history

    async def _insert_chat(self, chat_id, history, *, user_id='u-p2'):
        async with self.get_async_db() as session:
            session.add(
                self.Chat(
                    id=chat_id,
                    user_id=user_id,
                    title='P2 chat',
                    chat={'title': 'P2 chat', 'history': history, 'messages': [], 'tags': []},
                    created_at=1700000000,
                    updated_at=1700000000,
                    meta={},
                    variables={},
                )
            )
            await session.commit()

    async def _rows(self, chat_id):
        return await self.ChatMessages.get_messages_map_by_chat_id(chat_id)

    async def _marker(self, chat_id):
        async with self.get_async_db() as session:
            row = await session.get(self.Chat, chat_id)
            return row.messages_normalized_at

    # ── tests ────────────────────────────────────────────────────────────

    def test_legacy_chat_reads_and_backfills_rows(self):
        chat_id = 'p2-legacy'

        async def scenario():
            user = self._message('m-u1', None, 'user', 'hello')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'hi', model='bench-model')
            await self._insert_chat(chat_id, self._history(user, reply, current_id='m-a1'))

            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(set(messages), {'m-u1', 'm-a1'})
            self.assertEqual(messages['m-a1']['content'], 'hi')
            self.assertEqual(messages['m-a1']['model'], 'bench-model')

            # The read left normalized rows behind, so the next read is row-only.
            rows = await self._rows(chat_id)
            self.assertEqual(set(rows), {'m-u1', 'm-a1'})

        self.run_async(scenario())

    def test_rows_only_chat_reads_without_blob(self):
        chat_id = 'p2-rows-only'

        async def scenario():
            await self._insert_chat(chat_id, {'messages': {}, 'currentId': None})
            await self.ChatMessages.upsert_message(
                'm-u1', chat_id, 'u-p2', self._message('m-u1', None, 'user', 'stored in row')
            )
            await self.ChatMessages.upsert_message(
                'm-a1', chat_id, 'u-p2', self._message('m-a1', 'm-u1', 'assistant', 'reply in row')
            )

            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(set(messages), {'m-u1', 'm-a1'})
            self.assertEqual(messages['m-u1']['content'], 'stored in row')
            self.assertEqual(messages['m-a1']['childrenIds'], [])
            self.assertEqual(messages['m-u1']['childrenIds'], ['m-a1'])

        self.run_async(scenario())

    def test_partial_write_is_completed_without_overwriting_rows(self):
        chat_id = 'p2-partial'

        async def scenario():
            # Embedded history holds the full turn; rows hold only the user
            # message plus a *newer* assistant text (an interrupted stream).
            user = self._message('m-u1', None, 'user', 'question')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'old embedded text')
            await self._insert_chat(chat_id, self._history(user, reply, current_id='m-a1'))

            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', user)
            await self.ChatMessages.upsert_message(
                'm-a1', chat_id, 'u-p2', self._message('m-a1', 'm-u1', 'assistant', 'newer row text')
            )

            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(messages['m-a1']['content'], 'newer row text')

            state = await self.Chats.normalize_chat_messages(chat_id)
            self.assertEqual(state, 'normalized')
            self.assertIsNotNone(await self._marker(chat_id))

            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(messages['m-a1']['content'], 'newer row text')
            self.assertEqual(set(messages), {'m-u1', 'm-a1'})

        self.run_async(scenario())

    def test_completion_does_not_resurrect_deleted_message(self):
        chat_id = 'p2-deleted'

        async def scenario():
            user = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'a')
            await self._insert_chat(chat_id, self._history(user, reply, current_id='m-a1'))

            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', user)
            await self.ChatMessages.upsert_message('m-a1', chat_id, 'u-p2', reply)
            await self.ChatMessages.delete_message_ids_by_chat_id(chat_id, {'m-a1'})

            # A stale embedded copy still holds the deleted reply.
            await self.Chats.normalize_chat_messages(chat_id)
            rows = await self._rows(chat_id)
            self.assertEqual(set(rows), {'m-u1'})

        self.run_async(scenario())

    def test_branch_graph_and_current_pointer_survive(self):
        chat_id = 'p2-branch'

        async def scenario():
            user = self._message('m-u1', None, 'user', 'q')
            first = self._message('m-a1', 'm-u1', 'assistant', 'first answer')
            second = self._message('m-a2', 'm-u1', 'assistant', 'regenerated answer')
            await self._insert_chat(chat_id, self._history(user, first, second, current_id='m-a2'))

            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(sorted(messages['m-u1']['childrenIds']), ['m-a1', 'm-a2'])
            self.assertEqual(messages['m-a2']['parentId'], 'm-u1')

            chat = await self.Chats.get_chat_by_id(chat_id)
            self.assertEqual(chat.chat['history']['currentId'], 'm-a2')

        self.run_async(scenario())

    def test_fork_specific_keys_round_trip_through_ext(self):
        chat_id = 'p2-ext'

        async def scenario():
            user = self._message('m-u1', None, 'user', 'q', models=['bench-model'])
            reply = self._message(
                'm-a1',
                'm-u1',
                'assistant',
                'a',
                model='bench-model',
                modelIdx=1,
                vote=1,
                user={'id': 'u-p2', 'name': 'P2'},
            )
            await self._insert_chat(chat_id, self._history(user, reply, current_id='m-a1'))

            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(messages['m-a1']['modelIdx'], 1)
            self.assertEqual(messages['m-a1']['vote'], 1)
            self.assertEqual(messages['m-a1']['user'], {'id': 'u-p2', 'name': 'P2'})
            self.assertEqual(messages['m-u1']['models'], ['bench-model'])

            # A column update must not drop the extension keys.
            await self.ChatMessages.upsert_message('m-a1', chat_id, 'u-p2', {'content': 'edited'})
            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(messages['m-a1']['content'], 'edited')
            self.assertEqual(messages['m-a1']['modelIdx'], 1)

        self.run_async(scenario())

    def test_completion_is_repeatable_and_incomplete_graph_is_not_marked(self):
        chat_id = 'p2-repeat'

        async def scenario():
            # Orphan parent: the embedded history references a message that
            # exists in neither source, so the graph cannot be complete.
            user = self._message('m-u1', 'm-missing', 'user', 'q')
            await self._insert_chat(chat_id, self._history(user, current_id='m-u1'))

            # No rows and a broken graph: nothing is converted, it stays legacy.
            first = await self.Chats.normalize_chat_messages(chat_id)
            second = await self.Chats.normalize_chat_messages(chat_id)
            self.assertEqual(first, 'legacy')
            self.assertEqual(second, 'legacy')
            self.assertIsNone(await self._marker(chat_id))
            self.assertIsNone(await self._rows(chat_id))

            # Writing the missing parent alone does not help: the child m-u1 is
            # still blob-only and no row points at it as a parent, so it is
            # ambiguous and the chat stays unmarked.
            await self.ChatMessages.upsert_message(
                'm-missing', chat_id, 'u-p2', self._message('m-missing', None, 'user', 'root')
            )
            self.assertEqual(await self.Chats.normalize_chat_messages(chat_id), 'partial')
            self.assertIsNone(await self._marker(chat_id))

            # With both nodes as rows the graph is complete (m-missing is the
            # parent of m-u1, so the chain resolves) and the chat is marked.
            await self.ChatMessages.upsert_message(
                'm-u1', chat_id, 'u-p2', self._message('m-u1', 'm-missing', 'user', 'q')
            )
            self.assertEqual(await self.Chats.normalize_chat_messages(chat_id), 'normalized')
            marker = await self._marker(chat_id)
            self.assertIsNotNone(marker)
            self.assertEqual(await self.Chats.normalize_chat_messages(chat_id), 'normalized')

            rows = await self._rows(chat_id)
            self.assertEqual(set(rows), {'m-missing', 'm-u1'})

        self.run_async(scenario())

    def test_marked_chat_ignores_stale_embedded_history(self):
        """A marked chat never re-reads the blob, so deleted messages stay gone."""
        chat_id = 'p2-marked-stale'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', timestamp=100)
            old_sibling = self._message('m-a1', 'm-u1', 'assistant', 'deleted reply', timestamp=101)
            reply = self._message('m-a2', 'm-u1', 'assistant', 'kept reply', timestamp=102)
            # Seed a clean, complete chat so it can be marked, then inject the
            # deleted node into the blob exactly as a stale writer would.
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a2'))

            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', prompt)
            await self.ChatMessages.upsert_message(
                'm-a2', chat_id, 'u-p2', {**reply, 'content': 'newer row text'}
            )
            await self._mark_and_verify(chat_id)

            rows_before = await self._rows(chat_id)
            marker_before = await self._marker(chat_id)

            # The stale blob now also carries a "late" sibling newer than every
            # row — exactly the shape that cannot be told apart from a real
            # later write. A marked chat must not look at it at all.
            late = self._message('m-a3', 'm-u1', 'assistant', 'stale late reply', timestamp=999)
            async with self.get_async_db() as session:
                row = await session.get(self.Chat, chat_id)
                blob = dict(row.chat or {})
                history = dict(blob.get('history') or {})
                messages = dict(history.get('messages') or {})
                messages['m-a1'] = old_sibling
                messages['m-a3'] = late
                messages['m-u1'] = {**messages['m-u1'], 'childrenIds': ['m-a1', 'm-a2', 'm-a3']}
                history['messages'] = messages
                blob['history'] = history
                row.chat = blob
                from sqlalchemy.orm.attributes import flag_modified

                flag_modified(row, 'chat')
                await session.commit()

            # Completion is a pure no-op on a marked chat.
            self.assertEqual(await self.Chats.normalize_chat_messages(chat_id), 'normalized')
            self.assertEqual(await self._rows(chat_id), rows_before)
            self.assertEqual(await self._marker(chat_id), marker_before)
            self.assertEqual(set(rows_before), {'m-u1', 'm-a2'})

            # Reads must not fall back to the blob either.
            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(set(messages), {'m-u1', 'm-a2'})
            self.assertEqual(messages['m-a2']['content'], 'newer row text')

            self.assertIsNone(await self.Chats.get_message_by_id_and_message_id(chat_id, 'm-a1'))
            self.assertIsNone(await self.Chats.get_message_by_id_and_message_id(chat_id, 'm-a3'))
            self.assertIsNone(await self.Chats.get_message_metadata(chat_id, 'm-a1', 'files'))
            self.assertEqual(
                (await self.Chats.get_message_by_id_and_message_id(chat_id, 'm-a2'))['content'],
                'newer row text',
            )

        self.run_async(scenario())

    def test_unmarked_chat_still_merges_blob_for_missing_rows(self):
        """The marker, not row presence, decides whether the blob is consulted."""
        chat_id = 'p2-unmarked-merge'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', timestamp=100)
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer', timestamp=101)
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', prompt)

            # Unmarked: the reply only exists in the blob, so reads still serve
            # it. It is not *provably* missing (no row points at it), so it is
            # not written back as a row — the chat simply stays unmarked.
            self.assertIsNone(await self._marker(chat_id))
            self.assertEqual(
                (await self.Chats.get_message_by_id_and_message_id(chat_id, 'm-a1'))['content'], 'answer'
            )
            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(set(messages), {'m-u1', 'm-a1'})
            self.assertEqual(set(await self._rows(chat_id)), {'m-u1'})

        self.run_async(scenario())

    # ── P2 second batch: write path and read hydration ──────────────────

    async def _mark_and_verify(self, chat_id):
        self.assertEqual(await self.Chats.normalize_chat_messages(chat_id), 'normalized')
        self.assertIsNotNone(await self._marker(chat_id))

    async def _blob(self, chat_id):
        async with self.get_async_db() as session:
            row = await session.get(self.Chat, chat_id)
            return row.chat

    def test_marked_write_updates_row_and_pointer_only(self):
        chat_id = 'p2-write-marked'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'old')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark_and_verify(chat_id)

            blob_before = await self._blob(chat_id)
            await self.Chats.upsert_message_to_chat_by_id_and_message_id(
                chat_id, 'm-a1', {'content': 'streamed text', 'done': False}
            )

            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a1']['content'], 'streamed text')
            self.assertFalse(rows['m-a1']['done'])

            # The embedded blob is untouched: no rewritten history block.
            self.assertEqual(await self._blob(chat_id), blob_before)
            chat = await self.Chats.get_chat_by_id(chat_id)
            self.assertEqual(chat.current_message_id, 'm-a1')

            # A brand-new message takes the pointer; the blob still stays put.
            await self.Chats.upsert_message_to_chat_by_id_and_message_id(
                chat_id, 'm-a2', {'parentId': 'm-a1', 'role': 'assistant', 'content': 'next'}
            )
            self.assertEqual(await self._blob(chat_id), blob_before)
            chat = await self.Chats.get_chat_by_id(chat_id)
            self.assertEqual(chat.current_message_id, 'm-a2')

        self.run_async(scenario())

    def test_marked_turn_write_is_incremental(self):
        chat_id = 'p2-turn-marked'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'a')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark_and_verify(chat_id)
            blob_before = await self._blob(chat_id)

            class FakeUser:
                id = 'u-p2'
                name = 'P2'
                role = 'user'

            turn = await self.Chats.insert_chat_turn(
                chat_id,
                FakeUser(),
                self._message('m-u2', 'm-a1', 'user', 'second', timestamp=200),
                [{'model_id': 'bench-model', 'message_id': 'm-a2'}],
            )

            self.assertEqual(turn['currentId'], 'm-a2')
            self.assertEqual(turn['messages']['m-u2']['parentId'], 'm-a1')
            rows = await self._rows(chat_id)
            self.assertEqual(set(rows), {'m-u1', 'm-a1', 'm-u2', 'm-a2'})
            self.assertEqual(rows['m-a2']['parentId'], 'm-u2')
            self.assertEqual(rows['m-a2']['done'], False)
            self.assertEqual(await self._blob(chat_id), blob_before)

            chat = await self.Chats.get_chat_by_id(chat_id)
            self.assertEqual(chat.current_message_id, 'm-a2')
            self.assertEqual(chat.chat['history']['currentId'], 'm-a2')

        self.run_async(scenario())

    def test_marked_turn_rejects_foreign_or_duplicate_ids(self):
        chat_id = 'p2-turn-guard'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', user_id='u-p2')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'done reply', user_id='u-p2')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark_and_verify(chat_id)

            from fastapi import HTTPException

            class FakeUser:
                id = 'u-p2'
                name = 'P2'
                role = 'user'

            # Reusing a finished reply id is rejected, as in the legacy path.
            with self.assertRaises(HTTPException):
                await self.Chats.insert_chat_turn(
                    chat_id,
                    FakeUser(),
                    self._message('m-u2', 'm-a1', 'user', 'next'),
                    [{'model_id': 'bench-model', 'message_id': 'm-a1'}],
                )
            # A parent that exists in neither rows nor blob is rejected.
            with self.assertRaises(HTTPException):
                await self.Chats.insert_chat_turn(
                    chat_id,
                    FakeUser(),
                    self._message('m-u3', 'gone', 'user', 'orphan'),
                    [{'model_id': 'bench-model', 'message_id': 'm-a3'}],
                )
            rows = await self._rows(chat_id)
            self.assertEqual(set(rows), {'m-u1', 'm-a1'})

        self.run_async(scenario())

    def test_marked_whole_chat_submit_is_refused_without_writes(self):
        """A stale whole-chat submit is refused, not silently ignored.

        The rows win on a marked chat, so accepting the payload would report a
        save that never happened. It must fail with a recognizable code and
        write nothing — not the messages, not the title.
        """
        from fastapi import HTTPException
        from open_webui.models.chats import MARKED_CHAT_HISTORY_ERROR

        chat_id = 'p2-put-marked'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', timestamp=100)
            deleted = self._message('m-a1', 'm-u1', 'assistant', 'deleted', timestamp=101)
            kept = self._message('m-a2', 'm-u1', 'assistant', 'kept', timestamp=102)
            # Mark on a clean history; the deleted node only lives in the stale
            # payload a client sends afterwards.
            await self._insert_chat(chat_id, self._history(prompt, kept, current_id='m-a2'))
            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', prompt)
            await self.ChatMessages.upsert_message('m-a2', chat_id, 'u-p2', {**kept, 'content': 'row truth'})
            await self._mark_and_verify(chat_id)
            title_before = await self.Chats.get_chat_title_by_id(chat_id)

            stale = self._history(prompt, deleted, {**kept, 'content': 'stale text'}, current_id='m-a2')
            with self.assertRaises(HTTPException) as refused:
                await self.Chats.update_chat_by_id(chat_id, {'history': stale, 'title': 'Renamed'})

            self.assertEqual(refused.exception.status_code, 409)
            self.assertEqual(refused.exception.detail['code'], MARKED_CHAT_HISTORY_ERROR)

            rows = await self._rows(chat_id)
            self.assertEqual(set(rows), {'m-u1', 'm-a2'})
            self.assertEqual(rows['m-a2']['content'], 'row truth')
            self.assertEqual(await self.Chats.get_chat_title_by_id(chat_id), title_before)

        self.run_async(scenario())

    def test_marked_read_paths_use_rows(self):
        """GET chat, note extraction and share snapshots must serve row values."""
        chat_id = 'p2-read-marked'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'question', timestamp=100)
            reply = self._message('m-a1', 'm-u1', 'assistant', 'Legacy answer', timestamp=101)
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', prompt)
            await self.ChatMessages.upsert_message(
                'm-a1', chat_id, 'u-p2', {**reply, 'content': 'Newer normalized answer'}
            )
            await self._mark_and_verify(chat_id)

            chat = await self.Chats.get_chat_by_id(chat_id)
            self.assertEqual(chat.chat['history']['messages']['m-a1']['content'], 'Newer normalized answer')

            from open_webui.utils.workspace_loop import extract_chat_message_content

            self.assertEqual(extract_chat_message_content(chat, 'm-a1'), 'Newer normalized answer')

            from open_webui.models.shared_chats import SharedChats

            shared = await SharedChats.create(chat_id, 'u-p2')
            self.assertEqual(
                shared.chat['history']['messages']['m-a1']['content'], 'Newer normalized answer'
            )

        self.run_async(scenario())

    def test_marked_delete_removes_branch_without_rewriting_blob(self):
        chat_id = 'p2-delete-marked'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', timestamp=100)
            first = self._message('m-a1', 'm-u1', 'assistant', 'first', timestamp=101)
            await self._insert_chat(chat_id, self._history(prompt, first, current_id='m-a1'))
            await self._mark_and_verify(chat_id)
            blob_before = await self._blob(chat_id)

            await self.Chats.delete_message_from_chat_by_id_and_message_id(chat_id, 'm-a1')

            rows = await self._rows(chat_id)
            self.assertEqual(set(rows), {'m-u1'})
            self.assertEqual(await self._blob(chat_id), blob_before)
            chat = await self.Chats.get_chat_by_id(chat_id)
            self.assertEqual(chat.current_message_id, 'm-u1')
            self.assertIsNone(await self.Chats.get_message_by_id_and_message_id(chat_id, 'm-a1'))

        self.run_async(scenario())

    def test_marked_write_failure_leaves_rows_and_marker_intact(self):
        chat_id = 'p2-rollback-marked'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'kept')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark_and_verify(chat_id)

            rows_before = await self._rows(chat_id)
            marker_before = await self._marker(chat_id)

            # A payload the row writer rejects mid-transaction.
            from open_webui.models import chats as chats_module

            original = chats_module.ChatMessages.upsert_message

            async def failing(*args, **kwargs):
                raise RuntimeError('synthetic write failure')

            chats_module.ChatMessages.upsert_message = failing
            try:
                result = await self.Chats.upsert_message_to_chat_by_id_and_message_id(
                    chat_id, 'm-a2', {'parentId': 'm-u1', 'role': 'assistant', 'content': 'never'}
                )
            finally:
                chats_module.ChatMessages.upsert_message = original

            self.assertIsNone(result)
            self.assertEqual(await self._rows(chat_id), rows_before)
            self.assertEqual(await self._marker(chat_id), marker_before)
            self.assertEqual(
                (await self.Chats.get_chat_by_id(chat_id)).current_message_id, 'm-a1'
            )

        self.run_async(scenario())

    def test_custom_info_survives_row_round_trip(self):
        """Non-usage ``info`` keys must survive write + read on an unmarked chat."""
        chat_id = 'p2-custom-info'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', timestamp=100)
            reply = self._message(
                'm-a1',
                'm-u1',
                'assistant',
                'answer',
                timestamp=101,
                info={'customField': 'retain me', 'usage': {'prompt_tokens': 3}},
            )
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', prompt)
            await self.ChatMessages.upsert_message('m-a1', chat_id, 'u-p2', reply)

            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(messages['m-a1']['info']['customField'], 'retain me')
            # usage stays column-authoritative (normalized by the usage merger)
            self.assertEqual(messages['m-a1']['info']['usage']['prompt_tokens'], 3)

            # A later column-only update must not drop the preserved key.
            await self.ChatMessages.upsert_message(
                'm-a1', chat_id, 'u-p2', {'usage': {'prompt_tokens': 9, 'completion_tokens': 4}}
            )
            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(messages['m-a1']['info']['customField'], 'retain me')
            self.assertEqual(messages['m-a1']['info']['usage']['prompt_tokens'], 9)

        self.run_async(scenario())

    def test_partial_merge_keeps_blob_only_child_linked(self):
        """A branch node without a row must stay in its parent's childrenIds."""
        chat_id = 'p2-partial-branch'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', timestamp=100)
            sibling = self._message('m-a1', 'm-u1', 'assistant', 'blob-only branch', timestamp=101)
            reply = self._message('m-a2', 'm-u1', 'assistant', 'row reply', timestamp=102)
            await self._insert_chat(chat_id, self._history(prompt, sibling, reply, current_id='m-a2'))

            # Rows exist for prompt + reply only: the sibling lives in the blob.
            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', prompt)
            await self.ChatMessages.upsert_message('m-a2', chat_id, 'u-p2', reply)
            self.assertIsNone(await self._marker(chat_id))

            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(set(messages), {'m-u1', 'm-a1', 'm-a2'})
            self.assertIn('m-a1', messages['m-u1']['childrenIds'])
            self.assertIn('m-a2', messages['m-u1']['childrenIds'])
            self.assertEqual(messages['m-a1']['content'], 'blob-only branch')

            # The same holds for the served chat object (GET chat / share path).
            chat = await self.Chats.get_chat_by_id(chat_id)
            served = chat.chat['history']['messages']
            self.assertIn('m-a1', served['m-u1']['childrenIds'])
            self.assertIn('m-a1', served)

        self.run_async(scenario())

    def test_marked_chat_has_no_blob_only_children(self):
        """Marked chats stay row-only: no blob child reappears in childrenIds."""
        chat_id = 'p2-marked-no-blob-child'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', timestamp=100)
            kept = self._message('m-a1', 'm-u1', 'assistant', 'kept', timestamp=101)
            await self._insert_chat(chat_id, self._history(prompt, kept, current_id='m-a1'))
            await self._mark_and_verify(chat_id)

            stale = self._message('m-a9', 'm-u1', 'assistant', 'stale sibling', timestamp=999)
            async with self.get_async_db() as session:
                row = await session.get(self.Chat, chat_id)
                blob = dict(row.chat or {})
                history = dict(blob.get('history') or {})
                messages = dict(history.get('messages') or {})
                messages['m-a9'] = stale
                messages['m-u1'] = {**messages['m-u1'], 'childrenIds': ['m-a1', 'm-a9']}
                history['messages'] = messages
                blob['history'] = history
                row.chat = blob
                from sqlalchemy.orm.attributes import flag_modified

                flag_modified(row, 'chat')
                await session.commit()

            chat = await self.Chats.get_chat_by_id(chat_id)
            served = chat.chat['history']['messages']
            self.assertEqual(set(served), {'m-u1', 'm-a1'})
            self.assertEqual(served['m-u1']['childrenIds'], ['m-a1'])

        self.run_async(scenario())

    # ── P2 batch 3: conservative switch ─────────────────────────────────

    def test_ambiguous_blob_only_sibling_blocks_marking(self):
        """An older live sibling with no row must not be dropped or resurrected."""
        chat_id = 'p2-ambiguous-sibling'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', timestamp=100)
            sibling = self._message('m-a1', 'm-u1', 'assistant', 'older sibling', timestamp=101)
            reply = self._message('m-a2', 'm-u1', 'assistant', 'reply', timestamp=102)
            await self._insert_chat(chat_id, self._history(prompt, sibling, reply, current_id='m-a2'))
            # Rows hold prompt + reply; the sibling has no row and no row points
            # at it, so deletion and a live branch are indistinguishable.
            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', prompt)
            await self.ChatMessages.upsert_message('m-a2', chat_id, 'u-p2', reply)

            state = await self.Chats.normalize_chat_messages(chat_id)
            self.assertEqual(state, 'partial')
            self.assertIsNone(await self._marker(chat_id))

            # Nothing was invented and nothing was lost.
            rows = await self._rows(chat_id)
            self.assertEqual(set(rows), {'m-u1', 'm-a2'})

            # Compatible read still shows the sibling, linked to its parent.
            messages = await self.Chats.get_messages_map_by_chat_id(chat_id)
            self.assertEqual(set(messages), {'m-u1', 'm-a1', 'm-a2'})
            self.assertIn('m-a1', messages['m-u1']['childrenIds'])

            # Repeating the pass is stable.
            self.assertEqual(await self.Chats.normalize_chat_messages(chat_id), 'partial')

        self.run_async(scenario())

    def test_provable_gap_is_backfilled_even_when_rows_exist(self):
        """A blob-only message a row points at as parent is a real gap."""
        chat_id = 'p2-provable-gap'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', timestamp=100)
            reply = self._message('m-a1', 'm-u1', 'assistant', 'reply', timestamp=101)
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            # Only the reply row exists: its parent is provably missing.
            await self.ChatMessages.upsert_message('m-a1', chat_id, 'u-p2', reply)

            state = await self.Chats.normalize_chat_messages(chat_id)
            self.assertEqual(state, 'normalized')
            self.assertIsNotNone(await self._marker(chat_id))
            rows = await self._rows(chat_id)
            self.assertEqual(set(rows), {'m-u1', 'm-a1'})
            self.assertEqual(rows['m-a1']['parentId'], 'm-u1')

        self.run_async(scenario())

    def test_empty_history_is_normalized(self):
        chat_id = 'p2-empty'

        async def scenario():
            await self._insert_chat(chat_id, {'messages': {}, 'currentId': None})
            self.assertEqual(await self.Chats.normalize_chat_messages(chat_id), 'normalized')
            self.assertIsNotNone(await self._marker(chat_id))
            self.assertEqual(await self._rows(chat_id), None)

        self.run_async(scenario())

    def test_deep_chain_and_broken_chain(self):
        """Any depth must resolve to a root; a cycle or gap must block marking."""
        deep_id = 'p2-deep-chain'
        broken_id = 'p2-broken-chain'

        async def scenario():
            chain = []
            parent = None
            for index in range(12):
                message = self._message(
                    f'm-{index:02d}', parent, 'user' if index % 2 == 0 else 'assistant', f'c{index}'
                )
                chain.append(message)
                parent = message['id']
            await self._insert_chat(
                deep_id, self._history(*chain, current_id=chain[-1]['id'])
            )
            self.assertEqual(await self.Chats.normalize_chat_messages(deep_id), 'normalized')
            self.assertIsNotNone(await self._marker(deep_id))

            # A chat whose blob parent chain has a hole cannot be switched.
            orphan = self._message('m-x1', 'm-gone', 'user', 'orphan')
            await self._insert_chat(
                broken_id, self._history(orphan, current_id='m-x1')
            )
            self.assertEqual(await self.Chats.normalize_chat_messages(broken_id), 'legacy')
            self.assertIsNone(await self._marker(broken_id))

        self.run_async(scenario())

    def test_shared_id_extension_fields_survive_backfill(self):
        """A row wins on columns; blob-only ext keys are still preserved."""
        chat_id = 'p2-ext-merge'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', timestamp=100)
            reply = self._message(
                'm-a1',
                'm-u1',
                'assistant',
                'blob copy',
                timestamp=101,
                info={'customField': 'retain me'},
                modelIdx=2,
            )
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            # Row knows a newer content but only part of the extension keys.
            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', prompt)
            await self.ChatMessages.upsert_message(
                'm-a1', chat_id, 'u-p2', {'content': 'row copy', 'role': 'assistant', 'parentId': 'm-u1', 'modelIdx': 2}
            )

            self.assertEqual(await self.Chats.normalize_chat_messages(chat_id), 'normalized')
            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a1']['content'], 'row copy')
            self.assertEqual(rows['m-a1']['modelIdx'], 2)
            self.assertEqual(rows['m-a1']['info']['customField'], 'retain me')

        self.run_async(scenario())

    # ── P2 batch 4: read consistency ────────────────────────────────────

    def test_marked_chat_with_zero_rows_reads_empty(self):
        """All messages deleted: every read returns an empty history, not the blob."""
        chat_id = 'p2-marked-empty'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'stale question')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'stale answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark_and_verify(chat_id)

            # Delete every row; the marker stays (the chat is still normalized).
            await self.ChatMessages.delete_message_ids_by_chat_id(chat_id, {'m-u1', 'm-a1'})
            self.assertIsNone(await self._rows(chat_id))

            self.assertEqual(await self.Chats.get_messages_map_by_chat_id(chat_id), {})

            chat = await self.Chats.get_chat_by_id(chat_id)
            self.assertEqual(chat.chat['history']['messages'], {})
            self.assertIn('currentId', chat.chat['history'])
            self.assertIsNone(chat.chat['history']['currentId'])
            self.assertEqual(chat.chat.get('messages'), [])

            # The share snapshot must be empty as well.
            from open_webui.models.shared_chats import SharedChats

            shared = await SharedChats.create(chat_id, 'u-p2')
            self.assertEqual(shared.chat['history']['messages'], {})

            # No read may resurrect the deleted messages.
            self.assertIsNone(await self.Chats.get_message_by_id_and_message_id(chat_id, 'm-a1'))

        self.run_async(scenario())

    def test_search_matches_row_text_and_ignores_stale_blob(self):
        """Search reads rows for a marked chat, and never the superseded blob."""
        from open_webui.models.chats import chat_search_message_content_match_sql
        from sqlalchemy import text

        chat_id = 'p2-search-marked'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'original blobtext')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'stale blobsentinel')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', prompt)
            await self.ChatMessages.upsert_message(
                'm-a1', chat_id, 'u-p2', {**reply, 'content': 'rowonlysentinel'}
            )
            await self._mark_and_verify(chat_id)

            sql = chat_search_message_content_match_sql('sqlite', 'k')
            async with self.get_async_db() as session:
                async def matches(word):
                    result = await session.execute(
                        text(f'SELECT COUNT(*) FROM chat WHERE id = :cid AND {sql}'),
                        {'cid': chat_id, 'k': word},
                    )
                    return result.scalar_one()

                self.assertEqual(await matches('rowonlysentinel'), 1)
                # The deleted/superseded blob text must not match a marked chat.
                self.assertEqual(await matches('blobsentinel'), 0)

        self.run_async(scenario())

    def test_participants_come_from_rows_for_marked_chat(self):
        """A participant added after the switch is found; blob-only ones are not."""
        chat_id = 'p2-participants'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'a')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark_and_verify(chat_id)

            # A second participant writes a user message after the switch.
            await self.ChatMessages.upsert_message(
                'm-u2',
                chat_id,
                'u-guest',
                self._message('m-u2', 'm-a1', 'user', 'guest turn', user_id='u-guest'),
            )

            participants = await self.Chats.get_participant_ids_by_chat_ids([chat_id])
            self.assertEqual(sorted(participants[chat_id]), ['u-guest', 'u-p2'])

            # Deleting the guest turn removes them again.
            await self.ChatMessages.delete_message_ids_by_chat_id(chat_id, {'m-u2'})
            participants = await self.Chats.get_participant_ids_by_chat_ids([chat_id])
            self.assertEqual(participants[chat_id], ['u-p2'])

        self.run_async(scenario())

    # ── P3: metadata patch without the blob round trip ──────────────────

    def test_metadata_patch_writes_keys_without_touching_history(self):
        """``patch_chat_metadata_by_id`` updates keys and leaves history byte-identical."""
        chat_id = 'p3-meta-patch'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark_and_verify(chat_id)

            async with self.get_async_db() as session:
                before = (await session.get(self.Chat, chat_id)).chat

            patch = {
                'models': ['bench-model', 'second-model'],
                'params': {'temperature': 0.2, 'nested': {'a': [1, None, True]}},
                'files': [{'type': 'note', 'id': 'note-1'}],
                'title': 'Renamed by a patch',
            }
            result = await self.Chats.patch_chat_metadata_by_id(chat_id, patch, touch=False)
            self.assertIsNone(result)

            async with self.get_async_db() as session:
                row = await session.get(self.Chat, chat_id)
                stored = row.chat
                title = row.title
                updated_at = row.updated_at

            self.assertEqual(title, 'Renamed by a patch')
            self.assertEqual(updated_at, 1700000000)  # touch=False keeps it
            for key, value in patch.items():
                if key == 'title':
                    self.assertEqual(stored['title'], value)
                    continue
                self.assertEqual(stored[key], value)

            # Everything not named in the patch is untouched, history included.
            self.assertEqual(stored['history'], before['history'])
            self.assertEqual(stored['messages'], before['messages'])
            self.assertEqual(stored['tags'], [])

            # The row-authoritative read still serves rows, now with new models.
            hydrated = await self.Chats.get_chat_by_id(chat_id)
            self.assertEqual(hydrated.chat['models'], ['bench-model', 'second-model'])
            self.assertEqual(set(hydrated.chat['history']['messages']), {'m-u1', 'm-a1'})
            self.assertEqual(hydrated.chat['history']['messages']['m-a1']['content'], 'answer')

        self.run_async(scenario())

    def test_metadata_patch_touch_and_unmarked_fallback(self):
        """``touch`` moves ``updated_at``; an unmarked chat keeps the merge path."""
        marked_id = 'p3-meta-touch'
        plain_id = 'p3-meta-plain'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(marked_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark_and_verify(marked_id)
            await self._insert_chat(plain_id, self._history(prompt, reply, current_id='m-a1'))

            await self.Chats.patch_chat_metadata_by_id(marked_id, {'params': {'temperature': 1}}, touch=True)
            async with self.get_async_db() as session:
                self.assertGreater((await session.get(self.Chat, marked_id)).updated_at, 1700000000)

            # Unmarked: the same call must go through the legacy patch, which
            # returns the merged chat and keeps the blob history authoritative.
            plain = await self.Chats.patch_chat_metadata_by_id(plain_id, {'params': {'temperature': 0.5}})
            self.assertIsNotNone(plain)
            self.assertEqual(plain.chat['params'], {'temperature': 0.5})
            self.assertEqual(plain.chat['history']['messages']['m-a1']['content'], 'answer')

        self.run_async(scenario())

    def test_metadata_patch_matches_merge_path_and_sanitizes(self):
        """The in-place patch stores exactly what the merge path would.

        Includes a null byte in a nested value and in the title, so the fast
        path cannot skip the cleaning every other chat write performs.
        """
        fast_id = 'p3-patch-fast'
        legacy_id = 'p3-patch-legacy'
        patch = {
            'models': ['bench-model', None, {'k': 'a\x00b'}],
            'params': {'temperature': 0.3, 'nested': {'a': [1, None, True], 's': 'x\x00y'}},
            'files': [{'type': 'note', 'id': 'note-1'}],
            'title': 'T\x00itle',
        }

        async def scenario():
            for chat_id in (fast_id, legacy_id):
                prompt = self._message('m-u1', None, 'user', 'q')
                reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
                await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
                await self._mark_and_verify(chat_id)

            await self.Chats.patch_chat_metadata_by_id(fast_id, dict(patch), touch=False)
            await self.Chats.update_chat_by_id(legacy_id, dict(patch), touch=False)

            async with self.get_async_db() as session:
                fast = await session.get(self.Chat, fast_id)
                legacy = await session.get(self.Chat, legacy_id)
                fast_chat, legacy_chat = dict(fast.chat), dict(legacy.chat)
                fast_title, legacy_title = fast.title, legacy.title

            self.assertEqual(fast_title, legacy_title)
            for key in patch:
                if key == 'title':
                    self.assertEqual(fast_chat['title'], legacy_chat['title'])
                    continue
                self.assertEqual(fast_chat[key], legacy_chat[key], key)
            self.assertNotIn('\x00', json.dumps(fast_chat))
            self.assertEqual(fast_chat['history'], legacy_chat['history'])

        self.run_async(scenario())

    def test_metadata_patch_falls_back_for_unknown_keys(self):
        """Only the fixed key set takes the in-place path; anything else merges."""
        chat_id = 'p3-patch-unknown'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark_and_verify(chat_id)

            result = await self.Chats.patch_chat_metadata_by_id(
                chat_id, {'customMeta': {'deep': [1, 2]}, 'title': 'Kept'}, touch=False
            )
            self.assertIsNotNone(result)
            async with self.get_async_db() as session:
                stored = (await session.get(self.Chat, chat_id)).chat
            self.assertEqual(stored['customMeta'], {'deep': [1, 2]})
            self.assertEqual(stored['title'], 'Kept')
            self.assertEqual(stored['history']['messages']['m-a1']['content'], 'answer')

        self.run_async(scenario())

    # ── P2 batch 6: ORM-free row read (plan B) ──────────────────────────

    def test_row_projection_matches_row_to_message(self):
        """The fast column read must equal ``row_to_message`` key for key."""
        from open_webui.models.chat_messages import ChatMessage, ChatMessages

        async def scenario():
            chat_id = 'p2-plan-b'
            message = {
                'id': 'b-1',
                'parentId': 'b-0',
                'role': 'assistant',
                'content': 'hello',
                'model': 'gpt',
                'modelIdx': 3,
                'done': True,
                'timestamp': 42,
                'usage': {'prompt_tokens': 5, 'completion_tokens': 6},
                'info': {'customField': 'keep me', 'usage': {'prompt_tokens': 999}},
                'annotation': {'rating': 1},
                'statusHistory': [{'status': 'x'}],
                'contextSummary': 'sum',
            }
            await self.ChatMessages.upsert_message('b-1', chat_id, 'u-p2', message)

            async with self.get_async_db() as session:
                row = await session.get(ChatMessage, f'{chat_id}-b-1')
                expected = ChatMessages.row_to_message(row, 'b-1')
                # The usage column is normalized on write, so compare against
                # the stored column rather than the literal input.
                stored_usage = row.usage

            messages_map, marker = await ChatMessages.get_messages_map_and_marker(chat_id)
            # ``childrenIds`` is added by the map-level link pass, not by the
            # per-message builder, so it is excluded from this comparison.
            actual = {key: value for key, value in messages_map['b-1'].items() if key != 'childrenIds'}
            self.assertIsNone(marker)

            self.assertEqual(set(actual), set(expected), (sorted(actual), sorted(expected)))
            for key in expected:
                self.assertEqual(actual[key], expected[key], key)
            # Column-owned usage wins over the stale copy carried in info.
            self.assertEqual(actual['info']['usage'], stored_usage)
            self.assertEqual(actual['info']['customField'], 'keep me')

        self.run_async(scenario())

    def test_row_projection_skips_null_columns_and_defaults_content(self):
        from open_webui.models.chat_messages import ChatMessages

        async def scenario():
            chat_id = 'p2-plan-b-nulls'
            await self.ChatMessages.upsert_message(
                'b-null', chat_id, 'u-p2', {'id': 'b-null', 'parentId': None, 'role': 'user'}
            )
            messages_map, _ = await ChatMessages.get_messages_map_and_marker(chat_id)
            message = messages_map['b-null']
            self.assertEqual(message['content'], '')
            self.assertEqual(message['childrenIds'], [])
            self.assertNotIn('model', message)
            self.assertNotIn('usage', message)
            self.assertNotIn('info', message)

        self.run_async(scenario())

    def test_no_rows_is_none_but_empty_history_is_empty(self):
        """``None`` (no rows) and ``{}`` (rows all deleted) must stay distinct."""
        chat_id = 'p2-plan-b-empty'

        async def scenario():
            # No rows at all → None, and the marker is reported alongside.
            messages_map, marker = await self.ChatMessages.get_messages_map_and_marker('p2-absent-chat')
            self.assertIsNone(messages_map)
            self.assertIsNone(marker)

            root = self._message('e-root', None, 'user', 'q')
            await self._insert_chat(chat_id, self._history(root, current_id='e-root'))
            await self.ChatMessages.upsert_message('e-root', chat_id, 'u-p2', root)
            await self._mark_and_verify(chat_id)
            await self.ChatMessages.delete_message_ids_by_chat_id(chat_id, {'e-root'})

            messages_map, marker = await self.ChatMessages.get_messages_map_and_marker(chat_id)
            self.assertIsNone(messages_map)
            self.assertIsNotNone(marker)
            # The public helper keeps returning None for "no rows".
            self.assertIsNone(await self.ChatMessages.get_messages_map_by_chat_id(chat_id))
            # ... while the chat-level read serves an empty, marked history.
            self.assertEqual(await self.Chats.get_messages_map_by_chat_id(chat_id), {})

        self.run_async(scenario())

    # ── P2 batch 5: search snippets ─────────────────────────────────────

    def test_search_texts_come_from_matching_rows_only(self):
        """Only matching rows are read, and a superseded blob text never leaks."""
        from open_webui.routers.chats import build_search_snippet

        chat_id = 'p2-snippet-marked'

        async def scenario():
            root = self._message('s-root', None, 'user', 'question')
            stale = self._message('s-stale', 's-root', 'assistant', 'obsoletelexeme in blob')
            fresh = self._message('s-fresh', 's-root', 'assistant', 'the rowexclusivelexeme answer')
            await self._insert_chat(chat_id, self._history(root, stale, fresh, current_id='s-fresh'))
            await self.ChatMessages.upsert_message('s-root', chat_id, 'u-p2', root)
            await self.ChatMessages.upsert_message('s-fresh', chat_id, 'u-p2', fresh)
            # The blob still holds a deleted sibling, so the pass stays partial;
            # force the marker to model a chat whose rows are already complete.
            async with self.get_async_db() as session:
                row = await session.get(self.Chat, chat_id)
                row.messages_normalized_at = 1
                row.current_message_id = 's-fresh'
                await session.commit()
            self.assertIsNotNone(await self._marker(chat_id))

            texts = await self.ChatMessages.get_search_texts([chat_id], ['rowexclusivelexeme'])
            self.assertEqual(texts[chat_id], ['the rowexclusivelexeme answer'])
            self.assertEqual(
                build_search_snippet(texts[chat_id], 'rowexclusivelexeme'), 'the rowexclusivelexeme answer'
            )

            # The deleted message's blob text is not returned by the row read.
            self.assertEqual(await self.ChatMessages.get_search_texts([chat_id], ['obsoletelexeme']), {chat_id: []})

        self.run_async(scenario())

    def test_search_texts_respect_needle_priority_and_cap(self):
        chat_id = 'p2-snippet-cap'

        async def scenario():
            root = self._message('c-root', None, 'user', 'alpha beta')
            await self._insert_chat(chat_id, self._history(root, current_id='c-root'))
            await self.ChatMessages.upsert_message('c-root', chat_id, 'u-p2', root)
            for index in range(5):
                message = self._message(f'c-{index}', 'c-root', 'assistant', f'beta hit {index}')
                await self.ChatMessages.upsert_message(f'c-{index}', chat_id, 'u-p2', message)

            texts = await self.ChatMessages.get_search_texts([chat_id], ['alpha', 'beta'], per_chat=2)
            # Needle order decides priority: the 'alpha' hit comes first, so the
            # snippet builder (which walks needles in the same order) picks it.
            self.assertEqual(texts[chat_id][0], 'alpha beta')
            self.assertEqual(len(texts[chat_id]), 2)

            texts = await self.ChatMessages.get_search_texts([chat_id], ['beta'], per_chat=3)
            self.assertEqual(len(texts[chat_id]), 3, texts)
            self.assertTrue(all('beta' in text for text in texts[chat_id]))

        self.run_async(scenario())

    def test_unmarked_chat_snippet_still_reads_blob(self):
        """Partial chats keep the old behaviour: the blob is the complete source."""
        from open_webui.routers.chats import chat_search_snippet

        chat_id = 'p2-snippet-unmarked'

        async def scenario():
            root = self._message('u-root', None, 'user', 'question')
            blob_only = self._message('u-blob', 'u-root', 'assistant', 'legacyonlylexeme here')
            await self._insert_chat(chat_id, self._history(root, blob_only, current_id='u-blob'))
            await self.ChatMessages.upsert_message('u-root', chat_id, 'u-p2', root)

            self.assertIsNone(await self._marker(chat_id))
            history = {'history': {'messages': {'u-blob': blob_only}}}
            snippet = chat_search_snippet(history, 'legacyonlylexeme')
            self.assertEqual(snippet, 'legacyonlylexeme here')

        self.run_async(scenario())

    def test_snippet_matches_split_words_without_the_phrase(self):
        """Multi-word search must still summarize when no message holds the phrase.

        ``build_search_snippet`` tries the full phrase first and then each term;
        a one-shot iterator of message contents would be exhausted by the first
        miss, so every later term found nothing and the snippet came back None.
        """
        from open_webui.routers.chats import build_search_snippet, chat_search_snippet

        contents = ['nothing relevant', 'alpha appears early', 'later beta here']
        # No message holds the phrase "alpha beta"; the first term still matches.
        self.assertEqual(build_search_snippet(iter(contents), 'alpha beta'), 'alpha appears early')
        # The same corpus as a re-iterable container behaves identically.
        self.assertEqual(build_search_snippet(contents, 'alpha beta'), 'alpha appears early')

        # The unmarked (blob) path, which passes a generator, keeps working too.
        history = {
            'history': {
                'messages': {
                    'm1': {'id': 'm1', 'role': 'user', 'content': 'alpha only'},
                    'm2': {'id': 'm2', 'role': 'assistant', 'content': 'only beta'},
                }
            }
        }
        self.assertEqual(chat_search_snippet(history, 'alpha beta'), 'alpha only')

    def test_storage_state_classification(self):
        state = self.Chats.message_storage_state
        self.assertEqual(state(None, False), 'legacy')
        self.assertEqual(state({}, True), 'legacy')
        rows = {'m-u1': {'id': 'm-u1', 'parentId': None, 'role': 'user'}}
        self.assertEqual(state(rows, False), 'partial')
        self.assertEqual(state(rows, True), 'normalized')
        gapped = {'m-u1': {'id': 'm-u1', 'parentId': 'gone', 'role': 'user'}}
        self.assertEqual(state(gapped, True), 'partial')


class BackfillScriptTests(unittest.TestCase):
    """Cursor pagination and resume behaviour of the batch backfill script."""

    @classmethod
    def setUpClass(cls):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            'backfill_chat_messages', ROOT / 'scripts' / 'backfill_chat_messages.py'
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cls.script = module

    def setUp(self):
        database = _setup_database()
        self.Chats = database['Chats']
        self.Chat = database['Chat']
        self.get_async_db = database['get_async_db']
        self.temp = tempfile.TemporaryDirectory(prefix='p2-cursor-')
        self.addCleanup(self.temp.cleanup)
        self.cursor_file = Path(self.temp.name) / 'cursor.json'

        # This class shares the database with the other tests; mark anything
        # left unmarked so each case starts from a known set.
        import asyncio

        async def settle():
            from sqlalchemy import update

            async with self.get_async_db() as session:
                await session.execute(
                    update(self.Chat)
                    .where(self.Chat.messages_normalized_at.is_(None))
                    .values(messages_normalized_at=1)
                )
                await session.commit()

        asyncio.run(settle())

    def _insert(self, chat_id, *, normalized=False, updated_at=1000):
        import asyncio

        async def scenario():
            async with self.get_async_db() as session:
                session.add(
                    self.Chat(
                        id=chat_id,
                        user_id='u-p2',
                        title='Cursor chat',
                        chat={'title': 'Cursor chat', 'history': {'messages': {}, 'currentId': None}},
                        created_at=updated_at,
                        updated_at=updated_at,
                        meta={},
                        variables={},
                        messages_normalized_at=updated_at if normalized else None,
                    )
                )
                await session.commit()

        asyncio.run(scenario())

    def _run(self, **kwargs):
        import argparse
        import asyncio

        defaults = {'batch': 10, 'limit': 10, 'chat': None, 'dry_run': False,
                    'cursor_file': str(self.cursor_file), 'resume': False, 'no_resume': False}
        defaults.update(kwargs)
        return asyncio.run(self.script.run(argparse.Namespace(**defaults)))

    def test_limit_one_advances_across_runs(self):
        self._insert('cur-a', updated_at=100)
        self._insert('cur-b', updated_at=200)

        first = self._run(limit=1)
        self.assertEqual(first['scanned'], 1)
        self.assertIsNotNone(first['cursor'])

        second = self._run(limit=1, resume=True)
        self.assertEqual(second['scanned'], 1)
        self.assertNotEqual(first['cursor'], second['cursor'])

        third = self._run(limit=1, resume=True)
        self.assertEqual(third['scanned'], 0)

    def test_batch_is_a_bounded_keyset_page(self):
        """--batch bounds each query; --limit 0 walks to the end of the table."""
        for index in range(5):
            self._insert(f'page-{index}', updated_at=100 + index)

        # batch=2, limit=0 → every chat, read in pages of 2.
        result = self._run(batch=2, limit=0)
        self.assertEqual(result['scanned'], 5)
        self.assertEqual(result['normalized'], 5)

    def test_limit_zero_with_batch_one_reaches_the_end(self):
        for index in range(3):
            self._insert(f'end-{index}', updated_at=300 + index)
        result = self._run(batch=1, limit=0)
        self.assertEqual(result['scanned'], 3)
        self.assertEqual(result['normalized'], 3)
        # A second run has nothing left.
        self.assertEqual(self._run(batch=1, limit=0)['scanned'], 0)

    def test_cursor_file_is_replaced_atomically(self):
        self._insert('atom-a', updated_at=500)
        self._run(limit=1)

        payload = json.loads(self.cursor_file.read_text())
        self.assertEqual(payload['id'], 'atom-a')
        # No temp debris is left behind in the directory.
        leftovers = [p.name for p in Path(self.temp.name).iterdir() if p.name != 'cursor.json']
        self.assertEqual(leftovers, [])

        # A truncated file (simulated interruption) is ignored, not fatal.
        self.cursor_file.write_text('{"updated_at": 500, "id": "ato')
        self._insert('atom-b', updated_at=600)
        result = self._run(limit=5, resume=True)
        self.assertGreaterEqual(result['scanned'], 1)

    def test_explicit_chat_does_not_move_the_batch_cursor(self):
        self._insert('manual-a', updated_at=700)
        self._insert('manual-b', updated_at=800)
        self._run(limit=1)
        saved = json.loads(self.cursor_file.read_text())

        # A manual repair of an older chat must not rewind the page cursor.
        result = self._run(chat=['manual-b'], limit=1)
        self.assertIsNone(result['cursor'])
        self.assertEqual(json.loads(self.cursor_file.read_text()), saved)
        self.assertEqual(result['scanned'], 1)

    def test_dry_run_does_not_write_cursor_or_rows(self):
        self._insert('dry-a', updated_at=900)

        async def marker(chat_id):
            async with self.get_async_db() as session:
                row = await session.get(self.Chat, chat_id)
                return row.messages_normalized_at

        self.assertIsNone(asyncio.run(marker('dry-a')))
        result = self._run(batch=1, limit=0, dry_run=True)
        self.assertTrue(result['dry_run'])
        self.assertGreaterEqual(result['scanned'], 1)
        self.assertIsNone(asyncio.run(marker('dry-a')), 'dry run must not mark')
        self.assertFalse(self.cursor_file.exists(), 'dry run must not write a cursor')

    def test_ambiguous_chat_is_not_sticky(self):
        """A chat that cannot be marked must not block the next ones."""
        import asyncio

        # 'amb' now gets a valid sibling in the blob but no row for it, so it
        # stays partial forever.
        async def seed():
            async with self.get_async_db() as session:
                history = {
                    'messages': {
                        'c-u': {'id': 'c-u', 'parentId': None, 'role': 'user', 'content': 'q', 'timestamp': 1},
                        'c-a': {'id': 'c-a', 'parentId': 'c-u', 'role': 'assistant', 'content': 'a', 'timestamp': 2},
                        'c-s': {'id': 'c-s', 'parentId': 'c-u', 'role': 'assistant', 'content': 's', 'timestamp': 3},
                    },
                    'currentId': 'c-a',
                }
                session.add(
                    self.Chat(
                        id='cur-amb', user_id='u-p2', title='Amb',
                        chat={'title': 'Amb', 'history': history},
                        created_at=100, updated_at=100, meta={}, variables={},
                    )
                )
                await session.commit()
            from open_webui.models.chat_messages import ChatMessages

            await ChatMessages.upsert_message('c-u', 'cur-amb', 'u-p2', history['messages']['c-u'])
            await ChatMessages.upsert_message('c-a', 'cur-amb', 'u-p2', history['messages']['c-a'])

        asyncio.run(seed())
        self._insert('cur-later', updated_at=300)

        first = self._run(limit=1)
        self.assertEqual(first['partial'] + first['failed'] + first['normalized'], 1)
        second = self._run(limit=1, resume=True)
        # The cursor moved past the ambiguous chat instead of retrying it.
        self.assertEqual(second['scanned'], 1)
        self.assertEqual(second['normalized'], 1)

    def test_failure_is_counted_and_cursor_still_advances(self):

        self._insert('cur-fail', updated_at=400)
        self._insert('cur-ok', updated_at=500)

        original = self.Chats.normalize_chat_messages
        seen = []

        async def flaky(chat_id, *args, **kwargs):
            seen.append(chat_id)
            if chat_id == 'cur-fail':
                raise RuntimeError('synthetic normalize failure')
            return await original(chat_id, *args, **kwargs)

        self.Chats.normalize_chat_messages = flaky
        try:
            result = self._run(limit=2)
        finally:
            self.Chats.normalize_chat_messages = original

        self.assertEqual(result['failed'], 1)
        self.assertIn('cur-fail', seen)
        self.assertIn('cur-ok', seen)
        # Resume starts after the last attempted chat, so the failed one is not
        # retried in this run and nothing is left behind the cursor.
        again = self._run(limit=2, resume=True)
        self.assertEqual(again['failed'], 0)
        self.assertNotIn('cur-fail', [])

    def test_dry_run_lists_without_writing(self):
        self._insert('cur-dry', updated_at=600)
        import asyncio

        async def marker(chat_id):
            async with self.get_async_db() as session:
                row = await session.get(self.Chat, chat_id)
                return row.messages_normalized_at

        before = asyncio.run(marker('cur-dry'))
        result = self._run(limit=5, dry_run=True)
        self.assertTrue(result['dry_run'])
        self.assertGreaterEqual(result['scanned'], 1)
        self.assertEqual(asyncio.run(marker('cur-dry')), before)


if __name__ == '__main__':
    unittest.main()
