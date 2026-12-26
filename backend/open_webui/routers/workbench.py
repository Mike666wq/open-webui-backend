"""Aggregated, single-source-of-truth Workbench API router.

Mounted unconditionally at ``/api/v1/workbench`` so it works in both minimal and
full deployments without modifying any existing MCP-facing API contracts.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from open_webui.config import BYPASS_ADMIN_ACCESS_CONTROL
from open_webui.constants import ERROR_MESSAGES
from open_webui.env import MINIMAL_IMAGE
from open_webui.internal.db import get_async_session
from open_webui.models.config import Config
from open_webui.models.groups import Groups
from open_webui.models.knowledge import Knowledges
from open_webui.models.notes import Notes
from open_webui.models.provider_connections import ProviderConnection
from open_webui.models.recordings import Recording
from open_webui.models.resources import ResourceEntry
from open_webui.models.tags import Tags
from open_webui.models.users import User, Users
from open_webui.routers.notes import check_notes_access, has_note_access, has_public_write_access_grant
from open_webui.routers.services import rebuild_embedding_state, serialize_config
from open_webui.routers.workspace_loop import _note_links_readiness
from open_webui.utils import recordings as recording_service
from open_webui.utils import service_dispatch
from open_webui.utils.auth import get_admin_user, get_verified_user
from open_webui.utils.media_assignment import PURPOSE_ORDER, assignment_state
from open_webui.utils.providers import public_connection
from open_webui.utils.workbench import (
    RETRIEVAL_CONFIG_KEYS,
    TRANSCRIPTION_CONFIG_KEYS,
    build_overview_payload,
    build_settings_summary,
    strip_markdown_excerpt,
    validate_retrieval_patch,
    validate_transcription_patch,
)
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)
router = APIRouter()


class RetrievalPatchForm(BaseModel):
    model_config = ConfigDict(extra='ignore')

    engine: str | None = None
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    clear_api_key: bool | None = None
    batch_size: int | None = None
    concurrent_requests: int | None = None
    async_embedding: bool | None = None
    top_k: int | None = None
    top_k_reranker: int | None = None
    hybrid_search: bool | None = None
    relevance_threshold: float | None = None
    hybrid_bm25_weight: float | None = None
    reranking_engine: str | None = None
    reranking_model: str | None = None
    external_reranker_url: str | None = None
    external_reranker_api_key: str | None = None
    chunk_size: int | None = None
    chunk_overlap: int | None = None
    markdown_header_splitter: bool | None = None


class TranscriptionPatchForm(BaseModel):
    model_config = ConfigDict(extra='ignore')

    engine: str | None = None
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    clear_api_key: bool | None = None
    whisper_model: str | None = None
    max_size_mb: int | None = None
    max_duration_seconds: int | None = None
    response_format: str | None = None


async def _load_notes_for_overview(user, db: AsyncSession) -> tuple[list[dict[str, Any]], int]:
    try:
        await check_notes_access(user, db=db)
    except HTTPException:
        return [], 0

    all_notes = await Notes.get_notes_by_user_id(user.id, 'read', skip=None, limit=None, db=db)
    pinned_ids = await Notes.get_pinned_note_ids(user.id, db=db)
    tags_by_note = (
        await Tags.get_tags_by_resources('note', [note.id for note in all_notes], db=db)
        if all_notes
        else {}
    )
    serialized: list[dict[str, Any]] = []
    for note in all_notes or []:
        content_md = ''
        if isinstance(note.data, dict):
            content_obj = note.data.get('content')
            if isinstance(content_obj, dict):
                content_md = str(content_obj.get('md') or '')
            elif isinstance(content_obj, str):
                content_md = content_obj
        note_tags = tags_by_note.get(note.id) or []
        serialized.append(
            {
                'id': note.id,
                'title': note.title,
                'excerpt': strip_markdown_excerpt(content_md, 180),
                'is_pinned': note.id in pinned_ids,
                'updated_at': note.updated_at,
                'created_at': note.created_at,
                'tags': [{'id': t['id'], 'name': t['name']} for t in note_tags],
            }
        )
    return serialized, len(serialized)


async def _load_knowledge_for_overview(user, db: AsyncSession) -> tuple[list[dict[str, Any]], int]:
    filter_params: dict[str, Any] = {}
    groups = await Groups.get_groups_by_member_id(user.id, db=db, include_inherited=True)
    if user.role != 'admin' or not BYPASS_ADMIN_ACCESS_CONTROL:
        if groups:
            filter_params['group_ids'] = [g.id for g in groups]
        filter_params['user_id'] = user.id

    result = await Knowledges.search_knowledge_bases(user.id, filter=filter_params, skip=0, limit=50, db=db)
    items: list[dict[str, Any]] = []
    for kb in result.items:
        dumped = kb.model_dump()
        items.append(
            {
                'id': dumped.get('id'),
                'name': dumped.get('name'),
                'description': dumped.get('description') or '',
                'updated_at': dumped.get('updated_at'),
                'created_at': dumped.get('created_at'),
                'meta': dumped.get('meta') or {},
            }
        )
    return items, int(result.total)


async def _load_recordings_for_overview(user, db: AsyncSession) -> tuple[list[dict[str, Any]], int]:
    rows = (
        await db.scalars(
            select(Recording)
            .where(Recording.user_id == user.id)
            .order_by(Recording.created_at.desc(), Recording.id)
            .limit(50)
        )
    ).all()
    total = int(
        (await db.scalar(select(func.count()).select_from(Recording).where(Recording.user_id == user.id))) or 0
    )
    return [recording_service.public(row, detail=False) for row in rows], total


async def _load_recycle_count(user, db: AsyncSession) -> int:
    count = await db.scalar(
        select(func.count())
        .select_from(ResourceEntry)
        .where(
            ResourceEntry.user_id == user.id,
            ResourceEntry.state.in_(('recycled', 'purging', 'paused', 'legacy')),
        )
    )
    return int(count or 0)


async def _load_media_assignments(db: AsyncSession) -> list[dict[str, Any]]:
    return [await assignment_state(purpose, db) for purpose in PURPOSE_ORDER]


async def _load_public_providers(db: AsyncSession) -> list[dict[str, Any]]:
    connections = (
        await db.scalars(
            select(ProviderConnection)
            .where(ProviderConnection.is_active.is_(True))
            .order_by(ProviderConnection.name)
        )
    ).all()
    return [await public_connection(conn, db) for conn in connections]


@router.get('/overview')
async def get_workbench_overview(
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    notes, total_notes = await _load_notes_for_overview(user, db)
    knowledge_bases, total_kb = await _load_knowledge_for_overview(user, db)
    recordings, total_recordings = await _load_recordings_for_overview(user, db)
    recycle_count = await _load_recycle_count(user, db)

    services_status: dict[str, Any] | None = None
    if user.role == 'admin':
        try:
            # The optional health badges should not delay the reading list during a service outage.
            services_status = await asyncio.wait_for(service_dispatch.get_dispatch_status(), timeout=1.5)
        except asyncio.TimeoutError:
            log.debug('Omitting slow service status from workbench overview')
        except Exception as exc:  # pragma: no cover - defensive status degradation
            log.warning('Workbench overview failed to load service status: %s', exc)
            services_status = None

    return build_overview_payload(
        notes=notes,
        knowledge_bases=knowledge_bases,
        recordings=recordings,
        recycle_count=recycle_count,
        services_status=services_status,
        user_info={'id': user.id, 'name': user.name, 'role': user.role},
        minimal_mode=MINIMAL_IMAGE,
        total_notes=total_notes,
        total_knowledge=total_kb,
        total_recordings=total_recordings,
    )


@router.get('/notes/{note_id}')
async def get_workbench_note_detail(
    note_id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    await check_notes_access(user, db=db)

    note = await Notes.get_note_by_id(note_id, db=db)
    if not note:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)

    if user.role != 'admin' and not await has_note_access(user.id, note, 'read', db):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=ERROR_MESSAGES.DEFAULT())

    write_access = (
        user.role == 'admin'
        or await has_note_access(user.id, note, 'write', db)
        or has_public_write_access_grant(note.access_grants)
    )
    pinned_ids = await Notes.get_pinned_note_ids(user.id, db=db)
    tags = await Tags.get_tags_by_resource('note', note_id, db=db)

    try:
        links = await _note_links_readiness(note_id, user, db)
    except HTTPException:
        links = {'links': []}

    return {
        'note': {**note.model_dump(), 'is_pinned': note.id in pinned_ids, 'write_access': write_access},
        'tags': [{'id': t.id, 'name': t.name} for t in tags],
        'linked_knowledge': links,
    }


@router.get('/settings')
async def get_workbench_settings(
    user=Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    retrieval_cfg = await Config.get_many(*RETRIEVAL_CONFIG_KEYS)
    transcription_cfg = await Config.get_many(*TRANSCRIPTION_CONFIG_KEYS)
    service_config = await serialize_config()
    try:
        service_status = await service_dispatch.get_dispatch_status()
    except Exception as exc:  # pragma: no cover - defensive status degradation
        log.warning('Workbench settings failed to load service status: %s', exc)
        service_status = None
    media_assignments = await _load_media_assignments(db)
    providers = await _load_public_providers(db)

    return build_settings_summary(
        retrieval_cfg=retrieval_cfg,
        transcription_cfg=transcription_cfg,
        service_config=service_config,
        service_status=service_status,
        media_assignments=media_assignments,
        providers=providers,
    )


@router.put('/settings/retrieval')
async def update_workbench_retrieval_settings(
    request: Request,
    form: RetrievalPatchForm,
    user=Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    updates, errors = validate_retrieval_patch(form.model_dump(exclude_unset=True))
    if errors:
        raise HTTPException(status_code=400, detail='；'.join(errors))
    if updates:
        await Config.upsert(updates)
        service_dispatch.invalidate_cache()
        await rebuild_embedding_state(request)

    retrieval_cfg = await Config.get_many(*RETRIEVAL_CONFIG_KEYS)
    media_assignments = await _load_media_assignments(db)
    return build_settings_summary(
        retrieval_cfg=retrieval_cfg,
        transcription_cfg={},
        service_config=None,
        service_status=None,
        media_assignments=media_assignments,
        providers=None,
    )['retrieval']


@router.put('/settings/transcription')
async def update_workbench_transcription_settings(
    form: TranscriptionPatchForm,
    user=Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    updates, errors = validate_transcription_patch(form.model_dump(exclude_unset=True))
    if errors:
        raise HTTPException(status_code=400, detail='；'.join(errors))
    if updates:
        await Config.upsert(updates)
        service_dispatch.invalidate_cache()

    transcription_cfg = await Config.get_many(*TRANSCRIPTION_CONFIG_KEYS)
    media_assignments = await _load_media_assignments(db)
    return build_settings_summary(
        retrieval_cfg={},
        transcription_cfg=transcription_cfg,
        service_config=None,
        service_status=None,
        media_assignments=media_assignments,
        providers=None,
    )['transcription']


@router.get('/users/summary')
async def get_workbench_users_summary(
    user=Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    role_rows = (await db.execute(select(User.role, func.count()).group_by(User.role))).all()
    counts = {'admin': 0, 'user': 0, 'pending': 0}
    for role, cnt in role_rows:
        counts[str(role)] = int(cnt)

    users_res = await Users.get_users(skip=0, limit=200, db=db)
    return {
        'counts': counts,
        'total': sum(counts.values()),
        'users': [
            {
                'id': u.id,
                'name': u.name,
                'email': u.email,
                'role': u.role,
                'created_at': u.created_at,
                'last_active_at': u.last_active_at,
            }
            for u in users_res.get('users', [])
        ],
    }
