"""Permission-scoped workspace search. Shared snapshots never read the live chat."""

import logging
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query
from open_webui.config import BYPASS_ADMIN_ACCESS_CONTROL, RAG_FILE_CONTENT_SEARCH_MAX_CHARS
from open_webui.internal.db import get_async_session, strip_nul_from_json
from open_webui.models.access_grants import AccessGrant, AccessGrants
from open_webui.models.channels import ChannelMember, Channels
from open_webui.models.chat_messages import ChatMessage
from open_webui.models.chats import Chat, chat_message_list, chat_search_content_query
from open_webui.models.config import Config
from open_webui.models.files import File
from open_webui.models.folders import Folder, Folders
from open_webui.models.groups import Groups
from open_webui.models.knowledge import Knowledge, KnowledgeFile
from open_webui.models.messages import Message
from open_webui.models.notes import Note, PinnedNote, matching_page
from open_webui.models.recordings import Recording
from open_webui.models.shared_chats import SharedChat
from open_webui.models.tags import resource_tag_filter
from open_webui.models.users import User
from open_webui.utils.access_control import has_permission
from open_webui.utils.auth import get_verified_user
from open_webui.utils.knowledge_import_lifecycle import META_KEY as IMPORT_META_KEY
from open_webui.utils.knowledge_import_lifecycle import managed_file_visible_in_knowledge
from open_webui.utils.resource_visibility import visible
from pydantic import BaseModel, Field
from sqlalchemy import BigInteger, and_, case, cast, func, literal, or_, select, text, union_all
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)
router = APIRouter()
PAGE_SIZE = 24


class SearchResult(BaseModel):
    id: str
    kind: Literal['chat', 'message', 'note', 'recording', 'knowledge', 'knowledge_file']
    title: str
    context: str
    snippet: str
    preview: str
    url: str
    updated_at: int
    shared: bool = False
    pinned: bool = False
    knowledge_id: str | None = None
    file_id: str | None = None
    recording_id: str | None = None
    rank: int = Field(exclude=True, default=3)


class SearchScope(BaseModel):
    id: str
    name: str
    kind: Literal['folder', 'channel']


class SearchResponse(BaseModel):
    items: list[SearchResult]
    has_more: bool
    scopes: list[SearchScope]
    kinds: list[str]


def terms_for(query: str) -> list[str]:
    return list(dict.fromkeys(query.lower().split()))[:12]


def pattern(value: str) -> str:
    return '%' + value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


def excerpt(content: str, query: str, length: int = 200) -> str:
    content = content or ''
    positions = [content.lower().find(term) for term in terms_for(query)]
    position = min((p for p in positions if p >= 0), default=0)
    start = max(0, position - length // 4)
    return (
        ('…' if start else '')
        + content[start : start + length].strip()
        + ('…' if start + length < len(content) else '')
    )


def chat_passage(data: dict, query: str) -> tuple[str, str | None]:
    messages = [m for m in chat_message_list(data) if isinstance(m, dict) and isinstance(m.get('content'), str)]
    terms = terms_for(query)
    match = next((m for m in messages if terms and all(t in m['content'].lower() for t in terms)), None)
    if match is None:
        match = next((m for m in messages if any(t in m['content'].lower() for t in terms)), None)
    fallback = messages[-1] if messages else {}
    return (match or fallback).get('content', ''), match.get('id') if match else None


def title_rank(title, query: str):
    if not query:
        return literal(3)
    return case((func.lower(title) == query.lower(), 0), (title.ilike(pattern(query), escape='\\'), 1), else_=3)


def message_match_sql(table: str, dialect: str, key: str):
    # Identifiers are internal constants; all user input remains bound parameters.
    if dialect == 'sqlite':
        sources = [f"json_each({table}.chat, '$.history.messages')", f"json_each({table}.chat, '$.messages')"]
        legacy_content = (
            "CASE WHEN m.type = 'object' AND json_type(m.value, '$.content') = 'text' THEN m.value ->> 'content' END"
        )
        row_content = "CASE WHEN json_type(m.content) = 'text' THEN json_extract(m.content, '$') END"
    else:
        sources = [
            f"json_each(CASE WHEN json_typeof({table}.chat->'history'->'messages') = 'object' "
            f"THEN {table}.chat->'history'->'messages' ELSE '{{}}'::json END)",
            f"json_array_elements(CASE WHEN json_typeof({table}.chat->'messages') = 'array' "
            f"THEN {table}.chat->'messages' ELSE '[]'::json END)",
        ]
        legacy_content = "CASE WHEN json_typeof(m.value->'content') = 'string' THEN m.value->>'content' END"
        row_content = "CASE WHEN json_typeof(m.content) = 'string' THEN m.content #>> '{}' END"

    legacy_match = ' OR '.join(
        f"EXISTS (SELECT 1 FROM {source} AS m WHERE lower({legacy_content}) LIKE :{key} ESCAPE '\\')"
        for source in sources
    )
    if table == 'chat':
        return text(
            'EXISTS (SELECT 1 FROM chat_message AS m WHERE m.chat_id = chat.id '
            f"AND lower({row_content}) LIKE :{key} ESCAPE '\\')"
        )
    return text(f'({legacy_match})')


def recording_match_sql(dialect: str, key: str):
    """Match the raw ASR transcript snapshot stored in recording.data.chunks."""
    if dialect == 'sqlite':
        source = "json_each(recording.data, '$.chunks') AS m"
        chunk_text = "CASE WHEN m.type = 'object' AND json_type(m.value, '$.text') = 'text' THEN m.value ->> 'text' END"
    else:
        source = (
            "json_array_elements(CASE WHEN json_typeof(recording.data->'chunks') = 'array' "
            "THEN recording.data->'chunks' ELSE '[]'::json END) AS m"
        )
        chunk_text = "CASE WHEN json_typeof(m.value->'text') = 'string' THEN m.value->>'text' END"
    return text(f"EXISTS (SELECT 1 FROM {source} WHERE lower({chunk_text}) LIKE :{key} ESCAPE '\\')")


def recording_transcript(recording) -> str:
    data = recording.data if isinstance(recording.data, dict) else {}
    chunks = data.get('chunks') if isinstance(data.get('chunks'), list) else []
    return '\n\n'.join(
        chunk['text'] for chunk in chunks if isinstance(chunk, dict) and isinstance(chunk.get('text'), str)
    )


async def search_workspace(  # noqa: C901 — keep permission scoping and source dispatch together
    db: AsyncSession,
    user,
    query: str = '',
    kind: str = 'all',
    sharing: str = 'all',
    scope: str = '',
    page: int = 1,
    enabled: tuple[str, ...] = ('chat', 'message', 'note', 'knowledge', 'knowledge_file'),
) -> SearchResponse:
    groups = [g.id for g in await Groups.get_groups_by_member_id(user.id, db=db, include_inherited=True)]
    principal = or_(
        and_(AccessGrant.principal_type == 'user', AccessGrant.principal_id == user.id),
        and_(AccessGrant.principal_type == 'group', AccessGrant.principal_id.in_(groups)),
    )

    def granted(resource, resource_id, public=False):
        principals = (
            or_(principal, and_(AccessGrant.principal_type == 'user', AccessGrant.principal_id == '*'))
            if public
            else principal
        )
        return (
            select(AccessGrant.id)
            .where(
                AccessGrant.resource_type == resource,
                AccessGrant.resource_id == resource_id,
                AccessGrant.permission == 'read',
                principals,
            )
            .exists()
        )

    # UNION (not UNION ALL) terminates even if malformed folder data contains a cycle.
    folders = (
        select(Folder.id)
        .where(or_(Folder.user_id == user.id, granted('folder', Folder.id, True)))
        .cte('search_folders', recursive=True)
    )
    folders = folders.union(select(Folder.id).join(folders, Folder.parent_id == folders.c.id))
    folder_rows = (
        await db.execute(
            select(Folder.id, Folder.name, Folder.parent_id, Folder.user_id).where(Folder.id.in_(select(folders.c.id)))
        )
    ).all()
    folder_map = {f.id: f for f in folder_rows}
    channels = await Channels.get_channels_by_user_id(user.id, db=db) if 'message' in enabled else []
    channel_map = {c.id: c for c in channels}
    channel_names = {c.id: c.name for c in channels}
    direct_message_ids = [c.id for c in channels if c.type == 'dm' and not c.name]
    if direct_message_ids:
        members = (
            await db.execute(
                select(ChannelMember.channel_id, User.name)
                .join(User, User.id == ChannelMember.user_id)
                .where(ChannelMember.channel_id.in_(direct_message_ids), User.id != user.id)
                .order_by(User.name, User.id)
            )
        ).all()
        participants = {channel_id: [] for channel_id in direct_message_ids}
        for channel_id, name in members:
            participants[channel_id].append(name)
        for channel_id, names in participants.items():
            channel_names[channel_id] = ', '.join(names) or user.name
    scopes = [SearchScope(id='folder:' + f.id, name=f.name, kind='folder') for f in folder_rows]
    scopes += [SearchScope(id='channel:' + c.id, name=channel_names[c.id], kind='channel') for c in channels]
    scopes.sort(key=lambda s: (s.kind, s.name.lower(), s.id))
    shared_folder_ids = set(
        (
            await db.execute(
                select(Folder.id).where(
                    Folder.id.in_(folder_map),
                    select(AccessGrant.id)
                    .where(
                        AccessGrant.resource_type == 'folder',
                        AccessGrant.resource_id == Folder.id,
                        AccessGrant.permission == 'read',
                    )
                    .exists(),
                )
            )
        ).scalars()
    )
    while True:
        children = {f.id for f in folder_rows if f.parent_id in shared_folder_ids}
        if children.issubset(shared_folder_ids):
            break
        shared_folder_ids |= children
    scoped_folders = set(folder_map)
    if scope.startswith('folder:'):
        root = scope.removeprefix('folder:')
        scoped_folders = {root} if root in folder_map else set()
        while True:
            children = {f.id for f in folder_rows if f.parent_id in scoped_folders}
            if children.issubset(scoped_folders):
                break
            scoped_folders |= children
    if scope and scope not in {s.id for s in scopes}:
        return SearchResponse(items=[], has_more=False, scopes=scopes, kinds=list(enabled))

    words = query.lower().split()
    tag_ids = [word.removeprefix('tag:') for word in words if word.startswith('tag:') and word != 'tag:']
    folder_names = [word.removeprefix('folder:') for word in words if word.startswith('folder:') and word != 'folder:']
    flags = {
        name: value == 'true'
        for name, _, value in (word.partition(':') for word in words)
        if name in ('pinned', 'archived', 'shared') and value in ('true', 'false')
    }
    chat_filtered = bool(tag_ids or folder_names or flags)
    query = chat_search_content_query(query)
    terms = terms_for(query)
    results = []
    dialect = db.bind.dialect.name

    def sharing_filter(owner):
        if sharing == 'mine':
            return owner == user.id
        if sharing == 'shared':
            return owner != user.id
        return True

    can_read_knowledge = or_(
        Knowledge.user_id == user.id,
        AccessGrants.has_grant_expression(user.id, 'knowledge', Knowledge.id, 'read', groups),
    )
    if user.role == 'admin' and BYPASS_ADMIN_ACCESS_CONTROL:
        can_read_knowledge = literal(True)

    def apply_match(stmt, model, body=None, title=None):
        title = model.title if title is None else title
        params = {}
        for index, term in enumerate(terms):
            key = f'search_{index}'
            params[key] = pattern(term)
            content_match = (
                body.ilike(pattern(term), escape='\\')
                if body is not None
                else message_match_sql(model.__tablename__, dialect, key)
            )
            stmt = stmt.where(or_(title.ilike(pattern(term), escape='\\'), content_match))
        return stmt.params(**params)

    def append_result(
        id,
        result_kind,
        title,
        context,
        content,
        url,
        updated,
        shared,
        pinned=False,
        rank=3,
        knowledge_id=None,
        file_id=None,
        recording_id=None,
    ):
        results.append(
            SearchResult(
                id=id,
                kind=result_kind,
                title=title or 'Untitled',
                context=context,
                snippet=excerpt(content, query),
                preview=excerpt(content, query, 2400),
                url=url,
                updated_at=updated,
                shared=shared,
                pinned=bool(pinned),
                knowledge_id=knowledge_id,
                file_id=file_id,
                recording_id=recording_id,
                rank=rank,
            )
        )

    recording_active = (
        'recording' in enabled
        and kind in ('all', 'recording')
        and sharing != 'shared'
        and not scope
        and not chat_filtered
    )
    sources = {}
    if 'chat' in enabled and kind in ('all', 'chat') and not scope.startswith('channel:'):
        shared_chats = []
        if not scope and sharing != 'mine' and not chat_filtered:
            shared_chats = (
                await db.execute(
                    select(
                        SharedChat.id, SharedChat.chat_id, SharedChat.chat['share_mode'].as_string().label('share_mode')
                    ).where(granted('shared_chat', SharedChat.chat_id))
                )
            ).all()
        continue_shared = [shared_chat.chat_id for shared_chat in shared_chats if shared_chat.share_mode == 'continue']
        live_access = or_(Chat.user_id == user.id, Chat.folder_id.in_(folder_map), Chat.id.in_(continue_shared))
        live_ids = select(Chat.id).where(live_access)
        rank = (
            title_rank(Chat.title, query)
            if query
            else case((and_(Chat.pinned.is_(True), Chat.user_id == user.id), 0), else_=3)
        )
        stmt = select(Chat).where(
            live_access,
            Chat.archived.is_(flags.get('archived', False)),
            func.coalesce(Chat.meta['internal'].as_boolean(), False).is_(False),
            sharing_filter(Chat.user_id),
        )
        if scope:
            stmt = stmt.where(Chat.folder_id.in_(scoped_folders))
        if chat_filtered:
            stmt = stmt.where(Chat.user_id == user.id)
        if 'pinned' in flags:
            stmt = stmt.where(Chat.pinned.is_(flags['pinned']))
        if 'shared' in flags:
            stmt = stmt.where(Chat.share_id.isnot(None) if flags['shared'] else Chat.share_id.is_(None))
        if folder_names:
            matched_folders = await Folders.search_folders_by_names(user.id, folder_names, db=db)
            stmt = stmt.where(Chat.folder_id.in_([folder.id for folder in matched_folders]))
        for tag_id in tag_ids:
            stmt = stmt.where(resource_tag_filter('chat', Chat.id, [tag_id]))
        sources['chat'] = (Chat, apply_match(stmt, Chat), rank, Chat.updated_at)
        if not scope and sharing != 'mine' and not chat_filtered:
            stmt = select(SharedChat).where(
                SharedChat.id.in_([shared_chat.id for shared_chat in shared_chats]), ~SharedChat.chat_id.in_(live_ids)
            )
            if sharing == 'shared':
                stmt = stmt.where(SharedChat.user_id != user.id)
            sources['shared'] = (
                SharedChat,
                apply_match(stmt, SharedChat),
                title_rank(SharedChat.title, query),
                SharedChat.updated_at,
            )

    if 'note' in enabled and kind in ('all', 'note') and not scope.startswith('channel:') and not chat_filtered:
        pinned = select(PinnedNote.id).where(PinnedNote.note_id == Note.id, PinnedNote.user_id == user.id).exists()
        note_shared = (
            select(AccessGrant.id)
            .where(
                AccessGrant.resource_type == 'note',
                AccessGrant.resource_id == Note.id,
                AccessGrant.permission == 'read',
            )
            .exists()
        )
        stmt = select(Note, pinned, note_shared).where(
            visible('note', Note.id),
            or_(
                Note.user_id == user.id,
                AccessGrants.has_grant_expression(user.id, 'note', Note.id, 'read', groups),
                Note.folder_id.in_(select(folders.c.id)),
            ),
            sharing_filter(Note.user_id),
        )
        if scope:
            stmt = stmt.where(Note.folder_id.in_(scoped_folders))
        stmt = apply_match(
            stmt, Note, func.coalesce(Note.data['search_text'].as_string(), Note.data['content']['md'].as_string())
        )
        if recording_active:
            # The raw recording snapshot supersedes its linked transcript note for
            # owner-facing global results, keeping one match per recording while
            # edited-only or shared notes remain searchable as notes.
            rec_match = (
                select(Recording.id)
                .where(
                    Recording.note_id == Note.id,
                    Recording.user_id == user.id,
                    Recording.state == 'completed',
                    visible('recording', Recording.id),
                )
                .correlate(Note)
            )
            rec_params = {}
            for index, term in enumerate(terms):
                key = f'note_recording_{index}'
                rec_params[key] = pattern(term)
                rec_match = rec_match.where(
                    or_(Recording.title.ilike(pattern(term), escape='\\'), recording_match_sql(dialect, key))
                )
            stmt = stmt.where(~and_(Note.user_id == user.id, rec_match.exists()))
            if rec_params:
                stmt = stmt.params(**rec_params)
        rank = title_rank(Note.title, query) if query else case((pinned, 0), else_=3)
        sources['note'] = (Note, stmt, rank, cast(Note.updated_at.op('/')(literal(1_000_000_000)), BigInteger))

    if recording_active:
        stmt = select(Recording).where(
            Recording.user_id == user.id,
            Recording.state == 'completed',
            visible('recording', Recording.id),
            sharing_filter(Recording.user_id),
        )
        rec_params = {}
        for index, term in enumerate(terms):
            key = f'search_recording_{index}'
            rec_params[key] = pattern(term)
            stmt = stmt.where(or_(Recording.title.ilike(pattern(term), escape='\\'), recording_match_sql(dialect, key)))
        if rec_params:
            stmt = stmt.params(**rec_params)
        rank = title_rank(Recording.title, query) if query else literal(3)
        sources['recording'] = (Recording, stmt, rank, func.coalesce(Recording.updated_at, 0))

    if 'knowledge' in enabled and kind in ('all', 'knowledge') and not scope and not chat_filtered:
        grant_exists = AccessGrants.has_grant_expression(user.id, 'knowledge', Knowledge.id, 'read', groups)
        stmt = select(Knowledge, grant_exists.label('shared_grant')).where(
            visible('knowledge', Knowledge.id),
            can_read_knowledge,
            sharing_filter(Knowledge.user_id),
        )
        stmt = apply_match(stmt, Knowledge, Knowledge.description, title=Knowledge.name)
        rank = title_rank(Knowledge.name, query) if query else literal(3)
        sources['knowledge'] = (Knowledge, stmt, rank, func.coalesce(Knowledge.updated_at, 0))

    knowledge_files_query = None
    if 'knowledge_file' in enabled and kind in ('all', 'knowledge_file') and not scope and not chat_filtered:
        conditions = [
            visible('file', File.id),
            visible('knowledge_file', KnowledgeFile.id),
            visible('knowledge', Knowledge.id),
            or_(KnowledgeFile.directory_id.is_(None), visible('knowledge_directory', KnowledgeFile.directory_id)),
            can_read_knowledge,
            sharing_filter(Knowledge.user_id),
            or_(
                File.meta[IMPORT_META_KEY].as_string().is_(None),
                and_(
                    File.meta[IMPORT_META_KEY]['version'].as_integer() == 1,
                    File.meta[IMPORT_META_KEY]['state'].as_string() == 'completed',
                    File.meta[IMPORT_META_KEY]['knowledge_id'].as_string() == KnowledgeFile.knowledge_id,
                    File.meta[IMPORT_META_KEY]['owner_id'].as_string() == File.user_id,
                ),
            ),
        ]
        if terms:
            content_text = func.substr(File.data['content'].as_string(), 1, RAG_FILE_CONTENT_SEARCH_MAX_CHARS)
            for term in terms:
                conditions.append(
                    or_(
                        File.filename.ilike(pattern(term), escape='\\'),
                        content_text.ilike(pattern(term), escape='\\'),
                    )
                )
        file_rank = title_rank(File.filename, query) if query else literal(3)
        updated_expr = func.coalesce(File.updated_at, KnowledgeFile.updated_at, 0)
        knowledge_files_query = (
            select(
                KnowledgeFile.file_id.label('file_id'),
                KnowledgeFile.knowledge_id.label('knowledge_id'),
                file_rank.label('rank'),
                updated_expr.label('updated_at'),
                func.row_number()
                .over(
                    partition_by=KnowledgeFile.file_id,
                    order_by=(
                        case((Knowledge.user_id == user.id, 0), else_=1),
                        func.coalesce(Knowledge.updated_at, 0).desc(),
                        Knowledge.id.asc(),
                        KnowledgeFile.id.asc(),
                    ),
                )
                .label('row_num'),
            )
            .select_from(KnowledgeFile)
            .join(Knowledge, Knowledge.id == KnowledgeFile.knowledge_id)
            .join(File, File.id == KnowledgeFile.file_id)
            .where(*conditions)
            .subquery('search_knowledge_files')
        )

    if 'message' in enabled and kind in ('all', 'message') and not scope.startswith('folder:') and not chat_filtered:
        ids = [scope.removeprefix('channel:')] if scope else list(channel_map)
        stmt = select(Message, User.name).outerjoin(User, User.id == Message.user_id).where(Message.channel_id.in_(ids))
        stmt = stmt.where(sharing_filter(Message.user_id))
        for term in terms:
            stmt = stmt.where(Message.content.ilike(pattern(term), escape='\\'))
        sources['message'] = (
            Message,
            stmt,
            literal(3),
            cast(Message.updated_at.op('/')(literal(1_000_000_000)), BigInteger),
        )

    candidate_branches = [
        stmt.with_only_columns(
            literal(source).label('source'),
            model.id.label('id'),
            rank.label('rank'),
            updated.label('updated_at'),
            maintain_column_froms=True,
        )
        for source, (model, stmt, rank, updated) in sources.items()
    ]
    if knowledge_files_query is not None:
        candidate_branches.append(
            select(
                literal('knowledge_file').label('source'),
                knowledge_files_query.c.file_id.label('id'),
                knowledge_files_query.c.rank.label('rank'),
                knowledge_files_query.c.updated_at.label('updated_at'),
            ).where(knowledge_files_query.c.row_num == 1)
        )
    if not candidate_branches:
        return SearchResponse(items=[], has_more=False, scopes=scopes, kinds=list(enabled))

    # Page one combined, permission-filtered ID query. Only hydrate the 24 visible
    # results, rather than repeatedly loading full conversation JSON while scrolling.
    candidates = union_all(*candidate_branches).subquery()
    matches = (
        await db.execute(
            select(candidates)
            .order_by(candidates.c.rank, candidates.c.updated_at.desc(), candidates.c.source, candidates.c.id)
            .offset((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE + 1)
        )
    ).all()
    has_more = len(matches) > PAGE_SIZE
    matches = matches[:PAGE_SIZE]
    hydrated = {}
    for source, (model, stmt, _, _) in sources.items():
        ids = [match.id for match in matches if match.source == source]
        if ids:
            hydrated[source] = {row[0].id: row for row in (await db.execute(stmt.where(model.id.in_(ids)))).all()}

    knowledge_files = {}
    knowledge_file_ids = [match.id for match in matches if match.source == 'knowledge_file']
    if knowledge_file_ids and knowledge_files_query is not None:
        rows = await db.execute(
            select(File, Knowledge)
            .select_from(File)
            .join(
                knowledge_files_query,
                and_(
                    knowledge_files_query.c.file_id == File.id,
                    knowledge_files_query.c.knowledge_id == Knowledge.id,
                ),
            )
            .where(
                knowledge_files_query.c.row_num == 1,
                knowledge_files_query.c.file_id.in_(knowledge_file_ids),
            )
        )
        knowledge_files = {row[0].id: row for row in rows.all()}

    chat_messages = {}
    if hydrated.get('chat'):
        rows = await db.execute(
            select(ChatMessage.chat_id, ChatMessage.id, ChatMessage.content)
            .where(ChatMessage.chat_id.in_(hydrated['chat']))
            .order_by(ChatMessage.created_at, ChatMessage.id)
        )
        for row in rows:
            chat_messages.setdefault(row.chat_id, []).append(
                {'id': row.id.removeprefix(f'{row.chat_id}-'), 'content': row.content}
            )

    for match in matches:
        if match.source == 'knowledge_file':
            row = knowledge_files.get(match.id)
            if row is None:
                continue
            file_item, knowledge_item = row
            if not managed_file_visible_in_knowledge(file_item, knowledge_item.id):
                continue  # Invalid/incomplete managed imports fail closed.
            data = file_item.data if isinstance(file_item.data, dict) else {}
            content = data.get('content') if isinstance(data.get('content'), str) else ''
            title = file_item.filename or (file_item.meta or {}).get('name') or 'Untitled'
            is_shared = knowledge_item.user_id != user.id or file_item.user_id != user.id
            append_result(
                'knowledge_file:' + file_item.id,
                'knowledge_file',
                title,
                knowledge_item.name or 'Knowledge file',
                content,
                '/workspace/knowledge/' + knowledge_item.id + '?' + urlencode({'file': file_item.id}),
                match.updated_at,
                is_shared,
                False,
                match.rank,
                knowledge_id=knowledge_item.id,
                file_id=file_item.id,
            )
            continue
        row = hydrated.get(match.source, {}).get(match.id)
        if row is None:
            continue  # Access may have been revoked between selecting IDs and hydrating.
        item = row[0]
        if match.source in ('chat', 'shared'):
            snapshot = match.source == 'shared'
            data = (
                {'messages': chat_messages[item.id]} if not snapshot and item.id in chat_messages else item.chat or {}
            )
            content, message_id = chat_passage(data, query)
            folder = None if snapshot else folder_map.get(item.folder_id)
            context = (
                'Shared snapshot'
                if snapshot
                else (folder.name if folder else ('Shared chat' if item.user_id != user.id else 'Personal chat'))
            )
            url = ('/s/' if snapshot else '/c/') + item.id
            if message_id:
                url += '?' + urlencode({'message': message_id})
            is_shared = (
                snapshot or item.user_id != user.id or bool(item.share_id) or item.folder_id in shared_folder_ids
            )
            append_result(
                match.source + ':' + item.id,
                'chat',
                item.title,
                context,
                content,
                url,
                match.updated_at,
                is_shared,
                not snapshot and item.pinned and item.user_id == user.id,
                match.rank,
            )
        elif match.source == 'note':
            page = matching_page(item.data, query)
            content = page['content'].get('md', '')
            folder = folder_map.get(item.folder_id)
            is_shared = item.user_id != user.id or row[2] or item.folder_id in shared_folder_ids
            append_result(
                'note:' + item.id,
                'note',
                item.title,
                folder.name if folder else ('Shared note' if is_shared else 'Personal note'),
                content if isinstance(content, str) else '',
                '/notes/' + item.id + '?' + urlencode({'page': page['id'], 'search': query}),
                match.updated_at,
                is_shared,
                row[1],
                match.rank,
            )
        elif match.source == 'recording':
            transcript = recording_transcript(item)
            append_result(
                'recording:' + item.id,
                'recording',
                item.title,
                'Personal recording',
                transcript,
                '/notes/recordings?' + urlencode({'id': item.id}),
                match.updated_at,
                False,
                False,
                match.rank,
                recording_id=item.id,
            )
        elif match.source == 'knowledge':
            grant_shared = bool(row[1])
            is_shared = item.user_id != user.id or grant_shared
            append_result(
                'knowledge:' + item.id,
                'knowledge',
                item.name,
                'Shared knowledge' if is_shared else 'Personal knowledge',
                item.description or '',
                '/workspace/knowledge/' + item.id,
                match.updated_at,
                is_shared,
                False,
                match.rank,
                knowledge_id=item.id,
            )
        else:
            channel = channel_map[item.channel_id]
            url = '/channels/' + channel.id + '?' + urlencode({'thread': item.parent_id or item.id, 'message': item.id})
            append_result(
                'message:' + item.id,
                'message',
                row[1] or 'Message',
                channel_names[channel.id] if channel.type == 'dm' else '#' + channel_names[channel.id],
                item.content,
                url,
                match.updated_at,
                True,
                rank=match.rank,
            )

    return SearchResponse(items=results, has_more=has_more, scopes=scopes, kinds=list(enabled))


@router.get('', response_model=SearchResponse, response_model_exclude_none=True)
async def search(
    q: str = Query('', max_length=500),
    kind: Literal['all', 'chat', 'message', 'note', 'recording', 'knowledge', 'knowledge_file'] = 'all',
    sharing: Literal['all', 'mine', 'shared'] = 'all',
    scope: str = Query('', max_length=200),
    page: int = Query(1, ge=1, le=100_000),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    enabled = ['chat']
    permissions = await Config.get('user.permissions')
    for feature, result_kind in [('channels', 'message'), ('notes', 'note')]:
        if await Config.get(feature + '.enable') and (
            user.role == 'admin' or await has_permission(user.id, 'features.' + feature, permissions, db=db)
        ):
            enabled.append(result_kind)
            if result_kind == 'note':
                enabled.append('recording')
    enabled.extend(['knowledge', 'knowledge_file'])
    try:
        return await search_workspace(db, user, q, kind, sharing, scope, page, tuple(enabled))
    except DBAPIError as e:
        # PostgreSQL can't read \u0000 out of json; rows stored before writes stripped it get cleaned once.
        if getattr(e.orig, 'sqlstate', None) != '22P05':
            raise
        log.warning('Stripping \\u0000 from stored JSON so search can read it')
        await db.rollback()
        await strip_nul_from_json(db)
        return await search_workspace(db, user, q, kind, sharing, scope, page, tuple(enabled))
