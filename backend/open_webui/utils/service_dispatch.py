"""On-demand service dispatch for OpenAI-compatible embedding / ASR endpoints.

A service entry pairs an OpenAI-compatible endpoint (``base_url`` / ``api_key`` /
``model``) with the model name a control-plane MCP server understands
(``mcp_model``).  The MCP server (magpie hub → golden) exposes
``models_status`` / ``model_status`` / ``model_start`` / ``model_stop`` /
``model_restart`` / ``model_configure``.

This module holds the registry/config loading, a small stateless Streamable
HTTP MCP client, status normalisation, manual actions and the lightweight
``ensure_ready`` hook used by the embedding and STT request paths.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from fastapi import HTTPException
from open_webui.models.config import Config

log = logging.getLogger(__name__)

MCP_URL_KEY = 'services.mcp.url'
MCP_TOKEN_KEY = 'services.mcp.token'
REGISTRY_KEY = 'services.registry'
START_TIMEOUT_KEY = 'services.start_timeout_seconds'

DEFAULT_MCP_URL = 'http://192.168.31.60:3425/mcp/magpie/hub'
DEFAULT_START_TIMEOUT = 90
MAX_START_TIMEOUT = 600

CONFIG_CACHE_TTL = 10.0
STATUS_CACHE_TTL = 2.0
READY_CACHE_TTL = 30.0
STATUS_TOOL_TIMEOUT = 10.0
ACTION_TIMEOUT = 130.0
PROBE_TIMEOUT = 2.5
POLL_INTERVAL = 2.0

READY_STATES = {'ready', 'running', 'online', 'loaded'}
STARTING_STATES = {'starting', 'loading', 'warming', 'pulling'}
OFFLINE_STATES = {'offline', 'stopped', 'unloaded', 'idle', 'sleeping'}

ACTION_TOOLS = {
    'start': 'model_start',
    'stop': 'model_stop',
    'restart': 'model_restart',
}

_TOOL_BASES = ('models_status', 'model_status', 'model_start', 'model_stop', 'model_restart', 'model_configure')

# Registry v2 holds lifecycle fields only. Endpoint, credential and model come
# from the instance assignment (provider connection) or, while a purpose is
# still on its old configuration, from the legacy rag.* / audio.stt.* keys.
DEFAULT_SERVICES: tuple[dict[str, Any], ...] = (
    {
        'id': 'embedding',
        'name': 'Embedding 服务',
        'kind': 'embedding',
        'mcp_model': 'embedding',
        'idle_seconds': 3600,
        'auto_start': True,
    },
    {
        'id': 'asr',
        'name': '语音转写服务',
        'kind': 'asr',
        'mcp_model': 'asr',
        'idle_seconds': 180,
        'auto_start': True,
    },
)
SERVICE_KINDS = ('embedding', 'asr')
# Fixed mapping service kind -> instance purpose.
SERVICE_PURPOSES = {'embedding': 'embedding', 'asr': 'transcription'}
# Fields that older registries stored. They are read as a legacy fallback and
# are never written back.
LEGACY_FIELDS = ('base_url', 'api_key', 'model')


class McpError(Exception):
    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.status = status


class McpTimeout(McpError):
    pass


def default_services() -> list[dict[str, Any]]:
    return [dict(item) for item in DEFAULT_SERVICES]


def normalize_base_url(url: str | None) -> str:
    value = (url or '').strip().rstrip('/')
    if not value:
        return ''
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip('/'), parts.query, ''))


def _as_int(value: Any, default: int | None = None) -> int | None:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def sanitize_service(entry: dict[str, Any], fallback: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(fallback or {})
    service = {**base, **entry}
    kind = service.get('kind')
    if kind not in SERVICE_KINDS:
        kind = base.get('kind', 'embedding')
    idle_seconds = _as_int(service.get('idle_seconds'), base.get('idle_seconds', 0)) or 0
    return {
        'id': str(service.get('id') or '').strip(),
        'name': str(service.get('name') or service.get('id') or '').strip()[:100],
        'kind': kind,
        'mcp_model': str(service.get('mcp_model') or '').strip()[:64],
        'idle_seconds': idle_seconds,
        'auto_start': bool(service.get('auto_start', True)),
    }


def _stored_by_id(raw: Any) -> dict[str, dict[str, Any]]:
    stored = raw if isinstance(raw, list) else []
    by_id: dict[str, dict[str, Any]] = {}
    for item in stored:
        if not isinstance(item, dict):
            continue
        service_id = str(item.get('id') or '').strip()
        if service_id and service_id not in by_id:
            by_id[service_id] = item
    return by_id


def merge_registry(raw: Any) -> list[dict[str, Any]]:
    by_id = _stored_by_id(raw)
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for default in default_services():
        override = by_id.get(default['id'])
        merged.append(sanitize_service({**default, **override, 'id': default['id']} if override else default, default))
        seen.add(default['id'])
    for service_id, item in by_id.items():
        if service_id in seen:
            continue
        merged.append(sanitize_service({**item, 'id': service_id}))
    return merged


def registry_legacy(raw: Any) -> dict[str, dict[str, str]]:
    """Legacy registry entries (old format with base_url/api_key/model), if any."""
    legacy: dict[str, dict[str, str]] = {}
    for service_id, item in _stored_by_id(raw).items():
        if not any(field in item for field in LEGACY_FIELDS):
            continue
        legacy[service_id] = {
            'base_url': str(item.get('base_url') or '').strip(),
            'api_key': str(item.get('api_key') or ''),
            'model': str(item.get('model') or '').strip()[:200],
        }
    return legacy


def mask_secret(value: str | None) -> str:
    value = value or ''
    if not value:
        return ''
    if len(value) <= 4:
        return '****'
    return f'****{value[-4:]}'


# ---------------------------------------------------------------------------
# Stateless Streamable HTTP MCP client
# ---------------------------------------------------------------------------

_tool_cache: dict[str, dict[str, str]] = {}


def clear_tool_cache(url: str | None = None) -> None:
    if url is None:
        _tool_cache.clear()
    else:
        _tool_cache.pop(url, None)


class MCPHub:
    """Minimal JSON-RPC client for a stateless Streamable HTTP MCP endpoint."""

    def __init__(self, url: str, token: str):
        self.url = (url or '').strip()
        self.token = (token or '').strip()

    @staticmethod
    def _decode_response(status: int, content_type: str, raw: str) -> Any:
        if status in (401, 403):
            raise McpError('MCP 鉴权失败，请检查访问令牌。', status=status)
        if not 200 <= status < 300:
            raise McpError(f'MCP 服务返回 HTTP {status}。', status=status)

        message: Any = None
        if 'text/event-stream' in content_type:
            message = MCPHub._decode_sse(raw)
        else:
            try:
                message = json.loads(raw)
            except ValueError:
                raise McpError('MCP 服务返回了非法 JSON。') from None

        if isinstance(message, list):
            message = next(
                (item for item in message if isinstance(item, dict) and ('result' in item or 'error' in item)),
                None,
            )
        if not isinstance(message, dict):
            raise McpError('MCP 服务返回了非法响应。')
        if message.get('error'):
            error = message['error']
            text = error.get('message') if isinstance(error, dict) else str(error)
            raise McpError(str(text or 'MCP 工具调用失败。')[:300])
        return message.get('result')

    @staticmethod
    def _decode_sse(raw: str) -> Any:
        message: Any = None
        for line in raw.splitlines():
            if not line.startswith('data:'):
                continue
            chunk = line[5:].strip()
            if not chunk:
                continue
            try:
                candidate = json.loads(chunk)
            except ValueError:
                continue
            if isinstance(candidate, dict) and ('result' in candidate or 'error' in candidate):
                message = candidate
        return message

    async def _post_jsonrpc(self, method: str, params: dict[str, Any], *, timeout: float) -> Any:
        payload = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}
        headers = {
            'Authorization': f'Bearer {self.token}',
            'Content-Type': 'application/json',
            'Accept': 'application/json, text/event-stream',
        }
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout),
                trust_env=False,
            ) as session:
                async with session.post(self.url, json=payload, headers=headers, allow_redirects=False) as response:
                    status = response.status
                    content_type = response.headers.get('Content-Type', '')
                    raw = await response.text()
        except TimeoutError:
            raise McpTimeout(f'MCP 请求超时（{int(timeout)} 秒）') from None
        except aiohttp.ClientError as exc:
            raise McpError(f'MCP 服务不可达（{type(exc).__name__}）') from None
        return self._decode_response(status, content_type, raw)

    async def _resolve_tool(self, base_name: str, *, timeout: float) -> str:
        cached = _tool_cache.get(self.url)
        if cached and base_name in cached:
            return cached[base_name]
        mapping = dict(cached or {})
        try:
            result = await self._post_jsonrpc('tools/list', {}, timeout=min(timeout, 10.0))
        except McpError:
            return base_name
        tools = result.get('tools') if isinstance(result, dict) else None
        if isinstance(tools, list):
            names = [tool.get('name') for tool in tools if isinstance(tool, dict) and isinstance(tool.get('name'), str)]
            for base in _TOOL_BASES:
                match = next((name for name in names if name == base), None) or next(
                    (name for name in names if name.endswith(f'__{base}')), None
                )
                if match:
                    mapping[base] = match
        mapping.setdefault(base_name, base_name)
        _tool_cache[self.url] = mapping
        return mapping[base_name]

    @staticmethod
    def _parse_result(result: Any) -> Any:
        if not isinstance(result, dict):
            return result
        content = result.get('content') or []
        texts = [
            item.get('text', '')
            for item in content
            if isinstance(item, dict) and item.get('type') == 'text' and isinstance(item.get('text'), str)
        ]
        if result.get('isError'):
            raise McpError((texts[0] if texts else 'MCP 工具返回错误。')[:300])
        structured = result.get('structuredContent')
        if structured is not None:
            if isinstance(structured, dict) and set(structured) == {'result'}:
                return structured['result']
            return structured
        if texts:
            try:
                return json.loads(texts[0])
            except ValueError:
                return texts[0]
        return {}

    async def call_tool(
        self, base_name: str, arguments: dict[str, Any], *, timeout: float = STATUS_TOOL_TIMEOUT
    ) -> Any:
        tool = await self._resolve_tool(base_name, timeout=timeout)
        try:
            result = await self._post_jsonrpc('tools/call', {'name': tool, 'arguments': arguments}, timeout=timeout)
        except McpError as exc:
            if 'unknown tool' in exc.message.lower():
                clear_tool_cache(self.url)
                tool = await self._resolve_tool(base_name, timeout=timeout)
                result = await self._post_jsonrpc('tools/call', {'name': tool, 'arguments': arguments}, timeout=timeout)
            else:
                raise
        return self._parse_result(result)


# ---------------------------------------------------------------------------
# Registry / config
# ---------------------------------------------------------------------------

_config_cache: dict[str, Any] = {'at': 0.0, 'value': None}
_resolved_cache: dict[str, Any] = {'at': 0.0, 'value': None}
_status_cache: dict[str, Any] = {'at': 0.0, 'value': None}
_ready_until: dict[str, float] = {}
_start_locks: dict[str, asyncio.Lock] = {}


def invalidate_cache(*, ready: bool = True, status: bool = True) -> None:
    _config_cache['at'] = 0.0
    _config_cache['value'] = None
    _resolved_cache['at'] = 0.0
    _resolved_cache['value'] = None
    if ready:
        _ready_until.clear()
    if status:
        _status_cache['value'] = None
        _status_cache['at'] = 0.0


def invalidate_ready(service_id: str | None = None) -> None:
    if service_id is None:
        _ready_until.clear()
    else:
        _ready_until.pop(service_id, None)


async def load_dispatch_config(*, force: bool = False) -> dict[str, Any]:
    now = time.monotonic()
    cached = _config_cache['value']
    if not force and cached is not None and now - _config_cache['at'] < CONFIG_CACHE_TTL:
        return cached
    values = await Config.get_many(MCP_URL_KEY, MCP_TOKEN_KEY, REGISTRY_KEY, START_TIMEOUT_KEY)
    mcp_url = (
        str(values.get(MCP_URL_KEY) or '').strip()
        or os.getenv('SERVICE_DISPATCH_MCP_URL', '').strip()
        or DEFAULT_MCP_URL
    )
    mcp_token = str(values.get(MCP_TOKEN_KEY) or '').strip() or os.getenv('SERVICE_DISPATCH_MCP_TOKEN', '').strip()
    timeout = _as_int(values.get(START_TIMEOUT_KEY), DEFAULT_START_TIMEOUT) or DEFAULT_START_TIMEOUT
    timeout = max(1, min(int(timeout), MAX_START_TIMEOUT))
    raw_registry = values.get(REGISTRY_KEY)
    config = {
        'mcp_url': mcp_url,
        'mcp_token': mcp_token,
        'services': merge_registry(raw_registry),
        'legacy': registry_legacy(raw_registry),
        'start_timeout': timeout,
    }
    _config_cache.update(at=now, value=config)
    return config


def _legacy_key(kind: str, field: str) -> str:
    if kind == 'embedding':
        keys = {
            'base_url': 'rag.openai.api_base_url',
            'api_key': 'rag.openai.api_key',
            'model': 'rag.embedding_model',
        }
        return keys.get(field, '')
    return {
        'base_url': 'audio.stt.openai.api_base_url',
        'api_key': 'audio.stt.openai.api_key',
        'model': 'audio.stt.model',
    }.get(field, '')


async def _resolve_service_endpoint(service: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Where a dispatched service currently lives.

    Priority: an instance assignment to a provider connection (the unified
    path); otherwise the legacy registry entry fields; otherwise the legacy
    rag.* / audio.stt.* keys. Never returns a credential to callers that
    serialise this payload — routers mask or drop it.
    """
    kind = service.get('kind')
    purpose = SERVICE_PURPOSES.get(kind)
    legacy = (config.get('legacy') or {}).get(service.get('id')) or {}
    empty = {
        'source': 'unconfigured',
        'base_url': '',
        'endpoint': '',
        'model': '',
        'upstream_model': '',
        'api_key': '',
        'connection_id': '',
        'connection_name': '',
        'adapter': '',
        'ready': False,
        'error': None,
    }
    if purpose:
        from open_webui.utils import media_assignment

        try:
            state = await media_assignment.assignment_state(purpose)
        except Exception:
            state = None
        if state and state.get('mode') == 'provider':
            try:
                from open_webui.utils.media_assignment import resolve_media_target

                target = await resolve_media_target(purpose, None)
                return {
                    'source': 'provider',
                    'base_url': target.base_url or '',
                    'endpoint': target.endpoint or '',
                    'model': target.upstream_model or target.model or '',
                    'upstream_model': target.upstream_model or target.model or '',
                    'api_key': target.api_key or '',
                    'connection_id': target.connection_id or '',
                    'connection_name': state.get('connection_name') or '',
                    'adapter': target.adapter or '',
                    'ready': bool(state.get('ready', True)),
                    'error': None,
                }
            except HTTPException as exc:
                return {
                    **empty,
                    'source': 'provider',
                    'model': state.get('model') or '',
                    'connection_id': state.get('connection_id') or '',
                    'connection_name': state.get('connection_name') or '',
                    'error': exc.detail if isinstance(exc.detail, str) else str(exc.detail),
                }
    base = legacy.get('base_url') or ''
    api_key = legacy.get('api_key') or ''
    model = legacy.get('model') or ''
    if not base:
        base = (await Config.get(_legacy_key(kind, 'base_url'))) or ''
    if not api_key:
        api_key = (await Config.get(_legacy_key(kind, 'api_key'))) or ''
    if not model:
        model = (await Config.get(_legacy_key(kind, 'model'))) or ''
    base = normalize_base_url(base)
    source = 'legacy' if base or model else 'unconfigured'
    return {
        **empty,
        'source': source,
        'base_url': base,
        'model': model,
        'upstream_model': model,
        'api_key': api_key,
        'ready': bool(base),
    }


async def resolved_endpoints(config: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    config = config or await load_dispatch_config()
    now = time.monotonic()
    if _resolved_cache['value'] is not None and now - _resolved_cache['at'] < CONFIG_CACHE_TTL:
        return _resolved_cache['value']
    result: dict[str, dict[str, Any]] = {}
    for item in config['services']:
        result[item['id']] = await _resolve_service_endpoint(item, config)
    _resolved_cache.update(at=time.monotonic(), value=result)
    return result


def public_provided_by(info: dict[str, Any]) -> dict[str, Any]:
    """Safe subset of a resolved endpoint for API responses."""
    return {
        'source': info.get('source') or 'unconfigured',
        'connection_id': info.get('connection_id') or '',
        'connection_name': info.get('connection_name') or '',
        'model': info.get('upstream_model') or info.get('model') or '',
        'adapter': info.get('adapter') or '',
        'ready': bool(info.get('ready')),
    }


def find_service(config: dict[str, Any], service_id: str) -> dict[str, Any] | None:
    return next((item for item in config['services'] if item['id'] == service_id), None)


def mcp_configured(config: dict[str, Any]) -> bool:
    return bool(config.get('mcp_url') and config.get('mcp_token'))


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def normalize_model_status(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw:
        return None
    state = str(raw.get('state') or 'unknown').strip().lower() or 'unknown'
    if 'loaded' in raw:
        loaded = bool(raw.get('loaded'))
    else:
        loaded = state in READY_STATES
    ready = loaded and state not in OFFLINE_STATES and state not in STARTING_STATES and state != 'stopping'
    active = _as_int(raw.get('active'), 0) or 0
    pending = _as_int(raw.get('pending'), 0) or 0
    return {
        'mcp_state': state,
        'loaded': loaded,
        'ready': ready,
        'active': active,
        'pending': pending,
        'pid': _as_int(raw.get('pid')),
        'ram_mib': _as_float(raw.get('ram_mib')),
        'model': raw.get('model') if isinstance(raw.get('model'), str) else None,
        'idle_seconds': _as_int(raw.get('idle_seconds')),
        'idle_remaining_seconds': _as_int(raw.get('idle_remaining_seconds')),
    }


async def probe_endpoint(base_url: str, api_key: str) -> dict[str, Any]:
    base = (base_url or '').strip().rstrip('/')
    if not base:
        return {'reachable': False, 'status_code': None, 'error': 'base_url 未配置'}
    headers = {'Authorization': f'Bearer {api_key}'} if api_key else {}
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT),
            trust_env=False,
        ) as session:
            async with session.get(f'{base}/models', headers=headers, allow_redirects=False) as response:
                status = response.status
                return {
                    'reachable': True,
                    'status_code': status,
                    'error': None if status < 500 else f'HTTP {status}',
                }
    except TimeoutError:
        return {'reachable': False, 'status_code': None, 'error': 'timeout'}
    except aiohttp.ClientError as exc:
        return {'reachable': False, 'status_code': None, 'error': type(exc).__name__}


async def get_dispatch_status(*, force: bool = False) -> dict[str, Any]:
    now = time.monotonic()
    if not force and _status_cache['value'] is not None and now - _status_cache['at'] < STATUS_CACHE_TTL:
        return _status_cache['value']

    config = await load_dispatch_config()
    mcp: dict[str, Any] = {
        'configured': mcp_configured(config),
        'reachable': False,
        'error': None,
    }
    raw_status: dict[str, Any] = {}
    if mcp['configured']:
        hub = MCPHub(config['mcp_url'], config['mcp_token'])
        try:
            data = await hub.call_tool('models_status', {}, timeout=STATUS_TOOL_TIMEOUT)
            if isinstance(data, dict):
                raw_status = data
            mcp['reachable'] = True
        except McpError as exc:
            mcp['error'] = exc.message

    endpoints = await resolved_endpoints(config)
    resolved_list = [endpoints.get(item['id']) or {} for item in config['services']]
    probes = await asyncio.gather(
        *(probe_endpoint(info.get('base_url', ''), info.get('api_key', '')) for info in resolved_list)
    )
    services: list[dict[str, Any]] = []
    for item, info, probe in zip(config['services'], resolved_list, probes):
        raw = raw_status.get(item['mcp_model']) if raw_status else None
        entry = {
            'id': item['id'],
            'name': item['name'],
            'kind': item['kind'],
            'base_url': info.get('base_url', ''),
            'model': info.get('model', ''),
            'mcp_model': item['mcp_model'],
            'idle_seconds': item['idle_seconds'],
            'auto_start': item['auto_start'],
            'provided_by': public_provided_by(info),
            'status': normalize_model_status(raw),
            'endpoint': probe,
        }
        if info.get('error'):
            entry['resolution_error'] = info['error']
        services.append(entry)
    result = {'mcp': mcp, 'services': services}
    _status_cache.update(at=time.monotonic(), value=result)
    return result


# ---------------------------------------------------------------------------
# Manual control
# ---------------------------------------------------------------------------


def _looks_busy(message: str) -> bool:
    lowered = (message or '').lower()
    return any(token in lowered for token in ('忙', 'busy', 'active request', 'in use', 'in_use'))


async def control_service(service_id: str, action: str) -> dict[str, Any]:
    if action not in ACTION_TOOLS:
        raise HTTPException(400, '不支持的操作。')
    config = await load_dispatch_config()
    service = find_service(config, service_id)
    if not service:
        raise HTTPException(404, '服务不存在。')
    if not mcp_configured(config):
        raise HTTPException(503, 'MCP 调度服务未配置，请先在「服务调度」页填写 MCP 地址与访问令牌。')
    hub = MCPHub(config['mcp_url'], config['mcp_token'])
    try:
        data = await hub.call_tool(ACTION_TOOLS[action], {'model': service['mcp_model']}, timeout=ACTION_TIMEOUT)
    except McpTimeout as exc:
        raise HTTPException(504, f'{service["name"]} 操作超时：{exc.message}') from None
    except McpError as exc:
        if _looks_busy(exc.message):
            raise HTTPException(409, exc.message) from None
        raise HTTPException(502, exc.message) from None
    invalidate_ready(service['id'])
    _status_cache['value'] = None
    _status_cache['at'] = 0.0
    status = normalize_model_status(data) if isinstance(data, dict) and 'state' in data else None
    return {'service_id': service['id'], 'action': action, 'status': status}


async def configure_model_idle(service: dict[str, Any], idle_seconds: int) -> dict[str, Any]:
    config = await load_dispatch_config()
    if not service.get('mcp_model') or not mcp_configured(config):
        return {'applied': False, 'error': None}
    hub = MCPHub(config['mcp_url'], config['mcp_token'])
    try:
        await hub.call_tool(
            'model_configure',
            {'model': service['mcp_model'], 'idle_seconds': idle_seconds},
            timeout=STATUS_TOOL_TIMEOUT,
        )
        return {'applied': True, 'error': None}
    except McpError as exc:
        return {'applied': False, 'error': exc.message}


# ---------------------------------------------------------------------------
# On-demand auto start
# ---------------------------------------------------------------------------


def _mark_ready(service_id: str) -> None:
    _ready_until[service_id] = time.monotonic() + READY_CACHE_TTL


async def _match_service(config: dict[str, Any], kind: str, base_url: str | None) -> dict[str, Any] | None:
    target = normalize_base_url(base_url)
    endpoints = await resolved_endpoints(config)
    legacy = config.get('legacy') or {}
    for item in config['services']:
        if item['kind'] != kind or not item.get('auto_start') or not item.get('mcp_model'):
            continue
        if not target:
            return item
        info = endpoints.get(item['id']) or {}
        candidates = {normalize_base_url(info.get('base_url'))}
        legacy_base = normalize_base_url((legacy.get(item['id']) or {}).get('base_url'))
        if legacy_base:
            candidates.add(legacy_base)
        candidates.discard('')
        if not candidates:
            # Registry v2 has no endpoint and no legacy fallback is configured:
            # the kind is the only identity left, so the request matches it.
            return item
        if target in candidates:
            return item
    return None


async def _start_model(hub: MCPHub, service: dict[str, Any]) -> str:
    """Ask the MCP hub to start a model; returns ``ready``, ``pending`` or ``degrade``."""
    try:
        started = await hub.call_tool('model_start', {'model': service['mcp_model']}, timeout=ACTION_TIMEOUT)
    except McpTimeout:
        return 'pending'
    except McpError as exc:
        if exc.status in (401, 403):
            log.warning('service dispatch: MCP auth failed while starting %s: %s', service['id'], exc.message)
            return 'degrade'
        raise HTTPException(503, f'{service["name"]} 启动失败：{exc.message}') from None
    started_status = normalize_model_status(started)
    return 'ready' if started_status and started_status['ready'] else 'pending'


async def _wait_ready(hub: MCPHub, service: dict[str, Any], deadline: float) -> bool:
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL_INTERVAL)
        try:
            raw = await hub.call_tool('model_status', {'model': service['mcp_model']}, timeout=STATUS_TOOL_TIMEOUT)
        except McpError:
            continue
        status = normalize_model_status(raw)
        if status and status['ready']:
            return True
    return False


async def _ensure_locked(config: dict[str, Any], service: dict[str, Any]) -> None:
    service_id = service['id']
    hub = MCPHub(config['mcp_url'], config['mcp_token'])
    try:
        raw = await hub.call_tool('model_status', {'model': service['mcp_model']}, timeout=STATUS_TOOL_TIMEOUT)
    except McpError as exc:
        log.warning('service dispatch: status probe failed for %s: %s', service_id, exc.message)
        return

    status = normalize_model_status(raw)
    if status and status['ready']:
        _mark_ready(service_id)
        return

    deadline = time.monotonic() + config['start_timeout']
    state = status['mcp_state'] if status else 'unknown'
    if state not in STARTING_STATES:
        outcome = await _start_model(hub, service)
        if outcome == 'ready':
            _mark_ready(service_id)
            return
        if outcome == 'degrade':
            return

    if await _wait_ready(hub, service, deadline):
        _mark_ready(service_id)
        return

    raise HTTPException(
        504,
        f'{service["name"]} 启动超时（等待 {config["start_timeout"]} 秒仍未就绪），'
        '请稍后重试或在 管理 → 设置 → 服务调度 查看状态。',
    )


async def ensure_ready(kind: str, *, base_url: str | None = None, force: bool = False) -> None:
    """Make sure the registered service for ``kind`` is loaded before a request.

    Hot path: one dict lookup when a recent probe marked the service ready.  On a
    cache miss it asks the MCP hub; only an offline/休眠 model triggers
    ``model_start`` (deduplicated per service) and a poll up to
    ``services.start_timeout_seconds``.  If the MCP hub is not configured or is
    unreachable the request is allowed through unchanged — the Windows
    endpoints also lazy-load on their own.
    """

    try:
        config = await load_dispatch_config()
    except Exception:  # pragma: no cover - defensive: never break the request path
        log.exception('service dispatch: failed to load config')
        return
    if not mcp_configured(config):
        return

    service = await _match_service(config, kind, base_url)
    if service is None:
        return

    service_id = service['id']
    if not force and _ready_until.get(service_id, 0.0) > time.monotonic():
        return

    lock = _start_locks.setdefault(service_id, asyncio.Lock())
    async with lock:
        if not force and _ready_until.get(service_id, 0.0) > time.monotonic():
            return
        await _ensure_locked(config, service)
