"""Runtime wiring tests for /api/v1/workbench router."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from open_webui.routers import workbench


class WorkbenchRouterWiringTest(unittest.TestCase):
    def test_expected_routes_exist(self):
        paths = {(route.path, tuple(sorted(route.methods or ()))) for route in workbench.router.routes}
        self.assertIn(('/overview', ('GET',)), paths)
        self.assertIn(('/notes/{note_id}', ('GET',)), paths)
        self.assertIn(('/settings', ('GET',)), paths)
        self.assertIn(('/settings/retrieval', ('PUT',)), paths)
        self.assertIn(('/settings/transcription', ('PUT',)), paths)
        self.assertIn(('/users/summary', ('GET',)), paths)


class OverviewLoadingTest(unittest.IsolatedAsyncioTestCase):
    async def test_slow_service_health_does_not_block_reading_list(self):
        user = SimpleNamespace(id='sample', name='Reader', role='admin')
        cancelled = asyncio.Event()

        async def slow_probe():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with (
            patch.object(workbench, '_load_notes_for_overview', return_value=([{'id': 'n1'}], 1)),
            patch.object(workbench, '_load_knowledge_for_overview', return_value=([], 0)),
            patch.object(workbench, '_load_recordings_for_overview', return_value=([], 0)),
            patch.object(workbench, '_load_recycle_count', return_value=0),
            patch.object(workbench.service_dispatch, 'get_dispatch_status', slow_probe),
        ):
            result = await asyncio.wait_for(workbench.get_workbench_overview(user, None), timeout=3)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(result['recent_notes'][0]['id'], 'n1')
        self.assertEqual(result['services_health'], [])


if __name__ == '__main__':
    unittest.main()
