"""Knowledge document APIs shared by the web editor and MCP tools."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response, status
from open_webui.constants import ERROR_MESSAGES
from open_webui.internal.db import get_async_session
from open_webui.models.access_grants import AccessGrants
from open_webui.models.files import Files
from open_webui.models.index_jobs import Item, Job
from open_webui.models.knowledge import Knowledge, KnowledgeFile, Knowledges
from open_webui.utils import document_library as documents
from open_webui.utils.access_control.files import can_access_file_row
from open_webui.utils.auth import get_verified_user
from open_webui.utils.resource_visibility import visible
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter()


class DocumentUpdateForm(BaseModel):
    content: str
    expected_version: str = Field(min_length=1, max_length=512)
    request_id: str = Field(min_length=1, max_length=200)


async def _get_knowledge_or_404(knowledge_id: str, db: AsyncSession):
    knowledge = await Knowledges.get_knowledge_by_id(knowledge_id, db=db)
    if knowledge and not await db.scalar(
        select(Knowledge.id).where(Knowledge.id == knowledge_id, visible('knowledge', Knowledge.id))
    ):
        knowledge = None
    if not knowledge:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)
    if (knowledge.meta or {}).get('source') == 'external':
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='External knowledge bases are read-only.')
    return knowledge


async def _check_knowledge_access(knowledge, user, permission: str, db: AsyncSession) -> None:
    if user.role == 'admin' or knowledge.user_id == user.id:
        return
    allowed = await AccessGrants.has_access(
        user_id=user.id,
        resource_type='knowledge',
        resource_id=knowledge.id,
        permission=permission,
        db=db,
    )
    if not allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=ERROR_MESSAGES.ACCESS_PROHIBITED)


async def _get_linked_file_or_404(
    knowledge_id: str,
    file_id: str,
    user,
    permission: str,
    db: AsyncSession,
):
    link_id = await db.scalar(
        select(KnowledgeFile.id).where(
            KnowledgeFile.knowledge_id == knowledge_id,
            KnowledgeFile.file_id == file_id,
            visible('knowledge_file', KnowledgeFile.id),
            or_(KnowledgeFile.directory_id.is_(None), visible('knowledge_directory', KnowledgeFile.directory_id)),
        )
    )
    if not link_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)
    file = await Files.get_file_by_id(file_id, db=db)
    if file is None or await documents.is_file_blocked(db, file_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)
    if not await can_access_file_row(file, user, permission, db=db):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=ERROR_MESSAGES.ACCESS_PROHIBITED)
    return file


def _mark_no_store(response: Response) -> None:
    response.headers['Cache-Control'] = 'private, no-store'


@router.get('/{knowledge_id}/documents/health')
async def get_documents_health(
    knowledge_id: str,
    response: Response,
    request: Request,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await _get_knowledge_or_404(knowledge_id, db)
    await _check_knowledge_access(knowledge, user, 'read', db)
    _mark_no_store(response)
    return await documents.health_report(
        db,
        knowledge=knowledge,
        user=user,
        request=request,
        limit=limit,
        offset=offset,
    )


@router.get('/{knowledge_id}/documents/{file_id}/versions')
async def get_document_versions(
    knowledge_id: str,
    file_id: str,
    response: Response,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await _get_knowledge_or_404(knowledge_id, db)
    await _check_knowledge_access(knowledge, user, 'read', db)
    file = await _get_linked_file_or_404(knowledge_id, file_id, user, 'read', db)
    _mark_no_store(response)
    return await documents.list_versions(db, file=file, knowledge_id=knowledge.id)


@router.get('/{knowledge_id}/documents/{file_id}/versions/{version}')
async def get_document_version(
    knowledge_id: str,
    file_id: str,
    version: str,
    response: Response,
    request: Request,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await _get_knowledge_or_404(knowledge_id, db)
    await _check_knowledge_access(knowledge, user, 'read', db)
    file = await _get_linked_file_or_404(knowledge_id, file_id, user, 'read', db)
    _mark_no_store(response)
    return await documents.build_document_response(
        db,
        file=file,
        knowledge_id=knowledge.id,
        user=user,
        request=request,
        version=version,
    )


@router.get('/{knowledge_id}/documents/{file_id}')
async def get_document(
    knowledge_id: str,
    file_id: str,
    response: Response,
    request: Request,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await _get_knowledge_or_404(knowledge_id, db)
    await _check_knowledge_access(knowledge, user, 'read', db)
    file = await _get_linked_file_or_404(knowledge_id, file_id, user, 'read', db)
    _mark_no_store(response)
    return await documents.build_document_response(
        db,
        file=file,
        knowledge_id=knowledge.id,
        user=user,
        request=request,
    )


@router.put('/{knowledge_id}/documents/{file_id}')
async def put_document(
    knowledge_id: str,
    file_id: str,
    form_data: DocumentUpdateForm,
    response: Response,
    request: Request,
    background_tasks: BackgroundTasks,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await _get_knowledge_or_404(knowledge_id, db)
    await _check_knowledge_access(knowledge, user, 'write', db)
    file = await _get_linked_file_or_404(knowledge_id, file_id, user, 'write', db)
    _mark_no_store(response)
    return await documents.update_document(
        db,
        knowledge=knowledge,
        file=file,
        user=user,
        content=form_data.content,
        expected_version=form_data.expected_version,
        request_id=form_data.request_id,
        request=request,
        background_tasks=background_tasks,
    )


class ReindexFiles(BaseModel):
    model_config = {'extra': 'forbid', 'strict': True}
    file_ids: list[str] = Field(min_length=1)

    def selection(self):
        if not all(i.strip() for i in self.file_ids):
            raise HTTPException(422, 'Empty file identifier')
        return sorted(set(self.file_ids))


class ReindexAll(BaseModel):
    model_config = {'extra': 'forbid', 'strict': True}
    all_files: bool

    def selection(self):
        if not self.all_files:
            raise HTTPException(422, 'Explicit all_files=true required')
        return None


class JobProgress(BaseModel):
    job_id: str
    knowledge_id: str
    status: Literal['queued', 'running', 'completed', 'failed']
    total: int
    completed: int
    failed: int


class IndexStatus(BaseModel):
    file_id: str
    knowledge_id: str
    # MCP task lifecycle. Keep this separate from the legacy business index_state.
    status: Literal['queued', 'running', 'completed', 'failed'] | None
    # Legacy document-generation state retained for older clients.
    index_state: Literal['pending', 'completed', 'failed', 'unknown']


@router.post('/{knowledge_id}/reindex-jobs', status_code=202, response_model=JobProgress)
async def start_reindex(
    knowledge_id: str,
    body: ReindexFiles | ReindexAll,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    from open_webui.utils.index_jobs import submit

    return await submit(db, user, knowledge_id, body.selection())


@router.get('/{knowledge_id}/reindex-jobs/{job_id}', response_model=JobProgress)
async def reindex_progress(
    knowledge_id: str,
    job_id: str,
    response: Response,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    from open_webui.models.index_jobs import Job
    from open_webui.utils.index_jobs import authorize

    _mark_no_store(response)
    await authorize(db, user, knowledge_id)
    job = await db.scalar(
        select(Job).where(Job.job_id == job_id, Job.user_id == user.id, Job.knowledge_id == knowledge_id)
    )
    if not job:
        raise HTTPException(404, 'Job not found')
    return job.public()


@router.get('/{knowledge_id}/files/{file_id}/index-status', response_model=IndexStatus)
async def index_status(
    knowledge_id: str,
    file_id: str,
    response: Response,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    from open_webui.utils.index_jobs import targets

    _mark_no_store(response)
    versions = await targets(db, user, knowledge_id, [file_id], 'read')
    task_status = await db.scalar(
        select(Job.status)
        .join(Item, Item.job_id == Job.job_id)
        .where(
            Job.knowledge_id == knowledge_id,
            Item.file_id == file_id,
            Item.version == versions[file_id],
            Job.status.in_(('queued', 'running')),
        )
        .order_by(Job.created.desc(), Job.job_id.desc())
        .limit(1)
    )
    pair = (knowledge_id, file_id)
    states = await documents.index_states(db, [pair])
    if pair not in states:
        raise HTTPException(404, 'File not found')
    index_state = states[pair]
    # finish() removes the item when publishing the per-file result.
    if task_status is None and index_state in {'completed', 'failed'}:
        task_status = index_state
    return {
        'file_id': file_id,
        'knowledge_id': knowledge_id,
        'status': task_status,
        'index_state': index_state,
    }
