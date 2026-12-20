"""Runtime wiring tests for /api/v1/workbench router."""

from __future__ import annotations

import unittest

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


if __name__ == '__main__':
    unittest.main()
