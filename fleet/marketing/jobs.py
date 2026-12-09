"""What the agent runner calls for the marketing fleet. None of it costs anything: the
prechecks are plain Python, and Claude is started only when one of them says "work".

    precheck(agent, force)   -> (code, reason, ctx)   is there work for this agent now?
    python_job(agent)        -> (code, reason)        the two agents that are plain scripts
    after_run(agent, ctx, ok)                         note the run; catch a job that is stuck

`code` is "work", "idle" or "problem". `ctx` is what the runner appends to the agent's
prompt as JSON: the job it is bound to, the files to read and the files to write. Keys
that start with "_" are for after_run only and are not shown to the agent.

When each agent has work:

    blog-writer     a job is at CHANGES or DRAFTING; or today is a posting day in the
                    preset's schedule, the agent's "after" time has passed and today has
                    no job yet (then the job is created here)
    blog-reviewer   a job is at REVIEW, oldest first
    seo-auditor     once per ISO week, on or after its "weekday" and "after" time; it
                    needs the site inventory the site-refresh job writes
    growth          once per ISO week, on or after its "weekday" and "after" time
    site-director   once a day after its "after" time; sooner when a job reaches HOLD or
                    ERROR, or a page draft appears or changes, that it has not yet seen

A job that ends three runner cycles at the same stage is moved to ERROR, so a writer or a
reviewer that cannot finish stops costing money and the site director is told. A weekly
agent whose run fails is tried once more that week and then left for a person.

Run markers are kept in the fleet's key/value store under "marketing_runs".
"""
from __future__ import annotations

from .. import config, digest, marketing, preset, store
from . import crawl, pages, publish, site, state

WORK, IDLE, PROBLEM = "work", "idle", "problem"
WEEKLY = ("seo-auditor", "growth", "site-refresh")
MAX_PAGE_DRAFTS = 2
MAX_TRIES = 2                        # a weekly run that fails is tried once more, then left for a person
RUNS = "marketing_runs"


# ------------------------------------------------------------------ small helpers

def _runs() -> dict:
    runs = store.kv_get(RUNS, {})
    return runs if isinstance(runs, dict) else {}


def _mark(**fields) -> None:
    store.kv_set(RUNS, dict(_runs(), **fields))


def _after(agent: str) -> str:
    return str(site.agent_settings(agent).get("after") or "00:00")


def _past(agent: str) -> bool:
    """Has this agent's "after" time ("06:30") passed today? A time that cannot be read counts as passed."""
    now = marketing.now()
    try:
        hour, minute = (int(part) for part in _after(agent).split(":"))
    except ValueError:
        return True
    return (now.hour, now.minute) >= (hour, minute)


def _weekly_due(agent: str) -> str:
    """Why a once-a-week agent should not run now ("" when it is due)."""
    day = str(site.agent_settings(agent).get("weekday") or "Mon")
    today = marketing.now().weekday()
    start = marketing.DAYS.index(day) if day in marketing.DAYS else 0
    runs, week = _runs(), marketing.week()
    if runs.get(agent) == week:
        return "already ran this week"
    if (runs.get("failed") or {}).get(agent) == [week, MAX_TRIES]:
        return f"failed {MAX_TRIES} times this week: run it by hand with --force when the cause is fixed"
    if today < start or (today == start and not _past(agent)):
        return f"not before {day} {_after(agent)}"
    return ""


def _existing(*parts: str) -> str:
    """A file under data/marketing as the agent should see it, or "" when it is not there."""
    target = marketing.path(*parts)
    return marketing.rel(target) if target.exists() else ""


def _preset_files(*names: str) -> dict:
    p = preset.load()
    return {name[:-3]: marketing.rel(p.path / name) for name in names}


def _plan() -> dict:
    return preset.load().section("marketing")


def _services() -> list:
    """The price list the validator checks against. The agents cannot read agency.json, so
    the prices they may quote are handed to them here."""
    symbol = str(config.agency().get("currency_symbol") or "")
    return [{"name": s.get("name", ""), "unit": s.get("unit", ""), "price": f"{symbol}{s.get('price')}"}
            for s in preset.load().services if isinstance(s, dict)]


def _pillars() -> list:
    """The preset's service pages, each with its address and whether the last site refresh found it."""
    inventory = config.load_json(marketing.path("site", "inventory.json"), {})
    live = {str(p.get("url", "")).rstrip("/").lower() for p in (inventory.get("pages") or [])
            if isinstance(p, dict)} if isinstance(inventory, dict) else set()
    out = []
    for page in _plan().get("pillar_pages") or []:
        url = f"{site.website()}/{page.get('slug')}"
        out.append(dict(page, url=url, on_site=url.lower() in live))
    return out


# ------------------------------------------------------------------ the five prechecks

def _writer(force: bool) -> tuple:
    plan, now = _plan(), marketing.now()
    today = now.date().isoformat()
    open_jobs = [s for s in state.jobs() if s["stage"] in ("CHANGES", "DRAFTING")]
    if open_jobs:
        job = open_jobs[0]
        reason = f"{job['job']} is at {job['stage']}"
    else:
        todays = [s for s in state.jobs() if s.get("date") == today]
        scheduled = (plan.get("schedule") or {}).get(marketing.DAYS[now.weekday()])
        if not force:
            if not scheduled:
                return IDLE, "no post is scheduled today", {}
            if not _past("blog-writer"):
                return IDLE, f"not before {_after('blog-writer')}", {}
            if todays:
                return IDLE, "today's post is already under way", {}
        slot = max([int(s.get("slot", 1)) for s in todays] or [0]) + 1
        job = state.load(state.new(slot=slot, by="runner"))
        reason = f"new {job['type']} post, job {job['job']}"
    folder = state.job_dir(job["job"])
    kinds = {t.get("id"): t.get("what", "") for t in plan.get("post_types") or [] if isinstance(t, dict)}
    ctx = {"job": job["job"], "stage": job["stage"], "round": job.get("round", 1),
           "folder": marketing.rel(folder), "post": marketing.rel(folder / "post.md"),
           "type": {"id": job.get("type", ""), "what": kinds.get(job.get("type"), "")},
           "audience": plan.get("audience", ""), "website": site.website(), "pillar_pages": _pillars(),
           "services": _services(), **_preset_files("topics.md", "claims.md", "voice.md"),
           "ideas": _existing("growth", "ideas.md"), "priorities": _existing("seo", "priorities.md"),
           "published": [{"title": p.get("title", ""), "slug": p.get("slug", ""), "keyword": p.get("keyword", "")}
                         for p in publish.published()[-60:]],
           "news": [{k: pick.get(k, "") for k in ("title", "link", "source", "why")} for pick in digest.latest()[:8]]}
    if job["stage"] == "CHANGES":
        last = (job.get("history") or [{}])[-1]
        ctx["review"] = _existing("blog", job["job"], "qa", f"review-r{int(job.get('round', 2)) - 1}.md")
        ctx["verdict"] = last.get("note", "")
    return WORK, reason, ctx


def _reviewer(force: bool) -> tuple:
    waiting = state.jobs("REVIEW")
    if not waiting:
        return IDLE, "nothing to review", {}
    job = waiting[0]
    folder = state.job_dir(job["job"])
    earlier = [marketing.rel(p) for p in sorted((folder / "qa").glob("review-r*.md"))
               if p.name != f"review-r{job['round']}.md"]
    ctx = {"job": job["job"], "stage": "REVIEW", "round": job["round"], "rounds": state.rounds(job),
           "type": job.get("type", ""), "folder": marketing.rel(folder), "post": marketing.rel(folder / "post.md"),
           "review": marketing.rel(folder / "qa" / f"review-r{job['round']}.md"), "earlier_reviews": earlier,
           "audience": _plan().get("audience", ""), "website": site.website(), "pillar_pages": _pillars(),
           "services": _services(), "published": _existing("published.json"),
           **_preset_files("claims.md", "voice.md")}
    return WORK, f"{job['job']} is waiting for review, round {job['round']}", ctx


def _auditor(force: bool) -> tuple:
    why = "" if force else _weekly_due("seo-auditor")
    if why:
        return IDLE, why, {}
    inventory = _existing("site", "inventory.json")
    if not inventory:
        return PROBLEM, "no site inventory yet: the site-refresh job has to run first", {}
    today = marketing.now().date().isoformat()
    ctx = {"date": today, "week": marketing.week(), "website": site.website(), "inventory": inventory,
           "pages": marketing.rel(marketing.path("site", "pages")), "published": _existing("published.json"),
           "audit": marketing.rel(marketing.path("seo", f"audit-{today}.md")),
           "priorities": marketing.rel(marketing.path("seo", "priorities.md")),
           "last_audits": [marketing.rel(p) for p in sorted(marketing.path("seo").glob("audit-*.md"))[-2:]],
           "audience": _plan().get("audience", ""), "pillar_pages": _pillars(),
           **_preset_files("claims.md", "voice.md")}
    return WORK, "weekly SEO audit due", ctx


def _growth(force: bool) -> tuple:
    why = "" if force else _weekly_due("growth")
    if why:
        return IDLE, why, {}
    today = marketing.now().date().isoformat()
    ctx = {"date": today, "week": marketing.week(), "website": site.website(),
           "report": marketing.rel(marketing.path("growth", f"report-{today}.md")),
           "todo": marketing.rel(marketing.path("growth", "todo.md")),
           "ideas": marketing.rel(marketing.path("growth", "ideas.md")),
           "page_drafts": marketing.rel(pages.drafts_dir()), "max_page_drafts": MAX_PAGE_DRAFTS,
           "drafts_now": [{k: d[k] for k in ("slug", "title", "live", "changed")} for d in pages.drafts()],
           "priorities": _existing("seo", "priorities.md"), "inventory": _existing("site", "inventory.json"),
           "published": _existing("published.json"),
           "last_reports": [marketing.rel(p) for p in sorted(marketing.path("growth").glob("report-*.md"))[-2:]],
           "audience": _plan().get("audience", ""), "pillar_pages": _pillars(), "services": _services(),
           **_preset_files("claims.md", "voice.md", "topics.md")}
    return WORK, "weekly growth review due", ctx


def _director(force: bool) -> tuple:
    runs, today = _runs(), marketing.now().date().isoformat()
    seen = set(runs.get("director_seen") or [])
    held, keys = [], []
    for job in state.jobs():
        if job["stage"] in ("HOLD", "ERROR"):
            last = (job.get("history") or [{}])[-1]
            key = f"{job['job']}:{job['stage']}:{last.get('at', '')}"
            keys.append(key)
            held.append({"job": job["job"], "stage": job["stage"], "since": last.get("at", ""),
                         "by": last.get("agent", ""), "note": last.get("note", ""), "new": key not in seen})
    drafts = []
    for draft in pages.waiting():
        key = f"page:{draft['slug']}:{draft['sha256'][:16]}"
        keys.append(key)
        drafts.append({"slug": draft["slug"], "title": draft["title"], "path": draft["path"],
                       "live": draft["live"], "new": key not in seen})
    fresh = [k for k in keys if k not in seen]
    daily = runs.get("site-director") != today and _past("site-director")
    if not (force or daily or fresh):
        return IDLE, ("nothing new since the last look" if runs.get("site-director") == today
                      else f"daily review not before {_after('site-director')}"), {}
    stages: dict = {}
    for job in state.jobs():
        stages[job["stage"]] = stages.get(job["stage"], 0) + 1
    week_pages = sum(1 for a in pages.actions() if a.get("action") == "publish_page" and a.get("week") == marketing.week())
    ctx = {"date": today, "report": marketing.rel(marketing.path("director", f"report-{today}.md")),
           "held_jobs": held, "page_drafts": drafts, "jobs_by_stage": stages, "stop_file": marketing.stopped(),
           "pages_published_this_week": week_pages, "max_pages_per_week": int(site.settings().get("max_pages_per_week", 2)),
           "todo": _existing("growth", "todo.md"), "priorities": _existing("seo", "priorities.md"),
           "website": site.website(), "services": _services(), **_preset_files("claims.md", "voice.md"),
           "_seen": keys, "_daily": bool(daily or force)}
    reason = (f"{len(fresh)} new thing(s) to decide" if fresh else "daily review due")
    return WORK, reason, ctx


PRECHECKS = {"blog-writer": _writer, "blog-reviewer": _reviewer, "seo-auditor": _auditor, "growth": _growth,
             "site-director": _director}


def precheck(agent: str, force: bool = False) -> tuple[str, str, dict]:
    """Is there work for this agent now? Free: no model is called."""
    if agent not in PRECHECKS:
        return PROBLEM, f"'{agent}' is not a marketing agent", {}
    return PRECHECKS[agent](force)


# ------------------------------------------------------------------ the two scripts

def python_job(agent: str) -> tuple[str, str]:
    """Run one of the plain-script agents: the publisher every cycle, the site refresh weekly."""
    if agent == "blog-publisher":
        return publish.run()
    if agent == "site-refresh":
        why = _weekly_due(agent)
        if why:
            return IDLE, why
        code, reason = crawl.run()
        if code == WORK:
            _mark(**{agent: marketing.week()})
        return code, reason
    return PROBLEM, f"'{agent}' is not a marketing job"


# ------------------------------------------------------------------ after a Claude run

def after_run(agent: str, ctx: dict, ok: bool) -> None:
    """Note that the agent ran, and count a cycle against a job that did not move. A run
    that failed is noted too: a failing agent must not be started again every cycle."""
    ctx, runs, week = ctx or {}, _runs(), marketing.week()
    if agent in WEEKLY and ok:
        _mark(**{agent: week})
    elif agent in WEEKLY:
        failed = dict(runs.get("failed") or {})
        tries = failed.get(agent) or [week, 0]
        failed[agent] = [week, min((tries[1] if tries[0] == week else 0) + 1, MAX_TRIES)]
        _mark(failed=failed)
    if agent == "site-director":
        seen = list(dict.fromkeys(list(runs.get("director_seen") or []) + list(ctx.get("_seen") or [])))[-300:]
        done = {"director_seen": seen}
        if ctx.get("_daily"):
            done["site-director"] = marketing.now().date().isoformat()
        _mark(**done)
    job = ctx.get("job")
    if job and agent in ("blog-writer", "blog-reviewer") and state.load(job).get("stage") == ctx.get("stage"):
        state.stuck(job)
