"""Server-owned workspace loop: user → chat → note → knowledge → chat.

This router is included before ``notes.router`` so its literal paths win over
the legacy ``/notes/{id}`` catch-all.  The browser no longer coordinates
upload/attach/index/meta writes; every state transition is validated here.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import time
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from open_webui.env import USE_SLIM
from open_webui.internal.db import get_async_session
from open_webui.models.access_grants import AccessGrants
from open_webui.models.chats import Chats
from open_webui.models.config import Config
from open_webui.models.files import File as FileTable
from open_webui.models.files import FileForm, Files
from open_webui.models.folders import Folders
from open_webui.models.groups import Groups
from open_webui.models.knowledge import Knowledges
from open_webui.models.notes import Note as NoteTable
from open_webui.models.notes import NoteForm, Notes
from open_webui.models.users import UserModel
from open_webui.retrieval.utils import get_embedding_function
from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT
from open_webui.routers.knowledge import is_external_knowledge
from open_webui.routers.notes import check_notes_access
from open_webui.routers.retrieval import ProcessFileForm, process_file
from open_webui.storage.provider import Storage
from open_webui.utils.access_control import (
    has_permission,
    has_public_read_access_grant,
    has_public_write_access_grant,
)
from open_webui.utils.access_control.folders import accessible_folder_ids
from open_webui.utils.auth import get_verified_user
from open_webui.utils.resource_visibility import visible
from open_webui.utils.workspace_loop import (
    canonical_note_content,
    canonical_note_title,
    classify_link_state,
    classify_snapshot_state,
    extract_chat_message_content,
    merge_note_knowledge_audit,
    merge_note_knowledge_link,
    merge_note_knowledge_snapshot,
    note_snapshot_fingerprint,
    note_snapshot_manifest,
    permission_domain_fingerprint,
    remove_note_knowledge_link,
    safe_markdown_filename,
    snapshot_content_hash,
    snapshot_entries_from_meta,
    snapshot_file_conflict,
    snapshot_file_provenance,
    structured_loop_error,
)
from pydantic import BaseModel
from sqlalchemy import Text, and_, cast, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)
router = APIRouter()


class WorkspaceLoopSyncForm(BaseModel):
    force: bool = False
    confirm_copy: bool = False


class NoteFromChatForm(BaseModel):
    chat_id: str
    message_id: str
    title: str | None = None
    knowledge_id: str | None = None


async def _user_group_ids(user: UserModel, db: AsyncSession) -> set[str]:
    groups = await Groups.get_groups_by_member_id(user.id, db=db, include_inherited=True)
    return {group.id for group in groups}


async def _folder_access(
    folder_id: str,
    user: UserModel,
    permission: str,
    db: AsyncSession,
    group_ids: set[str] | None = None,
) -> bool:
    """Match has_folder_access: owner or a grant on the folder or an ancestor."""
    seen: set[str] = set()
    current: str | None = folder_id
    while current and current not in seen and len(seen) < 32:
        seen.add(current)
        folder = await Folders.get_folder_by_id(current, db=db)
        if not folder:
            return False
        if user.role == 'admin' or getattr(folder, 'user_id', None) == user.id:
            return True
        if await AccessGrants.has_access(
            user_id=user.id,
            resource_type='folder',
            resource_id=folder.id,
            permission=permission,
            user_group_ids=group_ids,
            db=db,
        ):
            return True
        current = getattr(folder, 'parent_id', None)
    return False


async def _note_access(
    note: Any,
    user: UserModel,
    permission: str,
    db: AsyncSession,
    group_ids: set[str] | None = None,
    *,
    grants: list | None = None,
) -> bool:
    if user.role == 'admin' or note.user_id == user.id:
        return True
    grants = grants if grants is not None else (getattr(note, 'access_grants', None) or [])
    if permission == 'read' and has_public_read_access_grant(grants):
        return True
    if permission == 'write' and has_public_write_access_grant(grants):
        return True
    if await AccessGrants.has_access(
        user_id=user.id,
        resource_type='note',
        resource_id=note.id,
        permission=permission,
        user_group_ids=group_ids,
        db=db,
    ):
        return True
    folder_id = getattr(note, 'folder_id', None)
    if folder_id:
        return await _folder_access(folder_id, user, permission, db, group_ids)
    return False


async def _knowledge_access(
    knowledge: Any, user: UserModel, permission: str, db: AsyncSession, group_ids: set[str] | None = None
) -> bool:
    if user.role == 'admin' or knowledge.user_id == user.id:
        return True
    grants = getattr(knowledge, 'access_grants', None) or []
    if permission == 'read' and has_public_read_access_grant(grants):
        return True
    if permission == 'write' and has_public_write_access_grant(grants):
        return True
    return await AccessGrants.has_access(
        user_id=user.id,
        resource_type='knowledge',
        resource_id=knowledge.id,
        permission=permission,
        user_group_ids=group_ids,
        db=db,
    )


async def _load_note(note_id: str, user: UserModel, db: AsyncSession, permission: str = 'read') -> Any:
    note = await Notes.get_note_by_id(note_id, db=db)
    if not note:
        raise structured_loop_error('note_not_found', 'preflight', 'Note not found.', False, status_code=404)
    if not await _note_access(note, user, permission, db):
        raise structured_loop_error(
            'access_prohibited', 'preflight', 'No permission to use this note.', False, status_code=403
        )
    return note


async def _load_writable_knowledge(knowledge_id: str, user: UserModel, db: AsyncSession) -> Any:
    knowledge = await Knowledges.get_knowledge_by_id(knowledge_id, db=db)
    if not knowledge:
        raise structured_loop_error(
            'knowledge_not_found', 'preflight', 'Knowledge base not found.', False, status_code=404
        )
    if is_external_knowledge(knowledge):
        raise structured_loop_error(
            'external_knowledge_read_only',
            'preflight',
            'External knowledge bases are read-only.',
            False,
            status_code=400,
        )
    if not await _knowledge_access(knowledge, user, 'write', db):
        raise structured_loop_error(
            'access_prohibited', 'preflight', 'No write permission for this knowledge base.', False, status_code=403
        )
    return knowledge


async def _load_readable_knowledge(knowledge_id: str, user: UserModel, db: AsyncSession) -> Any:
    knowledge = await Knowledges.get_knowledge_by_id(knowledge_id, db=db)
    if not knowledge:
        raise structured_loop_error(
            'knowledge_not_found', 'preflight', 'Knowledge base not found.', False, status_code=404
        )
    if is_external_knowledge(knowledge):
        raise structured_loop_error(
            'external_knowledge_read_only',
            'preflight',
            'External knowledge bases are read-only.',
            False,
            status_code=400,
        )
    if not await _knowledge_access(knowledge, user, 'read', db):
        raise structured_loop_error(
            'access_prohibited', 'preflight', 'No permission to use this knowledge base.', False, status_code=403
        )
    return knowledge


async def _note_permission_domain(note: Any, db: AsyncSession) -> str:
    """Compute the access domain of a note including inherited folder grants."""
    folder_chain: list[dict] = []
    folder_id = getattr(note, 'folder_id', None)
    seen: set[str] = set()
    while folder_id and folder_id not in seen and len(folder_chain) < 32:
        seen.add(folder_id)
        folder = await Folders.get_folder_by_id(folder_id, db=db)
        if not folder:
            folder_chain.append({'id': folder_id, 'owner_id': '', 'grants': []})
            break
        grants_map = await AccessGrants.get_grants_by_resources('folder', [folder.id], db=db)
        folder_chain.append(
            {
                'id': folder.id,
                'owner_id': getattr(folder, 'user_id', ''),
                'grants': grants_map.get(folder.id, []),
            }
        )
        folder_id = getattr(folder, 'parent_id', None)
    return permission_domain_fingerprint(
        getattr(note, 'user_id', None),
        getattr(note, 'access_grants', None),
        folder_chain,
    )


def _knowledge_permission_domain(knowledge: Any) -> str:
    return permission_domain_fingerprint(
        getattr(knowledge, 'user_id', None),
        getattr(knowledge, 'access_grants', None),
    )


def _file_content_for_hash(file: Any) -> str | None:
    data = getattr(file, 'data', None)
    if isinstance(data, dict) and isinstance(data.get('content'), str):
        return data['content']
    return None


async def _file_used_by_other_knowledge(file_id: str, knowledge_id: str, db: AsyncSession) -> bool:
    """True when a file is attached to another KB, so updating it would leak."""
    try:
        bases = await Knowledges.get_knowledges_by_file_id(file_id, db=db)
    except Exception:
        return True
    return any(getattr(base, 'id', None) != knowledge_id for base in bases)


async def _write_note_meta(note_id: str, meta: dict, db: AsyncSession) -> None:
    await db.execute(
        update(NoteTable).where(NoteTable.id == note_id).values(meta=meta, updated_at=int(time.time_ns()))
    )
    await db.commit()


async def _record_sync_failure(
    note_id: str, knowledge_id: str, user: UserModel, exc: HTTPException, db: AsyncSession
) -> None:
    """Persist a traceable failure without widening who may read/write the note."""
    try:
        note = await Notes.get_note_by_id(note_id, db=db)
        if not note or not await _note_access(note, user, 'write', db):
            return
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        trace = {
            'last_attempt_at': int(time.time() * 1000),
            'last_error': {
                'code': detail.get('code') or 'sync_failed',
                'stage': detail.get('stage') or 'sync',
                'message': detail.get('message') or (str(exc.detail) if exc.detail is not None else 'Sync failed.'),
                'retryable': bool(detail.get('retryable')) if 'retryable' in detail else exc.status_code >= 500,
                'status_code': exc.status_code,
            },
        }
        row = await db.get(NoteTable, note.id)
        if row is None:
            return
        await _write_note_meta(note.id, merge_note_knowledge_audit(row.meta, knowledge_id, trace), db)
    except Exception as err:  # pragma: no cover - best-effort trace
        log.debug('Could not record sync failure for note %s kb %s: %s', note_id, knowledge_id, err)
        try:
            await db.rollback()
        except Exception:
            pass


async def _embedding_readiness(request: Request) -> dict:
    bypass = bool(await Config.get('rag.bypass_embedding_and_retrieval'))
    engine = (await Config.get('rag.embedding_engine')) or ''
    model = (await Config.get('rag.embedding_model')) or ''
    openai_key = (await Config.get('rag.openai.api_key')) or ''
    openai_url = (await Config.get('rag.openai.api_base_url')) or ''
    ollama_url = (await Config.get('rag.ollama.url')) or ''
    azure_key = (await Config.get('rag.azure_openai.api_key')) or ''
    azure_url = (await Config.get('rag.azure_openai.api_base_url')) or ''

    ready = False
    reason_code = None
    if bypass:
        ready = True
    elif engine == 'openai':
        ready = bool(model and openai_key and openai_url)
        reason_code = None if ready else 'embedding_not_configured'
    elif engine == 'ollama':
        ready = bool(model and ollama_url)
        reason_code = None if ready else 'embedding_not_configured'
    elif engine == 'azure_openai':
        ready = bool(model and azure_key and azure_url)
        reason_code = None if ready else 'embedding_not_configured'
    elif engine == 'provider':
        from open_webui.utils.media_assignment import EMBEDDING, assignment_state

        state = await assignment_state(EMBEDDING)
        ready = bool(state.get('ready'))
        reason_code = None if ready else 'embedding_not_configured'
    elif engine == '':
        ready = (not USE_SLIM) and callable(getattr(request.app.state, 'EMBEDDING_FUNCTION', None))
        reason_code = None if ready else 'embedding_not_configured'
    else:
        reason_code = 'embedding_engine_unsupported'

    return {
        'ready': ready,
        'engine': engine,
        'model': model,
        'bypass': bypass,
        'reason_code': reason_code,
    }


async def _ensure_embedding_function(request: Request, readiness: dict) -> None:
    """Refresh the app embedding callable from persisted Config before indexing."""
    if readiness.get('bypass') or not readiness.get('ready'):
        return
    engine = readiness.get('engine') or ''
    if engine == '':
        return
    model = readiness.get('model') or ''
    batch = int(await Config.get('rag.embedding_batch_size') or 10)
    if engine == 'provider':
        request.app.state.EMBEDDING_FUNCTION = get_embedding_function(engine, model, None, '', '', batch)
    elif engine == 'openai':
        url = (await Config.get('rag.openai.api_base_url')) or ''
        key = (await Config.get('rag.openai.api_key')) or ''
        request.app.state.EMBEDDING_FUNCTION = get_embedding_function(engine, model, None, url, key, batch)
    elif engine == 'ollama':
        url = (await Config.get('rag.ollama.url')) or ''
        request.app.state.EMBEDDING_FUNCTION = get_embedding_function(engine, model, None, url, '', batch)
    elif engine == 'azure_openai':
        url = (await Config.get('rag.azure_openai.api_base_url')) or ''
        key = (await Config.get('rag.azure_openai.api_key')) or ''
        api_version = (await Config.get('rag.azure_openai.api_version')) or ''
        request.app.state.EMBEDDING_FUNCTION = get_embedding_function(engine, model, None, url, key, batch, api_version)


async def _knowledge_bases_payload(user: UserModel, db: AsyncSession) -> list[dict]:
    group_ids = await _user_group_ids(user, db)
    bases = await Knowledges.get_knowledge_bases(skip=0, limit=100000, db=db)
    payload: list[dict] = []
    for base in bases:
        can_read = await _knowledge_access(base, user, 'read', db, group_ids)
        if not can_read:
            continue
        external = is_external_knowledge(base)
        can_write = (not external) and await _knowledge_access(base, user, 'write', db, group_ids)
        payload.append(
            {
                'id': base.id,
                'name': base.name,
                'description': getattr(base, 'description', '') or '',
                'write_access': bool(can_write),
                'external': bool(external),
            }
        )
    return payload


async def _workspace_loop_readiness(request: Request, user: UserModel, db: AsyncSession) -> dict:
    await check_notes_access(user, db=db)
    default_permissions = await Config.get('user.permissions')
    features_notes = user.role == 'admin' or await has_permission(user.id, 'features.notes', default_permissions, db=db)
    workspace_knowledge = user.role == 'admin' or await has_permission(
        user.id, 'workspace.knowledge', default_permissions, db=db
    )
    embedding = await _embedding_readiness(request)
    knowledge_bases = await _knowledge_bases_payload(user, db)
    writable = [base for base in knowledge_bases if base['write_access'] and not base['external']]

    ready = True
    reason_code = None
    if not embedding['ready']:
        ready = False
        reason_code = embedding['reason_code'] or 'embedding_not_configured'
    elif not writable:
        ready = False
        reason_code = 'no_writable_knowledge'

    return {
        'ready': ready,
        'reason_code': reason_code,
        'user': {
            'id': user.id,
            'role': user.role,
            'notes_enabled': bool(await Config.get('notes.enable')),
            'features_notes': bool(features_notes),
            'workspace_knowledge': bool(workspace_knowledge),
        },
        'embedding': embedding,
        'knowledge_bases': knowledge_bases,
        'features': {
            'notes': bool(features_notes),
            'knowledge': bool(workspace_knowledge or knowledge_bases),
            'chat_import': True,
        },
    }


def _file_index_state(file: Any, knowledge_id: str) -> tuple[str, str | None]:
    data = dict(getattr(file, 'data', None) or {})
    meta = dict(getattr(file, 'meta', None) or {})
    index_state = dict(meta.get('index_state') or {})
    per_kb = index_state.get(knowledge_id) if isinstance(index_state.get(knowledge_id), dict) else {}
    raw = str(per_kb.get('state') or data.get('status') or meta.get('status') or 'unknown').lower()
    if raw not in {'completed', 'pending', 'failed', 'unknown'}:
        raw = 'unknown'
    error = per_kb.get('error') or data.get('error') or meta.get('error')
    return raw, str(error) if error else None


async def _snapshot_entry(
    note: Any,
    knowledge_id: str,
    snapshot: dict | None,
    current_fingerprint: str,
    base_map: dict[str, dict],
    user: UserModel,
    db: AsyncSession,
    group_ids: set[str],
    *,
    note_domain: str | None = None,
    knowledge_model: Any = None,
    legacy_namespace: str | None = None,
    audit: dict | None = None,
) -> dict:
    base = base_map.get(knowledge_id)
    knowledge = knowledge_model
    if knowledge is None and snapshot is not None:
        knowledge = await Knowledges.get_knowledge_by_id(knowledge_id, db=db)
    if base:
        base_exists = True
        name = base.get('name')
        external = bool(base.get('external'))
        can_write = bool(base.get('write_access')) and not external
    elif knowledge:
        # The mapping might point at a KB that is no longer visible; ask the DB
        # directly so stale mappings can still be repaired or removed.
        base_exists = True
        name = getattr(knowledge, 'name', None)
        external = bool(is_external_knowledge(knowledge))
        can_write = bool(
            not external and await _knowledge_access(knowledge, user, 'write', db, group_ids)
        )
    else:
        base_exists = False
        name = getattr(knowledge, 'name', None)
        external = False
        can_write = False

    kb_domain = _knowledge_permission_domain(knowledge) if knowledge else None
    cross_domain = bool(snapshot is not None and note_domain and kb_domain and note_domain != kb_domain)

    file_id = snapshot.get('file_id') if isinstance(snapshot, dict) else None
    fingerprint = snapshot.get('fingerprint') if isinstance(snapshot, dict) else None
    updated_at = snapshot.get('updated_at') if isinstance(snapshot, dict) else None
    file = await Files.get_file_by_id(file_id, db=db) if file_id else None
    linked = bool(file_id and await Knowledges.has_file(knowledge_id, file_id, db=db))
    index_state, index_error = ('unknown', None)
    if file:
        index_state, index_error = _file_index_state(file, knowledge_id)

    file_meta = getattr(file, 'meta', None) if file else None
    provenance = snapshot_file_provenance(file_meta, note.id, knowledge_id) if file else 'missing'
    conflict = bool(
        snapshot
        and file
        and snapshot_file_conflict(snapshot, file_meta, _file_content_for_hash(file))
    )
    audit = audit if isinstance(audit, dict) else {}
    last_error = audit.get('last_error')
    if not last_error and isinstance(snapshot, dict):
        last_error = snapshot.get('last_error')

    entry = {
        'knowledge_id': knowledge_id,
        'name': name or (snapshot.get('name') if isinstance(snapshot, dict) else None),
        'file_id': file_id,
        'fingerprint': fingerprint,
        'updated_at': updated_at,
        'index_state': index_state,
        'index_error': index_error,
        'can_write': can_write,
        'exists': base_exists,
        'external': external,
        'mode': 'snapshot',
        'legacy_protocol': bool(snapshot is not None and not snapshot.get('mode')),
        'legacy_namespace': legacy_namespace,
        'cross_domain': cross_domain,
        'requires_copy_confirmation': cross_domain,
        'confirmed_copy': bool(snapshot.get('confirmed_copy')) if isinstance(snapshot, dict) else False,
        'file_hash': snapshot.get('file_hash') if isinstance(snapshot, dict) else None,
        'provenance': provenance,
        'conflict': conflict,
        'manifest': snapshot.get('manifest') if isinstance(snapshot, dict) else None,
        'last_sync_error': last_error,
        'last_sync_at': audit.get('last_attempt_at'),
        'last_sync_success_at': audit.get('last_success_at') or updated_at,
    }
    if not snapshot:
        entry['state'] = 'new'
        return entry

    flags = {
        'kb_exists': base_exists,
        'can_write': can_write,
        'external': external,
        'file_exists': bool(file),
        'linked': linked,
        'fingerprint_matches': fingerprint == current_fingerprint,
        'index_failed': index_state == 'failed',
        'index_pending': index_state == 'pending',
    }
    state = classify_snapshot_state(flags)
    if conflict and state not in ('failed', 'indexing', 'unavailable'):
        state = 'conflict'
    entry['state'] = state
    return entry


async def _link_entry(
    note: Any,
    knowledge_id: str,
    link: dict,
    base_map: dict[str, dict],
    user: UserModel,
    db: AsyncSession,
    group_ids: set[str],
    *,
    note_domain: str | None = None,
    knowledge_model: Any = None,
) -> dict:
    """Build one explicit link entry. Links never copy or serve note content."""
    base = base_map.get(knowledge_id)
    knowledge = knowledge_model
    if knowledge is None:
        knowledge = await Knowledges.get_knowledge_by_id(knowledge_id, db=db)
    if knowledge:
        exists = True
        name = getattr(knowledge, 'name', None) or link.get('name')
        external = bool(is_external_knowledge(knowledge))
        can_read = await _knowledge_access(knowledge, user, 'read', db, group_ids)
        can_write = bool(not external and await _knowledge_access(knowledge, user, 'write', db, group_ids))
        kb_domain = _knowledge_permission_domain(knowledge)
    else:
        exists = False
        name = link.get('name') or (base.get('name') if base else None)
        external = False
        can_read = False
        can_write = False
        kb_domain = None
    permission_matches = bool(note_domain and kb_domain and note_domain == kb_domain)
    state = classify_link_state(exists, external, can_read, permission_matches)
    return {
        'knowledge_id': knowledge_id,
        'name': name,
        'mode': 'linked',
        'state': state,
        'update_policy': 'source_note',
        'opens_source_note': True,
        'auto_sync': False,
        'content_copied': False,
        'note_id': note.id,
        'href': f'/notes/{note.id}',
        'can_open': bool(can_read),
        'exists': exists,
        'external': external,
        'can_write': bool(can_write),
        'permission_matches': permission_matches,
        'cross_domain': not permission_matches,
        'linked_at': link.get('linked_at'),
        'linked_by': link.get('linked_by'),
        'updated_at': link.get('updated_at') or link.get('linked_at'),
    }


async def _note_readiness(request: Request, note_id: str, user: UserModel, db: AsyncSession) -> dict:
    note = await _load_note(note_id, user, db, 'read')
    group_ids = await _user_group_ids(user, db)
    loop = await _workspace_loop_readiness(request, user, db)
    title = canonical_note_title(note.title)
    content = canonical_note_content(note.data)
    current_fingerprint = note_snapshot_fingerprint(title, content)
    can_write_note = await _note_access(note, user, 'write', db, group_ids)
    note_domain = await _note_permission_domain(note, db)

    meta = getattr(note, 'meta', None) or {}
    base_map = {base['id']: base for base in loop['knowledge_bases']}
    entries = snapshot_entries_from_meta(meta)
    raw_mappings = meta.get('note_knowledge') if isinstance(meta.get('note_knowledge'), dict) else {}
    for kb_id in raw_mappings:
        if isinstance(kb_id, str) and kb_id not in entries:
            entries[kb_id] = (None, 'note_knowledge')
    audit = meta.get('note_knowledge_audit') if isinstance(meta.get('note_knowledge_audit'), dict) else {}

    knowledge_cache: dict[str, Any] = {}

    async def _get_knowledge(kb_id: str) -> Any:
        if kb_id not in knowledge_cache:
            knowledge_cache[kb_id] = await Knowledges.get_knowledge_by_id(kb_id, db=db)
        return knowledge_cache[kb_id]

    snapshots: list[dict] = []
    seen: set[str] = set()
    for knowledge_id, (snapshot, namespace) in entries.items():
        if not isinstance(knowledge_id, str):
            continue
        seen.add(knowledge_id)
        kb_model = await _get_knowledge(knowledge_id)
        snapshots.append(
            await _snapshot_entry(
                note,
                knowledge_id,
                snapshot if isinstance(snapshot, dict) else None,
                current_fingerprint,
                base_map,
                user,
                db,
                group_ids,
                note_domain=note_domain,
                knowledge_model=kb_model,
                legacy_namespace='recording_knowledge' if namespace == 'recording_knowledge' else None,
                audit=audit.get(knowledge_id) if isinstance(audit.get(knowledge_id), dict) else None,
            )
        )
    # Writable bases with no mapping are still part of the loop state; the UI
    # shows them as "new" instead of silently hiding them.
    for base in loop['knowledge_bases']:
        if not base['write_access'] or base['id'] in seen:
            continue
        snapshots.append(
            await _snapshot_entry(
                note,
                base['id'],
                None,
                current_fingerprint,
                base_map,
                user,
                db,
                group_ids,
                note_domain=note_domain,
            )
        )

    links: list[dict] = []
    raw_links = meta.get('note_links') if isinstance(meta.get('note_links'), dict) else {}
    for knowledge_id, link in raw_links.items():
        if not isinstance(knowledge_id, str) or not isinstance(link, dict):
            continue
        kb_model = await _get_knowledge(knowledge_id)
        links.append(
            await _link_entry(
                note,
                knowledge_id,
                link,
                base_map,
                user,
                db,
                group_ids,
                note_domain=note_domain,
                knowledge_model=kb_model,
            )
        )

    ready = loop['ready'] and can_write_note
    reason_code = loop['reason_code']
    if not can_write_note:
        reason_code = 'note_read_only'
    return {
        **loop,
        'ready': ready,
        'reason_code': reason_code,
        'note': {
            'id': note.id,
            'title': note.title,
            'write_access': bool(can_write_note),
            'recording_id': meta.get('recording_id'),
            'recording_kind': meta.get('recording_kind'),
            'source_note_id': meta.get('source_note_id'),
            'source': meta.get('source'),
        },
        'current_fingerprint': current_fingerprint,
        'snapshots': snapshots,
        'links': links,
        'modes': {'linked': 'source_note', 'snapshot': 'independent_copy'},
    }


async def _note_links_readiness(note_id: str, user: UserModel, db: AsyncSession) -> dict:
    note = await _load_note(note_id, user, db, 'read')
    group_ids = await _user_group_ids(user, db)
    note_domain = await _note_permission_domain(note, db)
    bases = await _knowledge_bases_payload(user, db)
    base_map = {base['id']: base for base in bases}
    meta = getattr(note, 'meta', None) or {}
    raw_links = meta.get('note_links') if isinstance(meta.get('note_links'), dict) else {}
    links: list[dict] = []
    for knowledge_id, link in raw_links.items():
        if not isinstance(knowledge_id, str) or not isinstance(link, dict):
            continue
        links.append(
            await _link_entry(
                note,
                knowledge_id,
                link,
                base_map,
                user,
                db,
                group_ids,
                note_domain=note_domain,
            )
        )
    return {
        'note_id': note.id,
        'links': links,
        'mode': 'linked',
        'update_policy': 'source_note',
        'auto_sync': False,
        'content_copied': False,
    }


async def _write_file_index_state(
    file_id: str,
    knowledge_id: str,
    state: str,
    error: str | None,
    db: AsyncSession,
    *,
    content: str | None = None,
    file_hash: str | None = None,
    filename: str | None = None,
    file_path: str | None = None,
) -> None:
    row = await db.get(FileTable, file_id)
    if row is None:
        return
    data = dict(row.data or {})
    meta = dict(row.meta or {})
    if content is not None:
        data['content'] = content
    data['status'] = state
    data['error'] = error[:500] if error else None
    meta['status'] = state
    meta['error'] = error[:500] if error else None
    index_state = dict(meta.get('index_state') or {})
    index_state[knowledge_id] = {
        'state': state,
        'error': error[:500] if error else None,
        'updated_at': int(time.time() * 1000),
        'collection_name': knowledge_id,
    }
    meta['index_state'] = index_state
    values: dict[str, Any] = {
        'data': data,
        'meta': meta,
        'updated_at': int(time.time()),
    }
    if file_hash is not None:
        values['hash'] = file_hash
    if filename is not None:
        values['filename'] = filename
    if file_path is not None:
        values['path'] = file_path
    await db.execute(update(FileTable).where(FileTable.id == file_id).values(**values))
    await db.commit()


async def _write_note_snapshot(
    note_id: str,
    knowledge_id: str,
    snapshot: dict,
    db: AsyncSession,
    *,
    audit_trace: dict | None = None,
) -> dict:
    row = await db.get(NoteTable, note_id)
    if row is None:
        raise structured_loop_error(
            'note_not_found', 'metadata', 'Note disappeared before metadata write.', False, status_code=404
        )
    merged = merge_note_knowledge_snapshot(row.meta, knowledge_id, snapshot)
    if audit_trace:
        merged = merge_note_knowledge_audit(merged, knowledge_id, audit_trace)
    await db.execute(
        update(NoteTable).where(NoteTable.id == note_id).values(meta=merged, updated_at=int(time.time_ns()))
    )
    await db.commit()
    return merged


async def _create_snapshot_file(
    user: UserModel,
    knowledge_id: str,
    note: Any,
    title: str,
    content: str,
    db: AsyncSession,
) -> tuple[Any, str]:
    file_id = str(uuid4())
    filename = safe_markdown_filename(title)
    storage_filename = f'{file_id}-{filename}'
    contents = content.encode('utf-8')
    file_hash = hashlib.sha256(contents).hexdigest()
    tags = {'OpenWebUI-File-Id': file_id, 'OpenWebUI-File-Name': filename}
    try:
        _, file_path = await asyncio.to_thread(Storage.upload_file, io.BytesIO(contents), storage_filename, tags)
    except Exception as exc:
        raise structured_loop_error('upload_failed', 'upload', str(exc), True, status_code=500)

    meta = {
        'name': filename,
        'content_type': 'text/markdown',
        'size': len(contents),
        'file_hash': file_hash,
        'data': {},
        'source': 'note_knowledge',
        'note_id': note.id,
        'collection_name': knowledge_id,
        'snapshot_protocol': 'note_knowledge_v2',
        'status': 'pending',
    }
    file_item = await Files.insert_new_file(
        user.id,
        FileForm(
            id=file_id,
            hash=file_hash,
            filename=filename,
            path=file_path,
            data={'content': content, 'status': 'pending'},
            meta=meta,
        ),
        db=db,
    )
    if not file_item:
        try:
            await asyncio.to_thread(Storage.delete_file, file_path)
        except Exception:
            pass
        raise structured_loop_error(
            'upload_failed', 'upload', 'Could not register the snapshot file.', True, status_code=500
        )

    linked = await Knowledges.add_file_to_knowledge_by_id(
        knowledge_id=knowledge_id,
        file_id=file_id,
        user_id=user.id,
        directory_id=None,
        db=db,
    )
    if not linked:
        try:
            await asyncio.to_thread(Storage.delete_file, file_path)
        except Exception:
            pass
        await Files.delete_file_by_id(file_id, db=db)
        raise structured_loop_error(
            'file_link_failed', 'attach', 'Could not link the snapshot file to the knowledge base.', True, file_id, 500
        )
    return file_item, 'not_needed'


async def _sync_note_to_knowledge(  # noqa: C901
    request: Request,
    note_id: str,
    knowledge_id: str,
    force: bool,
    user: UserModel,
    db: AsyncSession,
    *,
    confirm_copy: bool = False,
) -> dict:
    await check_notes_access(user, db=db)
    note = await _load_note(note_id, user, db, 'write')
    knowledge = await _load_writable_knowledge(knowledge_id, user, db)

    note_domain = await _note_permission_domain(note, db)
    kb_domain = _knowledge_permission_domain(knowledge)
    same_domain = bool(note_domain and kb_domain and note_domain == kb_domain)
    if not same_domain and not confirm_copy:
        raise structured_loop_error(
            'cross_domain_confirmation_required',
            'preflight',
            (
                'This note and knowledge base have different access permissions. '
                'Confirm an independent copy before saving.'
            ),
            False,
            status_code=409,
            extra={
                'cross_domain': True,
                'requires_copy_confirmation': True,
                'note_permission_domain': note_domain,
                'knowledge_permission_domain': kb_domain,
            },
        )

    embedding = await _embedding_readiness(request)
    if not embedding['ready']:
        raise structured_loop_error(
            embedding['reason_code'] or 'embedding_not_configured',
            'preflight',
            'Knowledge indexing is not configured.',
            True,
            status_code=409,
        )
    await _ensure_embedding_function(request, embedding)

    title = canonical_note_title(note.title)
    content = canonical_note_content(note.data)
    fingerprint = note_snapshot_fingerprint(title, content)
    manifest = note_snapshot_manifest(note.data)
    filename = safe_markdown_filename(title)
    updated_at = int(time.time() * 1000)

    meta = dict(getattr(note, 'meta', None) or {})
    mappings = dict(meta.get('note_knowledge') or {}) if isinstance(meta.get('note_knowledge'), dict) else {}
    snapshot = dict(mappings.get(knowledge_id) or {}) if isinstance(mappings.get(knowledge_id), dict) else {}
    legacy_recording_mappings = (
        dict(meta.get('recording_knowledge') or {}) if isinstance(meta.get('recording_knowledge'), dict) else {}
    )
    legacy_recording_file_id = legacy_recording_mappings.get(knowledge_id)
    if isinstance(legacy_recording_file_id, dict):
        legacy_recording_file_id = legacy_recording_file_id.get('file_id')

    file_id = snapshot.get('file_id') if isinstance(snapshot.get('file_id'), str) else None
    file = await Files.get_file_by_id(file_id, db=db) if file_id else None
    if file is not None:
        from open_webui.utils.document_library import is_document_managed

        if await is_document_managed(file.id, db=db):
            raise structured_loop_error(
                'document_managed',
                'conflict',
                'This snapshot is a versioned document; edit it through the document API.',
                False,
                file.id,
                409,
            )
    linked = bool(file_id and await Knowledges.has_file(knowledge_id, file_id, db=db))

    if not force and snapshot.get('state') == 'synced':
        state = await _note_readiness(request, note_id, user, db)
        entry = next((item for item in state['snapshots'] if item.get('knowledge_id') == knowledge_id), None)
        if entry and entry.get('state') == 'synced':
            return {
                'ok': True,
                'action': 'noop',
                'mode': 'snapshot',
                'state': 'synced',
                'note_id': note_id,
                'knowledge_id': knowledge_id,
                'file_id': file_id,
                'fingerprint': fingerprint,
                'updated_at': snapshot.get('updated_at') or updated_at,
                'index_state': entry.get('index_state') or 'completed',
                'index_error': None,
                'cleanup_status': 'not_needed',
                'cross_domain': not same_domain,
                'confirmed_copy': bool(snapshot.get('confirmed_copy')),
                'file_hash': snapshot.get('file_hash'),
                'manifest': manifest,
                'message': 'Snapshot already up to date.',
            }

    provenance = snapshot_file_provenance(getattr(file, 'meta', None), note.id, knowledge_id) if file else None
    reusable = bool(
        file
        and provenance == 'verified'
        and not await _file_used_by_other_knowledge(file.id, knowledge_id, db)
    )
    if reusable and snapshot_file_conflict(snapshot, getattr(file, 'meta', None), _file_content_for_hash(file)):
        raise structured_loop_error(
            'snapshot_conflict',
            'preflight',
            (
                'The knowledge base copy was modified outside this note. It was not overwritten; '
                'remove the snapshot or save a new copy.'
            ),
            False,
            file_id=file.id,
            status_code=409,
            extra={'conflict': True, 'knowledge_id': knowledge_id},
        )

    created = False
    repaired = False
    cleanup_status = 'not_needed'
    preserved_file_id = None
    if not reusable:
        if file_id and file is not None:
            # Never overwrite a file whose provenance is unknown or shared with
            # another base; leave it untouched and create a fresh snapshot.
            preserved_file_id = file_id
        if file_id and file is None:
            repaired = True
        elif legacy_recording_file_id and not file_id:
            preserved_file_id = str(legacy_recording_file_id)
        file, cleanup_status = await _create_snapshot_file(user, knowledge_id, note, title, content, db)
        file_id = file.id
        created = True
    elif not linked:
        linked = await Knowledges.add_file_to_knowledge_by_id(
            knowledge_id=knowledge_id,
            file_id=file_id,
            user_id=user.id,
            directory_id=None,
            db=db,
        )
        if not linked:
            raise structured_loop_error(
                'file_link_failed', 'attach', 'Could not restore the knowledge base link.', True, file_id, 500
            )
        repaired = True

    contents = content.encode('utf-8')
    file_hash = snapshot_content_hash(content)
    storage_filename = f'{file_id}-{filename}'
    file_path = getattr(file, 'path', None)
    try:
        _, new_path = await asyncio.to_thread(
            Storage.upload_file, io.BytesIO(contents), storage_filename, {'OpenWebUI-File-Id': file_id}
        )
        if new_path and new_path != file_path:
            file_path = new_path
    except Exception as exc:
        log.warning('Could not refresh stored snapshot bytes for %s: %s', file_id, exc)

    await _write_file_index_state(
        file_id,
        knowledge_id,
        'pending',
        None,
        db,
        content=content,
        file_hash=file_hash,
        filename=filename,
        file_path=file_path,
    )
    try:
        await ASYNC_VECTOR_DB_CLIENT.delete(collection_name=knowledge_id, filter={'file_id': file_id})
    except Exception as exc:
        log.debug('Old snapshot vectors were not deleted for %s: %s', file_id, exc)

    try:
        await process_file(
            request,
            ProcessFileForm(file_id=file_id, content=content, collection_name=knowledge_id),
            user=user,
            db=db,
        )
    except HTTPException as exc:
        error = str(exc.detail)
        await _write_file_index_state(file_id, knowledge_id, 'failed', error, db)
        raise structured_loop_error('index_failed', 'index', error, True, file_id, exc.status_code or 500)
    except Exception as exc:
        await _write_file_index_state(file_id, knowledge_id, 'failed', str(exc), db)
        raise structured_loop_error('index_failed', 'index', str(exc), True, file_id, 500)

    await _write_file_index_state(file_id, knowledge_id, 'completed', None, db)
    new_snapshot = {
        'mode': 'snapshot',
        'source': 'note_knowledge',
        'note_id': note.id,
        'file_id': file_id,
        'file_hash': file_hash,
        'fingerprint': fingerprint,
        'updated_at': updated_at,
        'index_state': 'completed',
        'index_error': None,
        'state': 'synced',
        'cross_domain': not same_domain,
        'confirmed_copy': bool(not same_domain and confirm_copy),
        'confirmed_copy_at': updated_at if (not same_domain and confirm_copy) else None,
        'confirmed_copy_by': user.id if (not same_domain and confirm_copy) else None,
        'manifest': manifest,
        'last_error': None,
    }
    audit_trace = {
        'last_attempt_at': updated_at,
        'last_success_at': updated_at,
        'last_error': None,
        'source_fingerprint': fingerprint,
        'source_pages_revision': manifest.get('pages_revision'),
        'file_id': file_id,
        'cross_domain': not same_domain,
        'confirmed_copy': bool(not same_domain and confirm_copy),
    }
    await _write_note_snapshot(note_id, knowledge_id, new_snapshot, db, audit_trace=audit_trace)
    action = 'created' if created else 'repaired' if repaired else 'updated'
    return {
        'ok': True,
        'action': action,
        'mode': 'snapshot',
        'state': 'synced',
        'note_id': note_id,
        'knowledge_id': knowledge_id,
        'file_id': file_id,
        'fingerprint': fingerprint,
        'updated_at': updated_at,
        'index_state': 'completed',
        'index_error': None,
        'cleanup_status': cleanup_status,
        'cross_domain': not same_domain,
        'confirmed_copy': bool(not same_domain and confirm_copy),
        'file_hash': file_hash,
        'manifest': manifest,
        'preserved_file_id': preserved_file_id,
        'message': 'Snapshot synchronized.',
    }


@router.get('/knowledge/{knowledge_id}/linked-notes')
async def list_knowledge_linked_notes(
    knowledge_id: str,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """List the current user's readable source notes linked to a knowledge base.

    Pagination is applied after exact `meta.note_links` validation, permission
    checks and recycle-bin filtering, so pages are accurate and other users'
    private notes are never disclosed.
    """
    await check_notes_access(user, db=db)
    await _load_readable_knowledge(knowledge_id, user, db)
    group_ids = await _user_group_ids(user, db)

    escaped = knowledge_id.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    conditions = [
        cast(NoteTable.meta, Text).like(f'%{escaped}%', escape='\\'),
        visible('note', NoteTable.id),
    ]
    if user.role != 'admin':
        allowed = or_(
            NoteTable.user_id == user.id,
            AccessGrants.has_grant_expression(
                user.id,
                'note',
                NoteTable.id,
                'read',
                list(group_ids),
            ),
            and_(
                NoteTable.folder_id.is_not(None),
                NoteTable.folder_id.in_(accessible_folder_ids(user.id, set(group_ids), 'read')),
            ),
        )
        conditions.append(allowed)

    stmt = select(NoteTable).where(*conditions).order_by(NoteTable.updated_at.desc(), NoteTable.id.asc())
    rows = (await db.execute(stmt)).scalars().all()
    note_ids = [row.id for row in rows]
    grants_map = await AccessGrants.get_grants_by_resources('note', note_ids, db=db) if note_ids else {}

    linked: list[dict] = []
    for row in rows:
        meta = row.meta if isinstance(row.meta, dict) else {}
        links = meta.get('note_links') if isinstance(meta.get('note_links'), dict) else {}
        link = links.get(knowledge_id)
        if not isinstance(link, dict):
            continue
        link_note_id = link.get('note_id')
        if isinstance(link_note_id, str) and link_note_id and link_note_id != row.id:
            continue
        if not await _note_access(
            row,
            user,
            'read',
            db,
            group_ids,
            grants=grants_map.get(row.id, []),
        ):
            continue
        linked.append(
            {
                'note_id': row.id,
                'id': row.id,
                'title': canonical_note_title(row.title),
                'href': f'/notes/{row.id}',
                'linked_at': link.get('linked_at') or link.get('updated_at'),
                'updated_at': row.updated_at,
                'source': meta.get('source'),
                'recording_id': meta.get('recording_id'),
                'recording_kind': meta.get('recording_kind'),
                'mode': 'linked',
                'can_open': True,
            }
        )

    total = len(linked)
    page = linked[offset : offset + limit]
    return {
        'knowledge_id': knowledge_id,
        'items': page,
        'total': total,
        'limit': limit,
        'offset': offset,
        'has_more': offset + len(page) < total,
        'mode': 'linked',
        'update_policy': 'source_note',
        'opens_source_note': True,
        'auto_sync': False,
        'content_copied': False,
    }


@router.get('/loop/readiness')
async def get_workspace_loop_readiness(
    request: Request,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    return await _workspace_loop_readiness(request, user, db)


@router.get('/{id}/knowledge/readiness')
async def get_note_knowledge_readiness(
    id: str,
    request: Request,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    return await _note_readiness(request, id, user, db)


@router.get('/{id}/knowledge/links')
async def get_note_knowledge_links(
    id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    await check_notes_access(user, db=db)
    return await _note_links_readiness(id, user, db)


@router.post('/{id}/knowledge/{knowledge_id}/link')
async def link_note_knowledge(
    id: str,
    knowledge_id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """Explicitly link a note to a knowledge base without copying content.

    The link is a pointer to the source note (subject to the note's own
    permissions). Cross-permission-domain links are rejected; callers must save
    an explicitly confirmed independent snapshot copy instead.
    """
    await check_notes_access(user, db=db)
    note = await _load_note(id, user, db, 'write')
    knowledge = await _load_readable_knowledge(knowledge_id, user, db)

    note_domain = await _note_permission_domain(note, db)
    kb_domain = _knowledge_permission_domain(knowledge)
    if not (note_domain and kb_domain and note_domain == kb_domain):
        raise structured_loop_error(
            'cross_permission_domain_link_rejected',
            'preflight',
            (
                'This note and knowledge base have different access permissions. '
                'Save an independent snapshot copy instead.'
            ),
            False,
            status_code=409,
            extra={
                'cross_domain': True,
                'requires_copy_confirmation': True,
                'note_permission_domain': note_domain,
                'knowledge_permission_domain': kb_domain,
            },
        )

    row = await db.get(NoteTable, note.id)
    if row is None:
        raise structured_loop_error('note_not_found', 'metadata', 'Note not found.', False, status_code=404)
    meta = dict(row.meta or {})
    links = meta.get('note_links') if isinstance(meta.get('note_links'), dict) else {}
    existing = links.get(knowledge_id) if isinstance(links.get(knowledge_id), dict) else None
    now = int(time.time() * 1000)
    link_record = {
        'note_id': note.id,
        'knowledge_id': knowledge_id,
        'name': getattr(knowledge, 'name', None),
        'linked_by': user.id,
        'linked_at': existing.get('linked_at') if isinstance(existing, dict) and existing.get('linked_at') else now,
        'updated_at': now,
        'permission_domain': kb_domain,
    }
    merged = merge_note_knowledge_link(meta, knowledge_id, link_record)
    await _write_note_meta(note.id, merged, db)
    action = (
        'noop'
        if existing and existing.get('permission_domain') == kb_domain
        else ('updated' if existing else 'linked')
    )
    return {
        'ok': True,
        'action': action,
        'note_id': note.id,
        'knowledge_id': knowledge_id,
        'mode': 'linked',
        'state': 'linked',
        'update_policy': 'source_note',
        'opens_source_note': True,
        'auto_sync': False,
        'content_copied': False,
        'link': {**link_record},
    }


@router.delete('/{id}/knowledge/{knowledge_id}/link')
async def unlink_note_knowledge(
    id: str,
    knowledge_id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """Remove only the explicit link; snapshots and KB files stay untouched."""
    await check_notes_access(user, db=db)
    note = await _load_note(id, user, db, 'write')
    row = await db.get(NoteTable, note.id)
    if row is None:
        raise structured_loop_error('note_not_found', 'metadata', 'Note not found.', False, status_code=404)
    merged, removed = remove_note_knowledge_link(row.meta, knowledge_id)
    await _write_note_meta(note.id, merged, db)
    return {
        'ok': True,
        'removed_link': bool(removed),
        'note_id': note.id,
        'knowledge_id': knowledge_id,
        'mode': 'linked',
    }


@router.post('/{id}/knowledge/{knowledge_id}/sync')
async def sync_note_knowledge(
    id: str,
    knowledge_id: str,
    form_data: WorkspaceLoopSyncForm,
    request: Request,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    try:
        return await _sync_note_to_knowledge(
            request,
            id,
            knowledge_id,
            bool(form_data.force),
            user,
            db,
            confirm_copy=bool(form_data.confirm_copy),
        )
    except HTTPException as exc:
        await _record_sync_failure(id, knowledge_id, user, exc, db)
        raise


@router.delete('/{id}/knowledge/{knowledge_id}/snapshot')
async def delete_note_knowledge_snapshot(
    id: str,
    knowledge_id: str,
    remove_file: bool = False,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    await check_notes_access(user, db=db)
    note = await _load_note(id, user, db, 'write')
    row = await db.get(NoteTable, note.id)
    meta = dict(row.meta or {}) if row else {}
    mappings = dict(meta.get('note_knowledge') or {}) if isinstance(meta.get('note_knowledge'), dict) else {}
    snapshot = mappings.pop(knowledge_id, None)
    file_id = snapshot.get('file_id') if isinstance(snapshot, dict) else None
    meta['note_knowledge'] = mappings

    # Also clear legacy recording snapshot mappings so a removed base does not
    # reappear through the old recording namespace.
    recording = dict(meta.get('recording_knowledge') or {}) if isinstance(meta.get('recording_knowledge'), dict) else {}
    legacy_file_id = recording.pop(knowledge_id, None)
    if isinstance(legacy_file_id, dict):
        legacy_file_id = legacy_file_id.get('file_id')
    if not file_id and isinstance(legacy_file_id, str):
        file_id = legacy_file_id
    meta['recording_knowledge'] = recording
    recording_sync = (
        dict(meta.get('recording_knowledge_sync') or {})
        if isinstance(meta.get('recording_knowledge_sync'), dict)
        else {}
    )
    recording_sync.pop(knowledge_id, None)
    meta['recording_knowledge_sync'] = recording_sync
    audit = dict(meta.get('note_knowledge_audit') or {}) if isinstance(meta.get('note_knowledge_audit'), dict) else {}
    audit.pop(knowledge_id, None)
    meta['note_knowledge_audit'] = audit

    if remove_file and file_id:
        knowledge = await Knowledges.get_knowledge_by_id(knowledge_id, db=db)
        if knowledge and is_external_knowledge(knowledge):
            raise structured_loop_error(
                'external_knowledge_read_only',
                'cleanup',
                'External knowledge bases are read-only.',
                False,
                status_code=400,
            )

    if row:
        await db.execute(
            update(NoteTable).where(NoteTable.id == note.id).values(meta=meta, updated_at=int(time.time_ns()))
        )
        await db.commit()

    removed_file = False
    if remove_file and file_id:
        knowledge = await Knowledges.get_knowledge_by_id(knowledge_id, db=db)
        if knowledge and await _knowledge_access(knowledge, user, 'write', db):
            removed_file = bool(
                await Knowledges.remove_file_from_knowledge_by_id(knowledge_id=knowledge_id, file_id=file_id, db=db)
            )
            try:
                await ASYNC_VECTOR_DB_CLIENT.delete(collection_name=knowledge_id, filter={'file_id': file_id})
            except Exception as exc:
                log.debug('Could not delete vectors for removed snapshot %s: %s', file_id, exc)
    return {
        'ok': True,
        'removed_mapping': True,
        'removed_file': removed_file,
        'file_id': file_id,
    }


@router.post('/from-chat')
async def create_note_from_chat(
    form_data: NoteFromChatForm,
    request: Request,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    await check_notes_access(user, db=db)
    chat = await Chats.get_accessible_chat_by_id(form_data.chat_id, user, db=db, permission='read')
    content = extract_chat_message_content(chat, form_data.message_id) if chat else ''
    if not content:
        raise structured_loop_error(
            'message_not_found', 'preflight', 'Chat message not found or empty.', False, status_code=404
        )
    title = (
        (form_data.title or '').strip() or content.strip().splitlines()[0][:80] or f'Chat {form_data.message_id[:8]}'
    )
    note = await Notes.insert_new_note(
        user.id,
        NoteForm(
            title=title,
            data={'content': {'md': content}},
            meta={
                'source': 'chat',
                'source_chat_id': form_data.chat_id,
                'source_message_id': form_data.message_id,
            },
        ),
        db=db,
    )
    if not note:
        raise structured_loop_error('note_create_failed', 'metadata', 'Could not create note.', True, status_code=500)

    snapshot = None
    if form_data.knowledge_id:
        try:
            snapshot = await _sync_note_to_knowledge(request, note.id, form_data.knowledge_id, True, user, db)
        except HTTPException as exc:
            await _record_sync_failure(note.id, form_data.knowledge_id, user, exc, db)
            snapshot = {
                'ok': False,
                'state': 'failed',
                'note_id': note.id,
                'knowledge_id': form_data.knowledge_id,
                'error': exc.detail,
            }
    return {'note': note.model_dump(), 'snapshot': snapshot}
