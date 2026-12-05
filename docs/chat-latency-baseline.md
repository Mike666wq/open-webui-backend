# Chat path latency: instrumentation and local baseline

Diagnostic scope only. No chat behaviour, protocol, permission or reconnect
semantics change: the instrumentation is content-free, off by default, and the
benchmark runs against a temporary database and a loopback synthetic model.

## What is measured

`backend/open_webui/utils/chat_latency.py` records one trace per model task of a
`POST /api/chat/completions` request. Reasoning and visible answer text are
recorded independently, because a reasoning model emits thinking before any
answer and a non-streaming response can carry no text at all (tool calls only).
The stage vocabulary is fixed:

| stage | marked when |
| --- | --- |
| `request_received` | the handler body starts (after `get_verified_user`) |
| `model_catalog_ready` | `get_all_models` / `load_provider_models` returned |
| `turn_write_start` / `turn_write_end` | chat metadata resolution and turn persistence |
| `preprocess_start` / `preprocess_end` | `process_chat_payload` |
| `history_loaded` | system prompt, DB history load, compaction and message sanitisation done |
| `aux_start` / `aux_end` | auxiliary rewriting/retrieval window (memory, web search, legacy tool calling, file/knowledge retrieval) |
| `dispatch_start` | the main model call (`chat_completion_handler`) is issued |
| `upstream_responded` | a streaming response object came back from the provider layer |
| `first_reasoning` | first non-empty reasoning delta received from the model |
| `first_content` | first non-empty visible answer delta received from the model |
| `first_event` | first `chat:completion` / `response:completion` event carrying any text was sent to the browser |
| `first_reasoning_event` / `first_content_event` | first such event carrying reasoning / answer text |

Each trace also carries `route` (`single` / `multi`), `purpose` (fixed
vocabulary, unknown values folded to `other`), `outcome`
(`success` / `failed` / `cancelled` / `paused` / `incomplete`), and
`aux_calls` (model invocations made inside the `aux_start` → `aux_end` window;
the main dispatch and tool follow-ups are outside it, so they are not counted).

Outcome rules: a provider error makes the turn `failed` and cannot be
overwritten by transport completion. In the saved-stream path the decision is
taken on the already-parsed SSE event inside `streaming_chat_response_handler`:
top-level `error`, `type: "error"` or `type: "response.failed"`. Business events
and the HTTP response are emitted exactly as before. The raw SSE fallback for
API clients parses whole `data:` lines before classification, so answer text
containing the word "error" is not mistaken for a failure. Cancellation is
terminal. Non-streaming bodies are only marked `first_reasoning` /
`first_content` when they actually contain non-empty text; a tool-call-only or
empty response produces no first-token mark.

Derived fields: `reasoning_ttft_ms` and `content_ttft_ms` (`dispatch_start` →
first text), `ttft_ms` (earlier of the two), `dispatch_to_first_event_ms`,
`dispatch_to_first_reasoning_event_ms`, `dispatch_to_first_content_event_ms`,
`dispatch_to_upstream_ms`, `preprocess_ms`, `aux_ms`, `turn_write_ms`,
`total_ms`.

Nothing is recorded that grows with traffic: no message text, tool arguments,
credentials, chat ids, user ids or model ids. Disabled unless
`ENABLE_CHAT_LATENCY_TRACE=true`; the disabled path is a no-op object, so the
chat path only pays a boolean check and never decodes a response body for
diagnostics.

## P1 changes covered by this baseline

- **Per-request private provider catalog** (`utils/models.py`): the catalog is
  stored on `request.state` keyed by the verified user id and reused by the main
  dispatch, auxiliary calls and every fan-out column. Empty catalogs are cached
  too; a request-scoped lock coalesces concurrent cold loads; a different user
  id reloads; `refresh=True` bypasses the cache and `get_all_models(refresh=True)`
  passes it through on both return paths; a user object without an id is never
  cached under `None`. Nothing is written to `app.state` or Redis.
  Measured: 47 chat requests + 5 explicit checks produced exactly 52 catalog
  loads — one per request, including the 2-column multi-model fan-out and the
  query-generation auxiliary call.
- **Pure note attachments skip query generation** (`utils/middleware.py`): the
  query model is skipped only when every attachment already injects full text
  independently of the query (explicit `context: "full"` or a note). The
  `full_context` argument passed to the source reader keeps its old meaning, and
  note access checks are unchanged. Measured: full note 0 auxiliary calls, pure
  note 0, mixed note + retrieval item 1 per request (5/5 non-stream requests).
- **`get_chat_context_usage` fast path** (`utils/context_compaction.py`): with
  compaction disabled it returns before reading the extra message table.
  Measured: 0 message-table reads and `context_usage = null`; GET chat still
  returns the normal history; with compaction enabled the same request makes 1
  message-table read, reports 1450 tokens and matches the route response.

## Running the baseline

```bash
.venv/bin/python scripts/bench_chat_latency.py --runs 8
```

The script runs the application's own startup (`lifespan`) with a disposable
SQLite database, starts a loopback OpenAI-compatible upstream, and drives the
real endpoint with a saved chat and a session id, so the fan-out task and the
streaming middleware are exercised. The synthetic model emits **three reasoning
deltas from 40 ms**, then **visible tokens from 75 ms** (20 tokens, 2 ms apart).
Completion is observed through the persisted reply (`done` plus non-empty
content) and the trace ring, with a 120 s timeout — never through the task
registry, which may already have cleaned up.

Scenarios: new conversation, short history, 50-message and 500-message
histories, multi-model fan-out (2 columns), a normal chat with a full-text note
attachment, the same note without full context, a mixed note + retrieval item
that still needs the query model, an internal note chat, two provider failure
fixtures (raw SSE `error` and `response.failed`), plus explicit checks for the
provider-catalog cache and the `get_chat_context_usage` fast path. Every chat
request asserts exactly one provider catalog load.

## Baseline (macOS arm64, Python 3.12.16, in-process ASGI + loopback HTTP, 8 runs)

`n` is the number of traces (multi-model counts two per request).

| scenario | n | total p50/p95 | reasoning TTFT p50/p95 | content TTFT p50/p95 | endpoint wall p50/p95 |
| --- | --- | --- | --- | --- | --- |
| new chat | 8 | 160.7 / 183.9 ms | 45.3 / 45.5 ms | 76.3 / 76.5 ms | 175.9 / 203.2 ms |
| short history | 8 | 168.3 / 174.0 ms | 45.1 / 45.8 ms | 76.1 / 76.9 ms | 183.9 / 310.4 ms |
| 50 messages | 8 | 171.2 / 173.8 ms | 45.2 / 45.4 ms | 76.1 / 76.4 ms | 185.6 / 188.1 ms |
| 500 messages | 8 | 186.3 / 328.6 ms | 45.8 / 46.2 ms | 76.3 / 76.7 ms | 204.5 / 346.0 ms |
| multi-model (2) | 16 | 193.9 / 200.0 ms | 48.5 / 50.2 ms | 79.3 / 81.2 ms | 212.0 / 218.2 ms |
| note attachment (full) | 8 | 178.4 / 181.9 ms | 45.2 / 46.0 ms | 75.9 / 76.8 ms | 193.9 / 198.7 ms |
| note attachment (retrieval) | 8 | 195.2 / 459.0 ms | 45.3 / 45.8 ms | 75.7 / 76.5 ms | 209.0 / 472.8 ms |
| internal note chat | 8 | 175.7 / 178.7 ms | 44.5 / 45.6 ms | 75.5 / 76.1 ms | 189.7 / 195.9 ms |

Stage detail (p50): turn write 10.5 ms (new chat) to 23.0 ms (500 messages);
preprocess 8.2–33.5 ms; auxiliary window 2.9 ms (no files) to 27.5 ms (note
retrieval, one query-generation call). Observed TTFT tracks the fixture
(≈45 ms reasoning, ≈76 ms content), which validates that the two marks are
independent.

Auxiliary calls in the P0 control run: `note_attachment_full` = 0 per request;
`note_attachment_retrieval` = 1 per request (one non-stream query-generation
call to the synthetic upstream, 8/8 requests). Other scenarios = 0. The P1 run
below changes the pure-note case to 0 and adds a mixed case that keeps 1.

Failures: `provider_sse_error` and `provider_response_failed` both produced
`outcome = failed`, endpoint status `True` and a persisted message with an
`error` field — business responses are unchanged. This is re-checked on every
run (`--runs 5` passes as well). `background_errors` was empty for every run,
including 500-message history and multi-model fan-out.

The p95 tails (e.g. 500-message total, note-retrieval endpoint wall) come from
individual SQLite write stalls in the disposable database; the p50 is stable
across runs. This is a single-machine diagnostic baseline, not a capacity
number.

### P1 run (`--runs 5`, same machine and fixture)

| scenario | n | total p50/p95 | reasoning TTFT p50/p95 | content TTFT p50/p95 | endpoint wall p50/p95 |
| --- | --- | --- | --- | --- | --- |
| new chat | 5 | 156.6 / 178.9 | 42.6 / 42.8 | 73.1 / 73.8 | 173.8 / 195.1 |
| short history | 5 | 164.4 / 167.5 | 42.5 / 42.6 | 72.9 / 73.3 | 181.6 / 182.1 |
| 50 messages | 5 | 166.7 / 168.9 | 42.9 / 43.4 | 73.7 / 74.2 | 181.5 / 182.6 |
| 500 messages | 5 | 182.3 / 183.0 | 44.0 / 44.1 | 75.1 / 75.2 | 195.8 / 200.2 |
| multi-model (2) | 10 | 186.1 / 195.6 | 42.8 / 45.3 | 72.9 / 75.5 | 205.7 / 206.4 |
| note attachment (full) | 5 | 173.1 / 320.3 | 42.5 / 189.9 | 72.9 / 220.7 | 184.3 / 335.0 |
| note attachment (pure) | 5 | 173.4 / 173.9 | 42.6 / 42.7 | 72.8 / 73.2 | 185.8 / 191.5 |
| mixed note + retrieval | 5 | 181.7 / 184.6 | 42.2 / 42.4 | 72.4 / 72.7 | 193.3 / 196.8 |
| internal note chat | 5 | 167.7 / 171.8 | 42.9 / 43.2 | 73.7 / 74.0 | 181.2 / 185.7 |

Auxiliary calls per request: full note 0, pure note 0, mixed 1 (5/5 requests
with one non-stream upstream call). Catalog loads: one per chat request across
all scenarios, including multi-model and the auxiliary query call.

The synthetic model's fixed 40 ms reasoning and 75 ms answer delay dominates
these numbers; P0 → P1 differences are within run-to-run noise, so the measured
P1 effect is the call-count reduction (one catalog query and zero query-model
calls for pure notes), not a TTFT improvement.

## P2 message storage: switch, backfill and measurements

Switch condition (per chat, no migration involved):

- rows exist and every `parentId` resolves inside them → `Chats.normalize_chat_messages`
  sets `chat.messages_normalized_at`. Only that marker authorises serving and
  writing from rows alone, and it is the sole precondition for later dropping
  the embedded history.
- a marked chat is a pure no-op for further normalization passes: the embedded
  history is not decoded and no row is written, so a deleted message cannot
  come back through a stale copy.
- an unmarked chat with rows is `partial`: reads merge both sources, rows win
  per id, and blob-only ids are still served.
- a chat with no rows is `legacy`: the embedded JSON is the only source.

Backfill is `scripts/backfill_chat_messages.py` — per chat, in its own
transaction, resumable and repeatable. It is not part of the Alembic chain and
never opens a whole-database transaction.

Measured with `measure-storage.py` (5 runs SQLite, 3 runs PostgreSQL, marked
chats, i.e. the stable state):

| scenario | phase | chat JSON updates | chat bind bytes | chat_message bytes |
| --- | --- | --- | --- | --- |
| 500-message history | insert_chat_turn | 0 (was 1) | 148 B (was 369 186 B) | 640 B |
| 500-message history | save_message | 0 (was 1) | 74 B (was 369 606 B) | 510 B |
| 50-message history | insert_chat_turn | 0 (was 1) | 148 B (was 39 782 B) | 639 B |
| 50-message history | save_message | 0 (was 1) | 74 B (was 40 202 B) | 510 B |
| multi-model (2) | save_message | 0 (was 1) | 74 B (was 8 722 B) | 510 B |
| note attachment (full) | save_message | 0 (was 1) | 148 B (was 15 883 B) | 898 B |

The 74–148 B left on a marked chat is the scalar `UPDATE chat SET
updated_at/current_message_id`, never the blob. Unmarked chats (the P0/P1
control and chats not yet backfilled) still rewrite the blob — that is the
intended dual-write fallback.

`turn_write` p50/p95 for marked chats (5 runs, SQLite): new chat 10.8/12.0,
50 messages 28.6/30.1, 500 messages 37.8/38.3, multi-model 29.0/29.4 ms.
Latency is dominated by the DB round trips and the synthetic model, so the win
is in bytes and statements, not in these numbers.

The `ext` column adds one nullable JSON column per message row. In this dataset
it is empty (no fork-only keys), so it costs a NULL per row; with fork fields it
holds only those keys, and the columns stay authoritative on read.

## Not covered locally

- Knowledge/RAG retrieval: needs an embedding model and a vector store, which
  are not available offline. The mixed case uses a nonexistent knowledge item
  so the query-model decision is provable without a vector store; it does not
  exercise real chunk retrieval.
- Web search / image generation auxiliary calls: need external providers.
- Responses API upstream shape: the synthetic upstream speaks Chat Completions;
  `response.failed` is injected as an event on that stream, which exercises the
  same parsed-event failure path but not a real Responses transport.
