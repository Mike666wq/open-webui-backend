# Knowledge reindex jobs

The following requests use synthetic data from a local ASGI test. The test replaced the embedding step. Separate tests use embedded Chroma and a simulated embedding provider.

`POST /api/v1/knowledge/b7f95ff8-8a99-411c-9918-024688f6e292/reindex-jobs` accepts either a nonempty list of file identifiers or `{"all_files":true}`. Unknown fields, blank identifiers and mixed selectors return 422. The server snapshots the visible links and versions before responding. Repeating an active request for the same account, library and version set returns the same job. A terminal job releases that key so a deliberate rebuild can run again.

```json
{"file_ids":["6dd79e66-f8c4-43e4-98af-7f65fe7f8b48"]}
```

The POST returned HTTP 202.

```json
{"job_id":"e6b1c149-be19-4ec6-bdda-f006c34ae25d","knowledge_id":"b7f95ff8-8a99-411c-9918-024688f6e292","status":"queued","total":1,"completed":0,"failed":0}
```

`GET /api/v1/knowledge/b7f95ff8-8a99-411c-9918-024688f6e292/reindex-jobs/e6b1c149-be19-4ec6-bdda-f006c34ae25d` returned HTTP 200. Both job routes require write access. Only the submitting account can poll. The worker checks the account and links again before embedding and publication.

```json
{"job_id":"e6b1c149-be19-4ec6-bdda-f006c34ae25d","knowledge_id":"b7f95ff8-8a99-411c-9918-024688f6e292","status":"completed","total":1,"completed":1,"failed":0}
```

Jobs progress from `queued` to `running` and finish as `completed` or `failed`. The counters count successes and failures separately. Any failure makes the final status `failed`. An empty library completes immediately. A version change or access loss prevents that item from publishing. Job status describes this attempt. The file's `index_state` describes the current version in this library.

`GET /api/v1/knowledge/b7f95ff8-8a99-411c-9918-024688f6e292/files/6dd79e66-f8c4-43e4-98af-7f65fe7f8b48/index-status` requires read access and returned HTTP 200. `status` is the MCP-compatible task lifecycle and uses only `queued`, `running`, `completed` or `failed`. `index_state` remains the legacy business state for the current document version and keeps its `pending`, `completed`, `failed` and `unknown` values. These fields are intentionally separate.

```json
{"file_id":"6dd79e66-f8c4-43e4-98af-7f65fe7f8b48","knowledge_id":"b7f95ff8-8a99-411c-9918-024688f6e292","status":"completed","index_state":"completed"}
```

While an item is present in an active job, `status` follows that job's `queued` or `running` state. After the item finishes, it follows the resulting `completed` or `failed` index state. Older rows and legacy files with `index_state: pending` or `unknown` have no durable MCP task record, so the endpoint reports `status: queued` while preserving the original `index_state` value. Clients that only read `index_state` remain compatible.

## Recovery and deployment

Alembic revision `e21ab971dc32` follows `c750191c3382`. A singleton lease allows one worker per database. It expires after 90 seconds and renews every 30 seconds. Each item has three attempts including interrupted claims. Transient failures defer the next attempt by two and then four seconds. Each terminal item updates the counters and removes itself in the same transaction as publication. A restart resumes outstanding items.

All vector readers must use the generation-aware guard. Roll out readers together before accepting jobs. The worker verifies staged IDs before switching the active generation. It then deletes previously visible IDs. Interrupted cleanup can leave hidden rows. Downgrading drops the queue and generation pointers and cannot undo vector-store changes. Drain jobs and reconcile inactive vectors before switching to older readers. A new embedding dimension requires a compatible collection. An incompatible insertion fails while the previous generation remains visible.
