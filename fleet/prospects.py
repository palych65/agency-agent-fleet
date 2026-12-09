"""Prospects: brands the fleet found or was handed, and the checks on every draft.

The prospector is a headless Claude agent (agents/prospector). It can search and read the
open web, but everything it may *do* goes through this file, run as
`python -m fleet.prospects <command>`:

    next                 what to work on: queued brands, the sector and sources for discovery
    check <name|@handle|site>   have we been in touch before? (clients, prospects, exclusions)
    look <url>           read a brand's own site politely (robots.txt, slow, a few pages a day)
    submit <draft.json>  hand in a draft; it is checked and, if it passes, becomes a card
    drop <id> <reason>   give up on a queued brand, with the reason

The agent never contacts anyone. A draft that passes becomes a card in the prospects
topic; an owner copies the opener and sends it by hand, then taps Sent. (The Instagram
API cannot start a conversation anyway.)
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
import re
import socket
import sys
import time
import urllib.parse
import urllib.robotparser

from . import cards, config, http, preset, store

AGENT = "BrandResearchBot/1.0"        # declared as a bot, with no agency name in it
PAGES_PER_SITE_PER_DAY = 6
SECONDS_BETWEEN_PAGES = 3
BACKOFF_DAYS = 7                      # a site that answered 403/429/503 is left alone this long
REFUSED_HOSTS = ("instagram.com", "facebook.com", "fb.com", "threads.net", "tiktok.com", "linkedin.com", "x.com", "twitter.com")
PRICE_RE = re.compile(r"[$£€]\s?\d|\b\d+\s?(usd|gbp|eur|dollars|pounds|euros)\b", re.I)
LINK_RE = re.compile(r"https?://[^\s)>\]]+|www\.[^\s)>\]]+", re.I)


def drafts_dir():
    path = config.data("prospects", "drafts", "x").parent
    path.mkdir(parents=True, exist_ok=True)
    return path


def settings() -> dict:
    return preset.load().section("prospecting")


def _host(url: str) -> str:
    return (urllib.parse.urlparse(url if "//" in url else f"https://{url}").hostname or "").lower().removeprefix("www.")


# ------------------------------------------------------------------ queue

def queue(target: str, note: str = "") -> str:
    """The owner forwards a brand: @handle, an Instagram link or a website."""
    target = target.strip()
    if not target:
        return "Give me a brand: /prospect @handle or a website, with an optional note."
    handle, website = "", ""
    m = re.search(r"instagram\.com/([A-Za-z0-9._]+)", target)
    if m or target.startswith("@"):
        handle = (m.group(1) if m else target.lstrip("@")).lower()
    else:
        website = target if "//" in target else f"https://{target}"
    seen = check(handle or website)
    if seen["known"]:
        return f"Already known: {seen['why']}."
    p = store.prospect_add(handle=handle, website=website, note=note, source="forwarded")
    return f"Queued prospect {p['id']}: {('@' + handle) if handle else website}. The prospector picks it up on its next run."


def check(target: str) -> dict:
    """{"known": bool, "why": str}: is this brand already a client, a prospect, or excluded?"""
    needle = target.strip().lstrip("@").lower()
    if not needle:
        return {"known": False, "why": ""}
    host = _host(needle) if "." in needle else ""
    for c in store.clients():
        if needle in (c.get("handle", "").lower(), c.get("email", "").lower()) or \
           (c.get("company") and c["company"].lower() == needle) or (c.get("name") and c["name"].lower() == needle):
            return {"known": True, "why": f"already a client ({store.client_label(c)})"}
    for p in store.prospects():
        if needle in (p.get("handle", ""), p.get("name", "").lower()) or (host and host == _host(p.get("website") or "")):
            return {"known": True, "why": f"already a prospect (#{p['id']}, {p['status']})"}
    return {"known": False, "why": ""}


def posted_today() -> int:
    start = dt.datetime.combine(dt.date.today(), dt.time.min).timestamp()
    return sum(1 for p in store.prospects() if p["status"] in ("drafted", "contacted") and (p.get("updated") or 0) >= start)


def plan() -> dict:
    """What the agent should do this run (the runner passes this as context)."""
    s = settings()
    tried = store.kv_get("prospect_sector_log", [])
    sectors = list((s.get("sectors") or {}).items())
    # The sector searched least recently goes first.
    sectors.sort(key=lambda kv: max((i for i, t in enumerate(tried) if t == kv[0]), default=-1))
    sector_id, sector = sectors[0] if sectors else ("", {})
    sources = s.get("sources") or []
    turn = len(tried) % max(len(sources), 1)
    return {"queued": [{"id": p["id"], "handle": p["handle"], "website": p["website"], "note": p["note"]}
                       for p in store.prospects("queued")[:4]],
            "discovery": {"sector": sector_id, "label": sector.get("label", ""), "queries": sector.get("queries", []),
                          "sources": (sources[turn:] + sources[:turn])[:2]},
            "ideal_client": s.get("ideal_client", ""), "exclude": s.get("exclude", []),
            "opener_max_chars": int(s.get("opener_max_chars", 600)), "drafts_dir": str(drafts_dir())}


def note_sector(sector_id: str) -> None:
    store.kv_set("prospect_sector_log", (store.kv_get("prospect_sector_log", []) + [sector_id])[-50:])


# ------------------------------------------------------------------ the polite reader

def _public(host: str) -> bool:
    """False for private, loopback and link-local addresses (and names that resolve to them)."""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return bool(infos)


def _refusal(url: str) -> str:
    """Why this address may not be read ('' if it may). Checked for every hop of a redirect."""
    host = _host(url)
    if not host or urllib.parse.urlparse(url).scheme != "https":
        return "only https pages are read"
    if any(host == h or host.endswith("." + h) for h in REFUSED_HOSTS):
        return f"{host} is never opened: work from search results and the brand's own site"
    if not _public(host):
        return "not a public address"
    return ""


def look(url: str) -> dict:
    """Read one page of a brand's site. {"ok", "error", "title", "text", "instagram": [handles]}"""
    url = url if "//" in url else f"https://{url}"
    refused = _refusal(url)
    if refused:
        return {"ok": False, "error": refused}
    host = _host(url)
    state = store.kv_get("look_state", {})
    site = state.get(host, {})
    today = dt.date.today().isoformat()
    if site.get("backoff_until", "") > today:
        return {"ok": False, "error": f"{host} asked automated readers to stay away; left alone until {site['backoff_until']}"}
    if site.get("day") != today:
        site.update(day=today, pages=0)
    if site["pages"] >= PAGES_PER_SITE_PER_DAY:
        return {"ok": False, "error": f"already read {PAGES_PER_SITE_PER_DAY} pages of {host} today"}
    robots = urllib.robotparser.RobotFileParser()
    status, body, _ = http.request("GET", f"https://{host}/robots.txt", headers={"User-Agent": AGENT}, timeout=10)
    robots.parse(body.decode("utf-8", "replace").splitlines() if status == 200 else [])
    if not robots.can_fetch(AGENT, url):
        return {"ok": False, "error": "robots.txt does not allow this page"}
    wait = max(SECONDS_BETWEEN_PAGES, robots.crawl_delay(AGENT) or 0) - (time.time() - site.get("last", 0))
    if wait > 0:
        time.sleep(min(wait, 20))
    for _ in range(4):                            # redirects are followed by hand, each hop checked
        status, body, headers = http.request("GET", url, headers={"User-Agent": AGENT}, timeout=20, follow=False)
        target = next((v for k, v in headers.items() if k.lower() == "location"), "")
        if status not in (301, 302, 303, 307, 308) or not target:
            break
        url = urllib.parse.urljoin(url, target)
        refused = _refusal(url)
        if refused:
            return {"ok": False, "error": f"the page redirects to {_host(url) or 'somewhere'}: {refused}"}
    site.update(last=time.time(), pages=site["pages"] + 1)
    if status in (403, 429, 503):
        site["backoff_until"] = (dt.date.today() + dt.timedelta(days=BACKOFF_DAYS)).isoformat()
    state[host] = site
    store.kv_set("look_state", state)
    if status != 200:
        return {"ok": False, "error": f"HTTP {status or 'no answer'} from {host}"}
    page = body.decode("utf-8", "replace")
    handles = sorted({h.lower() for h in re.findall(r"instagram\.com/([A-Za-z0-9._]{2,30})", page)
                      if h.lower() not in ("p", "reel", "explore", "accounts", "stories")})
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
    text = re.sub(r"(?is)<(script|style|noscript|svg).*?</\1>", " ", page)
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
    return {"ok": True, "error": "", "title": (title.group(1).strip() if title else "")[:200],
            "text": text[:6000], "instagram": handles}


# ------------------------------------------------------------------ drafts

def problems(draft: dict) -> list:
    """Everything wrong with a draft. Empty list: it may go to the owners."""
    s, out = settings(), []
    opener = str(draft.get("opener") or "").strip()
    limit = int(s.get("opener_max_chars", 600))
    for key in ("name", "why", "detail"):
        if not str(draft.get(key) or "").strip():
            out.append(f'"{key}" is missing')
    if not (draft.get("handle") or draft.get("website")):
        out.append("needs a handle or a website")
    evidence = [e for e in draft.get("evidence") or [] if str(e).startswith("https://")]
    if not evidence:
        out.append("no evidence: give the https page the first sentence is based on")
    if len(opener) < 80:
        out.append("the opener is too short to say anything specific")
    if len(opener) > limit:
        out.append(f"the opener is {len(opener)} characters; the limit is {limit}")
    if PRICE_RE.search(opener):
        out.append("the opener mentions a price")
    own = _host(config.agency().get("website", ""))
    if any(_host(link) != own for link in LINK_RE.findall(opener)):
        out.append("the opener links somewhere other than the agency's own site")
    if "—" in opener or "–" in opener:
        out.append("the opener uses a long dash; write it the way a person types")
    detail = str(draft.get("detail") or "").strip().lower()
    if detail and not any(word in opener.lower() for word in re.findall(r"[a-z0-9']{5,}", detail)[:8]):
        out.append("the opener never mentions the specific detail it claims to be based on")
    seen = check(str(draft.get("handle") or draft.get("website") or draft.get("name") or ""))
    queued_id = draft.get("prospect_id")
    if seen["known"] and not (queued_id and f"#{queued_id}," in seen["why"]):
        out.append(seen["why"])
    return out


def submit(draft: dict, daily_cap: int = 10) -> dict:
    """Check a draft and, if it passes, post it as a card. {"ok", "problems", "card"}"""
    found = problems(draft)
    if posted_today() >= daily_cap:
        found.append(f"today's cap of {daily_cap} drafts is reached; keep this one for tomorrow")
    if found:
        return {"ok": False, "problems": found}
    if config.flag("FLEET_PREVIEW"):              # a test cycle: the draft is kept in a file, nothing is posted
        path = config.data("prospects", "preview", f"{dt.date.today()}.md")
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"## {draft['name']}\n\n{draft['opener'].strip()}\n\nWhy: {draft['why']}\n"
                    f"Based on: {draft['detail']}\n" + "\n".join(draft.get("evidence") or []) + "\n\n")
        return {"ok": True, "problems": [], "preview": str(path)}
    fields = {"name": draft["name"], "handle": str(draft.get("handle") or "").lstrip("@").lower(),
              "website": draft.get("website", ""), "sector": draft.get("sector", ""), "source": draft.get("source", "")}
    existing = store.prospect(draft.get("prospect_id")) if draft.get("prospect_id") else {}
    prospect = store.prospect_update(existing["id"], **fields) if existing else store.prospect_add(**fields)
    where = f"@{fields['handle']}" if fields["handle"] else fields["website"]
    body = (f"{draft['opener'].strip()}\n\n---\nWhy them: {draft['why']}\nBased on: {draft['detail']}\n"
            + "\n".join(draft.get("evidence") or []))
    card = cards.post("prospect", None, f"{draft['name']} · {where}", body, channel="none",
                      payload={"prospect": prospect["id"]})
    store.prospect_update(prospect["id"], status="drafted", draft=draft, card_id=card["id"])
    return {"ok": True, "problems": [], "card": card["id"]}


def summary() -> str:
    rows = store.prospects()
    if not rows:
        return "No prospects yet. Queue one with /prospect @handle."
    counts: dict = {}
    for p in rows:
        counts[p["status"]] = counts.get(p["status"], 0) + 1
    queued = [f"#{p['id']} {('@' + p['handle']) if p['handle'] else p['website']}" for p in rows if p["status"] == "queued"]
    return (", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
            + (f"\nQueued: {', '.join(queued)}" if queued else ""))


# ------------------------------------------------------------------ command line (what the agent may run)

def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else ""
    if command == "next":
        print(json.dumps(plan(), indent=2, ensure_ascii=False))
    elif command == "check" and len(argv) > 1:
        print(json.dumps(check(" ".join(argv[1:]))))
    elif command == "look" and len(argv) > 1:
        print(json.dumps(look(argv[1]), indent=2, ensure_ascii=False))
    elif command == "submit" and len(argv) > 1:
        path = (drafts_dir() / argv[1].rsplit("/", 1)[-1]).resolve()
        if path.parent != drafts_dir().resolve() or path.suffix != ".json":
            print(json.dumps({"ok": False, "problems": ["drafts are .json files in the drafts folder"]}))
            return 1
        result = submit(config.load_json(path, {}), daily_cap=int(config.number("PROSPECT_DAILY_CAP", 10)))
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if result["ok"] else 1
    elif command == "drop" and len(argv) > 2 and argv[1].isdigit():
        store.prospect_update(int(argv[1]), status="dropped", note=" ".join(argv[2:]))
        print(json.dumps({"ok": True}))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
