"""Outbound HTTP for provider connections.

Provider endpoints support HTTP and HTTPS. Private destinations require an
exact origin in `APP_ALLOWED_PRIVATE_ORIGINS` or an address in
`PROVIDER_ALLOWED_IP_RANGES` (comma-separated CIDRs). The latter also supports
proxy fake-IP ranges such as 198.18.0.0/15. Blocked requests are reported as
`provider_network` with the resolved address.
"""

import errno
import ipaddress
import json
import os
from collections.abc import Iterable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from open_webui.utils.apps import get_app_url_origin
from open_webui.utils.provider_errors import (
    ACTION_CHECK_SERVER_NETWORK,
    ACTION_REPLACE_KEY,
    ACTION_RETRY_LATER,
    CONNECTION,
    PROVIDER_NETWORK,
    REASON_ADDRESS_BLOCKED,
    REASON_CONNECTION_REFUSED,
    REASON_DNS_FAILURE,
    REASON_INVALID_CREDENTIALS,
    REASON_INVALID_RESPONSE,
    REASON_TIMEOUT,
    REASON_TLS_FAILURE,
    REASON_UNKNOWN,
    REASON_UPSTREAM_FAILURE,
    ProviderRequestError,
    category_for_status,
)

DEFAULT_TIMEOUT = 20
MAX_RESPONSE_BYTES = 2_000_000
ALLOWED_RANGES_ENV = 'PROVIDER_ALLOWED_IP_RANGES'


class ProviderAddressBlocked(Exception):
    """A hostname resolved to an address the security policy refuses to use."""

    def __init__(self, host: str, addresses: list[str]):
        self.host = host
        self.addresses = addresses
        super().__init__(f'Provider endpoint resolves to a prohibited address: {host}')


def validate_provider_url(url: str) -> bool:
    """Validate a provider endpoint and return whether its exact origin allows private addresses."""
    if not isinstance(url, str):
        raise ValueError('Invalid provider URL')
    origin = get_app_url_origin(url)
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or parsed.query:
        raise ValueError('Invalid provider URL')
    private_origins = {
        get_app_url_origin(value.strip())
        for value in os.getenv('APP_ALLOWED_PRIVATE_ORIGINS', '').split(',')
        if value.strip()
    }
    return origin in private_origins


def allowed_ip_networks() -> list:
    """Parse `PROVIDER_ALLOWED_IP_RANGES` into CIDR networks (empty by default)."""
    raw = os.getenv(ALLOWED_RANGES_ENV, '')
    networks = []
    for item in raw.split(','):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return networks


def is_public_ip_address(ip_address: str) -> bool:
    """Return whether an address is globally routable.

    Mirrors the upstream guard so provider traffic is not more permissive than
    the rest of the platform, while keeping the logic in a fork-owned module.
    """
    try:
        address = ipaddress.ip_address(ip_address)
    except ValueError:
        return False
    if not address.is_global or address.is_multicast:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        embedded = [address.ipv4_mapped, address.sixtofour]
        if address.teredo:
            embedded.extend(address.teredo)
        if address in ipaddress.ip_network('64:ff9b::/96') or address in ipaddress.ip_network('64:ff9b:1::/48'):
            return False
        return all(x is None or (x.is_global and not x.is_multicast) for x in embedded)
    return True


def is_explicitly_allowed(ip_address: str, networks: list) -> bool:
    """Return whether an address falls into an operator-allowed range."""
    try:
        address = ipaddress.ip_address(ip_address)
    except ValueError:
        return False
    for network in networks:
        if address.version == network.version and address in network:
            return True
    return False


class ProviderTCPConnector(aiohttp.TCPConnector):
    """TCP connector that refuses non-public destinations unless allowed."""

    def __init__(self, *, allow_private: bool = False, allowed_networks: list | None = None):
        super().__init__(use_dns_cache=False)
        self.allow_private = allow_private
        self.allowed_networks = allowed_networks if allowed_networks is not None else []

    def _check_addresses(self, host: str, addresses: Iterable[str]) -> None:
        if self.allow_private:
            return
        blocked = [
            address
            for address in addresses
            if not is_public_ip_address(address) and not is_explicitly_allowed(address, self.allowed_networks)
        ]
        if blocked:
            raise ProviderAddressBlocked(host, blocked)

    async def _resolve_host(self, host, port, traces=None):
        addresses = await super()._resolve_host(host, port, traces)
        self._check_addresses(host, (entry['host'] for entry in addresses))
        return addresses

    async def _wrap_create_connection(self, *args, addr_infos, req, **kwargs):
        # Apply the same policy to the socket targets, including literal addresses.
        self._check_addresses(req.url.raw_host, (address[4][0] for address in addr_infos))
        return await super()._wrap_create_connection(*args, addr_infos=addr_infos, req=req, **kwargs)


async def _read_bounded_body(response, limit: int = MAX_RESPONSE_BYTES) -> bytes:
    """Read through EOF, including chunked bodies, with a hard memory limit."""
    chunks = []
    size = 0
    async for chunk in response.content.iter_chunked(16384):
        size += len(chunk)
        if size > limit:
            raise ProviderRequestError(
                PROVIDER_NETWORK, 502, detail='Provider response is too large', retryable=False
            )
        chunks.append(chunk)
    return b''.join(chunks)


def _blocked_hint(host: str, addresses: list[str]) -> str:
    resolved = '、'.join(addresses[:4])
    return (
        f'地址 {host} 解析到 {resolved}，落在保留网段（代理的 fake-ip 常用该段），已被服务器安全策略拦截。'
        f'如确认该网段可信，请为服务设置环境变量 {ALLOWED_RANGES_ENV} 后重启；'
        '或改用 redir-host 模式 / HTTP 代理方式接入。'
    )


async def provider_request_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    method: str = 'GET',
    body: Any = None,
    params: dict | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    allowed_networks: list | None = None,
) -> Any:
    """Perform a provider request and return the decoded JSON body.

    Raises `ProviderRequestError` with one of the five categories on failure.
    """
    request_headers = dict(headers or {})
    if body is not None:
        request_headers['Content-Type'] = 'application/json'

    async with _provider_http_response(
        url, method, timeout=timeout, allowed_networks=allowed_networks,
        json=body, params=params, headers=request_headers,
    ) as response:
        raw = await _read_bounded_body(response)
        if response.status < 200 or response.status >= 300:
            raise ProviderRequestError(
                category_for_status(response.status),
                response.status,
                upstream_status=response.status,
                detail=_status_detail(response.status),
                retryable=response.status >= 500,
                reason=_reason_for_status(response.status),
                suggested_action=_action_for_status(response.status),
            )
        try:
            return json.loads(raw) if raw else {}
        except (ValueError, UnicodeDecodeError):
            raise ProviderRequestError(
                PROVIDER_NETWORK,
                502,
                detail='Provider returned an invalid response',
                hint='厂商返回的内容不是合法 JSON，请确认 API 地址指向正确的接口根路径。',
                retryable=False,
                reason=REASON_INVALID_RESPONSE,
                suggested_action=ACTION_CHECK_SERVER_NETWORK,
            ) from None


async def probe_provider_endpoint(url: str, *, timeout: int = DEFAULT_TIMEOUT) -> None:
    """Check whether a validated media endpoint responds to a credential-free HEAD."""
    async with _provider_http_response(url, 'HEAD', timeout=timeout):
        pass


@asynccontextmanager
async def _provider_http_response(
    url: str, method: str, *, timeout: int, allowed_networks: list | None = None, **request_kwargs
):
    allow_private = validate_provider_url(url.split('?', 1)[0])
    networks = allowed_networks if allowed_networks is not None else allowed_ip_networks()
    connector = ProviderTCPConnector(allow_private=allow_private, allowed_networks=networks)

    try:
        async with aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=timeout),
            trust_env=False,
        ) as session:
            async with session.request(
                method, url, allow_redirects=False, **request_kwargs
            ) as response:
                yield response
    except ProviderAddressBlocked as exc:
        raise ProviderRequestError(
            PROVIDER_NETWORK,
            502,
            detail='Provider endpoint resolves to a prohibited address',
            hint=_blocked_hint(exc.host, exc.addresses),
            reason=REASON_ADDRESS_BLOCKED,
            suggested_action=ACTION_CHECK_SERVER_NETWORK,
        ) from None
    except aiohttp.ClientSSLError:
        raise ProviderRequestError(
            CONNECTION,
            502,
            detail='Provider TLS verification failed',
            hint='与厂商的 TLS 握手失败，请检查证书链、服务器时间或中间代理。',
            reason=REASON_TLS_FAILURE,
            suggested_action=ACTION_CHECK_SERVER_NETWORK,
        ) from None
    except aiohttp.ClientConnectorDNSError:
        raise ProviderRequestError(
            CONNECTION,
            502,
            detail='Provider hostname could not be resolved',
            hint='服务器无法解析厂商域名，请检查 DNS 与 hosts 配置。',
            reason=REASON_DNS_FAILURE,
            suggested_action=ACTION_CHECK_SERVER_NETWORK,
        ) from None
    except TimeoutError:
        raise ProviderRequestError(
            CONNECTION,
            502,
            detail='Could not reach the provider',
            hint='连接供应商超时。请从 WebUI 服务器检查目标地址、网络和防火墙。',
            reason=REASON_TIMEOUT,
            suggested_action=ACTION_CHECK_SERVER_NETWORK,
        ) from None
    except aiohttp.ClientError as exc:
        refused = isinstance(exc, aiohttp.ClientConnectorError) and exc.os_error.errno == errno.ECONNREFUSED
        hint = (
            '目标端口拒绝连接。请确认供应商服务已启动，端口正确，并且服务监听在局域网地址上。'
            if refused
            else '无法连接供应商。请从 WebUI 服务器检查目标地址、网络和代理。'
        )
        raise ProviderRequestError(
            CONNECTION,
            502,
            detail='Could not reach the provider',
            hint=hint,
            reason=REASON_CONNECTION_REFUSED if refused else REASON_UNKNOWN,
            suggested_action=ACTION_CHECK_SERVER_NETWORK,
        ) from None


def _reason_for_status(status: int) -> str:
    if status == 401:
        return REASON_INVALID_CREDENTIALS
    if status == 403:
        return 'insufficient_permissions'
    if status == 402:
        return 'quota_exhausted'
    if status == 429:
        return 'rate_limited'
    return REASON_UPSTREAM_FAILURE


def _action_for_status(status: int) -> str:
    if status == 401:
        return ACTION_REPLACE_KEY
    if status == 403:
        return 'check_permissions'
    if status in (402, 429):
        return ACTION_RETRY_LATER
    return ACTION_RETRY_LATER


def _status_detail(status: int) -> str:
    if status in (401, 403):
        return 'Provider rejected the configured credentials or permissions'
    if status == 429:
        return 'Provider usage limit reached; wait or check your plan quota'
    if status == 402:
        return 'Provider quota or balance is insufficient'
    return f'Provider request failed with HTTP {status}'
