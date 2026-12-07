import asyncio
import hmac
import ipaddress
import socket
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import APIKeyHeader

from app.config import Settings, get_settings

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


class SsrfBlockedError(ValueError):
    """Raised when a URL resolves to a disallowed scheme, hostname, or non-public IP."""


def verify_api_key(
    provided: str | None = Security(api_key_header),
    settings: Settings = Depends(get_settings),
) -> str:
    expected = settings.crawler_api_key
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="CRAWLER_API_KEY is not configured",
        )
    if not provided or not hmac.compare_digest(provided.strip(), expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key",
        )
    return provided


def is_public_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_url_syntax(url: str) -> str:
    """Validate URL syntax synchronously (https only, no localhost/raw private IPs)."""
    if not url or not url.strip():
        raise SsrfBlockedError("Empty URL")
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise SsrfBlockedError(f"Only https:// URLs are allowed (got {parsed.scheme!r})")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise SsrfBlockedError("Missing hostname")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local") or host.endswith(".internal"):
        raise SsrfBlockedError(f"Disallowed hostname: {host}")
    if parsed.port is not None and parsed.port not in {443, 8443}:
        raise SsrfBlockedError(f"Disallowed port: {parsed.port}")

    # Direct IP literal check
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not is_public_ip(host):
            raise SsrfBlockedError(f"Disallowed non-public IP literal: {host}")

    return cleaned


async def validate_public_url(url: str) -> str:
    """Validate URL syntax and verify all DNS-resolved IP addresses are globally routable."""
    cleaned = validate_url_syntax(url)
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").strip().lower().rstrip(".")

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SsrfBlockedError(f"DNS resolution failed for {host}: {exc}") from exc

    if not infos:
        raise SsrfBlockedError(f"No DNS records returned for {host}")

    for info in infos:
        ip_str = info[4][0]
        if not is_public_ip(ip_str):
            raise SsrfBlockedError(f"Host {host} resolved to non-public IP {ip_str}")

    return cleaned
