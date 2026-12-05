"""Chat models, forms, and database operations."""

from __future__ import annotations

from contextlib import asynccontextmanager
from copy import deepcopy
import json
import logging
import re
import time
import uuid
from typing import Any, Literal

# local imports
from open_webui.env import ENABLE_ADMIN_CHAT_ACCESS
from open_webui.internal.db import Base, JSONField, get_async_db, get_async_db_context
from open_webui.models.access_grants import AccessGrants
from open_webui.models.automations import AutomationRun
from open_webui.models.chat_messages import ChatMessage, ChatMessages
from open_webui.models.folders import Folders
from open_webui.models.tags import Tag, TagModel, Tags
from open_webui.utils import chat_history_cache
from open_webui.utils.misc import get_output_text, sanitize_data_for_db, sanitize_text_for_db
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    and_,
    cast,
    delete,
    exists,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.sql import case, exists
from sqlalchemy.sql.expression import bindparam

log = logging.getLogger(__name__)
# Sentinel for "leave this column untouched" in partial updates.
_UNSET = object()
ACTIVE_CHAT_GAP_SECONDS = 30 * 60
CHAT_SEARCH_FILTER_PREFIXES = ('tag:', 'folder:', 'pinned:', 'archived:', 'shared:')
# Fields an explicit message delta may never set on an existing message:
# identity/ownership and the tree are server-owned (the tree is rebuilt from
# parentId links, so childrenIds from a snapshot is ignored).
_DELTA_UPDATE_DENYLIST = frozenset(
    {
        'id',
        'chat_id',
        'user_id',
        'childrenIds',
        'parentId',
        'parent_id',
        'role',
        'timestamp',
        'created_at',
        'updated_at',
    }
)
# On an insert ``role`` and ``timestamp`` are legitimate; only identity and the
# derived tree are rejected.
_DELTA_INSERT_DENYLIST = frozenset(
    {'id', 'chat_id', 'user_id', 'childrenIds', 'parentId', 'parent_id', 'updated_at'}
)
# The legacy (unmarked) merge keeps the old whole-history freedom for tree links.
_DELTA_LEGACY_DENYLIST = {
    'update': _DELTA_UPDATE_DENYLIST - {'parentId', 'parent_id'},
    'insert': _DELTA_INSERT_DENYLIST - {'parentId', 'parent_id'},
}
# A marked (row-authoritative) chat cannot accept a whole-history snapshot: the
# rows win, so accepting it would report a save that never happened. The client
# must send ``message_delta`` instead.
MARKED_CHAT_HISTORY_ERROR = 'chat_history_not_writable'


def _refuse_marked_history_write(chat: dict) -> None:
    """Refuse a whole-history payload before a marked chat writes anything."""
    if 'history' not in chat and 'messages' not in chat:
        return
    raise HTTPException(
        status_code=409,
        detail={
            'code': MARKED_CHAT_HISTORY_ERROR,
            'message': 'This conversation stores its messages as rows; '
            'send message_delta instead of a whole history.',
        },
    )


# Top-level chat keys a marked chat may patch in place. A fixed set keeps the
# JSON path a constant identifier instead of user-controlled SQL text.
MARKED_PATCH_KEYS = frozenset({'models', 'params', 'files', 'tags', 'title'})


def _sanitize_patch_value(value):
    """Same null-byte cleaning every other chat write applies."""
    return sanitize_data_for_db(value)


def _json_key_patch_expression(dialect: str, patch: dict):
    """An UPDATE expression that sets JSON keys without reading the blob.

    Only keys in ``MARKED_PATCH_KEYS`` reach here (the caller falls back to the
    merge path otherwise), so the path segment is a known identifier rather than
    caller-supplied SQL text, and PostgreSQL receives it as a typed ``text[]``
    bind parameter.
    """
    expression = Chat.chat
    for index, (key, value) in enumerate(patch.items()):
        assert key in MARKED_PATCH_KEYS, key
        encoded = bindparam(f'meta_patch_{index}', json.dumps(_sanitize_patch_value(value)), type_=Text())
        if dialect == 'postgresql':
            from sqlalchemy.dialects.postgresql import ARRAY, JSONB

            path = bindparam(f'meta_path_{index}', [key], type_=ARRAY(Text()))
            expression = cast(func.jsonb_set(cast(expression, JSONB), path, cast(encoded, JSONB)), JSON)
        else:
            # ``json()`` marks the bound text as a JSON value instead of a JSON
            # string, so objects and arrays keep their shape.
            expression = func.json_set(expression, f'$.{key}', func.json(encoded))
    return expression

_DELTA_ROLES = frozenset({'user', 'assistant', 'system'})
# Message keys backed by a real column (plus their JSON aliases). A ``null``
# clears a column, but a key stored in ``ext`` has to be removed from it —
# ``_ext_of`` drops ``None`` values, so a null alone would leave the old value.
_DELTA_COLUMN_KEYS = frozenset({column.key for column in ChatMessage.__table__.columns}) | {
    'parentId',
    'model',
    'statusHistory',
    'contextSummary',
    'chat_id',
}


def _epoch_seconds(value: Any) -> int:
    """Seconds from an epoch value that may be stored in milliseconds."""
    if not isinstance(value, (int, float)):
        return 0
    return int(value / 1000) if value > 10_000_000_000 else int(value)


def chat_search_content_query(text: str) -> str:
    words = sanitize_text_for_db(text).lower().strip().split()
    return ' '.join(word for word in words if not word.startswith(CHAT_SEARCH_FILTER_PREFIXES)).strip()


def chat_search_terms(text: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r'[a-z0-9]+', text.lower())))


def chat_search_message_content_match_sql(dialect_name: str, key: str) -> str:
    """SQL fragment: does this chat's content match ``:key``?

    Normalized rows are always searched. The embedded blob is only consulted for
    a chat that is not marked normalized — for a marked chat the blob may hold
    deleted or superseded text, so matching it would surface a chat whose text
    no longer exists.
    """
    if dialect_name == 'sqlite':
        return f"""
        (
            EXISTS (
                SELECT 1
                FROM chat_message AS message
                WHERE message.chat_id = Chat.id
                AND message.user_id = Chat.user_id
                AND json_type(message.content) = 'text'
                AND LOWER(json_extract(message.content, '$')) LIKE '%' || :{key} || '%'
            )
            OR (
                Chat.messages_normalized_at IS NULL
                AND (
                    EXISTS (
                        SELECT 1
                        FROM json_each(Chat.chat, '$.history.messages') AS history_message
                        WHERE LOWER(history_message.value->>'content') LIKE '%' || :{key} || '%'
                    )
                    OR EXISTS (
                        SELECT 1
                        FROM json_each(Chat.chat, '$.messages') AS legacy_message
                        WHERE LOWER(legacy_message.value->>'content') LIKE '%' || :{key} || '%'
                    )
                )
            )
        )
        """

    if dialect_name == 'postgresql':
        return f"""
        (
            EXISTS (
                SELECT 1
                FROM chat_message AS message
                WHERE message.chat_id = Chat.id
                AND message.user_id = Chat.user_id
                AND jsonb_typeof(message.content::jsonb) = 'string'
                AND LOWER(message.content::jsonb #>> '{{}}') LIKE '%' || :{key} || '%'
            )
            OR (
                Chat.messages_normalized_at IS NULL
                AND (
                    EXISTS (
                        SELECT 1
                        FROM jsonb_each(
                            CASE WHEN json_typeof(Chat.chat#>'{{history,messages}}') = 'object'
                                 THEN (Chat.chat#>'{{history,messages}}')::jsonb ELSE '{{}}'::jsonb END
                        ) AS history_message
                        WHERE jsonb_typeof(history_message.value->'content') = 'string'
                        AND LOWER(history_message.value->>'content') LIKE '%' || :{key} || '%'
                    )
                    OR EXISTS (
                        SELECT 1
                        FROM json_array_elements(
                            CASE WHEN json_typeof(Chat.chat->'messages') = 'array'
                                 THEN Chat.chat->'messages' ELSE '[]'::json END
                        ) AS legacy_message
                        WHERE json_typeof(legacy_message->'content') = 'string'
                        AND LOWER(legacy_message->>'content') LIKE '%' || :{key} || '%'
                    )
                )
            )
        )
        """

    raise NotImplementedError(f'Unsupported dialect: {dialect_name}')


def chat_list_order(sort_by: str = 'updated_at', sort_dir: str = 'desc', user_id: str | None = None):
    if sort_by != 'unread_updated_at':
        sort_column = Chat.title if sort_by == 'title' else Chat.updated_at
        order_clause = sort_column.asc() if sort_dir == 'asc' else sort_column.desc()
        return order_clause, Chat.id

    unfinished_assistant = (
        select(ChatMessage.id)
        .where(ChatMessage.chat_id == Chat.id)
        .where(ChatMessage.role == 'assistant')
        .where(ChatMessage.done.is_(False))
        .exists()
    )
    conditions = [Chat.updated_at > func.coalesce(Chat.last_read_at, 0), ~unfinished_assistant]
    if user_id is not None:
        conditions.append(Chat.user_id == user_id)

    unread = case(
        (and_(*conditions), 1),
        else_=0,
    )
    return unread.desc(), Chat.updated_at.desc(), Chat.id


class Chat(Base):  # database table mapping for chat entity
    __tablename__ = 'chat'

    id = Column(String, primary_key=True, unique=True)
    user_id = Column(String, index=True)  # owner user id
    title = Column(Text)  # user-visible conversation title
    chat = Column(JSON)

    created_at = Column(BigInteger, index=True)  # conversation creation timestamp
    updated_at = Column(BigInteger, index=True)  # conversation modification timestamp

    share_id = Column(Text, unique=True, nullable=True)  # public share link token
    archived = Column(Boolean, default=False)  # hidden from main chat list
    pinned = Column(Boolean, default=False, nullable=True)

    meta = Column(JSON, server_default='{}')
    variables = Column(JSON, nullable=True)
    folder_id = Column(Text, nullable=True)

    tasks = Column(JSON, nullable=True)
    summary = Column(Text, nullable=True)
    current_message_id = Column(Text, nullable=True)

    last_read_at = Column(BigInteger, nullable=True)
    timer_at = Column(BigInteger, nullable=True)  # ns due time, set only while a timer chat waits to be claimed
    # Set once chat_message rows are known complete for this chat's graph.
    # Only a marked chat may drop its legacy embedded history.
    messages_normalized_at = Column(BigInteger, nullable=True)

    __table_args__ = (
        # Performance indexes for common queries
        Index('folder_id_idx', 'folder_id'),
        Index('user_id_pinned_idx', 'user_id', 'pinned'),
        Index('user_id_archived_idx', 'user_id', 'archived'),
        Index('updated_at_user_id_idx', 'updated_at', 'user_id'),
        Index('folder_id_user_id_idx', 'folder_id', 'user_id'),
        Index('user_id_updated_at_id_idx', 'user_id', updated_at.desc(), 'id'),
        Index(
            'timer_at_idx',
            'timer_at',
            sqlite_where=text('timer_at IS NOT NULL'),
            postgresql_where=text('timer_at IS NOT NULL'),
        ),
        # timer_at key column turns the IS NOT NULL into a seek, so this beats the plain user_id indexes
        Index(
            'user_id_timer_at_idx',
            'user_id',
            'timer_at',
            sqlite_where=text('timer_at IS NOT NULL'),
            postgresql_where=text('timer_at IS NOT NULL'),
        ),
        # covering index: lets SQLite serve count_unread_by_folder_ids without reading chat rows
        Index('user_id_folder_unread_idx', 'user_id', 'folder_id', 'archived', 'updated_at', 'last_read_at', 'id'),
    )


def is_internal_chat(meta: dict | None) -> bool:
    return bool(meta and meta.get('internal') is True)


class ChatModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)  # allows ORM model binding
    id: str
    user_id: str
    title: str
    chat: dict

    created_at: int  # timestamp in epoch
    updated_at: int  # timestamp in epoch

    share_id: str | None = None
    archived: bool = False
    pinned: bool | None = False

    meta: dict = {}
    variables: dict = {}
    folder_id: str | None = None

    tasks: list | None = None
    summary: str | None = None
    current_message_id: str | None = None

    last_read_at: int | None = None
    timer_at: int | None = None
    messages_normalized_at: int | None = None

    @field_validator('variables', mode='before')
    @classmethod
    def normalize_variables(cls, value):
        return value if isinstance(value, dict) else {}


class ChatFile(Base):
    __tablename__ = 'chat_file'

    id = Column(Text, unique=True, primary_key=True)
    user_id = Column(Text, nullable=False)

    chat_id = Column(Text, ForeignKey('chat.id', ondelete='CASCADE'), nullable=False)
    message_id = Column(Text, nullable=True)
    file_id = Column(Text, ForeignKey('file.id', ondelete='CASCADE'), nullable=False)

    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)

    __table_args__ = (UniqueConstraint('chat_id', 'file_id', name='uq_chat_file_chat_file'),)


class ChatFileModel(BaseModel):
    id: str
    user_id: str

    chat_id: str
    message_id: str | None = None
    file_id: str

    created_at: int
    updated_at: int

    model_config = ConfigDict(from_attributes=True)


####################
# Forms
####################


class ChatMessageDelta(BaseModel):
    """Explicit, per-message change set carried by ``POST /api/v1/chats/{id}``.

    ``messages`` maps a message id to the fields the caller intentionally
    changed; ``currentId`` moves the active pointer. Only those fields are
    applied to a marked (row-authoritative) chat, inside one row lock:

    - ``childrenIds`` is derived from ``parentId`` links and never taken from
      the payload, so a snapshot cannot cut a branch it does not know about;
    - ``user_id``/``role``/``timestamp`` of an existing message are
      server-owned and ignored, so a write cannot change ownership or order;
    - a message absent from the rows is inserted only when it is genuinely
      newer than every stored message, so a stale copy of a deleted message
      cannot be resurrected;
    - a still-generating assistant message is only written when the delta
      completes it (``done: true``), so a stale edit cannot overwrite live
      output.

    ``base_updated_at`` is the optional version (the chat's ``updated_at`` the
    client read). When sent, a row that changed after it is left untouched.
    An unmarked chat keeps the legacy contract: the delta is merged into the
    stored history exactly like a partial history write.
    """

    messages: dict[str, dict] = {}
    currentId: str | None = None
    base_updated_at: int | None = None


class ChatForm(BaseModel):
    chat: dict
    variables: dict | None = None
    folder_id: str | None = None
    message_delta: ChatMessageDelta | None = None


class ChatImportForm(ChatForm):
    meta: dict | None = {}
    pinned: bool | None = False
    archived: bool | None = False
    current_message_id: str | None = None
    created_at: int | None = None
    updated_at: int | None = None


class ChatsImportForm(BaseModel):
    chats: list[ChatImportForm]


class ChatTitleForm(BaseModel):
    title: str


class ChatResponse(BaseModel):
    id: str
    user_id: str
    title: str
    chat: dict
    updated_at: int  # timestamp in epoch
    created_at: int  # timestamp in epoch
    share_id: str | None = None  # id of the chat to be shared
    archived: bool
    pinned: bool | None = False
    meta: dict = {}
    variables: dict = {}
    folder_id: str | None = None

    tasks: list | None = None
    summary: str | None = None
    current_message_id: str | None = None
    context_usage: dict | None = None
    # Nullable on purpose: a client reading one chat needs to know whether its
    # messages are row-authoritative (marked) before choosing a write shape.
    # Shared-chat snapshots never carry it.
    messages_normalized_at: int | None = None

    @field_validator('variables', mode='before')
    @classmethod
    def normalize_variables(cls, value):
        return value if isinstance(value, dict) else {}


class ChatTitleIdResponse(BaseModel):
    id: str
    title: str
    updated_at: int
    created_at: int
    last_read_at: int | None = None
    snippet: str | None = None
    active: bool = False
    archived: bool = False


class SharedChatResponse(BaseModel):
    id: str
    title: str
    share_id: str | None = None
    updated_at: int
    created_at: int


class ChatListResponse(BaseModel):
    items: list[ChatModel]
    total: int


class ChatUsageStatsResponse(BaseModel):
    id: str  # chat id

    models: dict = {}  # models used in the chat with their usage counts
    message_count: int  # number of messages in the chat

    history_models: dict = {}  # models used in the chat history with their usage counts
    history_message_count: int  # number of messages in the chat history
    history_user_message_count: int  # number of user messages in the chat history
    history_assistant_message_count: int  # number of assistant messages in the chat history

    average_response_time: float  # average response time of assistant messages in seconds
    average_user_message_content_length: float  # average length of user message contents
    average_assistant_message_content_length: float  # average length of assistant message contents

    tags: list[str] = []  # tags associated with the chat

    last_message_at: int  # timestamp of the last message
    updated_at: int
    created_at: int

    model_config = ConfigDict(extra='allow')


class ChatUsageStatsListResponse(BaseModel):
    items: list[ChatUsageStatsResponse]
    total: int
    model_config = ConfigDict(extra='allow')


class MessageStats(BaseModel):
    id: str
    role: str
    model: str | None = None
    content_length: int
    token_count: int | None = None
    timestamp: int | None = None
    rating: int | None = None  # Derived from message.annotation.rating
    tags: list[str] | None = None  # Derived from message.annotation.tags


class ChatHistoryStats(BaseModel):
    messages: dict[str, MessageStats]
    currentId: str | None = None


class ChatBody(BaseModel):
    history: ChatHistoryStats


class AggregateChatStats(BaseModel):
    average_response_time: float
    average_user_message_content_length: float
    average_assistant_message_content_length: float
    models: dict[str, int]
    message_count: int
    history_models: dict[str, int]
    history_message_count: int
    history_user_message_count: int
    history_assistant_message_count: int


class ChatStatsExport(BaseModel):
    id: str
    user_id: str
    created_at: int
    updated_at: int
    tags: list[str] = []
    stats: AggregateChatStats
    chat: ChatBody


class ChatTable:
    @asynccontextmanager
    async def _chat_transaction(self, id: str):
        # Own the transaction; callers may already have a read session.
        async with get_async_db() as session:
            if session.bind.dialect.name == 'sqlite':
                await session.execute(text('BEGIN IMMEDIATE'))
            chat = await session.get(Chat, id, with_for_update=True)
            yield session, chat
            await session.commit()
            # Backstop: anything written through this transaction drops the
            # request-scoped history for the chat, after the commit so a later
            # read in the same request cannot cache pre-commit data.
            chat_history_cache.invalidate(id)

    @asynccontextmanager
    async def _marked_chat_transaction(self, id: str):
        """Lock a marked chat row without loading or rewriting its blob.

        Only scalar columns are selected, so ``chat.chat`` is never
        deserialized. Yields ``(session, row)`` where ``row`` is a lightweight
        row exposing ``id``/``user_id``/``title``/``current_message_id``/
        ``messages_normalized_at``. Yields ``(session, None)`` if the chat is
        gone.
        """
        async with get_async_db() as session:
            if session.bind.dialect.name == 'sqlite':
                await session.execute(text('BEGIN IMMEDIATE'))
            result = await session.execute(
                select(
                    Chat.id,
                    Chat.user_id,
                    Chat.title,
                    Chat.current_message_id,
                    Chat.messages_normalized_at,
                    Chat.created_at,
                )
                .where(Chat.id == id)
                .with_for_update()
            )
            row = result.first()
            yield session, row
            await session.commit()
            chat_history_cache.invalidate(id)

    async def _chat_scalars(self, id: str) -> Any | None:
        """Scalar columns of one chat, without the embedded blob."""
        async with get_async_db() as session:
            return (
                await session.execute(
                    select(
                        Chat.id,
                        Chat.user_id,
                        Chat.title,
                        Chat.current_message_id,
                        Chat.messages_normalized_at,
                        Chat.created_at,
                        Chat.folder_id,
                        Chat.meta,
                        Chat.share_id,
                    ).where(Chat.id == id)
                )
            ).first()

    async def _can_write_marked_chat(self, id: str, user, row=None) -> bool:
        """Write check for a marked chat that avoids loading the blob.

        The owner case is decided from scalar columns the caller already read.
        Any non-owner path (shared continuation, folder grants, admin) falls
        back to the full access check so permissions stay identical.
        """
        row = row if row is not None else await self._chat_scalars(id)
        if row is None or user is None or getattr(user, 'role', None) not in {'user', 'admin'}:
            return False
        if row.user_id == user.id:
            return True
        return await self.get_accessible_chat_by_id(id, user, permission='write') is not None

    async def _touch_marked_chat(
        self,
        session: AsyncSession,
        id: str,
        *,
        current_id=_UNSET,
        extra: dict | None = None,
    ) -> None:
        """Update the small scalar columns of a marked chat row.

        ``extra`` folds the turn's metadata into the same UPDATE, so one turn
        writes its row once instead of once per key group.
        """
        values: dict[str, Any] = {'updated_at': int(time.time())}
        if current_id is not _UNSET:
            values['current_message_id'] = current_id
        if extra:
            values.update(extra)
        await session.execute(update(Chat).where(Chat.id == id).values(**values))
        chat_history_cache.invalidate(id)

    @asynccontextmanager
    async def edit_message_output(self, chat_id: str, message_id: str):
        """Read and modify tool state under the same lock, updating both message stores.

        A marked chat is handled entirely through its row: the embedded history
        is neither read nor rewritten.
        """
        async with self._marked_chat_transaction(chat_id) as (session, scalar):
            if scalar is None:
                yield None
                return
            if scalar.messages_normalized_at is not None:
                row = await ChatMessages.get_message_by_id(f'{chat_id}-{message_id}', db=session)
                if row is None:
                    yield None
                    return
                message = deepcopy(ChatMessages.row_to_message(row, message_id))
                yield message
                message = self._clean_null_bytes(message)
                await ChatMessages.upsert_message(
                    message_id, chat_id, message.get('user_id') or scalar.user_id, message, db=session
                )
                await self._touch_marked_chat(session, chat_id)
                await session.commit()
                return

        async with self._chat_transaction(chat_id) as (session, chat):
            if chat is None:
                yield None
                return
            history = (chat.chat or {}).get('history') or {}
            message = dict(history.get('messages', {}).get(message_id) or {})
            row = await session.get(ChatMessage, f'{chat_id}-{message_id}')
            if row is not None:
                # Normalized columns win, but the row's extension keys are kept
                # too so a fork-specific field is not dropped by a tool update.
                message.update(ChatMessages.row_to_message(row, message_id))
            if not message:
                yield None
                return
            message = deepcopy(message)
            yield message
            message = self._clean_null_bytes(message)
            history.setdefault('messages', {})[message_id] = message
            # A message edit on an unmarked chat writes history only: the turn's
            # models/files/variables belong to the turn's own transaction.
            chat.chat = {**(chat.chat or {}), 'history': history}
            flag_modified(chat, 'chat')
            await ChatMessages.upsert_message(
                message_id, chat_id, message.get('user_id') or chat.user_id, message, db=session
            )

    def _clean_null_bytes(self, obj):
        """Recursively remove null bytes from strings in dict/list structures."""
        return sanitize_data_for_db(obj)

    def get_current_message_id(self, chat: dict | None) -> str | None:
        chat = chat or {}
        history = chat.get('history') if isinstance(chat.get('history'), dict) else {}
        current_id = history.get('currentId') or chat.get('currentId') or chat.get('branchPointMessageId')
        if current_id:
            return current_id

        messages = chat.get('messages')
        if isinstance(messages, list):
            for message in reversed(messages):
                if isinstance(message, dict) and message.get('id'):
                    return message['id']

        return None

    def _sanitize_chat_row(self, chat_item):
        """
        Clean a Chat SQLAlchemy model's title + chat JSON,
        and return True if anything changed.
        """
        changed = False

        # Clean title
        if chat_item.title:
            cleaned = self._clean_null_bytes(chat_item.title)
            if cleaned != chat_item.title:
                chat_item.title = cleaned
                changed = True

        # Clean JSON
        if chat_item.chat:
            cleaned = self._clean_null_bytes(chat_item.chat)
            if cleaned != chat_item.chat:
                chat_item.chat = cleaned
                changed = True

        return changed

    @staticmethod
    def _last_descendant_id(messages: dict, message_id: str) -> str:
        seen_ids = set()
        while message_id in messages and message_id not in seen_ids:
            seen_ids.add(message_id)
            message = messages[message_id]
            child_ids = message.get('childrenIds') if isinstance(message, dict) else []
            child_ids = child_ids if isinstance(child_ids, list) else []
            # Skip malformed messages and stale links when recovering the branch.
            next_id = next(
                (
                    child_id
                    for child_id in reversed(child_ids)
                    if isinstance(child_id, str)
                    and child_id not in seen_ids
                    and isinstance(child := messages.get(child_id), dict)
                    and child.get('id') == child_id
                    and child.get('role')
                    and child.get('parentId') == message_id
                ),
                None,
            )
            if not next_id:
                break
            message_id = next_id
        return message_id

    @staticmethod
    def _add_child_id_to_parent(messages: dict, parent_id: str | None, child_id: str) -> bool:
        parent = messages.get(parent_id) if parent_id else None
        if not isinstance(parent, dict):
            return False

        child_ids = parent.get('childrenIds')
        if not isinstance(child_ids, list):
            child_ids = []
            parent['childrenIds'] = child_ids

        if child_id in child_ids:
            return False

        child_ids.append(child_id)
        return True

    def _repair_chat_current_id(self, chat: dict) -> bool:
        history = chat.get('history')
        if not isinstance(history, dict):
            return False

        messages = history.get('messages')
        if not isinstance(messages, dict):
            return False

        changed = False
        for message_id, message in messages.items():
            if not isinstance(message, dict):
                continue
            changed = self._add_child_id_to_parent(messages, message.get('parentId'), message_id) or changed

        current_id = history.get('currentId')
        current_message = messages.get(current_id)
        output = []
        if isinstance(current_message, dict):
            output = current_message.get('output') or []

        output_role = next(
            (item.get('role') for item in output if isinstance(item, dict) and item.get('role')),
            None,
        )
        current_is_bad_leaf = (
            isinstance(current_message, dict)
            and output_role == 'assistant'
            and current_message.get('parentId') is None
            and not current_message.get('timestamp')
            and len(messages) > 1
        )
        if (
            isinstance(current_message, dict)
            and current_message.get('id')
            and current_message.get('role')
            and not current_is_bad_leaf
        ):
            last_descendant_id = self._last_descendant_id(messages, current_id)
            if last_descendant_id != current_id:
                history['currentId'] = last_descendant_id
                return True

            return changed

        latest_leaf_id = None
        latest_timestamp = -1
        for message_id, message in messages.items():
            if not isinstance(message, dict) or not message.get('role'):
                continue

            children_ids = message.get('childrenIds') if isinstance(message.get('childrenIds'), list) else []
            timestamp = message.get('timestamp') or 0
            if len(children_ids) == 0 and timestamp > latest_timestamp:
                latest_leaf_id = message_id
                latest_timestamp = timestamp

        if not latest_leaf_id or latest_leaf_id == current_id:
            return changed

        history['currentId'] = latest_leaf_id
        return True

    async def require_chat_creation_permission(self, user_id: str, db: AsyncSession | None = None) -> None:
        from fastapi import HTTPException
        from open_webui.constants import ERROR_MESSAGES
        from open_webui.models.config import Config
        from open_webui.models.users import Users
        from open_webui.utils.access_control import get_permissions

        user = await Users.get_user_by_id(user_id, db=db)
        if user and user.role == 'admin':
            return
        if not user:
            raise HTTPException(status_code=403, detail=ERROR_MESSAGES.ACCESS_PROHIBITED)

        permissions = await get_permissions(user_id, await Config.get('user.permissions'), db=db)
        chat_permissions = permissions.get('chat', {})
        if chat_permissions.get('temporary') and chat_permissions.get('temporary_enforced'):
            raise HTTPException(status_code=403, detail=ERROR_MESSAGES.ACCESS_PROHIBITED)

    async def insert_new_chat(
        self,
        id: str,
        user_id: str,
        form_data: ChatForm,
        db: AsyncSession | None = None,
        *,
        internal_meta: dict | None = None,
        timer_at: int | None = None,
        chat_files: list[tuple[str | None, str]] | None = None,
    ) -> ChatModel | None:
        await self.require_chat_creation_permission(user_id, db=db)
        async with get_async_db_context(db) as session:
            chat = ChatModel(
                **{
                    'id': id,
                    'user_id': user_id,
                    'title': self._clean_null_bytes(
                        form_data.chat['title'] if 'title' in form_data.chat else 'New Chat'
                    ),
                    'chat': self._clean_null_bytes(form_data.chat),
                    'folder_id': form_data.folder_id,
                    'meta': internal_meta or {},
                    'timer_at': timer_at,
                    'variables': form_data.variables or {},
                    'current_message_id': self.get_current_message_id(form_data.chat),
                    'created_at': int(time.time()),
                    'updated_at': int(time.time()),
                    'last_read_at': int(time.time()),
                }
            )

            chat_item = Chat(**chat.model_dump())
            session.add(chat_item)
            # The message rows reference the chat by FK; write the row first so the
            # unit of work never inserts a child before its parent.
            await session.flush()

            # The chat row, its messages, the pointer and the attachment index
            # commit together: a failed message or chat_file write must not leave
            # a half-created chat behind.
            history = form_data.chat.get('history') if isinstance(form_data.chat.get('history'), dict) else {}
            messages = history.get('messages') if isinstance(history.get('messages'), dict) else {}
            if not messages and isinstance(form_data.chat.get('messages'), list):
                messages = {
                    message.get('id'): message
                    for message in form_data.chat['messages']
                    if isinstance(message, dict) and message.get('id')
                }
            for message_id, message in messages.items():
                if isinstance(message, dict) and message.get('role'):
                    await ChatMessages.upsert_message(
                        message_id=message_id,
                        chat_id=id,
                        user_id=message.get('user_id')
                        or (message['user'].get('id') if isinstance(message.get('user'), dict) else None)
                        or user_id,
                        data=message,
                        db=session,
                    )

            if chat_files:
                await self._insert_chat_files(session, id, chat_files, user_id)

            await session.commit()
            chat_history_cache.invalidate(id)

            return ChatModel.model_validate(chat_item) if chat_item else None

    async def get_internal_chat_ids_by_parent_id(self, parent_chat_id: str, user_id: str) -> list[str]:
        async with get_async_db_context() as session:
            result = await session.execute(
                select(Chat.id).where(
                    Chat.user_id == user_id,
                    Chat.meta['internal'].as_boolean().is_(True),
                    Chat.meta['parent_chat_id'].as_string() == parent_chat_id,
                )
            )
            return list(result.scalars().all())

    async def get_internal_chat_by_note_id(
        self, note_id: str, user_id: str, db: AsyncSession | None = None
    ) -> ChatModel | None:
        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(Chat)
                .where(
                    Chat.user_id == user_id,
                    Chat.meta['internal'].as_boolean().is_(True),
                    Chat.meta['type'].as_string() == 'note',
                    Chat.meta['note_id'].as_string() == note_id,
                )
                .order_by(Chat.updated_at.desc(), Chat.created_at.desc())
            )
            chat = result.scalars().first()
            return ChatModel.model_validate(chat) if chat else None

    async def get_internal_chats_by_note_id(
        self, note_id: str, user_id: str, db: AsyncSession | None = None
    ) -> list[ChatModel]:
        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(Chat)
                .where(
                    Chat.user_id == user_id,
                    Chat.meta['internal'].as_boolean().is_(True),
                    Chat.meta['type'].as_string() == 'note',
                    Chat.meta['note_id'].as_string() == note_id,
                )
                .order_by(Chat.updated_at.desc(), Chat.created_at.desc())
            )
            return [ChatModel.model_validate(chat) for chat in result.scalars().all()]

    def _chat_import_form_to_chat_model(self, user_id: str, form_data: ChatImportForm) -> ChatModel:
        id = str(uuid.uuid4())
        chat = ChatModel(
            **{
                'id': id,
                'user_id': user_id,
                'title': self._clean_null_bytes(form_data.chat['title'] if 'title' in form_data.chat else 'New Chat'),
                'chat': self._clean_null_bytes(form_data.chat),
                'meta': form_data.meta,
                'variables': form_data.variables or {},
                'pinned': form_data.pinned,
                'archived': form_data.archived,
                'folder_id': form_data.folder_id,
                'current_message_id': form_data.current_message_id or self.get_current_message_id(form_data.chat),
                'created_at': (form_data.created_at if form_data.created_at else int(time.time())),
                'updated_at': (form_data.updated_at if form_data.updated_at else int(time.time())),
                'last_read_at': int(time.time()),
            }
        )
        messages = list((chat.chat.get('history', {}).get('messages') or {}).values())
        messages.extend(chat.chat.get('messages') or [])
        for message in messages:
            message['user_id'] = (
                message.get('user_id')
                or (message['user'].get('id') if isinstance(message.get('user'), dict) else None)
                or user_id
            )
        return chat

    async def import_chats(
        self,
        user_id: str,
        chat_import_forms: list[ChatImportForm],
        db: AsyncSession | None = None,
    ) -> list[ChatModel]:
        await self.require_chat_creation_permission(user_id, db=db)
        async with get_async_db_context(db) as session:
            from open_webui.utils.access_control.folders import has_folder_write_access

            # Validate folder_id references — clear any that don't exist
            folder_ids = {f.folder_id for f in chat_import_forms if f.folder_id}
            existing = set()
            for fid in folder_ids:
                if await has_folder_write_access(user_id, fid, db=session):
                    existing.add(fid)

            cleared = 0
            for form in chat_import_forms:
                if form.folder_id and form.folder_id not in existing:
                    form.folder_id = None
                    cleared += 1
            if cleared:
                log.info('Import: cleared %d dangling folder_id(s) for user %s', cleared, user_id)

            chats = []

            for form_data in chat_import_forms:
                chat = self._chat_import_form_to_chat_model(user_id, form_data)
                chats.append(Chat(**chat.model_dump()))

            session.add_all(chats)
            await session.commit()

            # Dual-write messages to chat_message table
            for form_data, imported_chat in zip(chat_import_forms, chats):
                history = form_data.chat.get('history') if isinstance(form_data.chat.get('history'), dict) else {}
                messages = history.get('messages') if isinstance(history.get('messages'), dict) else {}
                if not messages and isinstance(form_data.chat.get('messages'), list):
                    messages = {
                        message.get('id'): message
                        for message in form_data.chat['messages']
                        if isinstance(message, dict) and message.get('id')
                    }
                for message_id, message in messages.items():
                    if isinstance(message, dict) and message.get('role'):
                        try:
                            await ChatMessages.upsert_message(
                                message_id=message_id,
                                chat_id=imported_chat.id,
                                user_id=message.get('user_id')
                                or (message['user'].get('id') if isinstance(message.get('user'), dict) else None)
                                or user_id,
                                data=message,
                            )
                        except Exception as e:
                            log.warning(
                                f'Failed to write imported message {message_id} for chat {imported_chat.id}: {e}'
                            )

            return [ChatModel.model_validate(chat) for chat in chats]

    async def patch_chat_metadata_by_id(
        self,
        id: str,
        patch: dict,
        *,
        touch: bool = True,
        hydrate: bool = False,
    ) -> ChatModel | None:
        """Patch top-level chat keys on a marked chat without the blob round trip.

        A marked chat's messages live in rows, so saving ``models``/``params``
        on every turn must not decode and re-encode the embedded history — that
        copy is what grew with history size. The keys are written with the
        database's own JSON functions, and the row is never loaded as a model.

        An unmarked chat, a history payload, or any key outside
        ``MARKED_PATCH_KEYS`` keeps the existing merge-and-rewrite path, so an
        arbitrary caller-supplied key never becomes part of the SQL.
        """
        if 'history' in patch or 'messages' in patch:
            return await self.update_chat_by_id(id, patch, touch=touch)
        if not all(isinstance(key, str) and key in MARKED_PATCH_KEYS for key in patch):
            return await self.update_chat_by_id(id, patch, touch=touch)

        async with get_async_db_context() as session:
            marked = (
                await session.execute(
                    select(Chat.messages_normalized_at).where(Chat.id == id)
                )
            ).first()
            if marked is None:
                return None
            if marked[0] is None:
                return await self.update_chat_by_id(id, patch, touch=touch)

            stmt = update(Chat).where(Chat.id == id)
            values: dict[str, Any] = {}
            if touch:
                values['updated_at'] = int(time.time())
            if 'title' in patch:
                values['title'] = self._clean_null_bytes(patch['title'])
            if patch:
                values['chat'] = _json_key_patch_expression(session.bind.dialect.name, patch)

            if values:
                await session.execute(stmt.values(**values))
                await session.commit()
            chat_history_cache.invalidate(id)

        # Callers that need the full chat (the save route) ask for a hydrate;
        # the turn path only needs the write to land.
        if hydrate:
            return await self.get_chat_by_id(id)
        return None

    async def update_chat_by_id(  # noqa: C901
        self,
        id: str,
        chat: dict,
        db: AsyncSession | None = None,
        *,
        touch: bool = True,
    ) -> ChatModel | None:
        """Patch top-level chat keys; history is merged so stale writers don't drop messages.

        A marked chat is different: its rows are authoritative, so a whole-chat
        submission must not be merged into the history or written as rows. Only
        the non-message keys are applied, and the returned model is built from
        the rows — an old payload therefore cannot overwrite a newer row nor
        bring a deleted message back. Message changes on a marked chat go
        through ``apply_message_delta_by_id`` instead.
        """
        try:
            async with self._chat_transaction(id) as (session, chat_item):
                if chat_item is None:
                    return None

                if chat_item.messages_normalized_at is not None:
                    # The rows are authoritative, so a whole-history save cannot
                    # be applied — and reporting success while dropping the
                    # caller's messages would only surface on the next read.
                    # Refuse before any write so nothing is half-applied.
                    _refuse_marked_history_write(chat)
                    patch = {key: value for key, value in chat.items() if key not in ('history', 'messages')}
                    updated = self._clean_null_bytes({**(chat_item.chat or {}), **patch})
                    chat_item.chat = updated
                    if 'title' in patch:
                        chat_item.title = updated.get('title', 'New Chat')
                    if touch:
                        chat_item.updated_at = int(time.time())
                    # Invalidate before hydrating: the transaction's backstop
                    # runs after this return, and this read must not see the
                    # pre-write map cached earlier in the same request.
                    chat_history_cache.invalidate(id)
                    return await self.hydrate_normalized_history(ChatModel.model_validate(chat_item))

                stored = chat_item.chat or {}
                updated = {**stored, **chat}
                if 'history' in chat:
                    # The caller built its history from an earlier read; merge so messages saved since then survive.
                    updated['history'] = self._merge_stored_history(
                        stored.get('history'), chat['history'], chat_item.user_id
                    )

                updated = self._clean_null_bytes(updated)
                chat_item.chat = updated
                chat_item.title = updated.get('title', 'New Chat')
                if any(key in chat for key in ('history', 'messages', 'currentId', 'branchPointMessageId')):
                    chat_item.current_message_id = self.get_current_message_id(updated)

                if touch:
                    chat_item.updated_at = int(time.time())

                for mid in chat.get('history', {}).get('messages') or {}:
                    message = updated['history']['messages'].get(mid)
                    if (
                        message
                        and message.get('role')
                        and message != (stored.get('history', {}).get('messages') or {}).get(mid)
                    ):
                        await ChatMessages.upsert_message(
                            mid, id, message.get('user_id') or chat_item.user_id, message, db=session
                        )
                return ChatModel.model_validate(chat_item)
        except HTTPException:
            # A refused write is an answer, not an internal failure: keep the
            # status and code the caller needs to tell it apart.
            raise
        except Exception:
            log.exception('Failed to update chat %s', id)
            return

    def _merge_stored_history(self, stored_history, incoming_history, owner_id):
        """Merge a stale writer's history without dropping newer stored messages."""
        merged = self.merge_history(stored_history, incoming_history)
        merged_messages = merged.get('messages') or {}
        for mid, message in ((stored_history or {}).get('messages') or {}).items():
            if not isinstance(message, dict):
                continue
            current = merged_messages.get(mid) or {}
            foreign = (message.get('user_id') or owner_id) != owner_id
            unfinished = message.get('role') == 'assistant' and (
                message.get('done') is False or current.get('done') is False
            )
            if foreign or unfinished:
                merged_messages[mid] = message
        return self.merge_history(merged, {})

    async def apply_message_delta_by_id(
        self,
        id: str,
        delta: ChatMessageDelta,
        *,
        user: Any | None = None,
        db: AsyncSession | None = None,
        chat_patch: dict | None = None,
    ) -> ChatModel | None:
        """Apply an explicit per-message delta (see ``ChatMessageDelta``).

        This is the write entry the frontend uses for edits, ratings, message
        copies and voice insertions. A marked chat applies only the named
        fields of the named messages in one row lock; the tree is rebuilt from
        ``parentId`` links afterwards, so a whole snapshot is never merged in.
        An unmarked chat keeps its legacy behaviour by translating the delta
        into a partial history write.
        """
        delta_messages = {
            message_id: payload
            for message_id, payload in ((delta.messages or {}).items())
            if isinstance(message_id, str) and message_id and isinstance(payload, dict)
        }
        # ``None`` cannot distinguish "omitted" from "explicit null", and on a
        # marked chat those differ: omitting leaves the pointer alone, an
        # explicit null would ask to clear a tree that must keep one.
        current_provided = 'currentId' in delta.model_fields_set
        current_id = delta.currentId if isinstance(delta.currentId, str) and delta.currentId else None

        if user is not None:
            # Same write check as a turn start: the owner from scalars, any
            # non-owner through the full access check.
            scalars = await self._chat_scalars(id)
            if scalars is None:
                return None
            if scalars.messages_normalized_at is not None:
                allowed = await self._can_write_marked_chat(id, user, row=scalars)
            else:
                allowed = await self.get_accessible_chat_by_id(id, user, permission='write') is not None
            if not allowed:
                from fastapi import HTTPException

                raise HTTPException(403, 'You cannot change this chat.')

        async with self._marked_chat_transaction(id) as (session, row):
            if row is None:
                return None
            if row.messages_normalized_at is not None:
                return await self._apply_marked_message_delta(
                    session,
                    row,
                    delta_messages,
                    current_id,
                    delta.base_updated_at,
                    current_provided=current_provided,
                    chat_patch=chat_patch,
                )

        if not delta_messages and not current_provided:
            return await self.get_chat_by_id(id, db=db)
        # Unmarked chat: keep the legacy contract by translating the delta into a
        # partial history write. That path stores each submitted message as-is
        # (merge_history replaces by id), so the patches are completed from the
        # stored copy first — a delta only carries the changed fields.
        stored: dict[str, Any] = {}
        async with get_async_db_context(db) as session:
            blob = (await session.execute(select(Chat.chat).filter_by(id=id))).scalar_one_or_none()
            history = (blob or {}).get('history') if isinstance(blob, dict) else None
            if isinstance(history, dict) and isinstance(history.get('messages'), dict):
                stored = history['messages']
        history_messages: dict[str, dict] = {}
        for message_id, payload in delta_messages.items():
            base = stored.get(message_id) if isinstance(stored.get(message_id), dict) else None
            denylist = _DELTA_LEGACY_DENYLIST['update' if base is not None else 'insert']
            patch = {key: value for key, value in payload.items() if key not in denylist}
            history_messages[message_id] = {**(base or {}), **patch}
        return await self.update_chat_by_id(
            id,
            {**(chat_patch or {}), 'history': {'messages': history_messages, 'currentId': current_id}},
            db=db,
        )

    async def _apply_marked_message_delta(  # noqa: C901
        self,
        session: AsyncSession,
        row: Any,
        delta_messages: dict[str, dict],
        current_id: str | None,
        base_updated_at: int | None,
        *,
        current_provided: bool = False,
        chat_patch: dict | None = None,
    ) -> ChatModel | None:
        """Apply a delta to a marked chat: named fields only, rows stay truth.

        ``skipped`` records every requested change this write refused and why, so
        a delta that achieved nothing is reported instead of answering 200 as if
        it had been saved.
        """
        skipped: dict[str, str] = {}
        chat_id = row.id
        owner_id = row.user_id
        prefix = f'{chat_id}-'
        result = await session.execute(select(ChatMessage).where(ChatMessage.chat_id == chat_id))
        rows: dict[str, Any] = {
            (orm_row.id[len(prefix) :] if orm_row.id.startswith(prefix) else orm_row.id): orm_row
            for orm_row in result.scalars()
        }

        now = int(time.time())
        newest_timestamp = max(
            (_epoch_seconds(orm_row.created_at) for orm_row in rows.values()), default=0
        )

        # ── validate first ───────────────────────────────────────────────
        # Nothing is written until the whole delta is representable, so one
        # refused change cannot leave a half-applied save behind.
        inserts: dict[str, dict] = {}
        pending = {
            message_id: payload
            for message_id, payload in delta_messages.items()
            if message_id not in rows
        }
        while pending:
            progress = False
            for message_id in list(pending):
                payload = pending[message_id]
                role = payload.get('role')
                parent_id = payload.get('parentId', payload.get('parent_id'))
                if role not in _DELTA_ROLES:
                    log.info('delta %s: ignoring %s without a valid role', chat_id, message_id)
                    skipped[message_id] = 'invalid_role'
                    pending.pop(message_id)
                    progress = True
                    continue
                if parent_id is not None and parent_id not in rows and parent_id not in inserts:
                    if parent_id in pending:
                        # its parent is in this delta and may still resolve
                        continue
                    log.warning('delta %s: dropping %s, parent is missing', chat_id, message_id)
                    skipped[message_id] = 'missing_parent'
                    pending.pop(message_id)
                    progress = True
                    continue
                timestamp = _epoch_seconds(payload.get('timestamp') or now)
                if timestamp < newest_timestamp:
                    # A stale snapshot re-sends a deleted message with its old
                    # timestamp; a real new message is newer than every row.
                    log.info('delta %s: refusing stale insert of %s', chat_id, message_id)
                    skipped[message_id] = 'stale'
                    pending.pop(message_id)
                    progress = True
                    continue
                data = {
                    key: value for key, value in payload.items() if key not in _DELTA_INSERT_DENYLIST
                }
                data.update(
                    id=message_id,
                    parentId=parent_id,
                    role=role,
                    timestamp=timestamp,
                    user_id=owner_id,
                )
                inserts[message_id] = data
                pending.pop(message_id)
                progress = True
            if not progress:
                for message_id in pending:
                    log.warning('delta %s: dropping %s, parent is missing', chat_id, message_id)
                    skipped[message_id] = 'missing_parent'
                break

        updates: dict[str, dict] = {}
        for message_id, payload in delta_messages.items():
            orm_row = rows.get(message_id)
            if orm_row is None:
                continue
            message = ChatMessages.row_to_message(orm_row, message_id)
            reason = self._delta_skip_reason(message, owner_id, payload, base_updated_at, orm_row.updated_at)
            if reason is not None:
                log.info('delta %s: skipping %s (%s)', chat_id, message_id, reason)
                skipped[message_id] = reason
                continue
            patch = {
                key: value for key, value in payload.items() if key not in _DELTA_UPDATE_DENYLIST
            }
            if 'parentId' in payload or 'parent_id' in payload:
                parent_id = payload.get('parentId', payload.get('parent_id'))
                if parent_id is not None and (
                    not isinstance(parent_id, str) or (parent_id not in rows and parent_id not in inserts)
                ):
                    log.warning('delta %s: %s proposed a missing parent', chat_id, message_id)
                    skipped[message_id] = 'invalid_parent'
                    continue
                patch['parentId'] = parent_id
            if patch:
                updates[message_id] = patch
            # An empty patch is a true no-op (the payload named nothing this
            # write owns); it is neither applied nor refused.

        # Judge the reparent batch by the graph it would leave behind: several
        # legitimate moves must not be refused for the links they started from,
        # and moves that only close a cycle together must not slip through.
        moved = [message_id for message_id, patch in updates.items() if 'parentId' in patch]
        if moved:
            cycle_at = self._first_cycle(rows, inserts, updates, moved)
            if cycle_at is not None:
                log.warning('delta %s: reparent batch closes a cycle at %s', chat_id, cycle_at)
                skipped.setdefault(cycle_at, 'invalid_parent')

        target_current = row.current_message_id
        if current_provided:
            if current_id is None:
                if rows or inserts:
                    # Clearing the pointer of a non-empty tree is not something
                    # this write can represent; saying 200 would claim it was.
                    log.warning('delta %s: cannot clear the pointer of a non-empty chat', chat_id)
                    skipped.setdefault('currentId', 'cannot_clear')
            elif current_id in rows or current_id in inserts:
                target_current = current_id
            else:
                # A pointer to a message this chat does not have is a stale or
                # foreign request, not a no-op: nothing it asked for can land.
                log.warning('delta %s: unknown currentId %s', chat_id, current_id)
                skipped.setdefault('currentId', 'unknown_current_id')

        if skipped:
            # Any refused actual change refuses the whole delta: the staged
            # inserts/updates above are not written, and neither is chat_patch.
            raise HTTPException(
                status_code=409,
                detail={'code': 'chat_message_delta_not_applied', 'skipped': skipped},
            )

        # ── write ────────────────────────────────────────────────────────
        for message_id, data in inserts.items():
            await ChatMessages.upsert_message(
                message_id, chat_id, owner_id, self._clean_null_bytes(data), db=session
            )
        for message_id, patch in updates.items():
            orm_row = rows.get(message_id)
            message = ChatMessages.row_to_message(orm_row, message_id)
            await ChatMessages.upsert_message(
                message_id,
                chat_id,
                message.get('user_id') or owner_id,
                self._clean_null_bytes(patch),
                db=session,
            )
            await self._clear_delta_ext_keys(session, chat_id, message_id, patch)
        changed = bool(inserts or updates)

        if chat_patch:
            # The non-message keys the request carried belong to the same save:
            # write them here, in this transaction, so a refused delta cannot
            # leave the metadata applied on its own.
            allowed = {key: value for key, value in chat_patch.items() if key in MARKED_PATCH_KEYS}
            dropped = set(chat_patch) - set(allowed)
            if dropped:
                log.warning('delta %s: ignoring non-patchable chat keys %s', chat_id, sorted(dropped))
            if allowed:
                await session.execute(
                    update(Chat)
                    .where(Chat.id == chat_id)
                    .values(chat=_json_key_patch_expression(session.bind.dialect.name, allowed))
                )
                if 'title' in allowed:
                    await session.execute(
                        update(Chat)
                        .where(Chat.id == chat_id)
                        .values(title=self._clean_null_bytes(allowed['title']))
                    )
                changed = True

        if changed or target_current != row.current_message_id:
            await self._touch_marked_chat(session, chat_id, current_id=target_current)
        # Release the write lock before re-reading the hydrated chat.
        await session.commit()
        chat_history_cache.invalidate(chat_id)
        return await self.get_chat_by_id(chat_id)

    @staticmethod
    async def _clear_delta_ext_keys(
        session: AsyncSession, chat_id: str, message_id: str, patch: dict
    ) -> None:
        """Drop extension keys a delta cleared.

        ``upsert_message`` only adds to ``ext`` (``_ext_of`` skips ``None``), so
        clearing a key that lives there — ``annotation``, ``originalContent``,
        ``feedbackId`` — needs an explicit removal or the old value survives.
        """
        cleared = [
            key
            for key, value in patch.items()
            if value is None and key not in _DELTA_COLUMN_KEYS
        ]
        if not cleared:
            return
        row = await session.get(ChatMessage, f'{chat_id}-{message_id}')
        if row is None or not isinstance(row.ext, dict):
            return
        ext = {key: value for key, value in row.ext.items() if key not in cleared}
        if 'info' in ext and isinstance(ext['info'], dict) and not ext['info']:
            ext.pop('info')
        row.ext = ext or None
        flag_modified(row, 'ext')

    @staticmethod
    def _delta_skip_reason(
        message: dict,
        owner_id: str,
        payload: dict,
        base_updated_at: int | None,
        row_updated_at: int | None,
    ) -> str | None:
        """Why this delta may not change one existing row, or None if it may."""
        author = message.get('user_id')
        if author and author != owner_id:
            # Another participant's message is not this writer's to change.
            return 'foreign_message'
        if message.get('role') == 'assistant' and message.get('done') is False:
            # Still generating: only the write that completes it may touch it.
            return None if payload.get('done') is True else 'still_generating'
        if base_updated_at is not None and (row_updated_at or 0) > base_updated_at:
            # The row changed after the snapshot this delta was built from.
            return 'conflict'
        return None

    def _delta_may_edit(
        message: dict,
        owner_id: str,
        payload: dict,
        base_updated_at: int | None,
        row_updated_at: int | None,
    ) -> bool:
        """Whether this delta may change one existing row."""
        return (
            Chats._delta_skip_reason(message, owner_id, payload, base_updated_at, row_updated_at) is None
        )

    @staticmethod
    def _first_cycle(
        rows: dict[str, Any],
        inserts: dict[str, dict],
        updates: dict[str, dict],
        affected: list[str],
    ) -> str | None:
        """The first affected node whose final link chain closes a cycle.

        The link of a node is read lazily — this delta's move first, then an
        insert, then the stored row — so a batch of moves is judged by the tree
        it would leave behind while the work stays proportional to the links
        actually touched, not to the size of the history.
        """

        def final_parent(node: str) -> str | None:
            patch = updates.get(node)
            if patch is not None and 'parentId' in patch:
                return patch['parentId']
            data = inserts.get(node)
            if data is not None:
                return data.get('parentId')
            orm_row = rows.get(node)
            return orm_row.parent_id if orm_row is not None else None

        safe: set[str] = set()
        for start in affected:
            seen: set[str] = set()
            node: str | None = start
            while node is not None:
                if node in safe:
                    break
                if node in seen:
                    return start
                seen.add(node)
                node = final_parent(node)
            safe.update(seen)
        return None

    async def update_chat_variables_by_id(
        self,
        id: str,
        variables: dict | None,
        db: AsyncSession | None = None,
        *,
        touch: bool = True,
        load_chat: bool = True,
    ) -> ChatModel | None:
        """Store ``variables``; ``load_chat=False`` never decodes the blob.

        The turn path only needs the write to land, and loading the row as an
        ORM entity would decode the whole embedded history (then decode it
        again to build the model) to store one small column.
        """
        try:
            async with get_async_db_context(db) as session:
                values: dict[str, Any] = {'variables': variables if isinstance(variables, dict) else {}}
                if touch:
                    values['updated_at'] = int(time.time())

                if not load_chat:
                    result = await session.execute(update(Chat).where(Chat.id == id).values(**values))
                    if not result.rowcount:
                        return None
                    await session.commit()
                    chat_history_cache.invalidate(id)
                    return None

                chat_item = await session.get(Chat, id)
                if chat_item is None:
                    return None

                chat_item.variables = values['variables']
                if touch:
                    chat_item.updated_at = values['updated_at']

                await session.commit()
                chat_history_cache.invalidate(id)
                return ChatModel.model_validate(chat_item)
        except Exception:
            return None

    async def update_chat_last_read_at_by_id(
        self, id: str, user_id: str, db: AsyncSession | None = None
    ) -> tuple[int, bool] | None:
        try:
            async with get_async_db_context(db) as session:
                chat = await session.get(Chat, id)
                if chat and chat.user_id == user_id:
                    last_read_at = int(time.time())
                    was_unread = chat.last_read_at is None or chat.updated_at > chat.last_read_at
                    chat.last_read_at = last_read_at
                    await session.commit()
                    return last_read_at, was_unread
                return None
        except Exception:
            return None

    async def mark_chat_unread_by_id(
        self, id: str, user_id: str, db: AsyncSession | None = None
    ) -> ChatTitleIdResponse | None:
        try:
            async with get_async_db_context(db) as session:
                chat = await session.get(Chat, id)
                if chat and chat.user_id == user_id:
                    chat.last_read_at = 0
                    await session.commit()
                    return ChatTitleIdResponse(
                        id=chat.id,
                        title=chat.title,
                        updated_at=chat.updated_at,
                        created_at=chat.created_at,
                        last_read_at=chat.last_read_at,
                    )
                return None
        except Exception:
            return None

    async def mark_chats_read_by_folder_ids(
        self, user_id: str, folder_ids: list[str], db: AsyncSession | None = None
    ) -> int:
        if not folder_ids:
            return 0

        async with get_async_db_context(db) as session:
            result = await session.execute(
                update(Chat)
                .where(
                    Chat.user_id == user_id,
                    Chat.folder_id.in_(folder_ids),
                    Chat.archived == False,
                    Chat.meta['internal'].as_boolean().is_not(True),
                )
                .values(last_read_at=Chat.updated_at)
            )
            await session.commit()
            return result.rowcount or 0

    async def mark_chats_read_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> int:
        async with get_async_db_context(db) as session:
            result = await session.execute(
                update(Chat)
                .where(
                    Chat.user_id == user_id,
                    Chat.archived == False,
                    Chat.meta['internal'].as_boolean().is_not(True),
                )
                .values(last_read_at=Chat.updated_at)
            )
            await session.commit()
            return result.rowcount or 0

    async def update_chat_title_by_id(self, id: str, title: str) -> ChatModel | None:
        try:
            async with self._chat_transaction(id) as (session, chat_item):
                if chat_item is None:
                    return None
                clean_title = self._clean_null_bytes(title)
                chat_item.title = clean_title
                chat_item.chat = {**(chat_item.chat or {}), 'title': clean_title}

                return ChatModel.model_validate(chat_item)
        except Exception:
            return None

    async def update_chat_tags_by_id(self, id: str, tags: list[str], user) -> None:
        """Replace a chat's tags. Runs after every completion with tag
        generation enabled, so only the meta column is read and written,
        never the chat blob."""
        async with get_async_db_context() as session:
            row = (await session.execute(select(Chat.meta).filter_by(id=id))).one_or_none()
            if row is None:
                return None

            meta = row[0] or {}
            old_tags = meta.get('tags', [])
            new_tags = [t for t in tags if t.replace(' ', '_').lower() != 'none']
            new_tag_ids = [t.replace(' ', '_').lower() for t in new_tags]

            # Single meta update
            await session.execute(update(Chat).filter_by(id=id).values(meta={**meta, 'tags': new_tag_ids}))
            await session.commit()

            # Batch-create any missing tag rows
            await Tags.ensure_tags_exist(new_tags, user.id, db=session)

            # Clean up orphaned old tags
            removed = set(old_tags) - set(new_tag_ids)
            if removed:
                await self.delete_orphan_tags_for_user(list(removed), user.id, db=session)

    async def get_chat_title_by_id(self, id: str) -> str | None:
        async with get_async_db_context() as session:
            result = await session.execute(select(Chat.title).filter_by(id=id))
            row = result.first()
            if row is None:
                return None
            return row[0] or 'New Chat'

    @staticmethod
    def get_unresolved_parent_ids(messages_map: dict) -> set[str]:
        """Return parent IDs referenced by messages but absent from the map.

        An empty set means the message graph is fully connected.
        """
        return {
            msg['parentId']
            for msg in messages_map.values()
            if msg.get('parentId') and msg['parentId'] not in messages_map
        }

    @staticmethod
    def merge_history(existing_history: dict | None, incoming_history: dict | None) -> dict:
        existing = (existing_history or {}).get('messages') or {}
        incoming = (incoming_history or {}).get('messages') or {}
        merged = {
            message_id: {**message, 'childrenIds': []}
            for message_id, message in {**existing, **incoming}.items()
            if isinstance(message, dict)
        }

        for message_id, message in merged.items():
            parent_id = message.get('parentId')
            if parent_id in merged:
                merged[parent_id]['childrenIds'].append(message_id)

        current_id = (incoming_history or {}).get('currentId')
        if current_id not in merged:
            current_id = (existing_history or {}).get('currentId')
            if current_id not in merged:
                current_id = None

        return {**(existing_history or {}), **(incoming_history or {}), 'messages': merged, 'currentId': current_id}

    @staticmethod
    def delete_message_from_history(history: dict, message_id: str) -> set[str]:
        messages = history.get('messages') or {}
        message = messages.get(message_id)
        if not isinstance(message, dict):
            return set()

        parent_id = message.get('parentId')
        child_ids = [child_id for child_id in (message.get('childrenIds') or []) if child_id in messages]
        grandchild_ids = [
            grandchild_id
            for child_id in child_ids
            for grandchild_id in (messages.get(child_id, {}).get('childrenIds') or [])
            if grandchild_id in messages
        ]

        if parent_id in messages:
            messages[parent_id]['childrenIds'] = [
                child_id for child_id in (messages[parent_id].get('childrenIds') or []) if child_id != message_id
            ] + grandchild_ids

        for grandchild_id in grandchild_ids:
            messages[grandchild_id]['parentId'] = parent_id

        deleted_ids = {message_id, *child_ids}
        for deleted_id in deleted_ids:
            messages.pop(deleted_id, None)

        current_id = parent_id
        child_ids = (
            [child_id for child_id, child in messages.items() if child.get('parentId') is None]
            if current_id is None
            else messages.get(current_id, {}).get('childrenIds', [])
        )
        visited_ids = set()
        while child_ids and child_ids[-1] not in visited_ids:
            current_id = child_ids[-1]
            visited_ids.add(current_id)
            child_ids = messages.get(current_id, {}).get('childrenIds', [])
        history['currentId'] = current_id if current_id in messages else None
        return deleted_ids

    @staticmethod
    def upsert_message_to_history(history: dict, message_id: str, message: dict) -> dict:
        messages = history.setdefault('messages', {})

        if message_id in messages:
            # Voice updates must not replace approval-resume metadata, and approval
            # pauses must retain the generated speech already attached to this turn.
            existing_meta = messages[message_id].get('meta')
            existing_meta = existing_meta if isinstance(existing_meta, dict) else {}
            incoming_meta = message.get('meta')
            if isinstance(incoming_meta, dict):
                if set(incoming_meta) <= {'voice', 'task_id'}:
                    message = {**message, 'meta': {**existing_meta, **incoming_meta}}
                else:
                    message = {
                        **message,
                        'meta': {
                            **{key: existing_meta[key] for key in ('voice', 'task_id') if key in existing_meta},
                            **incoming_meta,
                        },
                    }
            messages[message_id] = {
                **messages[message_id],
                **message,
            }
        else:
            message_parent_id = message.get('parentId')
            parent_id = message_parent_id
            if parent_id is None:
                for existing_id, existing_message in messages.items():
                    if message_id in existing_message.get('childrenIds', []):
                        parent_id = existing_id
                        break

            parent = messages.get(parent_id) if parent_id else None
            output = message.get('output') or []
            output_role = next(
                (item.get('role') for item in output if isinstance(item, dict) and item.get('role')),
                None,
            )
            role = message.get('role') or output_role
            if not role:
                parent_role = parent.get('role') if parent else None
                if parent_role == 'user':
                    role = 'assistant'
                elif parent_role == 'assistant':
                    role = 'user'
                else:
                    role = 'assistant'

            messages[message_id] = {
                **message,
                'id': message.get('id') or message_id,
                'parentId': message_parent_id if message_parent_id is not None else parent_id,
                'childrenIds': (message.get('childrenIds') if isinstance(message.get('childrenIds'), list) else []),
                'role': role,
                'timestamp': message.get('timestamp') or int(time.time()),
            }
            history['currentId'] = message_id

        ChatTable._add_child_id_to_parent(messages, messages[message_id].get('parentId'), message_id)
        return messages[message_id]

    async def backfill_messages_by_chat_id(self, chat_id: str, user_id: str, messages: dict[str, dict]) -> None:
        """Write messages to the ``chat_message`` table so future lookups
        use the fast path.  Errors are logged but never raised.
        """
        writable = {
            message_id: message
            for message_id, message in messages.items()
            if isinstance(message, dict) and message.get('role')
        }
        try:
            await ChatMessages.upsert_messages(chat_id, user_id, writable)
        except Exception as e:
            log.warning('Backfill failed for chat %s: %s', chat_id, e)

    async def _messages_marked(self, id: str, db: AsyncSession | None = None) -> bool:
        """Whether the chat's rows are verified complete (blob may be ignored).

        Reads only the marker column, never the embedded history.
        """
        async with get_async_db_context(db) as session:
            marker = (await session.execute(select(Chat.messages_normalized_at).filter_by(id=id))).scalar_one_or_none()
        return marker is not None

    @staticmethod
    def completion_candidates(rows: dict, embedded: dict) -> dict:
        """Backfill only messages whose absence is provable.

        A blob-only message cannot be told apart from a deleted one by its id or
        timestamp, so it is only written when an existing row points at it as a
        parent (a real graph gap). Everything else is reported as a conflict by
        ``message_store_conflict`` and the chat stays unmarked.

        With no rows at all the chat is pure legacy: the blob is the only source,
        so every message with a role is backfilled.
        """
        if not embedded:
            return {}
        if not rows:
            return {
                mid: message
                for mid, message in embedded.items()
                if isinstance(message, dict) and message.get('role')
            }

        referenced = {message.get('parentId') for message in rows.values() if message.get('parentId')}
        return {
            mid: message
            for mid, message in embedded.items()
            if isinstance(message, dict)
            and message.get('role')
            and mid not in rows
            and mid in referenced
        }

    @staticmethod
    def parent_chain_valid(messages: dict) -> bool:
        """Every message must reach a root through existing parents (any depth).

        Also rejects cycles, so a malformed blob cannot satisfy the check.
        """
        for message_id in messages:
            seen: set[str] = set()
            current = message_id
            while current is not None:
                if current in seen:
                    return False
                seen.add(current)
                message = messages.get(current)
                if not isinstance(message, dict):
                    return False
                current = message.get('parentId')
        return True

    @classmethod
    def message_store_conflict(
        cls, rows: dict, embedded: dict, current_id: str | None
    ) -> dict | None:
        """Why a chat cannot be marked complete, or ``None`` when it can.

        ``ambiguous`` maps a blob-only message id to the message: it has a valid
        shape and a resolvable parent, but no row references it and no timestamp
        can prove it was deleted. ``invalid_pointer``/``broken_chain`` name the
        structural failures that make the graph unusable.
        """
        merged = {
            mid: message for mid, message in embedded.items() if isinstance(message, dict) and mid not in rows
        }
        merged.update(rows)
        if not merged:
            return {'empty': True}

        referenced = {message.get('parentId') for message in rows.values() if message.get('parentId')}
        ambiguous = {
            mid: message
            for mid, message in merged.items()
            if mid not in rows
            and message.get('role')
            and (message.get('parentId') is None or message.get('parentId') in merged)
            and (not rows or mid not in referenced)
        }
        conflict: dict = {}
        if ambiguous:
            conflict['ambiguous'] = sorted(ambiguous)
        if not cls.parent_chain_valid(merged):
            conflict['broken_chain'] = True
        if not current_id or current_id not in merged:
            conflict['invalid_pointer'] = current_id
        return conflict or None

    @classmethod
    def message_storage_state(cls, rows: dict | None, marked: bool) -> str:
        """Classify a chat's message storage.

        ``normalized``  rows exist, every parent link resolves inside them and
                        the chat is marked; rows alone are authoritative.
        ``partial``     rows exist but the graph has gaps or the chat is
                        unmarked (interrupted dual write / half migration);
                        both sources are read, rows win.
        ``legacy``      no rows; the embedded JSON is the only source.
        """
        if not rows:
            return 'legacy'
        if not marked or cls.get_unresolved_parent_ids(rows):
            return 'partial'
        return 'normalized'

    async def normalize_chat_messages(self, id: str, db: AsyncSession | None = None) -> str | None:  # noqa: C901
        """Complete the ``chat_message`` rows for one chat, in its own transaction.

        A chat already marked ``messages_normalized_at`` is a pure no-op: the
        marker means the rows were verified complete, so the embedded history is
        neither decoded nor trusted and no row is written.

        For an unmarked chat the pass is idempotent and safe to retry, but it is
        deliberately conservative because a blob-only message cannot be told
        apart from a deleted one:

        - a chat with no rows is pure legacy; every message with a role is
          backfilled, since the blob is then the only source;
        - a chat with rows only backfills a blob-only message that a row points
          at as its parent — a provable graph gap;
        - any other blob-only node that still looks structurally valid is an
          ambiguity: the chat stays unmarked and the conflict is reported, so a
          deleted message is never resurrected and a live sibling is never
          silently dropped;
        - the marker is set only when the final message set is a valid graph
          (any depth to a root, no cycles) with a current pointer inside it.

        Returns ``'normalized'``, ``'partial'`` or ``'legacy'``, or ``None`` if
        the chat is gone. The conflict detail is logged for the caller to report.
        """
        async with self._chat_transaction(id) as (session, chat_item):
            if chat_item is None:
                return None

            # A marked chat never reads the embedded history again.
            if chat_item.messages_normalized_at is not None:
                return 'normalized'

            chat_blob = chat_item.chat or {}
            history = chat_blob.get('history') if isinstance(chat_blob.get('history'), dict) else {}
            embedded = history.get('messages') if isinstance(history.get('messages'), dict) else {}
            if not embedded and isinstance(chat_blob.get('messages'), list):
                embedded = {
                    message.get('id'): message
                    for message in chat_blob['messages']
                    if isinstance(message, dict) and message.get('id')
                }

            existing = await ChatMessages.get_messages_map_by_chat_id(id, db=session) or {}

            if not existing and embedded:
                # Pure legacy: the blob is the only source, but a broken graph
                # must stay legacy rather than become rows that look normalized.
                legacy_pointer = chat_item.current_message_id or history.get('currentId')
                if not self.parent_chain_valid(embedded) or (
                    legacy_pointer and legacy_pointer not in embedded
                ):
                    log.warning('Chat %s stays legacy: blob graph is not a valid tree', id)
                    chat_item.messages_normalized_at = None
                    return 'legacy'

            # Only fill what is provably missing; never overwrite a normalized
            # row and never resurrect a message the rows already dropped.
            missing = self.completion_candidates(existing, embedded)
            if missing:
                await ChatMessages.upsert_messages(id, chat_item.user_id, missing, db=session)
            # A row and the blob may both know a message id; extension keys that
            # only the blob carries (info.customField, fork metadata) are kept,
            # while every real column stays authoritative.
            shared = {mid: message for mid, message in embedded.items() if mid in existing}
            if shared:
                await ChatMessages.merge_missing_ext(id, shared, db=session)
            if missing or shared:
                existing = await ChatMessages.get_messages_map_by_chat_id(id, db=session) or {}

            current_id = chat_item.current_message_id or history.get('currentId')
            if not current_id and existing:
                current_id = next(iter(existing))

            conflict = self.message_store_conflict(existing, embedded, current_id)
            if conflict is not None:
                if conflict.get('empty'):
                    # A genuinely empty chat has nothing to preserve.
                    chat_item.messages_normalized_at = int(time.time())
                    return 'normalized'
                log.warning(
                    'Chat %s stays unnormalized: %s',
                    id,
                    ', '.join(f'{key}={value}' for key, value in sorted(conflict.items())),
                )
                chat_item.messages_normalized_at = None
                return 'partial' if existing else 'legacy'

            if not chat_item.current_message_id:
                # The pointer is part of the switch: without it a hydrated read
                # would have no leaf to walk from.
                chat_item.current_message_id = current_id
            chat_item.messages_normalized_at = int(time.time())
            return 'normalized'

    async def get_messages_map_by_chat_id(self, id: str) -> dict | None:
        """Message map for walking history (see ``get_message_list``).

        Prefer ``chat_message`` rows to avoid loading the large embedded
        history; fall back to the legacy JSON when no rows exist.
        When rows exist but the parent-link graph has gaps (e.g. migration
        failures), missing messages are merged from the legacy history
        and backfilled so future requests self-heal.
        """
        # Rows first. The marker is read without the blob because a marked chat
        # never needs its embedded history again — not even when the rows are
        # gone (every message deleted), where the answer is an empty map rather
        # than the stale blob.
        messages_map, marker = await ChatMessages.get_messages_map_and_marker(id)

        if marker is not None:
            return messages_map or {}

        if messages_map is not None:

            # Unmarked or gapped: both sources are read, rows win, and the
            # missing links are completed so the next read is row-only.
            chat = await self.get_chat_by_id(id)
            if chat is None:
                return messages_map

            history_messages = chat.chat.get('history', {}).get('messages', {}) or {}
            if not history_messages and isinstance(chat.chat.get('messages'), list):
                history_messages = {
                    message.get('id'): message
                    for message in chat.chat['messages']
                    if isinstance(message, dict) and message.get('id')
                }

            # Rows are authoritative: only fill ids the rows do not have. The
            # merged map is re-linked so a blob-only branch node stays attached
            # to its parent instead of being cut off by the row-derived graph.
            blob_only = {
                message_id: message
                for message_id, message in history_messages.items()
                if message_id not in messages_map and isinstance(message, dict)
            }
            if blob_only:
                rows_only = {mid: message for mid, message in messages_map.items() if mid not in blob_only}
                messages_map = self.merge_partial_messages(messages_map, blob_only)
                # Backfill only what is provable. Writing an ambiguous blob-only
                # node back as a row would turn a possibly-deleted message into
                # a live one, and would let a later pass mark the chat complete.
                provable = self.completion_candidates(rows_only, blob_only)
                if provable:
                    await self.backfill_messages_by_chat_id(id, chat.user_id, provable)

            return messages_map

        # No rows — fall back to the legacy embedded history.
        chat = await self.get_chat_by_id(id)
        if chat is None:
            return None

        history_messages = chat.chat.get('history', {}).get('messages', {}) or {}

        # Backfill so future requests use the fast path.
        if history_messages:
            await self.backfill_messages_by_chat_id(id, chat.user_id, history_messages)

        return history_messages

    async def get_message_by_id_and_message_id(self, id: str, message_id: str) -> dict | None:
        messages_map = await ChatMessages.get_messages_map_by_chat_id(id)
        if messages_map and message_id in messages_map:
            return messages_map[message_id]

        # A marked chat's rows are complete: a message absent from them was
        # deleted, so the embedded copy must not be read back.
        if await self._messages_marked(id):
            return None

        # Messages the frontend saved straight into the chat blob have no chat_message row yet.
        async with get_async_db_context() as session:
            result = await session.execute(select(Chat.chat[('history', 'messages')]).filter_by(id=id))
            row = result.one_or_none()

        if row is None:
            return None

        messages = row[0] or {}
        return self._clean_null_bytes(messages.get(message_id, {}))

    async def get_message_metadata(
        self,
        chat_id: str,
        message_id: str,
        metadata_key: Literal['files', 'sources', 'embeds'],
    ) -> Any | None:
        """Read one message metadata field without rebuilding the whole history."""
        async with get_async_db_context() as db:
            # Read the column directly; some stored rows cannot be validated as full ChatMessageModel objects.
            result = await db.execute(
                select(getattr(ChatMessage, metadata_key)).where(ChatMessage.id == f'{chat_id}-{message_id}')
            )
            metadata_row = result.first()

        if metadata_row is not None:
            return metadata_row[0]

        # A marked chat's rows are complete: a missing row means the message is
        # gone, not that its metadata lives in the embedded history.
        if await self._messages_marked(chat_id):
            return None

        chat = await self.get_chat_by_id(chat_id)
        if chat is None:
            return None

        message = chat.chat.get('history', {}).get('messages', {}).get(message_id, {})
        return message.get(metadata_key)

    async def _insert_marked_chat_turn(  # noqa: C901
        self,
        session,
        row,
        user,
        user_message,
        message_ids,
        chat_files=None,
        chat_fields=None,
        chat_variables=None,
    ):
        """Start a turn on a marked chat using rows only.

        Matches the legacy validations (duplicate ids, an already-used reply,
        foreign messages, a missing parent) against the normalized rows instead
        of the embedded history, then writes the new messages and the current
        pointer in the caller's transaction.
        """
        from fastapi import HTTPException

        chat_id = row.id
        user_message_id = user_message.get('id') if user_message else None
        assistant_ids = [entry.get('message_id') for entry in message_ids]
        ids = [user_message_id, *assistant_ids] if user_message else assistant_ids
        if not all(isinstance(mid, str) and mid for mid in ids) or len(set(ids)) != len(ids):
            raise HTTPException(409, 'Message already exists or has an invalid ID.')

        parent_id = user_message.get('parentId') if user_message else None
        # One read for every id the turn validates (user message, parent, replies).
        existing = await ChatMessages.get_messages_map_by_ids(
            chat_id, [mid for mid in (user_message_id, parent_id, *assistant_ids) if mid], db=session
        )

        if user_message:
            current = existing.get(user_message_id)
            if current and (current.get('role') != 'user' or (current.get('user_id') or row.user_id) != user.id):
                raise HTTPException(403, 'You can only regenerate your own messages.')
            if current:
                parent_id = current.get('parentId')
            if parent_id is not None and parent_id not in existing:
                raise HTTPException(409, 'Parent message no longer exists.')

        for mid in assistant_ids:
            existing_reply = existing.get(mid)
            if existing_reply and (
                existing_reply.get('role') != 'assistant'
                or existing_reply.get('done')
                or existing_reply.get('content')
                or existing_reply.get('output')
                or (existing_reply.get('user_id') or row.user_id) != user.id
                or (user_message and existing_reply.get('parentId') != user_message_id)
            ):
                raise HTTPException(409, 'Message already exists or has an invalid ID.')

        turn: dict[str, dict] = {}
        now = int(time.time())
        if user_message:
            current = existing.get(user_message_id)
            message = dict(current or user_message)
            if current is None:
                message.update(
                    id=user_message_id,
                    parentId=parent_id,
                    role='user',
                    timestamp=now,
                    user_id=user.id,
                    user={'id': user.id, 'name': user.name},
                )
            elif 'models' in user_message:
                message = {**current, 'models': user_message['models']}
            await ChatMessages.upsert_message(
                user_message_id, chat_id, user.id, self._clean_null_bytes(message), db=session
            )
            turn[user_message_id] = message

        for entry in message_ids:
            mid = entry['message_id']
            message = {
                'id': mid,
                'parentId': user_message_id,
                'childrenIds': [],
                'role': 'assistant',
                'content': '',
                'done': False,
                'model': entry['model_id'],
                'modelIdx': entry.get('modelIdx'),
                'timestamp': now,
                'user_id': user.id,
            }
            await ChatMessages.upsert_message(mid, chat_id, user.id, message, db=session)
            turn[mid] = message

        children = await ChatMessages.get_children_ids_by_parents(
            chat_id, [mid for mid in (user_message_id, parent_id) if mid], db=session
        )
        for mid, message in turn.items():
            message['childrenIds'] = children.get(mid, [])
        # The reply rows are the turn's, so the pointer is the last one (the
        # legacy history path ends on the last upserted message id).
        current_id = assistant_ids[-1] if assistant_ids else user_message_id
        extra: dict[str, Any] = {}
        patch = {key: value for key, value in (chat_fields or {}).items() if key in MARKED_PATCH_KEYS}
        if patch:
            extra['chat'] = _json_key_patch_expression(session.bind.dialect.name, patch)
            if 'title' in patch:
                extra['title'] = self._clean_null_bytes(patch['title'])
        if chat_variables is not None:
            extra['variables'] = chat_variables if isinstance(chat_variables, dict) else {}
        await self._touch_marked_chat(session, chat_id, current_id=current_id, extra=extra)
        if chat_files:
            await self._insert_chat_files(session, chat_id, chat_files, user.id)
        await session.flush()

        await session.commit()
        chat_history_cache.invalidate(chat_id)
        if parent_id and parent_id in existing:
            parent = dict(existing[parent_id])
            parent['childrenIds'] = children.get(parent_id, [])
            turn[parent_id] = parent
        return {'messages': turn, 'currentId': current_id}

    async def insert_chat_turn(  # noqa: C901
        self,
        chat_id,
        user,
        user_message,
        message_ids,
        chat_files=None,
        chat_fields=None,
        chat_variables=None,
    ):
        from fastapi import HTTPException

        scalars = await self._chat_scalars(chat_id)
        if scalars is not None and scalars.messages_normalized_at is not None:
            # Marked chat: decide access from scalars so the turn start does not
            # deserialize the embedded history.
            if not await self._can_write_marked_chat(chat_id, user, row=scalars):
                raise HTTPException(403, 'Chat continuation is not allowed.')
        elif not await self.get_accessible_chat_by_id(chat_id, user, permission='write'):
            raise HTTPException(403, 'Chat continuation is not allowed.')
        async with self._marked_chat_transaction(chat_id) as (db, row):
            if row is None:
                raise HTTPException(404, 'Chat not found.')
            if row.messages_normalized_at is not None:
                return await self._insert_marked_chat_turn(
                    db,
                    row,
                    user,
                    user_message,
                    message_ids,
                    chat_files,
                    chat_fields=chat_fields,
                    chat_variables=chat_variables,
                )
        async with self._chat_transaction(chat_id) as (db, chat):
            if not chat:
                raise HTTPException(404, 'Chat not found.')
            history = (chat.chat or {}).get('history') or {'messages': {}, 'currentId': None}
            messages = history.get('messages') or {}
            user_message_id = user_message.get('id')
            assistant_ids = [entry.get('message_id') for entry in message_ids]
            ids = [user_message_id, *assistant_ids] if user_message else assistant_ids
            if not all(isinstance(mid, str) and mid for mid in ids) or len(set(ids)) != len(ids):
                raise HTTPException(409, 'Message already exists or has an invalid ID.')
            # An empty reply may be prepared before the request.
            for mid in assistant_ids:
                existing_reply = messages.get(mid)
                if existing_reply and (
                    existing_reply.get('role') != 'assistant'
                    or existing_reply.get('done')
                    or existing_reply.get('content')
                    or existing_reply.get('output')
                    or (existing_reply.get('user_id') or chat.user_id) != user.id
                    or (user_message and existing_reply.get('parentId') != user_message_id)
                ):
                    raise HTTPException(409, 'Message already exists or has an invalid ID.')
            turn = {}
            parent_id = None
            if user_message:
                existing = messages.get(user_message_id)
                if existing and (
                    existing.get('role') != 'user' or (existing.get('user_id') or chat.user_id) != user.id
                ):
                    raise HTTPException(403, 'You can only regenerate your own messages.')
                parent_id = existing.get('parentId') if existing else user_message.get('parentId')
                if parent_id is not None and parent_id not in messages:
                    raise HTTPException(409, 'Parent message no longer exists.')
                message = existing or (
                    dict(user_message)
                    if chat.user_id == user.id
                    else {key: user_message[key] for key in ('content', 'files', 'models') if key in user_message}
                )
                if not existing:
                    message.update(
                        id=user_message_id,
                        parentId=parent_id,
                        role='user',
                        childrenIds=[],
                        timestamp=int(time.time()),
                        user_id=user.id,
                        user={'id': user.id, 'name': user.name},
                    )
                elif 'models' in user_message:
                    message = {**existing, 'models': user_message['models']}
                turn[user_message_id] = self.upsert_message_to_history(
                    history, user_message_id, self._clean_null_bytes(message)
                )
            for entry in message_ids:
                mid = entry['message_id']
                turn[mid] = self.upsert_message_to_history(
                    history,
                    mid,
                    {
                        'id': mid,
                        'parentId': user_message_id,
                        'childrenIds': [],
                        'role': 'assistant',
                        'content': '',
                        'done': False,
                        'model': entry['model_id'],
                        'modelIdx': entry.get('modelIdx'),
                        'timestamp': int(time.time()),
                        'user_id': user.id,
                    },
                )
            # Unmarked: the same keys merge into the blob inside this
            # transaction, exactly as a separate metadata save would have.
            chat.chat = {**(chat.chat or {}), **(chat_fields or {}), 'history': history}
            if chat_variables is not None:
                chat.variables = chat_variables if isinstance(chat_variables, dict) else {}
            flag_modified(chat, 'chat')
            chat.current_message_id = history['currentId']
            chat.updated_at = int(time.time())
            for mid, message in turn.items():
                await ChatMessages.upsert_message(mid, chat_id, user.id, message, db=db)
            if chat_files:
                await self._insert_chat_files(db, chat_id, chat_files, user.id)
            if parent_id:
                turn[parent_id] = history['messages'][parent_id]
            return {'messages': turn, 'currentId': history['currentId']}

    async def upsert_message_to_chat_by_id_and_message_id(  # noqa: C901
        self,
        id: str,
        message_id: str,
        message: dict,
        *,
        touch: bool = True,
        load_chat: bool = False,
    ) -> ChatModel | None:
        if not message.get('content'):
            output_text = get_output_text(message.get('output'))
            if output_text:
                message['content'] = output_text

        message = self._clean_null_bytes(message)
        message_id = self._clean_null_bytes(message_id)

        try:
            async with self._marked_chat_transaction(id) as (session, row):
                if row is None:
                    return None

                if row.messages_normalized_at is not None:
                    # Marked chat: incremental row write only. ``chat.chat`` is
                    # neither loaded nor rewritten; the pointer is a scalar.
                    existing = await ChatMessages.get_message_by_id(f'{id}-{message_id}', db=session)
                    await ChatMessages.upsert_message(
                        message_id, id, message.get('user_id') or row.user_id, message, db=session
                    )
                    current_id = row.current_message_id or message_id
                    if existing is None:
                        # A brand-new message becomes the current leaf, matching
                        # the legacy ``upsert_message_to_history`` behaviour.
                        current_id = message_id
                    if touch:
                        await self._touch_marked_chat(session, id, current_id=current_id)
                    elif existing is None:
                        await session.execute(
                            update(Chat).where(Chat.id == id).values(current_message_id=current_id)
                        )
                    await session.commit()
                    chat_history_cache.invalidate(id)
                    if load_chat:
                        return await self.get_chat_by_id(id)
                    # Most callers only use user_id / the current pointer. Return
                    # a scalars-only model so they do not pay for re-reading the
                    # embedded history; `load_chat=True` returns the full chat.
                    return ChatModel(
                        id=row.id,
                        user_id=row.user_id,
                        title=row.title,
                        chat={},
                        created_at=row.created_at or 0,
                        updated_at=int(time.time()),
                        current_message_id=current_id,
                        messages_normalized_at=row.messages_normalized_at,
                    )

            async with self._chat_transaction(id) as (session, chat_item):
                if chat_item is None:
                    return None

                chat = chat_item.chat or {}
                self._repair_chat_current_id(chat)

                history = chat.get('history', {})
                saved_message = self.upsert_message_to_history(history, message_id, message)
                await ChatMessages.upsert_message(
                    message_id, id, saved_message.get('user_id') or chat_item.user_id, saved_message, db=session
                )
                chat['history'] = history
                chat_item.chat = chat  # chat is a fresh dict when the column was empty
                chat_item.title = self._clean_null_bytes(chat.get('title', 'New Chat'))
                chat_item.current_message_id = self.get_current_message_id(chat)
                flag_modified(chat_item, 'chat')

                if touch:
                    chat_item.updated_at = int(time.time())

                updated_chat = ChatModel.model_validate(chat_item)
                chat_history_cache.invalidate(id)

            return await self.hydrate_normalized_history(updated_chat)
        except Exception:
            return None

    async def _delete_marked_message(self, session, row, message_id: str) -> ChatModel | None:
        """Delete one branch node and its direct children, rows only."""
        chat_id = row.id
        target = await ChatMessages.get_message_by_id(f'{chat_id}-{message_id}', db=session)
        if target is None:
            return None

        parent_id = target.parent_id
        child_ids = (await ChatMessages.get_children_ids_by_parents(chat_id, [message_id], db=session)).get(
            message_id, []
        )
        grandchild_ids = (
            await ChatMessages.get_children_ids_by_parents(chat_id, child_ids, db=session)
        ) if child_ids else {}
        # Deleting a node removes it and its children; grandchildren move up.
        deleted_ids = {message_id, *child_ids}
        await ChatMessages.delete_message_ids_by_chat_id(chat_id, deleted_ids, db=session)
        for child_id in child_ids:
            for grandchild_id in grandchild_ids.get(child_id, []):
                await session.execute(
                    update(ChatMessage)
                    .where(ChatMessage.id == f'{chat_id}-{grandchild_id}')
                    .values(parent_id=parent_id)
                )

        # The pointer follows the surviving branch: parent, then its last child.
        current_id = parent_id
        if current_id is None:
            roots = await session.execute(
                select(ChatMessage.id)
                .where(ChatMessage.chat_id == chat_id, ChatMessage.parent_id.is_(None))
                .order_by(ChatMessage.created_at.asc())
            )
            root_ids = [row_id[len(chat_id) + 1 :] for (row_id,) in roots.all()]
            current_id = root_ids[0] if root_ids else None
        seen: set[str] = set()
        while current_id and current_id not in seen:
            seen.add(current_id)
            children = (await ChatMessages.get_children_ids_by_parents(chat_id, [current_id], db=session)).get(
                current_id, []
            )
            if not children:
                break
            current_id = children[-1]

        await self._touch_marked_chat(session, chat_id, current_id=current_id)
        await session.commit()
        return await self.get_chat_by_id(chat_id)

    async def delete_message_from_chat_by_id_and_message_id(self, id: str, message_id: str) -> ChatModel | None:
        try:
            async with self._marked_chat_transaction(id) as (session, row):
                if row is None:
                    return None
                if row.messages_normalized_at is not None:
                    return await self._delete_marked_message(session, row, message_id)

            async with self._chat_transaction(id) as (session, chat_item):
                if chat_item is None:
                    return None

                chat = chat_item.chat or {}
                self._repair_chat_current_id(chat)

                history = chat.get('history', {})
                parent_id = ((history.get('messages') or {}).get(message_id) or {}).get('parentId')
                deleted_ids = self.delete_message_from_history(history, message_id)
                await ChatMessages.delete_message_ids_by_chat_id(id, deleted_ids, db=session)
                if not deleted_ids:
                    chat_item.chat = chat
                    chat_item.title = self._clean_null_bytes(chat.get('title', 'New Chat'))
                    chat_item.current_message_id = self.get_current_message_id(chat)
                    flag_modified(chat_item, 'chat')

                    return ChatModel.model_validate(chat_item)

                for mid, message in (history.get('messages') or {}).items():
                    if message.get('parentId') == parent_id:
                        await ChatMessages.upsert_message(
                            mid, id, message.get('user_id') or chat_item.user_id, message, db=session
                        )

                chat['history'] = history
                chat_item.chat = chat
                chat_item.title = self._clean_null_bytes(chat.get('title', 'New Chat'))
                chat_item.current_message_id = self.get_current_message_id(chat)
                flag_modified(chat_item, 'chat')
                chat_item.updated_at = int(time.time())

                updated_chat = ChatModel.model_validate(chat_item)

            return updated_chat
        except Exception:
            return None

    async def add_message_status_to_chat_by_id_and_message_id(
        self, id: str, message_id: str, status: dict
    ) -> ChatModel | None:
        try:
            status = self._clean_null_bytes(status)
            async with self._marked_chat_transaction(id) as (session, row):
                if row is None:
                    return None
                if row.messages_normalized_at is not None:
                    # Marked chat: append to the row's status history only.
                    message = await ChatMessages.get_message_by_id(f'{id}-{message_id}', db=session)
                    if message is None:
                        return None
                    history = list(message.status_history or [])
                    history.append(status)
                    await ChatMessages.upsert_message(
                        message_id,
                        id,
                        message.user_id or row.user_id,
                        {'statusHistory': history},
                        db=session,
                    )
                    await session.commit()
                    return ChatModel(
                        id=row.id,
                        user_id=row.user_id,
                        title=row.title,
                        chat={},
                        created_at=row.created_at or 0,
                        updated_at=int(time.time()),
                        current_message_id=row.current_message_id,
                        messages_normalized_at=row.messages_normalized_at,
                    )

            async with self._chat_transaction(id) as (session, chat_item):
                if chat_item is None:
                    return None

                chat = chat_item.chat or {}
                self._repair_chat_current_id(chat)
                history = chat.get('history', {})

                if message_id in history.get('messages', {}):
                    status_history = history['messages'][message_id].get('statusHistory', [])
                    status_history.append(status)
                    history['messages'][message_id]['statusHistory'] = status_history
                    message = history['messages'][message_id]
                    await ChatMessages.upsert_message(
                        message_id, id, message.get('user_id') or chat_item.user_id, message, db=session
                    )

                chat['history'] = history
                chat_item.chat = chat
                chat_item.title = self._clean_null_bytes(chat.get('title', 'New Chat'))
                chat_item.current_message_id = self.get_current_message_id(chat)
                flag_modified(chat_item, 'chat')

                return ChatModel.model_validate(chat_item)
        except Exception:
            return None

    async def add_message_files_by_id_and_message_id(
        self, id: str, message_id: str, files: list[dict]
    ) -> list[dict] | None:
        async with self._marked_chat_transaction(id) as (session, row):
            if row is None:
                return None
            if row.messages_normalized_at is not None:
                # Marked chat: append to the row's files only.
                message = await ChatMessages.get_message_by_id(f'{id}-{message_id}', db=session)
                if message is None:
                    return None
                message_files = list(message.files or []) + files
                await ChatMessages.upsert_message(
                    message_id,
                    id,
                    message.user_id or row.user_id,
                    {'files': self._clean_null_bytes(message_files)},
                    db=session,
                )
                await self._touch_marked_chat(session, id)
                await session.commit()
                return message_files

        async with self._chat_transaction(id) as (session, chat_item):
            if chat_item is None:
                return None

            chat = chat_item.chat or {}
            history = chat.get('history', {})

            message_files = []

            if message_id in history.get('messages', {}):
                message_files = history['messages'][message_id].get('files', [])
                message_files = message_files + files
                history['messages'][message_id]['files'] = message_files
                message = history['messages'][message_id]
                await ChatMessages.upsert_message(
                    message_id,
                    id,
                    message.get('user_id') or chat_item.user_id,
                    self._clean_null_bytes(message),
                    db=session,
                )

            chat['history'] = history
            chat_item.chat = self._clean_null_bytes(chat)
            # History was mutated in place, so the new blob compares equal to the loaded one.
            flag_modified(chat_item, 'chat')
            chat_item.updated_at = int(time.time())

            return message_files

    async def insert_shared_chat_by_chat_id(self, chat_id: str, db: AsyncSession | None = None) -> ChatModel | None:
        """Create a shared snapshot for a chat. Returns the original chat with share_id set."""
        from open_webui.models.shared_chats import SharedChats

        async with get_async_db_context(db) as session:
            chat = await session.get(Chat, chat_id)
            if not chat:
                return None

            # If already shared, just update the existing snapshot
            if chat.share_id:
                return await self.update_shared_chat_by_chat_id(chat_id, db=session)

            shared = await SharedChats.create(chat_id, chat.user_id, db=session)
            if not shared:
                return None

            # Set share_id on the original chat
            chat.share_id = shared.id
            await session.commit()
            return ChatModel.model_validate(chat)  # return the updated original

    # refresh helper
    async def update_shared_chat_by_chat_id(
        self,
        chat_id: str,
        db: AsyncSession | None = None,
    ) -> ChatModel | None:
        """Refresh the shared snapshot with current chat content."""
        from open_webui.models.shared_chats import SharedChats

        async with get_async_db_context(db) as session:
            record = await session.get(Chat, chat_id)
            if not record or not record.share_id:
                return await self.insert_shared_chat_by_chat_id(chat_id, db=session)
            await SharedChats.update(record.share_id, db=session)
            return ChatModel.model_validate(record)
        # unreachable — context manager above always returns
        return

    async def delete_shared_chat_by_chat_id(self, chat_id: str, db: AsyncSession | None = None) -> bool:
        """Delete shared snapshot for a chat."""
        from open_webui.models.shared_chats import SharedChats

        try:
            return await SharedChats.delete_by_chat_id(chat_id, db=db)
        except Exception:
            return False

    async def unarchive_all_chats_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await session.execute(update(Chat).filter_by(user_id=user_id).values(archived=False))
                await session.commit()
                return True
        except Exception:
            return False

    async def update_chat_share_id_by_id(
        self, id: str, share_id: str | None, db: AsyncSession | None = None
    ) -> ChatModel | None:
        try:
            async with get_async_db_context(db) as session:
                chat = await session.get(Chat, id)
                chat.share_id = share_id
                await session.commit()
                return ChatModel.model_validate(chat)
        except Exception:
            return None

    async def toggle_chat_pinned_by_id(self, id: str, db: AsyncSession | None = None) -> ChatModel | None:
        try:
            async with get_async_db_context(db) as session:
                chat = await session.get(Chat, id)
                chat.pinned = not chat.pinned
                chat.updated_at = int(time.time())
                chat.last_read_at = int(time.time())
                await session.commit()
                return ChatModel.model_validate(chat)
        except Exception:
            return None

    async def toggle_chat_archive_by_id(self, id: str, db: AsyncSession | None = None) -> ChatModel | None:
        try:
            async with get_async_db_context(db) as session:
                chat = await session.get(Chat, id)
                chat.archived = not chat.archived
                chat.folder_id = None
                chat.updated_at = int(time.time())
                chat.last_read_at = int(time.time())
                await session.commit()
                return ChatModel.model_validate(chat)
        except Exception:
            return None

    async def archive_all_chats_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await session.execute(update(Chat).filter_by(user_id=user_id).values(archived=True))
                await session.commit()
                return True
        except Exception:
            return False

    async def get_archived_chat_list_by_user_id(
        self,
        user_id: str,
        filter: dict | None = None,
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.id, Chat.title, Chat.updated_at, Chat.created_at).filter_by(
                user_id=user_id, archived=True
            )
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))

            if filter:
                query_key = filter.get('query')
                if query_key:
                    stmt = stmt.filter(Chat.title.ilike(f'%{query_key}%'))

                order_by = filter.get('order_by')
                direction = filter.get('direction')

                if order_by and direction:
                    if not getattr(Chat, order_by, None):
                        raise ValueError('Invalid order_by field')

                    if direction.lower() == 'asc':
                        stmt = stmt.order_by(getattr(Chat, order_by).asc(), Chat.id)
                    elif direction.lower() == 'desc':
                        stmt = stmt.order_by(getattr(Chat, order_by).desc(), Chat.id)
                    else:
                        raise ValueError('Invalid direction for ordering')
            else:
                stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()
            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                    }
                )
                for chat in all_chats
            ]

    async def count_archived_chats_by_user_id(
        self,
        user_id: str,
        db: AsyncSession | None = None,
    ) -> int:
        async with get_async_db_context(db) as session:
            stmt = select(func.count(Chat.id)).filter_by(user_id=user_id, archived=True)
            result = await session.execute(stmt.where(Chat.meta['internal'].as_boolean().is_not(True)))
            return result.scalar() or 0

    async def get_shared_chat_list_by_user_id(
        self,
        user_id: str,
        filter: dict | None = None,
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> list[SharedChatResponse]:
        """Delegate to SharedChats for listing shared chats by user."""
        from open_webui.models.shared_chats import SharedChats

        return await SharedChats.get_by_user_id(user_id, filter=filter, skip=skip, limit=limit, db=db)

    async def get_chat_list_by_user_id(
        self,
        user_id: str,
        include_archived: bool = False,
        filter: dict | None = None,
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.id, Chat.title, Chat.updated_at, Chat.created_at, Chat.last_read_at).filter_by(
                user_id=user_id
            )
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))
            if not include_archived:
                stmt = stmt.filter_by(archived=False)

            if filter:
                query_key = filter.get('query')
                if query_key:
                    stmt = stmt.filter(Chat.title.ilike(f'%{query_key}%'))

                order_by = filter.get('order_by')
                direction = filter.get('direction')

                if order_by and direction and getattr(Chat, order_by):
                    if direction.lower() == 'asc':
                        stmt = stmt.order_by(getattr(Chat, order_by).asc(), Chat.id)
                    elif direction.lower() == 'desc':
                        stmt = stmt.order_by(getattr(Chat, order_by).desc(), Chat.id)
                    else:
                        raise ValueError('Invalid direction for ordering')
            else:
                stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()
            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                        'last_read_at': chat[4],
                    }
                )
                for chat in all_chats
            ]

    async def get_chat_title_id_list_by_user_id(
        self,
        user_id: str,
        include_archived: bool = False,
        include_folders: bool = False,
        include_pinned: bool = False,
        sort_by: str = 'updated_at',
        sort_dir: str = 'desc',
        skip: int | None = None,
        limit: int | None = None,
        db: AsyncSession | None = None,
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.id, Chat.title, Chat.updated_at, Chat.created_at, Chat.last_read_at).filter_by(
                user_id=user_id
            )
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))

            if not include_folders:
                stmt = stmt.filter_by(folder_id=None)

            if not include_pinned:
                stmt = stmt.filter(or_(Chat.pinned == False, Chat.pinned == None))

            if not include_archived:
                stmt = stmt.filter_by(archived=False)

            stmt = stmt.order_by(*chat_list_order(sort_by, sort_dir))

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()

            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                        'last_read_at': chat[4],
                    }
                )
                for chat in all_chats
            ]

    async def get_chat_list_by_chat_ids(
        self,
        chat_ids: list[str],
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> list[ChatModel]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat).filter(Chat.id.in_(chat_ids)).filter_by(archived=False)
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))
            result = await session.execute(stmt.order_by(Chat.updated_at.desc()))
            all_chats = result.scalars().all()
            return [ChatModel.model_validate(chat) for chat in all_chats]

    async def get_chat_metas_by_chat_ids(
        self,
        chat_ids: list[str],
        include_archived: bool = False,
        db: AsyncSession | None = None,
    ) -> list[dict]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.meta).filter(Chat.id.in_(chat_ids))
            if not include_archived:
                stmt = stmt.filter_by(archived=False)

            result = await session.execute(stmt)
            return [meta for meta in result.scalars().all() if isinstance(meta, dict)]

    async def get_chats_by_model_id(
        self,
        model_id: str,
        filter: dict | None = None,
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> dict:
        from open_webui.models.users import User

        async with get_async_db_context(db) as session:
            chat_ids = (
                select(ChatMessage.chat_id).filter(ChatMessage.model_id == model_id).group_by(ChatMessage.chat_id)
            )

            if filter:
                if filter.get('start_date'):
                    chat_ids = chat_ids.filter(ChatMessage.created_at >= filter.get('start_date'))
                if filter.get('end_date'):
                    chat_ids = chat_ids.filter(ChatMessage.created_at <= filter.get('end_date'))

            chat_ids = chat_ids.subquery()

            stmt = (
                select(Chat.id, Chat.user_id, Chat.title, Chat.updated_at, User.name.label('user_name'))
                .join(chat_ids, chat_ids.c.chat_id == Chat.id)
                .outerjoin(User, User.id == Chat.user_id)
                .where(Chat.meta['internal'].as_boolean().is_not(True))
            )

            order_by = filter.get('order_by') if filter else None
            direction = filter.get('direction') if filter else None
            is_asc = direction == 'asc'

            if order_by == 'title':
                primary_sort = Chat.title.asc() if is_asc else Chat.title.desc()
            elif order_by == 'user_name':
                primary_sort = User.name.asc() if is_asc else User.name.desc()
            else:
                primary_sort = Chat.updated_at.asc() if is_asc else Chat.updated_at.desc()

            stmt = stmt.order_by(primary_sort, Chat.id.asc())

            count_result = await session.execute(select(func.count()).select_from(stmt.subquery()))
            total = count_result.scalar()

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            return {
                'items': [
                    {
                        'chat_id': chat.id,
                        'user_id': chat.user_id,
                        'user_name': chat.user_name,
                        'first_message': chat.title,
                        'updated_at': chat.updated_at,
                    }
                    for chat in result.all()
                ],
                'total': total,
            }

    # retrieve conversation
    @staticmethod
    def merge_partial_messages(rows: dict, blob_messages: dict) -> dict:
        """Merge row messages with blob-only ones, keeping the branch graph whole.

        Rows win per message id. A blob-only message (a branch node that has no
        row yet, e.g. a frontend write or a branch awaiting backfill) is kept
        *and* re-linked into its parent's ``childrenIds`` — the row-derived map
        only knows row children, so merging without re-linking would silently
        cut a live branch off its parent.
        """
        merged = {
            message_id: message
            for message_id, message in blob_messages.items()
            if isinstance(message, dict) and message_id not in rows
        }
        merged.update(rows)

        # Re-link every child that is present in the merged set, in a stable
        # order: existing row-derived children first, then recovered ones.
        for message_id, message in merged.items():
            parent_id = message.get('parentId')
            if not parent_id or parent_id not in merged:
                continue
            parent = merged[parent_id]
            children = parent.get('childrenIds')
            children = list(children) if isinstance(children, list) else []
            children = [child for child in children if child in merged]
            if message_id not in children:
                children.append(message_id)
            parent['childrenIds'] = children

        for message in merged.values():
            children = message.get('childrenIds')
            message['childrenIds'] = (
                [child for child in children if child in merged] if isinstance(children, list) else []
            )
        return merged

    async def snapshot_chat_dict(self, chat_row, db: AsyncSession | None = None) -> dict:
        """The chat dict to persist into a share snapshot.

        A marked chat's rows are authoritative, so the snapshot is built from
        them; an unmarked chat keeps its embedded blob unchanged.
        """
        blob = dict(chat_row.chat or {})
        rows = await ChatMessages.get_messages_map_by_chat_id(chat_row.id, db=db)
        marked = getattr(chat_row, 'messages_normalized_at', None) is not None

        if rows is None and not marked:
            return blob

        data = dict(blob)
        history = dict(data.get('history') or {})
        if marked:
            # Rows alone, even when empty (all messages deleted): the snapshot
            # must not carry the stale blob.
            history['messages'] = rows or {}
        else:
            # Partial chat: rows win per id, blob-only branch nodes are kept and
            # stay linked to their parent.
            history['messages'] = self.merge_partial_messages(rows or {}, history.get('messages') or {})
        current_id = getattr(chat_row, 'current_message_id', None) or history.get('currentId')
        if current_id:
            history['currentId'] = current_id
        if isinstance(data.get('messages'), list):
            data['messages'] = [rows[mid] for mid in sorted(rows or {})]
        data['history'] = history
        return data

    async def hydrate_normalized_history(self, chat: ChatModel) -> ChatModel:
        """Serve history from the rows, which are authoritative.

        A marked chat is served from its rows alone: the blob's
        ``history.messages`` may be stale or hold deleted messages. A chat that
        has rows but is not marked yet is merged — rows win per id, blob-only
        ids are kept — so a partial dual write still reads correctly.
        Chats with no rows at all keep their embedded history untouched.
        """
        version = chat_history_cache.version_of(chat)
        rows = chat_history_cache.get(chat.id, version)
        if rows is None:
            rows = await ChatMessages.get_messages_map_by_chat_id(chat.id)
            # Only a successful read is cached: ``None`` means "no rows", which
            # for an unmarked chat still falls back to the blob below.
            if rows is not None:
                chat_history_cache.put(chat.id, version, rows)

        if chat.messages_normalized_at is not None:
            # Marked: rows alone, even when there are none. A chat whose messages
            # were all deleted must read as an empty history with an empty
            # pointer, never as the old blob.
            rows = rows or {}
            data = dict(chat.chat or {})
            history = dict(data.get('history') or {})
            history['messages'] = rows
            # An empty row set means no current message: the pointer served must
            # be an empty one, not a dangling id left in chat.current_message_id.
            current_id = chat.current_message_id if rows else None
            if current_id is not None and current_id not in rows:
                current_id = None
            history['currentId'] = current_id
            chat.current_message_id = current_id
            if isinstance(data.get('messages'), list):
                data['messages'] = [rows[mid] for mid in sorted(rows)]
            data['history'] = history
            chat.chat = data
            return chat

        if rows is None:
            return chat

        if chat.messages_normalized_at is None:
            data = dict(chat.chat or {})
            history = dict(data.get('history') or {})
            # Rows win per id; blob-only ids (frontend writes, legacy branches)
            # are still served and stay linked to their parent.
            history['messages'] = self.merge_partial_messages(rows, history.get('messages') or {})
            data['history'] = history
            chat.chat = data
            return chat


    async def get_chat_by_id(
        self,
        id: str,
        db: AsyncSession | None = None,
    ) -> ChatModel | None:
        """Fetch a chat by PK, auto-sanitizing null bytes on read."""
        try:
            async with get_async_db_context(db) as session:
                chat_item = await session.get(Chat, id)
                if chat_item is None:
                    return None

                model = ChatModel.model_validate(chat_item)
                model.chat = self._clean_null_bytes(model.chat)
                # A marked chat is served from the rows even when they are empty;
                # only an unmarked chat with no rows falls through to the blob.
                if model.messages_normalized_at is not None:
                    return await self.hydrate_normalized_history(model)

                hydrated = await self.hydrate_normalized_history(model)
                if hydrated.chat.get('history', {}).get('messages'):
                    return hydrated
                self._repair_chat_current_id(model.chat)
                return model

        except Exception:
            return None

    async def get_chat_by_share_id(self, id: str, db: AsyncSession | None = None) -> ChatModel | None:
        """Look up a shared chat snapshot by its share token."""
        from open_webui.models.shared_chats import SharedChats

        try:
            shared = await SharedChats.get_by_id(id, db=db)
            if shared:
                # Return a ChatModel-compatible view of the snapshot
                return ChatModel(
                    id=shared.id,
                    user_id=shared.user_id,
                    title=shared.title,
                    chat=shared.chat,
                    created_at=shared.created_at,
                    updated_at=shared.updated_at,
                    share_id=shared.id,
                )
            return None
        except Exception:
            return None

    async def get_chat_by_id_and_user_id(
        self, id: str, user_id: str, db: AsyncSession | None = None
    ) -> ChatModel | None:
        try:
            async with get_async_db_context(db) as session:
                result = await session.execute(select(Chat).filter_by(id=id, user_id=user_id))
                chat = result.scalars().first()
                if not chat:
                    return None

                model = ChatModel.model_validate(chat)
                model.chat = self._clean_null_bytes(model.chat)
                # A marked chat is served from the rows even when they are empty;
                # only an unmarked chat with no rows falls through to the blob.
                if model.messages_normalized_at is not None:
                    return await self.hydrate_normalized_history(model)

                hydrated = await self.hydrate_normalized_history(model)
                if hydrated.chat.get('history', {}).get('messages'):
                    return hydrated
                self._repair_chat_current_id(model.chat)
                return model

        except Exception:
            return None

    async def get_accessible_chat_by_id(
        self,
        id: str,
        user,
        db: AsyncSession | None = None,
        *,
        permission: Literal['read', 'write'] = 'read',
        chat: Chat | ChatModel | None = None,
    ) -> ChatModel | None:
        if user.role not in {'user', 'admin'}:
            return None
        chat = chat if chat is not None else await self.get_chat_by_id(id, db=db)
        if not chat:
            return None
        if (
            chat.user_id == user.id
            or user.role == 'admin'
            and permission == 'read'
            and (ENABLE_ADMIN_CHAT_ACCESS or is_internal_chat(chat.meta))
        ):
            return ChatModel.model_validate(chat)
        from open_webui.models.shared_chats import SharedChats

        shared = await SharedChats.get_by_chat_id(id, db=db)
        if (
            shared
            and shared.chat.get('share_mode') == 'continue'
            and await AccessGrants.has_access(
                user_id=user.id,
                resource_type='shared_chat',
                resource_id=id,
                # Shared-chat continuation is granted as a single read grant;
                # share_mode='continue' is what makes that grant writable.
                # A plain share (share_mode=None) stays read-only.
                permission='read',
                db=db,
            )
        ):
            return ChatModel.model_validate(chat)
        if chat.folder_id:
            from open_webui.utils.access_control.folders import has_folder_access

            folder = await Folders.get_folder_by_id(chat.folder_id, db=db)
            if (
                folder
                and (permission == 'read' or (folder.data or {}).get('share_mode') == 'continue')
                and await has_folder_access(user.id, folder, 'read', db)
            ):
                return ChatModel.model_validate(chat)
        return None

    async def filter_task_ids_by_user_id(self, chat, user_id: str, task_ids: list[str]) -> list[str]:
        if not task_ids:
            return []
        actors = {
            (m.get('meta') or {}).get('task_id'): m.get('user_id') or chat.user_id
            for m in (chat.chat.get('history', {}).get('messages') or {}).values()
        }
        return [task_id for task_id in task_ids if actors.get(task_id, chat.user_id) == user_id]

    async def is_chat_owner(self, id: str, user_id: str, db: AsyncSession | None = None) -> bool:
        """
        Lightweight ownership check — uses EXISTS subquery instead of loading
        the full Chat row (which includes the potentially large JSON blob).
        """
        try:
            async with get_async_db_context(db) as session:
                result = await session.execute(select(exists().where(and_(Chat.id == id, Chat.user_id == user_id))))
                return result.scalar()
        except Exception:
            return False

    async def get_chat_folder_id(self, id: str, user_id: str, db: AsyncSession | None = None) -> str | None:
        """
        Fetch only the folder_id column for a chat, without loading the full
        JSON blob. Returns None if chat doesn't exist or doesn't belong to user.
        """
        try:
            async with get_async_db_context(db) as session:
                result = await session.execute(select(Chat.folder_id).filter_by(id=id, user_id=user_id))
                row = result.first()
                return row[0] if row else None
        except Exception:
            return None

    async def count_unread_by_folder_ids(
        self,
        user_id: str,
        folder_ids: list[str],
        db: AsyncSession | None = None,
    ) -> dict[str, int]:
        if not folder_ids:
            return {}

        unfinished_assistant = (
            select(ChatMessage.id)
            .where(ChatMessage.chat_id == Chat.id)
            .where(ChatMessage.role == 'assistant')
            .where(ChatMessage.done.is_(False))
            .exists()
        )

        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(Chat.folder_id, func.count(Chat.id))
                .where(
                    Chat.user_id == user_id,
                    Chat.folder_id.in_(folder_ids),
                    Chat.archived == False,
                    Chat.updated_at > func.coalesce(Chat.last_read_at, 0),
                    ~unfinished_assistant,
                )
                .group_by(Chat.folder_id)
            )
            return {folder_id: count for folder_id, count in result.all() if folder_id}

    async def get_chats(
        self,
        skip: int = 0,
        limit: int | None = 50,
        db: AsyncSession | None = None,
    ) -> list[ChatModel]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat).where(Chat.meta['internal'].as_boolean().is_not(True))
            if skip:
                stmt = stmt.offset(skip)
            if limit is not None:
                stmt = stmt.limit(limit)
            result = await session.execute(stmt.order_by(Chat.updated_at.desc()))
            return [ChatModel.model_validate(chat) for chat in result.scalars().all()]

    async def get_user_usage_chat_stats(self, user_id: str, db: AsyncSession | None = None) -> dict:
        async with get_async_db_context(db) as session:
            chat_filter = (Chat.user_id == user_id, Chat.meta['internal'].as_boolean().is_not(True))
            result = await session.execute(select(func.count(Chat.id).label('total_chats')).where(*chat_filter))
            total_chats = int(result.scalar() or 0)

            messages_stmt = (
                select(ChatMessage.chat_id, ChatMessage.created_at)
                .join(Chat, Chat.id == ChatMessage.chat_id)
                .where(*chat_filter, ChatMessage.created_at.isnot(None))
                .order_by(ChatMessage.chat_id, ChatMessage.created_at.asc())
            )
            messages_result = await session.execute(messages_stmt)
            last_message_at_by_chat: dict[str, int] = {}
            active_seconds_by_chat: dict[str, int] = {}

            for chat_id, created_at in messages_result.all():
                timestamp = int(created_at / 1000) if created_at > 10_000_000_000 else int(created_at)
                last_message_at = last_message_at_by_chat.get(chat_id)
                if last_message_at is not None:
                    delta = timestamp - last_message_at
                    if 0 < delta <= ACTIVE_CHAT_GAP_SECONDS:
                        active_seconds_by_chat[chat_id] = active_seconds_by_chat.get(chat_id, 0) + delta
                last_message_at_by_chat[chat_id] = timestamp

            return {
                'total_chats': total_chats,
                'longest_chat_seconds': max(active_seconds_by_chat.values(), default=0),
            }

    # list user conversations
    async def get_chats_by_user_id(
        self,
        user_id: str,
        filter: dict | None = None,
        skip: int | None = None,
        limit: int | None = None,
        db: AsyncSession | None = None,
    ) -> ChatListResponse:
        async with get_async_db_context(db) as session:
            stmt = select(Chat).filter_by(user_id=user_id)
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))

            if filter:
                if filter.get('updated_at'):
                    stmt = stmt.filter(Chat.updated_at > filter.get('updated_at'))

                order_by = filter.get('order_by')
                direction = filter.get('direction')

                if order_by and direction:
                    if hasattr(Chat, order_by):
                        if direction.lower() == 'asc':
                            stmt = stmt.order_by(getattr(Chat, order_by).asc(), Chat.id)
                        elif direction.lower() == 'desc':
                            stmt = stmt.order_by(getattr(Chat, order_by).desc(), Chat.id)
                else:
                    stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            else:
                stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            count_result = await session.execute(select(func.count()).select_from(stmt.subquery()))
            total = count_result.scalar()

            if skip is not None:
                stmt = stmt.offset(skip)
            if limit is not None:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.scalars().all()

            return ChatListResponse(
                **{
                    'items': [ChatModel.model_validate(chat) for chat in all_chats],
                    'total': total,
                }
            )

    # list pinned chats
    async def get_pinned_chats_by_user_id(
        self, user_id: str, db: AsyncSession | None = None
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.id, Chat.title, Chat.updated_at, Chat.created_at, Chat.last_read_at).filter_by(
                user_id=user_id, pinned=True, archived=False
            )
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))
            result = await session.execute(stmt.order_by(Chat.updated_at.desc()))
            all_chats = result.all()
            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                        'last_read_at': chat[4],
                    }
                )
                for chat in all_chats
            ]

    async def get_archived_chats_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> list[ChatModel]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat).filter_by(user_id=user_id, archived=True)
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))
            result = await session.execute(stmt.order_by(Chat.updated_at.desc()))
            return [ChatModel.model_validate(chat) for chat in result.scalars().all()]

    # search user conversations
    async def get_chats_by_user_id_and_search_text(  # noqa: C901
        self,
        user_id: str,
        search_text: str,
        include_archived: bool = False,
        skip: int = 0,
        limit: int = 60,
        db: AsyncSession | None = None,
    ) -> list[ChatModel]:
        """
        Filters chats based on a search query using Python, allowing pagination using skip and limit.
        """
        search_text = sanitize_text_for_db(search_text).lower().strip()

        if not search_text:
            return await self.get_chat_list_by_user_id(
                user_id, include_archived, filter={}, skip=skip, limit=limit, db=db
            )

        search_text_words = search_text.split()

        # search_text might contain 'tag:tag_name' format so we need to extract the tag_name
        tag_ids = [
            word.replace('tag:', '').replace(' ', '_').lower() for word in search_text_words if word.startswith('tag:')
        ]

        # Extract folder names
        folder_names = [word.replace('folder:', '') for word in search_text_words if word.startswith('folder:')]
        folders = await Folders.search_folders_by_names(user_id, folder_names)
        folder_ids = [folder.id for folder in folders]

        is_pinned = None
        if 'pinned:true' in search_text_words:
            is_pinned = True
        elif 'pinned:false' in search_text_words:
            is_pinned = False

        is_archived = None
        if 'archived:true' in search_text_words:
            is_archived = True
        elif 'archived:false' in search_text_words:
            is_archived = False

        is_shared = None
        if 'shared:true' in search_text_words:
            is_shared = True
        elif 'shared:false' in search_text_words:
            is_shared = False

        search_text_words = [word for word in search_text_words if not word.startswith(CHAT_SEARCH_FILTER_PREFIXES)]

        phrase_query = ' '.join(search_text_words).strip()
        # A single-word query is already fully covered by the phrase match
        search_terms = [term for term in chat_search_terms(phrase_query) if term != phrase_query]

        async with get_async_db_context(db) as session:
            stmt = select(Chat).filter(Chat.user_id == user_id)
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))

            if is_archived is not None:
                stmt = stmt.filter(Chat.archived == is_archived)
            elif not include_archived:
                stmt = stmt.filter(Chat.archived == False)

            if is_pinned is not None:
                stmt = stmt.filter(Chat.pinned == is_pinned)

            if is_shared is not None:
                if is_shared:
                    stmt = stmt.filter(Chat.share_id.isnot(None))
                else:
                    stmt = stmt.filter(Chat.share_id.is_(None))

            if folder_names:
                stmt = stmt.filter(Chat.folder_id.in_(folder_ids))

            # Check if the database dialect is either 'sqlite' or 'postgresql'
            bind = await session.connection()
            dialect_name = bind.dialect.name

            search_params = {}
            exact_match_clause = None
            if phrase_query:
                exact_match_clause = or_(
                    Chat.title.ilike(bindparam('phrase_title_key')),
                    text(chat_search_message_content_match_sql(dialect_name, 'phrase_content_key')),
                )
                search_params.update(
                    {
                        'phrase_title_key': f'%{phrase_query}%',
                        'phrase_content_key': phrase_query,
                    }
                )

                term_clauses = []
                for term_idx, term in enumerate(search_terms):
                    title_key = f'term_title_key_{term_idx}'
                    content_key = f'term_content_key_{term_idx}'
                    term_clauses.append(
                        or_(
                            Chat.title.ilike(bindparam(title_key)),
                            text(chat_search_message_content_match_sql(dialect_name, content_key)),
                        )
                    )
                    search_params[title_key] = f'%{term}%'
                    search_params[content_key] = term

                if term_clauses:
                    stmt = stmt.filter(or_(exact_match_clause, and_(*term_clauses)))
                else:
                    stmt = stmt.filter(exact_match_clause)

            if dialect_name == 'sqlite':
                # Check if there are any tags to filter
                if 'none' in tag_ids:
                    stmt = stmt.filter(
                        text("""
                            NOT EXISTS (
                                SELECT 1
                                FROM json_each(Chat.meta, '$.tags') AS tag
                            )
                            """)
                    )
                elif tag_ids:
                    stmt = stmt.filter(
                        and_(
                            *[
                                text(f"""
                                    EXISTS (
                                        SELECT 1
                                        FROM json_each(Chat.meta, '$.tags') AS tag
                                        WHERE tag.value = :tag_id_{tag_idx}
                                    )
                                    """).params(**{f'tag_id_{tag_idx}': tag_id})
                                for tag_idx, tag_id in enumerate(tag_ids)
                            ]
                        )
                    )

            elif dialect_name == 'postgresql':
                # Safety filter: JSON field must not contain \u0000
                stmt = stmt.filter(text("Chat.chat::text NOT LIKE '%\\\\u0000%'"))

                # Safety filter: title must not contain actual null bytes
                stmt = stmt.filter(text("Chat.title::text NOT LIKE '%\\x00%'"))

                if 'none' in tag_ids:
                    stmt = stmt.filter(
                        text("""
                            NOT EXISTS (
                                SELECT 1
                                FROM json_array_elements_text(Chat.meta->'tags') AS tag
                            )
                            """)
                    )
                elif tag_ids:
                    stmt = stmt.filter(
                        and_(
                            *[
                                text(f"""
                                    EXISTS (
                                        SELECT 1
                                        FROM json_array_elements_text(Chat.meta->'tags') AS tag
                                        WHERE tag = :tag_id_{tag_idx}
                                    )
                                    """).params(**{f'tag_id_{tag_idx}': tag_id})
                                for tag_idx, tag_id in enumerate(tag_ids)
                            ]
                        )
                    )
            else:
                raise NotImplementedError(f'Unsupported dialect: {dialect_name}')

            if exact_match_clause is not None:
                stmt = stmt.order_by(case((exact_match_clause, 0), else_=1), Chat.updated_at.desc(), Chat.id)
            else:
                stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            if search_params:
                stmt = stmt.params(**search_params)

            # Perform pagination at the SQL level
            stmt = stmt.offset(skip).limit(limit)
            result = await session.execute(stmt)
            all_chats = result.scalars().all()

            log.info('The number of chats: %s', len(all_chats))

            # Validate and return chats
            return [ChatModel.model_validate(chat) for chat in all_chats]

    async def get_chats_by_folder_id_and_user_id(
        self,
        folder_id: str,
        user_id: str,
        skip: int = 0,
        limit: int = 60,
        sort_by: str = 'updated_at',
        sort_dir: str = 'desc',
        db: AsyncSession | None = None,
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = (
                select(Chat.id, Chat.title, Chat.updated_at, Chat.created_at, Chat.last_read_at)
                .filter_by(folder_id=folder_id, user_id=user_id)
                .filter(or_(Chat.pinned == False, Chat.pinned == None))
                .filter_by(archived=False)
                .where(Chat.meta['internal'].as_boolean().is_not(True))
            )
            stmt = stmt.order_by(*chat_list_order(sort_by, sort_dir))

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()
            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                        'last_read_at': chat[4],
                    }
                )
                for chat in all_chats
            ]

    async def get_all_chats_by_folder_id(
        self,
        folder_id: str,
        skip: int = 0,
        limit: int = 60,
        sort_by: str = 'updated_at',
        sort_dir: str = 'desc',
        unread_for_user_id: str | None = None,
        db: AsyncSession | None = None,
    ) -> list[dict]:
        """Get chats in a folder across ALL users. Returns dicts with user_id."""
        async with get_async_db_context(db) as session:
            stmt = (
                select(Chat.id, Chat.title, Chat.user_id, Chat.updated_at, Chat.created_at, Chat.last_read_at)
                .filter_by(folder_id=folder_id)
                .filter(or_(Chat.pinned == False, Chat.pinned == None))
                .filter_by(archived=False)
                .where(Chat.meta['internal'].as_boolean().is_not(True))
            )
            stmt = stmt.order_by(*chat_list_order(sort_by, sort_dir, unread_for_user_id))

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()
            return [
                {
                    'id': chat[0],
                    'title': chat[1],
                    'user_id': chat[2],
                    'updated_at': chat[3],
                    'created_at': chat[4],
                    'last_read_at': chat[5],
                }
                for chat in all_chats
            ]

    @staticmethod
    async def _participant_ids_from_rows(chat_ids: list[str], dialect: str, session) -> list[tuple[str, str]]:
        """Distinct user-message authors of the given chats, from their rows."""
        if dialect == 'sqlite':
            query = text("""
                SELECT DISTINCT m.chat_id AS chat_id,
                       COALESCE(
                           NULLIF(trim(m.user_id), ''),
                           CASE WHEN json_type(m.ext, '$.user.id') = 'text'
                                THEN NULLIF(trim(json_extract(m.ext, '$.user.id')), '') END,
                           NULLIF(trim(c.user_id), '')
                       ) AS author_id
                FROM chat_message AS m JOIN chat AS c ON c.id = m.chat_id
                WHERE m.chat_id IN :chat_ids AND m.role = 'user'
                ORDER BY m.chat_id, author_id
            """)
        elif dialect == 'postgresql':
            query = text("""
                SELECT DISTINCT m.chat_id AS chat_id,
                       COALESCE(
                           NULLIF(trim(m.user_id), ''),
                           NULLIF(trim(m.ext#>>'{user,id}'), ''),
                           NULLIF(trim(c.user_id), '')
                       ) AS author_id
                FROM chat_message AS m JOIN chat AS c ON c.id = m.chat_id
                WHERE m.chat_id IN :chat_ids AND m.role = 'user'
                ORDER BY m.chat_id, author_id
            """)
        else:
            raise NotImplementedError(f'Unsupported dialect: {dialect}')

        query = query.bindparams(bindparam('chat_ids', expanding=True))
        rows = (await session.execute(query, {'chat_ids': chat_ids})).all()
        return [(chat_id, author_id) for chat_id, author_id in rows if author_id]

    async def get_participant_ids_by_chat_ids(
        self, chat_ids: list[str], db: AsyncSession | None = None
    ) -> dict[str, list[str]]:
        participants: dict[str, list[str]] = {chat_id: [] for chat_id in chat_ids}
        if not chat_ids:
            return participants

        async with get_async_db_context(db) as session:
            dialect = session.bind.dialect.name

            # A marked chat's rows are authoritative: its participants come from
            # the rows, so a participant added after the switch is seen and a
            # deleted message's author is not. An unmarked chat still reads the
            # embedded history, which is then the only complete source.
            marked_ids = set(
                (
                    await session.execute(
                        select(Chat.id).where(
                            Chat.id.in_(chat_ids), Chat.messages_normalized_at.isnot(None)
                        )
                    )
                )
                .scalars()
                .all()
            )
            chat_ids = [chat_id for chat_id in chat_ids if chat_id not in marked_ids]
            if marked_ids:
                for chat_id, author_id in await self._participant_ids_from_rows(
                    sorted(marked_ids), dialect, session
                ):
                    participants[chat_id].append(author_id)
            if not chat_ids:
                return participants

            # An empty history object is authoritative, including after message deletion.
            if dialect == 'sqlite':
                messages = """
                    SELECT c.id AS chat_id, c.user_id AS owner_id,
                           CASE WHEN m.type = 'object' THEN m.value ELSE '{}' END AS message
                    FROM chat AS c, json_each(
                        CASE
                            WHEN json_type(c.chat, '$.history.messages') = 'object'
                                THEN json_extract(c.chat, '$.history.messages')
                            WHEN json_type(c.chat, '$.messages') = 'array'
                                THEN json_extract(c.chat, '$.messages')
                            ELSE '[]'
                        END
                    ) AS m
                    WHERE c.id IN :chat_ids
                """
                role = "json_extract(message, '$.role')"

                def author(path):
                    return f"""CASE WHEN json_type(message, '{path}') = 'text'
                        AND trim(json_extract(message, '{path}')) <> ''
                        THEN json_extract(message, '{path}') END"""

                author_id = f"COALESCE({author('$.user_id')}, {author('$.user.id')}, NULLIF(trim(owner_id), ''))"
            elif dialect == 'postgresql':
                messages = """
                    SELECT c.id AS chat_id, c.user_id AS owner_id, m.message
                    FROM chat AS c CROSS JOIN LATERAL (
                        SELECT value AS message FROM json_each(
                            CASE WHEN json_typeof(c.chat#>'{history,messages}') = 'object'
                                THEN c.chat#>'{history,messages}' ELSE '{}'::json END
                        )
                        UNION ALL
                        SELECT value AS message FROM json_array_elements(
                            CASE WHEN json_typeof(c.chat#>'{history,messages}') IS DISTINCT FROM 'object'
                                AND json_typeof(c.chat->'messages') = 'array'
                                THEN c.chat->'messages' ELSE '[]'::json END
                        )
                    ) AS m
                    WHERE c.id IN :chat_ids
                """
                role = "message->>'role'"

                def author(path):
                    return f"""CASE WHEN json_typeof(message#>'{path}') = 'string'
                        AND trim(message#>>'{path}') <> '' THEN message#>>'{path}' END"""

                author_id = f"COALESCE({author('{user_id}')}, {author('{user,id}')}, NULLIF(trim(owner_id), ''))"
            else:
                raise NotImplementedError(f'Unsupported dialect: {dialect}')

            query = text(f"""
                WITH messages AS ({messages}), authors AS (
                    SELECT chat_id, {author_id} AS author_id
                    FROM messages WHERE {role} = 'user'
                )
                SELECT DISTINCT chat_id, author_id FROM authors
                WHERE author_id IS NOT NULL ORDER BY chat_id, author_id
            """).bindparams(bindparam('chat_ids', expanding=True))
            for chat_id, author_id in (await session.execute(query, {'chat_ids': chat_ids})).all():
                participants[chat_id].append(author_id)
        return participants

    async def count_all_chats_by_folder_id(
        self,
        folder_id: str,
        db: AsyncSession | None = None,
    ) -> int:
        async with get_async_db_context(db) as session:
            stmt = (
                select(func.count(Chat.id))
                .filter_by(folder_id=folder_id)
                .filter(or_(Chat.pinned == False, Chat.pinned == None))
                .filter_by(archived=False)
                .where(Chat.meta['internal'].as_boolean().is_not(True))
            )
            result = await session.execute(stmt)
            return result.scalar_one()

    async def get_chats_by_folder_ids_and_user_id(
        self, folder_ids: list[str], user_id: str, db: AsyncSession | None = None
    ) -> list[ChatModel]:
        async with get_async_db_context(db) as session:
            stmt = (
                select(Chat)
                .filter(Chat.folder_id.in_(folder_ids), Chat.user_id == user_id)
                .filter(or_(Chat.pinned == False, Chat.pinned == None))
                .filter_by(archived=False)
                .where(Chat.meta['internal'].as_boolean().is_not(True))
                .order_by(Chat.updated_at.desc())
            )

            result = await session.execute(stmt)
            all_chats = result.scalars().all()
            return [ChatModel.model_validate(chat) for chat in all_chats]

    async def update_chat_folder_id_by_id_and_user_id(
        self, id: str, user_id: str, folder_id: str, db: AsyncSession | None = None
    ) -> ChatModel | None:
        try:
            async with get_async_db_context(db) as session:
                chat = await session.get(Chat, id)
                chat.folder_id = folder_id
                chat.updated_at = int(time.time())
                chat.last_read_at = int(time.time())
                chat.pinned = False
                if folder_id is not None:
                    # Folder listings only show unarchived chats, so moving an archived
                    # chat into a folder would otherwise have no visible effect: the chat
                    # stays in the archived list and never appears in the folder.
                    chat.archived = False
                await session.commit()
                return ChatModel.model_validate(chat)
        except Exception:
            return None

    async def get_chat_tags_by_id_and_user_id(
        self, id: str, user_id: str, db: AsyncSession | None = None
    ) -> list[TagModel]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.meta).where(Chat.id == id)
            result = await session.execute(stmt)
            meta = result.scalar_one_or_none()
            tag_ids = (meta or {}).get('tags', [])
            return await Tags.get_tags_by_ids_and_user_id(tag_ids, user_id, db=session)

    async def get_chat_list_by_user_id_and_tag_name(
        self,
        user_id: str,
        tag_name: str,
        skip: int = 0,
        limit: int = 50,
        db: AsyncSession | None = None,
    ) -> list[ChatTitleIdResponse]:
        async with get_async_db_context(db) as session:
            stmt = select(Chat.id, Chat.title, Chat.updated_at, Chat.created_at, Chat.last_read_at).filter_by(
                user_id=user_id
            )
            stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))
            tag_id = tag_name.replace(' ', '_').lower()

            bind = await session.connection()
            dialect_name = bind.dialect.name
            log.info('DB dialect name: %s', dialect_name)
            if dialect_name == 'sqlite':
                stmt = stmt.filter(
                    text(f"EXISTS (SELECT 1 FROM json_each(Chat.meta, '$.tags') WHERE json_each.value = :tag_id)")
                ).params(tag_id=tag_id)
            elif dialect_name == 'postgresql':
                stmt = stmt.filter(
                    text("EXISTS (SELECT 1 FROM json_array_elements_text(Chat.meta->'tags') elem WHERE elem = :tag_id)")
                ).params(tag_id=tag_id)
            else:
                raise NotImplementedError(f'Unsupported dialect: {dialect_name}')

            stmt = stmt.order_by(Chat.updated_at.desc(), Chat.id)

            if skip:
                stmt = stmt.offset(skip)
            if limit:
                stmt = stmt.limit(limit)

            result = await session.execute(stmt)
            all_chats = result.all()
            return [
                ChatTitleIdResponse.model_validate(
                    {
                        'id': chat[0],
                        'title': chat[1],
                        'updated_at': chat[2],
                        'created_at': chat[3],
                        'last_read_at': chat[4],
                    }
                )
                for chat in all_chats
            ]

    async def add_chat_tag_by_id_and_user_id_and_tag_name(
        self, id: str, user_id: str, tag_name: str, db: AsyncSession | None = None
    ) -> None:
        """Add one tag to a chat's meta. Meta-column-only, never the blob."""
        tag_id = tag_name.replace(' ', '_').lower()
        await Tags.ensure_tags_exist([tag_name], user_id, db=db)
        try:
            async with get_async_db_context(db) as session:
                row = (await session.execute(select(Chat.meta).filter_by(id=id))).one_or_none()
                if row is None:
                    return None

                meta = row[0] or {}
                if tag_id not in meta.get('tags', []):
                    await session.execute(
                        update(Chat)
                        .filter_by(id=id)
                        .values(meta={**meta, 'tags': list(set(meta.get('tags', []) + [tag_id]))})
                    )
                    await session.commit()
        except Exception:
            return None

    async def count_chats_by_tag_name_and_user_id(
        self, tag_name: str, user_id: str, db: AsyncSession | None = None
    ) -> int:
        tag_id = tag_name.replace(' ', '_').lower()
        counts = await self.count_chats_by_tag_ids_and_user_id([tag_id], user_id, db=db)
        return counts.get(tag_id, 0)

    async def count_chats_by_tag_ids_and_user_id(
        self, tag_ids: list[str], user_id: str, db: AsyncSession | None = None
    ) -> dict[str, int]:
        """Per-tag chat counts in one round trip (one scalar subquery per tag)."""
        if not tag_ids:
            return {}
        async with get_async_db_context(db) as session:
            bind = await session.connection()
            dialect_name = bind.dialect.name

            columns = []
            for index, tag_id in enumerate(tag_ids):
                tag_id = tag_id.replace(' ', '_').lower()
                stmt = select(func.count(Chat.id)).filter_by(user_id=user_id)
                stmt = stmt.where(Chat.meta['internal'].as_boolean().is_not(True))
                param = f'tag_id_{index}'
                if dialect_name == 'sqlite':
                    stmt = stmt.filter(
                        text(f"EXISTS (SELECT 1 FROM json_each(Chat.meta, '$.tags') WHERE json_each.value = :{param})")
                    ).params(**{param: tag_id})
                elif dialect_name == 'postgresql':
                    stmt = stmt.filter(
                        text(
                            f"EXISTS (SELECT 1 FROM json_array_elements_text(Chat.meta->'tags') elem WHERE elem = :{param})"
                        )
                    ).params(**{param: tag_id})
                else:
                    raise NotImplementedError(f'Unsupported dialect: {dialect_name}')
                columns.append(stmt.scalar_subquery().label(f'count_{index}'))

            row = (await session.execute(select(*columns))).one()
            return dict(zip(tag_ids, row))

    async def delete_orphan_tags_for_user(
        self,
        tag_ids: list[str],
        user_id: str,
        threshold: int = 0,
        db: AsyncSession | None = None,
    ) -> None:
        """Delete tag rows from *tag_ids* that appear in at most *threshold*
        chats for *user_id*.  One query to find orphans, one to
        delete them.

        Use threshold=0 after a tag is already removed from a chat's meta.
        Use threshold=1 when the chat itself is about to be deleted (the
        referencing chat still exists at query time).
        """
        if not tag_ids:
            return
        async with get_async_db_context(db) as session:
            counts = await self.count_chats_by_tag_ids_and_user_id(tag_ids, user_id, db=session)
            orphans = [tag_id for tag_id in tag_ids if counts.get(tag_id, 0) <= threshold]
            await Tags.delete_tags_by_ids_and_user_id(orphans, user_id, db=session)

    async def count_chats_by_folder_id_and_user_id(
        self, folder_id: str, user_id: str, db: AsyncSession | None = None
    ) -> int:
        async with get_async_db_context(db) as session:
            stmt = select(func.count(Chat.id)).filter_by(user_id=user_id, folder_id=folder_id)
            result = await session.execute(stmt.where(Chat.meta['internal'].as_boolean().is_not(True)))
            count = result.scalar()

            log.info("Count of chats for folder '%s': %s", folder_id, count)
            return count

    async def count_chats_by_folder_ids_and_user_id(
        self, folder_ids: list[str], user_id: str, db: AsyncSession | None = None
    ) -> int:
        if not folder_ids:
            return 0

        async with get_async_db_context(db) as session:
            stmt = select(func.count(Chat.id)).filter(Chat.user_id == user_id, Chat.folder_id.in_(folder_ids))
            result = await session.execute(stmt.where(Chat.meta['internal'].as_boolean().is_not(True)))
            count = result.scalar()

            log.info("Count of chats for folders '%s': %s", folder_ids, count)
            return count

    async def delete_tag_by_id_and_user_id_and_tag_name(
        self, id: str, user_id: str, tag_name: str, db: AsyncSession | None = None
    ) -> bool:
        try:
            async with get_async_db_context(db) as session:
                chat = await session.get(Chat, id)
                tags = chat.meta.get('tags', [])
                tag_id = tag_name.replace(' ', '_').lower()

                tags = [tag for tag in tags if tag != tag_id]
                chat.meta = {
                    **chat.meta,
                    'tags': list(set(tags)),
                }
                await session.commit()
                return True
        except Exception:
            return False

    async def delete_chat_by_id(self, id: str, db: AsyncSession | None = None) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await session.execute(update(AutomationRun).filter_by(chat_id=id).values(chat_id=None))
                await session.execute(delete(ChatMessage).filter_by(chat_id=id))
                await session.execute(delete(Chat).filter_by(id=id))
                await session.commit()

                return True and await self.delete_shared_chat_by_chat_id(id, db=session)
        except Exception:
            return False

    async def delete_chat_by_id_and_user_id(self, id: str, user_id: str, db: AsyncSession | None = None) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await session.execute(update(AutomationRun).filter_by(chat_id=id).values(chat_id=None))
                await session.execute(delete(ChatMessage).filter_by(chat_id=id))
                await session.execute(delete(Chat).filter_by(id=id, user_id=user_id))
                await session.commit()

                return True and await self.delete_shared_chat_by_chat_id(id, db=session)
        except Exception:
            return False

    async def delete_chats_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await self.delete_shared_chats_by_user_id(user_id, db=session)

                chat_id_subquery = select(Chat.id).filter_by(user_id=user_id).scalar_subquery()
                await session.execute(
                    update(AutomationRun)
                    .filter(AutomationRun.chat_id.in_(select(Chat.id).filter_by(user_id=user_id)))
                    .values(chat_id=None)
                )
                await session.execute(
                    delete(ChatMessage).filter(ChatMessage.chat_id.in_(select(Chat.id).filter_by(user_id=user_id)))
                )
                await session.execute(delete(Chat).filter_by(user_id=user_id))
                await session.commit()

                return True
        except Exception:
            return False

    async def delete_chats_by_user_id_and_folder_id(
        self, user_id: str, folder_id: str, db: AsyncSession | None = None
    ) -> bool:
        from open_webui.models.shared_chats import SharedChat as SharedChatTable

        try:
            async with get_async_db_context(db) as session:
                chat_ids_stmt = select(Chat.id).filter_by(user_id=user_id, folder_id=folder_id)
                await session.execute(
                    update(AutomationRun).filter(AutomationRun.chat_id.in_(chat_ids_stmt)).values(chat_id=None)
                )
                await session.execute(delete(ChatMessage).filter(ChatMessage.chat_id.in_(chat_ids_stmt)))
                await session.execute(delete(SharedChatTable).filter(SharedChatTable.chat_id.in_(chat_ids_stmt)))
                await session.execute(delete(Chat).filter_by(user_id=user_id, folder_id=folder_id))
                await session.commit()

                return True
        except Exception:
            return False

    async def move_chats_by_folder_id(
        self,
        folder_id: str,
        new_folder_id: str | None,
        db: AsyncSession | None = None,
    ) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await session.execute(update(Chat).filter_by(folder_id=folder_id).values(folder_id=new_folder_id))
                await session.commit()

                return True
        except Exception:
            return False

    async def delete_shared_chats_by_user_id(self, user_id: str, db: AsyncSession | None = None) -> bool:
        """Delete all shared chat snapshots created by a user."""
        from open_webui.models.shared_chats import SharedChat as SharedChatTable
        from open_webui.models.shared_chats import SharedChats

        try:
            async with get_async_db_context(db) as session:
                # Delete shared_chat rows for this user's chats
                await session.execute(delete(SharedChatTable).filter_by(user_id=user_id))

                # Clear share_id on all of this user's chats
                await session.execute(update(Chat).filter_by(user_id=user_id).values(share_id=None))
                await session.commit()

                return True
        except Exception:
            return False

    async def _chat_file_rows(
        self,
        session: AsyncSession,
        chat_id: str,
        entries: list[tuple[str | None, str]],
        user_id: str,
    ) -> list[ChatFileModel]:
        """Resolve chat_file rows for a chat write, without committing.

        Skips empty/duplicate ids, ids already linked to the chat, and files the
        caller cannot read (blocks forging a chat_file row to another user's file).
        """
        if not entries:
            return []

        # Only link files the caller can read.
        from open_webui.models.files import Files
        from open_webui.models.users import Users
        from open_webui.utils.access_control.files import can_access_file_row

        result = await session.execute(select(ChatFile.file_id).filter_by(chat_id=chat_id))
        chat_file_ids = set(result.scalars().all())

        user = await Users.get_user_by_id(user_id, db=session)
        now = int(time.time())
        selected: set[str] = set()
        chat_files: list[ChatFileModel] = []
        for message_id, file_id in entries:
            if not file_id or file_id in chat_file_ids or file_id in selected:
                continue
            file = await Files.get_file_by_id(file_id, db=session)
            if not file:
                continue
            if user and await can_access_file_row(file, user, 'read', db=session):
                selected.add(file_id)
                chat_files.append(
                    ChatFileModel(
                        id=str(uuid.uuid4()),
                        user_id=user_id,
                        chat_id=chat_id,
                        message_id=message_id,
                        file_id=file_id,
                        created_at=now,
                        updated_at=now,
                    )
                )
        return chat_files

    async def _insert_chat_files(
        self,
        session: AsyncSession,
        chat_id: str,
        entries: list[tuple[str | None, str]],
        user_id: str,
    ) -> list[ChatFileModel]:
        """Link attachments in the caller's unit of work; flush, never commit."""
        chat_files = await self._chat_file_rows(session, chat_id, entries, user_id)
        if not chat_files:
            return []
        session.add_all([ChatFile(**chat_file.model_dump()) for chat_file in chat_files])
        await session.flush()
        return chat_files

    async def insert_chat_files(
        self,
        chat_id: str,
        message_id: str,
        file_ids: list[str],
        user_id: str,
        db: AsyncSession | None = None,
    ) -> list[ChatFileModel] | None:
        if not file_ids:
            return None

        entries = [(message_id, file_id) for file_id in file_ids]
        if db is not None:
            # The caller owns this transaction: join it, never commit on our own
            # and never hide a write failure from them.
            chat_files = await self._insert_chat_files(db, chat_id, entries, user_id)
            chat_history_cache.invalidate(chat_id)
            return chat_files or None

        # Standalone callers (image generation, tools) link on a best-effort basis:
        # the attachment is a side record and must not fail their main write.
        try:
            async with get_async_db() as session:
                chat_files = await self._insert_chat_files(session, chat_id, entries, user_id)
                await session.commit()
                chat_history_cache.invalidate(chat_id)
                return chat_files or None
        except Exception as e:
            log.warning('Failed to link chat files for chat %s: %s', chat_id, e)
            return None

    async def get_chat_files_by_chat_id_and_message_id(
        self, chat_id: str, message_id: str, db: AsyncSession | None = None
    ) -> list[ChatFileModel]:
        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(ChatFile).filter_by(chat_id=chat_id, message_id=message_id).order_by(ChatFile.created_at.asc())
            )
            all_chat_files = result.scalars().all()
            return [ChatFileModel.model_validate(chat_file) for chat_file in all_chat_files]

    async def delete_chat_file(self, chat_id: str, file_id: str, db: AsyncSession | None = None) -> bool:
        try:
            async with get_async_db_context(db) as session:
                await session.execute(delete(ChatFile).filter_by(chat_id=chat_id, file_id=file_id))
                await session.commit()
                return True
        except Exception:
            return False

    async def get_shared_chat_ids_by_file_id(self, file_id: str, db: AsyncSession | None = None) -> list[str]:
        """Return file-associated chats with a share link or folder audience."""
        async with get_async_db_context(db) as session:
            result = await session.execute(
                select(Chat.id)
                .join(ChatFile, Chat.id == ChatFile.chat_id)
                .filter(ChatFile.file_id == file_id, or_(Chat.share_id.isnot(None), Chat.folder_id.isnot(None)))
            )
            return [row[0] for row in result.all()]

    async def update_chat_tasks_by_id(self, id: str, tasks: list[dict]) -> ChatModel | None:
        """Update the tasks list on a chat."""
        try:
            async with get_async_db_context() as session:
                chat = await session.get(Chat, id)
                if chat is None:
                    return None
                chat.tasks = tasks
                await session.commit()
                return ChatModel.model_validate(chat)
        except Exception:
            return None

    async def get_chat_tasks_by_id(self, id: str) -> list[dict]:
        """Read the tasks list from a chat (lightweight column query)."""
        async with get_async_db_context() as session:
            result = await session.execute(select(Chat.tasks).filter_by(id=id))
            row = result.first()
            if row is None or row[0] is None:
                return []
            return row[0]


Chats = ChatTable()  # singleton chats repository
