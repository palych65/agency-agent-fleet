"""The validator: what a post must pass before a reviewer sees it, and again before it is
published.

    python3 -m fleet.marketing.validate <job>

prints {"blocking": [...], "warnings": [...], "words": n}, writes it to the job's
qa/validate.json, and exits 1 when anything is blocking.

A post is `post.md`: front matter between two `---` lines (title, slug, description,
keyword, type, pillar), then markdown. The checks are plain code with no model in them,
so they cannot be talked round:

    shape     every front matter field, title and description lengths, the slug, at least
              600 words, the focus keyword in the title and the first 150 words, a link to
              the pillar page, https links only
    honesty   no hype words, no long dashes, no email address or phone number, nothing
              that looks like a credential, no guarantees or rankings, no price that is not
              on the agency's service list or in the preset's claims.md, no "as an AI"

Warnings do not block: over 2,000 words, no H2 headings, fewer than two external links,
the keyword repeated too often.

`check_text` is the honesty half by itself; pages.py runs it on website page drafts.
"""
from __future__ import annotations

import json
import re
import sys
import urllib.parse
from pathlib import Path

from .. import config, marketing, preset
from . import site

FIELDS = ("title", "slug", "description", "keyword", "type", "pillar")
TITLE_MAX = 65
DESCRIPTION_MIN, DESCRIPTION_MAX = 70, 160
MIN_WORDS, MAX_WORDS = 600, 2000
INTRO_WORDS = 150
MAX_DENSITY = 0.03
HYPE = ("stunning", "elevate", "next level", "world-class", "game-changing", "cutting-edge", "seamless",
        "unlock", "award-winning", "look no further", "in today's digital world")
GUARANTEES = (("guaranteed", r"\bguaranteed\b"), ("we guarantee", r"\bwe\s+guarantee"),
              ("#1", r"(?<![\w#])#1(?!\d)"), ("number one", r"\bnumber[\s-]+one\b"),
              ("best in the", r"\bbest\s+in\s+the\b"))
DASHES = ("\u2014", "\u2013")                         # em and en
SMALL_WORDS = {"a", "an", "and", "are", "do", "does", "for", "how", "in", "is", "my", "of", "on", "or", "per",
               "the", "to", "what", "with", "your"}
CURRENCY_CODES = "USD|GBP|EUR|AUD|CAD|NZD|CHF|SEK|NOK|DKK|JPY|INR|ZAR|SGD|HKD|AED"
_AMOUNT = r"(\d+(?:,\d{3})*(?:\.\d+)?)(k|m)?"
MONEY_RE = re.compile(                               # "$650", "USD 1,800", "1.5k EUR", "35 dollars"
    rf"(?:[$\u00a3\u20ac\u00a5\u20b9]|(?<![A-Za-z])(?:{CURRENCY_CODES}))\s?{_AMOUNT}(?!\w)"
    rf"|(?<![\w.,]){_AMOUNT}\s?(?:{CURRENCY_CODES}|dollars|euros)\b", re.I)
URL_RE = re.compile(r"https?://[^\s)>\]\"'<]+", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?<![\w/.\-])(?:\+\d{1,3}[\s.\-]?)?(?:\(\d{2,5}\)[\s.\-]?)?\d{2,5}(?:[\s.\-]\d{2,5}){1,4}(?![\w/\-])"
                      r"|(?<![\w/.\-])[+0]\d{9,14}(?![\w/\-])")
PHONE_SHAPE_RE = re.compile(r"^(?:[+(0]|(?:1[\s.\-])?\d{3}[\s.\-]\d{3}[\s.\-]\d{4}$)")
SECRET_RE = re.compile(r"(?i)(?:key|secret|token|password|passwd)[\"'\s:=]{1,4}([A-Za-z0-9_\-+/=.]{20,})")
KNOWN_SECRET_RE = re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{20,}|\bghp_[A-Za-z0-9]{30,}|\bAKIA[0-9A-Z]{16}\b"
                             r"|\bxox[abp]-[A-Za-z0-9\-]{20,}")


# ------------------------------------------------------------------ reading a post

def front_matter(text: str) -> tuple:
    """(fields, body) of a markdown file that opens with `key: value` lines between two
    `---` lines. No front matter: ({}, the whole text)."""
    lines = (text or "").lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text or ""
    meta: dict = {}
    for i, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            return meta, "\n".join(lines[i + 1:]).strip()
        key, colon, value = line.partition(":")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1].strip()
        if colon and key.strip():
            meta[key.strip().lower()] = value
    return {}, text or ""                           # the front matter was never closed


def words(markdown: str) -> list:
    """The prose words of a markdown text: code blocks and link addresses are left out."""
    text = re.sub(r"```.*?```", " ", markdown or "", flags=re.S)
    text = re.sub(r"\]\([^)]*\)", "] ", text)
    text = URL_RE.sub(" ", text)
    return re.findall(r"\w[\w'\u2019-]*", text)


def _plain(text: str) -> list:
    return re.sub(r"[^\w\s]", " ", (text or "").lower().replace("\u2019", "'").replace("'", "")).split()


def _phrase_count(phrase: list, text: list) -> int:
    n = len(phrase)
    return sum(1 for i in range(len(text) - n + 1) if text[i:i + n] == phrase) if n else 0


def has_keyword(keyword: str, text: str) -> bool:
    """The keyword as a phrase, or else each of its main words (a plural counts as a match)."""
    phrase, body = _plain(keyword), _plain(text)
    if not phrase:
        return False
    if _phrase_count(phrase, body):
        return True
    have = set(body) | {w[:-1] for w in body if w.endswith("s")} | {w + "s" for w in body}
    main = [w for w in phrase if w not in SMALL_WORDS] or phrase
    return all(w in have for w in main)


def _host(url: str) -> str:
    return (urllib.parse.urlparse(url).hostname or "").lower().removeprefix("www.")


# ------------------------------------------------------------------ the honesty checks

def _phrase_re(phrase: str):
    """A hype word in any of its usual forms: "next-level", "elevating", "seamlessly"."""
    parts = re.split(r"[\s-]+", phrase)
    if len(parts) > 1:
        body = r"[\s\-]+".join(re.escape(p).replace("'", "['\u2019]") for p in parts)
    elif phrase.endswith("e"):
        body = re.escape(phrase[:-1]) + r"(?:e|es|ed|ing)"
    else:
        body = re.escape(phrase) + r"(?:s|ed|ing|ly)?"
    return re.compile(r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])", re.I)


_HYPE_RES = [(phrase, _phrase_re(phrase)) for phrase in HYPE]


def amounts(text: str) -> list:
    """Every money amount in a text: [(as written, value)]."""
    found = []
    for m in MONEY_RE.finditer(text or ""):
        number, suffix = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        value = float(number.replace(",", "")) * {"k": 1000, "m": 1000000}.get((suffix or "").lower(), 1)
        found.append((m.group(0).strip(), value))
    return found


def price_register() -> set:
    """The amounts that may be published: the service list, and any figure in claims.md."""
    p = preset.load()
    allowed = {float(s["price"]) for s in p.services
               if isinstance(s, dict) and isinstance(s.get("price"), (int, float))}
    return allowed | {value for _, value in amounts(p.text("claims.md"))}


def _phone_like(text: str) -> list:
    """Runs of digit groups that are shaped like a phone number. Sizes, dates and ISO
    values ("1080 1350 1920", "2026-01-31") are left alone."""
    out = []
    for m in PHONE_RE.finditer(text):
        found = m.group(0)
        digits = re.sub(r"\D", "", found)
        if 9 <= len(digits) <= 15 and PHONE_SHAPE_RE.match(found) and not re.match(r"^\d{4}-\d{2}-\d{2}", found):
            out.append(found)
    return out


def check_text(text: str) -> list:
    """The honesty checks alone. Returns what is wrong, as plain sentences; [] when clean."""
    text = text or ""
    out = []
    for phrase, pattern in _HYPE_RES:
        if pattern.search(text):
            out.append(f'hype: "{phrase}" (say the plain thing instead)')
    if any(dash in text for dash in DASHES):
        out.append("a long dash (em or en): use a comma, a colon, brackets or the word 'to'")
    for found in sorted(set(EMAIL_RE.findall(text)))[:3]:
        out.append(f"an email address: {found}")
    for found in _phone_like(text)[:3]:
        out.append(f"what looks like a phone number: {found}")
    secret = KNOWN_SECRET_RE.search(text) or next(
        (m for m in SECRET_RE.finditer(text) if re.search(r"\d", m.group(1)) and re.search(r"[A-Za-z]", m.group(1))), None)
    if secret:
        out.append(f"what looks like a credential, starting: {secret.group(0)[:12]}")
    for label, pattern in GUARANTEES:
        if re.search(pattern, text, re.I):
            out.append(f'a guarantee or a ranking: "{label}"')
    allowed = price_register()
    for written, value in amounts(text):
        if value not in allowed:
            out.append(f"a price that is not on the service list or in claims.md: {written}")
    if re.search(r"\bas an ai\b", text, re.I):
        out.append('the phrase "as an AI"')
    for url in sorted({u for u in URL_RE.findall(text) if u.lower().startswith("http://")})[:3]:
        out.append(f"a link that is not https: {url}")
    return list(dict.fromkeys(out))


# ------------------------------------------------------------------ a whole post

def _links_to(body: str, address: str, slug: str) -> bool:
    target = address.lower()
    for url in URL_RE.findall(body):
        if url.split("#")[0].split("?")[0].rstrip("/.,").lower() == target:
            return True
    return bool(re.search(r"\]\(/" + re.escape(slug) + r"/?(?:#[^)]*)?\)", body))


def validate(job_dir) -> dict:
    """Everything wrong with the post in a job folder: {"blocking": [...], "warnings": [...]}."""
    blocking, warnings = [], []
    text = marketing.read(Path(job_dir) / "post.md")
    if not text.strip():
        return {"blocking": ["post.md is missing or empty"], "warnings": [], "words": 0}
    meta, body = front_matter(text)
    if not meta:
        blocking.append("no front matter: the file must open with `key: value` lines between two --- lines")
    for field in FIELDS if meta else ():
        if not meta.get(field):
            blocking.append(f'front matter: "{field}" is missing')
    title, description = meta.get("title", ""), meta.get("description", "")
    slug, keyword, pillar = meta.get("slug", ""), meta.get("keyword", ""), meta.get("pillar", "")
    plan = preset.load().section("marketing")

    if len(title) > TITLE_MAX:
        blocking.append(f"the title is {len(title)} characters; the limit is {TITLE_MAX}")
    if description and not DESCRIPTION_MIN <= len(description) <= DESCRIPTION_MAX:
        blocking.append(f"the description is {len(description)} characters; it must be {DESCRIPTION_MIN} to {DESCRIPTION_MAX}")
    if slug and not marketing.SLUG_RE.match(slug):
        blocking.append(f"the slug '{slug}' must be lowercase letters, digits and hyphens")

    prose = words(body)
    if len(prose) < MIN_WORDS:
        blocking.append(f"the post is {len(prose)} words; the minimum is {MIN_WORDS}")
    if keyword:
        if not has_keyword(keyword, title):
            blocking.append(f'the focus keyword "{keyword}" is not in the title')
        if not has_keyword(keyword, " ".join(prose[:INTRO_WORDS])):
            blocking.append(f'the focus keyword "{keyword}" is not in the first {INTRO_WORDS} words')

    pillars = [p.get("slug") for p in plan.get("pillar_pages") or [] if isinstance(p, dict)]
    if pillar and pillar not in pillars:
        blocking.append(f"pillar '{pillar}' is not one of the service pages: {', '.join(pillars)}")
    elif pillar and not _links_to(body, f"{site.website()}/{pillar}", pillar):
        blocking.append(f"no link to the pillar page {site.website()}/{pillar}")

    blocking += check_text(f"{title}\n{description}\n{body}")

    types = [t.get("id") for t in plan.get("post_types") or [] if isinstance(t, dict)]
    if meta.get("type") and meta["type"] not in types:
        warnings.append(f"type '{meta['type']}' is not one of the post types: {', '.join(types)}")
    if len(prose) > MAX_WORDS:
        warnings.append(f"the post is {len(prose)} words; over {MAX_WORDS} is long for this blog")
    if not re.search(r"(?m)^##\s+\S", body):
        warnings.append("no H2 headings (## ...): the post is hard to scan")
    own = _host(site.website())
    outside = {u.rstrip("/.,") for u in URL_RE.findall(body) if _host(u) and _host(u) != own}
    if len(outside) < 2:
        warnings.append(f"{len(outside)} external link(s): cite at least two sources")
    phrase = _plain(keyword)
    if phrase and prose:
        density = _phrase_count(phrase, _plain(" ".join(prose))) * len(phrase) / len(prose)
        if density > MAX_DENSITY:
            warnings.append(f"the keyword makes up {density:.1%} of the words; over {MAX_DENSITY:.0%} reads as stuffing")
    return {"blocking": list(dict.fromkeys(blocking)), "warnings": warnings, "words": len(prose)}


def run(job_dir) -> dict:
    """Validate and keep the result beside the post, in qa/validate.json."""
    result = validate(job_dir)
    if Path(job_dir).is_dir():
        config.save_json(Path(job_dir) / "qa" / "validate.json", dict(result, checked=marketing.stamp()))
    return result


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        print(__doc__)
        return 2
    job, bound = argv[0], config.env("FLEET_JOB")
    try:
        folder = marketing.job_dir(job)
    except ValueError as e:
        print(json.dumps({"blocking": [str(e)], "warnings": []}))
        return 2
    if bound and job != bound:
        print(json.dumps({"blocking": [f"this run is bound to job {bound}"], "warnings": []}))
        return 2
    if not (folder / "STATE.json").is_file():
        print(json.dumps({"blocking": [f"no job '{job}'"], "warnings": []}))
        return 2
    result = run(folder)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1 if result["blocking"] else 0


if __name__ == "__main__":
    sys.exit(main())
