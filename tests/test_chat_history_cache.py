"""Request-scoped history cache: isolation, invalidation, copy semantics.

Loads the module from source so this test needs no app import, no database and
no ``sys.path`` entry that could leak into other test modules.
"""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_cache_module():
    package = types.ModuleType('open_webui_test_pkg')
    package.__path__ = [str(ROOT / 'backend/open_webui/utils')]
    sys.modules['open_webui_test_pkg'] = package
    spec = importlib.util.spec_from_file_location(
        'open_webui_test_pkg.chat_history_cache', ROOT / 'backend/open_webui/utils/chat_history_cache.py'
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


chat_history_cache = _load_cache_module()


class _Chat:
    def __init__(self, updated_at=1, current_message_id='m1', messages_normalized_at=1):
        self.updated_at = updated_at
        self.current_message_id = current_message_id
        self.messages_normalized_at = messages_normalized_at


def _messages():
    return {
        'm1': {'id': 'm1', 'parentId': None, 'role': 'user', 'content': 'q', 'info': {'usage': {'prompt_tokens': 1}}},
        'm2': {'id': 'm2', 'parentId': 'm1', 'role': 'assistant', 'content': 'a'},
    }


class ChatHistoryCacheTests(unittest.TestCase):
    def test_no_store_means_no_caching(self):
        """Outside a request the cache must be completely inert."""
        chat = _Chat()
        chat_history_cache.put('c1', chat_history_cache.version_of(chat), _messages())
        self.assertIsNone(chat_history_cache.get('c1', chat_history_cache.version_of(chat)))

    def test_hit_is_a_copy_not_the_cached_object(self):
        chat = _Chat()
        version = chat_history_cache.version_of(chat)
        token = chat_history_cache.begin()
        try:
            chat_history_cache.put('c1', version, _messages())
            first = chat_history_cache.get('c1', version)
            self.assertIsNotNone(first)
            first['m1']['content'] = 'MUTATED'
            first['m1']['info']['usage']['prompt_tokens'] = 999
            first['m3'] = {'id': 'm3'}

            second = chat_history_cache.get('c1', version)
            self.assertEqual(second['m1']['content'], 'q')
            self.assertEqual(second['m1']['info']['usage']['prompt_tokens'], 1)
            self.assertNotIn('m3', second)
            # The stored entry was not aliased by the caller either.
            self.assertIsNot(first, second)
        finally:
            chat_history_cache.end(token)

    def test_version_change_is_a_miss(self):
        token = chat_history_cache.begin()
        try:
            chat_history_cache.put('c1', chat_history_cache.version_of(_Chat()), _messages())
            changed = _Chat(updated_at=2)
            self.assertIsNone(chat_history_cache.get('c1', chat_history_cache.version_of(changed)))
        finally:
            chat_history_cache.end(token)

    def test_invalidate_drops_one_chat_only(self):
        version = chat_history_cache.version_of(_Chat())
        token = chat_history_cache.begin()
        try:
            chat_history_cache.put('c1', version, _messages())
            chat_history_cache.put('c2', version, _messages())
            chat_history_cache.invalidate('c1')
            self.assertIsNone(chat_history_cache.get('c1', version))
            self.assertIsNotNone(chat_history_cache.get('c2', version))
        finally:
            chat_history_cache.end(token)

    def test_store_does_not_survive_end(self):
        version = chat_history_cache.version_of(_Chat())
        token = chat_history_cache.begin()
        chat_history_cache.put('c1', version, _messages())
        self.assertIsNotNone(chat_history_cache.get('c1', version))
        chat_history_cache.end(token)
        self.assertIsNone(chat_history_cache.get('c1', version))

    def test_end_is_safe_on_any_exit_path(self):
        token = chat_history_cache.begin()
        chat_history_cache.end(token)
        # A second end (e.g. an outer finally after an inner one) must not raise.
        chat_history_cache.end(token)
        # And a token from another context must not corrupt this one.
        chat_history_cache.end(object())

    def test_nested_begin_restores_the_outer_store(self):
        version = chat_history_cache.version_of(_Chat())
        outer = chat_history_cache.begin()
        try:
            chat_history_cache.put('c1', version, _messages())
            inner = chat_history_cache.begin()
            try:
                self.assertIsNone(chat_history_cache.get('c1', version))
                chat_history_cache.put('c2', version, _messages())
            finally:
                chat_history_cache.end(inner)
            # Outer store is intact, inner one is gone.
            self.assertIsNotNone(chat_history_cache.get('c1', version))
            self.assertIsNone(chat_history_cache.get('c2', version))
        finally:
            chat_history_cache.end(outer)


if __name__ == '__main__':
    unittest.main()
