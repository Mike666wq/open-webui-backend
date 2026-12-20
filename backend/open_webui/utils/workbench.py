"""Pure, dependency-free normalization and validation helpers for the Workbench API.

This module intentionally avoids FastAPI, SQLAlchemy, and application imports so
it can be unit-tested directly inside the lightweight ``--layer checks`` suite.
"""

from __future__ import annotations

import re
from typing import Any

# Canonical configuration keys grouped by the single-source-of-truth view.
RETRIEVAL_CONFIG_KEYS: tuple[str, ...] = (
    'rag.embedding_engine',
    'rag.embedding_model',
    'rag.embedding_provider_connection_id',
    'rag.openai.api_base_url',
    'rag.openai.api_key',
    'rag.embedding_batch_size',
    'rag.enable_async_embedding',
    'rag.embedding_concurrent_requests',
    'rag.top_k',
    'rag.top_k_reranker',
    'rag.enable_hybrid_search',
    'rag.relevance_threshold',
    'rag.hybrid_bm25_weight',
    'rag.reranking_engine',
    'rag.reranking_model',
    'rag.external_reranker_url',
    'rag.external_reranker_api_key',
    'rag.chunk_size',
    'rag.chunk_overlap',
    'rag.enable_markdown_header_text_splitter',
)

TRANSCRIPTION_CONFIG_KEYS: tuple[str, ...] = (
    'audio.stt.engine',
    'audio.stt.model',
    'audio.stt.provider_connection_id',
    'audio.stt.openai.api_base_url',
    'audio.stt.openai.api_key',
    'audio.stt.openai.api_request_format',
    'audio.stt.whisper_model',
    'recordings.max_size_mb',
    'recordings.max_duration_seconds',
    'recordings.response_format',
)

VALID_EMBEDDING_ENGINES = ('', 'openai', 'ollama', 'azure_openai', 'provider')
VALID_RERANKING_ENGINES = ('', 'external', 'sentence_transformers')
VALID_STT_ENGINES = ('', 'openai', 'provider', 'deepgram', 'azure', 'mistral')
VALID_RESPONSE_FORMATS = ('json', 'verbose_json', 'diarized_json')
VALID_SERVICE_PHASES = {'online', 'starting', 'offline', 'unknown', 'error'}


def mask_secret(value: Any) -> str:
    text = str(value or '').strip()
    if not text:
        return ''
    if len(text) <= 8:
        return '****'
    return f'{text[:4]}…{text[-4:]}'


def normalize_service_phase(raw_phase: Any) -> str:
    value = str(raw_phase or '').strip().lower()
    if value in ('ready', 'running', 'online', 'loaded'):
        return 'online'
    if value in ('starting', 'loading', 'warming', 'pulling'):
        return 'starting'
    if value in ('offline', 'stopped', 'unloaded', 'idle', 'sleeping'):
        return 'offline'
    if value in ('error', 'failed', 'degraded'):
        return 'error'
    return 'unknown'


def _extract_service_live(live: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize both flat and nested ``service_dispatch.get_dispatch_status()`` entries."""
    data = live if isinstance(live, dict) else {}
    st = data.get('status') if isinstance(data.get('status'), dict) else {}
    ep = data.get('endpoint') if isinstance(data.get('endpoint'), dict) else {}

    raw_state = st.get('phase') or st.get('state') or data.get('phase') or data.get('state') or ''
    phase = normalize_service_phase(raw_state)
    endpoint_reachable = ep.get('reachable', data.get('endpoint_reachable'))
    if phase == 'unknown':
        if endpoint_reachable is True:
            phase = 'online'
        elif endpoint_reachable is False:
            phase = 'offline'

    return {
        'phase': phase,
        'raw_state': str(raw_state or phase or 'unknown'),
        'endpoint_reachable': endpoint_reachable,
        'endpoint_status': ep.get('status', data.get('endpoint_status')),
        'idle_remaining_seconds': st.get('idle_remaining_seconds', data.get('idle_remaining_seconds')),
        'message': st.get('message') or st.get('error') or data.get('message') or data.get('error') or '',
        'base_url': data.get('base_url') or '',
        'model': data.get('model') or '',
    }


def strip_markdown_excerpt(text: Any, max_len: int = 180) -> str:
    """Convert Markdown text into a clean single-line excerpt with no raw syntax or data URIs."""
    s = str(text or '')
    if not s:
        return ''
    # Remove data:image/... URIs (including markdown image wrappers)
    s = re.sub(r'!\[[^\]]*\]\(\s*data:[^)]*\)', ' ', s)
    s = re.sub(r'data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]+', ' ', s)
    # Replace images and links with readable text
    s = re.sub(r'!\[([^\]]*)\]\([^)]*\)', r'\1', s)
    s = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', s)
    # Strip fenced code block markers
    s = re.sub(r'```[\w+-]*|~~~[\w+-]*', ' ', s)
    # Strip HTML tags
    s = re.sub(r'<[^>]+>', ' ', s)
    # Process line-level markdown markers (headings, blockquotes, lists, table separators)
    cleaned_lines: list[str] = []
    for raw_line in s.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(r'^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?$', line):
            continue
        if re.match(r'^[-*_]{3,}$', line):
            continue
        line = re.sub(r'^#{1,6}\s+', '', line)
        line = re.sub(r'^>\s*', '', line)
        line = re.sub(r'^[-*+]\s+', '', line)
        line = re.sub(r'^\d+\.\s+', '', line)
        line = line.replace('|', ' ')
        cleaned_lines.append(line)
    out = ' '.join(cleaned_lines)
    # Strip inline markdown emphasis/code delimiters
    out = re.sub(r'[*_`~]+', '', out)
    out = re.sub(r'\s+', ' ', out).strip()
    if max_len > 0 and len(out) > max_len:
        return out[:max_len].rstrip()
    return out


def _find_assignment(media_assignments: list[dict[str, Any]] | None, purpose: str) -> dict[str, Any]:
    for item in media_assignments or []:
        if isinstance(item, dict) and item.get('purpose') == purpose:
            return item
    return {}


def _detect_effective_source(engine: str, assignment: dict[str, Any], legacy_configured: bool) -> str:
    assigned = bool(assignment.get('connection_id') or assignment.get('model_id'))
    if engine == 'provider' and assigned:
        return 'provider_assignment'
    if legacy_configured:
        return 'legacy_rag_config'
    return 'unconfigured'


def _build_retrieval_section(
    retrieval_cfg: dict[str, Any],
    media_assignments: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    engine = str(retrieval_cfg.get('rag.embedding_engine') or '').strip()
    model = str(retrieval_cfg.get('rag.embedding_model') or '').strip()
    base_url = str(retrieval_cfg.get('rag.openai.api_base_url') or '').strip()
    api_key = str(retrieval_cfg.get('rag.openai.api_key') or '').strip()
    assignment = _find_assignment(media_assignments, 'embedding')
    assigned = bool(assignment.get('connection_id') or assignment.get('model_id'))
    legacy_configured = bool(engine and engine != 'provider' and (model or base_url))

    warnings: list[str] = []
    if engine == 'provider' and not assigned:
        warnings.append('Embedding 引擎设置为 provider，但未绑定模型连接，当前不会生效。')
    if engine == 'provider' and assigned and base_url:
        warnings.append('当前使用服务商连接指派作为 Embedding 权威源；旧版 rag.openai.api_base_url 仅作历史保留，修改不会生效。')
    if engine != 'provider' and assigned:
        warnings.append('已存在 Embedding 服务商指派，但当前引擎仍指向旧版配置，两者不一致。')
    if engine == 'openai' and not base_url:
        warnings.append('Embedding 引擎为 openai，但未配置 API Base URL。')

    source = _detect_effective_source(engine, assignment, legacy_configured)
    return {
        'effective_source': source,
        'warnings': warnings,
        'embedding': {
            'engine': engine,
            'model': (assignment.get('model_id') or model) if source == 'provider_assignment' else model,
            'base_url': base_url,
            'api_key_configured': bool(api_key),
            'api_key_masked': mask_secret(api_key),
            'provider_connection_id': str(
                assignment.get('connection_id')
                or retrieval_cfg.get('rag.embedding_provider_connection_id')
                or ''
            ),
            'batch_size': int(retrieval_cfg.get('rag.embedding_batch_size') or 1),
            'async_embedding': bool(retrieval_cfg.get('rag.enable_async_embedding', True)),
            'concurrent_requests': int(retrieval_cfg.get('rag.embedding_concurrent_requests') or 0),
        },
        'search': {
            'top_k': int(retrieval_cfg.get('rag.top_k') or 5),
            'top_k_reranker': int(retrieval_cfg.get('rag.top_k_reranker') or 3),
            'hybrid_search': bool(retrieval_cfg.get('rag.enable_hybrid_search', False)),
            'relevance_threshold': float(retrieval_cfg.get('rag.relevance_threshold') or 0.0),
            'hybrid_bm25_weight': float(retrieval_cfg.get('rag.hybrid_bm25_weight') or 0.5),
            'reranking_engine': str(retrieval_cfg.get('rag.reranking_engine') or ''),
            'reranking_model': str(retrieval_cfg.get('rag.reranking_model') or ''),
            'external_reranker_url': str(retrieval_cfg.get('rag.external_reranker_url') or ''),
            'external_reranker_key_configured': bool(retrieval_cfg.get('rag.external_reranker_api_key')),
            'chunk_size': int(retrieval_cfg.get('rag.chunk_size') or 1000),
            'chunk_overlap': int(retrieval_cfg.get('rag.chunk_overlap') or 100),
            'markdown_header_splitter': bool(
                retrieval_cfg.get('rag.enable_markdown_header_text_splitter', False)
            ),
        },
    }


def _build_transcription_section(
    transcription_cfg: dict[str, Any],
    media_assignments: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    engine = str(transcription_cfg.get('audio.stt.engine') or '').strip()
    model = str(transcription_cfg.get('audio.stt.model') or '').strip()
    base_url = str(transcription_cfg.get('audio.stt.openai.api_base_url') or '').strip()
    api_key = str(transcription_cfg.get('audio.stt.openai.api_key') or '').strip()
    assignment = _find_assignment(media_assignments, 'transcription')
    assigned = bool(assignment.get('connection_id') or assignment.get('model_id'))
    legacy_configured = bool(engine and engine != 'provider' and (model or base_url or api_key))

    warnings: list[str] = []
    if engine == 'provider' and not assigned:
        warnings.append('转写引擎设置为 provider，但尚未指派可用的 ASR 服务商模型。')
    if engine != 'provider' and assigned:
        warnings.append('已存在转写服务商指派，但当前 audio.stt.engine 仍使用旧版配置。')

    source = 'unconfigured'
    if engine == 'provider' and assigned:
        source = 'provider_assignment'
    elif legacy_configured:
        source = 'legacy_stt_config'

    return {
        'effective_source': source,
        'warnings': warnings,
        'stt': {
            'engine': engine,
            'model': (assignment.get('model_id') or model) if source == 'provider_assignment' else model,
            'base_url': base_url,
            'api_key_configured': bool(api_key),
            'api_key_masked': mask_secret(api_key),
            'api_request_format': str(transcription_cfg.get('audio.stt.openai.api_request_format') or 'multipart'),
            'whisper_model': str(transcription_cfg.get('audio.stt.whisper_model') or ''),
            'provider_connection_id': str(
                assignment.get('connection_id')
                or transcription_cfg.get('audio.stt.provider_connection_id')
                or ''
            ),
        },
        'recordings': {
            'max_size_mb': int(transcription_cfg.get('recordings.max_size_mb') or 500),
            'max_duration_seconds': int(transcription_cfg.get('recordings.max_duration_seconds') or 7200),
            'response_format': str(transcription_cfg.get('recordings.response_format') or 'json'),
        },
    }


def _build_services_section(
    service_config: dict[str, Any] | None,
    service_status: dict[str, Any] | None,
) -> dict[str, Any]:
    cfg = service_config or {}
    status_data = service_status or {}
    status_by_id: dict[str, dict[str, Any]] = {}
    for item in status_data.get('services') or []:
        if isinstance(item, dict) and item.get('id'):
            status_by_id[str(item['id'])] = item

    cards: list[dict[str, Any]] = []
    for svc in cfg.get('services') or []:
        if not isinstance(svc, dict):
            continue
        svc_id = str(svc.get('id') or '')
        live_raw = status_by_id.get(svc_id, {})
        live = _extract_service_live(live_raw)
        cards.append(
            {
                'id': svc_id,
                'name': svc.get('name') or svc_id,
                'kind': svc.get('kind') or svc_id,
                'mcp_model': svc.get('mcp_model') or '',
                'idle_seconds': int(svc.get('idle_seconds') or 0),
                'auto_start': bool(svc.get('auto_start', True)),
                'base_url': svc.get('base_url') or live['base_url'],
                'model': svc.get('model') or live['model'],
                'api_key_configured': bool(svc.get('api_key_configured')),
                'provided_by': svc.get('provided_by'),
                'resolution_error': svc.get('resolution_error'),
                'phase': live['phase'],
                'raw_state': live['raw_state'],
                'endpoint_reachable': live['endpoint_reachable'],
                'endpoint_status': live['endpoint_status'],
                'idle_remaining_seconds': live['idle_remaining_seconds'],
                'message': live['message'],
            }
        )

    mcp_cfg = cfg.get('mcp') or {}
    mcp_status = status_data.get('mcp') or {}
    return {
        'mcp': {
            'url': mcp_cfg.get('url') or '',
            'token_configured': bool(mcp_cfg.get('token_configured')),
            'token_masked': mcp_cfg.get('token_masked') or '',
            'reachable': bool(mcp_status.get('reachable', status_data.get('mcp_reachable', False))),
            'error': mcp_status.get('error') or status_data.get('mcp_error') or '',
        },
        'items': cards,
    }


def _build_models_section(
    providers: list[dict[str, Any]] | None,
    media_assignments: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    connections: list[dict[str, Any]] = []
    enabled_model_count = 0
    total_model_count = 0
    for conn in providers or []:
        if not isinstance(conn, dict):
            continue
        raw_models = conn.get('models') or []
        models = [
            {
                'id': m.get('id') or m.get('upstream_id') or '',
                'upstream_id': m.get('upstream_id') or m.get('id') or '',
                'name': m.get('name') or m.get('upstream_id') or m.get('id') or '',
                'enabled': bool(m.get('enabled', True)),
                'uses': list(m.get('uses') or []) if isinstance(m.get('uses'), list) else [],
                'latency_ms': m.get('latency_ms'),
                'ttft_ms': m.get('ttft_ms'),
            }
            for m in raw_models
            if isinstance(m, dict)
        ]
        enabled = [m for m in models if m['enabled']]
        total_model_count += len(models)
        enabled_model_count += len(enabled)
        cfg = conn.get('config') if isinstance(conn.get('config'), dict) else {}
        connections.append(
            {
                'id': conn.get('id'),
                'name': conn.get('name') or conn.get('id') or '',
                'family': conn.get('family') or conn.get('protocol') or conn.get('provider_id') or conn.get('provider') or '',
                'base_url': conn.get('base_url') or cfg.get('base_url') or '',
                'enabled': bool(conn.get('is_enabled', conn.get('enabled', True))),
                'visibility': conn.get('visibility') or 'private',
                'model_count': len(models),
                'enabled_model_count': len(enabled),
                'models': models,
            }
        )
    return {
        'connections': connections,
        'total_connections': len(connections),
        'total_models': total_model_count,
        'enabled_models': enabled_model_count,
        'media_assignments': list(media_assignments or []),
    }


def build_settings_summary(
    retrieval_cfg: dict[str, Any],
    transcription_cfg: dict[str, Any],
    service_config: dict[str, Any] | None,
    service_status: dict[str, Any] | None,
    media_assignments: list[dict[str, Any]] | None,
    providers: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Assemble the canonical 4-section settings payload."""
    return {
        'schema': 1,
        'models': _build_models_section(providers, media_assignments),
        'retrieval': _build_retrieval_section(retrieval_cfg, media_assignments),
        'transcription': _build_transcription_section(transcription_cfg, media_assignments),
        'services': _build_services_section(service_config, service_status),
    }


def build_overview_payload(
    *,
    notes: list[dict[str, Any]],
    knowledge_bases: list[dict[str, Any]],
    recordings: list[dict[str, Any]],
    recycle_count: int,
    services_status: dict[str, Any] | None,
    user_info: dict[str, Any],
    minimal_mode: bool,
    total_notes: int | None = None,
    total_knowledge: int | None = None,
    total_recordings: int | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """Build a sorted, bounded overview payload for the Workbench Home screen."""
    active_states = {'preparing', 'transcribing', 'saving', 'queued', 'pending'}
    sorted_notes = sorted(
        notes,
        key=lambda n: (bool(n.get('is_pinned')), int(n.get('updated_at') or 0)),
        reverse=True,
    )
    sorted_kb = sorted(
        knowledge_bases,
        key=lambda k: int(k.get('updated_at') or 0),
        reverse=True,
    )
    sorted_rec = sorted(
        recordings,
        key=lambda r: int(r.get('updated_at') or r.get('created_at') or 0),
        reverse=True,
    )
    active_transcriptions = sum(
        1 for r in recordings if str(r.get('state') or r.get('status') or '').lower() in active_states
    )

    services_health: list[dict[str, Any]] = []
    for svc in (services_status or {}).get('services') or []:
        if not isinstance(svc, dict):
            continue
        live = _extract_service_live(svc)
        services_health.append(
            {
                'id': svc.get('id'),
                'name': svc.get('name') or svc.get('id'),
                'kind': svc.get('kind') or svc.get('id'),
                'phase': live['phase'],
                'model': live['model'],
            }
        )

    return {
        'counts': {
            'notes': total_notes if total_notes is not None else len(notes),
            'knowledge': total_knowledge if total_knowledge is not None else len(knowledge_bases),
            'recordings': total_recordings if total_recordings is not None else len(recordings),
            'recycle_bin': max(0, int(recycle_count or 0)),
            'active_transcriptions': active_transcriptions,
        },
        'recent_notes': sorted_notes[:limit],
        'recent_knowledge': sorted_kb[:limit],
        'recent_recordings': sorted_rec[:limit],
        'services_health': services_health,
        'capabilities': {
            'minimal': bool(minimal_mode),
            'is_admin': user_info.get('role') == 'admin',
        },
        'user': {
            'id': user_info.get('id'),
            'name': user_info.get('name'),
            'role': user_info.get('role'),
        },
    }


def validate_retrieval_patch(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Validate and translate a retrieval settings patch into DB config keys."""
    updates: dict[str, Any] = {}
    errors: list[str] = []

    if 'engine' in payload:
        engine = str(payload['engine'] or '').strip()
        if engine not in VALID_EMBEDDING_ENGINES:
            errors.append(f'不支持的 Embedding 引擎: {engine}')
        else:
            updates['rag.embedding_engine'] = engine

    if 'model' in payload:
        updates['rag.embedding_model'] = str(payload['model'] or '').strip()

    if 'base_url' in payload:
        url = str(payload['base_url'] or '').strip().rstrip('/')
        if url and not (url.startswith('http://') or url.startswith('https://')):
            errors.append('Embedding API Base URL 必须以 http:// 或 https:// 开头。')
        else:
            updates['rag.openai.api_base_url'] = url

    if 'api_key' in payload and payload['api_key'] is not None:
        key = str(payload['api_key']).strip()
        # Only overwrite when explicitly provided as non-empty, or clear when clear_api_key=True.
        if key:
            updates['rag.openai.api_key'] = key
    if payload.get('clear_api_key') is True:
        updates['rag.openai.api_key'] = ''

    int_rules = (
        ('batch_size', 'rag.embedding_batch_size', 1, 256),
        ('concurrent_requests', 'rag.embedding_concurrent_requests', 0, 64),
        ('top_k', 'rag.top_k', 1, 100),
        ('top_k_reranker', 'rag.top_k_reranker', 1, 100),
        ('chunk_size', 'rag.chunk_size', 100, 16000),
        ('chunk_overlap', 'rag.chunk_overlap', 0, 4000),
    )
    for field, cfg_key, lo, hi in int_rules:
        if field in payload and payload[field] is not None:
            raw = payload[field]
            if isinstance(raw, bool):
                errors.append(f'{field} 必须是整数。')
                continue
            try:
                num = int(raw)
            except (TypeError, ValueError):
                errors.append(f'{field} 必须是整数。')
                continue
            if not (lo <= num <= hi):
                errors.append(f'{field} 必须在 {lo}–{hi} 之间。')
            else:
                updates[cfg_key] = num

    if 'chunk_size' in payload and 'chunk_overlap' in payload:
        cs = updates.get('rag.chunk_size')
        co = updates.get('rag.chunk_overlap')
        if cs is not None and co is not None and co >= cs:
            errors.append('chunk_overlap 必须小于 chunk_size。')

    float_rules = (
        ('relevance_threshold', 'rag.relevance_threshold', 0.0, 1.0),
        ('hybrid_bm25_weight', 'rag.hybrid_bm25_weight', 0.0, 1.0),
    )
    for field, cfg_key, lo, hi in float_rules:
        if field in payload and payload[field] is not None:
            raw = payload[field]
            if isinstance(raw, bool):
                errors.append(f'{field} 必须是数值。')
                continue
            try:
                num = float(raw)
            except (TypeError, ValueError):
                errors.append(f'{field} 必须是数值。')
                continue
            if not (lo <= num <= hi):
                errors.append(f'{field} 必须在 {lo}–{hi} 之间。')
            else:
                updates[cfg_key] = num

    if 'async_embedding' in payload and payload['async_embedding'] is not None:
        updates['rag.enable_async_embedding'] = bool(payload['async_embedding'])
    if 'hybrid_search' in payload and payload['hybrid_search'] is not None:
        updates['rag.enable_hybrid_search'] = bool(payload['hybrid_search'])
    if 'markdown_header_splitter' in payload and payload['markdown_header_splitter'] is not None:
        updates['rag.enable_markdown_header_text_splitter'] = bool(payload['markdown_header_splitter'])

    if 'reranking_engine' in payload and payload['reranking_engine'] is not None:
        re_engine = str(payload['reranking_engine'] or '').strip()
        if re_engine not in VALID_RERANKING_ENGINES:
            errors.append(f'不支持的重排引擎: {re_engine}')
        else:
            updates['rag.reranking_engine'] = re_engine
    if 'reranking_model' in payload and payload['reranking_model'] is not None:
        updates['rag.reranking_model'] = str(payload['reranking_model'] or '').strip()
    if 'external_reranker_url' in payload and payload['external_reranker_url'] is not None:
        rurl = str(payload['external_reranker_url'] or '').strip().rstrip('/')
        if rurl and not (rurl.startswith('http://') or rurl.startswith('https://')):
            errors.append('外部 Reranker URL 必须以 http:// 或 https:// 开头。')
        else:
            updates['rag.external_reranker_url'] = rurl
    if 'external_reranker_api_key' in payload and payload['external_reranker_api_key']:
        updates['rag.external_reranker_api_key'] = str(payload['external_reranker_api_key']).strip()

    return updates, errors


def validate_transcription_patch(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Validate and translate a transcription/recordings settings patch into DB config keys."""
    updates: dict[str, Any] = {}
    errors: list[str] = []

    if 'engine' in payload and payload['engine'] is not None:
        engine = str(payload['engine'] or '').strip()
        if engine not in VALID_STT_ENGINES:
            errors.append(f'不支持的转写引擎: {engine}')
        else:
            updates['audio.stt.engine'] = engine

    if 'model' in payload and payload['model'] is not None:
        updates['audio.stt.model'] = str(payload['model'] or '').strip()

    if 'base_url' in payload and payload['base_url'] is not None:
        url = str(payload['base_url'] or '').strip().rstrip('/')
        if url and not (url.startswith('http://') or url.startswith('https://')):
            errors.append('ASR API Base URL 必须以 http:// 或 https:// 开头。')
        else:
            updates['audio.stt.openai.api_base_url'] = url

    if 'api_key' in payload and payload['api_key']:
        updates['audio.stt.openai.api_key'] = str(payload['api_key']).strip()
    if payload.get('clear_api_key') is True:
        updates['audio.stt.openai.api_key'] = ''

    if 'whisper_model' in payload and payload['whisper_model'] is not None:
        updates['audio.stt.whisper_model'] = str(payload['whisper_model'] or '').strip()

    if 'max_size_mb' in payload and payload['max_size_mb'] is not None:
        try:
            mb = int(payload['max_size_mb'])
        except (TypeError, ValueError):
            errors.append('max_size_mb 必须是整数。')
        else:
            if not (1 <= mb <= 2048):
                errors.append('max_size_mb 必须在 1–2048 之间。')
            else:
                updates['recordings.max_size_mb'] = mb

    if 'max_duration_seconds' in payload and payload['max_duration_seconds'] is not None:
        try:
            sec = int(payload['max_duration_seconds'])
        except (TypeError, ValueError):
            errors.append('max_duration_seconds 必须是整数。')
        else:
            if not (60 <= sec <= 43200):
                errors.append('max_duration_seconds 必须在 60–43200 之间。')
            else:
                updates['recordings.max_duration_seconds'] = sec

    if 'response_format' in payload and payload['response_format'] is not None:
        fmt = str(payload['response_format'] or '').strip()
        if fmt not in VALID_RESPONSE_FORMATS:
            errors.append(f'不支持的转写返回格式: {fmt}')
        else:
            updates['recordings.response_format'] = fmt

    return updates, errors
