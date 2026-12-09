import logging
from urllib.parse import urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

from app.config import Settings, get_settings
from app.security import SsrfBlockedError, validate_public_url

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": "TalentXJobCrawler/1.0 (+https://talentx.asia)",
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

MAX_REDIRECTS = 5


class SafeHttpFetcher:
    """SSRF-guarded async HTTP client with redirect validation and response size cap."""

    def __init__(
        self,
        settings: Settings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        validate_dns: bool = True,
    ) -> None:
        self.settings = settings or get_settings()
        self.transport = transport
        self.validate_dns = validate_dns
        self._shared_client: httpx.AsyncClient | None = None

    def _build_client(self) -> httpx.AsyncClient:
        timeout = httpx.Timeout(
            connect=self.settings.fetch_connect_timeout_seconds,
            read=self.settings.fetch_read_timeout_seconds,
            write=self.settings.fetch_read_timeout_seconds,
            pool=self.settings.fetch_connect_timeout_seconds,
        )
        return httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            transport=self.transport,
            headers=dict(DEFAULT_HEADERS),
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=15),
        )

    async def __aenter__(self) -> "SafeHttpFetcher":
        if self._shared_client is None:
            self._shared_client = self._build_client()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._shared_client is not None:
            await self._shared_client.aclose()
            self._shared_client = None

    async def get_text(self, url: str, accept: str | None = None) -> tuple[str, str]:
        """Fetch URL safely and return (final_url, body_text)."""
        final_url, content = await self._get_bytes(
            url, accept=accept, max_bytes=self.settings.fetch_max_bytes
        )
        return final_url, content.decode("utf-8", errors="replace")

    async def get_json(self, url: str) -> tuple[str, object]:
        final_url, content = await self._get_bytes(
            url, accept="application/json", max_bytes=self.settings.fetch_max_json_bytes
        )
        import json

        return final_url, json.loads(content.decode("utf-8", errors="replace"))

    async def _get_bytes(
        self, url: str, accept: str | None = None, max_bytes: int | None = None
    ) -> tuple[str, bytes]:
        byte_limit = max_bytes or self.settings.fetch_max_bytes
        req_headers = {"Accept": accept} if accept else None

        if self._shared_client is not None:
            return await self._fetch_with_client(self._shared_client, url, req_headers, byte_limit)

        async with self._build_client() as client:
            return await self._fetch_with_client(client, url, req_headers, byte_limit)

    async def _fetch_with_client(
        self,
        client: httpx.AsyncClient,
        url: str,
        req_headers: dict[str, str] | None,
        byte_limit: int,
    ) -> tuple[str, bytes]:
        current_url = url
        for _ in range(MAX_REDIRECTS + 1):
            if self.validate_dns:
                current_url = await validate_public_url(current_url)
            else:
                from app.security import validate_url_syntax

                current_url = validate_url_syntax(current_url)

            async with client.stream("GET", current_url, headers=req_headers) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("location")
                    if not location:
                        raise httpx.HTTPStatusError(
                            "Redirect without location header",
                            request=resp.request,
                            response=resp,
                        )
                    next_url = urljoin(current_url, location)
                    # Some reverse proxies emit http:// on same-host 301s before upgrading back to https://
                    cur_parsed = urlparse(current_url)
                    nxt_parsed = urlparse(next_url)
                    if (
                        cur_parsed.scheme == "https"
                        and nxt_parsed.scheme == "http"
                        and (nxt_parsed.hostname or "").lower() == (cur_parsed.hostname or "").lower()
                        and nxt_parsed.port in {None, 80}
                    ):
                        next_url = urlunparse(nxt_parsed._replace(scheme="https", netloc=nxt_parsed.hostname or ""))
                    current_url = next_url
                    continue

                resp.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > byte_limit:
                        chunks.append(chunk[: byte_limit - (total - len(chunk))])
                        break
                    chunks.append(chunk)
                return current_url, b"".join(chunks)

        raise SsrfBlockedError(f"Too many redirects fetching {url}")


def html_to_clean_text(html: str, max_chars: int = 16_000) -> str:
    """Convert raw HTML (ATS description or career page) into clean readable JD text."""
    if not html or not html.strip():
        return ""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header", "iframe"]):
        tag.decompose()

    # Prefer main/article content if present and substantial
    main_el = soup.find("main") or soup.find("article") or soup.body or soup
    lines: list[str] = []
    for raw_line in main_el.get_text("\n", strip=True).splitlines():
        line = " ".join(raw_line.split()).strip()
        if line:
            lines.append(line)
    text = "\n".join(lines)
    return text[:max_chars].strip()
