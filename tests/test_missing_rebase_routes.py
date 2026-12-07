"""Regression guards for the routes the 0.13.5 rebase left the frontend calling.

``GET /api/v1/evaluations/config`` and ``POST /api/v1/evaluations/config`` existed in the
fork's ``routers/evaluations.py`` and vanished when the rebase took upstream's copy of the
file, so the evaluations settings page could neither read nor save. ``GET
/api/v1/images/connections/models`` is the image sibling of the ``/connections/models``
route ``routers/videos.py`` kept; the admin image settings page calls it for the model
list behind its default-model choice. All three answered 404.

The module imports the application (which runs migrations on import), so
``scripts/run_unit_tests.py`` keeps it in the ``runtime`` layer.
"""

import inspect
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

# Importing the application runs migrations against DATA_DIR/DATABASE_URL, so
# point both at a throwaway directory instead of the developer's real data.
_RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-rebase-routes-')
# The CI container exports WEBUI_SECRET_KEY as an empty string, which
# setdefault would leave in place; env.py rejects that when auth is on.
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'missing-rebase-routes-test'
os.environ['DATA_DIR'] = _RUNTIME_DIR
os.environ['DATABASE_URL'] = f'sqlite:///{Path(_RUNTIME_DIR) / "webui.db"}'
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from open_webui.main import app  # noqa: E402
from open_webui.models.config import Config  # noqa: E402
from open_webui.routers import evaluations as evaluations_router  # noqa: E402
from open_webui.routers import images as images_router  # noqa: E402
from open_webui.utils.auth import get_admin_user  # noqa: E402

EXPECTED_ROUTES = (
    ('GET', '/api/v1/images/connections/models'),
    ('GET', '/api/v1/evaluations/config'),
    ('POST', '/api/v1/evaluations/config'),
)

ADMIN = SimpleNamespace(id='admin', role='admin', email='admin@example.com', name='Admin')


def find_route(method: str, path: str) -> APIRoute | None:
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path == path and method in route.methods:
            return route
    return None


class RouteRegistrationTests(unittest.TestCase):
    def test_every_route_the_frontend_calls_is_registered(self):
        for method, path in EXPECTED_ROUTES:
            with self.subTest(method=method, path=path):
                self.assertIsNotNone(find_route(method, path), f'{method} {path} is not routed')

    def test_the_restored_routes_are_admin_only(self):
        for method, path in EXPECTED_ROUTES:
            with self.subTest(method=method, path=path):
                route = find_route(method, path)
                self.assertIsNotNone(route)
                # Both these routes sit next to admin settings, so they take get_admin_user
                # exactly like the other admin routes in their files.
                user_param = inspect.signature(route.endpoint).parameters['user']
                self.assertIs(user_param.default.dependency, get_admin_user)


class EvaluationsConfigTests(unittest.TestCase):
    def setUp(self):
        app.dependency_overrides[get_admin_user] = lambda: ADMIN
        self.addCleanup(app.dependency_overrides.pop, get_admin_user, None)
        self.client = TestClient(app)

    def patch_config(self, stored: dict) -> list[dict]:
        """Serve ``stored`` for reads and record what a write upserts."""
        upserts: list[dict] = []

        async def fake_get_many(*keys, db=None):
            return {key: stored[key] for key in keys if key in stored}

        async def fake_upsert(updates, db=None):
            upserts.append(dict(updates))
            stored.update(updates)

        async def fake_publish_event(*args, **kwargs):
            return None

        for patcher in (
            patch.object(Config, 'get_many', fake_get_many),
            patch.object(Config, 'upsert', fake_upsert),
            patch.object(evaluations_router, 'publish_event', fake_publish_event),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return upserts

    def test_get_returns_the_stored_arena_settings(self):
        self.patch_config(
            {
                'evaluation.arena.enable': True,
                'evaluation.arena.models': [{'id': 'gpt-a'}, {'id': 'gpt-b'}],
            }
        )
        response = self.client.get('/api/v1/evaluations/config')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                'ENABLE_EVALUATION_ARENA_MODELS': True,
                'EVALUATION_ARENA_MODELS': [{'id': 'gpt-a'}, {'id': 'gpt-b'}],
            },
        )

    def test_post_writes_the_mapped_keys_and_returns_the_new_values(self):
        upserts = self.patch_config({'evaluation.arena.enable': False})
        response = self.client.post(
            '/api/v1/evaluations/config',
            json={'ENABLE_EVALUATION_ARENA_MODELS': True, 'EVALUATION_ARENA_MODELS': [{'id': 'gpt-c'}]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            upserts,
            [
                {
                    'evaluation.arena.enable': True,
                    'evaluation.arena.models': [{'id': 'gpt-c'}],
                }
            ],
        )
        self.assertEqual(
            response.json(),
            {
                'ENABLE_EVALUATION_ARENA_MODELS': True,
                'EVALUATION_ARENA_MODELS': [{'id': 'gpt-c'}],
            },
        )

    def test_post_leaves_out_fields_the_caller_did_not_send(self):
        upserts = self.patch_config({'evaluation.arena.enable': True})
        response = self.client.post('/api/v1/evaluations/config', json={'EVALUATION_ARENA_MODELS': []})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(upserts, [{'evaluation.arena.models': []}])


class ImageConnectionModelsTests(unittest.TestCase):
    def setUp(self):
        app.dependency_overrides[get_admin_user] = lambda: ADMIN
        self.addCleanup(app.dependency_overrides.pop, get_admin_user, None)
        self.client = TestClient(app)

    def test_it_lists_every_connection_model_without_the_connection(self):
        calls: list[bool] = []
        internal_model = {
            'id': 'conn-1:gpt-image-1',
            'name': 'gpt-image-1',
            'model': 'gpt-image-1',
            'connection_id': 'conn-1',
            'connection_name': 'LiteLLM',
            'image_generation': True,
            'image_edit': False,
            # The internal entry carries the connection itself, key included.
            'connection': {'id': 'conn-1', 'key': 'super-secret'},
        }

        async def fake_get_image_models(request, user, *, bypass_access=False):
            calls.append(bypass_access)
            return [internal_model]

        with patch.object(images_router, 'get_image_models', fake_get_image_models):
            response = self.client.get('/api/v1/images/connections/models')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, [True], 'the admin list must bypass per-user access grants')
        self.assertEqual(
            response.json(),
            [
                {
                    'id': 'conn-1:gpt-image-1',
                    'name': 'gpt-image-1',
                    'model': 'gpt-image-1',
                    'connection_id': 'conn-1',
                    'connection_name': 'LiteLLM',
                    'image_generation': True,
                    'image_edit': False,
                }
            ],
        )
        self.assertNotIn('super-secret', response.text)


if __name__ == '__main__':
    unittest.main()
