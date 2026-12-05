"""P2: explicit per-message delta writes for marked (row-authoritative) chats.

Runs against a disposable SQLite database created by the real Alembic chain.
Covers the frontend write shapes that must keep working once a chat's messages
are row-authoritative:

- a plain field edit reaches the row and never the embedded blob;
- a deleted message re-sent by a stale snapshot is not resurrected;
- a still-generating assistant message is not overwritten (only completed);
- a new message (Save As Copy / a branch) is inserted and linked to its parent;
- a voice insertion can re-parent the next user message in the same delta;
- another participant's message, ownership, role and ordering are protected;
- a stale ``base_updated_at`` skips a row that changed after the snapshot;
- an unmarked chat keeps the legacy history-merge contract.

Run: ``python -m unittest tests.test_chat_marked_message_delta -v``
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from fastapi import HTTPException  # noqa: E402


# The async engine is a process-wide singleton built at import time from
# DATABASE_URL, so every database-backed test module must share one file. The
# first module to run owns the temporary directory; the directory outlives the
# process (a TemporaryDirectory finalizer removes it), so no module can pull the
# database out from under another.
_DATABASE = {}


def _setup_database():
    if _DATABASE:
        return _DATABASE

    temporary = tempfile.TemporaryDirectory(prefix='owui-p2-delta-')
    root = Path(temporary.name)
    (root / 'data').mkdir()
    os.environ.update(
        {
            'DATA_DIR': str(root / 'data'),
            'STATIC_DIR': str(root / 'static'),
            'DATABASE_URL': f'sqlite:///{root / "data" / "webui.db"}',
            'WEBUI_SECRET_KEY': 'p2-test-secret',
            'ENABLE_OPENAI_API': 'False',
            'ENABLE_DB_MIGRATIONS': 'True',
        }
    )
    if str(ROOT / 'backend') not in sys.path:
        sys.path.insert(0, str(ROOT / 'backend'))

    from open_webui.config import run_migrations

    run_migrations()
    _DATABASE.update(temporary=temporary)
    return _DATABASE


class MarkedMessageDeltaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = _setup_database()['temporary']

        from open_webui.internal.db import get_async_db
        from open_webui.models.chat_messages import ChatMessages
        from open_webui.models.chats import Chat, ChatMessageDelta, Chats

        cls.get_async_db = staticmethod(get_async_db)
        cls.ChatMessages = ChatMessages
        cls.Chat = Chat
        cls.Chats = Chats
        cls.ChatMessageDelta = ChatMessageDelta

    @classmethod
    def tearDownClass(cls):
        # The database is shared with other modules in this process; it is
        # removed when the process ends.
        pass

    def run_async(self, coroutine):
        return asyncio.run(coroutine)

    # ── helpers ──────────────────────────────────────────────────────────

    class User:
        id = 'u-p2'
        name = 'P2'
        role = 'user'

    def _message(self, message_id, parent_id, role, content, **extra):
        message = {
            'id': message_id,
            'parentId': parent_id,
            'childrenIds': [],
            'role': role,
            'content': content,
            'timestamp': 1700000000,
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

    async def _blob(self, chat_id):
        async with self.get_async_db() as session:
            row = await session.get(self.Chat, chat_id)
            return row.chat

    async def _chat_row(self, chat_id):
        async with self.get_async_db() as session:
            return await session.get(self.Chat, chat_id)

    async def _mark(self, chat_id):
        state = await self.Chats.normalize_chat_messages(chat_id)
        self.assertEqual(state, 'normalized')
        self.assertIsNotNone((await self._chat_row(chat_id)).messages_normalized_at)

    _OMITTED = object()

    def _delta(self, messages=None, current_id=_OMITTED, base_updated_at=None):
        """Build a delta the way the client does: ``currentId`` only when it moved."""
        body = {'messages': messages or {}}
        if current_id is not self._OMITTED:
            body['currentId'] = current_id
        if base_updated_at is not None:
            body['base_updated_at'] = base_updated_at
        return self.ChatMessageDelta(**body)

    # ── request contract ────────────────────────────────────────────────

    def test_chat_form_accepts_frontend_delta_body(self):
        """The POST body is the existing one plus an optional ``message_delta``."""
        from open_webui.models.chats import ChatForm

        body = {
            'chat': {'history': {'messages': {}, 'currentId': None}, 'messages': []},
            'message_delta': {
                'messages': {'m-a1': {'content': 'edited'}},
                'currentId': 'm-a1',
                'base_updated_at': 1700000000,
            },
        }
        form = ChatForm.model_validate(body)
        self.assertEqual(form.message_delta.messages, {'m-a1': {'content': 'edited'}})
        self.assertEqual(form.message_delta.currentId, 'm-a1')
        self.assertEqual(form.message_delta.base_updated_at, 1700000000)

        # An old client sends the same body without the delta: unchanged.
        legacy = ChatForm.model_validate({'chat': {'history': {'messages': {}}}})
        self.assertIsNone(legacy.message_delta)

    # ── marked chat: field edits ────────────────────────────────────────

    def test_marked_delta_edits_row_only(self):
        chat_id = 'p2-delta-edit'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'old')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)
            blob_before = await self._blob(chat_id)

            chat = await self.Chats.apply_message_delta_by_id(
                chat_id,
                self._delta({'m-a1': {'content': 'edited by user'}}),
                user=self.User(),
            )

            self.assertEqual(chat.chat['history']['messages']['m-a1']['content'], 'edited by user')
            self.assertEqual(chat.current_message_id, 'm-a1')
            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a1']['content'], 'edited by user')
            # The embedded blob is never rewritten for a marked chat.
            self.assertEqual(await self._blob(chat_id), blob_before)

        self.run_async(scenario())

    def test_marked_delta_rating_and_original_content_land_in_ext(self):
        chat_id = 'p2-delta-rating'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)

            await self.Chats.apply_message_delta_by_id(
                chat_id,
                self._delta(
                    {'m-a1': {'annotation': {'rating': 1}, 'originalContent': 'answer'}}
                ),
                user=self.User(),
            )
            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a1']['annotation'], {'rating': 1})
            self.assertEqual(rows['m-a1']['originalContent'], 'answer')
            self.assertEqual(rows['m-a1']['content'], 'answer')

        self.run_async(scenario())

    # ── marked chat: stale snapshot guards ──────────────────────────────

    def test_marked_delta_clears_ext_field_with_null(self):
        """A cleared ext-backed field is removed, not left at its old value."""
        chat_id = 'p2-delta-clear'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message(
                'm-a1', 'm-u1', 'assistant', 'edited', originalContent='answer'
            )
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)
            self.assertEqual(
                (await self._rows(chat_id))['m-a1']['originalContent'], 'answer'
            )

            await self.Chats.apply_message_delta_by_id(
                chat_id,
                self._delta({'m-a1': {'originalContent': None, 'content': 'edited'}}),
                user=self.User(),
            )

            message = (await self._rows(chat_id))['m-a1']
            self.assertNotIn('originalContent', message)
            self.assertEqual(message['content'], 'edited')

        self.run_async(scenario())

    def test_marked_delta_cannot_resurrect_deleted_message(self):
        chat_id = 'p2-delta-resurrect'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', timestamp=100)
            deleted = self._message('m-a1', 'm-u1', 'assistant', 'deleted', timestamp=101)
            kept = self._message('m-a2', 'm-u1', 'assistant', 'kept', timestamp=102)
            await self._insert_chat(
                chat_id, self._history(prompt, deleted, kept, current_id='m-a2')
            )
            await self._mark(chat_id)
            await self.ChatMessages.delete_message_ids_by_chat_id(chat_id, {'m-a1'})

            # A batch that still names a deleted message is refused as a whole:
            # the good edit in the same delta is rolled back, not half applied.
            with self.assertRaises(HTTPException) as refused:
                await self.Chats.apply_message_delta_by_id(
                    chat_id,
                    self._delta({'m-a1': deleted, 'm-a2': {'content': 'row truth'}}),
                    user=self.User(),
                )
            self.assertEqual(refused.exception.status_code, 409)
            self.assertEqual(refused.exception.detail['skipped'], {'m-a1': 'stale'})

            rows = await self._rows(chat_id)
            self.assertEqual(set(rows), {'m-u1', 'm-a2'})
            self.assertEqual(rows['m-a2']['content'], 'kept')

            # The same edit on its own is a legitimate field edit.
            await self.Chats.apply_message_delta_by_id(
                chat_id, self._delta({'m-a2': {'content': 'row truth'}}), user=self.User()
            )
            self.assertEqual((await self._rows(chat_id))['m-a2']['content'], 'row truth')

        self.run_async(scenario())

    def test_marked_delta_skips_generating_message_until_completion(self):
        chat_id = 'p2-delta-generating'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'partial', done=False)
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)

            with self.assertRaises(HTTPException) as refused:
                await self.Chats.apply_message_delta_by_id(
                    chat_id,
                    self._delta({'m-a1': {'content': 'stale overwrite', 'done': False}}),
                    user=self.User(),
                )
            self.assertEqual(refused.exception.status_code, 409)
            self.assertEqual(refused.exception.detail['skipped'], {'m-a1': 'still_generating'})
            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a1']['content'], 'partial')
            self.assertFalse(rows['m-a1']['done'])

            await self.Chats.apply_message_delta_by_id(
                chat_id,
                self._delta({'m-a1': {'content': 'final text', 'done': True}}),
                user=self.User(),
            )
            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a1']['content'], 'final text')
            self.assertTrue(rows['m-a1']['done'])

        self.run_async(scenario())

    def test_marked_delta_respects_base_updated_at(self):
        chat_id = 'p2-delta-base'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'old')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)
            row_updated_at = (await self.ChatMessages.get_message_by_id(f'{chat_id}-m-a1')).updated_at

            # Built from a snapshot older than the row: refused with a reason,
            # not answered as if it had been saved.
            with self.assertRaises(HTTPException) as refused:
                await self.Chats.apply_message_delta_by_id(
                    chat_id,
                    self._delta({'m-a1': {'content': 'stale'}}, base_updated_at=row_updated_at - 1),
                    user=self.User(),
                )
            self.assertEqual(refused.exception.status_code, 409)
            self.assertEqual(refused.exception.detail['code'], 'chat_message_delta_not_applied')
            self.assertEqual(refused.exception.detail['skipped'], {'m-a1': 'conflict'})
            self.assertEqual((await self._rows(chat_id))['m-a1']['content'], 'old')

            # Built from the current version: applied.
            await self.Chats.apply_message_delta_by_id(
                chat_id,
                self._delta({'m-a1': {'content': 'fresh'}}, base_updated_at=row_updated_at),
                user=self.User(),
            )
            self.assertEqual((await self._rows(chat_id))['m-a1']['content'], 'fresh')

        self.run_async(scenario())

    # ── marked chat: new messages and tree edges ────────────────────────

    def test_marked_delta_inserts_copy_and_links_parent(self):
        chat_id = 'p2-delta-copy'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)
            blob_before = await self._blob(chat_id)

            chat = await self.Chats.apply_message_delta_by_id(
                chat_id,
                self._delta(
                    {
                        'm-copy': {
                            'role': 'assistant',
                            'parentId': 'm-u1',
                            'content': 'copied answer',
                            'timestamp': int(time.time()),
                            # A client-supplied tree must not be trusted.
                            'childrenIds': ['m-u1'],
                            'user_id': 'someone-else',
                        }
                    },
                    current_id='m-copy',
                ),
                user=self.User(),
            )

            rows = await self._rows(chat_id)
            self.assertIn('m-copy', rows)
            self.assertEqual(rows['m-copy']['parentId'], 'm-u1')
            self.assertEqual(rows['m-copy']['user_id'], 'u-p2')
            self.assertIn('m-copy', rows['m-u1']['childrenIds'])
            self.assertIsNone(rows['m-u1'].get('parentId'))
            self.assertEqual(chat.current_message_id, 'm-copy')
            self.assertEqual((await self._chat_row(chat_id)).current_message_id, 'm-copy')
            self.assertEqual(await self._blob(chat_id), blob_before)

        self.run_async(scenario())

    def test_marked_delta_voice_insert_reparents_next_message(self):
        chat_id = 'p2-delta-voice'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            next_prompt = self._message('m-u2', 'm-a1', 'user', 'next question')
            await self._insert_chat(
                chat_id, self._history(prompt, reply, next_prompt, current_id='m-u2')
            )
            await self._mark(chat_id)

            chat = await self.Chats.apply_message_delta_by_id(
                chat_id,
                self._delta(
                    {
                        'm-voice': {
                            'role': 'assistant',
                            'parentId': 'm-a1',
                            'content': 'spoken reply',
                            'timestamp': int(time.time()),
                        },
                        'm-u2': {'parentId': 'm-voice'},
                    },
                    current_id='m-voice',
                ),
                user=self.User(),
            )

            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-voice']['parentId'], 'm-a1')
            self.assertEqual(rows['m-u2']['parentId'], 'm-voice')
            self.assertEqual(rows['m-a1']['childrenIds'], ['m-voice'])
            self.assertEqual(rows['m-voice']['childrenIds'], ['m-u2'])
            self.assertEqual(rows['m-u2']['content'], 'next question')
            self.assertEqual(chat.current_message_id, 'm-voice')

        self.run_async(scenario())

    def test_marked_delta_rejects_cycle(self):
        chat_id = 'p2-delta-cycle'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)

            with self.assertRaises(HTTPException) as refused:
                await self.Chats.apply_message_delta_by_id(
                    chat_id,
                    self._delta({'m-u1': {'parentId': 'm-a1', 'content': 'q'}}),
                    user=self.User(),
                )
            self.assertEqual(refused.exception.detail['skipped'], {'m-u1': 'invalid_parent'})
            rows = await self._rows(chat_id)
            self.assertIsNone(rows['m-u1'].get('parentId'))
            self.assertEqual(rows['m-u1']['content'], 'q')

        self.run_async(scenario())

    def test_batch_reparent_is_validated_by_its_final_links(self):
        """Several legitimate moves together are judged by the resulting tree.

        ``A -> C`` looks like a cycle against the links before the batch
        (``C -> B -> A``), yet the batch also moves ``C`` under ``R``, so the
        final graph is a forest and must be accepted.
        """
        chat_id = 'p3-batch-reparent'

        async def scenario():
            root = self._message('r-root', None, 'user', 'root')
            a = self._message('m-a', 'r-root', 'assistant', 'a')
            b = self._message('m-b', 'm-a', 'user', 'b')
            c = self._message('m-c', 'm-b', 'assistant', 'c')
            await self._insert_chat(chat_id, self._history(root, a, b, c, current_id='m-c'))
            await self._mark(chat_id)

            chat = await self.Chats.apply_message_delta_by_id(
                chat_id,
                self._delta(
                    {
                        'm-a': {'parentId': 'm-c'},
                        'm-c': {'parentId': 'r-root'},
                        'm-b': {'parentId': 'r-root'},
                    }
                ),
                user=self.User(),
            )

            history = chat.chat['history']['messages']
            self.assertEqual(history['m-a']['parentId'], 'm-c')
            self.assertEqual(history['m-c']['parentId'], 'r-root')
            self.assertEqual(history['m-b']['parentId'], 'r-root')
            self.assertEqual(sorted(history['r-root']['childrenIds']), ['m-b', 'm-c'])
            self.assertIn('m-a', history['m-c']['childrenIds'])
            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a']['parentId'], 'm-c')

        self.run_async(scenario())

    def test_batch_reparent_cycle_is_refused_atomically(self):
        """Two moves that only close a cycle together are refused as a batch."""
        chat_id = 'p3-batch-cycle'

        async def scenario():
            a = self._message('m-a', None, 'user', 'a')
            m = self._message('m-b', None, 'user', 'm')
            await self._insert_chat(chat_id, self._history(a, m, current_id='m-b'))
            await self._mark(chat_id)

            with self.assertRaises(HTTPException) as refused:
                await self.Chats.apply_message_delta_by_id(
                    chat_id,
                    self._delta({'m-a': {'parentId': 'm-b'}, 'm-b': {'parentId': 'm-a'}}),
                    user=self.User(),
                )
            self.assertEqual(refused.exception.status_code, 409)
            self.assertEqual(set(refused.exception.detail['skipped'].values()), {'invalid_parent'})

            rows = await self._rows(chat_id)
            self.assertIsNone(rows['m-a'].get('parentId'))
            self.assertIsNone(rows['m-b'].get('parentId'))

            # A move that would put a row under its own descendant is refused
            # on its own too.
            root = self._message('r-root', None, 'user', 'root')
            child = self._message('c-1', 'r-root', 'assistant', 'child')
            await self._insert_chat('p3-batch-cycle-2', self._history(root, child, current_id='c-1'))
            await self._mark('p3-batch-cycle-2')
            with self.assertRaises(HTTPException) as refused:
                await self.Chats.apply_message_delta_by_id(
                    'p3-batch-cycle-2',
                    self._delta({'r-root': {'parentId': 'c-1'}}),
                    user=self.User(),
                )
            self.assertEqual(refused.exception.detail['skipped'], {'r-root': 'invalid_parent'})

        self.run_async(scenario())

    def test_unmarked_delta_keeps_server_produced_fields(self):
        """An unmarked delta edit must not overwrite fields it did not name."""
        chat_id = 'p3-unmarked-delta-fields'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = {
                **self._message('m-a1', 'm-u1', 'assistant', 'answer', done=True),
                'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'answer'}]}],
                'usage': {'prompt_tokens': 3, 'completion_tokens': 4},
                'statusHistory': [{'status': 'in_progress'}, {'status': 'completed'}],
                'info': {'customField': 'keep me'},
                'files': [{'type': 'note', 'id': 'note-1'}],
                'model': 'bench-model',
                'modelIdx': 0,
            }
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            self.assertIsNone((await self._chat_row(chat_id)).messages_normalized_at)

            chat = await self.Chats.apply_message_delta_by_id(
                chat_id, self._delta({'m-a1': {'content': 'edited by the client'}}), user=self.User()
            )
            message = chat.chat['history']['messages']['m-a1']
            self.assertEqual(message['content'], 'edited by the client')
            # Everything the delta did not name survives untouched.
            self.assertEqual(message['output'], reply['output'])
            self.assertEqual(message['usage'], reply['usage'])
            self.assertEqual(message['statusHistory'], reply['statusHistory'])
            self.assertEqual(message['info'], reply['info'])
            self.assertEqual(message['files'], reply['files'])
            self.assertEqual(message['model'], 'bench-model')
            self.assertEqual(message['modelIdx'], 0)
            self.assertTrue(message['done'])

        self.run_async(scenario())

    def test_marked_delta_refuses_unknown_current_id(self):
        """A pointer to a message the chat does not have is refused, not 200."""
        chat_id = 'p2-delta-pointer'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)

            with self.assertRaises(HTTPException) as refused:
                await self.Chats.apply_message_delta_by_id(
                    chat_id, self._delta({}, current_id='gone'), user=self.User()
                )
            self.assertEqual(refused.exception.status_code, 409)
            self.assertEqual(refused.exception.detail['code'], 'chat_message_delta_not_applied')
            self.assertEqual(refused.exception.detail['skipped'], {'currentId': 'unknown_current_id'})
            self.assertEqual((await self._chat_row(chat_id)).current_message_id, 'm-a1')

        self.run_async(scenario())

    def test_unmarked_tool_result_edit_writes_history_only(self):
        """The unmarked message-edit path must not touch turn metadata.

        ``edit_message_output`` (tool results, status updates) merges the edited
        message into the blob history; a copy of the turn's metadata handling in
        this branch would reference names it never received.
        """
        chat_id = 'p3-unmarked-message-edit'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self.ChatMessages.upsert_message('m-u1', chat_id, 'u-p2', prompt)
            await self.ChatMessages.upsert_message('m-a1', chat_id, 'u-p2', reply)
            self.assertIsNone((await self._chat_row(chat_id)).messages_normalized_at)

            async with self.Chats.edit_message_output(chat_id, 'm-a1') as message:
                self.assertIsNotNone(message)
                message['status'] = 'completed'
                message['content'] = 'tool result applied'

            stored = (await self.Chats.get_chat_by_id(chat_id)).chat
            self.assertEqual(stored['history']['messages']['m-a1']['content'], 'tool result applied')
            self.assertEqual(stored['history']['messages']['m-a1']['status'], 'completed')
            # The blob keeps its other keys untouched (no turn metadata appears).
            self.assertNotIn('models', stored)
            self.assertEqual(stored['tags'], [])

        self.run_async(scenario())

    def test_collaborator_turn_does_not_write_owner_metadata(self):
        """A non-owner continuation writes messages, never the owner's keys.

        The permission comes from a ``share_mode='continue'`` share plus a read
        grant, the same path ``get_accessible_chat_by_id`` accepts for writes.
        """
        chat_id = 'p3-collaborator-turn'
        owner_id = 'u-owner'
        collaborator = 'u-collaborator'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', user_id=owner_id)
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer', user_id=owner_id)
            await self._insert_chat(
                chat_id, self._history(prompt, reply, current_id='m-a1'), user_id=owner_id
            )
            await self._mark(chat_id)
            before_models = (await self._blob(chat_id)).get('models')

            from open_webui.models.access_grants import AccessGrants
            from open_webui.models.shared_chats import SharedChats

            shared = await SharedChats.create(chat_id, owner_id, share_mode='continue')
            self.assertIsNotNone(shared)
            await AccessGrants.grant_access(
                resource_type='shared_chat',
                resource_id=chat_id,
                principal_type='user',
                principal_id=collaborator,
                permission='read',
            )

            class Collaborator:
                id = collaborator
                name = 'Collaborator'
                role = 'user'

            await self.Chats.insert_chat_turn(
                chat_id,
                Collaborator(),
                {
                    'id': 'u-c1',
                    'parentId': 'm-a1',
                    'role': 'user',
                    'content': 'collaborator question',
                    'models': ['not-owner-model'],
                    'timestamp': int(time.time()),
                },
                [{'model_id': 'not-owner-model', 'message_id': 'a-c1'}],
                chat_fields=None,
                chat_variables=None,
            )
            self.assertEqual((await self._blob(chat_id)).get('models'), before_models)
            self.assertEqual((await self._rows(chat_id))['u-c1']['content'], 'collaborator question')

        self.run_async(scenario())

    def test_owner_turn_writes_metadata_in_the_same_transaction(self):
        """A marked owner turn stores models/files and variables with the turn."""
        chat_id = 'p3-owner-turn-metadata'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)

            await self.Chats.insert_chat_turn(
                chat_id,
                self.User(),
                {
                    'id': 'u-o1',
                    'parentId': 'm-a1',
                    'role': 'user',
                    'content': 'owner question',
                    'models': ['bench-model'],
                    'timestamp': int(time.time()),
                },
                [{'model_id': 'bench-model', 'message_id': 'a-o1'}],
                chat_fields={'models': ['bench-model', 'second-model']},
                chat_variables={'k': 'v'},
            )
            blob = await self._blob(chat_id)
            row = await self._chat_row(chat_id)
            self.assertEqual(blob['models'], ['bench-model', 'second-model'])
            self.assertEqual(row.variables, {'k': 'v'})
            # History stays row-authoritative.
            self.assertEqual(set(await self._rows(chat_id)), {'m-u1', 'm-a1', 'u-o1', 'a-o1'})

        self.run_async(scenario())

    def test_refused_change_rolls_back_the_whole_batch(self):
        """A refused change rolls back staged inserts, edits and the chat patch."""
        chat_id = 'p3-delta-atomic-batch'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)
            title_before = await self.Chats.get_chat_title_by_id(chat_id)

            with self.assertRaises(HTTPException) as refused:
                await self.Chats.apply_message_delta_by_id(
                    chat_id,
                    self._delta(
                        {
                            'm-a1': {'content': 'good edit'},
                            'a-new': {
                                'role': 'assistant',
                                'parentId': 'missing-parent',
                                'content': 'never lands',
                                'timestamp': int(time.time()) + 10,
                            },
                        }
                    ),
                    user=self.User(),
                    chat_patch={'title': 'never stored'},
                )
            self.assertEqual(refused.exception.status_code, 409)
            self.assertEqual(
                refused.exception.detail['skipped'], {'a-new': 'missing_parent'}, refused.exception.detail
            )

            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a1']['content'], 'answer')
            self.assertNotIn('a-new', rows)
            self.assertEqual(await self.Chats.get_chat_title_by_id(chat_id), title_before)

        self.run_async(scenario())

    def test_noop_and_idempotent_writes_still_answer_200(self):
        """Re-sending an applied edit, or the same pointer, is not a refusal."""
        chat_id = 'p3-delta-noop'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)

            # Same content again: the write is applied again, not refused.
            await self.Chats.apply_message_delta_by_id(
                chat_id, self._delta({'m-a1': {'content': 'answer'}}), user=self.User()
            )
            # Pointer set to the value it already has.
            chat = await self.Chats.apply_message_delta_by_id(
                chat_id, self._delta({}, current_id='m-a1'), user=self.User()
            )
            self.assertEqual(chat.current_message_id, 'm-a1')
            # Empty delta, nothing named at all.
            chat = await self.Chats.apply_message_delta_by_id(chat_id, self._delta({}), user=self.User())
            self.assertEqual(chat.current_message_id, 'm-a1')

        self.run_async(scenario())

    def test_pointer_null_semantics(self):
        """Omitted ``currentId`` keeps the pointer; explicit null cannot clear a tree."""
        chat_id = 'p3-delta-pointer-null'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)

            # Omitted: the pointer is untouched.
            await self.Chats.apply_message_delta_by_id(
                chat_id, self._delta({'m-a1': {'content': 'edited'}}), user=self.User()
            )
            self.assertEqual((await self._chat_row(chat_id)).current_message_id, 'm-a1')

            # Explicit null on a non-empty tree cannot be represented.
            with self.assertRaises(HTTPException) as refused:
                await self.Chats.apply_message_delta_by_id(
                    chat_id, self._delta({}, current_id=None), user=self.User()
                )
            self.assertEqual(refused.exception.detail['skipped'], {'currentId': 'cannot_clear'})
            self.assertEqual((await self._chat_row(chat_id)).current_message_id, 'm-a1')

            # On an empty tree it is the truthful pointer, so it is accepted.
            await self.ChatMessages.delete_message_ids_by_chat_id(chat_id, {'m-u1', 'm-a1'})
            chat = await self.Chats.apply_message_delta_by_id(
                chat_id, self._delta({}, current_id=None), user=self.User()
            )
            self.assertIsNone(chat.current_message_id)

        self.run_async(scenario())

    def test_chat_response_exposes_normalization_marker(self):
        """GET/POST return ``messages_normalized_at`` for authenticated readers."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from open_webui.routers import chats as chats_router
        from open_webui.utils.auth import get_verified_user

        marked_id = 'p3-marker-marked'
        plain_id = 'p3-marker-plain'
        user = self.User()

        async def seed():
            for chat_id, mark in ((marked_id, True), (plain_id, False)):
                prompt = self._message('m-u1', None, 'user', 'q')
                reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
                await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
                if mark:
                    await self._mark(chat_id)

        self.run_async(seed())

        app = FastAPI()
        app.state.redis = None
        app.include_router(chats_router.router, prefix='/api/v1/chats')
        app.dependency_overrides[get_verified_user] = lambda: user
        client = TestClient(app)

        # GET: marked carries the marker, unmarked is null and stays unmarked.
        marked = client.get(f'/api/v1/chats/{marked_id}').json()
        self.assertIn('messages_normalized_at', marked)
        self.assertIsNotNone(marked['messages_normalized_at'])
        plain = client.get(f'/api/v1/chats/{plain_id}').json()
        self.assertIn('messages_normalized_at', plain)
        self.assertIsNone(plain['messages_normalized_at'])
        # Reading never normalizes a chat (no implicit backfill).
        self.assertIsNone(self.run_async(self._chat_row(plain_id)).messages_normalized_at)

        # POST: a delta save reports the same marker for both.
        response = client.post(
            f'/api/v1/chats/{marked_id}',
            json={'chat': {}, 'message_delta': {'messages': {'m-a1': {'content': 'edited'}}}},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNotNone(response.json()['messages_normalized_at'])

        response = client.post(
            f'/api/v1/chats/{plain_id}',
            json={'chat': {}, 'message_delta': {'messages': {'m-a1': {'content': 'edited'}}}},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(response.json()['messages_normalized_at'])
        self.assertIsNone(self.run_async(self._chat_row(plain_id)).messages_normalized_at)

    # ── protected fields / ownership ────────────────────────────────────

    def test_marked_delta_protects_foreign_and_identity_fields(self):
        chat_id = 'p2-delta-protected'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q', user_id='u-p2')
            mine = self._message('m-a1', 'm-u1', 'assistant', 'mine', user_id='u-p2')
            theirs = self._message('m-a2', 'm-u1', 'assistant', 'theirs', user_id='u-other')
            await self._insert_chat(chat_id, self._history(prompt, mine, theirs, current_id='m-a2'))
            await self._mark(chat_id)

            with self.assertRaises(HTTPException) as refused:
                await self.Chats.apply_message_delta_by_id(
                    chat_id,
                    self._delta(
                        {
                            'm-a2': {'content': 'hijacked'},
                            'm-a1': {
                                'content': 'edited',
                                'user_id': 'u-other',
                                'role': 'user',
                                'timestamp': 1,
                                'childrenIds': [],
                            },
                        }
                    ),
                    user=self.User(),
                )
            self.assertEqual(refused.exception.detail['skipped'], {'m-a2': 'foreign_message'})

            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a2']['content'], 'theirs')
            self.assertEqual(rows['m-a1']['content'], 'mine')

            # My own message can still be edited on its own; the server-owned
            # identity fields are dropped from the patch.
            await self.Chats.apply_message_delta_by_id(
                chat_id,
                self._delta(
                    {
                        'm-a1': {
                            'content': 'edited',
                            'user_id': 'u-other',
                            'role': 'user',
                            'timestamp': 1,
                            'childrenIds': [],
                        }
                    }
                ),
                user=self.User(),
            )
            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a1']['content'], 'edited')
            self.assertEqual(rows['m-a1']['user_id'], 'u-p2')
            self.assertEqual(rows['m-a1']['role'], 'assistant')
            self.assertNotEqual(rows['m-a1']['timestamp'], 1)
            self.assertEqual(rows['m-a1']['childrenIds'], [])

        self.run_async(scenario())

    def test_post_chat_route_applies_delta(self):
        """``POST /api/v1/chats/{id}`` answers 200 and applies the delta."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from open_webui.routers import chats as chats_router
        from open_webui.utils.auth import get_verified_user

        chat_id = 'p2-delta-http'
        user = self.User()

        async def seed():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)

        self.run_async(seed())

        app = FastAPI()
        app.include_router(chats_router.router, prefix='/api/v1/chats')
        app.dependency_overrides[get_verified_user] = lambda: user
        client = TestClient(app)

        response = client.post(
            f'/api/v1/chats/{chat_id}',
            json={
                'chat': {'history': {'messages': {}, 'currentId': None}},
                'message_delta': {'messages': {'m-a1': {'content': 'edited via HTTP'}}},
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['chat']['history']['messages']['m-a1']['content'], 'edited via HTTP')
        self.assertEqual(self.run_async(self._rows(chat_id))['m-a1']['content'], 'edited via HTTP')

        # The same body against an unmarked chat keeps the legacy merge.
        plain_id = 'p2-delta-http-plain'

        async def seed_plain():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(plain_id, self._history(prompt, reply, current_id='m-a1'))

        self.run_async(seed_plain())
        response = client.post(
            f'/api/v1/chats/{plain_id}',
            json={
                'chat': {'history': {'messages': {}, 'currentId': None}},
                'message_delta': {'messages': {'m-a1': {'content': 'edited via HTTP'}}},
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()['chat']['history']['messages']['m-a1']['content'], 'edited via HTTP'
        )

    def test_refused_delta_does_not_persist_request_metadata(self):
        """Metadata arriving with a refused delta must not be applied alone.

        Both writes share one transaction on a marked chat: a delta that is
        entirely refused returns 409 and leaves ``models`` untouched.
        """
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from open_webui.routers import chats as chats_router
        from open_webui.utils.auth import get_verified_user

        chat_id = 'p3-delta-atomic'
        user = self.User()

        async def seed():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer', done=True)
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)

        self.run_async(seed())

        async def row_stamp():
            return (await self.ChatMessages.get_message_by_id(f'{chat_id}-m-a1')).updated_at

        app = FastAPI()
        app.include_router(chats_router.router, prefix='/api/v1/chats')
        app.dependency_overrides[get_verified_user] = lambda: user
        client = TestClient(app)

        stale_base = self.run_async(row_stamp()) - 1
        refused = client.post(
            f'/api/v1/chats/{chat_id}',
            json={
                'chat': {'models': ['never-stored']},
                'message_delta': {
                    'messages': {'m-a1': {'content': 'stale overwrite'}},
                    'base_updated_at': stale_base,
                },
            },
        )
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(refused.json()['detail']['code'], 'chat_message_delta_not_applied')
        self.assertEqual(refused.json()['detail']['skipped'], {'m-a1': 'conflict'})

        async def check():
            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a1']['content'], 'answer')
            async with self.get_async_db() as session:
                stored = (await session.get(self.Chat, chat_id)).chat
            self.assertNotEqual(stored.get('models'), ['never-stored'])

        self.run_async(check())

    def test_marked_chat_rejects_whole_history_save(self):
        """An old-style snapshot save on a marked chat fails loudly, writes nothing.

        Reporting success while the rows win would silently drop the caller's
        change; the response must be a recognizable refusal and no metadata
        (not even the title) may be half-applied.
        """
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from open_webui.models.chats import MARKED_CHAT_HISTORY_ERROR
        from open_webui.routers import chats as chats_router
        from open_webui.utils.auth import get_verified_user

        chat_id = 'p3-old-snapshot-marked'
        user = self.User()

        async def seed():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)

        self.run_async(seed())

        app = FastAPI()
        app.include_router(chats_router.router, prefix='/api/v1/chats')
        app.dependency_overrides[get_verified_user] = lambda: user
        client = TestClient(app)

        async def read_title():
            return await self.Chats.get_chat_title_by_id(chat_id)

        title_before = self.run_async(read_title())

        snapshot = client.post(
            f'/api/v1/chats/{chat_id}',
            json={
                'chat': {
                    'title': 'renamed by an old client',
                    'history': {
                        'messages': {
                            'm-u1': self._message('m-u1', None, 'user', 'q'),
                            'm-a1': self._message('m-a1', 'm-u1', 'assistant', 'stale answer'),
                        },
                        'currentId': 'm-a1',
                    },
                }
            },
        )

        self.assertEqual(snapshot.status_code, 409, snapshot.text)
        detail = snapshot.json()['detail']
        self.assertEqual(detail['code'], MARKED_CHAT_HISTORY_ERROR)
        self.assertTrue(detail['message'])

        async def check():
            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a1']['content'], 'answer')
            self.assertEqual(await self.Chats.get_chat_title_by_id(chat_id), title_before)

        self.run_async(check())

        # The real delta shape (no history) still applies on the same chat.
        delta = client.post(
            f'/api/v1/chats/{chat_id}',
            json={'chat': {}, 'message_delta': {'messages': {'m-a1': {'content': 'via delta'}}}},
        )
        self.assertEqual(delta.status_code, 200, delta.text)
        self.assertEqual(self.run_async(self._rows(chat_id))['m-a1']['content'], 'via delta')

        # An unmarked chat keeps accepting a whole-history save.
        plain_id = 'p3-old-snapshot-plain'
        prompt = self._message('m-u1', None, 'user', 'q')
        reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
        history = self._history(prompt, reply, current_id='m-a1')
        added = self._message('m-u2', 'm-a1', 'user', 'from a snapshot')
        history['messages']['m-u2'] = added
        history['currentId'] = 'm-u2'
        self.run_async(self._insert_chat(plain_id, self._history(prompt, reply, current_id='m-a1')))
        plain = client.post(f'/api/v1/chats/{plain_id}', json={'chat': {'history': history}})
        self.assertEqual(plain.status_code, 200, plain.text)
        self.assertIn(
            'm-u2', plain.json()['chat']['history']['messages']
        )

    def test_post_chat_route_applies_ui_shaped_delta_bodies(self):
        """Hand-written replicas of the UI write shapes all land.

        The five bodies below replicate what the frontend's
        ``chat-message-delta`` helpers produce (user edit, assistant edit with
        ``originalContent``, rating, Save As Copy, voice insert that re-parents
        the next user message). They are hand-written here, not generated from
        the frontend module, so they stay readable and stable; the generated
        bodies are exercised separately by ``delta-contract-probe.py``.
        """
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from open_webui.routers import chats as chats_router
        from open_webui.utils.auth import get_verified_user

        chat_id = 'p2-delta-ui-shapes'
        user = self.User()

        async def seed():
            prompt = self._message('m-u1', None, 'user', 'q', user_id='u-p2', timestamp=100)
            reply = self._message(
                'm-a1', 'm-u1', 'assistant', 'answer', user_id='u-p2', timestamp=101, done=True
            )
            next_prompt = self._message('m-u2', 'm-a1', 'user', 'next question', timestamp=102)
            await self._insert_chat(
                chat_id, self._history(prompt, reply, next_prompt, current_id='m-u2')
            )
            await self._mark(chat_id)

        self.run_async(seed())

        app = FastAPI()
        app.include_router(chats_router.router, prefix='/api/v1/chats')
        app.dependency_overrides[get_verified_user] = lambda: user
        client = TestClient(app)

        def post(delta):
            return client.post(
                f'/api/v1/chats/{chat_id}', json={'chat': {}, 'message_delta': delta}
            )

        # 1. plain user-message edit (Messages.svelte: editMessage, submit=false)
        self.assertEqual(
            post({'messages': {'m-u1': {'content': 'q edited'}}}).status_code, 200
        )
        # 2. assistant edit carrying originalContent
        self.assertEqual(
            post(
                {'messages': {'m-a1': {'content': 'edited answer', 'originalContent': 'answer'}}}
            ).status_code,
            200,
        )
        # 3. rating (Messages.svelte: rateMessage / saveMessage)
        self.assertEqual(post({'messages': {'m-a1': {'annotation': {'rating': 1}}}}).status_code, 200)
        # 4. Save As Copy: one inserted message plus the pointer
        self.assertEqual(
            post(
                {
                    'messages': {
                        'm-copy': {
                            'parentId': 'm-u1',
                            'role': 'assistant',
                            'content': 'copied',
                            'timestamp': int(time.time()),
                            'done': True,
                            'model': 'gpt-x',
                        }
                    },
                    'currentId': 'm-copy',
                }
            ).status_code,
            200,
        )
        # 5. realtime voice insert that re-parents the next user message
        self.assertEqual(
            post(
                {
                    'messages': {
                        'm-voice': {
                            'parentId': 'm-a1',
                            'role': 'assistant',
                            'content': 'spoken reply',
                            'timestamp': int(time.time()),
                            'meta': {'voice': {'model': 'gpt-x'}},
                        },
                        'm-u2': {'parentId': 'm-voice'},
                    },
                    'currentId': 'm-voice',
                }
            ).status_code,
            200,
        )

        async def read():
            return await self._rows(chat_id), (await self._chat_row(chat_id)).current_message_id

        rows, current_id = self.run_async(read())
        self.assertEqual(rows['m-u1']['content'], 'q edited')
        self.assertEqual(rows['m-a1']['content'], 'edited answer')
        self.assertEqual(rows['m-a1']['originalContent'], 'answer')
        self.assertEqual(rows['m-a1']['annotation'], {'rating': 1})
        self.assertEqual(rows['m-copy']['parentId'], 'm-u1')
        self.assertEqual(rows['m-voice']['parentId'], 'm-a1')
        self.assertEqual(rows['m-voice']['meta'], {'voice': {'model': 'gpt-x'}})
        self.assertEqual(rows['m-u2']['parentId'], 'm-voice')
        self.assertEqual(rows['m-u2']['content'], 'next question')
        self.assertIn('m-copy', rows['m-u1']['childrenIds'])
        self.assertIn('m-voice', rows['m-a1']['childrenIds'])
        self.assertEqual(current_id, 'm-voice')

    def test_delta_requires_write_access(self):
        chat_id = 'p2-delta-perm'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'answer')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            await self._mark(chat_id)

            from fastapi import HTTPException

            class Stranger:
                id = 'u-stranger'
                name = 'Stranger'
                role = 'user'

            with self.assertRaises(HTTPException) as raised:
                await self.Chats.apply_message_delta_by_id(
                    chat_id, self._delta({'m-a1': {'content': 'hijacked'}}), user=Stranger()
                )
            self.assertEqual(raised.exception.status_code, 403)
            self.assertEqual((await self._rows(chat_id))['m-a1']['content'], 'answer')

        self.run_async(scenario())

    # ── unmarked chat keeps the legacy contract ─────────────────────────

    def test_unmarked_delta_merges_into_history(self):
        chat_id = 'p2-delta-unmarked'

        async def scenario():
            prompt = self._message('m-u1', None, 'user', 'q')
            reply = self._message('m-a1', 'm-u1', 'assistant', 'old')
            await self._insert_chat(chat_id, self._history(prompt, reply, current_id='m-a1'))
            self.assertIsNone((await self._chat_row(chat_id)).messages_normalized_at)

            chat = await self.Chats.apply_message_delta_by_id(
                chat_id,
                self._delta(
                    {
                        'm-a1': {'content': 'edited'},
                        'm-new': {
                            'role': 'assistant',
                            'parentId': 'm-u1',
                            'content': 'second answer',
                            'timestamp': int(time.time()),
                        },
                    },
                    current_id='m-new',
                ),
                user=self.User(),
            )

            self.assertEqual(chat.chat['history']['messages']['m-a1']['content'], 'edited')
            self.assertEqual(chat.chat['history']['messages']['m-new']['parentId'], 'm-u1')
            self.assertIn('m-new', chat.chat['history']['messages']['m-u1']['childrenIds'])
            self.assertEqual(chat.chat['history']['currentId'], 'm-new')
            rows = await self._rows(chat_id)
            self.assertEqual(rows['m-a1']['content'], 'edited')
            self.assertIn('m-new', rows)

        self.run_async(scenario())


if __name__ == '__main__':
    unittest.main()
