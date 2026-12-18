# Global search interface (2026-12-18)

Backend extension of the existing workspace search. No new external calls, embeddings or
vector lookups are made; everything is read from the local database under the caller's
existing read permissions.

## `GET /api/v1/search`

Query parameters (existing plus new `kind` values):

| param | values |
| --- | --- |
| `q` | string, max 500 |
| `kind` | `all` (default), `chat`, `message`, `note`, `recording`, `knowledge`, `knowledge_file` |
| `sharing` | `all` (default), `mine`, `shared` |
| `scope` | existing `folder:<id>` / `channel:<id>`; when non-empty, `knowledge` and `knowledge_file` are excluded (they are not scoped to chat folders/channels) |
| `page` | integer >= 1 (page size 24, unchanged) |

`note` remains the existing note search (recording transcripts are notes and keep working
through `note`). Existing `chat` / `message` / `note` fields and behavior are unchanged.
`recording` is the owner-only raw transcript/title source for completed recording tasks.

### Response

Unchanged envelope:

```json
{
  "items": [
    {
      "id": "knowledge_file:<file_id>",
      "kind": "knowledge_file",
      "title": "guide.md",
      "context": "My knowledge base",
      "snippet": "...matched text excerpt (200 chars)...",
      "preview": "...content excerpt around the match (2400 chars)...",
      "url": "/workspace/knowledge/<knowledge_id>?file=<file_id>",
      "updated_at": 1760000000,
      "shared": false,
      "pinned": false,
      "knowledge_id": "<knowledge_id>",
      "file_id": "<file_id>"
    }
  ],
  "has_more": false,
  "scopes": [],
  "kinds": ["chat", "message", "note", "recording", "knowledge", "knowledge_file"]
}
```

`SearchResult` fields:

- `id`: existing prefixes per kind; new:
  - `recording:<recording_id>`
  - `knowledge:<knowledge_id>`
  - `knowledge_file:<file_id>` (one result per physical file even when linked to multiple readable knowledge bases)
- `kind`: `chat | message | note | recording | knowledge | knowledge_file`
- `title`: chat/note title, recording title, file filename (`knowledge_file`), or knowledge base name (`knowledge`)
- `context`: existing folder/channel/label strings; for `recording` it is `Personal recording`; for `knowledge` it is `Personal knowledge` / `Shared knowledge`; for `knowledge_file` it is the readable knowledge base name
- `snippet`: short excerpt for the result list
- `preview`: up to 2400-char excerpt used by the preview pane (for `recording`, from the raw ASR transcript snapshot; for `knowledge_file`, around the first matched term in searchable content)
- `url`: deep link:
  - `recording`: `/notes/recordings?id=<recording_id>` (URL-encoded `recording_id`; existing Recordings page reads `?id=`)
  - `knowledge`: `/workspace/knowledge/<knowledge_id>`
  - `knowledge_file`: `/workspace/knowledge/<knowledge_id>?file=<file_id>` (URL-encoded `file_id`)
- `updated_at`: epoch seconds (existing behavior)
- `shared`: true when the resource is not owned by the caller (knowledge/file: knowledge base owner differs, or a read grant exists on the knowledge base); always `false` for owner-only `recording`
- `pinned`: unchanged (`false` for the new kinds)
- `knowledge_id`: new optional field, set for `knowledge` and `knowledge_file`
- `file_id`: new optional field, set for `knowledge_file`
- `recording_id`: new optional field, set for `recording`

### Matching rules

- `recording`: only the caller's own `Recording` rows with `state = 'completed'` are
  eligible (private, no sharing grants); matches every search term against `Recording.title`
  OR the raw ASR transcript snapshot in `Recording.data.chunks[].text`. Snippet/preview use
  the raw transcript snapshot. Works even if the linked transcript note was renamed,
  edited, recycled or never created.
- Recording/transcript note dedupe: for `kind=all` (and `kind=recording`), when the
  caller's completed recording matches the query, its linked transcript note is omitted
  from `note` results so the same recording is not returned twice. With `kind=note`, the
  transcript note remains searchable; edited-only content that does not match the raw
  snapshot still returns a `note` result, and a transcript note shared with another user
  is visible to that reader as a note without exposing the owner's `recording` result.
- `knowledge`: matches every search term against `Knowledge.name` OR `Knowledge.description`
  (title/name exact or substring ranks first, same helper as chats/notes).
- `knowledge_file`: matches every search term against `File.filename` OR
  `File.data.content` (the authoritative searchable extracted/edited text, capped with
  `RAG_FILE_CONTENT_SEARCH_MAX_CHARS`). Name matches outrank content-only matches.
  Snippet/preview use the matched content excerpt; filename-only matches preview the start
  of the searchable content.
- Empty `q` keeps the fast recent-results path: no content scan; knowledge/knowledge_file
  return recent readable items ordered by `rank, updated_at desc, source, id`.
- Existing chat tag/folder/pinned/archived/shared filter tokens only apply to chats and
  exclude the new knowledge kinds from that result set.

### Permission, recycle and revocation rules

- Knowledge sources are included only when the caller owns the knowledge base or has a
  `read` access grant (user/group/public `*`) on `AccessGrant(resource_type='knowledge')`.
- Recycled/purging/paused/private `knowledge`, `knowledge_file` links, knowledge
  directories and `file` rows are excluded using the same `ResourceEntry` visibility
  rules as the rest of the app.
- v2 managed import files are visible only in their source knowledge base under the
  existing `managed_file_visible_in_knowledge` rules; invalid/incomplete markers fail
  closed.
- `recording` is included only when the existing notes feature gate is enabled for the
  caller; it is owner-scoped (`Recording.user_id == user.id`), excludes non-completed
  states, and honours recycle/blocked entries on `recording` and its linked `note`.
  Deleting/blocking the recording hides the `recording` result (its retained note may
  still appear as `note`); recycling the transcript note leaves the private recording
  snapshot searchable.
- Permissions and recycle state are evaluated on every request (no cache), so revoked
  grants/links disappear immediately. Filtering happens before pagination and `has_more`.
- Duplicate/shared files: if the same `file_id` is linked to several readable knowledge
  bases, SQL dedupes per `file_id` deterministically, preferring a knowledge base owned by
  the caller, then most recently updated, then lowest `knowledge_id`. The selected
  `knowledge_id` is the one used in `url` and `knowledge_id`. `sharing=mine/shared` is
  applied to the knowledge base owner before dedupe.
- `has_more` and page boundaries are computed on the permission-filtered, deduped union
  with deterministic ordering `(rank, updated_at desc, source, id)`, so pages do not
  repeat or skip on stable data.

## Document preview

- Search results already include `preview` (`recording`: raw ASR transcript excerpt;
  `knowledge_file`: content excerpt around the match; `knowledge`: description excerpt).
- Full recording read/preview uses the existing owner-only route
  `GET /api/v1/recordings/{id}` (returns `title`, `text`, `segments`, `note_id`,
  `summary_note_ids`, `source_present`, etc., 404 for other users/deleted tasks); the
  Recordings page deep link is `/notes/recordings?id=<recording_id>`.
- Full document read/preview uses the existing route:
  `GET /api/v1/knowledge/{knowledge_id}/documents/{file_id}` (body: `file_id`, `filename`,
  `content`, `version`, `attachments`, `index_state`), which re-checks knowledge/file read
  access and recycle state on each request and sets `Cache-Control: private, no-store`.
- Full knowledge base read uses the existing route `GET /api/v1/knowledge/{knowledge_id}`.
- No private content is sent to external services while searching or previewing.
