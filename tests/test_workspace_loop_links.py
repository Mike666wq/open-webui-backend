"""Stdlib tests for linked notes vs independent snapshots in the workspace loop.

No app import, no database and no live embedding service: pure helpers are
loaded from source and the router seams are guarded by source assertions.
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / 'backend/open_webui/utils/workspace_loop.py'
SPEC = importlib.util.spec_from_file_location('workspace_loop_links_helpers', HELPER)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MOD)


def read(path: str) -> str:
    return (ROOT / path).read_text()


class PermissionDomainTest(unittest.TestCase):
    def test_domain_is_order_independent_and_covers_owner_grants_and_folders(self):
        a = MOD.permission_domain_fingerprint(
            'owner-1',
            [
                {'principal_type': 'user', 'principal_id': 'u2', 'permission': 'read'},
                {'principal_type': 'group', 'principal_id': 'g1', 'permission': 'write'},
            ],
            [{'id': 'f1', 'owner_id': 'owner-1', 'grants': [{'principal_type': 'user', 'principal_id': 'u3', 'permission': 'read'}]}],
        )
        b = MOD.permission_domain_fingerprint(
            'owner-1',
            [
                {'principal_type': 'group', 'principal_id': 'g1', 'permission': 'write'},
                {'principal_type': 'user', 'principal_id': 'u2', 'permission': 'read'},
                {'principal_type': 'user', 'principal_id': 'u2', 'permission': 'read'},
            ],
            [{'id': 'f1', 'owner_id': 'owner-1', 'grants': [{'principal_type': 'user', 'principal_id': 'u3', 'permission': 'read'}]}],
        )
        self.assertEqual(a, b)
        self.assertNotEqual(a, MOD.permission_domain_fingerprint('owner-2', []))
        self.assertNotEqual(a, MOD.permission_domain_fingerprint('owner-1', []))
        self.assertNotEqual(
            a,
            MOD.permission_domain_fingerprint(
                'owner-1',
                [
                    {'principal_type': 'user', 'principal_id': 'u2', 'permission': 'read'},
                    {'principal_type': 'group', 'principal_id': 'g1', 'permission': 'write'},
                ],
                [{'id': 'f1', 'owner_id': 'owner-1', 'grants': [{'principal_type': 'user', 'principal_id': 'u4', 'permission': 'read'}]}],
            ),
        )

    def test_domain_accepts_model_objects_and_ignores_wildcard_write(self):
        grants = [
            SimpleNamespace(principal_type='user', principal_id='*', permission='write'),
            SimpleNamespace(principal_type='user', principal_id='*', permission='read'),
        ]
        fingerprint = MOD.permission_domain_fingerprint('owner', grants)
        expected = MOD.permission_domain_fingerprint(
            'owner', [{'principal_type': 'user', 'principal_id': '*', 'permission': 'read'}]
        )
        self.assertEqual(fingerprint, expected)

    def test_private_own_folder_does_not_change_effective_domain(self):
        direct = MOD.permission_domain_fingerprint('owner', [])
        in_own_folder = MOD.permission_domain_fingerprint(
            'owner', [], [{'id': 'folder-1', 'owner_id': 'owner', 'grants': []}]
        )
        shared_folder = MOD.permission_domain_fingerprint(
            'owner',
            [],
            [{'id': 'folder-1', 'owner_id': 'other-owner', 'grants': []}],
        )
        self.assertEqual(direct, in_own_folder)
        self.assertNotEqual(direct, shared_folder)


class SnapshotMetaHelpersTest(unittest.TestCase):
    def test_merge_and_remove_link_preserve_snapshots_and_other_meta(self):
        meta = {
            'recording_id': 'r1',
            'note_knowledge': {'kb1': {'file_id': 'f1', 'fingerprint': 'x'}},
        }
        merged = MOD.merge_note_knowledge_link(meta, 'kb1', {'note_id': 'n1', 'linked_at': 1})
        merged = MOD.merge_note_knowledge_link(merged, 'kb1', {'updated_at': 2})
        self.assertEqual(merged['recording_id'], 'r1')
        self.assertEqual(merged['note_knowledge']['kb1']['file_id'], 'f1')
        self.assertEqual(merged['note_links']['kb1'], {'note_id': 'n1', 'linked_at': 1, 'updated_at': 2})
        self.assertNotIn('note_links', meta)
        cleaned, removed = MOD.remove_note_knowledge_link(merged, 'kb1')
        self.assertEqual(removed['note_id'], 'n1')
        self.assertEqual(cleaned['note_links'], {})
        self.assertEqual(cleaned['note_knowledge'], meta['note_knowledge'])

    def test_snapshot_entries_include_legacy_recording_namespace(self):
        meta = {
            'note_knowledge': {'kb1': {'file_id': 'f-new', 'mode': 'snapshot'}},
            'recording_knowledge': {'kb1': 'f-old', 'kb2': 'f-rec'},
            'recording_knowledge_sync': {'kb2': {'fingerprint': 'fp', 'updated_at': 9}},
        }
        entries = MOD.snapshot_entries_from_meta(meta)
        self.assertEqual(entries['kb1'][0]['file_id'], 'f-new')
        self.assertEqual(entries['kb1'][1], 'note_knowledge')
        self.assertEqual(entries['kb2'][0]['file_id'], 'f-rec')
        self.assertEqual(entries['kb2'][0]['fingerprint'], 'fp')
        self.assertEqual(entries['kb2'][0]['legacy_namespace'], 'recording_knowledge')
        self.assertEqual(entries['kb2'][1], 'recording_knowledge')
        self.assertEqual(MOD.snapshot_entries_from_meta(None), {})

    def test_audit_merge_is_traceable_and_preserves_other_meta(self):
        meta = {'other': 1, 'note_knowledge_audit': {'kb1': {'last_attempt_at': 1}}}
        out = MOD.merge_note_knowledge_audit(meta, 'kb1', {'last_error': {'code': 'x'}})
        self.assertEqual(out['other'], 1)
        self.assertEqual(out['note_knowledge_audit']['kb1']['last_attempt_at'], 1)
        self.assertEqual(out['note_knowledge_audit']['kb1']['last_error']['code'], 'x')
        self.assertEqual(meta['note_knowledge_audit']['kb1'], {'last_attempt_at': 1})


class SnapshotManifestTest(unittest.TestCase):
    def test_manifest_collects_pages_versions_attachments_and_data_uri(self):
        data = {
            'pages_revision': 4,
            'pages': [
                {
                    'id': 'main',
                    'title': 'Main',
                    'content': {
                        'md': '![img](data://img-1)',
                        'json': {
                            'type': 'doc',
                            'content': [
                                {'type': 'fileAttachment', 'attrs': {'id': 'att-1', 'name': 'a.pdf'}},
                                {'type': 'image', 'attrs': {'src': 'data://img-1'}},
                            ],
                        },
                    },
                    'versions': [
                        {'md': 'old data://img-2', 'json': {'type': 'fileAttachment', 'attrs': {'id': 'att-2'}}}
                    ],
                },
                {
                    'id': 'sub',
                    'parent_id': 'main',
                    'title': 'Sub',
                    'content': {'md': 'sub text', 'html': '<img src="data://img-1">'},
                    'versions': [],
                },
            ],
        }
        manifest = MOD.note_snapshot_manifest(data)
        self.assertEqual(manifest['page_count'], 2)
        self.assertEqual(manifest['page_ids'], ['main', 'sub'])
        self.assertEqual(manifest['version_count'], 1)
        self.assertEqual(manifest['pages_revision'], 4)
        self.assertEqual(manifest['attachment_ids'], ['att-1', 'att-2'])
        self.assertEqual(manifest['data_uri_ids'], ['img-1', 'img-2'])
        self.assertEqual(manifest['data_uri_count'], 2)

    def test_manifest_falls_back_for_legacy_single_content_and_recording_note(self):
        manifest = MOD.note_snapshot_manifest({'content': {'md': 'data://img-9'}, 'versions': [{'md': 'old'}]})
        self.assertEqual(manifest['page_count'], 1)
        self.assertEqual(manifest['version_count'], 1)
        self.assertEqual(manifest['data_uri_ids'], ['img-9'])


class ProvenanceAndConflictTest(unittest.TestCase):
    def test_provenance_requires_matching_note_and_base(self):
        good = {'source': 'note_knowledge', 'note_id': 'n1', 'collection_name': 'kb1'}
        self.assertEqual(MOD.snapshot_file_provenance(good, 'n1', 'kb1'), 'verified')
        self.assertEqual(MOD.snapshot_file_provenance({**good, 'note_id': 'n2'}, 'n1', 'kb1'), 'foreign')
        self.assertEqual(MOD.snapshot_file_provenance({**good, 'collection_name': 'kb2'}, 'n1', 'kb1'), 'foreign')
        self.assertEqual(MOD.snapshot_file_provenance({'note_id': 'n1'}, 'n1', 'kb1'), 'foreign')
        self.assertEqual(MOD.snapshot_file_provenance(None, 'n1', 'kb1'), 'foreign')
        self.assertEqual(MOD.snapshot_file_provenance({'source': 'note_knowledge', 'note_id': 'n1'}, 'n1', 'kb1'), 'verified')

    def test_conflict_detects_external_edit_when_hash_is_known(self):
        content = 'snapshot body'
        digest = MOD.snapshot_content_hash(content)
        snapshot = {'file_hash': digest}
        meta = {'source': 'note_knowledge', 'note_id': 'n1', 'collection_name': 'kb1'}
        self.assertFalse(MOD.snapshot_file_conflict(snapshot, meta, content))
        self.assertTrue(MOD.snapshot_file_conflict(snapshot, meta, 'edited outside'))
        self.assertFalse(MOD.snapshot_file_conflict({}, meta, 'legacy without hash'))
        self.assertEqual(MOD.snapshot_expected_file_hash({}, {'file_hash': digest}), digest)

    def test_link_state_classification(self):
        self.assertEqual(MOD.classify_link_state(True, False, True, True), 'linked')
        self.assertEqual(MOD.classify_link_state(False, False, True, True), 'unavailable')
        self.assertEqual(MOD.classify_link_state(True, True, True, True), 'unavailable')
        self.assertEqual(MOD.classify_link_state(True, False, False, True), 'unavailable')
        self.assertEqual(MOD.classify_link_state(True, False, True, False), 'permission-mismatch')


class WorkspaceLoopLinksWiringTest(unittest.TestCase):
    def setUp(self):
        self.router = read('backend/open_webui/routers/workspace_loop.py')
        self.helper = read('backend/open_webui/utils/workspace_loop.py')

    def test_link_endpoints_and_sync_confirmation_exist(self):
        for needle in (
            "@router.get('/{id}/knowledge/links')",
            "@router.post('/{id}/knowledge/{knowledge_id}/link')",
            "@router.delete('/{id}/knowledge/{knowledge_id}/link')",
            "@router.get('/knowledge/{knowledge_id}/linked-notes')",
            "@router.post('/{id}/knowledge/{knowledge_id}/sync')",
            'confirm_copy: bool = False',
            "cross_domain_confirmation_required",
            "cross_permission_domain_link_rejected",
            "'preserved_file_id': preserved_file_id",
            'snapshot_file_conflict',
            '_record_sync_failure',
            '_knowledge_permission_domain',
            '_note_permission_domain',
        ):
            self.assertIn(needle, self.router)

    def test_reverse_linked_notes_checks_permission_and_recycle_bin(self):
        start = self.router.index("@router.get('/knowledge/{knowledge_id}/linked-notes')")
        end = self.router.index("@router.get('/loop/readiness')")
        body = self.router[start:end]
        for needle in (
            'limit: int = Query(20, ge=1, le=100)',
            'offset: int = Query(0, ge=0)',
            "visible('note', NoteTable.id)",
            "AccessGrants.has_grant_expression(",
            "accessible_folder_ids(user.id, set(group_ids), 'read')",
            'await _note_access(',
            "links.get(knowledge_id)",
            "'has_more': offset + len(page) < total",
            "'content_copied': False",
        ):
            self.assertIn(needle, body)
        # The route must stay literal before the notes router catch-all.
        self.assertLess(
            self.router.index("@router.get('/knowledge/{knowledge_id}/linked-notes')"),
            self.router.index("@router.get('/{id}/knowledge/readiness')"),
        )

    def test_note_access_honors_inherited_folder_grants(self):
        self.assertIn('async def _folder_access(', self.router)
        start = self.router.index('async def _note_access(')
        end = self.router.index('async def _knowledge_access(')
        body = self.router[start:end]
        self.assertIn("resource_type='folder'", self.router)
        self.assertIn('return await _folder_access(folder_id, user, permission, db, group_ids)', body)

    def test_link_and_unlink_do_not_touch_snapshot_files(self):
        start = self.router.index('@router.post(\'/{id}/knowledge/{knowledge_id}/link\')')
        end = self.router.index('@router.delete(\'/{id}/knowledge/{knowledge_id}/link\')')
        link_body = self.router[start:end]
        for forbidden in ('Files.', 'Storage.', 'process_file', 'ASYNC_VECTOR_DB_CLIENT', '_create_snapshot_file'):
            self.assertNotIn(forbidden, link_body)
        unlink_start = end
        unlink_end = self.router.index("@router.post('/{id}/knowledge/{knowledge_id}/sync')")
        unlink_body = self.router[unlink_start:unlink_end]
        for forbidden in ('Files.', 'Storage.', 'process_file', 'ASYNC_VECTOR_DB_CLIENT', 'KnowledgeFile'):
            self.assertNotIn(forbidden, unlink_body)
        self.assertIn('remove_note_knowledge_link', unlink_body)

    def test_cross_domain_check_happens_before_file_side_effects(self):
        start = self.router.index('async def _sync_note_to_knowledge(')
        end = self.router.index("@router.get('/loop/readiness')")
        body = self.router[start:end]
        self.assertLess(body.index('cross_domain_confirmation_required'), body.index('_create_snapshot_file'))
        self.assertLess(body.index('snapshot_file_provenance'), body.index('Storage.upload_file'))
        self.assertIn("'auto_sync': False", self.router)
        self.assertIn("'content_copied': False", self.router)

    def test_readiness_exposes_both_modes_and_legacy_protocol(self):
        for needle in (
            "'mode': 'snapshot'",
            "'mode': 'linked'",
            "'links': links",
            'snapshot_entries_from_meta',
            "'legacy_protocol': bool(snapshot is not None and not snapshot.get('mode'))",
            "'legacy_namespace': legacy_namespace",
            "'requires_copy_confirmation': cross_domain",
            "'manifest': snapshot.get('manifest')",
            'recording_knowledge',
            'note_knowledge_audit',
        ):
            self.assertIn(needle, self.router)

    def test_helpers_expose_provenance_manifest_and_link_merge(self):
        for needle in (
            'def permission_domain_fingerprint(',
            'def note_snapshot_manifest(',
            'def snapshot_file_provenance(',
            'def snapshot_file_conflict(',
            'def merge_note_knowledge_link(',
            'def remove_note_knowledge_link(',
            'def merge_note_knowledge_audit(',
            'def snapshot_entries_from_meta(',
            'def classify_link_state(',
        ):
            self.assertIn(needle, self.helper)
        self.assertIn('detail.update(extra)', self.helper)


if __name__ == '__main__':
    unittest.main()
