"""The blog publisher: a plain script, no model. It publishes what the reviewer approved
and nothing else.

    python3 -m fleet.marketing.publish

For each APPROVED job, oldest first, every guard has to pass:

    STOP file present                    nothing is published; the run ends
    post.md changed since approval       HOLD (the pinned sha256 no longer matches)
    the validator finds a blocker        HOLD (the same checks as at submit, run again)
    the slug is already published        HOLD (a post is never overwritten)
    today's posts reached the cap        wait quietly (site.max_posts_per_day)

Then the post goes to the site through the adapter in agents/config.json, the job gets
publish.json and the stage PUBLISHED, data/marketing/published.json gets a line, and one
note goes to Telegram. If the site refuses, the job stays APPROVED and the next run tries
again. In a dry run the same happens except that the post is kept in data/outbox instead
of reaching the site, and the note says so.

`run()` returns ("work" | "idle" | "problem", reason) for the runner.
"""
from __future__ import annotations

import sys

from .. import config, marketing, telegram
from . import site, state, validate

NAME = "blog-publisher"


def published() -> list:
    """Everything the fleet has published: [{title, slug, url, keyword, type, date}]."""
    listed = config.load_json(marketing.path("published.json"), [])
    return [p for p in listed if isinstance(p, dict)] if isinstance(listed, list) else []


def _guard(job: dict, meta: dict) -> str:
    """Why this approved job must be held ("" when it may be published)."""
    if state.post_hash(job["job"]) != job.get("sha256"):
        return "post.md changed after it was approved"
    blocking = validate.run(state.job_dir(job["job"]))["blocking"]
    if blocking:
        return "the validator found blocking problems at publish time: " + "; ".join(blocking[:3])
    if any(p.get("slug") == meta.get("slug") for p in published()):
        return f"a post with the slug '{meta.get('slug')}' is already published"
    return ""


def _publish(job: dict, meta: dict, body: str, today: str) -> str:
    """Send one post to the site and write the books. Returns its address."""
    folder = state.job_dir(job["job"])
    record = config.load_json(folder / "publish.json", {})
    if record.get("sha256") == job["sha256"] and record.get("url"):
        url = record["url"]                         # the site has it already: an earlier run died before the books
    else:
        url = site.publish_post(dict(meta, date=today), body)
        config.save_json(folder / "publish.json", {
            "job": job["job"], "url": url, "slug": meta["slug"], "sha256": job["sha256"], "at": marketing.stamp(),
            "adapter": site.settings().get("adapter"), "dry_run": config.dry_run()})
    state.published(job["job"], url, agent=NAME)
    entry = {"title": meta.get("title", ""), "slug": meta.get("slug", ""), "url": url,
             "keyword": meta.get("keyword", ""), "type": meta.get("type") or job.get("type", ""), "date": today}
    config.save_json(marketing.path("published.json"), published() + [entry])
    note = (f"Dry run, not published: {entry['title']} (it would be at {url})" if config.dry_run()
            else f"Published on the blog: {entry['title']} {url}")
    telegram.send(note, topic="general")
    return url


def run() -> tuple:
    """One pass over the approved jobs. (code, reason)."""
    if config.env("FLEET_AGENT"):
        return marketing.PROBLEM, "the publisher is the runner's job: agents do not publish"
    if config.flag("FLEET_DRY"):
        return marketing.IDLE, "dry run (FLEET_DRY): nothing is published"
    approved = state.jobs("APPROVED")
    if not approved:
        return marketing.IDLE, "nothing approved"
    today = marketing.now().date().isoformat()
    cap = int(site.settings().get("max_posts_per_day", 1))
    done, held, waiting = [], [], ""
    for job in approved:
        if marketing.stopped():
            waiting = "STOP file present: nothing is published"
            break
        meta, body = validate.front_matter(marketing.read(state.job_dir(job["job"]) / "post.md"))
        why = _guard(job, meta)
        if why:
            state.hold(job["job"], why, agent=NAME)
            held.append(job["job"])
            continue
        if sum(1 for p in published() if p.get("date") == today) >= cap:
            waiting = f"today's cap of {cap} post(s) is reached"
            break
        try:
            _publish(job, meta, body, today)
        except site.SiteError as e:
            return marketing.PROBLEM, f"{job['job']} not published: {e}"
        done.append(job["job"])
    left = len(approved) - len(done) - len(held)
    parts = [f"published {', '.join(done)}" if done else "", f"held {', '.join(held)}" if held else "",
             f"{waiting}; {left} approved job(s) waiting" if waiting else ""]
    return (marketing.WORK if done or held else marketing.IDLE), "; ".join(p for p in parts if p)


if __name__ == "__main__":
    code, reason = run()
    print(f"{code}: {reason}")
    sys.exit(1 if code == marketing.PROBLEM else 0)
