"""The marketing fleet: a blog pipeline, a weekly look at the site, and new website pages.

Five headless Claude agents and two plain scripts share one folder, data/marketing/:

    blog-writer     drafts a post           blog/<date>-<slot>/post.md
    blog-reviewer   checks it, decides      blog/<job>/qa/review-r<n>.md
    blog-publisher  (script) publishes what was approved, through the site adapter
    site-refresh    (script) reads the agency's own site once a week     site/
    seo-auditor     weekly audit of that reading                         seo/
    growth          weekly report, to-dos, post ideas, page drafts       growth/
    site-director   decides on held jobs, publishes page drafts          director/

The agents never talk to each other. They meet in files, and the only things an agent may
*do* are the commands in this package (`python3 -m fleet.marketing.state ...`, `.validate`,
`.pages`), which check who is calling and refuse what that role may not do. Every guard is
code the agents cannot edit: the validator, the hash pinned at approval, the daily and
weekly caps, and the STOP file.

This file holds the few things every module here needs: where the data lives, the clock,
and the owner's brake.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from .. import config

WORK, IDLE, PROBLEM = "work", "idle", "problem"
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
JOB_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{1,2}$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def now() -> dt.datetime:
    """The clock every marketing module reads (one place for the tests to set the time)."""
    return dt.datetime.now()


def stamp() -> str:
    return now().strftime("%Y-%m-%d %H:%M:%S")


def week(day: dt.date = None) -> str:
    """The ISO week of a day, as "2026-W50": the marker for once-a-week work."""
    iso = (day or now().date()).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def path(*parts: str) -> Path:
    """A path under data/marketing. Nothing is created: reading must not leave folders behind."""
    return config.data_dir().joinpath("marketing", *parts)


def job_dir(job: str) -> Path:
    """The folder of a blog job. The id is checked first, so it can never point elsewhere."""
    if not JOB_RE.match(str(job or "")):
        raise ValueError(f"'{job}' is not a job id (they look like 2026-01-31-1)")
    return path("blog", str(job))


def rel(target) -> str:
    """A path as the agents should see it: relative to the project when it is inside it."""
    try:
        return str(Path(target).resolve().relative_to(config.ROOT))
    except ValueError:
        return str(target)


def stopped() -> bool:
    """The owner's brake: while data/marketing/STOP exists, nothing is published."""
    return path("STOP").exists()


def read(target) -> str:
    try:
        return Path(target).read_text(encoding="utf-8")
    except OSError:
        return ""


def append_line(target, entry: dict) -> None:
    """One JSON line at the end of a .jsonl file."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
