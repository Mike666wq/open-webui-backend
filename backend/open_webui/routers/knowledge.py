from __future__ import annotations

import asyncio
import io
import logging
import re
import time
import uuid
import zipfile
from typing import List, Optional
from urllib.parse import quote, unquote

from fastapi import BackgroundTasks, APIRouter, Depends, File as FastAPIFile, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from open_webui.config import (
    BYPASS_ADMIN_ACCESS_CONTROL,
    ENABLE_KNOWLEDGE_FILE_RETENTION,
)
from open_webui.constants import ERROR_MESSAGES
from open_webui.events import EVENTS, publish_event
from open_webui.internal.db import get_async_session
from open_webui.models.access_grants import AccessGrants
from open_webui.models.config import Config
from open_webui.models.files import File, FileMetadataResponse, FileModel, FileModelResponse, Files
from open_webui.models.groups import Groups
from open_webui.models.knowledge import (
    KNOWLEDGE_SORTABLE_FIELDS,
    KnowledgeDirectoryForm,
    KnowledgeDirectoryModel,
    KnowledgeFileListResponse,
    KnowledgeForm,
    KnowledgeResponse,
    Knowledges,
    KnowledgeUserResponse,
)
from open_webui.models.models import ModelForm, Models
from open_webui.retrieval.external import (
    get_vector_store_ids,
    is_virtual_knowledge_id,
    list_openai_vector_stores,
    retrieve_external_knowledge,
    retrieve_external_knowledge_for_connection,
)
from open_webui.retrieval.utils import is_media_content_type
from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT
from open_webui.routers.retrieval import (
    BatchProcessFilesForm,
    ProcessFileForm,
    index_file,
    process_file,
    process_files_batch,
    trusted_knowledge_import,
)
from open_webui.storage.provider import Storage
from open_webui.utils.access_control import filter_allowed_access_grants, has_permission
from open_webui.utils.access_control.files import can_access_file_row, has_access_to_file
from open_webui.utils.auth import get_admin_user, get_verified_user
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.knowledge_import_lifecycle import has_managed_marker, validate_managed_file
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import Field
from fastapi.responses import Response
from open_webui.utils.auth import get_verified_user_by_id
from open_webui.utils.access_control import validate_access_grants

log = logging.getLogger(__name__)

router = APIRouter()

# getKnowledgeBases

PAGE_ITEM_COUNT = 30


############################
# Knowledge Base Embedding

# Knowledge that sits unread serves no one. Let what is
# stored here find the ones who need it.
KNOWLEDGE_BASES_COLLECTION = 'knowledge-bases'


async def embed_knowledge_base_metadata(
    request: Request,
    knowledge_base_id: str,
    name: str,
    description: str,
) -> bool:
    """Generate and store embedding for knowledge base."""
    try:
        content = f'{name}\n\n{description}' if description else name
        embedding = await request.app.state.EMBEDDING_FUNCTION(
            content, prefix=await Config.get('rag.embedding_content_prefix')
        )
        await ASYNC_VECTOR_DB_CLIENT.upsert(
            collection_name=KNOWLEDGE_BASES_COLLECTION,
            items=[
                {
                    'id': knowledge_base_id,
                    'text': content,
                    'vector': embedding,
                    'metadata': {
                        'knowledge_base_id': knowledge_base_id,
                    },
                }
            ],
        )
        return True
    except Exception as e:
        log.error(f'Failed to embed knowledge base {knowledge_base_id}: {e}')
        return False


async def remove_knowledge_base_metadata_embedding(knowledge_base_id: str) -> bool:
    """Remove knowledge base embedding."""
    try:
        await ASYNC_VECTOR_DB_CLIENT.delete(
            collection_name=KNOWLEDGE_BASES_COLLECTION,
            ids=[knowledge_base_id],
        )
        return True
    except Exception as e:
        log.debug('Failed to remove embedding for %s: %s', knowledge_base_id, e)
        return False


class KnowledgeAccessResponse(KnowledgeUserResponse):
    write_access: bool | None = False


class KnowledgeAccessListResponse(BaseModel):
    items: list[KnowledgeAccessResponse]
    total: int


def is_external_knowledge(knowledge) -> bool:
    return (knowledge.meta or {}).get('source') == 'external'


def external_knowledge_error():
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail='External knowledge bases are read-only.',
    )


async def _verify_directory_in_knowledge(
    id: str,
    directory_id: str | None,
    db: AsyncSession,
    detail: str = ERROR_MESSAGES.NOT_FOUND,
):
    """Verify a caller-supplied directory belongs to the knowledge base in the URL. Unset means the root level."""
    if not directory_id:
        return None

    directory = await Knowledges.get_directory_by_id(directory_id, db=db)
    if not directory or directory.knowledge_id != id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=detail,
        )


@router.get('/', response_model=KnowledgeAccessListResponse)
async def get_knowledge_bases(
    page: int | None = 1,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    page = max(page, 1)
    limit = PAGE_ITEM_COUNT
    skip = (page - 1) * limit

    filter = {}
    groups = await Groups.get_groups_by_member_id(user.id, db=db, include_inherited=True)
    user_group_ids = {group.id for group in groups}

    if not user.role == 'admin' or not BYPASS_ADMIN_ACCESS_CONTROL:
        if groups:
            filter['group_ids'] = [group.id for group in groups]

        filter['user_id'] = user.id

    result = await Knowledges.search_knowledge_bases(user.id, filter=filter, skip=skip, limit=limit, db=db)

    # Batch-fetch writable knowledge IDs in a single query instead of N has_access calls
    knowledge_base_ids = [knowledge_base.id for knowledge_base in result.items]
    writable_knowledge_base_ids = await AccessGrants.get_accessible_resource_ids(
        user_id=user.id,
        resource_type='knowledge',
        resource_ids=knowledge_base_ids,
        permission='write',
        user_group_ids=user_group_ids,
        db=db,
    )

    return KnowledgeAccessListResponse(
        items=[
            KnowledgeAccessResponse(
                **knowledge_base.model_dump(),
                write_access=(
                    user.id == knowledge_base.user_id
                    or (user.role == 'admin' and BYPASS_ADMIN_ACCESS_CONTROL)
                    or knowledge_base.id in writable_knowledge_base_ids
                ),
            )
            for knowledge_base in result.items
        ],
        total=result.total,
    )


@router.get('/search', response_model=KnowledgeAccessListResponse)
async def search_knowledge_bases(
    query: str | None = None,
    view_option: str | None = None,
    source: str | None = None,
    page: int | None = 1,
    order_by: str | None = None,
    direction: str | None = None,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    page = max(page, 1)
    limit = PAGE_ITEM_COUNT
    skip = (page - 1) * limit

    filter = {}
    if query:
        filter['query'] = query
    if view_option:
        filter['view_option'] = view_option
    if source in {'local', 'external'}:
        filter['source'] = source
    if order_by in KNOWLEDGE_SORTABLE_FIELDS:
        filter['order_by'] = order_by
    if direction in {'asc', 'desc'}:
        filter['direction'] = direction

    groups = await Groups.get_groups_by_member_id(user.id, db=db, include_inherited=True)
    user_group_ids = {group.id for group in groups}

    if not user.role == 'admin' or not BYPASS_ADMIN_ACCESS_CONTROL:
        if groups:
            filter['group_ids'] = [group.id for group in groups]

        filter['user_id'] = user.id

    result = await Knowledges.search_knowledge_bases(user.id, filter=filter, skip=skip, limit=limit, db=db)

    # Batch-fetch writable knowledge IDs in a single query instead of N has_access calls
    knowledge_base_ids = [knowledge_base.id for knowledge_base in result.items]
    writable_knowledge_base_ids = await AccessGrants.get_accessible_resource_ids(
        user_id=user.id,
        resource_type='knowledge',
        resource_ids=knowledge_base_ids,
        permission='write',
        user_group_ids=user_group_ids,
        db=db,
    )

    return KnowledgeAccessListResponse(
        items=[
            KnowledgeAccessResponse(
                **knowledge_base.model_dump(),
                write_access=(
                    user.id == knowledge_base.user_id
                    or (user.role == 'admin' and BYPASS_ADMIN_ACCESS_CONTROL)
                    or knowledge_base.id in writable_knowledge_base_ids
                ),
            )
            for knowledge_base in result.items
        ],
        total=result.total,
    )


@router.get('/search/files', response_model=KnowledgeFileListResponse)
async def search_knowledge_files(
    query: str | None = None,
    include_content: bool = Query(False, description='Include file content in search (expensive).'),
    page: int | None = 1,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    page = max(page, 1)
    limit = PAGE_ITEM_COUNT
    skip = (page - 1) * limit

    filter = {}
    if query:
        filter['query'] = query
    if include_content:
        filter['include_content'] = True

    groups = await Groups.get_groups_by_member_id(user.id, db=db, include_inherited=True)
    if groups:
        filter['group_ids'] = [group.id for group in groups]

    filter['user_id'] = user.id

    return await Knowledges.search_knowledge_files(filter=filter, skip=skip, limit=limit, db=db)


# Create New Knowledge


@router.post('/create', response_model=KnowledgeResponse | None)
async def create_new_knowledge(
    request: Request,
    form_data: KnowledgeForm,
    user=Depends(get_verified_user),
):
    # Let DB helpers own short-lived sessions so remote calls and streams do not hold pool connections.
    if user.role != 'admin' and not await has_permission(
        user.id, 'workspace.knowledge', await Config.get('user.permissions')
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=ERROR_MESSAGES.UNAUTHORIZED,
        )

    form_data.access_grants = await filter_allowed_access_grants(
        await Config.get('user.permissions'),
        user.id,
        user.role,
        form_data.access_grants,
        resource_type='knowledge',
    )

    knowledge = await Knowledges.insert_new_knowledge(user.id, form_data)

    if knowledge:
        # Embed knowledge base for semantic search
        await embed_knowledge_base_metadata(
            request,
            knowledge.id,
            knowledge.name,
            knowledge.description,
        )
        await publish_event(
            request,
            EVENTS.KNOWLEDGE_CREATED,
            actor=user,
            subject_id=knowledge.id,
            data={'name': knowledge.name},
        )
        return knowledge
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.FILE_EXISTS,
        )


# Reindex Knowledge Files


@router.post('/reindex', response_model=bool)
async def reindex_knowledge_files(
    request: Request,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    if user.role != 'admin':
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=ERROR_MESSAGES.UNAUTHORIZED,
        )

    knowledge_bases = await Knowledges.get_knowledge_bases(db=db)
    knowledge_base_files = [
        (knowledge_base, await Knowledges.get_files_by_id(knowledge_base.id, db=db))
        for knowledge_base in knowledge_bases
    ]
    total_files = sum(len(files) for _, files in knowledge_base_files)
    processed_files = 0
    failed_files = []
    extracted_file_ids = set()
    start_time = time.monotonic()

    log.info('Starting reindexing for %s knowledge bases (%s files)', len(knowledge_bases), total_files)

    for kb_idx, (knowledge_base, files) in enumerate(knowledge_base_files, start=1):
        try:
            try:
                if await ASYNC_VECTOR_DB_CLIENT.has_collection(collection_name=knowledge_base.id):
                    await ASYNC_VECTOR_DB_CLIENT.delete_collection(collection_name=knowledge_base.id)
            except Exception as e:
                log.error(f'Error deleting collection {knowledge_base.id}: {str(e)}')
                continue  # Skip, don't raise

            for file in files:
                processed_files += 1
                eta = ''
                if processed_files > 1:
                    elapsed = time.monotonic() - start_time
                    remaining_files = total_files - processed_files + 1
                    eta = f', ETA: {round(elapsed / (processed_files - 1) * remaining_files)}s'

                log.info(
                    'Reindexing knowledge base %s/%s file %s/%s%s: %s',
                    kb_idx,
                    len(knowledge_bases),
                    processed_files,
                    total_files,
                    eta,
                    file.filename,
                )

                try:
                    if file.id not in extracted_file_ids:
                        extracted_file_ids.add(file.id)
                        file_collection = f'file-{file.id}'
                        if await ASYNC_VECTOR_DB_CLIENT.has_collection(collection_name=file_collection):
                            await ASYNC_VECTOR_DB_CLIENT.delete_collection(collection_name=file_collection)

                        # PDF page numbers only come from extraction; media keeps its stored content.
                        if file.path and not await is_media_content_type(file.meta.get('content_type')):
                            try:
                                await index_file(request, ProcessFileForm(file_id=file.id), user, db)
                            except Exception as e:
                                log.warning(
                                    'Error re-extracting file %s (ID: %s), using stored content: %s',
                                    file.filename,
                                    file.id,
                                    e,
                                )
                                from open_webui.utils.document_library import is_document_managed

                                if not await is_document_managed(file.id, db=db):
                                    await Files.update_file_data_by_id(
                                        file.id, {'content': file.data.get('content')}, db=db
                                    )
                                if await ASYNC_VECTOR_DB_CLIENT.has_collection(collection_name=file_collection):
                                    await ASYNC_VECTOR_DB_CLIENT.delete_collection(collection_name=file_collection)

                    await process_file(
                        request,
                        ProcessFileForm(file_id=file.id, collection_name=knowledge_base.id),
                        user=user,
                        db=db,
                    )
                except Exception as e:
                    log.error(f'Error processing file {file.filename} (ID: {file.id}): {str(e)}')
                    failed_files.append({'file_id': file.id, 'error': str(e)})
                    continue

        except Exception as e:
            log.error(f'Error processing knowledge base {knowledge_base.id}: {str(e)}')
            # Don't raise, just continue
            continue

    if failed_files:
        log.warning(f'Failed to process {len(failed_files)} files')
        for failed in failed_files:
            log.warning(f'File ID: {failed["file_id"]}, Error: {failed["error"]}')

    log.info('Reindexing completed in %ss.', round(time.monotonic() - start_time))
    await publish_event(
        request,
        EVENTS.KNOWLEDGE_REINDEXED,
        actor=user,
        subject_id='all',
        data={'count': len(knowledge_bases)},
    )
    return True


# Reindex Knowledge Bases


@router.post('/metadata/reindex', response_model=dict)
async def reindex_knowledge_base_metadata_embeddings(
    request: Request,
    user=Depends(get_admin_user),
):
    """Batch embed all existing knowledge bases. Admin only.

    NOTE: We intentionally do NOT use Depends(get_async_session) here.
    This endpoint loops through ALL knowledge bases and calls embed_knowledge_base_metadata()
    for each one, making N external embedding API calls. Holding a session during
    this entire operation would exhaust the connection pool.
    """
    knowledge_bases = await Knowledges.get_knowledge_bases()
    log.info('Reindexing embeddings for %s knowledge bases', len(knowledge_bases))
    try:
        await ASYNC_VECTOR_DB_CLIENT.delete_collection(collection_name=KNOWLEDGE_BASES_COLLECTION)
    except Exception as e:
        log.debug(e)

    success_count = 0
    for kb in knowledge_bases:
        if await embed_knowledge_base_metadata(request, kb.id, kb.name, kb.description):
            success_count += 1

    log.info('Embedding reindex complete: %s/%s', success_count, len(knowledge_bases))
    return {'total': len(knowledge_bases), 'success': success_count}


# External Knowledge Sources


class ExternalKnowledgeSourceForm(BaseModel):
    type: str = 'collection'
    name: str
    config: Optional[dict] = None


class ExternalKnowledgeCreateForm(BaseModel):
    name: str
    description: str = ''
    connection_id: str
    source: ExternalKnowledgeSourceForm
    access_grants: Optional[list[dict]] = None


class ExternalKnowledgeSourceCreateForm(BaseModel):
    name: str
    description: str = ''
    connection: ExternalKnowledgeConnectionForm
    source: ExternalKnowledgeSourceForm
    access_grants: Optional[list[dict]] = None
    test_query: str
    test_count: int = 5


class ExternalKnowledgeSourceUpdateForm(ExternalKnowledgeSourceCreateForm):
    pass


class ExternalKnowledgeSourceTestForm(BaseModel):
    connection_id: Optional[str] = None
    connection: ExternalKnowledgeConnectionForm
    source: ExternalKnowledgeSourceForm
    query: str
    count: int = 5


class ExternalKnowledgeRetrieveTestForm(BaseModel):
    query: str
    source: Optional[ExternalKnowledgeSourceForm] = None
    count: int = 5


class ExternalKnowledgeConnectionForm(BaseModel):
    name: str
    provider: str
    endpoint: str
    auth_config: Optional[dict] = None
    config: Optional[dict] = None
    capabilities: Optional[dict] = None
    enabled: bool = True


class ExternalKnowledgeConnectionListResponse(BaseModel):
    items: list[dict]
    total: int


class ExternalKnowledgeStoreListForm(BaseModel):
    connection_id: Optional[str] = None
    connection: ExternalKnowledgeConnectionForm


EXTERNAL_KNOWLEDGE_CONNECTIONS_CONFIG_KEY = 'external_knowledge.connections'
EXTERNAL_KNOWLEDGE_PROVIDERS = {'qdrant', 'milvus', 'pgvector', 'openai'}
# Providers that search server-side by text, so a source needs no field mapping.
EXTERNAL_KNOWLEDGE_TEXT_SEARCH_PROVIDERS = {'openai'}


def _get_external_connection_provider_and_config(form_data: ExternalKnowledgeConnectionForm) -> tuple[str, dict]:
    provider = form_data.provider.lower().strip()
    if provider not in EXTERNAL_KNOWLEDGE_PROVIDERS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Unsupported external knowledge provider.',
        )

    if not form_data.name.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Knowledge source name is required.')

    if not form_data.endpoint.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Knowledge source endpoint is required.')

    config = form_data.config or {}
    allowed_config_keys = {'timeout'}
    if provider == 'milvus':
        allowed_config_keys.add('db_name')
    normalized = {key: value for key, value in config.items() if key in allowed_config_keys}

    # Like model_ids on provider connections: a store_ids list (empty means all) lists the stores as
    # knowledge bases, readable by whoever access_grants allows.
    if provider in EXTERNAL_KNOWLEDGE_TEXT_SEARCH_PROVIDERS and isinstance(config.get('store_ids'), list):
        normalized['store_ids'] = list(dict.fromkeys(str(i).strip() for i in config['store_ids'] if str(i).strip()))
        access_grants = config.get('access_grants')
        normalized['access_grants'] = access_grants if isinstance(access_grants, list) else []

    return provider, normalized


def _get_external_auth_config(provider: str, incoming: Optional[dict], existing: Optional[dict] = None) -> dict:
    if provider == 'pgvector':
        return {}
    return existing if incoming is None else incoming or {}


def _get_normalized_external_source(source: ExternalKnowledgeSourceForm, provider: str) -> ExternalKnowledgeSourceForm:
    source.type = (source.type or 'collection').strip()
    source.name = source.name.strip()

    if source.type != 'collection':
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Only collection sources are supported.')
    if not source.name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Collection name is required.')

    if provider in EXTERNAL_KNOWLEDGE_TEXT_SEARCH_PROVIDERS:
        vector_store_ids = get_vector_store_ids(source.model_dump())
        if not vector_store_ids:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Vector store ID is required.')
        source.name = ', '.join(vector_store_ids)
        source.config = {'vector_store_ids': vector_store_ids}
        return source

    config = source.config or {}
    allowed_keys = {'content_field', 'metadata_field', 'document_id_field'}
    if provider in {'qdrant', 'milvus'}:
        allowed_keys.add('vector_field')
    if provider == 'pgvector':
        allowed_keys.update({'table_name', 'collection_field', 'vector_field'})

    normalized_config = {
        key: value.strip() if isinstance(value, str) else value
        for key, value in config.items()
        if key in allowed_keys and value is not None and (not isinstance(value, str) or value.strip())
    }

    if not normalized_config.get('content_field'):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Content field is required.')
    if provider in {'milvus', 'pgvector'} and not normalized_config.get('vector_field'):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Vector field is required.')

    source.config = normalized_config
    return source


def _get_sanitized_external_connection(connection: dict) -> dict:
    sanitized = {**connection}
    sanitized.pop('auth_config', None)
    sanitized['auth_configured'] = bool(connection.get('auth_config'))
    return sanitized


async def _get_external_connections() -> list[dict]:
    return await Config.get(EXTERNAL_KNOWLEDGE_CONNECTIONS_CONFIG_KEY, []) or []


async def _set_external_connections(connections: list[dict]) -> None:
    await Config.upsert({EXTERNAL_KNOWLEDGE_CONNECTIONS_CONFIG_KEY: connections})


def _get_external_connection_from_form(
    form_data: ExternalKnowledgeConnectionForm, user_id: str, id: Optional[str] = None
) -> dict:
    provider, config = _get_external_connection_provider_and_config(form_data)
    now = int(time.time())
    return {
        'id': id or str(uuid.uuid4()),
        'name': form_data.name.strip(),
        'provider': provider,
        'endpoint': form_data.endpoint.strip(),
        'auth_config': _get_external_auth_config(provider, form_data.auth_config),
        'config': config,
        'capabilities': form_data.capabilities or {'retrieve': True},
        'health': None,
        'enabled': form_data.enabled,
        'created_by': user_id,
        'created_at': now,
        'updated_at': now,
    }


def _get_external_connection_update_from_form(
    form_data: ExternalKnowledgeConnectionForm,
    existing: dict,
) -> dict:
    provider, config = _get_external_connection_provider_and_config(form_data)
    return {
        **existing,
        'name': form_data.name.strip(),
        'provider': provider,
        'endpoint': form_data.endpoint.strip(),
        'auth_config': _get_external_auth_config(provider, form_data.auth_config, existing.get('auth_config')) or {},
        'config': config,
        'capabilities': form_data.capabilities or {'retrieve': True},
        'enabled': form_data.enabled,
        'updated_at': int(time.time()),
    }


async def _get_external_connection_by_id(id: str) -> Optional[dict]:
    connections = await _get_external_connections()
    return next((connection for connection in connections if connection.get('id') == id), None)


async def _get_knowledge_base_count_for_external_connection(
    connection_id: str, db: Optional[AsyncSession] = None
) -> int:
    count = 0
    for knowledge in await Knowledges.get_knowledge_bases(db=db):
        if (knowledge.meta or {}).get('external', {}).get('connection_id') == connection_id:
            count += 1
    return count


@router.get('/external/connections', response_model=ExternalKnowledgeConnectionListResponse)
async def get_external_knowledge_connections(user=Depends(get_admin_user)):
    connections = [_get_sanitized_external_connection(connection) for connection in await _get_external_connections()]
    return ExternalKnowledgeConnectionListResponse(items=connections, total=len(connections))


@router.post('/external/connections', response_model=dict)
async def create_external_knowledge_connection(
    request: Request,
    form_data: ExternalKnowledgeConnectionForm,
    user=Depends(get_admin_user),
):
    connections = await _get_external_connections()
    connection = _get_external_connection_from_form(form_data, user.id)
    connections.append(connection)
    await _set_external_connections(connections)
    sanitized = _get_sanitized_external_connection(connection)
    await publish_event(
        request,
        EVENTS.KNOWLEDGE_EXTERNAL_CONNECTION_CREATED,
        actor=user,
        subject_id=connection.get('id'),
        data={'name': sanitized.get('name'), 'provider': sanitized.get('provider')},
    )
    return sanitized


@router.get('/external/connections/{id}', response_model=dict)
async def get_external_knowledge_connection(
    id: str,
    user=Depends(get_admin_user),
):
    connection = await _get_external_connection_by_id(id)
    if not connection:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)
    return _get_sanitized_external_connection(connection)


@router.patch('/external/connections/{id}', response_model=dict)
async def update_external_knowledge_connection(
    request: Request,
    id: str,
    form_data: ExternalKnowledgeConnectionForm,
    user=Depends(get_admin_user),
):
    connections = await _get_external_connections()
    idx = next((idx for idx, connection in enumerate(connections) if connection.get('id') == id), None)
    if idx is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)

    connection = _get_external_connection_update_from_form(form_data, connections[idx])
    connections[idx] = connection
    await _set_external_connections(connections)
    sanitized = _get_sanitized_external_connection(connection)
    await publish_event(
        request,
        EVENTS.KNOWLEDGE_EXTERNAL_CONNECTION_UPDATED,
        actor=user,
        subject_id=id,
        data={'name': sanitized.get('name'), 'provider': sanitized.get('provider')},
    )
    return sanitized


@router.delete('/external/connections/{id}', response_model=bool)
async def delete_external_knowledge_connection(
    request: Request,
    id: str,
    user=Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    connection = await _get_external_connection_by_id(id)
    if not connection:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)

    if await _get_knowledge_base_count_for_external_connection(id, db=db) > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='External connection is still used by knowledge bases.',
        )

    connections = [connection for connection in await _get_external_connections() if connection.get('id') != id]
    await _set_external_connections(connections)
    await publish_event(
        request,
        EVENTS.KNOWLEDGE_EXTERNAL_CONNECTION_DELETED,
        actor=user,
        subject_id=id,
        data={'name': connection.get('name'), 'provider': connection.get('provider')},
    )
    return True


@router.post('/external/connections/{id}/test', response_model=dict)
async def test_external_knowledge_connection(
    id: str,
    user=Depends(get_admin_user),
):
    connection = await _get_external_connection_by_id(id)
    if not connection:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)

    health = {
        'ok': bool(connection.get('enabled') and connection.get('endpoint')),
        'provider': connection.get('provider'),
        'checked_at': int(time.time()),
    }
    connections = await _get_external_connections()
    for item in connections:
        if item.get('id') == id:
            item['health'] = health
            item['updated_at'] = int(time.time())
            break
    await _set_external_connections(connections)
    return health


async def _get_external_source_test_result(
    request: Request,
    connection: dict,
    source: ExternalKnowledgeSourceForm,
    query: str,
    count: int,
    user,
) -> dict:
    if not query.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Test query is required.')

    source = _get_normalized_external_source(source, connection.get('provider'))
    test_knowledge = KnowledgeResponse(
        id='external-test',
        user_id=user.id,
        name=connection.get('name'),
        description='',
        meta=_get_external_knowledge_meta(connection, source),
        access_grants=[],
        created_at=int(time.time()),
        updated_at=int(time.time()),
    )
    result = await retrieve_external_knowledge_for_connection(
        request,
        test_knowledge,
        connection,
        [query.strip()],
        count,
        user=user,
    )
    return {
        'documents': result.get('documents', [[]])[0],
        'metadatas': result.get('metadatas', [[]])[0],
        'distances': result.get('distances', [[]])[0],
    }


@router.post('/external/source/test', response_model=dict)
async def test_external_knowledge_source(
    request: Request,
    form_data: ExternalKnowledgeSourceTestForm,
    user=Depends(get_admin_user),
):
    if form_data.connection_id:
        existing_connection = await _get_external_connection_by_id(form_data.connection_id)
        if not existing_connection:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='External connection not found.')
        connection = _get_external_connection_update_from_form(form_data.connection, existing_connection)
    else:
        connection = _get_external_connection_from_form(form_data.connection, user.id, id='external-test')

    return await _get_external_source_test_result(
        request,
        connection,
        form_data.source,
        form_data.query,
        form_data.count,
        user,
    )


@router.post('/external/connections/{id}/retrieve-test', response_model=dict)
async def test_external_knowledge_retrieval(
    request: Request,
    id: str,
    form_data: ExternalKnowledgeRetrieveTestForm,
    user=Depends(get_admin_user),
):
    connection = await _get_external_connection_by_id(id)
    if not connection:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)

    source = form_data.source or ExternalKnowledgeSourceForm(name='test', config={'content_field': 'payload.text'})
    return await _get_external_source_test_result(request, connection, source, form_data.query, form_data.count, user)


@router.post('/external/source/stores', response_model=dict)
async def list_external_knowledge_stores(
    form_data: ExternalKnowledgeStoreListForm,
    user=Depends(get_admin_user),
):
    if form_data.connection_id:
        existing_connection = await _get_external_connection_by_id(form_data.connection_id)
        if not existing_connection:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='External connection not found.')
        connection = _get_external_connection_update_from_form(form_data.connection, existing_connection)
    else:
        connection = _get_external_connection_from_form(form_data.connection, user.id, id='external-test')

    if connection['provider'] not in EXTERNAL_KNOWLEDGE_TEXT_SEARCH_PROVIDERS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Listing is only supported for OpenAI-compatible sources.',
        )

    try:
        return {'items': await list_openai_vector_stores(connection)}
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


def _get_external_knowledge_meta(connection: dict, source: ExternalKnowledgeSourceForm) -> dict:
    return {
        'source': 'external',
        'read_only': True,
        'external': {
            'connection_id': connection.get('id'),
            'source': source.model_dump(),
            'provider': connection.get('provider'),
            'auth_mode': 'service_account',
            'capabilities': {'retrieve': True},
        },
    }


@router.post('/external/knowledge/create', response_model=KnowledgeResponse | None)
async def create_external_knowledge(
    request: Request,
    form_data: ExternalKnowledgeCreateForm,
    user=Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    connection = await _get_external_connection_by_id(form_data.connection_id)
    if not connection:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)
    if not form_data.name.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Knowledge name is required.')
    source = _get_normalized_external_source(form_data.source, connection.get('provider'))

    form_data.access_grants = await filter_allowed_access_grants(
        await Config.get('user.permissions'),
        user.id,
        user.role,
        form_data.access_grants,
        resource_type='knowledge',
    )

    knowledge = await Knowledges.insert_new_knowledge(
        user.id,
        KnowledgeForm(
            name=form_data.name.strip(),
            description=form_data.description,
            access_grants=form_data.access_grants,
        ),
        db=db,
    )
    if not knowledge:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=ERROR_MESSAGES.FILE_EXISTS)

    meta = _get_external_knowledge_meta(connection, source)
    knowledge = await Knowledges.update_knowledge_meta_by_id(knowledge.id, meta, db=db)
    await embed_knowledge_base_metadata(request, knowledge.id, knowledge.name, knowledge.description)
    return knowledge


@router.post('/external/source/create', response_model=KnowledgeResponse | None)
async def create_external_knowledge_source(
    request: Request,
    form_data: ExternalKnowledgeSourceCreateForm,
    user=Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    if not form_data.name.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Knowledge name is required.')

    connection = _get_external_connection_from_form(form_data.connection, user.id)
    source = _get_normalized_external_source(form_data.source, connection.get('provider'))
    test_result = await _get_external_source_test_result(
        request,
        connection,
        source,
        form_data.test_query,
        form_data.test_count,
        user,
    )
    if not test_result.get('documents'):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Test query returned no results.')

    form_data.access_grants = await filter_allowed_access_grants(
        await Config.get('user.permissions'),
        user.id,
        user.role,
        form_data.access_grants,
        resource_type='knowledge',
    )

    connections = await _get_external_connections()
    connections.append(connection)
    await _set_external_connections(connections)

    knowledge = await Knowledges.insert_new_knowledge(
        user.id,
        KnowledgeForm(
            name=form_data.name.strip(),
            description=form_data.description,
            access_grants=form_data.access_grants,
        ),
        db=db,
    )
    if not knowledge:
        connections = [item for item in await _get_external_connections() if item.get('id') != connection.get('id')]
        await _set_external_connections(connections)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=ERROR_MESSAGES.FILE_EXISTS)

    meta = _get_external_knowledge_meta(connection, source)
    knowledge = await Knowledges.update_knowledge_meta_by_id(knowledge.id, meta, db=db)
    await embed_knowledge_base_metadata(request, knowledge.id, knowledge.name, knowledge.description)
    return knowledge


@router.patch('/external/source/{id}', response_model=KnowledgeResponse | None)
async def update_external_knowledge_source(
    request: Request,
    id: str,
    form_data: ExternalKnowledgeSourceUpdateForm,
    user=Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if not knowledge or not is_external_knowledge(knowledge):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)
    if not form_data.name.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Knowledge name is required.')

    connection_id = (knowledge.meta or {}).get('external', {}).get('connection_id')
    connections = await _get_external_connections()
    idx = next((idx for idx, connection in enumerate(connections) if connection.get('id') == connection_id), None)
    if idx is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='External connection not found.')

    existing_connection = connections[idx]
    connection = _get_external_connection_update_from_form(form_data.connection, existing_connection)
    source = _get_normalized_external_source(form_data.source, connection.get('provider'))
    test_result = await _get_external_source_test_result(
        request,
        connection,
        source,
        form_data.test_query,
        form_data.test_count,
        user,
    )
    if not test_result.get('documents'):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Test query returned no results.')

    connections[idx] = connection
    await _set_external_connections(connections)

    updated = await Knowledges.update_knowledge_by_id(
        id=id,
        form_data=KnowledgeForm(
            name=form_data.name.strip(),
            description=form_data.description,
            access_grants=form_data.access_grants,
        ),
        db=db,
    )
    if not updated:
        connections[idx] = existing_connection
        await _set_external_connections(connections)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=ERROR_MESSAGES.DEFAULT())

    meta = _get_external_knowledge_meta(connection, source)
    updated = await Knowledges.update_knowledge_meta_by_id(id, meta, db=db)
    if not updated:
        connections[idx] = existing_connection
        await _set_external_connections(connections)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=ERROR_MESSAGES.DEFAULT())

    await embed_knowledge_base_metadata(request, id, updated.name, updated.description)
    return updated


# Get Knowledge By Id


class KnowledgeFilesResponse(KnowledgeResponse):
    files: list[FileMetadataResponse] | None = None
    write_access: bool | None = False


@router.get('/{id}', response_model=KnowledgeFilesResponse | None)
async def get_knowledge_by_id(id: str, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)):
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)

    if knowledge:
        if (
            user.role == 'admin'
            or knowledge.user_id == user.id
            or await AccessGrants.has_access(
                user_id=user.id,
                resource_type='knowledge',
                resource_id=knowledge.id,
                permission='read',
                db=db,
            )
        ):
            return KnowledgeFilesResponse(
                **knowledge.model_dump(),
                # `knowledge.model_dump()` carries the column value of `files`,
                # which the model never fills; the real list comes from the
                # join. Spreading it first made the knowledge detail report an
                # empty file list even when the knowledge base held files.
                files=await Knowledges.get_file_metadatas_by_id(knowledge.id, db=db),
                write_access=(
                    user.id == knowledge.user_id
                    or (user.role == 'admin' and BYPASS_ADMIN_ACCESS_CONTROL)
                    or await AccessGrants.has_access(
                        user_id=user.id,
                        resource_type='knowledge',
                        resource_id=knowledge.id,
                        permission='write',
                        db=db,
                    )
                ),
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


# Update Knowledge By Id


@router.post('/{id}/update', response_model=KnowledgeFilesResponse | None)
async def update_knowledge_by_id(
    request: Request,
    id: str,
    form_data: KnowledgeForm,
    user=Depends(get_verified_user),
):
    # Let DB helpers own short-lived sessions so remote calls and streams do not hold pool connections.
    knowledge = await Knowledges.get_knowledge_by_id(id=id)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )
    # Is the user the original creator, in a group with write access, or an admin
    if (
        knowledge.user_id != user.id
        and not await AccessGrants.has_access(
            user_id=user.id,
            resource_type='knowledge',
            resource_id=knowledge.id,
            permission='write',
        )
        and user.role != 'admin'
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )

    if form_data.meta is not None:
        if knowledge.user_id != user.id and user.role != 'admin':
            raise HTTPException(403, ERROR_MESSAGES.ACCESS_PROHIBITED)
        if is_external_knowledge(knowledge):
            external_knowledge_error()

    knowledge = await Knowledges.update_knowledge_by_id(id=id, form_data=form_data)
    if knowledge:
        # Re-embed knowledge base for semantic search
        await embed_knowledge_base_metadata(
            request,
            knowledge.id,
            knowledge.name,
            knowledge.description,
        )
        response = KnowledgeFilesResponse(
            **knowledge.model_dump(),
            files=[],
        )
        await publish_event(
            request,
            EVENTS.KNOWLEDGE_UPDATED,
            actor=user,
            subject_id=knowledge.id,
            data={'name': knowledge.name},
        )
        return response
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.ID_TAKEN,
        )


# Update Knowledge Access By Id


class KnowledgeAccessGrantsForm(BaseModel):
    access_grants: list[dict]


@router.post('/{id}/access/update', response_model=KnowledgeFilesResponse | None)
async def update_knowledge_access_by_id(
    request: Request,
    id: str,
    form_data: KnowledgeAccessGrantsForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if (
        knowledge.user_id != user.id
        and not await AccessGrants.has_access(
            user_id=user.id,
            resource_type='knowledge',
            resource_id=knowledge.id,
            permission='write',
            db=db,
        )
        and user.role != 'admin'
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )

    form_data.access_grants = await validate_access_grants(
        await Config.get('user.permissions'),
        user.id,
        user.role,
        form_data.access_grants,
        resource_type='knowledge',
    )

    knowledge.access_grants = await AccessGrants.set_access_grants('knowledge', id, form_data.access_grants, db=db)

    response = KnowledgeFilesResponse(
        **knowledge.model_dump(),
        files=[],
    )
    await publish_event(
        request,
        EVENTS.KNOWLEDGE_ACCESS_UPDATED,
        actor=user,
        subject_id=knowledge.id,
        data={'name': knowledge.name},
    )
    return response


# Get Pending Knowledge Files


@router.get('/{id}/files/pending')
async def get_pending_knowledge_files(
    id: str,
    stream: bool = Query(False),
    user=Depends(get_verified_user),
):
    """Return files that are being processed for this knowledge base but not yet linked.

    After a file is uploaded with ``knowledge_id`` in its metadata, the backend
    processes it in a background task before linking it to the ``knowledge_file``
    join table.  During this window the file is invisible to the normal file
    list endpoint.  This endpoint exposes those in-flight files so the frontend
    can show them with a processing indicator even after a page reload.

    When ``stream=true``, returns an SSE stream that polls every 3 seconds
    and emits the current pending file list.  Closes when no files remain.
    """
    # Let DB helpers own short-lived sessions so remote calls and streams do not hold pool connections.
    knowledge = await Knowledges.get_knowledge_by_id(id=id)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if not (
        user.role == 'admin'
        or knowledge.user_id == user.id
        or await AccessGrants.has_access(
            user_id=user.id,
            resource_type='knowledge',
            resource_id=knowledge.id,
            permission='read',
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )

    if not stream:
        return await Files.get_pending_files_for_knowledge(id)

    async def event_stream(knowledge_id: str):
        MAX_POLL_DURATION = 3600  # 1 hour max
        for _ in range(MAX_POLL_DURATION // 3):
            pending = await Files.get_pending_files_for_knowledge(knowledge_id)
            data = [f.model_dump() for f in pending]
            yield f'data: {JSONCodec.dumps(data)}\n\n'
            if len(pending) == 0:
                break
            await asyncio.sleep(3)

            # Access can be revoked while the stream is open.
            refreshed_user = await get_verified_user_by_id(user.id)
            if not refreshed_user:
                break
            if not (
                refreshed_user.role == 'admin'
                or knowledge.user_id == refreshed_user.id
                or await AccessGrants.has_access(
                    user_id=refreshed_user.id,
                    resource_type='knowledge',
                    resource_id=knowledge_id,
                    permission='read',
                )
            ):
                break

    return StreamingResponse(
        event_stream(id),
        media_type='text/event-stream',
    )


# Get Knowledge Files By Id


@router.get('/{id}/files', response_model=KnowledgeFileListResponse)
async def get_knowledge_files_by_id(
    id: str,
    query: str | None = None,
    include_content: bool = Query(False, description='Include file content in search (expensive).'),
    view_option: str | None = None,
    order_by: str | None = None,
    direction: str | None = None,
    directory_id: str | None = Query(None, description='Filter by directory ID. Pass empty string for root.'),
    page: int | None = 1,
    limit: int | None = Query(None, description='Page size (admin only). Defaults to 30.'),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if not (
        user.role == 'admin'
        or knowledge.user_id == user.id
        or await AccessGrants.has_access(
            user_id=user.id,
            resource_type='knowledge',
            resource_id=knowledge.id,
            permission='read',
            db=db,
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )

    page = max(page, 1)

    # Allow admins to configure page size; non-admins always get the default
    if user.role == 'admin' and limit is not None:
        limit = max(1, limit)
    else:
        limit = PAGE_ITEM_COUNT
    skip = (page - 1) * limit

    filter = {}
    if query:
        filter['query'] = query
    if include_content:
        filter['include_content'] = True
    if view_option:
        filter['view_option'] = view_option
    if order_by:
        filter['order_by'] = order_by
    if direction:
        filter['direction'] = direction
    # directory_id filtering: present in filter = scope to that directory (None = root)
    if directory_id is not None:
        filter['directory_id'] = directory_id if directory_id else None

    return await Knowledges.search_files_by_id(id, user.id, filter=filter, skip=skip, limit=limit, db=db)


# Add File To Knowledge


async def check_knowledge_upload_limits(
    knowledge_id: str,
    count: int,
    *,
    batch: bool = False,
    file_size: int | None = None,
    exclude_file_ids: list[str] | None = None,
    db=None,
) -> None:
    if batch:
        batch_limit = await Config.get('knowledge.max_upload_count')
        if batch_limit is not None and count > int(batch_limit):
            raise HTTPException(400, f'You can only upload a maximum of {batch_limit} file(s) per batch.')

    knowledge = await Knowledges.get_knowledge_by_id(knowledge_id, db=db)
    if not knowledge:
        raise HTTPException(404, ERROR_MESSAGES.NOT_FOUND)
    limits = await Knowledges.get_file_limits(knowledge.meta)

    if file_size is not None:
        for max_size in (await Config.get('rag.file.max_size'), limits['max_file_size']):
            if max_size and file_size > int(max_size) * 1024 * 1024:
                raise HTTPException(413, ERROR_MESSAGES.FILE_TOO_LARGE(size=f'{max_size} MB'))

    limit = limits['max_file_count']
    if limit is not None and count > 0:
        current_count = await Knowledges.get_file_count_by_id(
            knowledge_id, include_pending=True, exclude_file_ids=exclude_file_ids, db=db
        )
        if current_count + count > int(limit):
            raise HTTPException(400, f'Knowledge base file limit exceeded ({limit} files maximum).')


class KnowledgeUploadValidationForm(BaseModel):
    count: int = Field(ge=0)
    file_size: int | None = Field(default=None, ge=0)
    removed_file_ids: list[str] = Field(default_factory=list)


@router.post('/{id}/files/validate')
async def validate_knowledge_upload(
    id: str,
    form_data: KnowledgeUploadValidationForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    await _verify_knowledge_write_access(id, user, db)
    # This is a preflight only. Actual additions recheck capacity without removal credits.
    await check_knowledge_upload_limits(
        id,
        form_data.count,
        batch=True,
        file_size=form_data.file_size,
        exclude_file_ids=form_data.removed_file_ids,
        db=db,
    )
    return {'status': True}


class KnowledgeFileIdForm(BaseModel):
    file_id: str
    directory_id: Optional[str] = None
    # When false the file is attached to the knowledge base (and directory) without
    # being vectorized — used e.g. for image attachments that must stay searchable-
    # by-path but never enter the retrieval index. Default true keeps legacy behavior.
    process: bool = True


@router.post('/{id}/file/add', response_model=KnowledgeFilesResponse | None)
async def add_file_to_knowledge_by_id(
    request: Request,
    id: str,
    form_data: KnowledgeFileIdForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
    background_tasks: BackgroundTasks = None,
):
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )
    if is_external_knowledge(knowledge):
        external_knowledge_error()

    if (
        knowledge.user_id != user.id
        and not await AccessGrants.has_access(
            user_id=user.id,
            resource_type='knowledge',
            resource_id=knowledge.id,
            permission='write',
            db=db,
        )
        and user.role != 'admin'
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )

    await _verify_directory_in_knowledge(id, form_data.directory_id, db, detail='Target directory not found.')

    file = await Files.get_file_by_id(form_data.file_id, db=db)
    if not file:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )
    # The extracted-content gate only guards vectorization; attach-only
    # placement (process=false) never reads the extracted text.
    if form_data.process and not file.data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.FILE_NOT_PROCESSED,
        )

    # KB write-access alone is not enough — caller must also be able to read the file.
    if not await can_access_file_row(file, user, 'read', db=db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )
    managed = validate_managed_file(file)
    if managed and (managed['knowledge_id'] != id or not await Knowledges.has_file(id, file.id, db=db)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='knowledge_import_scope_mismatch',
        )

    # Tracks whether this request created the row, so a failed
    # attach/index removes it again instead of leaving a half link.
    linked = False
    try:
        if form_data.process:
            # Vectorizing means one embedding call per chunk. Doing it inline
            # held the request open for the whole run — a long note took
            # minutes — so the file is linked first and indexed afterwards.
            from open_webui.internal.db import get_async_db_context
            from open_webui.utils.knowledge_indexing import index_file_in_background

            await Knowledges.add_file_to_knowledge_by_id(
                knowledge_id=id,
                file_id=form_data.file_id,
                user_id=user.id,
                directory_id=form_data.directory_id,
                db=db,
            )
            linked = True
            from open_webui.utils import knowledge_indexing

            if knowledge_indexing.INLINE_INDEXING:
                # Tests and one-off maintenance runs the indexing inline.
                await knowledge_indexing.index_file_in_background(
                    request,
                    file_id=form_data.file_id,
                    collection_name=id,
                    user=user,
                    db_factory=get_async_db_context,
                    indexer=process_file,
                )
            elif background_tasks is not None:
                background_tasks.add_task(
                    knowledge_indexing.index_file_in_background,
                    request,
                    file_id=form_data.file_id,
                    collection_name=id,
                    user=user,
                    db_factory=get_async_db_context,
                    indexer=process_file,
                )
            else:
                # Called directly rather than through HTTP: no background
                # runner, so the indexing happens here.
                await knowledge_indexing.index_file_in_background(
                    request,
                    file_id=form_data.file_id,
                    collection_name=id,
                    user=user,
                    db_factory=get_async_db_context,
                    indexer=process_file,
                )
        else:
            # Attach-only placement never reads the extracted text.
            await Knowledges.add_file_to_knowledge_by_id(
                knowledge_id=id,
                file_id=form_data.file_id,
                user_id=user.id,
                directory_id=form_data.directory_id,
                db=db,
            )
    except Exception as e:
        if linked:
            await Knowledges.remove_file_from_knowledge_by_id(id, form_data.file_id, db=db)
        log.debug(e)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )

    if knowledge:
        response = KnowledgeFilesResponse(
            **knowledge.model_dump(),
            files=await Files.get_file_metadatas_by_ids([form_data.file_id], db=db),
        )
        await publish_event(
            request,
            EVENTS.KNOWLEDGE_FILE_ADDED,
            actor=user,
            subject_id=form_data.file_id,
            data={'knowledge_id': knowledge.id, 'directory_id': form_data.directory_id},
        )
        return response
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


@router.post('/{id}/file/update', response_model=KnowledgeFilesResponse | None)
async def update_file_from_knowledge_by_id(
    request: Request,
    id: str,
    form_data: KnowledgeFileIdForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )
    if is_external_knowledge(knowledge):
        external_knowledge_error()

    if (
        knowledge.user_id != user.id
        and not await AccessGrants.has_access(
            user_id=user.id,
            resource_type='knowledge',
            resource_id=knowledge.id,
            permission='write',
            db=db,
        )
        and user.role != 'admin'
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )

    file = await Files.get_file_by_id(form_data.file_id, db=db)
    if not file:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    # Validate the file actually belongs to this knowledge base
    if not await Knowledges.has_file(knowledge_id=id, file_id=form_data.file_id, db=db):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    # Remove content from the vector database
    await ASYNC_VECTOR_DB_CLIENT.delete(collection_name=knowledge.id, filter={'file_id': form_data.file_id})

    # Add content to the vector database
    try:
        await process_file(
            request,
            ProcessFileForm(file_id=form_data.file_id, collection_name=id),
            user=user,
            db=db,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )

    if knowledge:
        response = KnowledgeFilesResponse(
            **knowledge.model_dump(),
            files=await Files.get_file_metadatas_by_ids([form_data.file_id], db=db),
        )
        await publish_event(
            request,
            EVENTS.KNOWLEDGE_FILE_UPDATED,
            actor=user,
            subject_id=form_data.file_id,
            data={'knowledge_id': knowledge.id},
        )
        return response
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


# Remove File From Knowledge


class KnowledgeFileRemovalForm(KnowledgeFileIdForm):
    confirm_shared: bool = False


@router.post('/{id}/file/remove', response_model=KnowledgeFilesResponse | None)
async def remove_file_from_knowledge_by_id(
    request: Request,
    id: str,
    form_data: KnowledgeFileRemovalForm,
    delete_file: bool = Query(not ENABLE_KNOWLEDGE_FILE_RETENTION),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )
    if is_external_knowledge(knowledge):
        external_knowledge_error()

    if (
        knowledge.user_id != user.id
        and not await AccessGrants.has_access(
            user_id=user.id,
            resource_type='knowledge',
            resource_id=knowledge.id,
            permission='write',
            db=db,
        )
        and user.role != 'admin'
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )

    file = await Files.get_file_by_id(form_data.file_id, db=db)
    if not file:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    # Validate the file actually belongs to this knowledge base
    if not await Knowledges.has_file(knowledge_id=id, file_id=form_data.file_id, db=db):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    # The relationship, original file and vectors survive until expiry.
    # Other uses of this file are never removed by detaching it here.
    from open_webui.utils.resource_service import knowledge_cleanup
    await knowledge_cleanup(user, id, file_ids=[form_data.file_id], confirm_shared=form_data.confirm_shared)

    if knowledge:
        response = KnowledgeFilesResponse(
            **knowledge.model_dump(),
            files=[],
        )
        await publish_event(
            request,
            EVENTS.KNOWLEDGE_FILE_REMOVED,
            actor=user,
            subject_id=form_data.file_id,
            data={'knowledge_id': knowledge.id, 'delete_file': delete_file},
        )
        return response
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


# Delete Knowledge By Id


@router.delete('/{id}/delete', response_model=bool)
async def delete_knowledge_by_id(
    request: Request,
    id: str,
    confirm_shared: bool = Query(
        False,
        description='Confirm that deleting a shared knowledge base and its documents affects all members.',
    ),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )
    if is_virtual_knowledge_id(id):
        external_knowledge_error()

    if (
        knowledge.user_id != user.id
        and not await AccessGrants.has_access(
            user_id=user.id,
            resource_type='knowledge',
            resource_id=knowledge.id,
            permission='write',
            db=db,
        )
        and user.role != 'admin'
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )

    from open_webui.utils.resource_service import legacy_delete
    return await legacy_delete(user, 'knowledge', id, options={'include_shared': confirm_shared})


# Reset Knowledge By Id


@router.post('/{id}/reset', response_model=KnowledgeResponse | None)
async def reset_knowledge_by_id(
    request: Request,
    id: str,
    include_directories: bool = Query(True),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )
    if is_external_knowledge(knowledge):
        external_knowledge_error()

    if (
        knowledge.user_id != user.id
        and not await AccessGrants.has_access(
            user_id=user.id,
            resource_type='knowledge',
            resource_id=knowledge.id,
            permission='write',
            db=db,
        )
        and user.role != 'admin'
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )

    from sqlalchemy import select
    from open_webui.models.knowledge import KnowledgeDirectory, KnowledgeFile
    from open_webui.utils.resource_service import knowledge_cleanup
    file_ids = list((await db.scalars(select(KnowledgeFile.file_id).where(KnowledgeFile.knowledge_id == id))).all())
    directories = list((await db.scalars(select(KnowledgeDirectory.id).where(KnowledgeDirectory.knowledge_id == id))).all()) if include_directories else []
    await knowledge_cleanup(user, id, file_ids=file_ids, directory_ids=directories)
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if knowledge:
        await publish_event(
            request,
            EVENTS.KNOWLEDGE_RESET,
            actor=user,
            subject_id=id,
            data={'include_directories': include_directories},
        )
    return knowledge


# Sync Knowledge Diff


class FileManifestEntry(BaseModel):
    filename: str  # basename: "readme.md"
    path: str  # relative dir: "docs/api" or "" for root
    checksum: str  # SHA-256 of raw bytes
    size: int


class SyncDiffForm(BaseModel):
    manifest: list[FileManifestEntry]


class SyncDiffResponse(BaseModel):
    added: list[dict]  # [{filename, path}] — new files
    modified: list[dict]  # [{filename, path, stale_file_id}] — changed files
    deleted: list[dict]  # [{file_id, filename}] — files to remove
    mkdir: list[str]  # directory paths to create
    rmdir: list[str]  # directory IDs to remove
    unmodified_count: int
    directory_map: dict[str, str]  # existing path → directory ID


@router.post('/{id}/sync/diff', response_model=SyncDiffResponse)
async def sync_knowledge_diff(
    id: str,
    form_data: SyncDiffForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """
    Compare a local file manifest against the knowledge base to determine
    which files need uploading, removing, and which directories to create/remove.
    """
    await _verify_knowledge_write_access(id, user, db)

    # Index existing state
    existing_directories = await Knowledges.get_all_directories(id, db=db)

    # Build directory path lookups
    directory_path_by_id: dict[str, str] = {}
    directory_id_by_path: dict[str, str] = {}
    for directory in existing_directories:
        segments = [directory.name]
        parent_id = directory.parent_id
        while parent_id:
            parent = next((d for d in existing_directories if d.id == parent_id), None)
            if not parent:
                break
            segments.insert(0, parent.name)
            parent_id = parent.parent_id
        full_path = '/'.join(segments)
        directory_path_by_id[directory.id] = full_path
        directory_id_by_path[full_path] = directory.id

    # Retry uploads left pending by a restart after an hour.
    pending_files = {
        (
            directory_path_by_id.get(file.meta.data.get('directory_id'), ''),
            file.filename,
            file.meta.model_dump().get('file_hash'),
        )
        for file in await Files.get_pending_files_for_knowledge(id, db=db)
        if file.created_at >= int(time.time()) - 3600
    }
    knowledge_files = await Knowledges.get_files_with_directory_ids(id, db=db)

    # Index existing files by (path, filename) → {file_id, checksum}
    indexed_files: dict[tuple[str, str], dict] = {}
    for file_model, directory_id in knowledge_files:
        file_path = directory_path_by_id.get(directory_id, '') if directory_id else ''
        stored_checksum = (file_model.meta or {}).get('file_hash')
        indexed_files[(file_path, file_model.filename)] = {
            'file_id': file_model.id,
            'checksum': stored_checksum,
        }

    # Diff files
    added: list[dict] = []
    modified: list[dict] = []
    deleted: list[dict] = []
    unmodified_count = 0
    manifest_keys: set[tuple[str, str]] = set()

    for entry in form_data.manifest:
        key = (entry.path, entry.filename)
        manifest_keys.add(key)

        if key not in indexed_files and (*key, entry.checksum) in pending_files:
            unmodified_count += 1
            continue

        if key not in indexed_files:
            added.append({'filename': entry.filename, 'path': entry.path})
        elif indexed_files[key]['checksum'] != entry.checksum:
            modified.append(
                {
                    'filename': entry.filename,
                    'path': entry.path,
                    'stale_file_id': indexed_files[key]['file_id'],
                }
            )
        else:
            unmodified_count += 1

    for key, file_info in indexed_files.items():
        if key not in manifest_keys:
            deleted.append({'file_id': file_info['file_id'], 'filename': key[1]})

    changed_keys = {(entry['path'], entry['filename']) for entry in added + modified}
    await check_knowledge_upload_limits(
        id,
        len(added) + len(modified),
        file_size=max(
            (entry.size for entry in form_data.manifest if (entry.path, entry.filename) in changed_keys), default=0
        ),
        batch=True,
        exclude_file_ids=[entry['file_id'] for entry in deleted] + [entry['stale_file_id'] for entry in modified],
        db=db,
    )

    # Diff directories
    required_directory_paths: set[str] = set()
    for entry in form_data.manifest:
        if entry.path:
            segments = entry.path.split('/')
            for depth in range(len(segments)):
                required_directory_paths.add('/'.join(segments[: depth + 1]))

    mkdir = sorted([p for p in required_directory_paths if p not in directory_id_by_path], key=lambda p: p.count('/'))

    orphaned_directory_paths = set(directory_id_by_path) - required_directory_paths
    rmdir = [directory_id_by_path[p] for p in orphaned_directory_paths]

    return SyncDiffResponse(
        added=added,
        modified=modified,
        deleted=deleted,
        mkdir=mkdir,
        rmdir=rmdir,
        unmodified_count=unmodified_count,
        directory_map=directory_id_by_path,
    )


# Sync Knowledge Cleanup


class SyncCleanupForm(BaseModel):
    file_ids: list[str]  # file IDs to delete
    dir_ids: list[str] = []  # directory IDs to rmdir


@router.post('/{id}/sync/cleanup')
async def sync_knowledge_cleanup(
    id: str,
    form_data: SyncCleanupForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """
    Remove stale files and orphaned directories from a knowledge base
    after an incremental sync.
    """
    await _verify_knowledge_write_access(id, user, db)

    from open_webui.utils.resource_service import knowledge_cleanup
    await knowledge_cleanup(user, id, file_ids=form_data.file_ids, directory_ids=form_data.dir_ids)

    return {'status': True}


# Add Files To Knowledge


@router.post('/{id}/files/batch/add', response_model=KnowledgeFilesResponse | None)
async def add_files_to_knowledge_batch(
    request: Request,
    id: str,
    form_data: list[KnowledgeFileIdForm],
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """
    Add multiple files to a knowledge base
    """
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )
    if is_external_knowledge(knowledge):
        external_knowledge_error()

    if (
        knowledge.user_id != user.id
        and not await AccessGrants.has_access(
            user_id=user.id,
            resource_type='knowledge',
            resource_id=knowledge.id,
            permission='write',
            db=db,
        )
        and user.role != 'admin'
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )

    batch_limit = await Config.get('knowledge.max_upload_count')
    if batch_limit is not None and len(form_data) > int(batch_limit):
        raise HTTPException(400, f'You can only upload a maximum of {batch_limit} file(s) per batch.')

    for directory_id in {form.directory_id for form in form_data if form.directory_id}:
        await _verify_directory_in_knowledge(id, directory_id, db, detail='Target directory not found.')

    # Batch-fetch all files to avoid N+1 queries
    log.info('files/batch/add - %s files', len(form_data))
    file_ids = [form.file_id for form in form_data]
    files = await Files.get_files_by_ids(file_ids, db=db)

    # Verify all requested files were found
    found_ids = {file.id for file in files}
    missing_ids = [fid for fid in file_ids if fid not in found_ids]
    if missing_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'File {missing_ids[0]} not found',
        )

    # Per-file read-access check — same gate as the single-file endpoint.
    for file in files:
        if not await can_access_file_row(file, user, 'read', db=db):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
            )
        if has_managed_marker(file):
            managed = validate_managed_file(file)
            if (
                not managed
                or managed['knowledge_id'] != id
                or not await Knowledges.has_file(id, file.id, db=db)
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail='knowledge_import_scope_mismatch',
                )

    # Filter out files already linked to this knowledge base to prevent
    # duplicate embeddings in the vector DB (issue #10679).
    new_entries = []
    for form in form_data:
        if not await Knowledges.has_file(knowledge_id=id, file_id=form.file_id, db=db):
            new_entries.append(form)

    if not new_entries:
        return KnowledgeFilesResponse(
            **knowledge.model_dump(),
            files=[],
        )

    # Narrow the file list to only new files for processing
    new_file_ids = {form.file_id for form in new_entries}
    files = [f for f in files if f.id in new_file_ids]

    await check_knowledge_upload_limits(
        id,
        len(files),
        file_size=max(((file.meta or {}).get('size', 0) or 0 for file in files), default=0),
        exclude_file_ids=list(new_file_ids),
        db=db,
    )

    # Claim slots before embedding; release them if processing fails.
    reserved_ids = []
    dir_map = {form.file_id: form.directory_id for form in new_entries}
    try:
        for file in files:
            linked = await Knowledges.add_file_to_knowledge_by_id(
                knowledge_id=id,
                file_id=file.id,
                user_id=user.id,
                directory_id=dir_map.get(file.id),
                db=db,
            )
            if not linked:
                raise ValueError(f'Failed to link file {file.id} to knowledge {id}')
            reserved_ids.append(file.id)
        result = await process_files_batch(
            request=request,
            form_data=BatchProcessFilesForm(files=files, collection_name=id),
            user=user,
            db=db,
        )
    except Exception as e:
        for file_id in reserved_ids:
            await Knowledges.remove_file_from_knowledge_by_id(id, file_id, db=db)
        log.error(f'add_files_to_knowledge_batch: Exception occurred: {e}', exc_info=True)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    successful_file_ids = [r.file_id for r in result.results if r.status == 'completed']
    for file_id in set(reserved_ids) - set(successful_file_ids):
        await Knowledges.remove_file_from_knowledge_by_id(id, file_id, db=db)

    # If there were any errors, include them in the response
    if result.errors:
        error_details = [f'{err.file_id}: {err.error}' for err in result.errors]
        return KnowledgeFilesResponse(
            **knowledge.model_dump(),
            files=await Files.get_file_metadatas_by_ids(successful_file_ids, db=db),
            warnings={
                'message': 'Some files failed to process',
                'errors': error_details,
            },
        )

    return KnowledgeFilesResponse(
        **knowledge.model_dump(),
        files=await Files.get_file_metadatas_by_ids(successful_file_ids, db=db),
    )


# Export Knowledge By Id


@router.get('/{id}/export')
async def export_knowledge_by_id(id: str, user=Depends(get_admin_user), db: AsyncSession = Depends(get_async_session)):
    """
    Export a knowledge base as a zip file containing .txt files.
    Admin only.
    """

    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )
    if is_external_knowledge(knowledge):
        external_knowledge_error()

    files = await Knowledges.get_files_by_id(id, db=db)

    # Only files this caller may read go into the archive; the read check is
    # awaited before the zip is built, so the thread body stays synchronous.
    exportable = [file for file in files if await can_access_file_row(file, user, 'read', db=db)]

    # Create zip file in memory
    zip_buffer = io.BytesIO()

    def write_zip():
        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
            for file in exportable:
                content = file.data.get('content', '') if file.data else ''
                if content:
                    # Use original filename with .txt extension
                    filename = file.filename
                    if not filename.endswith('.txt'):
                        filename = f'{filename}.txt'
                    zf.writestr(filename, content)

    await asyncio.to_thread(write_zip)

    # Sanitize knowledge name for filename
    safe_name = ''.join(c if c.isalnum() or c in ' -_' else '_' for c in knowledge.name)
    zip_filename = f'{safe_name}.zip'

    return Response(
        content=zip_buffer.getvalue(),
        media_type='application/zip',
        headers={
            'Cache-Control': 'private, no-store',
            'Content-Disposition': f"attachment; filename*=UTF-8''{quote(zip_filename, safe='')}",
        },
    )


# Directory endpoints


class KnowledgeDirectoryCreateForm(BaseModel):
    name: str
    parent_id: Optional[str] = None


class KnowledgeDirectoryUpdateForm(BaseModel):
    name: Optional[str] = None
    parent_id: Optional[str] = '__unset__'


class KnowledgeFileMoveForm(BaseModel):
    file_id: str
    directory_id: Optional[str] = None


async def _verify_knowledge_write_access(id: str, user, db: AsyncSession):
    """Verify the user has write access to the knowledge base. Returns the knowledge model."""
    knowledge = await Knowledges.get_knowledge_by_id(id=id, db=db)
    if not knowledge:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )
    if is_external_knowledge(knowledge):
        external_knowledge_error()
    if (
        knowledge.user_id != user.id
        and not await AccessGrants.has_access(
            user_id=user.id,
            resource_type='knowledge',
            resource_id=knowledge.id,
            permission='write',
            db=db,
        )
        and user.role != 'admin'
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=ERROR_MESSAGES.ACCESS_PROHIBITED,
        )
    return knowledge


############################
# BatchCreateKnowledgeDirectories
############################


# A single path segment that names a Windows drive (e.g. "C:" or "c:/").
WINDOWS_DRIVE_SEGMENT_RE = re.compile(r'^[A-Za-z]:')


def _normalize_directory_path(raw: str) -> str:
    """Normalize one caller-supplied directory path for get-or-create.

    Security rules (see docs/markdown-import.md):
    - Percent-decoding happens BEFORE any '..' handling, so `%2e%2e` cannot
      smuggle a traversal past validation, and `%2f` decodes into a real
      separator (`a%2Fb` == `a/b`) — path boundaries are established after
      decoding, never before.
    - '..' segments, absolute paths, backslash separators, drive-letter
      segments and NUL bytes are all rejected outright — no folding, no
      clamping to root.
    - Empty and '.' segments collapse; everything else (unicode, numeric
      prefixes, dots like `19.Zabbix`) is preserved verbatim, no slugification.
    """
    if not isinstance(raw, str):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Directory path must be a string.',
        )

    decoded = unquote(raw)
    if '\x00' in decoded:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Directory path contains a NUL byte.',
        )

    if decoded.startswith('/') or decoded.startswith('\\'):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Absolute directory paths are not allowed.',
        )

    parts: list[str] = []
    for segment in decoded.replace('\\', '/').split('/'):
        if segment in ('', '.'):
            continue
        if segment == '..':
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Directory path must not contain '..' segments.",
            )
        if WINDOWS_DRIVE_SEGMENT_RE.match(segment):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Drive-letter paths are not allowed.',
            )
        parts.append(segment)

    if not parts:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Directory path must not be empty.',
        )
    return '/'.join(parts)


async def _index_directory_paths(
    knowledge_id: str, db: AsyncSession
) -> dict[str, KnowledgeDirectoryModel]:
    """Map every existing directory's normalized path to its model in one query."""
    directories = await Knowledges.get_all_directories(knowledge_id, db=db)
    by_id = {directory.id: directory for directory in directories}
    indexed: dict[str, KnowledgeDirectoryModel] = {}
    for directory in directories:
        segments = [directory.name]
        parent_id = directory.parent_id
        seen = set()
        while parent_id and parent_id not in seen and parent_id in by_id:
            seen.add(parent_id)
            parent = by_id[parent_id]
            segments.insert(0, parent.name)
            parent_id = parent.parent_id
        indexed['/'.join(segments)] = directory
    return indexed


class KnowledgeDirectoryBatchForm(BaseModel):
    directories: List[str] = []


@router.post('/{id}/directory/batch', response_model=dict[str, str])
async def batch_create_knowledge_directories(
    request: Request,
    id: str,
    form_data: KnowledgeDirectoryBatchForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """
    Get-or-create a batch of directory trees from slash-joined paths.

    Returns a mapping of every normalized path (including intermediate
    levels) to its directory ID. Idempotent: existing same-name directories
    at the same level are reused, never duplicated — enforced by the
    (knowledge_id, parent_id, name) unique constraint.
    """
    await _verify_knowledge_write_access(id, user, db)

    # Normalize and validate every path BEFORE any write so a single bad
    # entry cannot leave partial directories behind.
    requested_paths: list[str] = []
    seen_paths: set[str] = set()
    for raw in form_data.directories:
        normalized = _normalize_directory_path(raw)
        if normalized not in seen_paths:
            seen_paths.add(normalized)
            requested_paths.append(normalized)

    # Every level of every requested tree, shallowest first. Deduplicate on
    # a fresh set — seen_paths already holds the requested paths, and the
    # leaves among them must still be created and returned.
    required_paths: list[str] = []
    seen_levels: set[str] = set()
    for path in requested_paths:
        segments = path.split('/')
        for depth in range(1, len(segments) + 1):
            level_path = '/'.join(segments[:depth])
            if level_path not in seen_levels:
                seen_levels.add(level_path)
                required_paths.append(level_path)
    required_paths.sort(key=lambda p: (p.count('/'), p))

    indexed = await _index_directory_paths(id, db)
    result: dict[str, str] = {path: directory.id for path, directory in indexed.items()}

    created: list[KnowledgeDirectoryModel] = []
    for path in required_paths:
        if path in result:
            continue
        parent_path, _, name = path.rpartition('/')
        parent_id = result.get(parent_path) if parent_path else None
        directory = await Knowledges.create_directory(
            knowledge_id=id,
            name=name,
            user_id=user.id,
            parent_id=parent_id,
            db=db,
        )
        if directory is None:
            # The unique constraint rejected the insert — either a concurrent
            # writer created it or the parent resolution went stale. Re-index
            # once and retry this level from fresh state.
            indexed = await _index_directory_paths(id, db)
            result = {path: directory.id for path, directory in indexed.items()}
            directory = indexed.get(path)
            if directory is None:
                parent_id = result.get(parent_path) if parent_path else None
                directory = await Knowledges.create_directory(
                    knowledge_id=id,
                    name=name,
                    user_id=user.id,
                    parent_id=parent_id,
                    db=db,
                )
            if directory is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f'Failed to create directory {path}.',
                )
        result[path] = directory.id
        created.append(directory)

    for directory in created:
        await publish_event(
            request,
            EVENTS.KNOWLEDGE_DIRECTORY_CREATED,
            actor=user,
            subject_id=directory.id,
            data={'knowledge_id': id, 'name': directory.name, 'parent_id': directory.parent_id},
        )

    # The response maps every level; callers reading only their requested
    # paths find exactly those keys too.
    return {path: result[path] for path in required_paths}


@router.post('/{id}/dirs/create', response_model=KnowledgeDirectoryModel)
async def create_knowledge_directory(
    request: Request,
    id: str,
    form_data: KnowledgeDirectoryCreateForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    await _verify_knowledge_write_access(id, user, db)

    await _verify_directory_in_knowledge(id, form_data.parent_id, db, detail='Parent directory not found.')

    directory = await Knowledges.create_directory(
        knowledge_id=id,
        name=form_data.name,
        user_id=user.id,
        parent_id=form_data.parent_id,
        db=db,
    )
    if not directory:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Failed to create directory. A directory with this name may already exist at this level.',
        )
    await publish_event(
        request,
        EVENTS.KNOWLEDGE_DIRECTORY_CREATED,
        actor=user,
        subject_id=directory.id,
        data={'knowledge_id': id, 'name': directory.name, 'parent_id': directory.parent_id},
    )
    return directory


@router.post('/{id}/dirs/{dir_id}/update', response_model=KnowledgeDirectoryModel)
async def update_knowledge_directory(
    request: Request,
    id: str,
    dir_id: str,
    form_data: KnowledgeDirectoryUpdateForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    await _verify_knowledge_write_access(id, user, db)
    await _verify_directory_in_knowledge(id, dir_id, db)

    # '__unset__' leaves the parent alone, None moves the directory to the root
    if form_data.parent_id not in (None, '__unset__'):
        await _verify_directory_in_knowledge(id, form_data.parent_id, db, detail='Parent directory not found.')

    result = await Knowledges.update_directory(
        directory_id=dir_id,
        name=form_data.name,
        parent_id=form_data.parent_id,
        db=db,
    )
    if not result:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Failed to update directory. This may be caused by a naming conflict or circular move.',
        )
    await publish_event(
        request,
        EVENTS.KNOWLEDGE_DIRECTORY_UPDATED,
        actor=user,
        subject_id=result.id,
        data={'knowledge_id': id, 'name': result.name, 'parent_id': result.parent_id},
    )
    return result


@router.delete('/{id}/dirs/{dir_id}/delete')
async def delete_knowledge_directory(
    request: Request,
    id: str,
    dir_id: str,
    move_files: bool = Query(True, description='If true, move contained files to parent. If false, delete them.'),
    confirm_shared: bool = Query(
        False,
        description='Confirm that deleting a shared directory and its contents affects all members.',
    ),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    await _verify_knowledge_write_access(id, user, db)
    await _verify_directory_in_knowledge(id, dir_id, db)

    # Collect before the cleanup recycles the KnowledgeFile rows
    files = [] if move_files else await Knowledges.get_files_by_id_and_directory_id(id, dir_id, db=db)

    from open_webui.utils.resource_service import knowledge_cleanup
    await knowledge_cleanup(user, id, directory_ids=[dir_id], move_files=move_files, confirm_shared=confirm_shared)

    await publish_event(
        request,
        EVENTS.KNOWLEDGE_DIRECTORY_DELETED,
        actor=user,
        subject_id=dir_id,
        data={'knowledge_id': id, 'move_files': move_files},
    )
    return {'status': True, 'file_ids': [file.id for file in files]}


@router.post('/{id}/file/move')
async def move_file_in_knowledge(
    request: Request,
    id: str,
    form_data: KnowledgeFileMoveForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    await _verify_knowledge_write_access(id, user, db)

    # Verify file belongs to this knowledge base
    if not await Knowledges.has_file(knowledge_id=id, file_id=form_data.file_id, db=db):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    await _verify_directory_in_knowledge(id, form_data.directory_id, db, detail='Target directory not found.')

    success = await Knowledges.move_file_to_directory(
        knowledge_id=id,
        file_id=form_data.file_id,
        directory_id=form_data.directory_id,
        db=db,
    )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail='Failed to move file.',
        )
    await publish_event(
        request,
        EVENTS.KNOWLEDGE_FILE_MOVED,
        actor=user,
        subject_id=form_data.file_id,
        data={'knowledge_id': id, 'directory_id': form_data.directory_id},
    )
    return {'status': True}

############################
# Version 2 knowledge folder import
############################


@router.post('/{id}/import/file')
async def import_knowledge_file(
    request: Request,
    id: str,
    file: UploadFile = FastAPIFile(...),
    directory_id: Optional[str] = Form(None),
    source_path: str = Form(...),
    source_hash: str = Form(...),
    operation_id: str = Form(...),
    kind: str = Form(...),
    index_text: Optional[str] = Form(None),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    from open_webui.models.files import FileForm
    from open_webui.models.knowledge import KnowledgeFile
    from open_webui.internal.db import get_async_db
    from open_webui.utils.knowledge_import_lifecycle import (
        LEASE_SECONDS, META_KEY, file_id_for, recover_expired, renew, validate_managed_file,
    )
    from sqlalchemy import update

    def fail(code, stage, message, status_code=400, file_id=None, cleanup_status='not_needed'):
        detail = {'code': code, 'stage': stage, 'message': message, 'operation_id': operation_id,
                  'cleanup_status': cleanup_status}
        if file_id:
            detail['file_id'] = file_id
        return HTTPException(status_code=status_code, detail=detail)

    try:
        await _verify_knowledge_write_access(id, user, db)
        await _verify_directory_in_knowledge(id, directory_id, db)
    except HTTPException as exc:
        raise fail('access_denied', 'authorization', str(exc.detail), exc.status_code)
    try:
        if str(uuid.UUID(operation_id)) != operation_id:
            raise ValueError()
    except ValueError:
        raise fail('invalid_operation', 'validation', 'Invalid operation ID', 422)
    if not re.fullmatch(r'[a-f0-9]{64}', source_hash):
        raise fail('invalid_hash', 'validation', 'Invalid source hash', 422)
    try:
        normalized = _normalize_directory_path(source_path)
    except HTTPException:
        raise fail('invalid_path', 'validation', 'Invalid source path', 422)
    if normalized != source_path or not file.filename or '/' in file.filename or '\\' in file.filename:
        raise fail('invalid_path', 'validation', 'Invalid source path or filename', 422)
    extension = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
    image_exts = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'avif', 'ico', 'tiff', 'tif', 'heic', 'heif'}
    content_type = (file.content_type or '').lower().split(';', 1)[0]
    if kind == 'markdown':
        if extension not in {'md', 'markdown', 'txt'} or content_type not in {'text/markdown', 'text/plain', 'application/octet-stream'}:
            raise fail('invalid_type', 'validation', 'Expected a Markdown file', 422)
        if index_text is None or not index_text.strip():
            raise fail('empty_index_text', 'validation', 'Index text must not be empty', 422)
    elif kind == 'image':
        if extension not in image_exts or not (content_type.startswith('image/') or content_type == 'application/octet-stream') or index_text is not None:
            raise fail('invalid_type', 'validation', 'Expected an image without index text', 422)
    else:
        raise fail('invalid_type', 'validation', 'Unsupported import kind', 422)
    maximum = await Config.get('rag.file.max_size')
    max_bytes = int(maximum) * 1024 * 1024 if maximum else None
    contents = await file.read(max_bytes + 1 if max_bytes else -1)
    if not contents:
        raise fail('empty_file', 'validation', 'File is empty', 422)
    if max_bytes and len(contents) > max_bytes:
        raise fail('file_too_large', 'validation', 'File exceeds the configured size limit', 413)

    file_id = file_id_for(user.id, id, operation_id)
    identity = {'source_path': source_path, 'source_hash': source_hash, 'kind': kind,
                'directory_id': directory_id or None, 'filename': file.filename}
    existing = await Files.get_file_by_id(file_id, db=db)
    if existing:
        state = (existing.meta or {}).get(META_KEY) or {}
        if state.get('identity') != identity or state.get('owner_id') != user.id or state.get('knowledge_id') != id:
            raise fail('operation_conflict', 'confirmation', 'Operation inputs do not match', 409, file_id)
        if state.get('state') == 'completed' and await Knowledges.has_file(id, file_id, db=db):
            return {'file_id': file_id, 'directory_id': directory_id or None, 'source_path': source_path,
                    'operation_id': operation_id, 'status': 'completed', 'indexed': kind == 'markdown'}
        raise fail('operation_unconfirmed', 'confirmation', 'Operation is not confirmed; check its status', 409, file_id, 'pending')

    try:
        target = Storage.prepare_upload(f'{file_id}.{extension}')
    except Exception:
        raise fail('provider_unsupported', 'reservation', 'Storage does not support prepared imports', 503)
    token = str(uuid.uuid4())
    managed = {'version': 1, 'owner_id': user.id, 'knowledge_id': id, 'operation_id': operation_id,
               'target': target, 'identity': identity, 'state': 'reserved', 'lease_until': int(time.time()) + LEASE_SECONDS,
               'lease_token': token, 'generation': 1}
    meta = {'name': file.filename, 'content_type': content_type, 'size': len(contents), 'file_hash': source_hash,
            'data': {'markdown_import': {'version': 2, 'source_path': source_path, 'content_hash': source_hash,
                                        'operation_id': operation_id, 'reference_format': 'file-url'}}, META_KEY: managed}
    try:
        reserved = await Files.insert_new_file(user.id, FileForm(id=file_id, filename=file.filename,
                    path=target['primary_path'], data={'status': 'uploading'}, meta=meta), db=db)
        if not reserved:
            await db.rollback()
            other = await Files.get_file_by_id(file_id, db=db)
            if other:
                raise fail('operation_unconfirmed', 'confirmation', 'Operation already exists; check its status', 409, file_id, 'pending')
            raise fail('reservation_failed', 'reservation', 'Could not reserve import file', 503)
        async with get_async_db() as confirm_db:
            confirmed = await Files.get_file_by_id(file_id, db=confirm_db)
        if not confirmed or (confirmed.meta or {}).get(META_KEY) != managed or confirmed.path != target['primary_path']:
            raise fail('reservation_unconfirmed', 'reservation', 'Could not confirm import reservation', 503, file_id, 'pending')
    except HTTPException:
        raise
    except Exception:
        await db.rollback()
        raise fail('reservation_failed', 'reservation', 'Could not reserve import file', 503)

    stage = 'upload'
    stop = asyncio.Event()

    async def heartbeat():
        while True:
            try:
                await asyncio.wait_for(stop.wait(), timeout=30)
                return
            except asyncio.TimeoutError:
                if not await renew(file_id, token, 1):
                    return

    pulse = asyncio.create_task(heartbeat())
    try:
        if not await renew(file_id, token, 1, state='uploading'):
            raise RuntimeError('Import lease lost')
        _, written_path = await asyncio.to_thread(Storage.upload_prepared, io.BytesIO(contents), target, {})
        if written_path != target['primary_path'] or not await renew(file_id, token, 1, state='processing'):
            raise RuntimeError('Upload target mismatch or import lease lost')
        await _verify_knowledge_write_access(id, user, db)
        await _verify_directory_in_knowledge(id, directory_id, db)
        if kind == 'markdown':
            stage = 'index'
            with trusted_knowledge_import(
                file_id=file_id,
                owner_id=user.id,
                knowledge_id=id,
                collection_name=id,
                lease_token=token,
                generation=1,
            ):
                result = await process_file(
                    request,
                    ProcessFileForm(file_id=file_id, content=index_text, collection_name=id),
                    user=user,
                    db=db,
                )
            if not result or result.get('status') is not True or result.get('collection_name') != id:
                raise RuntimeError('Indexing was not confirmed')
        stage = 'attach'
        # The fenced File update and relation insert commit together. Both the
        # recovery claimant and this finalizer contend on the same File row.
        async with get_async_db() as session:
            await _verify_knowledge_write_access(id, user, session)
            await _verify_directory_in_knowledge(id, directory_id, session)
            row = await session.get(File, file_id)
            current = validate_managed_file(row) if row else None
            now = int(time.time())
            if not current or current.get('state') != 'processing':
                raise RuntimeError('Import lease lost')
            finished = {**current, 'state': 'completed', 'lease_until': 0}
            fenced = await session.execute(update(File).where(
                File.id == file_id, File.meta[META_KEY]['lease_token'].as_string() == token,
                File.meta[META_KEY]['generation'].as_integer() == 1,
                File.meta[META_KEY]['state'].as_string() == 'processing',
                File.meta[META_KEY]['lease_until'].as_integer() >= now,
            ).values(meta={**row.meta, META_KEY: finished}, data={**(row.data or {}), 'status': 'completed'}, updated_at=now))
            if fenced.rowcount != 1:
                raise RuntimeError('Import lease lost')
            session.add(KnowledgeFile(id=str(uuid.uuid4()), knowledge_id=id, file_id=file_id,
                                     directory_id=directory_id or None, user_id=user.id, created_at=now, updated_at=now))
            await session.commit()
            if not await Knowledges.has_file(id, file_id, db=session):
                raise RuntimeError('File association not confirmed')
        return {'file_id': file_id, 'directory_id': directory_id or None, 'source_path': source_path,
                'operation_id': operation_id, 'status': 'completed', 'indexed': kind == 'markdown'}
    except Exception as exc:
        log.warning('Import %s failed at %s: %s', operation_id, stage, exc)
        async with get_async_db() as session:
            row = await session.get(File, file_id)
            current = validate_managed_file(row) if row else None
            if current and current.get('state') in ('reserved', 'uploading', 'processing'):
                failed = {**current, 'state': 'failed', 'lease_until': 0}
                await session.execute(update(File).where(
                    File.id == file_id, File.meta[META_KEY]['lease_token'].as_string() == token,
                    File.meta[META_KEY]['generation'].as_integer() == 1,
                    File.meta[META_KEY]['state'].as_string() == current['state'],
                ).values(meta={**row.meta, META_KEY: failed}, data={**(row.data or {}), 'status': 'failed'}))
                await session.commit()
        try:
            tasks = await recover_expired()
            for task_id in tasks:
                from open_webui.utils.resource_service import run_task
                await run_task(task_id)
        except Exception:
            log.exception('Import cleanup deferred')
        raise fail('import_failed', stage, 'Import failed; cleanup is pending', 502, file_id, 'pending')
    finally:
        stop.set()
        await pulse


@router.get('/{id}/import/operations/{operation_id}')
async def get_knowledge_import_operation(
    id: str, operation_id: str, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session),
):
    from open_webui.utils.knowledge_import_lifecycle import META_KEY, file_id_for
    from open_webui.utils.resource_visibility import including_recycled

    try:
        operation_id = str(uuid.UUID(operation_id))
    except ValueError:
        raise HTTPException(404, 'Import operation not found')
    await _verify_knowledge_write_access(id, user, db)
    file_id = file_id_for(user.id, id, operation_id)
    with including_recycled():
        file = await Files.get_file_by_id(file_id, db=db)
        managed = (file.meta or {}).get(META_KEY) if file else None
        if not managed or managed.get('owner_id') != user.id or managed.get('knowledge_id') != id:
            raise HTTPException(404, 'Import operation not found')
        identity = managed.get('identity') or {}
        state = managed.get('state')
        linked = state == 'completed' and await Knowledges.has_file(id, file_id, db=db)
        return {'file_id': file_id, 'directory_id': identity.get('directory_id'),
                'source_path': identity.get('source_path'), 'operation_id': operation_id,
                'status': 'completed' if linked else 'unconfirmed',
                'indexed': bool(linked and identity.get('kind') == 'markdown')}
