"""Fetch API documentation safely.

The builder service fetches URLs that customers type in, so it must not be usable to
reach internal systems (SSRF). Every hop is checked against private address ranges.
Fetched text is untrusted data: it is passed to the model inside tags and never executed.
"""
from __future__ import annotations

import ipaddress
import json
import re
import socket
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

import requests

MAX_BYTES = 2_000_000
MAX_REDIRECTS = 3
USER_AGENT = "integration-builder/0.1 (docs reader)"


def assert_public_url(url: str) -> None:
    """Reject non-https URLs and hosts that resolve to private, loopback or link-local IPs.

    Note: a production service must also pin the resolved IP for the actual connection,
    otherwise DNS rebinding can slip past this check.
    """
    parts = urlparse(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"only https URLs are allowed: {url}")
    for info in socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP):
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError(f"{parts.hostname} resolves to a non-public address")


class _TextAndLinks(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.links: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip())


def _fetch(url: str) -> tuple[str, str]:
    for _ in range(MAX_REDIRECTS + 1):
        assert_public_url(url)
        resp = requests.get(
            url,
            headers={"User-Agent": USER_AGENT},
            timeout=20,
            stream=True,
            allow_redirects=False,
        )
        if resp.is_redirect:
            url = urljoin(url, resp.headers["Location"])
            continue
        resp.raise_for_status()
        body = resp.raw.read(MAX_BYTES + 1, decode_content=True)
        if len(body) > MAX_BYTES:
            raise ValueError(f"{url} is larger than {MAX_BYTES} bytes")
        return resp.headers.get("Content-Type", ""), body.decode(resp.encoding or "utf-8", "replace")
    raise ValueError("too many redirects")


def _summarize_openapi(spec: dict) -> str:
    """Compact an OpenAPI document to what the plan needs: servers, security, GET paths."""
    lines = [f"OpenAPI {spec.get('openapi')} servers={spec.get('servers')}"]
    lines.append(f"security={json.dumps(spec.get('components', {}).get('securitySchemes', {}))}")
    for path, ops in (spec.get("paths") or {}).items():
        op = (ops or {}).get("get")
        if op:
            params = [p.get("name") for p in op.get("parameters", []) if isinstance(p, dict)]
            lines.append(f"GET {path} | {op.get('summary', '')} | params={params} | security={op.get('security')}")
    return "\n".join(lines)


def load_source(source: str, follow: str | None = None, max_pages: int = 8) -> list[dict]:
    """Return [{url, text}] for a docs URL or local file, optionally following same-site links
    whose URL matches the `follow` regex."""
    path = Path(source)
    if path.exists():
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".json" and '"openapi"' in text[:2000]:
            text = _summarize_openapi(json.loads(text))
        return [{"url": f"file://{path.name}", "text": text}]

    pages: list[dict] = []
    queue, seen = [source], set()
    pattern = re.compile(follow) if follow else None
    origin = urlparse(source).netloc
    while queue and len(pages) < max_pages:
        url = urldefrag(queue.pop(0))[0]
        if url in seen:
            continue
        seen.add(url)
        content_type, raw = _fetch(url)
        if "json" in content_type and '"openapi"' in raw[:2000]:
            pages.append({"url": url, "text": _summarize_openapi(json.loads(raw))})
            continue
        parser = _TextAndLinks()
        parser.feed(raw)
        pages.append({"url": url, "text": "\n".join(parser.parts)})
        if pattern:
            for href in parser.links:
                nxt = urldefrag(urljoin(url, href))[0]
                if urlparse(nxt).netloc == origin and pattern.search(nxt) and nxt not in seen:
                    queue.append(nxt)
    return pages


def to_prompt_block(pages: list[dict], budget_chars: int = 180_000) -> str:
    """Wrap pages as clearly delimited, untrusted data for the model."""
    out, used = [], 0
    for page in pages:
        text = page["text"][: max(0, budget_chars - used)]
        if not text:
            break
        out.append(f'<doc url="{page["url"]}">\n{text}\n</doc>')
        used += len(text)
    return "<docs>\n" + "\n".join(out) + "\n</docs>"
