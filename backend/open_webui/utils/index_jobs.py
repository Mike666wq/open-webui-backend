"""Version-pinned work. A lease covers one item, never a model transaction."""

import asyncio
import hashlib
import json
import logging
import time
from uuid import uuid4

import aiohttp
import httpx
from fastapi import HTTPException
from open_webui.internal.db import get_async_db
from open_webui.models.files import File
from open_webui.models.index_jobs import Generation, Item, Job, Lease
from open_webui.models.knowledge import KnowledgeFile as Link
from open_webui.models.knowledge_documents import (
    KnowledgeDocument as Doc,
)
from open_webui.models.knowledge_documents import (
    KnowledgeDocumentIndex as State,
)
from open_webui.models.knowledge_documents import (
    KnowledgeDocumentVersion as Version,
)
from open_webui.models.users import Users
from open_webui.utils import document_library as library
from open_webui.utils.knowledge_import_lifecycle import has_managed_marker, managed_file_visible_in_knowledge
from open_webui.utils.resource_visibility import visible
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer
from starlette.requests import Request

log = logging.getLogger(__name__)
LEASE_SECONDS = 90
MAX_ATTEMPTS = 3


async def authorize(db, user, kid, permission='write'):
    from open_webui.routers.knowledge_documents import _check_knowledge_access, _get_knowledge_or_404

    if not user or user.role not in ('admin', 'user'):
        raise HTTPException(403, 'Access denied')
    kb = await _get_knowledge_or_404(kid, db)
    await _check_knowledge_access(kb, user, permission, db)
    return kb


async def targets(db, user, kid, ids, permission='write', lock=False):
    kb = await authorize(db, user, kid, permission)
    stmt = (
        select(File, Doc.current_version)
        .options(defer(File.data))
        .join(Link, Link.file_id == File.id)
        .outerjoin(Doc, Doc.file_id == File.id)
        .where(
            Link.knowledge_id == kid,
            visible('file', File.id),
            visible('knowledge_file', Link.id),
            or_(Link.directory_id.is_(None), visible('knowledge_directory', Link.directory_id)),
        )
    )
    if ids is not None:
        stmt = stmt.where(File.id.in_(ids))
    if lock:
        stmt = stmt.with_for_update(of=(File, Link))
    result = {}
    for f, version in await db.execute(stmt):
        if not managed_file_visible_in_knowledge(f, kid):
            continue
        if (
            permission == 'write'
            and user.role != 'admin'
            and f.user_id not in (user.id, kb.user_id)
            and not has_managed_marker(f)
        ):
            raise HTTPException(403, 'Access denied')
        result[f.id] = version or 'legacy:' + json.dumps([f.hash, f.updated_at])
    if ids is not None and result.keys() != set(ids):
        raise HTTPException(404, 'File not found')
    return result


async def enqueue(db, uid, kid, versions):
    key = hashlib.sha256(json.dumps([uid, kid, versions], sort_keys=True).encode()).hexdigest()
    existing = select(Job).where(Job.active_key == key)
    job = await db.scalar(existing)
    if job:
        return job
    job = Job(
        job_id=str(uuid4()),
        user_id=uid,
        knowledge_id=kid,
        active_key=key if versions else None,
        total=len(versions),
        status='queued' if versions else 'completed',
        created=time.time_ns(),
    )
    try:
        async with db.begin_nested():
            db.add(job)
            await db.flush()
            db.add_all(Item(job_id=job.job_id, file_id=fid, version=v) for fid, v in versions.items())
    except IntegrityError:
        winner = await db.scalar(existing)
        if not winner:
            raise
        return winner
    return job


async def submit(db, user, kid, ids):
    versions = await targets(db, user, kid, ids)
    job = await enqueue(db, user.id, kid, versions)
    await db.commit()
    return job.public()


async def claim():
    now = int(time.time())
    token = str(uuid4())
    async with get_async_db() as db:
        due = (
            select(Job, Item)
            .join(Item)
            .where(Item.available <= now)
            .order_by(Job.total != 1, Job.created, Item.file_id)
            .limit(1)
        )
        if not await db.scalar(select(Item.job_id).where(Item.available <= now).limit(1)):
            return None
        acquired = await db.execute(
            update(Lease).where(Lease.id == 1, Lease.until <= now).values(token=token, until=now + LEASE_SECONDS)
        )
        if acquired.rowcount != 1:
            return None
        pair = (await db.execute(due)).first()
        if not pair:
            return None
        job, item = pair
        job.status = 'running'
        item.attempts += 1
        await db.commit()
        return job, item, token


async def heartbeat(token):
    while True:
        await asyncio.sleep(LEASE_SECONDS / 3)
        async with get_async_db() as db:
            changed = await db.execute(
                update(Lease)
                .where(Lease.token == token, Lease.until > time.time())
                .values(until=int(time.time()) + LEASE_SECONDS)
            )
            if not changed.rowcount:
                return
            await db.commit()


async def verify(db, job, item, lock=False):
    user = await Users.get_user_by_id(job.user_id, db=db)
    if lock:
        # Match the document editor's lock order. A nullable outer join cannot lock Doc on PostgreSQL.
        await db.scalar(select(Doc).where(Doc.file_id == item.file_id).with_for_update())
    versions = await targets(db, user, job.knowledge_id, [item.file_id], lock=lock)
    if versions[item.file_id] != item.version:
        raise HTTPException(409, 'Version changed')
    return user


async def source(job, item):
    async with get_async_db() as db:
        user = await verify(db, job, item)
        stmt = select(File).where(File.id == item.file_id)
        if not item.version.startswith('legacy:'):
            stmt = stmt.options(defer(File.data))
        f = await db.scalar(stmt)
        if item.version.startswith('legacy:'):
            content = (f.data or {}).get('content')
        else:
            content = await db.scalar(
                select(Version.content).where(Version.file_id == f.id, Version.version == item.version)
            )
            if content is None or library.content_version(content) != item.version:
                raise ValueError('Missing or inconsistent version')
    if item.version.startswith('legacy:') and library._file_is_editable_text(f):
        original = await library.read_original_text(f)
        if original is not None:
            content = original
    if not isinstance(content, str) or not content.strip():
        raise ValueError('Empty content')
    return user, f.filename, content


async def stage(app, job, item, token, old):
    from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT as vectors
    from open_webui.routers import retrieval

    user, name, content = await source(job, item)
    request = Request({'type': 'http', 'app': app, 'headers': [], 'method': 'POST', 'path': '/'})
    config = await retrieval.Config.get_many(*retrieval.RETRIEVAL_CONFIG_KEYS.values())
    if config['rag.bypass_embedding_and_retrieval']:
        return
    # get_embedding_function delegates to generate_embeddings, including service_dispatch.ensure_ready.
    config['rag.embedding_concurrent_requests'] = 1
    config['rag.enable_async_embedding'] = False
    fid = item.file_id
    collections = [job.knowledge_id]
    if not item.version.startswith('legacy:'):
        collections.append('file-' + fid)
    for collection in collections:
        ids = []
        if await vectors.has_collection(collection):
            result = await vectors.query(collection, filter={'file_id': fid})
            if result and result.ids:
                ids = list(result.ids[0])
        old[collection] = ids

    staged = set()

    async def write(batch):
        staged.update(row['id'] for row in batch)
        for collection in collections:
            await vectors.insert(
                collection,
                [
                    {**row, 'metadata': {**row['metadata'], 'index_generation': token, 'index_collection': collection}}
                    for row in batch
                ],
            )

    await retrieval.save_docs_to_vector_db(
        request,
        [retrieval.Document(page_content=content, metadata={'source': name})],
        job.knowledge_id,
        config,
        metadata={'file_id': fid, 'name': name, 'hash': library.content_sha256(content), 'version': item.version},
        add=True,
        user=user,
        stage_batch=write,
    )
    for collection in collections:
        if not staged or not await vectors.verify_staged(collection, fid, token, staged):
            raise ConnectionError('Incomplete vector write')


def transient(exc):
    code = getattr(getattr(exc, 'response', exc), 'status_code', getattr(exc, 'status', None))
    transport = (TimeoutError, ConnectionError, httpx.TransportError, aiohttp.ClientConnectionError)
    return isinstance(exc, transport) or code in (
        408,
        429,
        500,
        502,
        503,
        504,
    )


async def finish(job, item, token, old, error=None):
    now = int(time.time())
    async with get_async_db() as db:
        owned = await db.execute(
            update(Lease).where(Lease.token == token, Lease.until > now).values(token=None, until=0)
        )
        if not owned.rowcount:
            return False
        try:
            await verify(db, job, item, lock=True)
        except HTTPException as exc:
            error = exc
            authorized = False
        else:
            authorized = True
        if error and transient(error) and item.attempts < MAX_ATTEMPTS:
            db.add(item)
            item.available = now + 2**item.attempts
            await db.commit()
            return False
        kid, fid = job.knowledge_id, item.file_id
        if not error:
            for collection in old:
                await db.merge(Generation(collection=collection, file_id=fid, token=token))
        if authorized:
            state = 'failed' if error else 'completed'
            if item.version.startswith('legacy:'):
                f = await db.get(File, fid)
                meta = dict(f.meta or {})
                previous = meta.get('index_state')
                meta['index_state'] = {**(previous if isinstance(previous, dict) else {}), kid: {'state': state}}
                f.meta = meta
            else:
                await library.mark_index_pending(db, file_id=fid, knowledge_id=kid, version=item.version)
                await db.flush()
                await db.execute(
                    update(State)
                    .where(State.file_id == fid, State.knowledge_id == kid, State.version == item.version)
                    .values(state=state)
                )
        db.add(job)
        job.failed += int(bool(error))
        job.completed += int(not error)
        await db.delete(item)
        if job.completed + job.failed == job.total:
            job.status = 'failed' if job.failed else 'completed'
            job.active_key = None
        await db.commit()
        return not error


async def run_one(app):
    claimed = await claim()
    if not claimed:
        return False
    job, item, token = claimed
    pulse = asyncio.create_task(heartbeat(token))
    old = {}
    try:
        error = None
        try:
            if item.attempts > MAX_ATTEMPTS:
                raise RuntimeError('Interrupted repeatedly')
            await stage(app, job, item, token, old)
        except Exception as exc:
            error = exc
        published = await finish(job, item, token, old, error)
        from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT as vectors

        for collection, ids in old.items():
            try:
                if published and ids:
                    await vectors.delete(collection, ids=ids)
                elif not published:
                    await vectors.delete(collection, filter={'index_generation': token})
            except Exception:
                log.warning('Inactive vector cleanup deferred')
        return True
    finally:
        pulse.cancel()
        await asyncio.gather(pulse, return_exceptions=True)


async def worker(app):
    while True:
        try:
            worked = await run_one(app)
        except Exception as exc:
            log.warning('Index worker interrupted (%s)', type(exc).__name__)
            worked = False
        await asyncio.sleep(0.25 if worked else 1)


async def wait_for_job(job_id):
    """Legacy synchronous endpoints still wait for completion, without pinning a connection."""
    while True:
        async with get_async_db() as db:
            job = await db.get(Job, job_id)
            if not job or job.status == 'failed':
                raise HTTPException(400, 'Indexing failed')
            if job.status == 'completed':
                return
        await asyncio.sleep(0.5)
