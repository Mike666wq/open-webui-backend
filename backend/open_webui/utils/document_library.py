"""Versioned knowledge document library.

This module owns the document-level rules layered on top of the existing File
and KnowledgeFile rows:

* the uploaded bytes remain the authoritative original;
* every edit creates an immutable, content-addressed version row;
* Markdown attachment references are parsed and resolved only inside the
  caller's authorized scope (never fetched from the network);
* indexing consumes a version and records its own recoverable state, but can
  never write content or original bytes back to a managed document.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import io
import logging
import os
import posixpath
import re
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from fastapi import HTTPException, status
from open_webui.config import STORAGE_PROVIDER, WEBUI_URL
from open_webui.internal.db import get_async_db_context
from open_webui.models.config import Config
from open_webui.models.files import File, FileModel, Files
from open_webui.models.knowledge import Knowledge, KnowledgeFile, Knowledges
from open_webui.models.knowledge_documents import (
    KnowledgeDocument,
    KnowledgeDocumentAttachment,
    KnowledgeDocumentIndex,
    KnowledgeDocumentUpdate,
    KnowledgeDocumentVersion,
)
from open_webui.models.resources import ResourceEntry
from open_webui.storage.provider import Storage
from open_webui.utils.access_control.files import can_access_file_row
from open_webui.utils.resource_visibility import BLOCKED
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)

VERSION_PREFIX = 'sha256:'
VERSION_HEX_LEN = 16

# Kept in sync with routers/files.py::_TEXT_EDIT_EXTS.
EDITABLE_TEXT_EXTS = {
    '.md', '.markdown', '.txt', '.text', '.rst', '.csv', '.tsv', '.json',
    '.yaml', '.yml', '.xml', '.html', '.htm', '.css', '.js', '.ts', '.jsx',
    '.tsx', '.py', '.c', '.h', '.cpp', '.hpp', '.java', '.go', '.rs', '.sh',
    '.sql', '.log', '.ini', '.cfg', '.conf', '.toml', '.srt', '.vtt', '.tex',
}

VALID_INDEX_STATES = {'completed', 'pending', 'failed', 'unknown'}
INTERNAL_FILE_URL_RE = re.compile(r'/api/v1/files/([^/]+)/content(?:/|$)')

# Serializes edits within one process; the database's version uniqueness and
# document row lock remain the cross-process safety net.
_FILE_LOCKS: dict[str, asyncio.Lock] = {}

# Server-created proof for indexing one exact immutable version. It is never a
# request parameter, so a client cannot opt out of the write-back guard.
_TRUSTED_DOCUMENT_INDEX: ContextVar[dict | None] = ContextVar('trusted_document_index', default=None)


def now() -> int:
    return int(time.time())


def content_sha256(text: str) -> str:
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()


def content_version(text: str) -> str:
    return VERSION_PREFIX + content_sha256(text)[:VERSION_HEX_LEN]


def _file_lock(file_id: str) -> asyncio.Lock:
    lock = _FILE_LOCKS.get(file_id)
    if lock is None:
        lock = asyncio.Lock()
        _FILE_LOCKS[file_id] = lock
    return lock


@contextmanager
def trusted_document_index(
    *,
    file_id: str,
    version: str,
    knowledge_id: str | None,
    content: str,
    collection_name: str,
):
    proof = {
        'file_id': file_id,
        'version': version,
        'knowledge_id': knowledge_id,
        'content_sha256': content_sha256(content),
        'collection_name': collection_name,
    }
    token = _TRUSTED_DOCUMENT_INDEX.set(proof)
    try:
        yield proof
    finally:
        _TRUSTED_DOCUMENT_INDEX.reset(token)


def get_trusted_document_index_proof() -> dict | None:
    return _TRUSTED_DOCUMENT_INDEX.get()


def trusted_document_index_valid(
    proof: dict | None,
    *,
    file,
    form_data,
    collection_name: str,
    doc_version: str | None,
) -> bool:
    if not proof or not form_data.content:
        return False
    return bool(
        proof.get('file_id') == file.id
        and proof.get('version') == doc_version
        and proof.get('collection_name') == collection_name
        and proof.get('content_sha256') == content_sha256(form_data.content)
        and content_version(form_data.content) == doc_version
    )


def _file_is_editable_text(file) -> bool:
    meta = file.meta or {}
    filename = file.filename or meta.get('name') or ''
    ext = os.path.splitext(filename)[1].lower()
    content_type = str(meta.get('content_type') or '').lower()
    return ext in EDITABLE_TEXT_EXTS or content_type.startswith('text/')


def original_exists(file) -> bool:
    if file is None or not getattr(file, 'path', None):
        return False
    if STORAGE_PROVIDER == 'local':
        try:
            return Path(file.path).is_file()
        except OSError:
            return False
    try:
        return Path(Storage.get_file(file.path)).is_file()
    except Exception:
        return False


async def get_original_bytes(file) -> bytes | None:
    if file is None or not getattr(file, 'path', None):
        return None

    def _read() -> bytes | None:
        resolved = Storage.get_file(file.path)
        path = Path(resolved)
        if not path.is_file():
            return None
        return path.read_bytes()

    try:
        return await asyncio.to_thread(_read)
    except Exception:
        return None


async def read_original_text(file) -> str | None:
    data = await get_original_bytes(file)
    if data is None:
        return None
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return None


async def is_document_managed(file_id: str, db: AsyncSession | None = None) -> bool:
    async with get_async_db_context(db) as session:
        return await session.get(KnowledgeDocument, file_id) is not None


async def get_document_record(db: AsyncSession, file_id: str) -> KnowledgeDocument | None:
    return await db.get(KnowledgeDocument, file_id)


async def is_file_blocked(db: AsyncSession, file_id: str) -> bool:
    row = await db.scalar(
        select(ResourceEntry.id)
        .where(
            ResourceEntry.type == 'file',
            ResourceEntry.resource_id == file_id,
            ResourceEntry.state.in_(BLOCKED),
        )
        .limit(1)
    )
    return row is not None


async def resolve_current_content(file, db: AsyncSession) -> dict[str, Any]:
    """Return the authoritative content and derived version for one file.

    For editable text/Markdown files the original bytes win whenever they are
    readable. Existing uploads therefore work without migration, and an old
    indexer cannot make stale extracted text look newer than the original.
    """
    editable = _file_is_editable_text(file)
    if editable:
        original = await read_original_text(file)
        if original is not None:
            return {
                'content': original,
                'version': content_version(original),
                'original_available': True,
                'editable': True,
                'from_original': True,
            }
        doc = await db.get(KnowledgeDocument, file.id)
        if doc is not None and doc.current_version:
            version_row = await _get_version_row(db, file.id, doc.current_version)
            if version_row is not None:
                return {
                    'content': version_row.content,
                    'version': version_row.version,
                    'original_available': False,
                    'editable': True,
                    'from_original': False,
                }
        fallback = (file.data or {}).get('content')
        fallback = fallback if isinstance(fallback, str) else ''
        return {
            'content': fallback,
            'version': content_version(fallback),
            'original_available': False,
            'editable': True,
            'from_original': False,
        }

    doc = await db.get(KnowledgeDocument, file.id)
    if doc is not None and doc.current_version:
        version_row = await _get_version_row(db, file.id, doc.current_version)
        if version_row is not None:
            return {
                'content': version_row.content,
                'version': version_row.version,
                'original_available': original_exists(file),
                'editable': False,
                'from_original': False,
            }
    fallback = (file.data or {}).get('content')
    fallback = fallback if isinstance(fallback, str) else ''
    return {
        'content': fallback,
        'version': content_version(fallback),
        'original_available': original_exists(file),
        'editable': False,
        'from_original': False,
    }


async def _get_version_row(db: AsyncSession, file_id: str, version: str) -> KnowledgeDocumentVersion | None:
    result = await db.execute(
        select(KnowledgeDocumentVersion).where(
            KnowledgeDocumentVersion.file_id == file_id,
            KnowledgeDocumentVersion.version == version,
        )
    )
    return result.scalars().first()


async def _ensure_version_row(
    db: AsyncSession,
    *,
    file_id: str,
    version: str,
    content: str,
    created_at: int,
    source: str,
) -> KnowledgeDocumentVersion:
    existing = await _get_version_row(db, file_id, version)
    if existing is not None:
        return existing
    row = KnowledgeDocumentVersion(
        id=str(uuid.uuid4()),
        file_id=file_id,
        version=version,
        content=content,
        content_sha256=content_sha256(content),
        source=source,
        created_at=created_at,
    )
    db.add(row)
    await db.flush()
    return row


# ---------------------------------------------------------------------------
# Markdown reference parsing and resolution


def _mask_markdown(content: str) -> str:  # noqa: C901
    """Blank out fenced code blocks, inline code, HTML comments and definitions.

    The returned string has the same length and newlines as ``content`` so
    offsets stay useful; code examples never become attachment refs.
    """
    if not content:
        return ''

    def blank(segment: str) -> str:
        return ''.join('\n' if char == '\n' else ' ' for char in segment)

    lines = content.splitlines(keepends=True)
    out: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in lines:
        stripped = line.lstrip(' ')
        match = re.match(r'(`{3,}|~{3,})', stripped)
        if fence_char is None:
            if match and len(line) - len(stripped) <= 3:
                fence_char = match.group(1)[0]
                fence_len = len(match.group(1))
                out.append(blank(line))
            else:
                out.append(line)
        else:
            out.append(blank(line))
            if (
                match
                and match.group(1)[0] == fence_char
                and len(match.group(1)) >= fence_len
                and not stripped[match.end() :].strip()
            ):
                fence_char = None
                fence_len = 0
    masked = ''.join(out)
    masked = re.sub(r'<!--.*?-->', lambda m: blank(m.group(0)), masked, flags=re.S)

    # Inline code spans: matching backtick run length before a blank line.
    chars = list(masked)
    length = len(masked)
    i = 0
    while i < length:
        if masked[i] != '`':
            i += 1
            continue
        start_run = i
        while i < length and masked[i] == '`':
            i += 1
        run = i - start_run
        cursor = i
        found = False
        while cursor < length:
            if masked[cursor] == '`':
                end_run = cursor
                while end_run < length and masked[end_run] == '`':
                    end_run += 1
                if end_run - cursor == run:
                    for pos in range(start_run, end_run):
                        if chars[pos] != '\n':
                            chars[pos] = ' '
                    i = end_run
                    found = True
                    break
                cursor = end_run
            elif masked[cursor] == '\n' and cursor + 1 < length and masked[cursor + 1] == '\n':
                break
            else:
                cursor += 1
        if not found:
            i = start_run + run
    return ''.join(chars)


def _reference_definitions(masked: str) -> dict[str, str]:
    definitions: dict[str, str] = {}
    for line in masked.splitlines():
        match = re.match(r'^\s{0,3}\[([^\]]+)\]:\s*(?:<([^>]+)>|(\S+))(?:\s+.*)?$', line)
        if match:
            label = match.group(1).strip().casefold()
            definitions[label] = (match.group(2) or match.group(3) or '').strip()
    return definitions


def _find_close_bracket(text: str, open_index: int) -> int | None:
    depth = 0
    i = open_index
    length = len(text)
    while i < length:
        char = text[i]
        if char == '\\' and i + 1 < length:
            i += 2
            continue
        if char == '[':
            depth += 1
        elif char == ']':
            depth -= 1
            if depth == 0:
                return i
        elif char == '\n' and i + 1 < length and text[i + 1] == '\n':
            return None
        i += 1
    return None


def _parse_inline_destination(text: str, open_paren: int) -> tuple[str | None, int]:  # noqa: C901
    i = open_paren + 1
    length = len(text)
    while i < length and text[i] in ' \t\n':
        i += 1
    if i >= length:
        return None, i
    if text[i] == '<':
        close = text.find('>', i + 1)
        if close == -1:
            return None, i
        destination = text[i + 1 : close]
        i = close + 1
    else:
        start = i
        depth = 0
        while i < length:
            char = text[i]
            if char == '\\' and i + 1 < length:
                i += 2
                continue
            if char == '(':
                depth += 1
            elif char == ')':
                if depth == 0:
                    break
                depth -= 1
            elif char in ' \t\n' and depth == 0:
                break
            i += 1
        destination = text[start:i]
    depth = 0
    while i < length:
        char = text[i]
        if char == '\\' and i + 1 < length:
            i += 2
            continue
        if char == '(':
            depth += 1
        elif char == ')':
            if depth == 0:
                return destination.strip(), i + 1
            depth -= 1
        i += 1
    return None, i


def _clean_alt(value: str) -> str:
    return re.sub(r'\\(.)', r'\1', value.replace('\n', ' ')).strip()


def parse_markdown_references(content: str) -> list[dict[str, str]]:  # noqa: C901
    """Extract explicit Markdown image/link references.

    Supports inline links/images, reference-style definitions, shortcut image
    references and HTML ``<img src=...>``. Anchors and non-fetchable script
    links are ignored; external URLs are reported as refs and never fetched.
    """
    if not content:
        return []
    masked = _mask_markdown(content)
    definitions = _reference_definitions(masked)
    refs: list[tuple[str, str]] = []
    length = len(masked)
    i = 0
    while i < length:
        char = masked[i]
        if char == '!' and i + 1 < length and masked[i + 1] == '[':
            close = _find_close_bracket(masked, i + 1)
            if close is None:
                i += 1
                continue
            alt = _clean_alt(masked[i + 2 : close])
            after = close + 1
            destination = None
            next_index = after
            if after < length and masked[after] == '(':
                destination, next_index = _parse_inline_destination(masked, after)
            elif after < length and masked[after] == '[':
                label_close = _find_close_bracket(masked, after)
                if label_close is not None:
                    label = masked[after + 1 : label_close] or alt
                    destination = definitions.get(label.strip().casefold())
                    next_index = label_close + 1
            else:
                destination = definitions.get(alt.casefold())
            if destination:
                refs.append((destination.strip(), alt))
            i = next_index if next_index > i else i + 1
            continue
        if char == '[':
            close = _find_close_bracket(masked, i)
            if close is not None:
                label = _clean_alt(masked[i + 1 : close])
                after = close + 1
                destination = None
                next_index = after
                if after < length and masked[after] == '(':
                    destination, next_index = _parse_inline_destination(masked, after)
                elif after < length and masked[after] == '[':
                    label_close = _find_close_bracket(masked, after)
                    if label_close is not None:
                        ref_label = masked[after + 1 : label_close] or label
                        destination = definitions.get(ref_label.strip().casefold())
                        next_index = label_close + 1
                if destination:
                    refs.append((destination.strip(), label))
                    i = next_index if next_index > i else i + 1
                    continue
        i += 1

    for match in re.finditer(r'<img\b[^>]*>', masked, flags=re.I):
        tag = match.group(0)
        src_match = re.search(r'\bsrc\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))', tag, re.I)
        if not src_match:
            continue
        src = next((group for group in src_match.groups() if group is not None), '').strip()
        alt_match = re.search(r'\balt\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))', tag, re.I)
        alt = ''
        if alt_match:
            alt = _clean_alt(html.unescape(next((group for group in alt_match.groups() if group is not None), '')))
        if src:
            refs.append((src, alt))

    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for ref, alt in refs:
        if not ref or ref.startswith('#') or ref.lower().startswith(('mailto:', 'javascript:', 'tel:')):
            continue
        key = (ref, alt)
        if key in seen:
            continue
        seen.add(key)
        result.append({'ref': ref, 'alt': alt, 'kind': 'image'})
    return result


def _internal_netlocs(request) -> set[str]:
    netlocs: set[str] = set()
    try:
        parsed = urlparse(str(request.base_url))
        if parsed.netloc:
            netlocs.add(parsed.netloc.lower())
    except Exception:
        pass
    try:
        if WEBUI_URL:
            parsed = urlparse(WEBUI_URL)
            if parsed.netloc:
                netlocs.add(parsed.netloc.lower())
    except Exception:
        pass
    return netlocs


def _classify_reference(ref: str, netlocs: set[str]) -> tuple[str, Any]:  # noqa: C901
    raw = (ref or '').strip()
    if not raw:
        return 'skip', None
    if raw.startswith('#'):
        return 'skip', None
    lower = raw.lower()
    if lower.startswith(('mailto:', 'javascript:', 'tel:')):
        return 'skip', None
    if lower.startswith('data://'):
        file_id = raw[len('data://') :].split('?', 1)[0].split('#', 1)[0].lstrip('/').strip()
        return ('file_id', file_id) if file_id else ('missing', None)
    if raw.startswith('//'):
        return 'external', None
    scheme = re.match(r'^([a-zA-Z][a-zA-Z0-9+.-]*):', raw)
    if scheme:
        if scheme.group(1).lower() not in ('http', 'https'):
            return 'external', None
        parsed = urlparse(raw)
        if parsed.netloc.lower() not in netlocs:
            return 'external', None
        match = INTERNAL_FILE_URL_RE.search(parsed.path)
        if match:
            return 'file_id', unquote(match.group(1))
        return 'external', None
    parsed = urlparse(raw)
    if raw.startswith('/'):
        match = INTERNAL_FILE_URL_RE.search(parsed.path)
        if match:
            return 'file_id', unquote(match.group(1))
        return 'external', None
    relative = raw.split('#', 1)[0].split('?', 1)[0]
    if not relative:
        return 'skip', None
    return 'relative', relative


class _KnowledgeFileMap:
    def __init__(
        self,
        directory_paths: dict[str, list[str]],
        files_by_path: dict[str, dict[str, FileModel]],
        source_dir: list[str],
    ):
        self.directory_paths = directory_paths
        self.files_by_path = files_by_path
        self.source_dir = source_dir


async def _build_knowledge_file_map(  # noqa: C901
    db: AsyncSession, knowledge_id: str, source_file_id: str
) -> _KnowledgeFileMap:
    directories = await Knowledges.get_all_directories(knowledge_id, db=db)
    by_id = {directory.id: directory for directory in directories}
    directory_paths: dict[str, list[str]] = {}

    def path_for(directory_id: str | None) -> list[str]:
        if not directory_id:
            return []
        if directory_id in directory_paths:
            return directory_paths[directory_id]
        segments: list[str] = []
        seen: set[str] = set()
        current: str | None = directory_id
        while current and current not in seen:
            seen.add(current)
            directory = by_id.get(current)
            if directory is None:
                break
            segments.append(directory.name)
            current = directory.parent_id
        result = list(reversed(segments))
        directory_paths[directory_id] = result
        return result

    for directory_id in by_id:
        path_for(directory_id)

    files_by_path: dict[str, dict[str, FileModel]] = {}
    for file, directory_id in await Knowledges.get_files_with_directory_ids(knowledge_id, db=db):
        base = path_for(directory_id) if directory_id else []
        names = {file.filename or ''}
        meta_name = (file.meta or {}).get('name')
        if isinstance(meta_name, str) and meta_name:
            names.add(meta_name)
        for name in names:
            if not name:
                continue
            relative = posixpath.normpath('/'.join([*base, name]))
            if relative in ('.', '..') or relative.startswith('../') or relative.startswith('/'):
                continue
            files_by_path.setdefault(relative, {})[file.id] = file

    link = await db.scalar(
        select(KnowledgeFile).where(
            KnowledgeFile.knowledge_id == knowledge_id,
            KnowledgeFile.file_id == source_file_id,
        )
    )
    source_dir = path_for(link.directory_id) if link and link.directory_id else []
    return _KnowledgeFileMap(directory_paths, files_by_path, source_dir)


def _uses_markdown_references(file) -> bool:
    # Extracted PDF/Office text often contains equations such as [x](y).
    # These are not references in the source document.
    suffix = Path(_filename(file)).suffix.lower()
    mime = str((file.meta or {}).get('content_type') or '').split(';', 1)[0].strip().lower()
    return suffix in {'.md', '.markdown', '.mdown', '.mkd', '.mdx'} or mime in {
        'text/markdown', 'text/x-markdown', 'application/markdown',
    }


async def resolve_attachments(  # noqa: C901
    db: AsyncSession,
    *,
    file,
    knowledge_id: str,
    content: str,
    user,
    request=None,
    file_map: _KnowledgeFileMap | None = None,
) -> list[dict[str, Any]]:
    if not _uses_markdown_references(file):
        return []
    refs = parse_markdown_references(content)
    if not refs:
        return []
    if file_map is None:
        file_map = await _build_knowledge_file_map(db, knowledge_id, file.id)
    netlocs = _internal_netlocs(request)
    access_cache: dict[str, bool] = {}
    blocked_cache: dict[str, bool] = {}

    async def _can_read(target, target_id: str) -> bool:
        cached = access_cache.get(target_id)
        if cached is not None:
            return cached
        allowed = await can_access_file_row(target, user, 'read', db=db)
        access_cache[target_id] = allowed
        return allowed

    async def _blocked(target_id: str) -> bool:
        cached = blocked_cache.get(target_id)
        if cached is not None:
            return cached
        value = await is_file_blocked(db, target_id)
        blocked_cache[target_id] = value
        return value

    resolved: list[dict[str, Any]] = []
    for item in refs:
        ref = item['ref']
        alt = item['alt']
        action, value = _classify_reference(ref, netlocs)
        if action == 'skip':
            continue
        if action == 'external':
            resolved.append({'ref': ref, 'file_id': None, 'alt': alt, 'status': 'external'})
            continue
        if action == 'missing':
            resolved.append({'ref': ref, 'file_id': None, 'alt': alt, 'status': 'missing'})
            continue
        if action == 'file_id':
            target_id = str(value)
            target = await db.get(File, target_id)
            if target is None or await _blocked(target_id):
                resolved.append({'ref': ref, 'file_id': None, 'alt': alt, 'status': 'missing'})
                continue
            if not await _can_read(target, target_id):
                resolved.append({'ref': ref, 'file_id': None, 'alt': alt, 'status': 'unavailable'})
                continue
            status_value = 'ready' if original_exists(target) else 'unavailable'
            resolved.append({'ref': ref, 'file_id': target.id, 'alt': alt, 'status': status_value})
            continue
        if action == 'relative':
            decoded = unquote(str(value))
            relative = posixpath.join(*file_map.source_dir, decoded) if file_map.source_dir else decoded
            normalized = posixpath.normpath(relative)
            if (
                not normalized
                or normalized in ('.', '..')
                or normalized.startswith('../')
                or normalized.startswith('/')
                or normalized.startswith('~')
            ):
                resolved.append({'ref': ref, 'file_id': None, 'alt': alt, 'status': 'missing'})
                continue
            candidates = file_map.files_by_path.get(normalized, {})
            if not candidates:
                resolved.append({'ref': ref, 'file_id': None, 'alt': alt, 'status': 'missing'})
                continue
            if len(candidates) > 1:
                resolved.append({'ref': ref, 'file_id': None, 'alt': alt, 'status': 'ambiguous'})
                continue
            target = next(iter(candidates.values()))
            if await _blocked(target.id):
                resolved.append({'ref': ref, 'file_id': None, 'alt': alt, 'status': 'unavailable'})
                continue
            if not await _can_read(target, target.id):
                resolved.append({'ref': ref, 'file_id': None, 'alt': alt, 'status': 'unavailable'})
                continue
            status_value = 'ready' if original_exists(target) else 'unavailable'
            resolved.append({'ref': ref, 'file_id': target.id, 'alt': alt, 'status': status_value})
            continue
    return resolved


async def persist_attachment_relations(
    db: AsyncSession,
    *,
    file_id: str,
    knowledge_id: str,
    version: str,
    attachments: list[dict[str, Any]],
    updated_at: int | None = None,
) -> None:
    timestamp = updated_at if updated_at is not None else now()
    await db.execute(
        delete(KnowledgeDocumentAttachment).where(
            KnowledgeDocumentAttachment.file_id == file_id,
            KnowledgeDocumentAttachment.knowledge_id == knowledge_id,
        )
    )
    for index, attachment in enumerate(attachments):
        target_id = attachment.get('file_id')
        if target_id == file_id:
            target_id = None
        db.add(
            KnowledgeDocumentAttachment(
                id=str(uuid.uuid4()),
                file_id=file_id,
                knowledge_id=knowledge_id,
                version=version,
                ref=str(attachment.get('ref') or ''),
                target_file_id=target_id,
                alt=attachment.get('alt') or '',
                status=str(attachment.get('status') or 'missing'),
                ordinal=index,
                created_at=timestamp,
                updated_at=timestamp,
            )
        )


# ---------------------------------------------------------------------------
# Index state


def _normalize_index_state(value: Any) -> str:
    raw = str(value or '').strip().lower()
    if raw in ('completed', 'complete'):
        return 'completed'
    if raw in ('pending', 'processing'):
        return 'pending'
    if raw in ('failed', 'error'):
        return 'failed'
    return 'unknown'


async def get_index_state(
    db: AsyncSession,
    file,
    knowledge_id: str,
    current_version: str,
) -> str:
    doc = await db.get(KnowledgeDocument, file.id)
    if doc is not None:
        row = await db.scalar(
            select(KnowledgeDocumentIndex).where(
                KnowledgeDocumentIndex.file_id == file.id,
                KnowledgeDocumentIndex.knowledge_id == knowledge_id,
            )
        )
        if row is None:
            return 'pending'
        if row.version and row.version != current_version:
            return 'pending'
        normalized = _normalize_index_state(row.state)
        return normalized if normalized in VALID_INDEX_STATES else 'pending'

    data = dict(getattr(file, 'data', None) or {})
    meta = dict(getattr(file, 'meta', None) or {})
    index_state = dict(meta.get('index_state') or {}) if isinstance(meta.get('index_state'), dict) else {}
    per_kb = index_state.get(knowledge_id) if isinstance(index_state.get(knowledge_id), dict) else {}
    raw = str(per_kb.get('state') or data.get('status') or meta.get('status') or 'unknown').lower()
    normalized = _normalize_index_state(raw)
    return normalized if normalized in VALID_INDEX_STATES else 'unknown'


async def mark_index_pending(
    db: AsyncSession,
    *,
    file_id: str,
    knowledge_id: str,
    version: str,
    updated_at: int | None = None,
) -> None:
    timestamp = updated_at if updated_at is not None else now()
    row = await db.scalar(
        select(KnowledgeDocumentIndex).where(
            KnowledgeDocumentIndex.file_id == file_id,
            KnowledgeDocumentIndex.knowledge_id == knowledge_id,
        )
    )
    if row is None:
        db.add(
            KnowledgeDocumentIndex(
                id=str(uuid.uuid4()),
                file_id=file_id,
                knowledge_id=knowledge_id,
                version=version,
                state='pending',
                error=None,
                created_at=timestamp,
                updated_at=timestamp,
            )
        )
    else:
        row.version = version
        row.state = 'pending'
        row.error = None
        row.updated_at = timestamp


async def record_document_index_state(
    file_id: str,
    knowledge_id: str | None,
    version: str | None,
    state: str,
    error: str | None = None,
) -> bool:
    """Record a fenced index outcome. Never touches File content or history."""
    if not knowledge_id:
        return True
    normalized = _normalize_index_state(state)
    if normalized not in ('completed', 'pending', 'failed'):
        normalized = 'failed'
    async with get_async_db_context() as db:
        doc = await db.get(KnowledgeDocument, file_id)
        if doc is None:
            return False
        if version and doc.current_version and version != doc.current_version and normalized != 'pending':
            return False
        knowledge = await db.get(Knowledge, knowledge_id)
        if knowledge is None:
            return False
        row = await db.scalar(
            select(KnowledgeDocumentIndex).where(
                KnowledgeDocumentIndex.file_id == file_id,
                KnowledgeDocumentIndex.knowledge_id == knowledge_id,
            )
        )
        timestamp = now()
        if row is None:
            row = KnowledgeDocumentIndex(
                id=str(uuid.uuid4()),
                file_id=file_id,
                knowledge_id=knowledge_id,
                version=version or doc.current_version,
                state=normalized,
                error=(error or None),
                created_at=timestamp,
                updated_at=timestamp,
            )
            db.add(row)
        else:
            if version and row.version and version != row.version:
                return False
            row.version = version or row.version or doc.current_version
            row.state = normalized
            row.error = error[:2000] if error else None
            row.updated_at = timestamp
        await db.commit()
        return True


async def record_index_result_for_collection(
    file_id: str,
    collection_name: str | None,
    version: str | None,
    state: str,
    error: str | None = None,
) -> bool:
    if collection_name and not collection_name.startswith('file-'):
        return await record_document_index_state(file_id, collection_name, version, state, error)
    return True


async def sync_legacy_index_state(
    file_id: str,
    *,
    knowledge_id: str | None,
    collection_name: str | None,
    state: str,
    error: str | None = None,
) -> bool:
    """Keep legacy index helpers from mutating a managed document's File row.

    Managed indexing already records its version-fenced outcome inside
    ``retrieval.index_file``. Returning True here only suppresses the legacy
    File.data/meta write; it must not promote a newer version to completed.
    """
    async with get_async_db_context() as db:
        doc = await db.get(KnowledgeDocument, file_id)
        return doc is not None


# ---------------------------------------------------------------------------
# Document response and versions


def _filename(file) -> str:
    meta = file.meta or {}
    return file.filename or meta.get('name') or file.id


async def build_document_response(
    db: AsyncSession,
    *,
    file,
    knowledge_id: str,
    user,
    request=None,
    version: str | None = None,
    resolved_attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    current = await resolve_current_content(file, db)
    current_version = current['version']
    if version is not None and version != current_version:
        version_row = await _get_version_row(db, file.id, version)
        if version_row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Version not found')
        content = version_row.content
        result_version = version_row.version
        if resolved_attachments is None:
            resolved_attachments = await resolve_attachments(
                db,
                file=file,
                knowledge_id=knowledge_id,
                content=content,
                user=user,
                request=request,
            )
        index_state = await get_index_state(db, file, knowledge_id, current_version)
        if result_version != current_version:
            row = await db.scalar(
                select(KnowledgeDocumentIndex).where(
                    KnowledgeDocumentIndex.file_id == file.id,
                    KnowledgeDocumentIndex.knowledge_id == knowledge_id,
                )
            )
            index_state = _normalize_index_state(row.state) if row and row.version == result_version else 'unknown'
    else:
        content = current['content']
        result_version = current_version
        if resolved_attachments is None:
            resolved_attachments = await resolve_attachments(
                db,
                file=file,
                knowledge_id=knowledge_id,
                content=content,
                user=user,
                request=request,
            )
        index_state = await get_index_state(db, file, knowledge_id, current_version)
    return {
        'file_id': file.id,
        'filename': _filename(file),
        'content': content,
        'version': result_version,
        'attachments': resolved_attachments,
        'index_state': index_state,
    }


async def list_versions(db: AsyncSession, *, file, knowledge_id: str) -> dict[str, Any]:
    current = await resolve_current_content(file, db)
    current_version = current['version']
    result = await db.execute(
        select(KnowledgeDocumentVersion).where(KnowledgeDocumentVersion.file_id == file.id)
    )
    rows = list(result.scalars().all())
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if row.version == current_version:
            items.append({'version': row.version, 'created_at': int(row.created_at)})
            seen.add(row.version)
    if current_version not in seen:
        fallback_created = int(getattr(file, 'updated_at', None) or getattr(file, 'created_at', None) or now())
        items.insert(0, {'version': current_version, 'created_at': fallback_created})
    others = sorted(
        (row for row in rows if row.version != current_version),
        key=lambda row: (int(row.created_at or 0), row.version),
        reverse=True,
    )
    items.extend({'version': row.version, 'created_at': int(row.created_at)} for row in others)
    return {'items': items}


# ---------------------------------------------------------------------------
# Original bytes writing


async def shares_original_path(db: AsyncSession, file) -> bool:
    """Include unlinked and recycled rows, which can still be restored later."""
    if not file.path:
        return False
    table = File.__table__
    return (await db.scalar(select(table.c.id).where(
        table.c.path == file.path, table.c.id != file.id
    ).limit(1))) is not None


async def _write_original_bytes(file, content: str, *, separate: bool = False) -> tuple[bytes | None, str | None]:
    data = content.encode('utf-8')
    old_bytes = await get_original_bytes(file)
    meta = file.meta or {}
    filename = file.filename or meta.get('name') or file.id
    new_path: str | None = None
    if separate or not file.path:
        storage_name = f'{file.id}_{os.path.basename(filename)}'
        if separate:
            suffix = os.path.splitext(filename)[1][:16]
            storage_name = f'{uuid.uuid4().hex}{suffix}'
        try:
            _, new_path = await asyncio.to_thread(
                Storage.upload_file, io.BytesIO(data), storage_name, {'OpenWebUI-File-Id': file.id}
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={'code': 'original_write_failed', 'message': str(exc)},
            ) from exc
        return old_bytes, new_path
    if STORAGE_PROVIDER == 'local':
        resolved = await asyncio.to_thread(Storage.get_file, file.path)

        def _write() -> None:
            directory = os.path.dirname(resolved) or '.'
            os.makedirs(directory, exist_ok=True)
            tmp = os.path.join(directory, f'.{os.path.basename(resolved)}.{uuid.uuid4().hex}.tmp')
            with open(tmp, 'wb') as handle:
                handle.write(data)
            os.replace(tmp, resolved)

        try:
            await asyncio.to_thread(_write)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={'code': 'original_write_failed', 'message': str(exc)},
            ) from exc
        return old_bytes, None
    try:
        _, new_path = await asyncio.to_thread(
            Storage.upload_file, io.BytesIO(data), os.path.basename(file.path), {}
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={'code': 'original_write_failed', 'message': str(exc)},
        ) from exc
    return old_bytes, new_path


async def _restore_original_bytes(file, old_bytes: bytes | None, old_path: str | None) -> None:
    if old_bytes is None:
        return
    if STORAGE_PROVIDER == 'local':
        target = old_path or file.path
        if not target:
            return
        try:
            resolved = await asyncio.to_thread(Storage.get_file, target)
            Path(resolved).write_bytes(old_bytes)
        except Exception:
            log.exception('Could not restore previous original bytes for %s', file.id)
        return
    try:
        await asyncio.to_thread(
            Storage.upload_file, io.BytesIO(old_bytes), os.path.basename(old_path or file.path or ''), {}
        )
    except Exception:
        log.exception('Could not restore previous original bytes for %s', file.id)


# ---------------------------------------------------------------------------
# Update operation


async def _linked_knowledge_ids(db: AsyncSession, file_id: str) -> list[str]:
    result = await db.execute(select(KnowledgeFile.knowledge_id).where(KnowledgeFile.file_id == file_id))
    return list(dict.fromkeys(row[0] for row in result.all()))


async def update_document(  # noqa: C901
    db: AsyncSession,
    *,
    knowledge,
    file,
    user,
    content: str,
    expected_version: str,
    request_id: str,
    request=None,
    background_tasks=None,
) -> dict[str, Any]:
    if not _file_is_editable_text(file):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail={'code': 'document_not_editable', 'message': 'Only text and Markdown documents can be edited.'},
        )
    max_size = await Config.get('rag.file.max_size')
    if max_size and len(content.encode('utf-8')) > int(max_size) * 1024 * 1024:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={'code': 'file_too_large', 'message': f'File exceeds the {max_size} MB limit'},
        )
    incoming_sha = content_sha256(content)
    new_version = content_version(content)

    async with _file_lock(file.id):
        # Reload under lock so concurrent requests cannot both pass the version check.
        file = await Files.get_file_by_id(file.id, db=db)
        if file is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='File not found')
        if await is_file_blocked(db, file.id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='File not found')
        status_value = (file.data or {}).get('status')
        if status_value in ('pending', 'processing', 'uploading'):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={'code': 'file_processing', 'message': 'File is still being processed.'},
            )

        existing_update = await db.scalar(
            select(KnowledgeDocumentUpdate).where(
                KnowledgeDocumentUpdate.file_id == file.id,
                KnowledgeDocumentUpdate.request_id == request_id,
            )
        )
        if existing_update is not None:
            if (
                existing_update.knowledge_id != knowledge.id
                or existing_update.expected_version != expected_version
                or existing_update.content_sha256 != incoming_sha
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        'code': 'idempotency_conflict',
                        'message': 'request_id was already used with a different update payload.',
                    },
                )
            return await build_document_response(
                db,
                file=file,
                knowledge_id=knowledge.id,
                user=user,
                request=request,
                version=existing_update.result_version,
            )

        timestamp = now()
        file_created = int(getattr(file, 'created_at', None) or timestamp)
        baseline_created = int(getattr(file, 'updated_at', None) or file_created or timestamp)
        doc = await db.get(KnowledgeDocument, file.id, with_for_update=True)

        current = await resolve_current_content(file, db)
        current_content = current['content']
        current_version = current['version']
        if expected_version != current_version:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    'code': 'version_conflict',
                    'message': 'Document changed since it was read.',
                    'current_version': current_version,
                },
            )

        if doc is None:
            doc = KnowledgeDocument(
                file_id=file.id,
                current_version=current_version,
                source_hash=None,
                created_at=baseline_created,
                updated_at=timestamp,
            )
            db.add(doc)
            await db.flush()
        if current_version != new_version:
            await _ensure_version_row(
                db,
                file_id=file.id,
                version=current_version,
                content=current_content,
                created_at=baseline_created,
                source='baseline',
            )
        if current_version != new_version:
            created_at = max(timestamp, baseline_created + 1)
            await _ensure_version_row(
                db,
                file_id=file.id,
                version=new_version,
                content=content,
                created_at=created_at,
                source='put',
            )
        else:
            created_at = baseline_created
            await _ensure_version_row(
                db,
                file_id=file.id,
                version=new_version,
                content=content,
                created_at=baseline_created,
                source='baseline',
            )

        # Resolve and persist explicit attachment relations for every linked KB
        # (relative paths depend on each library's directory tree).
        linked_kbs = await _linked_knowledge_ids(db, file.id)
        if knowledge.id not in linked_kbs:
            linked_kbs.append(knowledge.id)
        resolved_by_kb: dict[str, list[dict[str, Any]]] = {}
        for kb_id in linked_kbs:
            attachments = await resolve_attachments(
                db,
                file=file,
                knowledge_id=kb_id,
                content=content,
                user=user,
                request=request,
            )
            resolved_by_kb[kb_id] = attachments
            await persist_attachment_relations(
                db,
                file_id=file.id,
                knowledge_id=kb_id,
                version=new_version,
                attachments=attachments,
                updated_at=timestamp,
            )
            if current_version != new_version:
                await mark_index_pending(
                    db,
                    file_id=file.id,
                    knowledge_id=kb_id,
                    version=new_version,
                    updated_at=timestamp,
                )

        db.add(
            KnowledgeDocumentUpdate(
                id=str(uuid.uuid4()),
                file_id=file.id,
                knowledge_id=knowledge.id,
                request_id=request_id,
                expected_version=expected_version,
                content_sha256=incoming_sha,
                result_version=new_version,
                created_at=timestamp,
            )
        )

        # Update the File row projection (original bytes are written below).
        file_row = await db.get(File, file.id)
        file_meta = dict(file_row.meta or {})
        file_meta['size'] = len(content.encode('utf-8'))
        file_meta['file_hash'] = incoming_sha
        file_row.meta = file_meta
        file_data = dict(file_row.data or {})
        file_data['content'] = content
        file_row.data = file_data
        file_row.hash = incoming_sha
        file_row.updated_at = timestamp
        doc.current_version = new_version
        doc.source_hash = incoming_sha
        doc.updated_at = timestamp

        old_path = file_row.path
        separate = await shares_original_path(db, file_row)
        old_bytes, new_path = await _write_original_bytes(file, content, separate=separate)
        if new_path and new_path != old_path:
            file_row.path = new_path
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            if separate and new_path and new_path != old_path:
                try:
                    await asyncio.to_thread(Storage.delete_file, new_path)
                except Exception:
                    log.exception('Failed to discard isolated original for %s', file.id)
            else:
                file_after_failure = await Files.get_file_by_id(file.id)
                await _restore_original_bytes(file_after_failure or file, old_bytes, old_path)
            raise

        refreshed = await Files.get_file_by_id(file.id, db=db)
        response_attachments = resolved_by_kb.get(knowledge.id, [])
        index_state = await get_index_state(db, refreshed or file, knowledge.id, new_version)
        response = {
            'file_id': file.id,
            'filename': _filename(refreshed or file),
            'content': content,
            'version': new_version,
            'attachments': response_attachments,
            'index_state': index_state,
        }

        if background_tasks is not None and current_version != new_version:
            # Indexing is derived from the version; failures are recorded in
            # knowledge_document_index and never roll back the edit.
            for kb_id in linked_kbs:
                background_tasks.add_task(
                    index_document_in_background,
                    request,
                    user,
                    file.id,
                    kb_id,
                    new_version,
                    content,
                )
        return response


# ---------------------------------------------------------------------------
# Health report


async def health_report(  # noqa: C901
    db: AsyncSession,
    *,
    knowledge,
    user,
    request=None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    files = await Knowledges.get_files_by_id(knowledge.id, db=db)
    authorized = [file for file in files if await can_access_file_row(file, user, 'read', db=db)]
    authorized.sort(key=lambda item: (int(getattr(item, 'created_at', None) or 0), item.id))
    if not authorized:
        return {'items': [], 'total': 0}
    link_rows = (
        await db.execute(
            select(KnowledgeFile.file_id, KnowledgeFile.directory_id).where(
                KnowledgeFile.knowledge_id == knowledge.id
            )
        )
    ).all()
    link_dirs = {file_id: directory_id for file_id, directory_id in link_rows}
    base_map = await _build_knowledge_file_map(db, knowledge.id, authorized[0].id)
    items: list[dict[str, Any]] = []
    for file in authorized:
        issues: list[dict[str, Any]] = []
        has_original = original_exists(file)
        if not has_original:
            issues.append({'code': 'original_missing', 'ref': _filename(file)})
        if not _uses_markdown_references(file):
            if issues:
                items.append({'file_id': file.id, 'filename': _filename(file), 'issues': issues})
            continue
        current = await resolve_current_content(file, db)
        source_dir = base_map.directory_paths.get(link_dirs.get(file.id) or '', [])
        file_map = _KnowledgeFileMap(base_map.directory_paths, base_map.files_by_path, source_dir)
        attachments = await resolve_attachments(
            db,
            file=file,
            knowledge_id=knowledge.id,
            content=current['content'],
            user=user,
            request=request,
            file_map=file_map,
        )
        for attachment in attachments:
            status_value = attachment.get('status')
            if status_value in ('missing', 'ambiguous', 'unavailable'):
                issues.append({'code': f'attachment_{status_value}', 'ref': attachment.get('ref', '')})
        if issues:
            items.append(
                {
                    'file_id': file.id,
                    'filename': _filename(file),
                    'issues': issues,
                }
            )
    total = len(items)
    return {'items': items[offset : offset + limit], 'total': total}


# ---------------------------------------------------------------------------
# Background indexing (derived, fenced by version; never writes content back)


async def _embedding_readiness(request) -> dict[str, Any]:
    bypass = bool(await Config.get('rag.bypass_embedding_and_retrieval'))
    if bypass:
        return {'ready': True, 'bypass': True}
    engine = (await Config.get('rag.embedding_engine')) or ''
    ready = False
    if engine == 'openai':
        ready = bool(
            (await Config.get('rag.embedding_model'))
            and (await Config.get('rag.openai.api_key'))
            and (await Config.get('rag.openai.api_base_url'))
        )
    elif engine == 'ollama':
        ready = bool((await Config.get('rag.embedding_model')) and (await Config.get('rag.ollama.url')))
    elif engine == 'azure_openai':
        ready = bool(
            (await Config.get('rag.embedding_model'))
            and (await Config.get('rag.azure_openai.api_key'))
            and (await Config.get('rag.azure_openai.api_base_url'))
        )
    elif engine == 'provider':
        try:
            from open_webui.utils.media_assignment import EMBEDDING, assignment_state

            state = await assignment_state(EMBEDDING)
            ready = bool(state.get('ready'))
        except Exception:
            ready = False
    elif engine == '':
        try:
            from open_webui.env import USE_SLIM

            app = getattr(request, 'app', None)
            ready = (not USE_SLIM) and callable(getattr(app.state, 'EMBEDDING_FUNCTION', None))
        except Exception:
            ready = False
    return {'ready': ready, 'bypass': False}


async def index_document_in_background(
    request,
    user,
    file_id: str,
    knowledge_id: str,
    version: str,
    content: str,
) -> None:
    try:
        readiness = await _embedding_readiness(request)
    except Exception:
        readiness = {'ready': False, 'bypass': False}
    if not readiness.get('ready'):
        # Keep pending; a later configured reindex can recover from the stored version.
        return
    try:
        async with get_async_db_context() as db:
            doc = await db.get(KnowledgeDocument, file_id)
            if doc is None or doc.current_version != version:
                return
        if readiness.get('bypass'):
            await record_document_index_state(file_id, knowledge_id, version, 'completed')
            return

        from open_webui.routers import retrieval
        from open_webui.routers.retrieval import ProcessFileForm

        # Refresh the per-file collection first, then the knowledge collection.
        try:
            async with get_async_db_context() as db:
                with trusted_document_index(
                    file_id=file_id,
                    version=version,
                    knowledge_id=None,
                    content=content,
                    collection_name=f'file-{file_id}',
                ):
                    await retrieval.process_file(
                        request,
                        ProcessFileForm(file_id=file_id, content=content),
                        user=user,
                        db=db,
                    )
        except Exception as exc:
            log.warning('Could not refresh file collection for document %s: %s', file_id, exc)

        async with get_async_db_context() as db:
            from open_webui.retrieval.vector.async_client import ASYNC_VECTOR_DB_CLIENT

            try:
                if await ASYNC_VECTOR_DB_CLIENT.has_collection(collection_name=knowledge_id):
                    await ASYNC_VECTOR_DB_CLIENT.delete(collection_name=knowledge_id, filter={'file_id': file_id})
            except Exception as exc:
                log.debug('Could not clear old knowledge vectors for %s: %s', file_id, exc)
            with trusted_document_index(
                file_id=file_id,
                version=version,
                knowledge_id=knowledge_id,
                content=content,
                collection_name=knowledge_id,
            ):
                await retrieval.process_file(
                    request,
                    ProcessFileForm(file_id=file_id, content=content, collection_name=knowledge_id),
                    user=user,
                    db=db,
                )
        await record_document_index_state(file_id, knowledge_id, version, 'completed')
    except Exception as exc:
        log.warning('Document indexing failed for %s/%s: %s', file_id, knowledge_id, exc)
        try:
            await record_document_index_state(file_id, knowledge_id, version, 'failed', str(exc))
        except Exception:
            log.exception('Could not record document index failure for %s', file_id)
