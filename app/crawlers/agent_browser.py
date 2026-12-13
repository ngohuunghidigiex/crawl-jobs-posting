import asyncio
import json
import logging
import os
import shutil
import uuid
from dataclasses import dataclass, field
from urllib.parse import urljoin

from app.config import Settings, get_settings
from app.security import SsrfBlockedError, validate_public_url, validate_url_syntax

logger = logging.getLogger(__name__)

# Single-roundtrip DOM extraction script executed inside the rendered page via `agent-browser eval --stdin`.
_EXTRACT_PAGE_JS = r"""
(() => {
  const clone = document.body ? document.body.cloneNode(true) : null;
  if (clone) {
    clone.querySelectorAll('script, style, noscript, svg, iframe').forEach((el) => el.remove());
  }
  const mainEl =
    (clone && (clone.querySelector('main') || clone.querySelector('article'))) || clone;
  const rawText = mainEl ? (mainEl.innerText || mainEl.textContent || '') : '';
  const text = rawText
    .split(/\r?\n/)
    .map((line) => line.replace(/\s+/g, ' ').trim())
    .filter(Boolean)
    .join('\n')
    .slice(0, 14000);

  const seen = new Set();
  const links = [];
  for (const a of document.querySelectorAll('a[href]')) {
    const href = (a.href || a.getAttribute('href') || '').trim();
    if (!href || seen.has(href)) continue;
    seen.add(href);
    const label = (a.innerText || a.textContent || a.getAttribute('aria-label') || '')
      .replace(/\s+/g, ' ')
      .trim()
      .slice(0, 200);
    links.push({ href, text: label });
    if (links.length >= 250) break;
  }

  for (const iframe of document.querySelectorAll('iframe[src]')) {
    const src = (iframe.src || iframe.getAttribute('src') || '').trim();
    if (!src || seen.has(src)) continue;
    seen.add(src);
    links.push({ href: src, text: 'embedded-ats-iframe' });
  }

  return JSON.stringify({
    url: window.location.href,
    title: (document.title || '').trim().slice(0, 255),
    text,
    links,
  });
})()
""".strip()


@dataclass(slots=True)
class RenderedPage:
    url: str
    title: str
    text: str
    links: list[tuple[str, str]] = field(default_factory=list)


class AgentBrowserClient:
    """
    SSRF-guarded wrapper around `vercel-labs/agent-browser` CLI for rendering JS/SPA career
    pages and job detail pages when static HTTP fetching returns empty shells or fails.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        validate_dns: bool = True,
    ) -> None:
        self.settings = settings or get_settings()
        self.validate_dns = validate_dns
        self._semaphore = asyncio.Semaphore(max(1, self.settings.agent_browser_concurrency))

    @property
    def binary_path(self) -> str | None:
        return shutil.which(self.settings.agent_browser_bin)

    @property
    def is_available(self) -> bool:
        return bool(self.settings.agent_browser_enabled and self.binary_path)

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.settings.agent_browser_executable_path.strip():
            env["AGENT_BROWSER_EXECUTABLE_PATH"] = self.settings.agent_browser_executable_path.strip()
        if self.settings.agent_browser_args.strip():
            env["AGENT_BROWSER_ARGS"] = self.settings.agent_browser_args.strip()
        return env

    async def _run_cli(
        self,
        args: list[str],
        *,
        stdin_bytes: bytes | None = None,
        timeout: float,
    ) -> tuple[int, str, str]:
        binary = self.binary_path
        if not binary:
            raise FileNotFoundError(f"{self.settings.agent_browser_bin} binary not found")

        proc = await asyncio.create_subprocess_exec(
            binary,
            *args,
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._build_env(),
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes),
                timeout=timeout,
            )
        except TimeoutError:
            proc.kill()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                pass
            raise
        return (
            proc.returncode or 0,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )

    async def render_page(self, url: str) -> RenderedPage | None:
        """Open URL in an isolated headless agent-browser session and extract rendered text + links."""
        if not self.is_available:
            return None

        try:
            safe_url = (
                await validate_public_url(url)
                if self.validate_dns
                else validate_url_syntax(url)
            )
        except SsrfBlockedError as exc:
            logger.debug("agent-browser SSRF blocked %s: %s", url, exc)
            return None

        session_id = f"txc-{uuid.uuid4().hex[:10]}"
        timeout = float(self.settings.agent_browser_timeout_seconds)
        base_args = ["--session", session_id]
        if self.settings.agent_browser_executable_path.strip():
            base_args.extend(["--executable-path", self.settings.agent_browser_executable_path.strip()])

        async with self._semaphore:
            try:
                rc, _out, err = await self._run_cli(
                    [*base_args, "open", safe_url],
                    timeout=timeout,
                )
                if rc != 0:
                    logger.debug("agent-browser open failed for %s (rc=%d): %s", safe_url, rc, err[:200])
                    return None

                # Best-effort wait for SPA hydration / XHR job listings (bounded short timeout)
                try:
                    await self._run_cli(
                        [*base_args, "wait", "--load", "networkidle"],
                        timeout=min(8.0, timeout / 2),
                    )
                except Exception:
                    # Some sites keep analytics/websockets open forever; continue to DOM extraction
                    try:
                        await self._run_cli([*base_args, "wait", "1500"], timeout=4.0)
                    except Exception:
                        pass

                rc, out, err = await self._run_cli(
                    [*base_args, "eval", "--stdin"],
                    stdin_bytes=_EXTRACT_PAGE_JS.encode("utf-8"),
                    timeout=min(15.0, timeout),
                )
                if rc != 0 or not out.strip():
                    logger.debug("agent-browser eval failed for %s (rc=%d): %s", safe_url, rc, err[:200])
                    return None

                return _parse_eval_page_output(out, fallback_url=safe_url)
            except TimeoutError:
                logger.warning("agent-browser timed out rendering %s after %.1fs", safe_url, timeout)
                return None
            except Exception as exc:
                logger.debug("agent-browser error rendering %s: %s", safe_url, exc)
                return None
            finally:
                try:
                    await self._run_cli([*base_args, "close"], timeout=5.0)
                except Exception:
                    pass


def _parse_eval_page_output(raw_stdout: str, *, fallback_url: str) -> RenderedPage | None:
    """Parse JSON string returned by `agent-browser eval --stdin` (handles double-encoded JSON)."""
    cleaned = raw_stdout.strip()
    if not cleaned:
        return None

    data: object = None
    # agent-browser eval prints either a JSON-quoted string ("{...}") or raw JSON ({...})
    for candidate in (cleaned, cleaned.splitlines()[-1].strip()):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, str):
                parsed = json.loads(parsed)
            if isinstance(parsed, dict):
                data = parsed
                break
        except json.JSONDecodeError:
            continue

    if not isinstance(data, dict):
        return None

    final_url = str(data.get("url") or fallback_url).strip() or fallback_url
    try:
        final_url = validate_url_syntax(final_url)
    except SsrfBlockedError:
        final_url = fallback_url

    title = str(data.get("title") or final_url).strip()[:255]
    text = str(data.get("text") or "").strip()

    links: list[tuple[str, str]] = []
    for item in data.get("links") or []:
        if not isinstance(item, dict):
            continue
        href = str(item.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        abs_url = urljoin(final_url, href)
        try:
            abs_url = validate_url_syntax(abs_url)
        except SsrfBlockedError:
            continue
        label = str(item.get("text") or "").strip()[:200]
        links.append((abs_url, label))

    if not text and not links:
        return None

    return RenderedPage(url=final_url, title=title, text=text, links=links)
