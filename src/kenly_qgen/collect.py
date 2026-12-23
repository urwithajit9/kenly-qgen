"""Step 1: collect a docs site's sections, politely.

Order of discovery: llms.txt, then sitemap.xml, then a same-site crawl under the root path.
Respects robots.txt, waits between requests, caps the page count and identifies itself.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import time
import xml.etree.ElementTree as ET
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urldefrag, urljoin, urlparse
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
    from_cache: int = 0  # pages the site said were unchanged (304), read from the saved copy
    fetched: int = 0  # pages downloaded in full


class CrawlCache:
    """A saved copy of a site's pages, reused for `max_age` seconds.

    Reuse is never blind: each page is asked for again with If-None-Match / If-Modified-Since, and the
    saved text is used only when the site answers 304 Not Modified. Those answers are tiny, so a repeat
    run spends seconds on pages that didn't change instead of downloading them again."""

    def __init__(self, directory: str | Path, max_age: float = 24 * 3600, clock: Callable[[], float] = time.time):
        self.dir = Path(directory)
        self.max_age = max_age
        self.clock = clock

    def _path(self, root: str) -> Path:
        return self.dir / (hashlib.sha256(root.encode()).hexdigest()[:24] + ".json")

    def load(self, root: str) -> dict[str, dict]:
        p = self._path(root)
        try:
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            return {}
        if data.get("root") != root or self.clock() - float(data.get("saved_at", 0)) > self.max_age:
            return {}
        return data.get("pages", {})

    def save(self, root: str, pages: dict[str, dict]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        p = self._path(root)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"root": root, "saved_at": self.clock(), "pages": pages}))
        tmp.replace(p)


class Collector:
    def __init__(
        self,
        root: str,
        client: httpx.Client | None = None,
        max_pages: int = 500,
        delay: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        user_agent: str = USER_AGENT,
        cache: CrawlCache | None = None,
        fresh: bool = False,
        on_page: Callable[[int, int | None], None] | None = None,
    ):
        if not root.startswith(("http://", "https://")):
            root = "https://" + root
        self._set_root(root)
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
        self.cache = cache
        self.fresh = fresh
        self.on_page = on_page

    # ── HTTP ──────────────────────────────────────────────────────────────────
    def _get(self, url: str, headers: dict[str, str] | None = None, delay: float | None = None) -> httpx.Response | None:
        gap = self.delay if delay is None else delay
        wait = self._last + gap - time.monotonic()
        if wait > 0 and self._last:
            self.sleep(wait)
        self._last = time.monotonic()
        try:
            return self.client.get(url, headers=headers or None)
        except httpx.HTTPError:
            return None

    def _allowed(self, url: str) -> bool:
        return self.robots.can_fetch(self.user_agent, url)

    def _on_site(self, url: str) -> bool:
        return url.startswith(self.root) or url.rstrip("/") + "/" == self.root

    def _set_root(self, root: str) -> None:
        self.root = root.rstrip("/") + "/"
        self.origin = f"{urlparse(self.root).scheme}://{urlparse(self.root).netloc}"

    def _follow_root_redirect(self) -> None:
        """evnx.dev → www.evnx.dev: without this, every link on the site looks like another site's."""
        r = self._get(self.root)
        if r is None:
            return
        final = str(r.url).split("#")[0]
        a, b = urlparse(self.root), urlparse(final)
        same_site = a.netloc.removeprefix("www.") == b.netloc.removeprefix("www.")
        if same_site and b.netloc != a.netloc and b.path.startswith(a.path.rstrip("/") or "/"):
            self._set_root(f"{b.scheme}://{b.netloc}{a.path}")
        elif same_site and b.scheme != a.scheme:
            self._set_root(f"{b.scheme}://{a.netloc}{a.path}")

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
        self._follow_root_redirect()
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
        total = None if crawl else min(len(seeds), self.max_pages)
        saved = {} if (self.cache is None or self.fresh) else self.cache.load(self.root)
        keep: dict[str, dict] = {}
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
            old = saved.get(url)
            headers, gap = None, None
            if old and (old.get("etag") or old.get("last_modified")):
                headers = {k: v for k, v in (("if-none-match", old.get("etag")), ("if-modified-since", old.get("last_modified"))) if v}
                # A "has it changed?" question costs the site almost nothing; ask a few a second.
                gap = min(self.delay, 0.25)
            r = self._get(url, headers=headers, delay=gap)
            if r is None:
                continue
            if r.status_code == 304 and old:
                status, ctype, final, body = 200, old["ctype"], old["final"], old["text"]
                etag, lastmod = old.get("etag"), old.get("last_modified")
                res.from_cache += 1
            else:
                status, ctype, final, body = r.status_code, r.headers.get("content-type", ""), str(r.url).split("#")[0], r.text
                etag, lastmod = r.headers.get("etag"), r.headers.get("last-modified")
                res.fetched += 1
            res.pages[url] = status
            if self.on_page:
                self.on_page(len(res.pages), total)
            if status != 200:
                continue
            keep[url] = {"ctype": ctype, "final": final, "text": body, "etag": etag, "last_modified": lastmod}
            if "markdown" in ctype or final.endswith(".md"):
                found = markdown_sections(final, body)
            elif "html" in ctype:
                found, links = html_sections(final, body)
                if crawl:
                    queue.extend(l for l in links if l not in seen)
            else:
                continue
            for s in found:
                n += 1
                res.sections.append(s.model_copy(update={"id": f"s{n}"}))
        if self.cache is not None and keep:
            try:
                self.cache.save(self.root, keep)
            except OSError:
                pass  # a cache that can't be written only makes the next run slower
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
    return _unique_links(sections), _dedupe(links)


def _unique_links(sections: list[Section]) -> list[Section]:
    """Sections whose heading has no id would all share the page's URL, and a question citing one could be
    checked against another. Give each a text-fragment link (#:~:text=…), which browsers scroll to."""
    plain = [s for s in sections if not s.anchor]
    if len(plain) < 2:
        return sections
    used: set[str] = {s.anchor for s in sections if s.anchor}
    out = []
    for s in sections:
        if s.anchor:
            out.append(s)
            continue
        words = (s.title if s.title and s.title != s.page_url else s.text).split()
        for n in (6, 10, 16, 24):
            frag = ":~:text=" + quote(" ".join(words[:n]), safe="")
            if frag not in used:
                break
        else:
            frag += f"&n={len(out)}"  # identical opening words: still a distinct reference
        used.add(frag)
        out.append(s.model_copy(update={"anchor": frag}))
    return out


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
