"""New website pages: service and landing pages the growth agent drafts and the site
director publishes.

A draft is one file, data/marketing/growth/pages/<slug>.md: front matter between two
`---` lines (title, slug, description, keyword), then markdown. The growth agent writes
drafts and can check them. Only the site director (or a person at the terminal) can
publish one:

    python3 -m fleet.marketing.pages list            the drafts and whether each is live
    python3 -m fleet.marketing.pages check <slug>    the checks, as JSON; exit 1 when blocking
    python3 -m fleet.marketing.pages publish <slug>  publish through the site adapter

Publishing is refused when the caller is any other agent, in a dry run (FLEET_DRY), while
the STOP file exists, when this week's pages reached site.max_pages_per_week, or when a
check blocks. The checks are the validator's honesty checks plus the shape of the front
matter, and one more: a draft may not take the address of a page that is already on the
site unless the fleet put it there. The fleet adds pages; it does not overwrite yours.
That is why nothing is published until the site refresh has read the site once.

Every publish is one line in data/marketing/director/actions.jsonl.
"""
from __future__ import annotations

import hashlib
import json
import sys
import urllib.parse

from .. import config, marketing
from . import site, validate

FIELDS = ("title", "slug", "description", "keyword")
THIN_WORDS = 250
PUBLISHERS = ("", "site-director")


def drafts_dir():
    return marketing.path("growth", "pages")


def actions() -> list:
    """Every line of director/actions.jsonl, oldest first."""
    out = []
    for line in marketing.read(marketing.path("director", "actions.jsonl")).splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return [a for a in out if isinstance(a, dict)]


def _published() -> dict:
    """slug -> the last publish line for it."""
    return {a.get("slug"): a for a in actions() if a.get("action") == "publish_page"}


def drafts() -> list:
    """Every draft: [{slug, title, path, sha256, live, changed}]. `changed` is true when the
    draft is not what is on the site (never published, or edited since)."""
    folder, live, out = drafts_dir(), _published(), []
    for path in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        if not marketing.SLUG_RE.match(path.stem):
            continue
        text = marketing.read(path)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        last = live.get(path.stem) or {}
        out.append({"slug": path.stem, "title": validate.front_matter(text)[0].get("title", ""),
                    "path": marketing.rel(path), "sha256": digest, "live": last.get("url", ""),
                    "changed": last.get("sha256") != digest})
    return out


def waiting() -> list:
    """Drafts the site director has something to decide on."""
    return [d for d in drafts() if d["changed"]]


def _site_paths() -> set:
    """The addresses already on the live site, from the last site refresh."""
    inventory = config.load_json(marketing.path("site", "inventory.json"), {})
    pages = inventory.get("pages") if isinstance(inventory, dict) else []
    return {urllib.parse.urlparse(str(p.get("url", ""))).path.strip("/").lower() for p in pages or [] if isinstance(p, dict)}


def check(slug: str) -> dict:
    """Everything wrong with a draft: {"blocking": [...], "warnings": [...]}."""
    if not marketing.SLUG_RE.match(slug or ""):
        return {"blocking": [f"'{slug}' is not a slug (lowercase letters, digits and hyphens)"], "warnings": []}
    text = marketing.read(drafts_dir() / f"{slug}.md")
    if not text.strip():
        return {"blocking": [f"no draft {marketing.rel(drafts_dir() / (slug + '.md'))}"], "warnings": []}
    meta, body = validate.front_matter(text)
    blocking = [f'front matter: "{field}" is missing' for field in FIELDS if not meta.get(field)]
    title, description = meta.get("title", ""), meta.get("description", "")
    if meta.get("slug") and meta["slug"] != slug:
        blocking.append(f"the slug in the front matter ('{meta['slug']}') is not the file name ('{slug}')")
    if len(title) > validate.TITLE_MAX:
        blocking.append(f"the title is {len(title)} characters; the limit is {validate.TITLE_MAX}")
    if description and not validate.DESCRIPTION_MIN <= len(description) <= validate.DESCRIPTION_MAX:
        blocking.append(f"the description is {len(description)} characters; it must be "
                        f"{validate.DESCRIPTION_MIN} to {validate.DESCRIPTION_MAX}")
    if slug in _site_paths() and slug not in _published():
        blocking.append(f"the site already has a page at /{slug} that the fleet did not publish; "
                        "it is not overwritten (suggest changes to it in the to-do list instead)")
    blocking += validate.check_text(f"{title}\n{description}\n{body}")
    warnings = []
    count = len(validate.words(body))
    if count < THIN_WORDS:
        warnings.append(f"the page is {count} words; under {THIN_WORDS} is thin for a service page")
    if meta.get("keyword") and not validate.has_keyword(meta["keyword"], title):
        warnings.append(f'the keyword "{meta["keyword"]}" is not in the title')
    return {"blocking": list(dict.fromkeys(blocking)), "warnings": warnings, "words": count}


def _refusal(slug: str) -> str:
    """Why this draft may not be published now ("" when it may)."""
    agent = config.env("FLEET_AGENT")
    if agent not in PUBLISHERS:
        return f"{agent} may not publish pages: only the site director does"
    if config.flag("FLEET_DRY"):
        return "dry run (FLEET_DRY): nothing is published"
    if marketing.stopped():
        return "STOP file present: nothing is published"
    if not config.dry_run() and not marketing.path("site", "inventory.json").is_file():
        return "the site has not been read yet: run the site refresh first, so no existing page is overwritten"
    cap, this_week = int(site.settings().get("max_pages_per_week", 2)), marketing.week()
    if sum(1 for a in actions() if a.get("action") == "publish_page" and a.get("week") == this_week) >= cap:
        return f"this week's cap of {cap} page(s) is reached"
    draft = next((d for d in drafts() if d["slug"] == slug), None)
    if draft and not draft["changed"]:
        return f"this draft is already live at {draft['live']} and has not changed"
    return ""


def publish(slug: str) -> dict:
    """Publish a draft that passes every guard. {"ok", "slug", "url"} or {"ok": False, "error"}."""
    why = _refusal(slug)
    if why:
        return {"ok": False, "slug": slug, "error": why}
    result = check(slug)
    if result["blocking"]:
        return {"ok": False, "slug": slug, "error": "the checks found blocking problems", "blocking": result["blocking"]}
    text = marketing.read(drafts_dir() / f"{slug}.md")
    meta, body = validate.front_matter(text)
    try:
        url = site.publish_page(dict(meta, slug=slug), body)
    except site.SiteError as e:
        return {"ok": False, "slug": slug, "error": f"the site did not take the page: {e}"}
    marketing.append_line(marketing.path("director", "actions.jsonl"), {
        "at": marketing.stamp(), "week": marketing.week(), "agent": config.env("FLEET_AGENT") or "owner",
        "action": "publish_page", "slug": slug, "title": meta.get("title", ""), "url": url,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "adapter": site.settings().get("adapter"), "dry_run": config.dry_run()})
    return {"ok": True, "slug": slug, "url": url, "warnings": result["warnings"]}


# ------------------------------------------------------------------ command line (what the agents may run)

def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else ""
    if command == "list" and len(argv) == 1:
        print(json.dumps(drafts(), indent=2, ensure_ascii=False))
        return 0
    if command == "check" and len(argv) == 2:
        result = check(argv[1])
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 1 if result["blocking"] else 0
    if command == "publish" and len(argv) == 2:
        result = publish(argv[1])
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["ok"] else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
