"""Admin API for the service dispatch registry (embedding / ASR on-demand models)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from open_webui.models.config import Config
from open_webui.utils import service_dispatch
from open_webui.utils.auth import get_admin_user
from pydantic import BaseModel

router = APIRouter(dependencies=[Depends(get_admin_user)])

EMBEDDING_CONFIG_KEYS = (
    'rag.embedding_engine',
    'rag.embedding_model',
    'rag.openai.api_base_url',
    'rag.openai.api_key',
    'rag.embedding_batch_size',
    'rag.enable_async_embedding',
    'rag.embedding_concurrent_requests',
)


class McpConfigForm(BaseModel):
    url: str | None = None
    token: str | None = None


class ServiceConfigForm(BaseModel):
    id: str | None = None
    name: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    mcp_model: str | None = None
    idle_seconds: int | None = None
    auto_start: bool | None = None


class ServicesConfigForm(BaseModel):
    mcp: McpConfigForm | None = None
    services: list[ServiceConfigForm] | None = None


def validate_url(value: str | None, *, allow_empty: bool = False) -> str:
    url = (value or '').strip().rstrip('/')
    if not url:
        if allow_empty:
            return ''
        raise HTTPException(400, 'URL 不能为空。')
    try:
        parts = urlsplit(url)
    except ValueError:
        raise HTTPException(400, 'URL 格式不正确。') from None
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise HTTPException(400, 'URL 必须以 http:// 或 https:// 开头。')
    return url


def validate_model_name(value: str) -> str:
    name = (value or '').strip()
    if not name:
        return ''
    if len(name) > 64 or any(ch.isspace() for ch in name):
        raise HTTPException(400, 'MCP 模型名不能包含空白且不超过 64 个字符。')
    return name


def validate_idle_seconds(value: int) -> int:
    if value == 0:
        return 0
    if not 30 <= value <= 86400:
        raise HTTPException(400, '空闲回收秒数只能是 0（关闭回收）或 30–86400 秒。')
    return value


def serialize_service(service: dict[str, Any]) -> dict[str, Any]:
    return {
        'id': service['id'],
        'name': service['name'],
        'kind': service['kind'],
        'base_url': service['base_url'],
        'model': service['model'],
        'mcp_model': service['mcp_model'],
        'idle_seconds': service['idle_seconds'],
        'auto_start': service['auto_start'],
        'api_key_configured': bool(service.get('api_key')),
        'api_key_masked': service_dispatch.mask_secret(service.get('api_key')),
    }


async def serialize_config() -> dict[str, Any]:
    config = await service_dispatch.load_dispatch_config(force=True)
    return {
        'mcp': {
            'url': config['mcp_url'],
            'token_configured': bool(config['mcp_token']),
            'token_masked': service_dispatch.mask_secret(config['mcp_token']),
        },
        'services': [serialize_service(item) for item in config['services']],
    }


def apply_service_form(current: dict[str, Any], form: ServiceConfigForm) -> tuple[dict[str, Any], bool]:
    updated = dict(current)
    if form.name is not None and form.name.strip():
        updated['name'] = form.name.strip()[:100]
    if form.base_url is not None:
        updated['base_url'] = validate_url(form.base_url, allow_empty=True)
    api_key_submitted = form.api_key is not None
    if api_key_submitted:
        updated['api_key'] = (form.api_key or '').strip()
    if form.model is not None:
        updated['model'] = form.model.strip()[:200]
    if form.mcp_model is not None:
        updated['mcp_model'] = validate_model_name(form.mcp_model)
    if form.idle_seconds is not None:
        updated['idle_seconds'] = validate_idle_seconds(form.idle_seconds)
    if form.auto_start is not None:
        updated['auto_start'] = bool(form.auto_start)
    # Never let the API rewrite the immutable identity/kind through the generic form.
    updated['id'] = current['id']
    updated['kind'] = current['kind']
    return service_dispatch.sanitize_service(updated, current), api_key_submitted


def build_open_webui_updates(service: dict[str, Any], *, api_key_submitted: bool) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    if service['kind'] == 'embedding':
        if service['base_url']:
            updates['rag.openai.api_base_url'] = service['base_url']
            updates['rag.embedding_engine'] = 'openai'
        if api_key_submitted:
            updates['rag.openai.api_key'] = service['api_key']
        if service['model']:
            updates['rag.embedding_model'] = service['model']
    elif service['kind'] == 'asr':
        if service['base_url']:
            updates['audio.stt.openai.api_base_url'] = service['base_url']
            updates['audio.stt.engine'] = 'openai'
        if api_key_submitted:
            updates['audio.stt.openai.api_key'] = service['api_key']
        if service['model']:
            updates['audio.stt.model'] = service['model']
    return updates


async def rebuild_embedding_state(request: Request) -> None:
    values = await Config.get_many(*EMBEDDING_CONFIG_KEYS)
    from open_webui.retrieval.utils import get_embedding_function

    request.app.state.ef = None
    request.app.state.EMBEDDING_FUNCTION = get_embedding_function(
        values.get('rag.embedding_engine') or 'openai',
        values.get('rag.embedding_model') or '',
        None,
        values.get('rag.openai.api_base_url') or '',
        values.get('rag.openai.api_key') or '',
        values.get('rag.embedding_batch_size') or 1,
        enable_async=values.get('rag.enable_async_embedding', True),
        concurrent_requests=values.get('rag.embedding_concurrent_requests') or 0,
    )


async def write_back_open_webui(request: Request, service: dict[str, Any], *, api_key_submitted: bool) -> list[str]:
    updates = build_open_webui_updates(service, api_key_submitted=api_key_submitted)
    if not updates:
        return []
    await Config.upsert(updates)
    if service['kind'] == 'embedding' and service['base_url']:
        await rebuild_embedding_state(request)
    return sorted(updates)


@router.get('/status')
async def get_services_status():
    return await service_dispatch.get_dispatch_status()


@router.get('/config')
async def get_services_config():
    return await serialize_config()


def merge_bulk_services(
    services: list[dict[str, Any]], forms: list[ServiceConfigForm]
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], dict[str, Any], bool]]]:
    by_id = {item['id']: item for item in services}
    changed: list[tuple[dict[str, Any], dict[str, Any], bool]] = []
    for service_form in forms:
        service_id = (service_form.id or '').strip()
        current = by_id.get(service_id)
        if current is None:
            raise HTTPException(404, f'服务不存在：{service_id or "（缺少 id）"}')
        updated, api_key_submitted = apply_service_form(current, service_form)
        changed.append((current, updated, api_key_submitted))
        by_id[service_id] = updated
    return [by_id[item['id']] for item in services], changed


@router.put('/config')
async def update_services_config(request: Request, form_data: ServicesConfigForm):
    config = await service_dispatch.load_dispatch_config(force=True)
    services, changed = merge_bulk_services([dict(item) for item in config['services']], form_data.services or [])
    updates: dict[str, Any] = {}
    if form_data.mcp is not None:
        if form_data.mcp.url is not None:
            updates[service_dispatch.MCP_URL_KEY] = validate_url(form_data.mcp.url, allow_empty=True)
        if form_data.mcp.token is not None:
            updates[service_dispatch.MCP_TOKEN_KEY] = form_data.mcp.token.strip()

    applied: dict[str, list[str]] = {}
    for current, updated, api_key_submitted in changed:
        if updated != current:
            keys = await write_back_open_webui(request, updated, api_key_submitted=api_key_submitted)
            if keys:
                applied[updated['id']] = keys

    updates[service_dispatch.REGISTRY_KEY] = services
    await Config.upsert(updates)
    service_dispatch.invalidate_cache()

    mcp_sync: list[dict[str, Any]] = []
    for current, updated, _ in changed:
        if updated['idle_seconds'] != current['idle_seconds']:
            result = await service_dispatch.configure_model_idle(updated, updated['idle_seconds'])
            mcp_sync.append({'service_id': updated['id'], 'idle_seconds': updated['idle_seconds'], **result})

    payload = await serialize_config()
    payload['applied'] = applied
    payload['mcp_sync'] = mcp_sync
    return payload


@router.put('/{service_id}/config')
async def update_service_config(request: Request, service_id: str, form_data: ServiceConfigForm):
    config = await service_dispatch.load_dispatch_config(force=True)
    services = [dict(item) for item in config['services']]
    current = service_dispatch.find_service(config, service_id)
    if current is None:
        raise HTTPException(404, '服务不存在。')
    updated, api_key_submitted = apply_service_form(current, form_data)
    for index, item in enumerate(services):
        if item['id'] == service_id:
            services[index] = updated
            break

    applied: list[str] = []
    if updated != current:
        applied = await write_back_open_webui(request, updated, api_key_submitted=api_key_submitted)

    await Config.upsert({service_dispatch.REGISTRY_KEY: services})
    service_dispatch.invalidate_cache()

    mcp_sync = None
    if updated['idle_seconds'] != current['idle_seconds']:
        mcp_sync = {
            'service_id': updated['id'],
            'idle_seconds': updated['idle_seconds'],
            **(await service_dispatch.configure_model_idle(updated, updated['idle_seconds'])),
        }
    return {
        'service': serialize_service(updated),
        'applied': applied,
        'mcp_sync': mcp_sync,
    }


@router.post('/{service_id}/start')
async def start_service(service_id: str):
    return await service_dispatch.control_service(service_id, 'start')


@router.post('/{service_id}/stop')
async def stop_service(service_id: str):
    return await service_dispatch.control_service(service_id, 'stop')


@router.post('/{service_id}/restart')
async def restart_service(service_id: str):
    return await service_dispatch.control_service(service_id, 'restart')
