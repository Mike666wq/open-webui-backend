"""Regression guards for deleting a knowledge-base directory.

Two rebase casualties made folders in a knowledge base impossible to delete:

* the *shared* knowledge base case. ``knowledge_cleanup`` refuses a delete
  whose preview carries ``shared_confirmation_required`` unless the caller
  passes ``confirm_shared``. ``DELETE /knowledge/{id}/dirs/{dir_id}/delete``
  had no such option and the client had no checkbox to set it, so every folder
  in a shared knowledge base answered 409 "Protected knowledge content" — the
  click looked like a no-op. Nothing is destroyed by removing an empty folder
  (or one whose contents move to the parent), so the confirmation is only
  required when documents are actually deleted.

* ``install_resource_visibility()`` was dropped from ``main.py``'s lifespan by
  the same rebase, so the Session-level recycled filter never ran. Even a
  successful delete left the ``knowledge_directory`` row visible: the folder
  came straight back on the next ``GET .../files``.

Both tests need the application (SQLAlchemy/FastAPI), so this module belongs to
the ``runtime`` layer in ``scripts/run_unit_tests.py``.
"""

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

# Importing the application runs migrations against DATA_DIR/DATABASE_URL, so
# point both at a throwaway directory instead of the developer's real data.
_RUNTIME_DIR = tempfile.mkdtemp(prefix='owui-knowledge-dir-delete-')
# The CI container exports WEBUI_SECRET_KEY as an empty string, which
# setdefault would leave in place; env.py rejects that when auth is on.
if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'knowledge-directory-delete-test'
os.environ['DATA_DIR'] = _RUNTIME_DIR
os.environ['DATABASE_URL'] = f"sqlite:///{Path(_RUNTIME_DIR) / 'webui.db'}"
if str(ROOT / 'backend') not in sys.path:
    sys.path.insert(0, str(ROOT / 'backend'))

from fastapi.testclient import TestClient  # noqa: E402
from open_webui.internal.db import get_async_db  # noqa: E402
from open_webui.main import app  # noqa: E402
from open_webui.models.access_grants import AccessGrant  # noqa: E402
from open_webui.models.files import File  # noqa: E402
from open_webui.models.knowledge import Knowledge, KnowledgeDirectory, KnowledgeFile  # noqa: E402
from open_webui.models.users import User  # noqa: E402
from open_webui.routers import knowledge as knowledge_router  # noqa: E402
from open_webui.utils.auth import get_verified_user  # noqa: E402
from open_webui.utils.resource_visibility import install_resource_visibility  # noqa: E402

OWNER = SimpleNamespace(id='owner', role='admin', email='owner@example.com', name='Owner')
KB = 'kb-directory-delete'
EMPTY_DIR = 'dir-empty'
FULL_DIR = 'dir-with-document'
MOVE_DIR = 'dir-with-movable-document'
TREE_DIR = 'dir-empty-tree'
TREE_CHILD_DIR = 'dir-empty-tree-child'
LINKED_FILE = 'file-in-directory'


def _epoch() -> int:
    return int(time.time())


async def _seed():
    async with get_async_db() as db:
        db.add(User(id=OWNER.id, email=OWNER.email, role='admin', name=OWNER.name,
                    last_active_at=_epoch(), created_at=_epoch(), updated_at=_epoch()))
        db.add(Knowledge(id=KB, user_id=OWNER.id, name='Operating systems', description='',
                         meta={}, created_at=_epoch(), updated_at=_epoch()))
        # A read grant is what makes the knowledge base "shared" and turns on
        # shared_confirmation_required for its contents.
        db.add(AccessGrant(id='grant-1', resource_type='knowledge', resource_id=KB,
                           principal_type='user', principal_id='reader', permission='read',
                           created_at=_epoch()))
        now = _epoch()
        for directory in (
            KnowledgeDirectory(id=EMPTY_DIR, knowledge_id=KB, parent_id=None, name='empty',
                               user_id=OWNER.id, created_at=now, updated_at=now),
            # An "empty" folder that only holds an empty subfolder destroys no
            # document either.
            KnowledgeDirectory(id=TREE_DIR, knowledge_id=KB, parent_id=None, name='empty-tree',
                               user_id=OWNER.id, created_at=now, updated_at=now),
            KnowledgeDirectory(id=TREE_CHILD_DIR, knowledge_id=KB, parent_id=TREE_DIR,
                               name='child', user_id=OWNER.id, created_at=now, updated_at=now),
            KnowledgeDirectory(id=FULL_DIR, knowledge_id=KB, parent_id=None, name='with-document',
                               user_id=OWNER.id, created_at=now, updated_at=now),
            KnowledgeDirectory(id=MOVE_DIR, knowledge_id=KB, parent_id=None, name='with-movable-document',
                               user_id=OWNER.id, created_at=now, updated_at=now),
        ):
            db.add(directory)
        db.add(File(id=LINKED_FILE, user_id=OWNER.id, hash='h', filename='notes.md',
                    path=None, data={}, meta={}, created_at=now, updated_at=now))
        db.add(KnowledgeFile(id='link-1', knowledge_id=KB, file_id=LINKED_FILE,
                             directory_id=FULL_DIR, user_id=OWNER.id,
                             created_at=now, updated_at=now))
        db.add(File(id='file-movable', user_id=OWNER.id, hash='h2', filename='movable.md',
                    path=None, data={}, meta={}, created_at=now, updated_at=now))
        db.add(KnowledgeFile(id='link-2', knowledge_id=KB, file_id='file-movable',
                             directory_id=MOVE_DIR, user_id=OWNER.id,
                             created_at=now, updated_at=now))
        await db.commit()


class KnowledgeDirectoryDeleteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Production installs the recycled filter from the lifespan; a bare
        # TestClient does not run it.
        install_resource_visibility()
        asyncio.run(_seed())

    def setUp(self):
        app.dependency_overrides[get_verified_user] = lambda: OWNER
        self.addCleanup(app.dependency_overrides.pop, get_verified_user, None)
        patcher = patch.object(knowledge_router, 'publish_event', lambda *a, **k: asyncio.sleep(0))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def delete(self, directory_id: str, **params):
        query = '&'.join(f'{key}={value}' for key, value in params.items())
        return self.client.delete(
            f'/api/v1/knowledge/{KB}/dirs/{directory_id}/delete' + (f'?{query}' if query else '')
        )

    def listed_directories(self) -> set[str]:
        response = self.client.get(f'/api/v1/knowledge/{KB}/files')
        self.assertEqual(response.status_code, 200, response.text)
        return {item['id'] for item in response.json()['directories']}

    def _listed_child_directories(self) -> set[str]:
        response = self.client.get(f'/api/v1/knowledge/{KB}/files?directory_id={TREE_DIR}')
        self.assertEqual(response.status_code, 200, response.text)
        return {item['id'] for item in response.json()['directories']}

    def test_an_empty_directory_in_a_shared_knowledge_base_is_deleted(self):
        self.assertIn(EMPTY_DIR, self.listed_directories())
        response = self.delete(EMPTY_DIR, move_files='false')
        self.assertEqual(response.status_code, 200, response.text)
        # The folder must be gone on the next load, not just locally.
        self.assertNotIn(EMPTY_DIR, self.listed_directories())

    def test_a_directory_that_destroys_documents_still_needs_confirmation(self):
        blocked = self.delete(FULL_DIR, move_files='false')
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertEqual(
            blocked.json()['detail']['items'][0]['reasons'], ['shared_confirmation_required']
        )
        self.assertIn(FULL_DIR, self.listed_directories())

    def test_the_confirmation_makes_the_document_deleting_directory_deletable(self):
        response = self.delete(FULL_DIR, move_files='false', confirm_shared='true')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(FULL_DIR, self.listed_directories())

    def test_a_tree_of_empty_directories_is_deleted_without_confirmation(self):
        self.assertIn(TREE_CHILD_DIR, self._listed_child_directories())
        response = self.delete(TREE_DIR, move_files='false')
        self.assertEqual(response.status_code, 200, response.text)
        listed = self.listed_directories()
        self.assertNotIn(TREE_DIR, listed)
        self.assertNotIn(TREE_CHILD_DIR, self._listed_child_directories())

    def test_moving_contents_out_does_not_need_the_shared_confirmation(self):
        response = self.delete(MOVE_DIR, move_files='true')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(MOVE_DIR, self.listed_directories())


class ResourceVisibilityStartupTests(unittest.TestCase):
    def test_the_lifespan_installs_the_recycled_visibility_guard(self):
        source = (ROOT / 'backend/open_webui/main.py').read_text()
        lifespan = source.split('async def lifespan(app: FastAPI):', 1)[1]
        self.assertIn('install_resource_visibility()', lifespan.split('\napp = FastAPI(', 1)[0])


if __name__ == '__main__':
    unittest.main()