"""Provider connection catalog and user-scoped connections."""

import re
import time
import uuid
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from open_webui.internal.db import get_async_session
from open_webui.models.access_grants import AccessGrant, AccessGrants
from open_webui.models.provider_connections import (
    ProviderConnection,
    ProviderConnectionCreate,
    ProviderConnectionUpdate,
    new_provider_connection,
)
from open_webui.utils.auth import get_admin_user, get_verified_user
from open_webui.utils.provider_capabilities import ADAPTERS, INSTANCE_PURPOSES, provider_family, validate_model_uses
from open_webui.utils.media_assignment import (
    EMBEDDING,
    MIGRATION_RETIRED,
    PURPOSE_ORDER,
    apply_assignment,
    assignment_candidates,
    assignment_state,
    revert_assignment,
)
from open_webui.utils.provider_errors import (
    ACTION_INSPECT_CONNECTION,
    CONNECTION,
    REASON_INVALID_PARAMETERS,
    STAGE_REACHABILITY,
    ProviderRequestError,
    build_error,
    error_from_exception,
    is_provider_error,
    provider_error_response,
)
from open_webui.utils.provider_http import probe_provider_endpoint, validate_provider_url
from open_webui.utils.provider_media import (
    MEDIA_PURPOSES,
    resolve_service,
    validate_service_config,
)
from open_webui.utils.provider_registry import (
    GROUPS,
    SERVICE_CONTRACT_VERSION,
    require_supported_template,
    resolve_template,
)
from open_webui.utils.providers import (
    PROVIDER_CATALOG,
    can_access_connection,
    catalog_error,
    catalog_fingerprint,
    catalog_snapshot,
    catalog_status,
    connection_models,
    discover_connection_models,
    encrypt_credential,
    initialize_model_catalog,
    instance_purpose_connection_ok,
    legacy_model_access,
    public_connection,
    refresh_connection_catalog,
    registry_migrated,
    require_connection_access,
    resolved_services,
    seed_connection_models,
    visible_catalog_statuses,
    write_snapshot,
)
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

_BAILIAN_REGIONS = {'cn-beijing', 'ap-southeast-1', 'cn-hongkong', 'eu-central-1', 'us-east-1', 'ap-northeast-1'}
_BAILIAN_WORKSPACE_LABEL = re.compile(r'^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$')

# The purposes a connection can serve. `chat` keeps its legacy meaning; the
# three media purposes are configured one by one.
CONFIGURED_PURPOSES = ('chat', *MEDIA_PURPOSES)

router = APIRouter()


# Headers that would let a stored config override auth or the request target.
_FORBIDDEN_CUSTOM_HEADERS = {'host', 'content-length', 'transfer-encoding', 'connection'}


def _validate_custom_headers(config: dict) -> None:
    """Validate user-supplied outbound headers.

    The request builder already consumes config.custom_headers, so the write
    path must accept it; but it is a place where a user could try to override
    authentication or the request host, so the keys and values are bounded.
    """
    headers = config.get('custom_headers') or config.get('headers')
    if headers is None:
        return
    if not isinstance(headers, dict):
        raise HTTPException(400, 'custom_headers must be an object of string values')
    if len(headers) > 32:
        raise HTTPException(400, 'custom_headers allows at most 32 entries')
    for name, value in headers.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise HTTPException(400, 'custom_headers must map strings to strings')
        if not name or len(name) > 128 or len(value) > 1024:
            raise HTTPException(400, 'custom_headers name or value is too long')
        if any(ch in name for ch in '\r\n') or any(ch in value for ch in '\r\n'):
            raise HTTPException(400, 'custom_headers must not contain newlines')
        lowered = name.strip().lower()
        if lowered in _FORBIDDEN_CUSTOM_HEADERS or lowered == 'authorization':
            raise HTTPException(400, f'custom_headers may not override {name}')


def _template_for(form: ProviderConnectionCreate) -> dict:
    """Resolve the provider template of a create request.

    A template this release cannot talk to is refused outright; the platform
    never falls back to the OpenAI protocol for it. The template named by the
    client wins over the legacy field, so a client that only sends
    `provider_id=custom` cannot erase the MiniMax template it picked.
    """
    try:
        template = resolve_template(form.provider_template, form.provider_id)
        template = require_supported_template(template['id'])
    except ProviderRequestError as exc:
        raise HTTPException(400, exc.detail) from None
    if form.protocol and form.protocol != template['protocol']:
        raise HTTPException(400, f'{template["name"]} uses the {template["protocol"]} protocol')
    return template


def _service_context(template: dict, config: dict, auth_type: str):
    """A connection-shaped view of a connection that is not saved yet.

    The service declarations of a template must be validated before the
    connection exists; this gives the validators the same view they will get
    once the row is written.
    """
    return SimpleNamespace(
        id='',
        provider_id=template['id'],
        provider_template=template['id'],
        auth_type=auth_type,
        config=config or {},
        models=[],
    )


def _validate_services(template: dict, config: dict, auth_type: str) -> dict:
    """Validate the `services` block of a connection configuration."""
    services = config.get('services')
    if services is None:
        return {}
    if not isinstance(services, dict):
        raise HTTPException(400, '服务配置必须是对象')
    unknown = set(services) - set(CONFIGURED_PURPOSES)
    if unknown:
        raise HTTPException(400, 'Unsupported provider service field')
    context = _service_context(template, config, auth_type)
    cleaned = {}
    for purpose, block in services.items():
        cleaned[purpose] = validate_service_config(context, purpose, block)
    return cleaned


def _validate_form(form: ProviderConnectionCreate, user):
    template = _template_for(form)
    if form.visibility == 'shared' and user.role != 'admin':
        raise HTTPException(403, 'Only administrators can create shared provider connections')
    if template['id'] in ('chatgpt', 'kimi'):
        raise HTTPException(400, f'Connect {template["id"]} through its OAuth sign-in flow')
    elif form.auth_type != 'api_key':
        raise HTTPException(400, 'This provider requires an API key')
    elif not form.api_key:
        raise HTTPException(400, 'An API key is required')
    config = dict(form.config or {})
    allowed = {
        'base_url', 'region', 'workspace_id', 'model_ids', 'api_type', 'services',
        'custom_headers', 'headers',
    }
    if set(config) - allowed:
        raise HTTPException(400, 'Unsupported provider configuration field')
    _validate_custom_headers(config)
    for key in ('region', 'workspace_id', 'api_type'):
        if key in config and (not isinstance(config[key], str) or len(config[key]) > 128):
            raise HTTPException(400, f'{key} must be a string no longer than 128 characters')
    if template['id'] == 'custom' and config.get('api_type', 'openai') not in ('openai', 'responses'):
        raise HTTPException(400, 'Custom API type must be openai or responses')
    if config.get('base_url'):
        try:
            validate_provider_url(config['base_url'])
        except ValueError:
            raise HTTPException(400, 'Provider URL must be a valid HTTP(S) endpoint') from None
    model_ids = config.get('model_ids', [])
    if (
        not isinstance(model_ids, list)
        or len(model_ids) > 500
        or any(not isinstance(x, str) or not x or len(x) > 256 for x in model_ids)
    ):
        raise HTTPException(400, 'model_ids must be a list of at most 500 non-empty strings')
    if template['id'] == 'custom' and not config.get('base_url'):
        raise HTTPException(400, 'A base URL is required for custom providers')
    _validate_bailian_config(template['id'], config)
    services = _validate_services(template, config, form.auth_type)
    if services:
        config['services'] = services
    return config


def _validate_bailian_config(provider_id, config):
    if provider_id != 'bailian':
        return
    region = config.get('region') or 'cn-beijing'
    if region not in _BAILIAN_REGIONS:
        raise HTTPException(400, 'Unsupported Bailian region')
    workspace = config.get('workspace_id')
    if workspace and (not isinstance(workspace, str) or not _BAILIAN_WORKSPACE_LABEL.fullmatch(workspace)):
        raise HTTPException(400, 'Invalid Bailian workspace ID')
    if region in {'eu-central-1', 'us-east-1', 'ap-northeast-1'} and not workspace and not config.get('base_url'):
        raise HTTPException(400, 'Bailian requires a workspace ID for this region')


def _drop_redundant_legacy_models(connection):
    """Clear the legacy model column only when the curated whitelist is authoritative.

    A connection that has not been migrated yet keeps its legacy models: the
    migration still has to move them into the curated whitelist, so clearing
    them here would lose the user's model selection.
    """
    if registry_migrated(connection):
        connection.models = []


async def _connection_with_access(connection_id: str, user, db):
    connection = await db.get(ProviderConnection, connection_id)
    return await require_connection_access(connection, user, db)


async def _connection_with_manage_access(connection_id: str, user, db):
    connection = await db.get(ProviderConnection, connection_id)
    if not connection:
        raise HTTPException(404, 'Provider connection not found')
    if connection.visibility == 'shared':
        if user.role != 'admin':
            raise HTTPException(403, 'Only administrators can manage shared provider connections')
    elif connection.owner_id != user.id:
        raise HTTPException(404, 'Provider connection not found')
    return connection


@router.get('')
async def get_provider_catalog(user=Depends(get_verified_user)):
    """The provider templates, grouped by the protocol that decides a call."""
    return {
        'object': 'list',
        'data': PROVIDER_CATALOG,
        'groups': GROUPS,
        'service_contract_version': SERVICE_CONTRACT_VERSION,
    }


@router.get('/connections')
async def list_connections(user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)):
    connections = (
        await db.scalars(
            select(ProviderConnection).where(ProviderConnection.is_active.is_(True)).order_by(ProviderConnection.name)
        )
    ).all()
    from open_webui.models.models import Model

    disabled = set(await db.scalars(select(Model.id).where(Model.is_active.is_(False))))
    visible = []
    for connection in connections:
        if await can_access_connection(connection, user, db):
            item = await public_connection(connection, db)
            if user.role != 'admin' and connection.owner_id != user.id:
                item['models'] = [
                    m for m in item['models'] if await legacy_model_access(connection, m['upstream_id'], user, db)
                ]
            aliases = (connection.config or {}).get('_legacy_aliases', {})
            for model in item['models']:
                if model['id'] in disabled or any(
                    alias in disabled and upstream == model['upstream_id'] for alias, upstream in aliases.items()
                ):
                    model['enabled'] = False
            if user.role == 'admin' and connection.visibility == 'shared':
                item['access_control'] = [
                    {
                        'principal_type': grant.principal_type,
                        'principal_id': grant.principal_id,
                        'permission': grant.permission,
                    }
                    for grant in (
                        await db.scalars(
                            select(AccessGrant).where(
                                AccessGrant.resource_type == 'provider_connection',
                                AccessGrant.resource_id == connection.id,
                            )
                        )
                    ).all()
                ]
            visible.append(item)
    return visible


@router.post('/connections/verify')
async def verify_ephemeral_connection(form: ProviderConnectionCreate, user=Depends(get_verified_user)):
    """Check the model catalog or media endpoint reachability for an unsaved connection."""
    config = _validate_form(form, user)
    template = _template_for(form)
    connection = new_provider_connection(
        provider_id=template['id'],
        name=form.name,
        auth_type=form.auth_type,
        visibility=form.visibility,
        owner_id=user.id,
        config={**config, '_registry_version': 2},
        credential=encrypt_credential(form.api_key.get_secret_value() if form.api_key else None),
        status='configured',
        models=[],
        is_active=True,
        protocol=template['protocol'],
        provider_template=template['id'],
    )
    await initialize_model_catalog(connection)
    manual_purposes = {
        purpose
        for selection in form.model_selections or []
        if selection.source in ('manual', 'preset')
        for purpose in selection.uses
    }
    services = resolved_services(connection)
    results, catalog_purposes, reachability_purposes = _draft_check_services(
        services, manual_purposes, config.get('model_ids'),
    )
    response = {'ok': False, 'status': 'not_applicable', 'models': [], 'services': results}
    if catalog_purposes:
        if failure := await _check_draft_catalog(connection, user, catalog_purposes, response):
            return failure

    first_failure = None
    for purpose, entry in reachability_purposes.items():
        results[purpose] = result = await _check_draft_media_endpoint(purpose, entry)
        if first_failure is None:
            first_failure = result.get('error')

    if first_failure:
        response.update(
            ok=False, status='failed', scope='reachability', error=first_failure, detail=first_failure['hint'],
        )
        return JSONResponse(status_code=first_failure['http_status'], content=response)
    if reachability_purposes and not catalog_purposes:
        response.update(ok=True, status='reachable', scope='reachability')
    return response


def _draft_check_services(services, manual_purposes, model_ids):
    chat_enabled = services['chat']['supported'] and services['chat']['enabled']
    results = {}
    catalog_purposes = []
    reachability_purposes = {}
    for purpose, entry in services.items():
        if not entry['supported']:
            results[purpose] = {'status': 'not_applicable'}
            continue
        if not entry['enabled']:
            results[purpose] = {'status': 'disabled'}
            continue

        results[purpose] = {'status': 'not_applicable', 'models': entry['preset_models']}
        if purpose == 'chat':
            if entry['discovery'] == 'remote':
                catalog_purposes.append(purpose)
            continue
        if entry['discovery'] == 'manual' and purpose not in manual_purposes and not model_ids:
            # Manual services (embedding) are only probed when the wizard
            # actually selects one; the default template must not call an
            # endpoint the administrator never asked for.
            continue
        if not chat_enabled:
            reachability_purposes[purpose] = entry
        elif entry['discovery'] == 'preset':
            # Loading media presets alongside the chat catalog is local.
            continue
        elif (
            entry['discovery'] == 'remote'
            and purpose not in manual_purposes
            and not model_ids
            and entry['endpoint_kind'] != 'endpoint_url'
        ):
            catalog_purposes.append(purpose)
        else:
            reachability_purposes[purpose] = entry

    return results, catalog_purposes, reachability_purposes


async def _check_draft_catalog(connection, user, purposes, response):
    results = response['services']
    try:
        models = await discover_connection_models(connection, user)
    except HTTPException as exc:
        error = catalog_error(exc)
        response.update(status='failed', scope='catalog', error=error, detail=error['hint'])
        for purpose in purposes:
            results[purpose] = {'status': 'failed', 'scope': 'catalog', 'error': error}
        return JSONResponse(status_code=exc.status_code, content=response)

    error = next((model['catalog_error'] for model in models if model.get('catalog_error')), None)
    status = 'manual' if error else 'connected'
    response.update(ok=error is None, status=status, scope='catalog')
    if 'chat' in purposes:
        response['models'] = models
    if error:
        response['error'] = error
    for purpose in purposes:
        results[purpose] = {'status': status, 'scope': 'catalog'}
        if purpose == 'chat':
            results[purpose]['models'] = models
        if error:
            results[purpose]['error'] = error
    return None


async def _check_draft_media_endpoint(purpose, entry):
    if endpoint := entry['endpoint']:
        try:
            await probe_provider_endpoint(endpoint)
        except ProviderRequestError as exc:
            error = error_from_exception(exc)
            error.update(stage=STAGE_REACHABILITY, purpose=purpose)
        else:
            return {'status': 'reachable', 'scope': 'reachability'}
    else:
        error = build_error(
            CONNECTION, 400, hint=entry.get('configuration_error'), retryable=False,
            stage=STAGE_REACHABILITY, reason=REASON_INVALID_PARAMETERS,
            suggested_action=ACTION_INSPECT_CONNECTION, purpose=purpose,
        )
    return {'status': 'failed', 'scope': 'reachability', 'error': error}


@router.post('/connections')
async def create_connection(
    form: ProviderConnectionCreate, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)
):
    config = _validate_form(form, user)
    template = _template_for(form)
    selections = form.model_selections or []
    model_ids = [item for item in (config.get('model_ids') or []) if isinstance(item, str)]
    if selections and model_ids:
        # The two fields coexist for compatibility, but a request that states
        # both differently is refused instead of being silently resolved.
        if {selection.upstream_id for selection in selections} != set(model_ids):
            raise HTTPException(400, '模型选择与 model_ids 不一致，请只提交其中一种')
    context = _service_context(template, config, form.auth_type)
    validated = []
    for selection in selections:
        validated.append(
            {
                'upstream_id': selection.upstream_id,
                'display_name': selection.display_name,
                'uses': validate_model_uses(context, selection.uses),
                'source': selection.source,
            }
        )
    connection = new_provider_connection(
        provider_id=template['id'],
        name=form.name,
        auth_type=form.auth_type,
        visibility=form.visibility,
        owner_id=user.id,
        config={**config, '_registry_version': 2},
        credential=encrypt_credential(form.api_key.get_secret_value() if form.api_key else None),
        status='configured',
        models=[],
        is_active=True,
        protocol=template['protocol'],
        provider_template=template['id'],
    )
    db.add(connection)
    if form.visibility == 'shared':
        await AccessGrants.replace_access_grants(db, 'provider_connection', connection.id, form.access_control)
    # The models the user picked become the curated whitelist, in the same
    # transaction as the connection and its sharing rules.
    upstream_ids = [selection['upstream_id'] for selection in validated] or model_ids
    await seed_connection_models(connection, upstream_ids, db, selections=validated or None)
    await db.commit()
    return await public_connection(connection, db)


@router.get('/connections/{connection_id}')
async def get_connection(
    connection_id: str, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)
):
    connection = await _connection_with_access(connection_id, user, db)
    result = await public_connection(connection, db)
    if user.role == 'admin' and connection.visibility == 'shared':
        result['access_control'] = [
            {'principal_type': grant.principal_type, 'principal_id': grant.principal_id, 'permission': grant.permission}
            for grant in (
                await db.scalars(
                    select(AccessGrant).where(
                        AccessGrant.resource_type == 'provider_connection', AccessGrant.resource_id == connection_id
                    )
                )
            ).all()
        ]
    return result


@router.patch('/connections/{connection_id}')
async def update_connection(
    connection_id: str,
    form: ProviderConnectionUpdate,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    connection = await db.get(ProviderConnection, connection_id)
    if not connection:
        raise HTTPException(404, 'Provider connection not found')
    if connection.visibility == 'shared':
        if user.role != 'admin':
            raise HTTPException(403, 'Only administrators can edit shared provider connections')
    elif connection.owner_id != user.id:
        raise HTTPException(404, 'Provider connection not found')
    values = form.model_dump(exclude_unset=True)
    for field in ('name', 'visibility', 'config'):
        if field in values and values[field] is None:
            raise HTTPException(400, f'{field} cannot be null')
    if connection.auth_type == 'oauth':
        if set(values) - {'name'} or values.get('name') is None:
            raise HTTPException(400, 'Only the OAuth connection name can be edited here')
    if values.get('visibility') == 'shared' and user.role != 'admin':
        raise HTTPException(403, 'Only administrators can create shared provider connections')
    grants = values.pop('access_control', None)
    api_key = values.pop('api_key', None)
    if api_key:
        connection.credential = encrypt_credential(api_key.get_secret_value())
    if 'name' in values:
        connection.name = values['name']
    if 'visibility' in values:
        connection.visibility = values['visibility']
    if 'config' in values:
        config = values['config'] or {}
        if connection.auth_type == 'oauth':
            raise HTTPException(400, 'Manage OAuth through its provider settings')
        allowed = {
        'base_url', 'region', 'workspace_id', 'model_ids', 'api_type', 'services',
        'custom_headers', 'headers',
    }
        if set(config) - allowed:
            raise HTTPException(400, 'Unsupported provider configuration field')
        _validate_custom_headers(config)
        for key in ('region', 'workspace_id', 'api_type'):
            if key in config and (not isinstance(config[key], str) or len(config[key]) > 128):
                raise HTTPException(400, f'{key} must be a string no longer than 128 characters')
        if connection.provider_id == 'custom' and config.get('api_type', 'openai') not in ('openai', 'responses'):
            raise HTTPException(400, 'Custom API type must be openai or responses')
        if config.get('base_url'):
            try:
                validate_provider_url(config['base_url'])
            except ValueError:
                raise HTTPException(400, 'Provider URL must be a valid HTTP(S) endpoint') from None
        if connection.provider_id == 'custom' and not config.get('base_url'):
            raise HTTPException(400, 'A base URL is required for custom providers')
        _validate_bailian_config(connection.provider_id, config)
        model_ids = config.get('model_ids', [])
        if (
            not isinstance(model_ids, list)
            or len(model_ids) > 500
            or any(not isinstance(x, str) or not x or len(x) > 256 for x in model_ids)
        ):
            raise HTTPException(400, 'model_ids must be a list of at most 500 non-empty strings')
        if 'services' in config:
            template = resolve_template(connection.provider_template, connection.provider_id)
            context = _service_context(template, config, connection.auth_type)
            cleaned = {}
            for purpose, block in (config['services'] or {}).items():
                if purpose not in CONFIGURED_PURPOSES:
                    raise HTTPException(400, 'Unsupported provider service field')
                cleaned[purpose] = validate_service_config(context, purpose, block)
            config['services'] = cleaned
        connection.config = {**{k: v for k, v in (connection.config or {}).items() if k.startswith('_')}, **config}
    if connection.provider_id == 'chatgpt' and connection.auth_type == 'oauth':
        if api_key or 'visibility' in values or grants is not None:
            raise HTTPException(400, 'Manage ChatGPT OAuth through its provider settings')
    if connection.visibility == 'private' and grants is not None:
        raise HTTPException(400, 'Private provider connections do not use access_control')
    if grants is not None:
        if connection.visibility != 'shared' or user.role != 'admin':
            raise HTTPException(403, 'Only administrators can edit shared provider access')
        await AccessGrants.replace_access_grants(db, 'provider_connection', connection.id, grants)
    connection.updated_at = max(int(time.time()), connection.updated_at + 1)
    if api_key or 'config' in values:
        connection.config = {key: value for key, value in (connection.config or {}).items() if key != '_models_by_user'}
        _drop_redundant_legacy_models(connection)
        connection.status = 'configured'
    await db.commit()
    return await public_connection(connection, db)


@router.delete('/connections/{connection_id}')
async def delete_connection(
    connection_id: str, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)
):
    connection = await db.get(ProviderConnection, connection_id)
    if not connection:
        raise HTTPException(404, 'Provider connection not found')
    if connection.visibility == 'shared':
        if user.role != 'admin':
            raise HTTPException(403, 'Only administrators can delete shared provider connections')
    elif connection.owner_id != user.id:
        raise HTTPException(404, 'Provider connection not found')
    if connection.auth_type == 'oauth':
        raise HTTPException(400, 'Disconnect this account through its OAuth settings')
    await db.delete(connection)
    await AccessGrants.replace_access_grants(db, 'provider_connection', connection_id, [])
    await db.commit()
    return {'ok': True}


@router.post('/connections/{connection_id}/verify')
async def verify_connection(
    connection_id: str, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)
):
    connection = await _connection_with_manage_access(connection_id, user, db)
    try:
        models = await refresh_connection_catalog(connection, user, db)
    except HTTPException as exc:
        if not is_provider_error(exc):
            raise
        return provider_error_response(exc)
    return {
        'ok': connection.status == 'connected',
        'status': connection.status,
        'models': models,
        'catalog': catalog_status(connection, user.id, await catalog_snapshot(connection, user.id, db)),
    }


@router.post('/connections/{connection_id}/models/refresh')
async def refresh_models(
    connection_id: str, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)
):
    connection = await _connection_with_manage_access(connection_id, user, db)
    models = await refresh_connection_catalog(connection, user, db)
    return {
        'models': models,
        'status': connection.status,
        'catalog': catalog_status(connection, user.id, await catalog_snapshot(connection, user.id, db)),
    }


@router.get('/models')
async def get_visible_models(
    purpose: str = 'chat',
    operation: str | None = None,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    from open_webui.utils.providers import list_visible_models, service_enabled

    errors = []
    if purpose == 'chat':
        models = await list_visible_models(user, db)
    else:
        from open_webui.utils.provider_capabilities import ADAPTER_OPERATIONS
        from open_webui.utils.providers import visible_connection_models

        if purpose not in (*ADAPTERS, 'all'):
            raise HTTPException(400, 'Unknown model purpose')
        if operation is not None and operation not in ('generate', 'edit'):
            raise HTTPException(400, 'Unknown model operation')
        models = []
        for connection in (
            await db.scalars(select(ProviderConnection).where(ProviderConnection.is_active.is_(True)))
        ).all():
            accessible = await can_access_connection(connection, user, db)
            # Instance purposes (embedding / transcription / speech / image) are
            # configured once by an administrator; per-user AccessGrants are not
            # required. Chat stays on the original per-user rule.
            instance_ok = (
                any(instance_purpose_connection_ok(connection, item) for item in INSTANCE_PURPOSES)
                if purpose == 'all'
                else instance_purpose_connection_ok(connection, purpose)
            )
            if not accessible and not instance_ok:
                continue
            try:
                # An instance user without a grant reads the curated whitelist
                # directly instead of starting a per-user catalog refresh.
                available_models = (
                    await visible_connection_models(connection, user, db)
                    if accessible
                    else await connection_models(connection, db)
                )
            except HTTPException as exc:
                # One unavailable catalog must not hide other authorized models.
                errors.append(
                    {
                        'connection_id': connection.id,
                        'connection_name': connection.name,
                        'status': exc.status_code,
                    }
                )
                continue

            def allowed(model: dict, _accessible=accessible) -> bool:
                uses = model.get('uses', {})
                if purpose == 'all' and not _accessible:
                    return any(
                        model.get('enabled', True) and item in uses and service_enabled(connection, item)
                        for item in INSTANCE_PURPOSES
                    )
                if not (
                    (purpose == 'all' or (model.get('enabled', True) and purpose in uses))
                    and service_enabled(connection, purpose)
                ):
                    return False
                if operation is None:
                    return True
                return operation in (ADAPTER_OPERATIONS.get(uses.get(purpose), ()) or ())

            models.extend(
                {**m, 'connection_name': connection.name}
                for m in available_models
                if allowed(m)
            )
    return {
        'object': 'list',
        'data': models,
        'errors': errors,
        'catalogs': await visible_catalog_statuses(user, db),
    }


class ModelEnabled(BaseModel):
    upstream_id: str = Field(min_length=1, max_length=256)
    enabled: bool


@router.put('/connections/{connection_id}/model-enabled')
async def set_model_enabled(
    connection_id: str,
    form: ModelEnabled,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    connection = await _connection_with_manage_access(connection_id, user, db)
    from open_webui.utils.providers import set_connection_model_enabled

    if not await set_connection_model_enabled(connection, form.upstream_id, form.enabled, db):
        if not any(m.get('upstream_id') == form.upstream_id for m in connection.models or []):
            raise HTTPException(404, 'Discover or add the model first')
        connection.config = {
            **(connection.config or {}),
            '_model_enabled': {
                **(connection.config or {}).get('_model_enabled', {}),
                form.upstream_id: form.enabled,
            },
        }
    from open_webui.models.models import Model
    from open_webui.utils.providers import stable_model_id
    from sqlalchemy import update

    ids = [
        stable_model_id(connection.id, form.upstream_id),
        *[
            alias
            for alias, upstream in (connection.config or {}).get('_legacy_aliases', {}).items()
            if upstream == form.upstream_id
        ],
    ]
    await db.execute(update(Model).where(Model.id.in_(ids)).values(is_active=form.enabled))
    await db.commit()
    return await public_connection(connection, db)


class ModelUses(BaseModel):
    upstream_id: str = Field(min_length=1, max_length=256)
    uses: dict[str, str]


@router.put('/connections/{connection_id}/model-uses')
async def set_model_uses(
    connection_id: str, form: ModelUses, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)
):
    connection = await _connection_with_manage_access(connection_id, user, db)
    if connection.auth_type != 'api_key':
        raise HTTPException(400, 'Account model capabilities cannot be overridden')
    # The same validation as the create path: a purpose the template does not
    # serve cannot be attached to one of its models.
    uses = validate_model_uses(connection, form.uses)
    from open_webui.utils.providers import set_connection_model_uses

    if not await set_connection_model_uses(connection, form.upstream_id, uses, db):
        config = dict(connection.config or {})
        config['_model_overrides'] = {**config.get('_model_overrides', {}), form.upstream_id: uses}
        if not any(m['upstream_id'] == form.upstream_id for m in connection.models or []):
            from open_webui.utils.providers import stable_model_id

            config['model_ids'] = list(dict.fromkeys([*config.get('model_ids', []), form.upstream_id]))
            connection.models = [
                *(connection.models or []),
                {
                    'id': stable_model_id(connection.id, form.upstream_id),
                    'upstream_id': form.upstream_id,
                    'name': form.upstream_id,
                },
            ]
        connection.config = config
    await db.commit()
    return await public_connection(connection, db)


class ConnectionEnabled(BaseModel):
    enabled: bool


@router.put('/connections/{connection_id}/enabled')
async def set_connection_enabled(
    connection_id: str,
    form: ConnectionEnabled,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """The provider level switch: when off, none of its models are offered."""
    connection = await _connection_with_manage_access(connection_id, user, db)
    connection.is_enabled = bool(form.enabled)
    connection.updated_at = int(time.time())
    await db.commit()
    return await public_connection(connection, db)


@router.get('/connections/{connection_id}/models')
async def list_connection_models(
    connection_id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """The curated whitelist of one provider."""
    connection = await _connection_with_access(connection_id, user, db)
    return {'object': 'list', 'data': await connection_models(connection, db)}


@router.post('/connections/{connection_id}/models/fetch')
async def fetch_connection_models(
    connection_id: str,
    purpose: str | None = None,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """Fetch the candidate pool from the provider.

    The result never changes the whitelist: the user picks what to keep. A
    service whose models come from the official presets has no catalog to
    fetch; it answers "not applicable" instead of pretending a catalog call
    failed.
    """
    from open_webui.utils.provider_capabilities import service_declaration

    connection = await _connection_with_manage_access(connection_id, user, db)
    if purpose:
        declaration = service_declaration(connection, purpose)
        if not declaration.get('supported'):
            raise HTTPException(
                400, declaration.get('unsupported_reason') or '该提供商不支持此服务'
            )
        services = [declaration]
    else:
        services = [entry for entry in resolved_services(connection).values() if entry['supported'] and entry['enabled']]
    if not any(entry['discovery'] == 'remote' for entry in services):
        return {
            'candidates': [
                {
                    'upstream_id': model['upstream_id'],
                    'display_name': model.get('display_name') or model['upstream_id'],
                    'capabilities': [],
                    'uses': model.get('uses') or {},
                }
                for entry in services
                for model in entry.get('preset_models') or []
            ],
            'error': None,
            'status': 'not_applicable',
            'fetched_at': int(time.time()),
        }

    stamp = catalog_fingerprint(connection)
    try:
        candidates = await discover_connection_models(connection, user)
    except Exception as exc:
        candidates = []
        error = catalog_error(exc)
    else:
        error = next((model['catalog_error'] for model in candidates if model.get('catalog_error')), None)
    if error and error['category'] not in ('authentication', 'rate_limit'):
        # New connections store manual selections in the whitelist. Older ones
        # can still return candidate IDs directly from config.model_ids.
        candidates_by_id = {candidate['upstream_id']: candidate for candidate in candidates}
        for model in await connection_models(connection, db):
            if model.get('source') == 'manual' and (not purpose or purpose in model.get('uses', {})):
                candidates_by_id[model['upstream_id']] = {**model, 'catalog_error': error}
        candidates = list(candidates_by_id.values())
    status = 'ok' if error is None else ('manual' if candidates else 'failed')
    fetched_at = int(time.time())
    await write_snapshot(
        connection,
        user.id,
        {
            'fingerprint': stamp,
            'models': candidates,
            'error': error,
            'generation': str(uuid.uuid4()) if candidates else '',
            'updated_at': fetched_at,
        },
        db,
    )
    if status == 'ok':
        connection.status = 'connected'
    await db.commit()
    return {
        'candidates': [
            {
                'upstream_id': candidate['upstream_id'],
                'display_name': candidate.get('display_name') or candidate.get('name') or candidate['upstream_id'],
                'capabilities': candidate.get('capabilities') or [],
                'uses': candidate.get('uses') or {},
            }
            for candidate in candidates
        ],
        'error': error,
        'status': status,
        'fetched_at': fetched_at,
    }


class ModelAdd(BaseModel):
    upstream_ids: list[str] = Field(min_length=1, max_length=500)
    display_names: dict[str, str] = Field(default_factory=dict)
    uses: dict[str, str] | None = None
    source: Literal['provider', 'preset', 'manual'] = 'provider'


@router.post('/connections/{connection_id}/models')
async def add_connection_models(
    connection_id: str,
    form: ModelAdd,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """Add the models the user picked to the curated whitelist."""
    connection = await _connection_with_manage_access(connection_id, user, db)
    if form.uses is not None:
        form.uses = validate_model_uses(connection, form.uses)
    if form.source == 'preset':
        from open_webui.utils.provider_capabilities import service_declaration

        declared = [
            item
            for purpose in (form.uses or {})
            for item in service_declaration(connection, purpose).get('preset_models') or []
        ]
        if not form.uses or any(
            not any(item.get('upstream_id') == model and item.get('uses') == form.uses for item in declared)
            for model in form.upstream_ids
        ):
            raise HTTPException(400, 'Select an official preset for this service')
    added = await seed_connection_models(
        connection,
        form.upstream_ids,
        db,
        display_names=form.display_names,
        uses=form.uses,
        source=form.source,
        user_id=user.id,
    )
    await db.commit()
    return {'object': 'list', 'added': added, 'data': await connection_models(connection, db)}


class ModelUpdate(BaseModel):
    display_name: str | None = Field(default=None, max_length=256)
    uses: dict[str, str] | None = None
    enabled: bool | None = None
    # Left untyped so invalid shapes reach validate_model_capabilities and fail
    # with 400 instead of a Pydantic 422, and so a top-level `null` (clear all
    # declarations) is distinguishable from an omitted field via model_fields_set.
    capabilities: Any = None


@router.put('/connections/{connection_id}/models/{upstream_id:path}')
async def update_connection_model(
    connection_id: str,
    upstream_id: str,
    form: ModelUpdate,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """Rename a curated model, change its purposes or switch it off."""
    connection = await _connection_with_manage_access(connection_id, user, db)
    if form.uses is not None:
        # The same validation as the create path: a purpose the template does
        # not serve cannot be attached to one of its models.
        form.uses = validate_model_uses(connection, form.uses)
    from open_webui.models.provider_connections import ProviderModel

    row = (
        await db.scalars(
            select(ProviderModel).where(
                ProviderModel.connection_id == connection.id,
                ProviderModel.upstream_id == upstream_id,
            )
        )
    ).first()
    if row is None:
        raise HTTPException(404, 'Model not found')
    if 'capabilities' in form.model_fields_set:
        # Three-state semantics: an explicit bool sets one declaration, a single
        # key `null` deletes it, and a top-level `null` clears every declaration.
        # Other model_info keys and the vendor capability labels are untouched.
        from open_webui.utils.provider_capabilities import update_model_capability_declarations

        row.model_info = update_model_capability_declarations(row.model_info, form.capabilities)
    if form.display_name is not None:
        row.display_name = form.display_name
    if form.uses is not None:
        row.uses = dict(form.uses)
    if form.enabled is not None:
        row.enabled = bool(form.enabled)
    row.updated_at = int(time.time())
    await db.commit()
    return {'object': 'list', 'data': await connection_models(connection, db)}


@router.delete('/connections/{connection_id}/models/{upstream_id:path}')
async def remove_connection_model(
    connection_id: str,
    upstream_id: str,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """Remove a model from the curated whitelist. The provider keeps it."""
    connection = await _connection_with_manage_access(connection_id, user, db)
    from open_webui.models.provider_connections import ProviderModel

    row = (
        await db.scalars(
            select(ProviderModel).where(
                ProviderModel.connection_id == connection.id,
                ProviderModel.upstream_id == upstream_id,
            )
        )
    ).first()
    if row is None:
        raise HTTPException(404, 'Model not found')
    await db.delete(row)
    await db.commit()
    return {'object': 'list', 'data': await connection_models(connection, db)}


class ModelTest(BaseModel):
    upstream_id: str = Field(min_length=1, max_length=256)
    purpose: str
    voice: str = Field(default='', max_length=256)
    audio_base64: str | None = Field(default=None, max_length=2_800_000)
    filename: str | None = Field(default=None, max_length=256)
    response_format: str | None = Field(default=None, max_length=32)
    language: str | None = Field(default=None, max_length=32)
    text: str | None = Field(default=None, max_length=20_000)
    prompt: str | None = Field(default=None, max_length=4_000)
    size: str | None = Field(default=None, max_length=32)
    count: int | None = Field(default=None, ge=1, le=9)
    aspect_ratio: str | None = Field(default=None, max_length=16)


def _parse_size(size: str) -> tuple[int, int]:
    try:
        width, height = size.lower().split('x', 1)
        return int(width), int(height)
    except (AttributeError, ValueError):
        raise HTTPException(400, '图片尺寸格式无效，请使用 宽x高 的形式') from None


def _media_test_payload(form: ModelTest, adapter: str) -> dict:
    """Build the input of an explicit media test.

    The test uses the same adapter and the same limits as the daily feature;
    only the input differs, and it comes from the operator.
    """
    if form.purpose == 'transcription':
        import base64
        from pathlib import Path

        try:
            audio = base64.b64decode(form.audio_base64 or '', validate=True)
        except ValueError:
            raise HTTPException(400, 'Invalid audio sample') from None
        if not audio or len(audio) > 2 * 1024 * 1024:
            raise HTTPException(400, 'Select a short audio sample under 2 MB')
        extension = Path(form.filename or '').suffix.lower()
        if extension not in ('.wav', '.mp3', '.m4a', '.ogg', '.webm', '.flac', '.aac'):
            raise HTTPException(400, 'Unsupported audio sample format')
        return {
            'audio': audio,
            'filename': form.filename or f'sample{extension}',
            'response_format': form.response_format,
            'language': form.language,
        }
    if form.purpose == 'speech':
        return {'text': form.text or '你好，这是语音测试。', 'voice': form.voice or None}
    if form.purpose == 'image':
        payload = {
            'prompt': form.prompt or 'A simple blue circle on white.',
            'n': form.count or 1,
        }
        size = form.size or '1024x1024'
        if adapter == 'minimax-image':
            width, height = _parse_size(size)
            payload['width'] = width
            payload['height'] = height
            if form.aspect_ratio:
                payload['aspect_ratio'] = form.aspect_ratio
        else:
            payload['size'] = size
        return payload
    raise HTTPException(400, 'Unsupported test purpose')


def _media_test_usage(purpose: str, result: dict, payload: dict) -> dict | None:
    """Collect the units the provider actually reported."""
    if purpose == 'transcription':
        duration = (result or {}).get('duration')
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            return {'duration_seconds': round(float(duration), 3)}
        return None
    if purpose == 'speech':
        characters = len((payload or {}).get('text') or '')
        return {'characters': characters} if characters else None
    if purpose == 'image':
        images = len((result or {}).get('images') or [])
        return {'images': images} if images else None
    return None


@router.post('/connections/{connection_id}/model-test')
async def test_model(
    connection_id: str, form: ModelTest, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)
):
    return await _test_model(connection_id, form, user, db)


async def _test_model(
    connection_id: str, form: ModelTest, user, db, *, include_sample=False, start_time=None, expected_fingerprint=None
):
    import time

    from open_webui.utils.provider_capabilities import fingerprint
    from open_webui.utils.provider_media import call_media_service, resolve_service
    from open_webui.utils.providers import (
        get_media_api_connection,
        provider_chat_completion,
        resolve_media_model,
        resolve_model,
        stable_model_id,
    )

    connection = await _connection_with_manage_access(connection_id, user, db)
    if connection.auth_type != 'api_key' and form.purpose != 'chat':
        raise HTTPException(400, 'Account connections support chat testing only')
    model_id = stable_model_id(connection_id, form.upstream_id)
    resolved = (
        await resolve_model(model_id, user, db, allow_disabled=True)
        if form.purpose == 'chat'
        else await resolve_media_model(model_id, user, form.purpose, db, allow_disabled=True)
    )
    before = fingerprint(connection, resolved.model_metadata)
    if expected_fingerprint is not None and before != expected_fingerprint:
        raise HTTPException(409, 'Configuration changed before the test; no request was sent')
    started = start_time if start_time is not None else time.monotonic()
    if form.purpose == 'chat':
        import asyncio

        from open_webui.utils.providers import catalog_error

        outcome, error, usage = 'passed', None, None
        chat_content = form.prompt.strip() if form.prompt and form.prompt.strip() else 'Reply OK.'
        try:
            async with asyncio.timeout(120):
                result = await provider_chat_completion(
                    model_id,
                    {'messages': [{'role': 'user', 'content': chat_content}], 'stream': False, 'max_tokens': 32},
                    user,
                    db,
                    allow_disabled=True,
                )
            if not isinstance(result, dict) or not (result.get('choices') or result.get('output')):
                raise HTTPException(502, 'Provider did not return a chat response')
            usage = result.get('usage') if isinstance(result, dict) else None
        except Exception as exc:
            outcome, error = 'failed', catalog_error(exc)
        timings = {'upstream_total_ms': int((time.monotonic() - started) * 1000)}
        test_usage = dict(usage or {})
        test_usage['_timings'] = timings
        return await _save_model_test(
            connection, resolved.model_metadata, before, form.purpose, outcome, error, started, user, db, test_usage
        )
    connection, key = await get_media_api_connection(connection_id, user, db)
    outcome, error, usage = 'passed', None, None
    adapter = resolved.model_metadata['uses'].get(form.purpose)
    if not adapter:
        raise HTTPException(400, 'Select a model supporting this purpose')
    payload = _media_test_payload(form, adapter)
    service = resolve_service(connection, form.purpose, adapter)
    params_fingerprint = _params_fingerprint(payload)
    outcome, error, usage = 'passed', None, None
    try:
        # The explicit test and the daily feature share the adapter, the
        # address resolution, the input limits and the response parsing.
        result = await call_media_service(
            connection, service, model=form.upstream_id, credential=key, payload=payload
        )
        usage = _media_test_usage(form.purpose, result, payload)
    except Exception as exc:
        from open_webui.utils.providers import catalog_error

        outcome, error = 'failed', catalog_error(exc)
    elapsed = int((time.monotonic() - started) * 1000)
    timings = {'upstream_total_ms': elapsed}
    test_usage = dict(usage or {})
    test_usage['_timings'] = timings
    response = await _save_model_test(
        connection,
        resolved.model_metadata,
        before,
        form.purpose,
        outcome,
        error,
        started,
        user,
        db,
        test_usage,
        params_fingerprint=params_fingerprint,
    )
    response['timings'] = timings
    # The operator sees which service and model were really used. The internal
    # adapter identifier stays out of the interface.
    response['service'] = {
        'purpose': form.purpose,
        'endpoint': service.endpoint,
        'model': form.upstream_id,
    }
    if include_sample and outcome == 'passed':
        if form.purpose == 'transcription' and isinstance(result.get('text'), str):
            response['sample_text'] = result['text'].encode('utf-8')[:8192].decode('utf-8', errors='ignore')
        elif form.purpose == 'speech' and isinstance(result.get('audio'), bytes):
            import base64

            response['sample_audio_base64'] = base64.b64encode(result['audio']).decode('ascii')
            response['sample_audio_type'] = result.get('content_type') or 'audio/mpeg'
    return response


@router.post('/connections/{connection_id}/model-test-stream')
async def test_model_stream(
    connection_id: str, form: ModelTest, user=Depends(get_verified_user), db: AsyncSession = Depends(get_async_session)
):
    """Stream only observed events; never start a second inference to obtain timings."""
    import json

    from open_webui.models.provider_calls import reported_usage
    from open_webui.utils.provider_capabilities import fingerprint
    from open_webui.utils.provider_stream import encode_event
    from open_webui.utils.providers import provider_chat_completion, resolve_media_model, resolve_model, stable_model_id

    connection = await _connection_with_manage_access(connection_id, user, db)
    if connection.auth_type != 'api_key' and form.purpose != 'chat':
        raise HTTPException(400, 'Account connections support chat testing only')
    model_id = stable_model_id(connection_id, form.upstream_id)
    resolved = (
        await resolve_model(model_id, user, db, allow_disabled=True)
        if form.purpose == 'chat'
        else await resolve_media_model(model_id, user, form.purpose, db, allow_disabled=True)
    )
    if form.purpose != 'chat':
        adapter = resolved.model_metadata.get('uses', {}).get(form.purpose)
        if not adapter:
            raise HTTPException(400, 'Select a model supporting this purpose')
        _media_test_payload(form, adapter)
    before = fingerprint(connection, resolved.model_metadata)
    test_id = str(uuid.uuid4())

    async def events():
        import asyncio

        started = time.monotonic()
        seq = 0
        timings = {'upstream_headers_ms': None, 'first_output_ms': None, 'upstream_total_ms': None}

        def emit(phase, data=None):
            nonlocal seq
            seq += 1
            return encode_event({'test_id': test_id, 'seq': seq, 'phase': phase,
                                 'elapsed_ms': int((time.monotonic() - started) * 1000), 'data': data or {}})

        yield emit('accepted')
        if form.purpose != 'chat':
            try:
                result = await _test_model(
                    connection_id, form, user, db, include_sample=True, start_time=started, expected_fingerprint=before
                )
                result['timings'] = timings
                yield emit('completed' if result.get('status') == 'passed' else 'failed', result)
            except Exception as exc:
                yield emit('failed', {'status': 'failed', 'elapsed_ms': int((time.monotonic() - started) * 1000),
                                      'error': catalog_error(exc), 'timings': timings})
            return

        outcome, error, usage = 'failed', None, None
        terminal = False
        preview_bytes = 0
        stream = None
        try:
            chat_content = form.prompt.strip() if form.prompt and form.prompt.strip() else 'Reply OK.'
            start_signal = asyncio.Event()
            task = asyncio.create_task(provider_chat_completion(
                model_id, {'messages': [{'role': 'user', 'content': chat_content}], 'stream': True,
                           'max_tokens': 32}, user, db, allow_disabled=True, on_request_started=start_signal.set
            ))
            signal_task = asyncio.create_task(start_signal.wait())
            try:
                await asyncio.wait((task, signal_task), return_when=asyncio.FIRST_COMPLETED)
                if start_signal.is_set():
                    yield emit('request_started')
                stream = await task
            finally:
                signal_task.cancel()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            timings['upstream_headers_ms'] = int((time.monotonic() - started) * 1000)
            yield emit('response_headers')
            async for frame in stream.body_iterator:
                raw = frame.decode('utf-8') if isinstance(frame, bytes) else frame
                if not raw.startswith('data:'):
                    raise ValueError('invalid stream frame')
                data = raw[5:].strip()
                if data == '[DONE]':
                    terminal = True
                    break
                event = json.loads(data)
                if not isinstance(event, dict) or event.get('error') or event.get('type') in ('error', 'response.failed', 'response.incomplete'):
                    raise ValueError('upstream stream failed')
                delta = ''
                if event.get('type') == 'response.output_text.delta':
                    delta = event.get('delta') or ''
                elif isinstance(event.get('choices'), list):
                    for choice in event['choices']:
                        content = (choice.get('delta') or {}).get('content')
                        if isinstance(content, str):
                            delta += content
                if isinstance(event.get('usage'), dict):
                    usage = event['usage']
                if event.get('type') == 'response.completed':
                    terminal = True
                    usage = (event.get('response') or {}).get('usage') or usage
                if isinstance(delta, str) and delta:
                    if timings['first_output_ms'] is None:
                        timings['first_output_ms'] = int((time.monotonic() - started) * 1000)
                    available = max(0, 8192 - preview_bytes)
                    clipped = delta.encode('utf-8')[:available].decode('utf-8', errors='ignore')
                    preview_bytes += len(clipped.encode('utf-8'))
                    if clipped:
                        yield emit('output_delta', {'text': clipped})
                if terminal:
                    break
            if not terminal or timings['first_output_ms'] is None:
                raise ValueError('incomplete stream')
            timings['upstream_total_ms'] = int((time.monotonic() - started) * 1000)
            outcome = 'passed'
        except Exception as exc:
            error = catalog_error(exc)
        finally:
            if stream is not None and hasattr(stream.body_iterator, 'aclose'):
                await stream.body_iterator.aclose()
        try:
            test_usage = dict(usage or {})
            test_usage['_timings'] = timings
            result = await _save_model_test(connection, resolved.model_metadata, before, form.purpose,
                                            outcome, error, started, user, db, test_usage)
            result['timings'] = timings
            result['usage'] = reported_usage(usage)
            yield emit('completed' if outcome == 'passed' else 'failed', result)
        except Exception as exc:
            yield emit('failed', {'status': 'failed', 'elapsed_ms': int((time.monotonic() - started) * 1000),
                                  'error': catalog_error(exc), 'timings': timings})

    return StreamingResponse(events(), media_type='text/event-stream', headers={'Cache-Control': 'no-cache'})


class VoiceFetch(BaseModel):
    purpose: str = Field(default='speech')
    voice_type: str = Field(default='system', max_length=64)


@router.post('/connections/{connection_id}/voices/fetch')
async def fetch_connection_voices(
    connection_id: str,
    form: VoiceFetch,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    """List the voices of a speech service.

    The call is a read-only metadata request: it never activates a voice and
    never runs an inference. An adapter that cannot answer the question says
    so locally, without touching the provider.
    """
    import time

    from open_webui.utils.provider_media import fetch_voices, resolve_service
    from open_webui.utils.providers import get_media_api_connection

    if form.purpose != 'speech':
        raise HTTPException(400, '只有语音合成服务支持音色查询')
    connection = await _connection_with_access(connection_id, user, db)
    connection, key = await get_media_api_connection(connection_id, user, db)
    service = resolve_service(connection, 'speech')
    try:
        voices = await fetch_voices(connection, service, key, form.voice_type)
    except HTTPException:
        raise
    except Exception as exc:
        from open_webui.utils.providers import catalog_error

        error = catalog_error(exc)
        return {'data': [], 'error': error, 'fetched_at': int(time.time())}
    return {'data': voices, 'error': None, 'fetched_at': int(time.time())}


async def _save_model_test(
    connection, metadata, before, purpose, outcome, error, started, user, db, usage, params_fingerprint=None
):
    import time

    from open_webui.models.provider_calls import reported_usage, save_call
    from open_webui.utils.provider_capabilities import fingerprint

    elapsed = int((time.monotonic() - started) * 1000)
    timings = None
    if isinstance(usage, dict) and '_timings' in usage:
        usage = dict(usage)
        timings = usage.pop('_timings', None)
    await db.refresh(connection, with_for_update=True)
    # Refresh a curated model as well as the connection: its uses may have
    # changed while the upstream request was in flight.
    from open_webui.models.provider_connections import ProviderModel
    from open_webui.utils.providers import connection_models, registry_migrated

    if registry_migrated(connection):
        await db.execute(
            select(ProviderModel)
            .where(ProviderModel.connection_id == connection.id, ProviderModel.upstream_id == metadata['upstream_id'])
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    current = next(
        (item for item in await connection_models(connection, db) if item['upstream_id'] == metadata['upstream_id']),
        None,
    )
    if current is None:
        raise HTTPException(409, 'Configuration changed during the test; result was not saved')
    if fingerprint(connection, current) != before:
        raise HTTPException(409, 'Configuration changed during the test; result was not saved')
    result = {
        'status': outcome,
        'tested_at': int(time.time()),
        'fingerprint': before,
        'elapsed_ms': elapsed,
        'error': error,
    }
    if timings:
        result['timings'] = timings
    if usage:
        result['usage'] = reported_usage(usage)
    if params_fingerprint:
        result['params_fingerprint'] = params_fingerprint
    from open_webui.utils.providers import set_connection_model_verification

    if not await set_connection_model_verification(connection, metadata['upstream_id'], purpose, result, db):
        config = dict(connection.config or {})
        tests = dict(config.get('_model_tests', {}))
        tests[metadata['upstream_id']] = {**tests.get(metadata['upstream_id'], {}), purpose: result}
        connection.config = {**config, '_model_tests': tests}
    await db.commit()
    await save_call(
        user_id=user.id,
        connection_id=connection.id,
        model_id=metadata['id'],
        chat_id=None,
        message_id=None,
        purpose='test:' + purpose,
        status=outcome,
        created_at=int(time.time()),
        elapsed_ms=elapsed,
        usage=reported_usage(usage),
    )
    return {
        'status': outcome,
        'elapsed_ms': elapsed,
        'error': error,
        'message': 'No automatic retry. A failed or timed-out request may already have been charged.',
        'timings': timings,
        'usage': reported_usage(usage),
    }


def _params_fingerprint(payload: dict) -> str:
    """Fingerprint the input of a test.

    The sample content never leaves the server, but its size and digest are
    enough to tell one test input from another.
    """
    import hashlib
    import json

    summary = {}
    for key, value in (payload or {}).items():
        if key == 'audio' and isinstance(value, (bytes, bytearray)):
            summary[key] = {
                'bytes': len(value),
                'sha256': hashlib.sha256(bytes(value)).hexdigest(),
            }
        else:
            summary[key] = value
    return hashlib.sha256(json.dumps(summary, sort_keys=True, default=str).encode()).hexdigest()


# The four media purposes each have exactly one authoritative exit: a provider
# connection plus one of its whitelisted models. `media_assignment` owns the
# read/write/validate logic; the endpoints below are the thin HTTP skin.


@router.get('/media-assignment')
async def get_media_assignment(user=Depends(get_admin_user), db: AsyncSession = Depends(get_async_session)):
    purposes = [await assignment_state(purpose, db) for purpose in PURPOSE_ORDER]
    candidates = {purpose: await assignment_candidates(purpose, db) for purpose in PURPOSE_ORDER}
    return {'object': 'media_assignment', 'purposes': purposes, 'candidates': candidates}


class MediaAssignment(BaseModel):
    connection_id: str = ''
    model_id: str = ''


@router.put('/media-assignment/{purpose}')
async def put_media_assignment(
    request: Request,
    purpose: str,
    form: MediaAssignment,
    user=Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    result = await apply_assignment(purpose, form.connection_id, form.model_id, user, db)
    from open_webui.utils import service_dispatch

    service_dispatch.invalidate_cache()
    if purpose == EMBEDDING:
        # The live embedding callable captures the resolved engine mode; rebuild
        # it now so the assignment takes effect without a restart.
        from open_webui.routers.services import rebuild_embedding_state

        await rebuild_embedding_state(request)
    return result


@router.delete('/media-assignment/{purpose}')
async def delete_media_assignment(
    request: Request,
    purpose: str,
    user=Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_session),
):
    result = await revert_assignment(purpose, db)
    from open_webui.utils import service_dispatch

    service_dispatch.invalidate_cache()
    if purpose == EMBEDDING:
        from open_webui.routers.services import rebuild_embedding_state

        await rebuild_embedding_state(request)
    return result


# The old migration guessed the target connection by comparing a full endpoint
# against a base URL and a decrypted key byte-for-byte. It could not match a
# shared connection at all, and when it did fire it wrote a private one that
# every other user then got a 403 from. It is retired, not repaired: keep the
# routes so an old client gets a clear reason instead of a silent 404.
_MIGRATION_RETIRED_DETAIL = {
    'code': MIGRATION_RETIRED,
    'message': '自动迁移已退役：它按完整地址与密钥逐字比对推断目标连接，无法匹配共享连接，'
    '且会把全实例用途写成私有连接。请改用 /providers/media-assignment 显式指派。',
}


@router.get('/media-migration')
async def migration_preview_retired(user=Depends(get_admin_user)):
    raise HTTPException(410, _MIGRATION_RETIRED_DETAIL)


@router.post('/media-migration')
async def migrate_media_retired(user=Depends(get_admin_user)):
    raise HTTPException(410, _MIGRATION_RETIRED_DETAIL)


@router.get('/calls/history')
async def get_call_history(
    connection_id: str | None = None,
    chat_id: str | None = None,
    message_id: str | None = None,
    admin_summary: bool = False,
    user=Depends(get_verified_user),
    db: AsyncSession = Depends(get_async_session),
):
    import time

    from open_webui.models.provider_calls import ProviderCall

    filters = [ProviderCall.created_at >= int(time.time()) - 30 * 86400]
    if admin_summary:
        if user.role != 'admin':
            raise HTTPException(403, 'Administrator access required')
        # Private connections remain owner-only even to administrators.
        shared = (
            await db.scalars(select(ProviderConnection.id).where(ProviderConnection.visibility == 'shared'))
        ).all()
        from sqlalchemy import or_

        filters.append(or_(ProviderCall.user_id == user.id, ProviderCall.connection_id.in_(shared)))
    else:
        filters.append(ProviderCall.user_id == user.id)
    if connection_id:
        await _connection_with_access(connection_id, user, db)
        filters.append(ProviderCall.connection_id == connection_id)
    if chat_id:
        filters.append(ProviderCall.chat_id == chat_id)
    if message_id:
        filters.append(ProviderCall.message_id == message_id)
    rows = (
        await db.scalars(select(ProviderCall).where(*filters).order_by(ProviderCall.created_at.desc()).limit(500))
    ).all()
    from sqlalchemy import func

    summaries = (
        (
            await db.execute(
                select(
                    ProviderCall.model_id,
                    ProviderCall.purpose,
                    func.count(ProviderCall.id).label('count'),
                    func.count(ProviderCall.usage['input_tokens'].as_integer()).label('input_reported'),
                    func.count(ProviderCall.usage['output_tokens'].as_integer()).label('output_reported'),
                    func.sum(ProviderCall.usage['input_tokens'].as_integer()).label('input_tokens'),
                    func.sum(ProviderCall.usage['output_tokens'].as_integer()).label('output_tokens'),
                )
                .where(*filters)
                .group_by(ProviderCall.model_id, ProviderCall.purpose)
            )
        )
        .mappings()
        .all()
    )
    return {
        'summary': [dict(row) for row in summaries],
        'data': [
            {
                k: getattr(row, k)
                for k in (
                    'id',
                    'connection_id',
                    'model_id',
                    'chat_id',
                    'message_id',
                    'purpose',
                    'status',
                    'created_at',
                    'elapsed_ms',
                    'usage',
                )
            }
            for row in rows
        ],
        'retention_days': 30,
        'limit': 500,
    }


@router.get('/legacy-migration/preview')
async def get_legacy_migration(
    request: Request, user=Depends(get_admin_user), db: AsyncSession = Depends(get_async_session)
):
    from open_webui.utils.provider_migration import preview_migration

    return await preview_migration(request, user, db)


class LegacyMigration(BaseModel):
    index: int = Field(ge=0)
    fingerprint: str = Field(min_length=64, max_length=64)
    alias_owners: dict[str, int] = Field(default_factory=dict)


@router.post('/legacy-migration/apply')
async def migrate_legacy(
    request: Request, form: LegacyMigration, user=Depends(get_admin_user), db: AsyncSession = Depends(get_async_session)
):
    from open_webui.utils.provider_migration import apply_migration

    return await apply_migration(request, user, db, form.index, form.fingerprint, form.alias_owners)
