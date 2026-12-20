"""Dependency-free unit tests for backend/open_webui/utils/workbench.py."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / 'backend/open_webui/utils/workbench.py'
SPEC = importlib.util.spec_from_file_location('workbench_helpers', HELPER)
assert SPEC is not None and SPEC.loader is not None
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)

build_overview_payload = MOD.build_overview_payload
build_settings_summary = MOD.build_settings_summary
mask_secret = MOD.mask_secret
normalize_service_phase = MOD.normalize_service_phase
strip_markdown_excerpt = MOD.strip_markdown_excerpt
validate_retrieval_patch = MOD.validate_retrieval_patch
validate_transcription_patch = MOD.validate_transcription_patch


class WorkbenchHelpersTest(unittest.TestCase):
    def test_mask_secret(self):
        self.assertEqual(mask_secret(''), '')
        self.assertEqual(mask_secret('short'), '****')
        self.assertEqual(mask_secret('sk-1234567890abcd'), 'sk-1…abcd')

    def test_normalize_service_phase_never_treats_unknown_as_error(self):
        self.assertEqual(normalize_service_phase('ready'), 'online')
        self.assertEqual(normalize_service_phase('running'), 'online')
        self.assertEqual(normalize_service_phase('loading'), 'starting')
        self.assertEqual(normalize_service_phase('stopped'), 'offline')
        self.assertEqual(normalize_service_phase('failed'), 'error')
        self.assertEqual(normalize_service_phase('something-weird'), 'unknown')
        self.assertEqual(normalize_service_phase(None), 'unknown')

    def test_settings_summary_detects_provider_and_legacy_drift(self):
        summary = build_settings_summary(
            retrieval_cfg={
                'rag.embedding_engine': 'provider',
                'rag.embedding_model': 'legacy-embed',
                'rag.openai.api_base_url': 'http://192.168.31.203:1234/v1',
                'rag.openai.api_key': 'sk-1234567890',
                'rag.embedding_batch_size': 8,
                'rag.top_k': 6,
                'rag.enable_hybrid_search': True,
            },
            transcription_cfg={
                'audio.stt.engine': 'openai',
                'audio.stt.model': 'qwen3-asr-1.7b',
                'recordings.max_size_mb': 200,
            },
            service_config={
                'mcp': {'url': 'http://magpie:3425/mcp', 'token_configured': True, 'token_masked': 'abcd…1234'},
                'services': [
                    {
                        'id': 'embedding',
                        'name': 'Embedding 服务',
                        'kind': 'embedding',
                        'mcp_model': 'embedding',
                        'idle_seconds': 3600,
                        'auto_start': True,
                    }
                ],
            },
            service_status={
                'mcp_reachable': True,
                'services': [
                    {
                        'id': 'embedding',
                        'phase': 'running',
                        'endpoint_reachable': True,
                        'endpoint_status': 200,
                    }
                ],
            },
            media_assignments=[
                {'purpose': 'embedding', 'connection_id': 'conn-1', 'model_id': 'qwen3-embedding-0.6b'},
                {'purpose': 'transcription', 'connection_id': 'conn-2', 'model_id': 'qwen3-asr-1.7b'},
            ],
            providers=[
                {
                    'id': 'conn-1',
                    'name': 'LM Studio',
                    'models': [{'id': 'm1', 'enabled': True}, {'id': 'm2', 'enabled': False}],
                }
            ],
        )

        self.assertEqual(summary['schema'], 1)
        self.assertEqual(summary['models']['total_connections'], 1)
        self.assertEqual(summary['models']['total_models'], 2)
        self.assertEqual(summary['models']['enabled_models'], 1)
        self.assertEqual(summary['retrieval']['effective_source'], 'provider_assignment')
        self.assertEqual(summary['retrieval']['embedding']['model'], 'qwen3-embedding-0.6b')
        self.assertTrue(summary['retrieval']['warnings'])
        self.assertEqual(summary['transcription']['effective_source'], 'legacy_stt_config')
        self.assertTrue(summary['transcription']['warnings'])
        self.assertEqual(summary['services']['items'][0]['phase'], 'online')
        self.assertTrue(summary['services']['mcp']['reachable'])

    def test_overview_payload_sorts_pinned_notes_and_bounds_lists(self):
        notes = [{'id': f'n{i}', 'is_pinned': i == 2, 'updated_at': i} for i in range(12)]
        kbs = [{'id': f'k{i}', 'updated_at': i * 10} for i in range(10)]
        recs = [
            {'id': 'r1', 'state': 'transcribing', 'created_at': 10},
            {'id': 'r2', 'state': 'completed', 'created_at': 20},
        ]
        payload = build_overview_payload(
            notes=notes,
            knowledge_bases=kbs,
            recordings=recs,
            recycle_count=3,
            services_status={'services': [{'id': 'embedding', 'phase': 'mystery'}]},
            user_info={'id': 'u1', 'name': 'Admin', 'role': 'admin'},
            minimal_mode=True,
            limit=5,
        )
        self.assertEqual(payload['counts']['notes'], 12)
        self.assertEqual(payload['counts']['recycle_bin'], 3)
        self.assertEqual(payload['counts']['active_transcriptions'], 1)
        self.assertEqual(len(payload['recent_notes']), 5)
        self.assertEqual(payload['recent_notes'][0]['id'], 'n2')
        self.assertEqual(payload['recent_knowledge'][0]['id'], 'k9')
        self.assertEqual(payload['services_health'][0]['phase'], 'unknown')
        self.assertTrue(payload['capabilities']['minimal'])
        self.assertTrue(payload['capabilities']['is_admin'])

    def test_validate_retrieval_patch(self):
        updates, errors = validate_retrieval_patch(
            {
                'engine': 'openai',
                'model': ' text-embedding-qwen3 ',
                'base_url': 'http://localhost:1234/v1/',
                'api_key': '',
                'batch_size': 16,
                'chunk_size': 1000,
                'chunk_overlap': 200,
                'hybrid_search': True,
                'hybrid_bm25_weight': 0.4,
            }
        )
        self.assertEqual(errors, [])
        self.assertEqual(updates['rag.embedding_engine'], 'openai')
        self.assertEqual(updates['rag.embedding_model'], 'text-embedding-qwen3')
        self.assertEqual(updates['rag.openai.api_base_url'], 'http://localhost:1234/v1')
        self.assertNotIn('rag.openai.api_key', updates)
        self.assertEqual(updates['rag.embedding_batch_size'], 16)

        _, bad_errors = validate_retrieval_patch(
            {
                'engine': 'invalid',
                'base_url': 'ftp://bad',
                'chunk_size': 500,
                'chunk_overlap': 500,
                'batch_size': True,
            }
        )
        self.assertGreaterEqual(len(bad_errors), 4)

    def test_validate_transcription_patch(self):
        updates, errors = validate_transcription_patch(
            {'engine': 'provider', 'max_size_mb': 128, 'response_format': 'verbose_json'}
        )
        self.assertEqual(errors, [])
        self.assertEqual(updates['audio.stt.engine'], 'provider')
        self.assertEqual(updates['recordings.max_size_mb'], 128)
        self.assertEqual(updates['recordings.response_format'], 'verbose_json')

        _, bad_errors = validate_transcription_patch(
            {'engine': 'unknown', 'max_size_mb': 99999, 'response_format': 'xml'}
        )
        self.assertEqual(len(bad_errors), 3)

    def test_workbench_router_mounted_unconditionally(self):
        main_src = (ROOT / 'backend/open_webui/main.py').read_text()
        self.assertIn("app.include_router(workbench.router, prefix='/api/v1/workbench', tags=['workbench'])", main_src)

    def test_nested_service_dispatch_and_public_connection_shapes(self):
        summary = build_settings_summary(
            retrieval_cfg={},
            transcription_cfg={},
            service_config={
                'mcp': {'url': 'http://magpie:3425/mcp', 'token_configured': True},
                'services': [
                    {'id': 'embedding', 'name': 'Embedding', 'kind': 'embedding', 'mcp_model': 'emb'},
                    {'id': 'asr', 'name': 'ASR', 'kind': 'asr', 'mcp_model': 'asr'},
                ],
            },
            service_status={
                'mcp': {'configured': True, 'reachable': True, 'error': None},
                'services': [
                    {
                        'id': 'embedding',
                        'status': {'state': 'running', 'idle_remaining_seconds': 120},
                        'endpoint': {'reachable': True, 'status': 200},
                    },
                    {
                        'id': 'asr',
                        'status': {'state': 'unknown'},
                        'endpoint': {'reachable': False, 'status': 503},
                    },
                ],
            },
            media_assignments=[],
            providers=[
                {
                    'id': 'conn-pub',
                    'name': 'Public Provider',
                    'protocol': 'openai-compatible',
                    'is_enabled': False,
                    'config': {'base_url': 'http://192.168.31.203:1234/v1'},
                    'models': [
                        {'id': 'm1', 'upstream_id': 'qwen3', 'name': 'Qwen 3', 'enabled': True, 'latency_ms': 42}
                    ],
                }
            ],
        )
        items = {s['id']: s for s in summary['services']['items']}
        self.assertEqual(items['embedding']['phase'], 'online')
        self.assertEqual(items['embedding']['idle_remaining_seconds'], 120)
        self.assertEqual(items['embedding']['endpoint_status'], 200)
        self.assertEqual(items['asr']['phase'], 'offline')
        self.assertEqual(items['asr']['endpoint_status'], 503)

        conn = summary['models']['connections'][0]
        self.assertEqual(conn['family'], 'openai-compatible')
        self.assertEqual(conn['base_url'], 'http://192.168.31.203:1234/v1')
        self.assertFalse(conn['enabled'])
        self.assertEqual(len(conn['models']), 1)
        self.assertEqual(conn['models'][0]['upstream_id'], 'qwen3')

        ov = build_overview_payload(
            notes=[],
            knowledge_bases=[],
            recordings=[],
            recycle_count=0,
            services_status={
                'services': [
                    {'id': 'embedding', 'name': 'Embedding', 'status': {'state': 'ready'}, 'endpoint': {'reachable': True}},
                    {'id': 'asr', 'name': 'ASR', 'status': {'state': 'unknown'}, 'endpoint': {'reachable': False}},
                ]
            },
            user_info={'id': 'u1', 'name': 'Admin', 'role': 'admin'},
            minimal_mode=True,
        )
        ov_svc = {s['id']: s['phase'] for s in ov['services_health']}
        self.assertEqual(ov_svc, {'embedding': 'online', 'asr': 'offline'})

    def test_strip_markdown_excerpt(self):
        raw = (
            "# 单片机期末复习笔记\n"
            "> 依据：课程资料 [串口文档](https://example.com/uart)\n"
            "| 术语 | 含义 |\n"
            "| --- | --- |\n"
            "| SCON | 串口控制寄存器 |\n"
            "![diagram](data:image/png;base64,AAAAABBBBBCCCCC)\n"
            "**重点**：`波特率` 9600。"
        )
        out = strip_markdown_excerpt(raw, 180)
        self.assertNotIn('#', out)
        self.assertNotIn('>', out)
        self.assertNotIn('|', out)
        self.assertNotIn('---', out)
        self.assertNotIn('data:image', out)
        self.assertIn('单片机期末复习笔记', out)
        self.assertIn('串口文档', out)
        self.assertIn('SCON', out)
        self.assertIn('波特率', out)


if __name__ == '__main__':
    unittest.main()
