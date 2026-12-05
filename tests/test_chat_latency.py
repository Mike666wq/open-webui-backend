"""Stdlib tests for the content-free chat latency trace.

No app import and no database: ``open_webui.env`` is stubbed so the module under
test loads from source, exactly like the other source-level tests.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / 'backend/open_webui/utils/chat_latency.py'

# A stub stands in for ``open_webui.env`` while this module loads from source.
# It is removed again right after the import so it can never shadow the real
# module for other tests (e.g. ones that open a database).
_stub = types.ModuleType('open_webui.env')
_stub.ENABLE_CHAT_LATENCY_TRACE = False
sys.modules['open_webui.env'] = _stub

SPEC = importlib.util.spec_from_file_location('chat_latency_under_test', HELPER)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
try:
    SPEC.loader.exec_module(MOD)
finally:
    sys.modules.pop('open_webui.env', None)


class DisabledPathTest(unittest.TestCase):
    def tearDown(self):
        MOD.set_enabled(None)

    def test_disabled_begin_is_noop(self):
        MOD.set_enabled(False)
        MOD.clear()
        trace = MOD.begin()
        self.assertIs(trace, MOD.NULL_TRACE)
        trace.mark(MOD.FIRST_CONTENT)
        self.assertIsNone(trace.finish())
        self.assertEqual(MOD.recent(), [])

    def test_null_trace_wrappers_are_passthrough(self):
        emitter = object()
        iterator = object()
        self.assertIs(MOD.NULL_TRACE.wrap_emitter(emitter), emitter)
        self.assertIs(MOD.NULL_TRACE.wrap_stream(iterator), iterator)


class EnabledPathTest(unittest.TestCase):
    def setUp(self):
        MOD.set_enabled(True)
        MOD.clear()

    def tearDown(self):
        MOD.set_enabled(None)
        MOD.clear()

    def test_first_mark_wins(self):
        trace = MOD.begin()
        first = trace._marks[MOD.REQUEST_RECEIVED]
        trace.mark(MOD.FIRST_CONTENT)
        token_at = trace._marks[MOD.FIRST_CONTENT]
        trace.mark(MOD.FIRST_CONTENT)
        self.assertEqual(trace._marks[MOD.FIRST_CONTENT], token_at)
        self.assertGreaterEqual(token_at, first)

    def test_child_inherits_request_stage_but_keeps_own_route(self):
        trace = MOD.begin()
        trace.mark(MOD.MODEL_CATALOG_READY)
        child = trace.child(route='multi')
        self.assertEqual(child._route, 'multi')
        self.assertIn(MOD.REQUEST_RECEIVED, child._marks)
        self.assertIn(MOD.MODEL_CATALOG_READY, child._marks)
        child.mark(MOD.FIRST_CONTENT)
        self.assertNotIn(MOD.FIRST_CONTENT, trace._marks)

    def test_unknown_labels_are_folded(self):
        child = MOD.begin().child(route='forty-two-models')
        self.assertEqual(child._route, 'single')
        self.assertEqual(MOD.ChatLatencyTrace(purpose='leaky-model-id')._purpose, 'other')

    def test_record_has_only_bounded_keys(self):
        trace = MOD.begin()
        trace.mark(MOD.MODEL_CATALOG_READY)
        trace.mark(MOD.TURN_WRITE_START)
        trace.mark(MOD.TURN_WRITE_END)
        trace.mark(MOD.FIRST_REASONING)
        trace.mark(MOD.FIRST_CONTENT)
        trace.set_outcome('success')
        record = trace.finish()
        self.assertEqual(record['route'], 'single')
        self.assertEqual(record['purpose'], 'chat')
        self.assertEqual(record['outcome'], 'success')
        self.assertEqual(record['aux_calls'], 0)
        stages = {
            MOD.MODEL_CATALOG_READY,
            MOD.TURN_WRITE_END,
            MOD.DISPATCH_START,
            MOD.PREPROCESS_START,
            MOD.HISTORY_LOADED,
            MOD.AUX_END,
            MOD.AUX_START,
            MOD.PREPROCESS_END,
            MOD.UPSTREAM_RESPONDED,
            MOD.FIRST_REASONING,
            MOD.FIRST_CONTENT,
            MOD.FIRST_EVENT,
            MOD.FIRST_REASONING_EVENT,
            MOD.FIRST_CONTENT_EVENT,
        }
        derived = {
            'route',
            'purpose',
            'outcome',
            'aux_calls',
            'total',
            'turn_write',
            'preprocess',
            'preprocess_before_history',
            'aux',
            'dispatch_to_upstream',
            'reasoning_ttft',
            'content_ttft',
            'ttft',
            'dispatch_to_first_event',
            'dispatch_to_first_reasoning_event',
            'dispatch_to_first_content_event',
            'first_text_to_first_event',
        }
        for key in record:
            base = key.removesuffix('_ms')
            self.assertTrue(base in stages or base in derived, key)
        self.assertEqual(MOD.recent(1), [record])

    def test_finish_is_idempotent(self):
        trace = MOD.begin()
        self.assertIsNotNone(trace.finish())
        self.assertIsNone(trace.finish())
        self.assertEqual(len(MOD.recent()), 1)

    def test_failure_is_terminal(self):
        trace = MOD.begin()
        trace.set_outcome('failed')
        trace.set_outcome('success')
        self.assertEqual(trace.finish()['outcome'], 'failed')

    def test_cancellation_is_terminal_and_bounded(self):
        trace = MOD.begin()
        trace.set_outcome('cancelled')
        trace.set_outcome('success')
        self.assertEqual(trace.finish()['outcome'], 'cancelled')

    def test_outcome_is_bounded(self):
        trace = MOD.begin()
        trace.set_outcome('<script>')
        self.assertEqual(trace._outcome, 'incomplete')
        trace.set_outcome('cancelled')
        self.assertEqual(trace.finish()['outcome'], 'cancelled')

    def test_aux_calls_only_count_inside_the_window(self):
        MOD.set_enabled(True)
        trace = MOD.begin()
        token = MOD.bind(trace)
        try:
            MOD.note_aux_invocation()  # before the window: main-dispatch-like
            trace.mark(MOD.AUX_START)
            MOD.note_aux_invocation()
            MOD.note_aux_invocation()
            trace.mark(MOD.AUX_END)
            MOD.note_aux_invocation()  # tool follow-up: after the window
        finally:
            MOD.unbind(token)
        record = trace.finish()
        self.assertEqual(record['aux_calls'], 2)


class BodyMarkTest(unittest.TestCase):
    def setUp(self):
        MOD.set_enabled(True)
        MOD.clear()

    def tearDown(self):
        MOD.set_enabled(None)
        MOD.clear()

    def test_non_streaming_empty_body_marks_no_first_token(self):
        trace = MOD.begin()
        MOD.mark_response_body(trace, {'choices': [{'message': {'role': 'assistant', 'content': ''}}]})
        MOD.mark_response_body(trace, {'choices': [{'message': {'role': 'assistant', 'tool_calls': [{'id': 'x'}]}}]})
        MOD.mark_response_body(trace, {'choices': []})
        MOD.mark_response_body(trace, None)
        self.assertNotIn(MOD.FIRST_CONTENT, trace._marks)
        self.assertNotIn(MOD.FIRST_REASONING, trace._marks)

    def test_non_streaming_reasoning_only_is_not_content(self):
        trace = MOD.begin()
        MOD.mark_response_body(trace, {'choices': [{'message': {'reasoning_content': 'thinking'}}]})
        self.assertIn(MOD.FIRST_REASONING, trace._marks)
        self.assertNotIn(MOD.FIRST_CONTENT, trace._marks)

    def test_non_streaming_content_and_responses_shape(self):
        trace = MOD.begin()
        MOD.mark_response_body(trace, {'choices': [{'message': {'content': [{'type': 'text', 'text': 'answer'}]}}]})
        self.assertIn(MOD.FIRST_CONTENT, trace._marks)
        other = MOD.begin()
        MOD.mark_response_body(
            other, {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'answer'}]}]}
        )
        self.assertIn(MOD.FIRST_CONTENT, other._marks)


class EmitterWrapperTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        MOD.set_enabled(True)
        MOD.clear()

    def tearDown(self):
        MOD.set_enabled(None)
        MOD.clear()

    async def test_first_event_ignores_status_and_empty_output(self):
        seen = []

        async def emit(event):
            seen.append(event)

        trace = MOD.begin()
        emitter = trace.wrap_emitter(emit)
        await emitter({'type': 'status', 'data': {'description': 'working'}})
        await emitter({'type': 'chat:completion', 'data': {'output': []}})
        await emitter({'type': 'chat:completion', 'data': {'content': '   '}})
        self.assertNotIn(MOD.FIRST_EVENT, trace._marks)
        await emitter({'type': 'chat:completion', 'data': {'content': 'hello'}})
        self.assertIn(MOD.FIRST_EVENT, trace._marks)
        self.assertIn(MOD.FIRST_CONTENT_EVENT, trace._marks)
        self.assertNotIn(MOD.FIRST_REASONING_EVENT, trace._marks)
        first = trace._marks[MOD.FIRST_EVENT]
        await emitter({'type': 'chat:completion', 'data': {'content': 'more'}})
        self.assertEqual(trace._marks[MOD.FIRST_EVENT], first)
        self.assertEqual(len(seen), 5)

    async def test_raw_completions_chunk_marks_content_event(self):
        async def emit(event):
            return None

        trace = MOD.begin()
        emitter = trace.wrap_emitter(emit)
        await emitter(
            {
                'type': 'response:completion',
                'data': {
                    'id': 'chunk',
                    'object': 'chat.completion.chunk',
                    'choices': [{'index': 0, 'delta': {'content': 'tok0'}, 'finish_reason': None}],
                },
            }
        )
        self.assertIn(MOD.FIRST_EVENT, trace._marks)
        self.assertIn(MOD.FIRST_CONTENT_EVENT, trace._marks)

    async def test_reasoning_event_precedes_content_event(self):
        async def emit(event):
            return None

        trace = MOD.begin()
        emitter = trace.wrap_emitter(emit)
        await emitter(
            {
                'type': 'chat:completion',
                'data': {'output': [{'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': 'think'}]}]},
            }
        )
        self.assertIn(MOD.FIRST_EVENT, trace._marks)
        self.assertIn(MOD.FIRST_REASONING_EVENT, trace._marks)
        self.assertNotIn(MOD.FIRST_CONTENT_EVENT, trace._marks)
        await emitter(
            {
                'type': 'chat:completion',
                'data': {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'answer'}]}]},
            }
        )
        self.assertIn(MOD.FIRST_CONTENT_EVENT, trace._marks)

    async def test_error_event_fails_the_turn(self):
        async def emit(event):
            return None

        trace = MOD.begin()
        emitter = trace.wrap_emitter(emit)
        await emitter({'type': 'chat:completion', 'data': {'error': 'upstream exploded'}})
        trace.set_outcome('success')  # transport completed afterwards
        self.assertEqual(trace.finish()['outcome'], 'failed')

    async def test_sse_error_frame_fails_the_stream(self):
        async def frames():
            yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            yield b'data: {"error":{"message":"boom"}}\n\n'

        trace = MOD.begin()
        [chunk async for chunk in trace.wrap_stream(frames())]
        # The wrapper already finished the trace; read the emitted record.
        self.assertEqual(MOD.recent(1)[0]['outcome'], 'failed')

    async def test_sse_user_text_containing_error_is_not_a_failure(self):
        async def frames():
            yield b'data: {"choices":[{"delta":{"content":"check the error log"}}]}\n\n'
            yield b'data: [DONE]\n\n'

        trace = MOD.begin()
        [chunk async for chunk in trace.wrap_stream(frames())]
        self.assertEqual(MOD.recent(1)[0]['outcome'], 'success')

    async def test_sse_typed_error_and_response_failed_are_failures(self):
        for frame in (
            b'data: {"type":"error","message":"boom"}\n\n',
            b'data: {"type":"response.failed","response":{"error":{"message":"boom"}}}\n\n',
        ):

            async def frames(frame=frame):
                yield frame

            MOD.clear()
            trace = MOD.begin()
            [chunk async for chunk in trace.wrap_stream(frames())]
            self.assertEqual(MOD.recent(1)[0]['outcome'], 'failed', frame)

    async def test_stream_wrapper_success_and_failure(self):
        async def chunks():
            yield b'a'
            yield b'b'

        trace = MOD.begin()
        got = [chunk async for chunk in trace.wrap_stream(chunks())]
        self.assertEqual(got, [b'a', b'b'])
        self.assertTrue(trace._finished)
        self.assertEqual(trace._outcome, 'success')

        async def broken():
            yield b'a'
            raise RuntimeError('upstream failed')

        failed = MOD.begin()
        with self.assertRaises(RuntimeError):
            [chunk async for chunk in failed.wrap_stream(broken())]
        self.assertEqual(failed._outcome, 'failed')

        async def cancelled():
            yield b'a'
            raise asyncio.CancelledError()

        cancelled_trace = MOD.begin()
        with self.assertRaises(asyncio.CancelledError):
            [chunk async for chunk in cancelled_trace.wrap_stream(cancelled())]
        self.assertEqual(cancelled_trace._outcome, 'cancelled')


if __name__ == '__main__':
    unittest.main()
