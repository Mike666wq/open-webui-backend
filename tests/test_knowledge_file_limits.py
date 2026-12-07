"""Regression guards for Knowledges.get_file_limits / get_file_count_by_id.

Both methods were dropped when the fork rebased onto official 0.13.5, while
routers/knowledge.py and routers/files.py kept calling them, which made every
knowledge-base upload fail with AttributeError. These tests need the
application dependencies (SQLAlchemy/FastAPI), so the module belongs to the
``runtime`` layer in scripts/run_unit_tests.py.
"""

import asyncio
import inspect
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

# Importing the application runs migrations against DATA_DIR/DATABASE_URL, so
# point both at a throwaway directory instead of the developer's real data.
_RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-knowledge-limits-')
# The CI container exports WEBUI_SECRET_KEY as an empty string, which
# setdefault would leave in place; env.py rejects that when auth is on.
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'knowledge-file-limits-test'
os.environ['DATA_DIR'] = _RUNTIME_DIR
os.environ['DATABASE_URL'] = f"sqlite:///{Path(_RUNTIME_DIR) / 'webui.db'}"
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

from open_webui.models import knowledge as knowledge_module  # noqa: E402
from open_webui.models.knowledge import Knowledges  # noqa: E402


class KnowledgeFileLimitsTests(unittest.TestCase):
    def limits(self, config, meta):
        async def fake_get(key, default=None, *, db=None):
            return config.get(key, default)

        with patch.object(knowledge_module.Config, 'get', fake_get):
            return asyncio.run(Knowledges.get_file_limits(meta))

    def test_empty_meta_uses_global_config(self):
        limits = self.limits({'knowledge.max_file_count': 20, 'knowledge.max_file_size': 50}, None)
        self.assertEqual(limits, {'max_file_count': 20, 'max_file_size': 50})

    def test_empty_dict_meta_uses_global_config(self):
        limits = self.limits({'knowledge.max_file_count': 20, 'knowledge.max_file_size': 50}, {})
        self.assertEqual(limits, {'max_file_count': 20, 'max_file_size': 50})

    def test_unset_globals_mean_unlimited(self):
        self.assertEqual(
            self.limits({}, None),
            {'max_file_count': None, 'max_file_size': None},
        )

    def test_meta_limits_apply_when_globals_are_unset(self):
        limits = self.limits({}, {'max_file_count': 3, 'max_file_size': 10})
        self.assertEqual(limits, {'max_file_count': 3, 'max_file_size': 10})

    def test_stricter_limit_wins_when_both_are_set(self):
        # Global caps always apply; a knowledge base can only tighten them.
        limits = self.limits(
            {'knowledge.max_file_count': 20, 'knowledge.max_file_size': 50},
            {'max_file_count': 5, 'max_file_size': 100},
        )
        self.assertEqual(limits, {'max_file_count': 5, 'max_file_size': 50})

    def test_local_limit_cannot_relax_a_global_cap(self):
        limits = self.limits(
            {'knowledge.max_file_count': 5, 'knowledge.max_file_size': 10},
            {'max_file_count': 500, 'max_file_size': 500},
        )
        self.assertEqual(limits, {'max_file_count': 5, 'max_file_size': 10})

    def test_string_values_from_json_are_coerced(self):
        limits = self.limits(
            {'knowledge.max_file_count': '7', 'knowledge.max_file_size': None},
            {'max_file_size': '25'},
        )
        self.assertEqual(limits, {'max_file_count': 7, 'max_file_size': 25})

    def test_result_shape_is_stable(self):
        limits = self.limits({}, None)
        self.assertEqual(set(limits), {'max_file_count', 'max_file_size'})
        for value in limits.values():
            self.assertTrue(value is None or isinstance(value, int))

    def test_call_sites_can_await_the_helpers(self):
        self.assertTrue(inspect.iscoroutinefunction(Knowledges.get_file_limits))
        self.assertTrue(inspect.iscoroutinefunction(Knowledges.get_file_count_by_id))
        self.assertEqual(list(inspect.signature(Knowledges.get_file_limits).parameters), ['meta'])
        # The only call site passes Knowledge.meta, a dict or None.
        from open_webui.routers import knowledge as knowledge_router

        self.assertTrue(callable(knowledge_router.check_knowledge_upload_limits))


if __name__ == '__main__':
    unittest.main()
