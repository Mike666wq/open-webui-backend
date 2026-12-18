# Knowledge document library contract

Shared by the web editor and MCP. Routes live under `/api/v1/knowledge`.

## Endpoints

### `GET /api/v1/knowledge/{knowledge_id}/documents/{file_id}`

Returns the authoritative document with its current derived index state:

```json
{
  "file_id": "...",
  "filename": "guide.md",
  "content": "markdown text",
  "version": "sha256:0123456789abcdef",
  "attachments": [
    {"ref": "/api/v1/files/<id>/content", "file_id": "<id>", "alt": "插图", "status": "ready"}
  ],
  "index_state": "completed"
}
```

- `content` is the original uploaded bytes decoded as UTF-8 for editable text/Markdown files whenever those bytes are readable. Existing uploads work without migration; extracted/indexed text never overrides them.
- `version` is opaque; clients must pass it back unchanged as `expected_version`.
- `index_state` is one of `completed`, `pending`, `failed`, `unknown` (managed indexing stores per-knowledge recovery state; legacy files fall back to existing metadata).
- Responses carry `Cache-Control: private, no-store`.

### `PUT /api/v1/knowledge/{knowledge_id}/documents/{file_id}`

Request:

```json
{"content": "markdown text", "expected_version": "sha256:...", "request_id": "uuid"}
```

Returns the same body shape as `GET`. The new version is content-addressed; the original file bytes and download route are updated together, and the previous content is retained in history. `request_id` is idempotent: replaying the same payload returns the same result; reusing it with another payload returns `409` `idempotency_conflict`. A stale `expected_version` returns `409` `version_conflict` (with `current_version`). Only text/Markdown files are editable (`415` `document_not_editable`). Files still processing return `409` `file_processing`.

### `GET /api/v1/knowledge/{knowledge_id}/documents/{file_id}/versions`

```json
{"items": [{"version": "sha256:...", "created_at": 1760000000}]}
```

Current version first, followed by saved versions newest-first. Legacy files without saved rows expose their synthesized current version.

### `GET /api/v1/knowledge/{knowledge_id}/documents/{file_id}/versions/{version}`

Returns the same body shape restored from that saved version. Historical versions that are not current report `index_state: "unknown"` unless an index row matches that version.

### `PUT` restore

Restore by calling `PUT` with the historical version's `content`, the current `version` as `expected_version`, and a fresh `request_id`. This appends/reuses that content version as current.

### `GET /api/v1/knowledge/{knowledge_id}/documents/health?limit=50&offset=0`

Read-only health report over files in the requested knowledge base that the caller may read:

```json
{
  "items": [
    {"file_id": "...", "filename": "broken.md", "issues": [{"code": "attachment_missing", "ref": "no-such-file.png"}]}
  ],
  "total": 1
}
```

`items` only contains documents with issues; `total` counts all issue-bearing authorized documents before pagination.

Issue codes:

| code | ref |
| --- | --- |
| `original_missing` | document filename |
| `attachment_missing` | raw Markdown reference |
| `attachment_ambiguous` | raw Markdown reference |
| `attachment_unavailable` | raw Markdown reference (resolved target lacks original bytes or caller cannot read it) |

## Attachment resolution

Markdown images and links are parsed outside fenced code blocks, inline code, HTML comments and reference definitions. Supported explicit references:

- site file URLs `/api/v1/files/{file_id}/content` (and same-origin full URLs)
- `data://{file_id}`
- same-knowledge-base relative paths resolved from the document's directory (`./`, `../`, `path/file`), with percent-decoding and root-escape rejection

External URLs are classified `external` and are never fetched. Resolution never expands authorization: an inaccessible target returns `unavailable` with `file_id: null`, and only resolved, readable targets create reference-protection rows. Attachment statuses are `ready`, `missing`, `ambiguous`, `external`, `unavailable`.

## Versioning and indexing invariants

- Tables: `knowledge_document`, `knowledge_document_version`, `knowledge_document_attachment`, `knowledge_document_index`, `knowledge_document_update`.
- `knowledge_document_attachment` rows are current per `(file_id, knowledge_id)` and participate in `utils/resource_service.py` reference protection and recycle/purge cleanup.
- Indexing is derived from the authoritative version. It updates only `knowledge_document_index` (fenced by `version`); old index jobs cannot overwrite content, original bytes or versions.
- Legacy `POST /api/v1/files/{id}/data/content/update` returns `409 document_managed` for a versioned document. Legacy indexing rejects content overrides for managed documents and derives from the current version instead.
- Existing uploads and knowledge-file routes remain compatible; shared knowledge read/write and v2 import access checks are enforced per route.
