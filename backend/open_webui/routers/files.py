import asyncio
import errno
import hashlib
import io
import logging
import os
import tempfile
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse, StreamingResponse
from open_webui.config import (
    BYPASS_ADMIN_ACCESS_CONTROL,
    CACHE_DIR,
    STORAGE_LOCAL_CACHE,
    STORAGE_PROVIDER,
    UPLOAD_DIR,
    THREAD_POOL_SIZE,
)
from open_webui.constants import ERROR_MESSAGES
from open_webui.events import EVENTS, publish_event
from open_webui.internal.db import get_async_db_context, get_async_session
from open_webui.models.access_grants import AccessGrants
from open_webui.models.channels import Channels
from open_webui.models.chats import Chats
from open_webui.models.config import Config
from open_webui.models.files import (
    FileForm,
    FileListResponse,
    FileModel,
    FileModelResponse,
    Files,
)
from open_webui.models.groups import Groups
from open_webui.models.knowledge import Knowledges
from open_webui.models.users import Users
from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT
from open_webui.routers.audio import transcribe
from open_webui.routers.knowledge import check_knowledge_upload_limits
from open_webui.routers.retrieval import ProcessFileForm, index_file, process_file
from open_webui.storage.provider import Storage
from open_webui.utils.auth import get_admin_user, get_verified_user
from open_webui.utils.misc import strict_match_mime_type
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)

router = APIRouter()


from open_webui.utils.access_control.files import check_knowledge_import_access, has_access_to_file
from open_webui.utils.knowledge_import_lifecycle import has_managed_marker
from open_webui.utils.json_codec import JSONCodec
from open_webui.utils.legacy_office_preview import convert_legacy_ppt_to_pptx


def _private_cache_headers(file) -> dict[str, str]:
    if has_managed_marker(file):
        return {'Cache-Control': 'private, no-store'}
    return {}


def _mark_private_response(response: Response, file) -> None:
    response.headers.update(_private_cache_headers(file))


async def _can_access_file(
    file,
    user,
    access_type: str,
    id: str,
    db: AsyncSession | None = None,
) -> bool:
    """Route-level access gate that never lets file ownership bypass a v2 import."""
    v2_verdict = await check_knowledge_import_access(file, user, access_type, db=db)
    if v2_verdict is not None:
        return v2_verdict
    return bool(
        file.user_id == user.id
        or user.role == 'admin'
        or await has_access_to_file(id, access_type, user, db=db)
    )

# Leave half of the worker threads free for uploads while knowledge base syncs queue up.
_knowledge_processing_semaphore: asyncio.Semaphore = asyncio.Semaphore(
    max((THREAD_POOL_SIZE if THREAD_POOL_SIZE and THREAD_POOL_SIZE > 0 else min(32, (os.cpu_count() or 1) + 4)) // 2, 1)
)

# Upload File
# What was entrusted here was given in good faith. Let it
# be returned the same way, whole and undiminished.


def _is_text_file(file_path: str, chunk_size: int = 8192) -> bool:
    """Check if a file is likely a text file by reading a chunk and decoding it.

    Tries UTF-8 first, then falls back to Latin-1 (which accepts every byte
    in 0x00–0xFF) so that legacy-encoded files from Windows environments are
    not misclassified as binary.

    This catches files whose extensions are mis-mapped by mimetypes/browsers
    (e.g. TypeScript .ts → video/mp2t) without maintaining an extension whitelist.
    """
    try:
        resolved = Storage.get_file(file_path)
        with open(resolved, 'rb') as f:
            chunk = f.read(chunk_size)
        if not chunk:
            return False
        # Null bytes are a strong indicator of binary content
        if b'\x00' in chunk:
            return False
        try:
            chunk.decode('utf-8')
        except UnicodeDecodeError:
            # Latin-1 always succeeds (every byte is valid), so this
            # effectively just means "the file has no null bytes and is
            # therefore likely text, even if not valid UTF-8".
            chunk.decode('latin-1')
        return True
    except Exception:
        return False


def _cleanup_local_cache(file_path: str) -> None:
    """Remove the local cached copy of a cloud-stored file after processing."""
    if STORAGE_LOCAL_CACHE or STORAGE_PROVIDER == 'local':
        return
    try:
        local_filename = os.path.basename(file_path)
        local_path = os.path.join(UPLOAD_DIR, local_filename)
        if os.path.isfile(local_path):
            os.remove(local_path)
            log.debug('Cleaned up local cache: %s', local_path)
    except OSError as e:
        log.warning(f'Failed to clean up local cache for {file_path}: {e}')


def _matches_configured_mime_type(supported: list[str] | str, content_type: str) -> bool:
    if isinstance(supported, str):
        supported = supported.split(',')
    supported = [item.strip() for item in (supported or []) if item.strip()]
    if not supported:
        return False
    return bool(strict_match_mime_type(supported, content_type))


def _media_supported_for_extraction(
    content_extraction_engine: str | None, supported: list[str] | str | None, content_type: str
) -> bool:
    if supported is None:
        return content_extraction_engine == 'external'
    return bool(content_extraction_engine and _matches_configured_mime_type(supported, content_type))


async def process_uploaded_file(
    request,
    file,
    file_path,
    file_item,
    file_metadata,
    user,
    db: Optional[AsyncSession] = None,
):
    async def _process_handler(db_session):
        try:
            if file_metadata.get('knowledge_id'):
                await check_knowledge_upload_limits(
                    file_metadata['knowledge_id'],
                    1,
                    file_size=(file_item.meta or {}).get('size'),
                    exclude_file_ids=[file_item.id],
                    db=db_session,
                )
            await Files.update_file_data_by_id(file_item.id, {'status': 'processing'}, db=db_session)
            content_type = file.content_type

            # Detect mis-labeled text files (e.g. .ts → video/mp2t)
            if content_type and content_type.startswith(('image/', 'video/')):
                if _is_text_file(file_path):
                    content_type = 'text/plain'

            stt_supported = await Config.get('audio.stt.supported_content_types', [])
            content_extraction_engine = await Config.get('rag.content_extraction_engine')
            content_extraction_supported_media_mime_types = await Config.get(
                'rag.content_extraction.supported_media_mime_types'
            )

            if content_type and strict_match_mime_type(stt_supported, content_type):
                # Audio / STT-supported files → transcribe then index
                file_path_processed = await asyncio.to_thread(Storage.get_file, file_path)
                result = await transcribe(
                    request,
                    file_path_processed,
                    file_metadata,
                    user,
                )
                await index_file(
                    request,
                    ProcessFileForm(file_id=file_item.id, content=result.get('text', '')),
                    user=user,
                    db=db_session,
                )

            elif (
                content_type
                and content_type.startswith(('image/', 'video/'))
                and not _media_supported_for_extraction(
                    content_extraction_engine, content_extraction_supported_media_mime_types, content_type
                )
            ):
                if content_type.startswith('video/'):
                    # Keep videos for multimodal processing; text extraction can time out detecting their encoding.
                    log.info('Video file detected (%s), skipping text extraction', content_type)
                else:
                    raise Exception(f'File type {content_type} is not supported for processing')

            else:
                # Documents, or media files explicitly enabled for the
                # configured content extraction engine.
                if not content_type:
                    log.info('File type %s is not provided, but trying to process anyway', file.content_type)
                await index_file(
                    request,
                    ProcessFileForm(file_id=file_item.id),
                    user=user,
                    db=db_session,
                )

            # Auto-link to Knowledge Collection when uploaded from one (#24807).
            # Mirrors POST /knowledge/{id}/file/add so linking doesn't depend
            # on the frontend staying connected after upload.
            knowledge_id = file_metadata.get('knowledge_id')
            if knowledge_id:
                try:
                    # Gate like POST /knowledge/{id}/file/add: a client-supplied
                    # metadata.knowledge_id must not let a non-writer attach files (CWE-862/863).
                    knowledge = await Knowledges.get_knowledge_by_id(id=knowledge_id, db=db_session)
                    can_write = bool(knowledge) and (
                        knowledge.user_id == user.id
                        or user.role == 'admin'
                        or await AccessGrants.has_access(
                            user_id=user.id,
                            resource_type='knowledge',
                            resource_id=knowledge.id,
                            permission='write',
                            db=db_session,
                        )
                    )
                    if not can_write:
                        log.warning(
                            f'Refusing to auto-link file {file_item.id} to knowledge '
                            f'{knowledge_id}: user {user.id} lacks write access'
                        )
                    else:
                        directory_id = file_metadata.get('directory_id') or None
                        if directory_id:
                            directory = await Knowledges.get_directory_by_id(directory_id, db=db_session)
                            if not directory or directory.knowledge_id != knowledge_id:
                                log.warning(
                                    'Ignoring directory %s: not a directory of knowledge %s', directory_id, knowledge_id
                                )
                                directory_id = None

                        knowledge_file = await Knowledges.add_file_to_knowledge_by_id(
                            knowledge_id=knowledge_id,
                            file_id=file_item.id,
                            user_id=user.id,
                            directory_id=directory_id,
                            db=db_session,
                        )
                        if not knowledge_file:
                            raise Exception(f'Failed to link file {file_item.id} to knowledge {knowledge_id}')
                        try:
                            await index_file(
                                request,
                                ProcessFileForm(file_id=file_item.id, collection_name=knowledge_id),
                                user=user,
                                db=db_session,
                            )
                        except Exception:
                            await Knowledges.remove_file_from_knowledge_by_id(knowledge_id, file_item.id, db=db_session)
                            raise
                        log.info('Linked file %s to knowledge %s', file_item.id, knowledge_id)
                except Exception as e:
                    log.warning(f'Failed to link file {file_item.id} to knowledge {knowledge_id}: {e}')
                    raise

            # Completion includes the durable knowledge link, when requested.
            await Files.update_file_data_by_id(file_item.id, {'status': 'completed', 'error': None}, db=db_session)

        except Exception as e:
            log.error(f'Error processing file: {file_item.id}')
            await Files.update_file_data_by_id(
                file_item.id,
                {
                    'status': 'failed',
                    'error': str(e.detail) if hasattr(e, 'detail') else str(e),
                },
                db=db_session,
            )

    try:
        if db:
            await _process_handler(db)
        else:
            async with get_async_db_context() as db_session:
                await _process_handler(db_session)
    finally:
        _cleanup_local_cache(file_path)


@router.post('/', response_model=FileModelResponse)
async def upload_file(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    metadata: Optional[dict | str] = Form(None),
    process: bool = Query(True),
    process_in_background: bool = Query(True),
    managed_temporary: bool = Query(False),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    result = await upload_file_handler(
        request,
        file=file,
        metadata=metadata,
        process=process,
        process_in_background=process_in_background,
        managed_temporary=managed_temporary,
        user=user,
        background_tasks=background_tasks,
        db=db,
    )

    if isinstance(result, dict):
        result_id = result.get('id')
        result_filename = result.get('filename')
        result_meta = result.get('meta') or {}
    else:
        result_id = result.id
        result_filename = result.filename
        result_meta = result.meta or {}

    result_content_type = (
        result_meta.get('content_type') if isinstance(result_meta, dict) else getattr(result_meta, 'content_type', None)
    )
    await publish_event(
        request,
        EVENTS.FILE_UPLOADED,
        actor=user,
        subject_id=result_id,
        data={'filename': result_filename, 'content_type': result_content_type},
    )
    return result


async def upload_file_handler(
    request: Request,
    file: UploadFile = File(...),
    metadata: Optional[dict | str] = Form(None),
    process: bool = Query(True),
    process_in_background: bool = Query(True),
    managed_temporary: bool = False,
    user=Depends(get_verified_user),
    background_tasks: Optional[BackgroundTasks] = None,
    db: Optional[AsyncSession] = None,
):
    log.info('file.content_type: %s %s', file.content_type, process)

    if isinstance(metadata, str):
        try:
            metadata = JSONCodec.loads(metadata)
        except JSONCodec.JSONDecodeError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ERROR_MESSAGES.DEFAULT('Invalid metadata format'),
            )
    file_metadata = metadata if metadata else {}

    try:
        unsanitized_filename = file.filename
        filename = os.path.basename(unsanitized_filename)

        file_extension = os.path.splitext(filename)[1]
        # Remove the leading dot from the file extension and lowercase it
        file_extension = file_extension[1:].lower() if file_extension else ''

        allowed_file_extensions = await Config.get('rag.file.allowed_extensions')
        if process and allowed_file_extensions:
            allowed_file_extensions = [ext for ext in allowed_file_extensions if ext]

            if file_extension not in allowed_file_extensions:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=ERROR_MESSAGES.DEFAULT(f'File type {file_extension} is not allowed'),
                )

        knowledge_id = file_metadata.get('knowledge_id')
        if knowledge_id:
            knowledge = await Knowledges.get_knowledge_by_id(knowledge_id, db=db)
            if not knowledge or not (
                knowledge.user_id == user.id
                or user.role == 'admin'
                or await AccessGrants.has_access(
                    user_id=user.id, resource_type='knowledge', resource_id=knowledge_id, permission='write', db=db
                )
            ):
                raise HTTPException(403, ERROR_MESSAGES.ACCESS_PROHIBITED)
            await check_knowledge_upload_limits(knowledge_id, 1, batch=True, file_size=file.size, db=db)

        # Prefer readable storage names for admins, but fall back if the filesystem rejects it.
        id = str(uuid.uuid4())
        name = filename
        filename = f'{id}_{filename}'
        tags = {
            'OpenWebUI-User-Email': user.email,
            'OpenWebUI-User-Id': user.id,
            'OpenWebUI-User-Name': user.name,
            'OpenWebUI-File-Id': id,
        }
        try:
            contents, file_path = await asyncio.to_thread(Storage.upload_file, file.file, filename, tags)
        except OSError as e:
            if e.errno != errno.ENAMETOOLONG:
                log.exception(e)
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=ERROR_MESSAGES.DEFAULT(e.strerror or 'Error uploading file'),
                )

            file.file.seek(0)
            filename = f'{id}.{file_extension}' if file_extension else id
            try:
                contents, file_path = await asyncio.to_thread(Storage.upload_file, file.file, filename, tags)
            except OSError as e:
                log.exception(e)
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=ERROR_MESSAGES.DEFAULT(e.strerror or 'Error uploading file'),
                )
        max_size = await Config.get('rag.file.max_size')
        if max_size and len(contents) > int(max_size) * 1024 * 1024:
            await asyncio.to_thread(Storage.delete_file, file_path)
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=ERROR_MESSAGES.FILE_TOO_LARGE(size=f'{max_size} MB'),
            )

        if knowledge_id:
            try:
                await check_knowledge_upload_limits(knowledge_id, 0, file_size=len(contents), db=db)
            except HTTPException:
                await asyncio.to_thread(Storage.delete_file, file_path)
                raise

        # SHA-256 of raw uploaded bytes for incremental sync diffing.
        # If the client pre-computed and sent file_hash, use that.
        file_hash = file_metadata.get('file_hash') or await asyncio.to_thread(
            lambda: hashlib.sha256(contents).hexdigest()
        )

        file_item = await Files.insert_new_file(
            user.id,
            FileForm(
                **{
                    'id': id,
                    'filename': name,
                    'path': file_path,
                    'data': {
                        **({'status': 'pending'} if process else {}),
                    },
                    'meta': {
                        'name': name,
                        'content_type': (file.content_type if isinstance(file.content_type, str) else None),
                        'size': len(contents),
                        'file_hash': file_hash,
                        'data': file_metadata,
                        **({'resource_temporary': True, 'resource_draft_active': False} if managed_temporary is True else {}),
                    },
                }
            ),
            db=db,
        )

        if 'channel_id' in file_metadata:
            channel = await Channels.get_channel_by_id_and_user_id(file_metadata['channel_id'], user.id, db=db)
            if channel:
                await Channels.add_file_to_channel_by_id(channel.id, file_item.id, user.id, db=db)

        if process:
            if background_tasks and process_in_background:

                async def _background_handler():
                    async with _knowledge_processing_semaphore if knowledge_id else nullcontext():
                        await process_uploaded_file(
                            request,
                            file,
                            file_path,
                            file_item,
                            file_metadata,
                            user,
                        )

                background_tasks.add_task(_background_handler)
                return {'status': True, **file_item.model_dump()}
            else:
                await process_uploaded_file(
                    request,
                    file,
                    file_path,
                    file_item,
                    file_metadata,
                    user,
                    db=db,
                )
                return {'status': True, **file_item.model_dump()}
        else:
            if file_item:
                return file_item
            else:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=ERROR_MESSAGES.DEFAULT('Error uploading file'),
                )

    except HTTPException as e:
        raise e
    except Exception as e:
        log.exception(e)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                ERROR_MESSAGES.EMPTY_CONTENT
                if isinstance(e, ValueError) and e.args == (ERROR_MESSAGES.EMPTY_CONTENT,)
                else ERROR_MESSAGES.DEFAULT('Error uploading file')
            ),
        )


# List Files


PAGE_SIZE = 50


@router.get('/', response_model=FileListResponse)
async def list_files(
    user=Depends(get_verified_user),
    page: int = Query(1, ge=1, description='Page number (1-indexed)'),
    content: bool = Query(True),
    db: AsyncSession = Depends(get_async_session),
):
    skip = (page - 1) * PAGE_SIZE
    user_id = None if (user.role == 'admin' and BYPASS_ADMIN_ACCESS_CONTROL) else user.id

    result = await Files.get_file_list(user_id=user_id, skip=skip, limit=PAGE_SIZE, db=db)

    if not content:
        for file in result.items:
            if file.data and 'content' in file.data:
                del file.data['content']

    return result


# Search Files


async def _search_files(filename: str, content: bool, skip: int, limit: int, user_id: str | None, db: AsyncSession):
    files = await Files.search_files(user_id=user_id, filename=filename, skip=skip, limit=limit, db=db)
    if not content:
        for file in files:
            if file.data and 'content' in file.data:
                del file.data['content']
    return files


@router.get('/search', response_model=list[FileModelResponse])
async def search_files(
    filename: str = Query(
        ...,
        description="Filename pattern to search for. Supports wildcards such as '*.txt'",
    ),
    content: bool = Query(True),
    skip: int = Query(0, ge=0, description='Number of files to skip'),
    limit: int = Query(100, ge=1, le=1000, description='Maximum number of files to return'),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    user_id = None if (user.role == 'admin' and BYPASS_ADMIN_ACCESS_CONTROL) else user.id
    files = await _search_files(filename, content, skip, limit, user_id, db)
    if not files:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='No files found matching the pattern.',
        )
    return files


@router.get('/user/search', response_model=list[FileModelResponse])
async def search_user_files(
    filename: str = Query('*'),
    content: bool = Query(False),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=1000),
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    return await _search_files(filename, content, skip, limit, user.id, db)


# Count Files


@router.get('/count', response_model=int)
async def count_files(
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    user_id = None if (user.role == 'admin' and BYPASS_ADMIN_ACCESS_CONTROL) else user.id
    return await Files.count_files_by_user_id(user_id=user_id, db=db)


@router.get('/user/count', response_model=int)
async def count_user_files(
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    return await Files.count_files_by_user_id(user_id=user.id, db=db)


# Delete All Files


@router.delete('/all')
async def delete_all_files(
    request: Request, user=Depends(get_admin_user), db: AsyncSession = Depends(get_async_session)
):
    raise HTTPException(status_code=409, detail='Use Resources & Storage with an impact preview; bulk resets bypass retention and reference protection')


# Get File By Id


@router.get('/{id}', response_model=Optional[FileModel], response_model_exclude_none=True)
async def get_file_by_id(
    id: str,
    response: Response,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    file = await Files.get_file_by_id(id, db=db)

    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if await _can_access_file(file, user, 'read', id, db=db):
        _mark_private_response(response, file)
        if (file.meta or {}).get('knowledge_import_lifecycle'):
            file = file.model_copy(update={'path': None, 'meta': {k: v for k, v in file.meta.items() if k != 'knowledge_import_lifecycle'}})
        return file
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


@router.get('/{id}/process/status')
async def get_file_process_status(
    id: str,
    response: Response,
    stream: bool = Query(False),
    user=Depends(get_verified_user),
):
    # Let DB helpers own short-lived sessions so remote calls and streams do not hold pool connections.
    file = await Files.get_file_by_id(id)

    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if await _can_access_file(file, user, 'read', id):
        _mark_private_response(response, file)
        if stream:
            MAX_FILE_PROCESSING_DURATION = 3600 * 2

            async def event_stream(file_id):
                for _ in range(MAX_FILE_PROCESSING_DURATION):
                    file_item = await Files.get_file_by_id(file_id)
                    if file_item:
                        if not await _can_access_file(file_item, user, 'read', file_id):
                            yield f'data: {JSONCodec.dumps({"status": "error", "error": "access_denied"})}\n\n'
                            break
                        data = file_item.model_dump().get('data', {})
                        status = data.get('status')

                        if status:
                            event = {'status': status}
                            if status == 'failed':
                                event['error'] = data.get('error')

                            yield f'data: {JSONCodec.dumps(event)}\n\n'
                            if status in ('completed', 'failed'):
                                break
                        else:
                            # Legacy
                            break
                    else:
                        yield f'data: {JSONCodec.dumps({"status": "not_found"})}\n\n'
                        break

                    await asyncio.sleep(1)

            return StreamingResponse(
                event_stream(file.id),
                media_type='text/event-stream',
                headers=_private_cache_headers(file),
            )
        else:
            return {'status': file.data.get('status', 'pending')}
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


# Get File Data Content By Id


@router.get('/{id}/data/content')
async def get_file_data_content_by_id(
    id: str,
    response: Response,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    file = await Files.get_file_by_id(id, db=db)

    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if await _can_access_file(file, user, 'read', id, db=db):
        _mark_private_response(response, file)
        return {'content': file.data.get('content', '')}
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


# Text formats whose stored original bytes can be replaced in place together
# with the extracted/indexed text (kept in sync with open-webui-mcp editing).
_TEXT_EDIT_EXTS = {
    '.md', '.markdown', '.txt', '.text', '.rst', '.csv', '.tsv', '.json',
    '.yaml', '.yml', '.xml', '.html', '.htm', '.css', '.js', '.ts', '.jsx',
    '.tsx', '.py', '.c', '.h', '.cpp', '.hpp', '.java', '.go', '.rs', '.sh',
    '.sql', '.log', '.ini', '.cfg', '.conf', '.toml', '.srt', '.vtt', '.tex',
}


async def _sync_text_file_original(db, file, content: str):
    meta = file.meta or {}
    filename = file.filename or meta.get('name') or ''
    ext = os.path.splitext(filename)[1].lower()
    content_type = str(meta.get('content_type') or '').lower()
    if not (ext in _TEXT_EDIT_EXTS or content_type.startswith('text/')):
        return file
    if not file.path:
        return file
    data = content.encode('utf-8')
    if STORAGE_PROVIDER == 'local':
        resolved = await asyncio.to_thread(Storage.get_file, file.path)

        def _write():
            directory = os.path.dirname(resolved) or '.'
            os.makedirs(directory, exist_ok=True)
            tmp = os.path.join(directory, f'.{os.path.basename(resolved)}.{uuid.uuid4().hex}.tmp')
            with open(tmp, 'wb') as fh:
                fh.write(data)
            os.replace(tmp, resolved)

        await asyncio.to_thread(_write)
    else:
        await asyncio.to_thread(Storage.upload_file, io.BytesIO(data), os.path.basename(file.path), {})
    updated = await Files.update_file_metadata_by_id(
        file.id,
        {'size': len(data), 'file_hash': hashlib.sha256(data).hexdigest()},
        db=db,
    )
    return updated or file



# Update File Data Content By Id


class ContentForm(BaseModel):
    content: str


@router.post('/{id}/data/content/update')
async def update_file_data_content_by_id(
    request: Request,
    id: str,
    form_data: ContentForm,
    response: Response,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    file = await Files.get_file_by_id(id, db=db)

    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if await _can_access_file(file, user, 'write', id, db=db):
        _mark_private_response(response, file)
        from open_webui.utils.document_library import is_document_managed, shares_original_path

        if await is_document_managed(id, db=db) or await shares_original_path(db, file):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    'code': 'document_managed',
                    'message': 'Use PUT /api/v1/knowledge/{knowledge_id}/documents/{file_id} to edit this versioned document.',
                },
            )
        max_size = await Config.get('rag.file.max_size')
        if max_size and len(form_data.content.encode('utf-8')) > int(max_size) * 1024 * 1024:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=ERROR_MESSAGES.FILE_TOO_LARGE(size=f'{max_size} MB'),
            )
        try:
            await process_file(
                request,
                ProcessFileForm(file_id=id, content=form_data.content),
                user=user,
                db=db,
            )
        except Exception as e:
            log.exception(e)
            log.error(f'Error processing file: {id}')
            raise HTTPException(
                status_code=500, detail='Failed to process indexed text. Your changes were not fully indexed.'
            ) from e
        try:
            # Keep the downloadable original bytes in sync with the edited text.
            file = await _sync_text_file_original(db, file, form_data.content)
            file = await Files.get_file_by_id(id=id, db=db)
        except Exception as e:
            log.exception(e)
            log.error(f'Error syncing original file content: {id}')
            raise HTTPException(
                status_code=500,
                detail='Indexed text was saved, but updating the original file failed. Retry saving to complete it.',
            ) from e

        # Propagate content change to all knowledge collections referencing
        # this file.  Without this the old embeddings remain in the knowledge
        # collection and RAG returns both stale and current data (#20558).
        knowledges = await Knowledges.get_knowledges_by_file_id(id, db=db)
        failed_collections = []
        for knowledge in knowledges:
            try:
                old_vectors = await ASYNC_VECTOR_DB_CLIENT.query(collection_name=knowledge.id, filter={'file_id': id})
                old_vector_ids = old_vectors.ids[0] if old_vectors and old_vectors.ids else []

                # Re-add from the now-updated file-{file_id} collection before
                # removing old vectors, so a failed reindex keeps the KB usable.
                await process_file(
                    request,
                    ProcessFileForm(file_id=id, collection_name=knowledge.id),
                    user=user,
                    db=db,
                )
                if old_vector_ids:
                    await ASYNC_VECTOR_DB_CLIENT.delete(collection_name=knowledge.id, ids=old_vector_ids)
            except Exception as e:
                log.warning(f'Failed to update knowledge {knowledge.id} after content change for file {id}: {e}')
                failed_collections.append(knowledge.id)

        await publish_event(
            request,
            EVENTS.FILE_CONTENT_UPDATED,
            actor=user,
            subject_id=id,
            data={'content_preview': form_data.content[:300]},
        )
        if failed_collections:
            raise HTTPException(
                status_code=500,
                detail='Indexed text was saved, but some knowledge collections could not be reindexed. Retry saving to complete indexing.',
            )
        return {'content': file.data.get('content', '')}
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


# Get File Content By Id


@router.get('/{id}/content')
async def get_file_content_by_id(
    id: str,
    user=Depends(get_verified_user),
    attachment: bool = Query(False),
    db: AsyncSession = Depends(get_async_session),
):
    file = await Files.get_file_by_id(id, db=db)

    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if await _can_access_file(file, user, 'read', id, db=db):
        try:
            if not file.path:
                raise HTTPException(status_code=404, detail='Original file is unavailable.')
            file_path = await asyncio.to_thread(Storage.get_file, file.path)
            file_path = Path(file_path)

            # Check if the file already exists in the cache
            if file_path.is_file():
                # Handle Unicode filenames
                filename = file.meta.get('name', file.filename)
                encoded_filename = quote(filename)  # RFC5987 encoding

                content_type = file.meta.get('content_type')
                filename = file.meta.get('name', file.filename)
                encoded_filename = quote(filename)
                headers = {}

                if attachment:
                    headers['Content-Disposition'] = f"attachment; filename*=UTF-8''{encoded_filename}"
                else:
                    if content_type == 'application/pdf' or filename.lower().endswith('.pdf'):
                        headers['Content-Disposition'] = f"inline; filename*=UTF-8''{encoded_filename}"
                        content_type = 'application/pdf'
                    elif content_type != 'text/plain':
                        headers['Content-Disposition'] = f"attachment; filename*=UTF-8''{encoded_filename}"

                headers.update(_private_cache_headers(file))
                return FileResponse(file_path, headers=headers, media_type=content_type)

            else:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=ERROR_MESSAGES.NOT_FOUND,
                )
        except HTTPException as e:
            raise e
        except Exception as e:
            log.exception(e)
            log.error('Error getting file content')
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ERROR_MESSAGES.DEFAULT('Error getting file content'),
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


@router.get('/{id}/preview')
async def get_legacy_ppt_preview_by_id(
    id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """Return a .pptx preview for legacy .ppt files.

    The knowledge viewer already renders .pptx slide images. Legacy .ppt files
    need one server-side LibreOffice conversion; doing it here keeps the
    browser free of a second office parser.
    """
    file = await Files.get_file_by_id(id, db=db)
    if not file:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)

    if not await _can_access_file(file, user, 'read', id, db=db):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ERROR_MESSAGES.NOT_FOUND)

    filename = file.meta.get('name', file.filename) if file.meta else file.filename
    content_type = (file.meta or {}).get('content_type')
    if not filename.lower().endswith('.ppt') and content_type != 'application/vnd.ms-powerpoint':
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail='Legacy PPT preview is only available for .ppt files.',
        )

    if not file.path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Original file is unavailable.')

    try:
        cache_dir = CACHE_DIR / 'legacy-ppt-preview'
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_material = f'{file.id}:{file.hash or (file.meta or {}).get("file_hash") or file.updated_at}'
        cache_path = cache_dir / f'{hashlib.sha256(cache_material.encode()).hexdigest()}.pptx'
        if cache_path.is_file() and cache_path.stat().st_size > 0:
            body = cache_path.read_bytes()
        else:
            source_path = await asyncio.to_thread(Storage.get_file, file.path)
            with tempfile.TemporaryDirectory(prefix='open-webui-ppt-preview-') as output_dir:
                converted = await asyncio.to_thread(
                    convert_legacy_ppt_to_pptx, source_path, output_dir
                )
                body = converted.read_bytes()
            cache_tmp = cache_path.with_suffix('.tmp')
            cache_tmp.write_bytes(body)
            cache_tmp.replace(cache_path)
    except HTTPException:
        raise
    except Exception as exc:
        log.warning('Legacy PPT preview failed for %s: %s', id, exc)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc) or 'Unable to generate a legacy PPT preview.',
        ) from exc

    return Response(
        content=body,
        media_type='application/vnd.openxmlformats-officedocument.presentationml.presentation',
        headers={
            'Cache-Control': 'private, no-store',
            'X-OpenWebUI-Preview-Format': 'pptx',
        },
    )


@router.get('/{id}/content/html')
async def get_html_file_content_by_id(
    id: str, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)
):
    file = await Files.get_file_by_id(id, db=db)

    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    file_user = await Users.get_user_by_id(file.user_id, db=db)
    if not file_user or file_user.role != 'admin':
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if await _can_access_file(file, user, 'read', id, db=db):
        try:
            file_path = await asyncio.to_thread(Storage.get_file, file.path)
            file_path = Path(file_path)

            # Check if the file already exists in the cache
            if file_path.is_file():
                log.info('file_path: %s', file_path)
                return FileResponse(file_path, headers=_private_cache_headers(file))
            else:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=ERROR_MESSAGES.NOT_FOUND,
                )
        except HTTPException as e:
            raise e
        except Exception as e:
            log.exception(e)
            log.error('Error getting file content')
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ERROR_MESSAGES.DEFAULT('Error getting file content'),
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


@router.get('/{id}/content/{file_name}')
async def get_file_content_by_id(
    id: str, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)
):
    file = await Files.get_file_by_id(id, db=db)

    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if await _can_access_file(file, user, 'read', id, db=db):
        file_path = file.path

        # Handle Unicode filenames
        filename = file.meta.get('name', file.filename)
        encoded_filename = quote(filename)  # RFC5987 encoding
        headers = {'Content-Disposition': f"attachment; filename*=UTF-8''{encoded_filename}"}
        headers.update(_private_cache_headers(file))

        if file_path:
            file_path = await asyncio.to_thread(Storage.get_file, file_path)
            file_path = Path(file_path)

            # Check if the file already exists in the cache
            if file_path.is_file():
                return FileResponse(file_path, headers=headers)

        # Legacy records can retain a path after their original upload has disappeared.
        # Preserve their indexed text as the download fallback.
        if not file_path or not file_path.is_file():
            # File path doesn’t exist, return the content as .txt if possible
            file_content = file.data.get('content', '')
            file_name = file.filename

            # Create a generator that encodes the file content
            def generator():
                yield file_content.encode('utf-8')

            return StreamingResponse(
                generator(),
                media_type='text/plain',
                headers=headers,
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


# Rename File By Id


class FileRenameForm(BaseModel):
    filename: str


@router.post('/{id}/rename')
async def rename_file_by_id(
    request: Request,
    id: str,
    form_data: FileRenameForm,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    file = await Files.get_file_by_id(id, db=db)

    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if await _can_access_file(file, user, 'write', id, db=db):
        result = await Files.update_file_name_by_id(id, form_data.filename, db=db)
        if result:
            await publish_event(
                request,
                EVENTS.FILE_RENAMED,
                actor=user,
                subject_id=id,
                data={'filename': form_data.filename},
            )
            return result
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ERROR_MESSAGES.DEFAULT('Error renaming file'),
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )


# Delete File By Id


@router.delete('/{id}')
async def delete_file_by_id(
    request: Request, id: str, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)
):
    file = await Files.get_file_by_id(id, db=db)

    if not file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ERROR_MESSAGES.NOT_FOUND,
        )

    if await _can_access_file(file, user, 'write', id, db=db):
        from open_webui.utils.resource_service import legacy_delete
        await legacy_delete(user, 'file', id)
        return {'message': 'File moved to recycle bin'}
    raise HTTPException(status_code=404, detail=ERROR_MESSAGES.NOT_FOUND)
