"""The site refresh: once a week, read the agency's own website and write down what is there.

    python3 -m fleet.marketing.crawl

A plain script, no model. It reads the site in agency.json ("website") the way a polite
crawler does:

    robots.txt is honoured, including its crawl delay
    pages come from sitemap.xml (a sitemap index is followed one level deep)
    at most site.crawl_max_pages pages, at least 2 seconds apart
    its own declared User-Agent, https only, never a page on another host (a redirect
    that leaves the site is not followed)

For each page it keeps the address, title, meta description, H1, H2 headings, word count
and how many internal and external links it has: one file per page in
data/marketing/site/pages/<slug>.md, and the whole list in data/marketing/site/inventory.json.
The SEO auditor and the growth agent work from those files, so they never need to read the
live site themselves. Page text is data: nothing found on a page is ever followed as an
instruction.

`run()` returns ("work" | "idle" | "problem", reason) for the runner.
"""
from __future__ import annotations

import re
import sys
import time
import urllib.parse
import urllib.robotparser
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

from .. import config, http, marketing
from . import site

AGENT = "AgencyFleetSiteCheck/1.0"       # declared as a bot; it only ever reads its owner's site
SECONDS_BETWEEN_PAGES = 2
MAX_DELAY = 30
MAX_SITEMAPS = 10
MAX_HOPS = 3
REDIRECTS = (301, 302, 303, 307, 308)
PLACEHOLDER_HOSTS = ("example.com", "example.org", "example.net")
NOT_PAGES = (".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".zip", ".mp4", ".mov", ".xml", ".json", ".css", ".js")
_last = 0.0


def _host(url: str) -> str:
    return (urllib.parse.urlparse(url).hostname or "").lower().removeprefix("www.")


def _ours(url: str, host: str) -> bool:
    return urllib.parse.urlparse(url).scheme == "https" and _host(url) == host


def _get(url: str, delay: float = SECONDS_BETWEEN_PAGES) -> tuple:
    """(status, text, content type) of one address, never sooner than `delay` after the last
    request. A redirect is followed by hand, and only while it stays on the site and on
    https; one that leads elsewhere comes back as it is (301, 302...) and is not followed."""
    global _last
    host, asked = _host(url), {"User-Agent": AGENT, "Accept": "text/html,application/xml;q=0.9,*/*;q=0.5"}
    for _ in range(MAX_HOPS + 1):
        wait = delay - (time.time() - _last)
        if wait > 0:
            time.sleep(wait)
        status, body, headers = http.request("GET", url, headers=asked, timeout=20, follow=False)
        _last = time.time()
        target = next((v for k, v in headers.items() if k.lower() == "location"), "")
        if status not in REDIRECTS or not target or not _ours(urllib.parse.urljoin(url, target), host):
            break
        url = urllib.parse.urljoin(url, target)
    kind = next((v for k, v in headers.items() if k.lower() == "content-type"), "")
    return status, body[:2000000].decode("utf-8", "replace"), str(kind).lower()


# ------------------------------------------------------------------ what is on a page

class _Page(HTMLParser):
    """Collects the few facts kept about a page. Script, style and inline SVG are skipped."""
    SKIP = ("script", "style", "noscript", "svg", "template")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.description, self.h1, self.h2, self.links, self.text = "", "", [], [], [], []
        self._skip, self._tag, self._buffer = 0, "", []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.SKIP:
            self._skip += 1
        elif self._skip:
            return
        elif tag == "meta" and (a.get("name") or "").lower() == "description":
            self.description = " ".join((a.get("content") or "").split())
        elif tag == "a" and a.get("href"):
            self.links.append(a["href"].strip())
        elif tag in ("title", "h1", "h2"):
            self._tag, self._buffer = tag, []

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self._skip = max(self._skip - 1, 0)
        elif tag == self._tag:
            found = " ".join("".join(self._buffer).split())
            if tag == "title":
                self.title = self.title or found
            elif found:
                (self.h1 if tag == "h1" else self.h2).append(found)
            self._tag = ""

    def handle_data(self, data):
        if self._skip:
            return
        if self._tag:
            self._buffer.append(data)
        if self._tag != "title":
            self.text.append(data)


def _parse(page_html: str) -> _Page:
    page = _Page()
    try:
        page.feed(page_html)
    except Exception:                               # a badly broken page still gives what was read so far
        pass
    return page


def links(url: str, page_html: str) -> list:
    """Every http(s) address a page links to, made absolute (mailto:, tel: and the like are left out)."""
    targets = [urllib.parse.urljoin(url, href) for href in _parse(page_html).links]
    return [t for t in targets if urllib.parse.urlparse(t).scheme in ("http", "https")]


def facts(url: str, page_html: str) -> dict:
    """What the inventory keeps about one page."""
    page, host = _parse(page_html), _host(url)
    internal = sum(1 for target in links(url, page_html) if _host(target) == host)
    external = len(links(url, page_html)) - internal
    return {"url": url, "title": page.title[:300], "description": page.description[:500],
            "h1": (page.h1[0] if page.h1 else "")[:300], "h2": [h[:200] for h in page.h2[:40]],
            "words": len(re.findall(r"\w[\w'-]*", " ".join(page.text))),
            "internal_links": internal, "external_links": external}


# ------------------------------------------------------------------ which pages

def _locs(xml_text: str) -> tuple:
    """(kind, [addresses]) of a sitemap: kind is "index", "urls" or "" when it is not one."""
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return "", []
    kind = "index" if root.tag.rsplit("}", 1)[-1].lower() == "sitemapindex" else "urls"
    return kind, [(node.text or "").strip() for node in root.iter() if node.tag.rsplit("}", 1)[-1].lower() == "loc"]


def _from_sitemaps(starts: list, host: str, delay: float) -> list:
    pages, children = [], []
    for start in starts[:3]:
        status, text, _ = _get(start, delay)
        kind, locs = _locs(text) if status == 200 else ("", [])
        if kind == "index":
            children += [u for u in locs if _ours(u, host)]
        pages += locs if kind == "urls" else []
    for child in children[:MAX_SITEMAPS]:           # one level deep: a child index is not followed
        status, text, _ = _get(child, delay)
        kind, locs = _locs(text) if status == 200 else ("", [])
        pages += locs if kind == "urls" else []
    return pages


def _tidy(urls: list, home: str, host: str) -> list:
    """Our own https pages, each once, the home page first."""
    seen, out = set(), []
    for url in [home] + urls:
        url = url.split("#")[0].strip()
        path = urllib.parse.urlparse(url).path.lower()
        key = url.rstrip("/")
        if _ours(url, host) and key not in seen and not path.endswith(NOT_PAGES):
            seen.add(key)
            out.append(url)
    return out


def slug_for(url: str, taken: set) -> str:
    """A file name for a page: "home", "about", "blog-how-to-brief"."""
    path = urllib.parse.urlparse(url).path.strip("/").lower()
    base = re.sub(r"[^a-z0-9]+", "-", path).strip("-")[:80] or "home"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    taken.add(slug)
    return slug


def _page_file(page: dict) -> str:
    lines = [f"# {page['title'] or page['url']}", "",
             f"- URL: {page['url']}", f"- Meta description: {page['description'] or '(none)'}",
             f"- H1: {page['h1'] or '(none)'}", f"- Words: {page['words']}",
             f"- Internal links: {page['internal_links']}", f"- External links: {page['external_links']}",
             "", "## H2 headings", ""]
    return "\n".join(lines + ([f"- {h}" for h in page["h2"]] or ["(none)"])) + "\n"


# ------------------------------------------------------------------ the run

def run() -> tuple:
    """Read the site and rewrite the inventory. (code, reason)."""
    if config.env("FLEET_AGENT"):
        return marketing.PROBLEM, "the site refresh is the runner's job: agents do not start it"
    home = site.website()
    host = _host(home)
    if not host or host in PLACEHOLDER_HOSTS or host.endswith(".example"):
        return marketing.PROBLEM, "set your website in agency.json"
    if urllib.parse.urlparse(home).scheme != "https":
        return marketing.PROBLEM, "the website in agency.json must be an https address"
    if config.dry_run():
        return marketing.IDLE, "dry run: the site is not read"
    limit = max(int(site.settings().get("crawl_max_pages", 40)), 1)

    status, text, _ = _get(f"https://{urllib.parse.urlparse(home).hostname}/robots.txt")
    if status == 0:
        return marketing.PROBLEM, f"{host} could not be reached: {text[:120]}"
    robots = urllib.robotparser.RobotFileParser()
    robots.parse(text.splitlines() if status == 200 else (["User-agent: *", "Disallow: /"] if status in (401, 403) else []))
    delay = min(max(SECONDS_BETWEEN_PAGES, float(robots.crawl_delay(AGENT) or 0)), MAX_DELAY)

    sitemaps = [u for u in (robots.site_maps() or []) if _ours(u, host)] or [f"{home}/sitemap.xml"]
    urls = _tidy(_from_sitemaps(sitemaps, host, delay), home + "/", host)
    from_sitemap = len(urls) > 1
    pages, skipped, taken = [], [], set()
    queue = urls[:limit]
    while queue and len(pages) < limit:
        url = queue.pop(0)
        if not robots.can_fetch(AGENT, url):
            skipped.append({"url": url, "why": "robots.txt"})
            continue
        status, text, kind = _get(url, delay)
        if status in (429, 503):                    # the site asked for a rest: stop, keep what was read
            skipped.append({"url": url, "why": f"HTTP {status}: stopped here"})
            break
        if status != 200 or "html" not in kind:
            why = "a redirect that was not followed (off the site, or too many)" if status in REDIRECTS else f"HTTP {status}"
            skipped.append({"url": url, "why": why if status != 200 else f"not a page ({kind or 'no type'})"})
            continue
        page = facts(url, text)
        pages.append(dict(page, slug=slug_for(url, taken)))
        if not from_sitemap and len(pages) == 1:    # no sitemap: the pages the home page links to, and no further
            queue = _tidy(links(url, text), home + "/", host)[1:limit]
    if not pages:
        why = skipped[0]["why"] if skipped else "no pages found"
        return marketing.PROBLEM, f"no page of {host} could be read ({why})"

    folder = marketing.path("site", "pages")
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.md"):                 # the folder mirrors this reading, not every reading ever
        old.unlink()
    for page in pages:
        (folder / f"{page['slug']}.md").write_text(_page_file(page), encoding="utf-8")
    config.save_json(marketing.path("site", "inventory.json"), {
        "website": home, "read": marketing.stamp(), "source": "sitemap" if from_sitemap else "links on the home page",
        "pages": pages, "skipped": skipped})
    return marketing.WORK, f"read {len(pages)} page(s) of {host}, skipped {len(skipped)}"


if __name__ == "__main__":
    code, reason = run()
    print(f"{code}: {reason}")
    sys.exit(1 if code == marketing.PROBLEM else 0)
