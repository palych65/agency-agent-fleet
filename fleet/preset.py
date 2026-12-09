"""Presets: one folder per kind of agency.

A preset is plain files, no code: `preset.json` (services, lead questions, the onboarding
document, tracker stages, invoice terms, where to look for prospects, news sources, blog plan)
and a few markdown files the agents read on every run (voice, process, rules, onboarding,
outreach, claims, topics). Pick one with FLEET_PRESET, or copy one to `presets/<your-name>/`
and edit it. `python fleet.py preset check <id>` says what is missing.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import config

PRESETS_DIR = config.ROOT / "presets"
DEFAULT = "photo-video-production"
FILES = ("voice.md", "process.md", "rules.md", "onboarding.md", "outreach.md", "claims.md", "topics.md")
PLAYBOOK = ("voice.md", "process.md", "rules.md")
_CACHE: dict = {}


class Preset:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.id = self.path.name
        self.data = json.loads((self.path / "preset.json").read_text(encoding="utf-8"))
        self.name = self.data.get("name", self.id)

    def text(self, name: str) -> str:
        """A markdown file of the preset, read fresh so an edit applies without a restart."""
        try:
            return (self.path / name).read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def playbook(self) -> str:
        """Voice, process and rules: what every agent that writes to a client reads."""
        return "\n\n".join(f"<{n[:-3]}>\n{self.text(n)}\n</{n[:-3]}>" for n in PLAYBOOK if self.text(n))

    def section(self, key: str) -> dict:
        value = self.data.get(key)
        return value if isinstance(value, dict) else {}

    @property
    def services(self) -> list:
        """The agency's own price list (agency.json) if it has one, else the preset's examples."""
        own = config.agency().get("services")
        return own if isinstance(own, list) and own else list(self.data.get("services") or [])

    @property
    def stages(self) -> list:
        return list(self.section("tracker").get("stages") or ["enquiry", "quoted", "booked", "delivered", "paid"])

    @property
    def document(self) -> str:
        """What this kind of agency calls its onboarding document (creative brief, product spec...)."""
        return self.section("onboarding").get("document", "Brief")


def available() -> list:
    if not PRESETS_DIR.is_dir():
        return []
    return sorted(p.name for p in PRESETS_DIR.iterdir() if (p / "preset.json").is_file())


def load(preset_id: str = "") -> Preset:
    preset_id = preset_id or config.env("FLEET_PRESET") or DEFAULT
    path = PRESETS_DIR / preset_id
    if not (path / "preset.json").is_file():
        raise FileNotFoundError(f"no preset '{preset_id}' in {PRESETS_DIR} (have: {', '.join(available()) or 'none'})")
    stamp = (path / "preset.json").stat().st_mtime
    cached = _CACHE.get(preset_id)
    if not cached or cached[0] != stamp:
        _CACHE[preset_id] = (stamp, Preset(path))
    return _CACHE[preset_id][1]


# ------------------------------------------------------------------ validation

def _need(problems: list, ok: bool, message: str) -> None:
    if not ok:
        problems.append(message)


def validate(preset_id: str) -> list:
    """Everything wrong with a preset, as plain sentences. Empty list: ready to use."""
    path = PRESETS_DIR / preset_id
    problems: list = []
    try:
        data = json.loads((path / "preset.json").read_text(encoding="utf-8"))
    except OSError:
        return [f"{preset_id}/preset.json is missing"]
    except ValueError as e:
        return [f"{preset_id}/preset.json is not valid JSON: {e}"]

    _need(problems, data.get("id") == preset_id, f'"id" must be "{preset_id}" (the folder name)')
    for key in ("name", "summary"):
        _need(problems, isinstance(data.get(key), str) and len(data[key]) > 5, f'"{key}" is missing or too short')

    agency = data.get("agency") or {}
    for key in ("name", "owner", "website", "currency", "currency_symbol", "language"):
        _need(problems, bool(agency.get(key)), f'agency.{key} is missing')

    services = data.get("services") or []
    _need(problems, len(services) >= 4, "services: at least 4 are needed")
    for s in services:
        for key in ("id", "name", "unit", "description"):
            _need(problems, bool(s.get(key)), f'service {s.get("id") or s.get("name") or "?"}: "{key}" is missing')
        _need(problems, isinstance(s.get("price"), (int, float)) and s["price"] > 0,
              f'service {s.get("id") or "?"}: "price" must be a number above 0 (an example figure)')

    lead = data.get("lead") or {}
    _need(problems, len(lead.get("keywords") or []) >= 8, "lead.keywords: at least 8 words that mark an enquiry")
    _need(problems, len(lead.get("qualify") or []) >= 4, "lead.qualify: at least 4 things to find out from a lead")
    _need(problems, len(lead.get("not_leads") or []) >= 3, "lead.not_leads: at least 3 kinds of message to leave alone")
    _need(problems, isinstance(lead.get("reply_limit"), int), "lead.reply_limit: how many replies before a human takes over")

    onboarding = data.get("onboarding") or {}
    _need(problems, bool(onboarding.get("document")), "onboarding.document: what the document is called")
    sections = onboarding.get("sections") or []
    _need(problems, len(sections) >= 6, "onboarding.sections: at least 6 sections")
    for s in sections:
        for key in ("id", "title", "ask"):
            _need(problems, bool(s.get(key)), f'onboarding section {s.get("id") or "?"}: "{key}" is missing')

    stages = (data.get("tracker") or {}).get("stages") or []
    _need(problems, len(stages) >= 5, "tracker.stages: at least 5 stages")
    _need(problems, stages[:1] == ["enquiry"] and stages[-1:] == ["paid"],
          'tracker.stages must start with "enquiry" and end with "paid"')
    _need(problems, "quoted" in stages, 'tracker.stages must include "quoted"')

    invoice = data.get("invoice") or {}
    for key in ("prefix", "deposit_percent", "terms_days", "tax_label", "tax_percent", "notes"):
        _need(problems, key in invoice, f"invoice.{key} is missing")

    prospecting = data.get("prospecting") or {}
    _need(problems, len(prospecting.get("ideal_client") or "") > 40, "prospecting.ideal_client: describe who to look for")
    sectors = prospecting.get("sectors") or {}
    _need(problems, len(sectors) >= 4, "prospecting.sectors: at least 4")
    for key, s in sectors.items():
        _need(problems, bool(s.get("label")) and len(s.get("queries") or []) >= 2,
              f"prospecting sector {key}: needs a label and at least 2 search queries")
    sources = prospecting.get("sources") or []
    _need(problems, len(sources) >= 5, "prospecting.sources: at least 5 places to look")
    for s in sources:
        _need(problems, bool(s.get("id")) and bool(s.get("how")), "every prospecting source needs an id and a how")
    _need(problems, len(prospecting.get("exclude") or []) >= 3, "prospecting.exclude: at least 3 kinds of company to skip")
    _need(problems, isinstance(prospecting.get("opener_max_chars"), int), "prospecting.opener_max_chars is missing")

    news = data.get("news") or {}
    _need(problems, bool(news.get("title")), "news.title is missing")
    _need(problems, len(news.get("topics") or []) >= 5, "news.topics: at least 5")
    feeds = news.get("feeds") or []
    _need(problems, len(feeds) >= 4, "news.feeds: at least 4 RSS or Atom feeds")
    for f in feeds:
        _need(problems, bool(f.get("name")) and str(f.get("url", "")).startswith("https://"),
              f'news feed {f.get("name") or "?"}: needs a name and an https url')

    marketing = data.get("marketing") or {}
    _need(problems, len(marketing.get("audience") or "") > 40, "marketing.audience: describe who the blog is for")
    _need(problems, len(marketing.get("post_types") or []) >= 4, "marketing.post_types: at least 4")
    for p in marketing.get("post_types") or []:
        _need(problems, bool(p.get("id")) and bool(p.get("what")), "every marketing post type needs an id and a what")
    schedule = marketing.get("schedule") or {}
    _need(problems, len(schedule) >= 1, "marketing.schedule: at least one weekday")
    types = {p.get("id") for p in marketing.get("post_types") or []}
    for day, kind in schedule.items():
        _need(problems, day in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"), f"marketing.schedule: '{day}' is not a weekday (use Mon..Sun)")
        _need(problems, kind in types, f"marketing.schedule: '{kind}' is not one of the post types")
    pillars = marketing.get("pillar_pages") or []
    _need(problems, len(pillars) >= 3, "marketing.pillar_pages: at least 3 service pages to build")
    for p in pillars:
        _need(problems, all(p.get(k) for k in ("slug", "title", "keyword")),
              "every marketing pillar page needs a slug, a title and a keyword")

    for name in FILES:
        try:
            body = (path / name).read_text(encoding="utf-8")
        except OSError:
            problems.append(f"{name} is missing")
            continue
        _need(problems, len(body.split()) >= 120, f"{name} is too thin (under 120 words)")
        for marker in ("TODO", "TBD", "lorem ipsum"):
            _need(problems, marker.lower() not in body.lower(), f"{name} still contains '{marker}'")
    return problems
