"""Content-free stage timing for the real chat request path.

Diagnostic only. It never changes request behaviour, and it is disabled unless
``ENABLE_CHAT_LATENCY_TRACE`` is true, so the default chat path pays a single
boolean check. A local benchmark may force it on with :func:`set_enabled`.

What is recorded is deliberately bounded: a fixed set of stage names, a route
kind (``single``/``multi``), a purpose drawn from a fixed vocabulary, an
outcome and two counters. Message text, tool arguments, credentials, chat ids,
user ids and model ids are never recorded, so the label set cannot grow with
traffic.

Reasoning and answer text are recorded independently: a reasoning model can
emit thinking before any visible answer, and a non-streaming response can carry
no text at all (only tool calls), in which case no first-token mark is made.

Each finished trace is emitted as one JSON log record on the
``open_webui.chat_latency`` logger and appended to a small in-memory ring so a
benchmark running in the same process can read it without parsing logs.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
from collections import deque
from typing import Any

from open_webui.env import ENABLE_CHAT_LATENCY_TRACE

log = logging.getLogger('open_webui.chat_latency')

# Fixed stage vocabulary. Order is documentation only; marks are first-wins.
REQUEST_RECEIVED = 'request_received'
MODEL_CATALOG_READY = 'model_catalog_ready'
TURN_WRITE_START = 'turn_write_start'
TURN_WRITE_END = 'turn_write_end'
PREPROCESS_START = 'preprocess_start'
HISTORY_LOADED = 'history_loaded'
AUX_START = 'aux_start'
AUX_END = 'aux_end'
PREPROCESS_END = 'preprocess_end'
DISPATCH_START = 'dispatch_start'
UPSTREAM_RESPONDED = 'upstream_responded'
FIRST_REASONING = 'first_reasoning'  # first non-empty reasoning text received
FIRST_CONTENT = 'first_content'  # first non-empty visible answer text received
FIRST_EVENT = 'first_event'  # first emitted event carrying any text
FIRST_REASONING_EVENT = 'first_reasoning_event'
FIRST_CONTENT_EVENT = 'first_content_event'

ROUTES = frozenset({'single', 'multi'})
PURPOSES = frozenset(
    {
        'chat',
        'tool_cycle',
        'title_generation',
        'tags_generation',
        'follow_up_generation',
        'query_generation',
        'function_calling',
        'moa_response_generation',
        'other',
    }
)
OUTCOMES = frozenset({'success', 'failed', 'cancelled', 'paused', 'incomplete'})

CONTENT_EVENT_TYPES = frozenset({'chat:completion', 'response:completion'})

_RECENT_LIMIT = 512
_RECENT: deque[dict[str, Any]] = deque(maxlen=_RECENT_LIMIT)

# The trace bound to the task currently handling one model's chat request.
_CURRENT: contextvars.ContextVar[ChatLatencyTrace | None] = contextvars.ContextVar(
    'chat_latency_trace', default=None
)

_enabled = ENABLE_CHAT_LATENCY_TRACE


def enabled() -> bool:
    return _enabled


def set_enabled(value: bool | None) -> None:
    """Force tracing on/off for tests and benchmarks; ``None`` restores the env default."""
    global _enabled
    _enabled = ENABLE_CHAT_LATENCY_TRACE if value is None else bool(value)


def recent(limit: int | None = None) -> list[dict[str, Any]]:
    records = list(_RECENT)
    return records[-limit:] if limit else records


def clear() -> None:
    _RECENT.clear()


def bind(trace: ChatLatencyTrace | _NullTrace):
    """Bind the trace to the current task so model calls can count themselves."""
    return _CURRENT.set(trace)


def unbind(token) -> None:
    try:
        _CURRENT.reset(token)
    except (ValueError, RuntimeError):
        pass


def note_aux_invocation() -> None:
    """Count a model call made inside the auxiliary rewriting/retrieval window."""
    trace = _CURRENT.get()
    if trace is not None:
        trace.note_aux_call()


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parts_have_text(parts: Any) -> bool:
    return any(isinstance(part, dict) and _has_text(part.get('text')) for part in parts or [])


def _output_text_kind(output: Any) -> str | None:
    """Return ``reasoning``/``content`` for the first non-empty text item, else ``None``."""
    if not isinstance(output, list):
        return None
    for item in output:
        if not isinstance(item, dict):
            continue
        kind = item.get('type')
        if kind == 'message' and _parts_have_text(item.get('content')):
            return 'content'
        if kind == 'reasoning' and (
            _parts_have_text(item.get('summary')) or _parts_have_text(item.get('content'))
        ):
            return 'reasoning'
    return None


def _choices_text_kind(choices: Any) -> str | None:
    if not (isinstance(choices, list) and choices and isinstance(choices[0], dict)):
        return None
    delta = choices[0].get('delta')
    if not isinstance(delta, dict):
        return None
    if _has_text(delta.get('content')):
        return 'content'
    for key in ('reasoning_content', 'reasoning', 'thinking'):
        if _has_text(delta.get(key)):
            return 'reasoning'
    return None


def _event_text_kind(event: Any) -> str | None:
    """Cheap classification of the first text an emitted event carries."""
    if not isinstance(event, dict) or event.get('type') not in CONTENT_EVENT_TYPES:
        return None
    data = event.get('data')
    if not isinstance(data, dict):
        return None
    event_type = data.get('type') or ''
    if isinstance(event_type, str) and 'reasoning' in event_type:
        return 'reasoning' if _has_text(data.get('delta')) else None
    if _has_text(data.get('content')) or _has_text(data.get('text')) or _has_text(data.get('delta')):
        return 'content'
    return _choices_text_kind(data.get('choices')) or _output_text_kind(data.get('output'))


def _scan_sse(pending: str, chunk: Any) -> tuple[str, bool]:
    """Accumulate a stream chunk and report whether any whole data line is an error."""
    if not chunk:
        return pending, False
    pending += chunk.decode('utf-8', 'replace') if isinstance(chunk, bytes) else chunk
    if '\n' not in pending:
        return ('' if len(pending) > 2_000_000 else pending), False
    lines = pending.split('\n')
    return lines.pop(), any(_sse_line_is_error(line) for line in lines)


def _sse_line_is_error(line: str) -> bool:
    """True only for a parsed SSE data line carrying a terminal provider error."""
    line = line.strip()
    if not line.startswith('data:'):
        return False
    payload = line[5:].strip()
    if not payload or payload == '[DONE]':
        return False
    try:
        event = json.loads(payload)
    except (ValueError, TypeError):
        return False
    if not isinstance(event, dict):
        return False
    if event.get('error'):
        return True
    return event.get('type') in ('error', 'response.failed')


def mark_received_text(trace: ChatLatencyTrace | _NullTrace, *, reasoning: Any = None, content: Any = None) -> None:
    """Mark first reasoning / first visible answer; callers pass normalised text."""
    if reasoning:
        trace.mark(FIRST_REASONING)
    if content:
        trace.mark(FIRST_CONTENT)


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value if value.strip() else ''
    if isinstance(value, list):
        parts = [part.get('text') for part in value if isinstance(part, dict)]
        return ''.join(part for part in parts if isinstance(part, str))
    return ''


def mark_response_body(trace: ChatLatencyTrace | _NullTrace, body: Any) -> None:
    """Non-streaming path: mark first marks only when the body actually carries text.

    A non-streaming response may hold only tool calls, or an empty answer; it must
    not be labelled as having produced a first token.
    """
    if not isinstance(body, dict):
        return
    choices = body.get('choices')
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get('message') or {}
        if isinstance(message, dict):
            reasoning = message.get('reasoning_content') or message.get('reasoning') or message.get('thinking')
            mark_received_text(trace, reasoning=_as_text(reasoning), content=_as_text(message.get('content')))
    kind = _output_text_kind(body.get('output'))
    if kind == 'reasoning':
        trace.mark(FIRST_REASONING)
    elif kind == 'content':
        trace.mark(FIRST_CONTENT)


class ChatLatencyTrace:
    """One model task's marks. All methods are safe to call at any time."""

    __slots__ = ('_active', '_route', '_purpose', '_marks', '_started', '_finished', '_outcome', '_aux_calls')

    def __init__(self, route: str = 'single', purpose: str = 'chat', marks: dict | None = None):
        self._active = True
        self._route = route if route in ROUTES else 'single'
        self._purpose = purpose if purpose in PURPOSES else 'other'
        self._marks: dict[str, float] = dict(marks or {})
        self._started = self._marks.get(REQUEST_RECEIVED) or time.perf_counter()
        self._finished = False
        self._outcome = 'incomplete'
        self._aux_calls = 0

    def mark(self, stage: str) -> None:
        # First-wins: "first token" must not be overwritten by later tokens.
        if self._finished or stage in self._marks:
            return
        self._marks[stage] = time.perf_counter()

    def set_outcome(self, outcome: str) -> None:
        if self._finished or outcome not in OUTCOMES:
            return
        # Failure and cancellation are terminal: a later "success" from transport
        # completion must not overwrite an error the stream already reported.
        if self._outcome in ('failed', 'cancelled') and outcome in ('success', 'paused', 'incomplete'):
            return
        self._outcome = outcome

    def note_aux_call(self) -> None:
        if self._finished:
            return
        # Only calls inside the auxiliary window are auxiliary work; the main
        # dispatch and tool follow-ups happen after AUX_END.
        if AUX_START in self._marks and AUX_END not in self._marks:
            self._aux_calls += 1

    def child(self, route: str = 'single', purpose: str = 'chat') -> ChatLatencyTrace:
        return ChatLatencyTrace(route=route, purpose=purpose, marks=self._marks)

    def wrap_emitter(self, emitter):
        """Mark the first reasoning / answer / any-text event sent to the browser."""
        if emitter is None:
            return emitter
        trace = self

        async def observed(event):
            if isinstance(event, dict):
                data = event.get('data')
                # An error event makes the turn failed even if [DONE] follows.
                if isinstance(data, dict) and data.get('error'):
                    trace.set_outcome('failed')
                elif isinstance(event.get('type'), str) and event['type'].endswith(':message:error'):
                    trace.set_outcome('failed')
                if (
                    FIRST_EVENT not in trace._marks
                    or FIRST_REASONING_EVENT not in trace._marks
                    or FIRST_CONTENT_EVENT not in trace._marks
                ):
                    kind = _event_text_kind(event)
                    if kind is not None:
                        trace.mark(FIRST_EVENT)
                        trace.mark(FIRST_REASONING_EVENT if kind == 'reasoning' else FIRST_CONTENT_EVENT)
            return await emitter(event)

        return observed

    def wrap_stream(self, iterator):
        """Finish once a returned StreamingResponse body is exhausted, fails or is closed."""
        trace = self

        async def observed():
            pending = ''
            try:
                async for chunk in iterator:
                    # Raw SSE fallback (no event emitter): parse whole data lines
                    # only, so user text containing "error" is never misread.
                    pending, failed = _scan_sse(pending, chunk)
                    if failed:
                        trace.set_outcome('failed')
                    yield chunk
            except (asyncio.CancelledError, GeneratorExit):
                trace.set_outcome('cancelled')
                raise
            except BaseException:
                trace.set_outcome('failed')
                raise
            else:
                if _sse_line_is_error(pending):
                    trace.set_outcome('failed')
                trace.set_outcome('success')
            finally:
                trace.finish()

        return observed()

    def finish(self) -> dict[str, Any] | None:
        if self._finished:
            return None
        self._finished = True
        try:
            return self._emit(time.perf_counter())
        except Exception:  # diagnostics must never break a chat
            log.debug('Could not finish chat latency trace', exc_info=True)
            return None

    def _emit(self, end: float) -> dict[str, Any]:
        marks = self._marks
        start = marks.get(REQUEST_RECEIVED, self._started)

        def since(stage: str) -> float | None:
            stamp = marks.get(stage)
            return None if stamp is None else round((stamp - start) * 1000.0, 1)

        def gap(first: str, second: str) -> float | None:
            first_stamp, second_stamp = marks.get(first), marks.get(second)
            if first_stamp is None or second_stamp is None:
                return None
            return round((second_stamp - first_stamp) * 1000.0, 1)

        record: dict[str, Any] = {
            'route': self._route,
            'purpose': self._purpose,
            'outcome': self._outcome,
            'aux_calls': self._aux_calls,
            'total_ms': round((end - start) * 1000.0, 1),
        }
        for stage in (
            MODEL_CATALOG_READY,
            TURN_WRITE_END,
            PREPROCESS_START,
            HISTORY_LOADED,
            AUX_START,
            AUX_END,
            PREPROCESS_END,
            DISPATCH_START,
            UPSTREAM_RESPONDED,
            FIRST_REASONING,
            FIRST_CONTENT,
            FIRST_EVENT,
            FIRST_REASONING_EVENT,
            FIRST_CONTENT_EVENT,
        ):
            value = since(stage)
            if value is not None:
                record[f'{stage}_ms'] = value

        # Time to first text: the earliest of reasoning and visible answer.
        ttft = [
            value
            for value in (gap(DISPATCH_START, FIRST_REASONING), gap(DISPATCH_START, FIRST_CONTENT))
            if value is not None
        ]
        for name, value in (
            ('turn_write', gap(TURN_WRITE_START, TURN_WRITE_END)),
            ('preprocess', gap(PREPROCESS_START, PREPROCESS_END)),
            ('preprocess_before_history', gap(PREPROCESS_START, HISTORY_LOADED)),
            ('aux', gap(AUX_START, AUX_END)),
            ('dispatch_to_upstream', gap(DISPATCH_START, UPSTREAM_RESPONDED)),
            ('reasoning_ttft', gap(DISPATCH_START, FIRST_REASONING)),
            ('content_ttft', gap(DISPATCH_START, FIRST_CONTENT)),
            ('ttft', min(ttft) if ttft else None),
            ('dispatch_to_first_event', gap(DISPATCH_START, FIRST_EVENT)),
            ('dispatch_to_first_reasoning_event', gap(DISPATCH_START, FIRST_REASONING_EVENT)),
            ('dispatch_to_first_content_event', gap(DISPATCH_START, FIRST_CONTENT_EVENT)),
            ('first_text_to_first_event', gap(FIRST_CONTENT, FIRST_CONTENT_EVENT)),
        ):
            if value is not None:
                record[f'{name}_ms'] = value

        log.info('chat_latency %s', json.dumps(record, sort_keys=True, separators=(',', ':')))
        if _enabled:
            _RECENT.append(record)
        return record


class _NullTrace:
    """Disabled-path stand-in; every call is a no-op with no allocation."""

    __slots__ = ()

    def mark(self, stage: str) -> None:
        pass

    def set_outcome(self, outcome: str) -> None:
        pass

    def note_aux_call(self) -> None:
        pass

    def child(self, route: str = 'single', purpose: str = 'chat') -> _NullTrace:
        return self

    def wrap_emitter(self, emitter):
        return emitter

    def wrap_stream(self, iterator):
        return iterator

    def finish(self) -> None:
        return None


NULL_TRACE = _NullTrace()


def begin(route: str = 'single', purpose: str = 'chat') -> ChatLatencyTrace | _NullTrace:
    """Start a trace for an incoming chat request, or return a no-op when disabled."""
    if not _enabled:
        return NULL_TRACE
    trace = ChatLatencyTrace(route=route, purpose=purpose)
    trace.mark(REQUEST_RECEIVED)
    return trace
