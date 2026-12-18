"""Pure helpers for the workspace closed loop (chat → note → knowledge → chat).

Everything here is import-safe: no database, no settings, no application
state. The frontend keeps a byte-compatible JS port of
`canonical_note_title` / `canonical_note_content` /
`note_snapshot_fingerprint`, so a change here must be mirrored there or
snapshots will flip to `changed` on every readiness check.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

# The canonical fallback title. It is deliberately a literal, not a
# localization key: a translated 'Untitled' would change the fingerprint and
# make every snapshot look modified after a language switch.
UNTITLED_TITLE = 'Untitled'


def canonical_note_title(title: Any) -> str:
    """Return the title used for fingerprints and filenames.

    Blank (None, non-string, whitespace-only) titles collapse to the literal
    'Untitled' so the fingerprint stays stable.
    """
    if isinstance(title, str) and title.strip():
        return title
    return UNTITLED_TITLE


def canonical_note_content(note_data: Any) -> str:
    """Return `note_data?.content?.md ?? ''` with Python semantics."""
    if not isinstance(note_data, dict):
        return ''
    content = note_data.get('content')
    if not isinstance(content, dict):
        return ''
    md = content.get('md')
    return md if isinstance(md, str) else ''


def note_snapshot_fingerprint(title: Any, content: Any) -> str:
    """SHA256 over a JSON.stringify-compatible payload.

    Mirrors the JS helper exactly: `sha256(JSON.stringify([title, content]))`.
    `ensure_ascii=False` keeps non-ASCII characters unescaped and the compact
    separators match JSON.stringify's default output.
    """
    payload = json.dumps(
        [canonical_note_title(title), content if isinstance(content, str) else ''],
        ensure_ascii=False,
        separators=(',', ':'),
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


_FILENAME_SANITIZE_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_FILENAME_MAX_STEM = 100


def safe_markdown_filename(title: Any) -> str:
    """Turn a note title into a filesystem-safe `<stem>.md` name."""
    stem = canonical_note_title(title)
    stem = _FILENAME_SANITIZE_RE.sub(' ', stem)
    stem = re.sub(r'\s+', ' ', stem).strip().strip('.')
    if len(stem) > _FILENAME_MAX_STEM:
        stem = stem[:_FILENAME_MAX_STEM].strip().strip('.')
    return f'{stem or UNTITLED_TITLE}.md'


def structured_loop_error(
    code: str,
    stage: str,
    message: str,
    retryable: bool = True,
    file_id: str | None = None,
    status_code: int = 400,
    extra: dict | None = None,
) -> Any:
    """Build an HTTPException whose detail follows the loop error contract.

    Errors surfaced to the workspace loop UI always carry
    `{code, stage, message, retryable}` (plus an optional `file_id`) so the
    client can render a specific message and a retry affordance instead of
    `[object Object]`.
    """
    from fastapi import HTTPException

    detail: dict[str, Any] = {
        'code': code,
        'stage': stage,
        'message': message,
        'retryable': retryable,
    }
    if file_id:
        detail['file_id'] = file_id
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _message_text_from_parts(parts: Any) -> str:
    """Flatten a chat message content that is a list of typed parts."""
    if not isinstance(parts, list):
        return ''
    texts: list[str] = []
    for part in parts:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict):
            for key in ('text', 'content'):
                value = part.get(key)
                if isinstance(value, str) and value.strip():
                    texts.append(value)
                    break
                if isinstance(value, list):
                    nested = _message_text_from_parts(value)
                    if nested:
                        texts.append(nested)
                        break
    return '\n'.join(text for text in texts if text).strip()


def _single_message_text(message: Any) -> str:
    """Extract visible text from one chat message (string / parts / dict)."""
    if message is None:
        return ''
    if isinstance(message, str):
        return message.strip()
    if not isinstance(message, dict):
        return ''
    content = message.get('content')
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return _message_text_from_parts(content)
    if isinstance(content, dict):
        for key in ('md', 'text'):
            value = content.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ''
    return ''


def extract_chat_message_content(chat_data: Any, message_id: str) -> str:  # noqa: C901
    """Return the visible text of one chat message, or '' when not found.

    Accepts a chat payload in any of the shapes that exist in the wild:
    - a chat object with a `.chat` attribute (ChatModel) or a plain dict,
    - messages as a top-level list (`chat.messages`),
    - messages nested under `chat.chat.messages`,
    - the history map `chat.history.messages` keyed by message id,
    - message content as a plain string, a list of typed parts, or a dict.
    """
    if chat_data is None:
        return ''
    chat = getattr(chat_data, 'chat', chat_data)
    if not isinstance(chat, dict):
        return ''

    candidates: list[Any] = []
    for container_key in ('messages',):
        container = chat.get(container_key)
        if isinstance(container, list):
            candidates.append({index: message for index, message in enumerate(container)})
        elif isinstance(container, dict):
            candidates.append(container)

    history = chat.get('history')
    if isinstance(history, dict):
        history_messages = history.get('messages')
        if isinstance(history_messages, dict):
            candidates.append(history_messages)

    # A message id can name a position in the top-level list, a key in the
    # history map, or live in a `messageId`/`id` field — check all of them.
    for container in candidates:
        message = container.get(message_id)
        text = _single_message_text(message)
        if text:
            return text

    for container in candidates:
        for message in container.values():
            if isinstance(message, dict) and message_id in (message.get('id'), message.get('messageId')):
                text = _single_message_text(message)
                if text:
                    return text

    return ''


def merge_note_knowledge_snapshot(meta: Any, kb_id: str, snapshot: dict) -> dict:
    """Merge one per-KB snapshot into `meta.note_knowledge` without clobbering.

    Returns a new meta dict; unrelated top-level keys and the snapshots of
    other knowledge bases are preserved untouched. A legacy non-dict
    `note_knowledge` value is discarded rather than crashing the write.
    """
    merged_meta = dict(meta) if isinstance(meta, dict) else {}
    existing = merged_meta.get('note_knowledge')
    note_knowledge = dict(existing) if isinstance(existing, dict) else {}

    current = note_knowledge.get(kb_id)
    if not isinstance(current, dict):
        current = {}
    note_knowledge[kb_id] = {**current, **snapshot}
    merged_meta['note_knowledge'] = note_knowledge
    return merged_meta


def merge_note_knowledge_link(meta: Any, kb_id: str, link: dict) -> dict:
    """Merge one explicit note→knowledge link into `meta.note_links`.

    Links are stored separately from snapshots so the legacy snapshot
    protocol (`meta.note_knowledge`) is never rewritten by a link operation.
    """
    merged_meta = dict(meta) if isinstance(meta, dict) else {}
    existing = merged_meta.get('note_links')
    note_links = dict(existing) if isinstance(existing, dict) else {}
    current = note_links.get(kb_id)
    if not isinstance(current, dict):
        current = {}
    note_links[kb_id] = {**current, **link}
    merged_meta['note_links'] = note_links
    return merged_meta


def remove_note_knowledge_link(meta: Any, kb_id: str) -> tuple[dict, dict | None]:
    """Remove one link from `meta.note_links`, preserving all other meta."""
    merged_meta = dict(meta) if isinstance(meta, dict) else {}
    existing = merged_meta.get('note_links')
    note_links = dict(existing) if isinstance(existing, dict) else {}
    removed = note_links.pop(kb_id, None)
    merged_meta['note_links'] = note_links
    return merged_meta, removed if isinstance(removed, dict) else None


def merge_note_knowledge_audit(meta: Any, kb_id: str, trace: dict) -> dict:
    """Merge sync traceability fields into `meta.note_knowledge_audit`.

    Tracebacks are stored beside snapshots, not inside the legacy snapshot
    contract, so existing readers keep working.
    """
    merged_meta = dict(meta) if isinstance(meta, dict) else {}
    existing = merged_meta.get('note_knowledge_audit')
    audit = dict(existing) if isinstance(existing, dict) else {}
    current = audit.get(kb_id)
    if not isinstance(current, dict):
        current = {}
    audit[kb_id] = {**current, **trace}
    merged_meta['note_knowledge_audit'] = audit
    return merged_meta


def snapshot_entries_from_meta(meta: Any) -> dict[str, tuple[dict, str]]:
    """Return known snapshot mappings from both current and legacy namespaces.

    `meta.note_knowledge` is the workspace-loop protocol. Recording notes
    written by the older recordings page keep `meta.recording_knowledge[kb_id]`
    (a bare file id) plus `meta.recording_knowledge_sync[kb_id]`. Those legacy
    entries stay readable and are exposed as snapshots; `note_knowledge`
    always wins when both exist for the same base.
    """
    if not isinstance(meta, dict):
        return {}
    entries: dict[str, tuple[dict, str]] = {}
    note_knowledge = meta.get('note_knowledge')
    if isinstance(note_knowledge, dict):
        for kb_id, snapshot in note_knowledge.items():
            if isinstance(kb_id, str) and isinstance(snapshot, dict):
                entries[kb_id] = (dict(snapshot), 'note_knowledge')
    recording = meta.get('recording_knowledge')
    recording_sync = meta.get('recording_knowledge_sync')
    if isinstance(recording, dict):
        for kb_id, raw_file_id in recording.items():
            if not isinstance(kb_id, str) or kb_id in entries:
                continue
            file_id = raw_file_id.get('file_id') if isinstance(raw_file_id, dict) else raw_file_id
            if not isinstance(file_id, str) or not file_id:
                continue
            sync = recording_sync.get(kb_id) if isinstance(recording_sync, dict) else None
            sync = sync if isinstance(sync, dict) else {}
            entries[kb_id] = (
                {
                    'file_id': file_id,
                    'fingerprint': sync.get('fingerprint'),
                    'updated_at': sync.get('updated_at'),
                    'legacy_namespace': 'recording_knowledge',
                },
                'recording_knowledge',
            )
    return entries


def _grant_triplet(grant: Any) -> tuple[str, str, str] | None:
    if isinstance(grant, dict):
        principal_type = grant.get('principal_type')
        principal_id = grant.get('principal_id')
        permission = grant.get('permission')
    else:
        principal_type = getattr(grant, 'principal_type', None)
        principal_id = getattr(grant, 'principal_id', None)
        permission = getattr(grant, 'permission', None)
    if not all(isinstance(value, str) and value.strip() for value in (principal_type, principal_id, permission)):
        return None
    principal_type = principal_type.strip()
    principal_id = principal_id.strip()
    permission = permission.strip()
    # Mirrors access-grant normalization: wildcard user write is not a grant.
    if principal_type == 'user' and principal_id == '*' and permission != 'read':
        return None
    return (principal_type, principal_id, permission)


def normalize_permission_grants(access_grants: Any) -> list[list[str]]:
    """Canonical, order-independent list of access grants for domain hashing."""
    grants = access_grants if isinstance(access_grants, (list, tuple, set)) else []
    normalized = {triplet for triplet in (_grant_triplet(grant) for grant in grants) if triplet is not None}
    return [list(item) for item in sorted(normalized)]


def permission_domain_fingerprint(owner_id: Any, access_grants: Any, folder_chain: Any = None) -> str:
    """Fingerprint the effective access audience of a note or knowledge base.

    Two resources share a domain only when the effective owners and grants
    match. Folder owners/grants contribute to a note's audience; folders that
    add nothing beyond the note owner leave the domain unchanged. Different
    fingerprints are treated as a cross-permission-domain boundary: links are
    rejected and snapshots require an explicit confirmed copy.
    """
    owners = {str(owner_id)} if owner_id else set()
    grants = {tuple(item) for item in normalize_permission_grants(access_grants)}
    if isinstance(folder_chain, (list, tuple)):
        for folder in folder_chain:
            if not isinstance(folder, dict):
                continue
            folder_owner = folder.get('owner_id')
            if isinstance(folder_owner, str) and folder_owner:
                owners.add(folder_owner)
            for item in normalize_permission_grants(folder.get('grants')):
                grants.add(tuple(item))
    payload = {
        'version': 1,
        'owners': sorted(owners),
        'grants': [list(item) for item in sorted(grants)],
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


_DATA_URI_RE = re.compile(r'data://([A-Za-z0-9_-]+)')


def _collect_note_references(value: Any, attachment_ids: set[str], data_uri_ids: set[str], depth: int = 0) -> None:
    if depth > 32:
        return
    if isinstance(value, dict):
        if value.get('type') == 'fileAttachment':
            attrs = value.get('attrs')
            if isinstance(attrs, dict):
                file_id = attrs.get('id')
                if isinstance(file_id, str) and file_id:
                    attachment_ids.add(file_id)
        for nested in value.values():
            _collect_note_references(nested, attachment_ids, data_uri_ids, depth + 1)
    elif isinstance(value, list):
        for nested in value:
            _collect_note_references(nested, attachment_ids, data_uri_ids, depth + 1)
    elif isinstance(value, str):
        for match in _DATA_URI_RE.findall(value):
            data_uri_ids.add(match)


def note_snapshot_manifest(note_data: Any) -> dict:
    """Describe pages, versions and attachment references without dereferencing.

    The manifest lets snapshot status trace what was copied (all pages,
    versions, `data://` image references) without granting access to any
    attached file: attachment ids are only kept in the private note meta and
    file permission checks are untouched.
    """
    data = note_data if isinstance(note_data, dict) else {}
    pages = data.get('pages')
    page_items = [page for page in pages if isinstance(page, dict)] if isinstance(pages, list) else []
    if not page_items:
        content = data.get('content') if isinstance(data.get('content'), dict) else None
        page_items = [
            {
                'id': 'main',
                'content': content or {},
                'versions': data.get('versions') if isinstance(data.get('versions'), list) else [],
            }
        ]
    attachment_ids: set[str] = set()
    data_uri_ids: set[str] = set()
    version_count = 0
    page_ids: list[str] = []
    for page in page_items:
        page_id = page.get('id')
        if isinstance(page_id, str) and page_id:
            page_ids.append(page_id)
        pages_versions = page.get('versions')
        if isinstance(pages_versions, list):
            version_count += len(pages_versions)
            _collect_note_references(pages_versions, attachment_ids, data_uri_ids)
        _collect_note_references(page.get('content'), attachment_ids, data_uri_ids)
    # Legacy whole-note content/versions outside pages still count.
    _collect_note_references(data.get('content'), attachment_ids, data_uri_ids)
    _collect_note_references(data.get('versions'), attachment_ids, data_uri_ids)
    return {
        'page_count': len(page_items),
        'page_ids': page_ids,
        'version_count': version_count,
        'pages_revision': data.get('pages_revision') if isinstance(data.get('pages_revision'), int) else 0,
        'attachment_ids': sorted(attachment_ids),
        'data_uri_ids': sorted(data_uri_ids),
        'data_uri_count': len(data_uri_ids),
    }


def snapshot_file_provenance(file_meta: Any, note_id: str, knowledge_id: str) -> str:
    """Classify whether an existing file is provably this note's snapshot.

    Returns `verified` when the file metadata identifies it as a note snapshot
    for this note and base; `foreign` when provenance is missing or belongs to
    something else. Callers must never overwrite a non-verified file.
    """
    if not isinstance(file_meta, dict):
        return 'foreign'
    if file_meta.get('source') != 'note_knowledge':
        return 'foreign'
    if file_meta.get('note_id') != note_id:
        return 'foreign'
    collection = file_meta.get('collection_name')
    if collection and collection != knowledge_id:
        return 'foreign'
    return 'verified'


def snapshot_expected_file_hash(snapshot: Any, file_meta: Any) -> str | None:
    for source in (snapshot, file_meta):
        if isinstance(source, dict):
            value = source.get('file_hash')
            if isinstance(value, str) and len(value) == 64:
                return value
    return None


def snapshot_content_hash(content: str) -> str:
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def snapshot_file_conflict(snapshot: Any, file_meta: Any, current_content: str | None) -> bool:
    """True when the stored KB snapshot was modified outside this note.

    Only compares when a prior content hash is known. Legacy snapshots without
    a recorded hash are not treated as conflicting; provenance still guards
    against overwriting files of unknown origin.
    """
    expected = snapshot_expected_file_hash(snapshot, file_meta)
    if not expected:
        return False
    if isinstance(current_content, str):
        actual = snapshot_content_hash(current_content)
    elif isinstance(file_meta, dict):
        actual = file_meta.get('file_hash')
    else:
        actual = None
    return bool(isinstance(actual, str) and actual and actual != expected)


def classify_link_state(
    kb_exists: bool,
    external: bool,
    can_read: bool,
    permission_matches: bool,
) -> str:
    """Classify an explicit note→knowledge link for readiness display."""
    if not kb_exists or external or not can_read:
        return 'unavailable'
    if not permission_matches:
        return 'permission-mismatch'
    return 'linked'


def classify_snapshot_state(flags: dict) -> str:
    """Classify a note→knowledge snapshot into one of the loop states.

    Expected flag keys (missing keys default to False):
    - kb_exists: the knowledge base row still exists
    - can_write: the current user may write to the KB
    - external: the KB is an external (read-only) source
    - file_exists: the mapped File row still exists
    - linked: the (knowledge_id, file_id) relation still exists
    - fingerprint_matches: snapshot fingerprint == current fingerprint
    - index_failed / index_pending: reported indexing state

    Precedence: unavailable → failed → indexing → changed → synced.
    """

    def flag(name: str) -> bool:
        return bool(flags.get(name))

    if (
        not flag('kb_exists')
        or not flag('file_exists')
        or not flag('can_write')
        or flag('external')
        or not flag('linked')
    ):
        return 'unavailable'
    if flag('index_failed'):
        return 'failed'
    if flag('index_pending'):
        return 'indexing'
    if not flag('fingerprint_matches'):
        return 'changed'
    return 'synced'
