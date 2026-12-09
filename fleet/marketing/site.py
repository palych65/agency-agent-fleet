"""The website: settings, and the three ways a post or a page reaches it.

`agents/config.json` says where the marketing agents publish ("site") and how. Pick one
adapter:

    folder     writes <slug>.md with front matter into a folder, for a static site
               generator to build from. No network.
    wordpress  the REST API with an application password (WP_USER, WP_APP_PASSWORD in
               .env). New content arrives with the status in the settings, "draft" unless
               you change it. A page whose slug already exists is updated.
    webhook    POSTs the post as JSON to SITE_WEBHOOK_URL, signed with
               SITE_WEBHOOK_SECRET when there is one. For any other site.

Nothing here decides *whether* to publish: publish.py and pages.py hold the guards and
call `publish_post` or `publish_page` last. In a dry run (FLEET_DRY_RUN=1, or
FLEET_OFFLINE=1) the adapter is never reached: what would have gone out is written to
data/outbox/site.jsonl and the address the content would have had is returned.

`markdown_to_html` is a small converter for the adapters that need HTML. It escapes the
text first, so nothing an agent wrote can arrive on the site as markup or script.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
from pathlib import Path

from .. import config, http, marketing

DEFAULTS = {
    "adapter": "folder",
    "folder": {"posts_dir": "data/site/posts", "pages_dir": "data/site/pages"},
    "wordpress": {"base_url": "", "status": "draft"},
    "max_posts_per_day": 1,
    "max_pages_per_week": 2,
    "crawl_max_pages": 40,
}
MARKETING_DEFAULTS = {"review_rounds": 2}
WP_STATUSES = ("draft", "pending", "private", "publish")


class SiteError(Exception):
    """The site could not be changed. The message is safe to show: it never holds a secret."""


# ------------------------------------------------------------------ settings

def _file() -> dict:
    data = config.load_json(config.ROOT / "agents" / "config.json", {})
    return data if isinstance(data, dict) else {}


def _over(defaults: dict, own) -> dict:
    """`own` on top of `defaults`, one section at a time; "_comment" keys are dropped."""
    merged = dict(defaults)
    for key, value in (own if isinstance(own, dict) else {}).items():
        if key.startswith("_"):
            continue
        both = isinstance(value, dict) and isinstance(merged.get(key), dict)
        merged[key] = _over(merged[key], value) if both else value
    return merged


def settings() -> dict:
    """The "site" section of agents/config.json over sane defaults."""
    return _over(DEFAULTS, _file().get("site"))


def marketing_settings() -> dict:
    """The "marketing" section of agents/config.json (review rounds)."""
    return _over(MARKETING_DEFAULTS, _file().get("marketing"))


def agent_settings(name: str) -> dict:
    """An agent's own entry in agents/config.json ({} when it has none)."""
    return _over({}, (_file().get("agents") or {}).get(name))


def website() -> str:
    return str(config.agency().get("website") or "").strip().rstrip("/")


def public_url(kind: str, slug: str) -> str:
    """Where a post or a page lives on the site."""
    return f"{website()}/blog/{slug}" if kind == "post" else f"{website()}/{slug}"


# ------------------------------------------------------------------ publishing

def publish_post(meta: dict, markdown: str) -> str:
    """Put a blog post on the site. Returns its address. Raises SiteError."""
    return _publish("post", meta, markdown)


def publish_page(meta: dict, markdown: str) -> str:
    """Put a page on the site. Returns its address. Raises SiteError."""
    return _publish("page", meta, markdown)


def _publish(kind: str, meta: dict, markdown: str) -> str:
    slug = str(meta.get("slug") or "")
    if not marketing.SLUG_RE.match(slug):
        raise SiteError(f"'{slug}' is not a slug (lowercase letters, digits and hyphens)")
    if not str(meta.get("title") or "").strip():
        raise SiteError("the title is missing")
    s = settings()
    adapter = str(s.get("adapter") or "folder")
    if adapter not in ADAPTERS:
        raise SiteError(f"unknown site adapter '{adapter}' (use folder, wordpress or webhook)")
    if config.dry_run():
        config.record("site", {"adapter": adapter, "kind": kind, "slug": slug, "title": meta.get("title", ""),
                               "description": meta.get("description", ""), "url": public_url(kind, slug),
                               "markdown": markdown})
        return public_url(kind, slug)
    return ADAPTERS[adapter](kind, meta, markdown, s)


def _folder(kind: str, meta: dict, markdown: str, s: dict) -> str:
    key = "posts_dir" if kind == "post" else "pages_dir"
    name = str((s.get("folder") or {}).get(key) or "").strip()
    if not name:
        raise SiteError(f"site.folder.{key} is not set in agents/config.json")
    target = Path(name).expanduser()
    if not target.is_absolute():
        target = config.ROOT / target
    try:
        target.mkdir(parents=True, exist_ok=True)
        head = ["---", f"title: {json.dumps(str(meta['title']), ensure_ascii=False)}",
                f"date: {meta.get('date') or marketing.now().date().isoformat()}",
                f"description: {json.dumps(str(meta.get('description') or ''), ensure_ascii=False)}",
                f"slug: {meta['slug']}", "---"]
        (target / f"{meta['slug']}.md").write_text("\n".join(head) + f"\n\n{markdown.strip()}\n", encoding="utf-8")
    except OSError as e:
        raise SiteError(f"could not write to {target}: {e}") from None
    return public_url(kind, meta["slug"])


def _wp_check(status: int, body, doing: str, secret: str) -> None:
    if status in (200, 201):
        return
    detail = body.get("message") if isinstance(body, dict) else body
    detail = str(detail or "").replace(secret, "***")[:200]
    if status == 0:
        raise SiteError(f"WordPress could not be reached to {doing}: {detail}")
    if status in (401, 403):
        raise SiteError(f"WordPress refused to {doing} (HTTP {status}): check WP_USER, WP_APP_PASSWORD "
                        "and that this user may edit posts and pages")
    raise SiteError(f"WordPress answered HTTP {status} when asked to {doing}: {detail}")


def _wordpress(kind: str, meta: dict, markdown: str, s: dict) -> str:
    wp = s.get("wordpress") or {}
    base = str(wp.get("base_url") or "").strip().rstrip("/")
    user, password = config.env("WP_USER"), config.env("WP_APP_PASSWORD")
    status_wanted = str(wp.get("status") or "draft")
    if not base.startswith("https://"):
        raise SiteError("site.wordpress.base_url must be the https address of the WordPress site")
    if not user or not password:
        raise SiteError("WP_USER and WP_APP_PASSWORD are not set in .env")
    if status_wanted not in WP_STATUSES:
        raise SiteError(f"site.wordpress.status must be one of: {', '.join(WP_STATUSES)}")
    auth = {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")}
    endpoint = f"{base}/wp-json/wp/v2/{'posts' if kind == 'post' else 'pages'}"
    payload = {"title": str(meta["title"]), "content": markdown_to_html(markdown),
               "excerpt": str(meta.get("description") or ""), "slug": meta["slug"], "status": status_wanted}
    if kind == "page":                              # the same page again is an update, never a second copy
        status, found = http.get_json(endpoint, params={"slug": meta["slug"], "status": "any"}, headers=auth)
        _wp_check(status, found, "look the page up", password)
        if isinstance(found, list) and found and isinstance(found[0], dict) and found[0].get("id"):
            endpoint += f"/{int(found[0]['id'])}"
    status, body = http.post_json(endpoint, payload, headers=auth, timeout=30)
    _wp_check(status, body, f"save the {kind}", password)
    link = body.get("link") if isinstance(body, dict) else ""
    return str(link or public_url(kind, meta["slug"]))


def _webhook(kind: str, meta: dict, markdown: str, s: dict) -> str:
    url, secret = config.env("SITE_WEBHOOK_URL"), config.env("SITE_WEBHOOK_SECRET")
    if not url.startswith("https://"):
        raise SiteError("SITE_WEBHOOK_URL is not set to an https address in .env")
    body = json.dumps({"kind": kind, "title": str(meta["title"]), "slug": meta["slug"],
                       "description": str(meta.get("description") or ""), "markdown": markdown,
                       "html": markdown_to_html(markdown)}, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if secret:                                      # the receiver recomputes this over the exact bytes it got
        headers["X-Fleet-Signature"] = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    status, answer, _ = http.request("POST", url, data=body, headers=headers, timeout=30)
    if not 200 <= status < 300:                     # the address may carry a token, so it is never repeated here
        raise SiteError(f"the site webhook answered HTTP {status}" if status else "the site webhook could not be reached")
    try:
        reply = json.loads(answer.decode("utf-8", "replace"))
    except ValueError:
        reply = {}
    link = reply.get("url") if isinstance(reply, dict) else ""
    return str(link or public_url(kind, meta["slug"]))


ADAPTERS = {"folder": _folder, "wordpress": _wordpress, "webhook": _webhook}


# ------------------------------------------------------------------ markdown to HTML

_SAFE_LINK = re.compile(r"^(?:https?://|mailto:|/|#)", re.I)


def _inline(text: str) -> str:
    """One line of markdown as HTML: code, links, bold, italic. Everything else is escaped."""
    held: list = []

    def hold(markup: str) -> str:                   # finished markup waits here, out of reach of later rules
        held.append(markup)
        return f"\x00{len(held) - 1}\x00"

    def link(m) -> str:
        label, target = m.group(1), m.group(2)
        if not _SAFE_LINK.match(target):            # javascript: and the like stay as plain text
            return label
        return hold(f'<a href="{target}">') + label + hold("</a>")

    text = html.escape(text.replace("\x00", ""), quote=True)
    text = re.sub(r"`([^`]+)`", lambda m: hold(f"<code>{m.group(1)}</code>"), text)
    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, text)
    text = re.sub(r"\*\*(?!\s)(.+?)(?<!\s)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\w)__(?!\s)(.+?)(?<!\s)__(?!\w)", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![\w*])\*(?![\s*])(.+?)(?<![\s*])\*(?![\w*])", r"<em>\1</em>", text)
    text = re.sub(r"(?<![\w_])_(?![\s_])(.+?)(?<![\s_])_(?![\w_])", r"<em>\1</em>", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: held[int(m.group(1))], text)


def markdown_to_html(md: str) -> str:
    """Headings, paragraphs, lists, links, bold, italic, code, quotes and rules. Raw HTML in
    the markdown is escaped, never passed through."""
    out, para, items, quote = [], [], [], []
    list_tag = ""

    def flush() -> None:
        nonlocal list_tag
        if para:
            out.append(f"<p>{_inline(' '.join(para))}</p>")
        if items:
            out.append(f"<{list_tag}>\n" + "\n".join(f"<li>{_inline(i)}</li>" for i in items) + f"\n</{list_tag}>")
        if quote:
            out.append(f"<blockquote><p>{_inline(' '.join(quote))}</p></blockquote>")
        para.clear(), items.clear(), quote.clear()
        list_tag = ""

    lines = (md or "").replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        bare = line.strip()
        i += 1
        if bare.startswith("```"):
            flush()
            code = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            i += 1                                  # the closing fence
            out.append(f"<pre><code>{html.escape(chr(10).join(code))}</code></pre>")
            continue
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", bare)
        bullet = re.match(r"^[-*+]\s+(.+)$", bare)
        number = re.match(r"^\d{1,3}[.)]\s+(.+)$", bare)
        if not bare:
            flush()
        elif heading:
            flush()
            level = len(heading.group(1))
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
        elif re.match(r"^(?:-{3,}|\*{3,}|_{3,})$", bare):
            flush()
            out.append("<hr>")
        elif bullet or number:
            tag = "ul" if bullet else "ol"
            if para or quote or (items and list_tag != tag):
                flush()
            list_tag = tag
            items.append((bullet or number).group(1))
        elif bare.startswith(">"):
            if para or items:
                flush()
            quote.append(bare.lstrip(">").strip())
        elif items and line.startswith((" ", "\t")):
            items[-1] += " " + bare                 # a wrapped list item
        else:
            if items or quote:
                flush()
            para.append(bare)
    flush()
    return "\n".join(out)
