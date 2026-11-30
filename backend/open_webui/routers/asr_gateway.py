"""Admin controls and status probing for the optional ASR gateway controller."""

import json
import os
from typing import Annotated, Literal
from urllib.parse import urlsplit

import aiohttp
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from open_webui.constants import ERROR_MESSAGES
from open_webui.utils.auth import get_verified_user
from pydantic import BaseModel, Field, StrictBool, StrictInt, StringConstraints

ControllerAction = Literal['status', 'start', 'stop']
ControllerState = Literal['unknown', 'starting', 'running', 'stopping', 'stopped']
ControllerTimestamp = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=64)]
MAX_CONTROLLER_BODY = 4096
STATUS_TIMEOUT = 5
ACTION_TIMEOUT = 70
TRANSCRIPTION_STATUS_TIMEOUT = 2


class GatewayStatus(BaseModel):
    configured: StrictBool
    state: ControllerState
    healthy: StrictBool
    since: ControllerTimestamp | StrictInt | Annotated[float, Field(strict=True, allow_inf_nan=False)] | None


def require_gateway_admin(user=Depends(get_verified_user)):
    if user.role != 'admin':
        raise HTTPException(403, ERROR_MESSAGES.ACCESS_PROHIBITED)
    return user


router = APIRouter(dependencies=[Depends(require_gateway_admin)])


def is_legacy_gateway(base_url: str | None) -> bool:
    try:
        url = urlsplit(base_url or '')
        return url.scheme in {'http', 'https'} and url.hostname == 'macmini-asr' and url.port == 8978
    except ValueError:
        return False


async def read_controller_payload(response: aiohttp.ClientResponse) -> dict:
    body = bytearray()
    async for chunk in response.content.iter_chunked(MAX_CONTROLLER_BODY):
        if len(body) + len(chunk) > MAX_CONTROLLER_BODY:
            raise ValueError('Controller response exceeds size limit')
        body.extend(chunk)
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError('Controller response must be an object')
    return payload


class GatewayStillStarting(HTTPException):
    pass


async def starting_detail(response: aiohttp.ClientResponse) -> str:
    try:
        detail = (await read_controller_payload(response)).get('detail')
        if isinstance(detail, str) and 0 < len(detail) <= 256:
            detail.encode('utf-8')
            return detail
    except (ValueError, RecursionError, TimeoutError, aiohttp.ClientError):
        pass
    return '语音转写服务仍在启动中，请稍后重试。'


async def request_gateway(action: ControllerAction, *, timeout: int) -> GatewayStatus:
    base_url = os.getenv('ASR_CONTROLLER_URL', '').strip().rstrip('/')
    token = os.getenv('ASR_CONTROLLER_TOKEN', '').strip()
    if not base_url or not token:
        if action == 'status':
            return GatewayStatus(configured=False, state='unknown', healthy=False, since=None)
        raise HTTPException(503, 'ASR gateway controller is not configured.')

    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout, ceil_threshold=float('inf')),
            trust_env=False,
            auto_decompress=False,
            headers={'Authorization': f'Bearer {token}', 'Accept-Encoding': 'identity'},
        ) as session:
            async with session.request(
                'GET' if action == 'status' else 'POST', f'{base_url}/{action}', allow_redirects=False
            ) as response:
                if action == 'start' and response.status == 504:
                    raise GatewayStillStarting(504, await starting_detail(response))
                if not 200 <= response.status < 300:
                    raise HTTPException(502, 'ASR gateway controller returned an error.')
                try:
                    payload = await read_controller_payload(response)
                    return GatewayStatus(
                        configured=True, state=payload['state'], healthy=payload['healthy'], since=payload['since']
                    )
                except (ValueError, KeyError, RecursionError):
                    raise HTTPException(502, 'ASR gateway controller returned an invalid response.') from None
    except TimeoutError:
        raise HTTPException(504, 'ASR gateway controller timed out.') from None
    except (aiohttp.ClientError, ValueError):
        raise HTTPException(502, 'ASR 网关控制器不可达') from None


@router.get('/status')
async def get_gateway_status() -> GatewayStatus:
    return await request_gateway('status', timeout=STATUS_TIMEOUT)


@router.post('/start', response_model=GatewayStatus)
async def start_gateway() -> GatewayStatus | JSONResponse:
    try:
        return await request_gateway('start', timeout=ACTION_TIMEOUT)
    except GatewayStillStarting as exc:
        return JSONResponse(status_code=exc.status_code, content={'state': 'starting', 'detail': exc.detail})


@router.post('/stop')
async def stop_gateway() -> GatewayStatus:
    return await request_gateway('stop', timeout=ACTION_TIMEOUT)


async def check_gateway_for_transcription() -> None:
    try:
        gateway = await request_gateway('status', timeout=TRANSCRIPTION_STATUS_TIMEOUT)
    except HTTPException:
        return  # The transcription upstream remains usable independently of its controller.
    if gateway.configured and gateway.state == 'stopped':
        raise HTTPException(409, 'Macmini ASR 网关未启动（已停止），请联系管理员到 管理 → 设置 → 语音 打开开关。')
