"""Step 1: collect a docs site's sections, politely.

Order of discovery: llms.txt, then sitemap.xml, then a same-site crawl under the root path.
Respects robots.txt, waits between requests, caps the page count and identifies itself.
"""
from __future__ import annotations

import ipaddress
import re
import socket
import time
import xml.etree.ElementTree as ET
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup, Tag

from .models import Section, text_hash

USER_AGENT = "KenlyBot/0.1 (+https://kenly.dev/bot)"
DROP = ["script", "style", "noscript", "nav", "header", "footer", "aside", "button", "svg", "form", "iframe"]
DROP_SELECTORS = ['[role="navigation"]', '[aria-hidden="true"]', ".copy", ".copy-button", ".sr-only", ".visually-hidden"]
BLOCKS = {"p", "li", "pre", "td", "th", "blockquote", "dd", "dt", "h1", "h2", "h3", "h4", "h5", "h6"}
HEADINGS = {"h1", "h2", "h3", "h4"}
MAX_SECTION_CHARS = 6000
SKIP_EXT = re.compile(r"\.(png|jpe?g|gif|svg|webp|ico|pdf|zip|gz|tgz|mp4|webm|css|js|json|xml|txt|woff2?)$", re.I)


class BlockedHost(httpx.HTTPError):
    pass


def public_only(request: httpx.Request) -> None:
    """Refuse requests (redirects included) to loopback, private, link-local or reserved addresses (SSRF guard)."""
    host = request.url.host
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise BlockedHost(f"cannot resolve {host}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise BlockedHost(f"{host} resolves to a non-public address")


@dataclass
class CollectResult:
    sections: list[Section]
    pages: dict[str, int] = field(default_factory=dict)  # page URL → HTTP status
    skipped: list[str] = field(default_factory=list)  # URLs refused by robots.txt or off-site
    source: str = ""  # llms.txt | sitemap | crawl


class Collector:
    def __init__(
        self,
        root: str,
        client: httpx.Client | None = None,
        max_pages: int = 500,
        delay: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        user_agent: str = USER_AGENT,
    ):
        if not root.startswith(("http://", "https://")):
            root = "https://" + root
        self.root = root.rstrip("/") + "/"
        self.origin = f"{urlparse(self.root).scheme}://{urlparse(self.root).netloc}"
        # Real runs only reach public addresses; tests pass their own client with a mock transport.
        self.client = client or httpx.Client(timeout=20, follow_redirects=True, event_hooks={"request": [public_only]}, max_redirects=5)
        self.client.headers["user-agent"] = user_agent
        self.max_pages = max_pages
        self.delay = delay
        self.sleep = sleep
        self.user_agent = user_agent
        self._last = 0.0
        self.robots = RobotFileParser()
        self.robots.parse([])

    # ── HTTP ──────────────────────────────────────────────────────────────────
    def _get(self, url: str) -> httpx.Response | None:
        wait = self._last + self.delay - time.monotonic()
        if wait > 0 and self._last:
            self.sleep(wait)
        self._last = time.monotonic()
        try:
            return self.client.get(url)
        except httpx.HTTPError:
            return None

    def _allowed(self, url: str) -> bool:
        return self.robots.can_fetch(self.user_agent, url)

    def _on_site(self, url: str) -> bool:
        return url.startswith(self.root) or url.rstrip("/") + "/" == self.root

    # ── Discovery ─────────────────────────────────────────────────────────────
    def _load_robots(self) -> None:
        r = self._get(urljoin(self.origin, "/robots.txt"))
        if r is not None and r.status_code == 200:
            self.robots.parse(r.text.splitlines())

    def _from_llms_txt(self) -> list[str]:
        for path in ("llms.txt",):
            for base in (self.root, self.origin + "/"):
                r = self._get(urljoin(base, path))
                if r is not None and r.status_code == 200 and "text/html" not in r.headers.get("content-type", ""):
                    links = re.findall(r"\]\((https?://[^)\s]+|/[^)\s]*)\)", r.text)
                    urls = [urljoin(base, u) for u in links]
                    urls = [u for u in urls if self._on_site(u)]
                    if urls:
                        return _dedupe(urls)
        return []

    def _from_sitemap(self) -> list[str]:
        r = self._get(urljoin(self.origin, "/sitemap.xml"))
        if r is None or r.status_code != 200:
            return []
        try:
            tree = ET.fromstring(r.content)
        except ET.ParseError:
            return []
        locs = [e.text.strip() for e in tree.iter() if e.tag.endswith("loc") and e.text]
        pages: list[str] = []
        for loc in locs:
            if loc.endswith(".xml"):  # sitemap index: one level deep
                sub = self._get(loc)
                if sub is not None and sub.status_code == 200:
                    try:
                        pages += [e.text.strip() for e in ET.fromstring(sub.content).iter() if e.tag.endswith("loc") and e.text]
                    except ET.ParseError:
                        pass
            else:
                pages.append(loc)
        return _dedupe([p for p in pages if self._on_site(p)])

    # ── Run ───────────────────────────────────────────────────────────────────
    def collect(self) -> CollectResult:
        self._load_robots()
        res = CollectResult(sections=[])
        queue: deque[str]
        seeds = self._from_llms_txt()
        if seeds:
            res.source, crawl = "llms.txt", False
        else:
            seeds = self._from_sitemap()
            res.source, crawl = ("sitemap", False) if seeds else ("crawl", True)
        queue = deque(seeds or [self.root])
        seen: set[str] = set()
        n = 0
        while queue and len(res.pages) < self.max_pages:
            url = urldefrag(queue.popleft())[0]
            if url in seen:
                continue
            seen.add(url)
            if not self._on_site(url) or SKIP_EXT.search(urlparse(url).path) and not url.endswith(".md"):
                continue
            if not self._allowed(url):
                res.skipped.append(url)
                continue
            r = self._get(url)
            if r is None:
                continue
            res.pages[url] = r.status_code
            if r.status_code != 200:
                continue
            ctype = r.headers.get("content-type", "")
            final = str(r.url).split("#")[0]
            if "markdown" in ctype or final.endswith(".md"):
                found = markdown_sections(final, r.text)
            elif "html" in ctype:
                found, links = html_sections(final, r.text)
                if crawl:
                    queue.extend(l for l in links if l not in seen)
            else:
                continue
            for s in found:
                n += 1
                res.sections.append(s.model_copy(update={"id": f"s{n}"}))
        return res


def _dedupe(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for u in urls:
        u = urldefrag(u)[0]
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _clean(s: str) -> str:
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", s)).strip()


def html_sections(page_url: str, html: str) -> tuple[list[Section], list[str]]:
    """Split a page into sections at h1–h4. Keeps code blocks; drops navigation and chrome."""
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"])
        if href.startswith("http"):
            links.append(urldefrag(href)[0])
    for tag in soup(DROP):
        tag.decompose()
    for sel in DROP_SELECTORS:
        for tag in soup.select(sel):
            tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.body or soup
    sections: list[Section] = []
    title, anchor, buf = (soup.title.get_text(" ", strip=True) if soup.title else page_url), None, []

    def flush() -> None:
        text = _clean("\n".join(buf))
        if len(text) >= 40:
            sections.append(Section(id="", page_url=page_url, anchor=anchor, title=title, text=text[:MAX_SECTION_CHARS], hash=text_hash(text)))

    for el in main.find_all(list(BLOCKS)):
        if not isinstance(el, Tag) or any(p.name in BLOCKS for p in el.parents if isinstance(p, Tag) and p is not el):
            continue
        if el.name in HEADINGS:
            flush()
            buf = []
            title = el.get_text(" ", strip=True)
            anchor = el.get("id") or (el.find(attrs={"id": True}) or {}).get("id") if isinstance(el, Tag) else None
            continue
        if el.name == "pre":
            buf.append("```\n" + el.get_text("", strip=False).strip("\n") + "\n```")
        else:
            buf.append(el.get_text(" ", strip=True))
    flush()
    return sections, _dedupe(links)


def github_slug(title: str) -> str:
    s = re.sub(r"[^\w\- ]", "", title.strip().lower())
    return re.sub(r" ", "-", s)


def markdown_sections(page_url: str, md: str) -> list[Section]:
    """Split Markdown at #–#### headings; anchors follow GitHub's slug rules."""
    sections: list[Section] = []
    title, anchor, buf, fence = page_url, None, [], False

    def flush() -> None:
        text = _clean("\n".join(buf))
        if len(text) >= 40:
            sections.append(Section(id="", page_url=page_url, anchor=anchor, title=title, text=text[:MAX_SECTION_CHARS], hash=text_hash(text)))

    for line in md.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
        m = None if fence else re.match(r"^(#{1,4})\s+(.+?)\s*#*$", line)
        if m:
            flush()
            buf = []
            title = m.group(2)
            anchor = github_slug(title)
        else:
            buf.append(line)
    flush()
    return sections
