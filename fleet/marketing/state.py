"""Blog jobs and their stages.

A blog job is one folder, data/marketing/blog/<YYYY-MM-DD>-<slot>/, and its STATE.json is
where the agents meet. Only this file changes it:

    DRAFTING -> REVIEW -> (CHANGES -> REVIEW)* -> APPROVED -> PUBLISHED

    HOLD      the review rounds are used up, or a publish guard tripped
    ERROR     the job sat at one stage for three runner cycles
    REJECTED  ended by the site director or the owner

Commands (`python3 -m fleet.marketing.state <command>`), each answering in JSON:

    list                                        every job and its stage
    show <job>                                  one job: its state and its files
    submit <job>                                the writer hands the post in; it is validated first
    verdict <job> approve|changes "<summary>"   the reviewer decides
    hold|release|reject <job> "<note>"          the site director, or the owner
    new [slot] [type]                           start today's job by hand (never an agent)

Who may do what. The runner starts each agent with FLEET_AGENT (its name) and, when the
run belongs to one job, FLEET_JOB. With FLEET_AGENT set, only that role's commands work:
the writer submits, the reviewer gives verdicts, the site director holds, releases and
rejects. With FLEET_JOB set, every other job id is refused. FLEET_DRY=1 refuses every
change. With none of them set, a person is at the terminal and everything is allowed.

An approval pins the sha256 of post.md in STATE.json: the publisher holds any post that
changed afterwards. Every change of stage is added to "history" with the time, who did it
and a note.
"""
from __future__ import annotations

import hashlib
import json
import sys

from .. import config, marketing, preset
from . import site, validate

STAGES = ("DRAFTING", "REVIEW", "CHANGES", "APPROVED", "PUBLISHED", "HOLD", "ERROR", "REJECTED")
ROLES = {"blog-writer": ("submit",), "blog-reviewer": ("verdict",), "site-director": ("hold", "release", "reject")}
DOING = {"verdict": "give a verdict", "publish": "mark a job published", "stuck": "count a job's cycles"}
STUCK_CYCLES = 3


# ------------------------------------------------------------------ reading

def job_dir(job: str):
    return marketing.job_dir(job)


def load(job: str) -> dict:
    """A job's STATE.json ({} when there is no such job)."""
    try:
        state = config.load_json(job_dir(job) / "STATE.json", {})
    except ValueError:
        return {}
    return state if isinstance(state, dict) and state.get("stage") else {}


def jobs(stage: str = "") -> list:
    """Every job's state, oldest first; only those at `stage` when one is given."""
    folder = marketing.path("blog")
    names = [p.name for p in folder.iterdir() if marketing.JOB_RE.match(p.name)] if folder.is_dir() else []
    names.sort(key=lambda n: (n[:10], int(n[11:])))
    states = [s for s in (load(n) for n in names) if s]
    return [s for s in states if s["stage"] == stage] if stage else states


def post_hash(job: str) -> str:
    """sha256 of the job's post.md ("" when there is none)."""
    try:
        return hashlib.sha256((job_dir(job) / "post.md").read_bytes()).hexdigest()
    except (OSError, ValueError):
        return ""


def rounds(state: dict) -> int:
    """How many reviews this job may have: the setting, or one more after a release."""
    return max(int(site.marketing_settings().get("review_rounds", 2)), int(state.get("granted", 0)))


def show(job: str) -> dict:
    why = _bound(job)
    state = {} if why else load(job)
    if not state:
        return _no(job, why or f"no job '{job}'")
    folder = job_dir(job)
    meta, _ = validate.front_matter(marketing.read(folder / "post.md"))
    files = sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())
    return dict(state, ok=True, rounds=rounds(state), folder=marketing.rel(folder), files=files,
                title=meta.get("title", ""))


# ------------------------------------------------------------------ who may do what

def _bound(job: str) -> str:
    bound = config.env("FLEET_JOB")
    return f"this run is bound to job {bound}" if bound and job != bound else ""


def _refusal(action: str, job: str) -> str:
    """Why this caller may not do this now ("" when it may)."""
    agent = config.env("FLEET_AGENT")
    if config.flag("FLEET_DRY"):
        return "dry run (FLEET_DRY): no stage is changed"
    if agent and action not in ROLES.get(agent, ()):
        return f"{agent} may not {DOING.get(action, action)}"
    return _bound(job)


def _no(job: str, why: str, **more) -> dict:
    return dict({"ok": False, "job": job, "stage": load(job).get("stage", ""), "error": why}, **more)


def _open(action: str, job: str, stages: tuple) -> tuple:
    """(state, "") when `action` may go ahead on this job, else ({}, why not)."""
    why = _refusal(action, job)
    state = {} if why else load(job)
    if not why and not state:
        why = f"no job '{job}'"
    if not why and state["stage"] not in stages:
        why = f"{job} is at {state['stage']}; {action} needs {' or '.join(stages)}"
    return ({}, why) if why else (state, "")


def _move(state: dict, to: str, note: str, agent: str = "", **fields) -> dict:
    """The one place a stage changes. The history line is written with it."""
    who = agent or config.env("FLEET_AGENT") or "owner"
    entry = {"at": marketing.stamp(), "agent": who, "from": state["stage"], "to": to,
             "round": fields.get("round", state.get("round", 1)), "note": " ".join(str(note).split())[:500]}
    state.update(fields, stage=to, cycles=0, updated=entry["at"])
    state.setdefault("history", []).append(entry)
    config.save_json(job_dir(state["job"]) / "STATE.json", state)
    return {"ok": True, "job": state["job"], "stage": to, "round": state.get("round", 1)}


def _decided(action: str, result: dict, note: str) -> dict:
    """The site director's decisions are also kept in one log of their own."""
    if result.get("ok") and config.env("FLEET_AGENT") == "site-director":
        marketing.append_line(marketing.path("director", "actions.jsonl"), {
            "at": marketing.stamp(), "agent": "site-director", "action": action, "job": result["job"],
            "stage": result["stage"], "note": " ".join(str(note).split())[:500]})
    return result


# ------------------------------------------------------------------ transitions

def new(slot: int = 1, post_type: str = None, by: str = "owner") -> str:
    """Create today's job folder and its STATE.json at DRAFTING. Returns the job id.
    The runner's precheck calls this, or a person at the terminal; never an agent."""
    if config.env("FLEET_AGENT"):
        raise PermissionError("agents do not start jobs")
    today = marketing.now().date()
    job = f"{today.isoformat()}-{int(slot)}"
    folder = job_dir(job)
    if (folder / "STATE.json").exists():
        raise FileExistsError(f"job {job} already exists")
    plan = preset.load().section("marketing")
    types = [t.get("id") for t in plan.get("post_types") or [] if isinstance(t, dict)]
    kind = post_type or (plan.get("schedule") or {}).get(marketing.DAYS[today.weekday()]) or (types[0] if types else "")
    if types and kind not in types:
        raise ValueError(f"'{kind}' is not one of the post types: {', '.join(types)}")
    at = marketing.stamp()
    (folder / "qa").mkdir(parents=True, exist_ok=True)
    config.save_json(folder / "STATE.json", {
        "job": job, "date": today.isoformat(), "slot": int(slot), "type": kind, "stage": "DRAFTING",
        "round": 1, "reviewed": 0, "granted": 0, "sha256": "", "cycles": 0, "created": at, "updated": at,
        "history": [{"at": at, "agent": by, "from": "", "to": "DRAFTING", "round": 1, "note": "job created"}]})
    return job


def submit(job: str) -> dict:
    """The writer hands the post in. Blocking problems keep the job where it is."""
    state, why = _open("submit", job, ("DRAFTING", "CHANGES"))
    if why:
        return _no(job, why)
    result = validate.run(job_dir(job))
    if result["blocking"]:
        return _no(job, "the validator found blocking problems: fix them and submit again",
                   blocking=result["blocking"], warnings=result["warnings"])
    return dict(_move(state, "REVIEW", f"submitted for review, round {state['round']}"), warnings=result["warnings"])


def verdict(job: str, decision: str, summary: str = "") -> dict:
    """The reviewer decides. Approve pins the post's hash; changes sends it back, or holds
    it when the review rounds are used up."""
    state, why = _open("verdict", job, ("REVIEW",))
    if why:
        return _no(job, why)
    decision, summary = str(decision).strip().lower(), " ".join(str(summary or "").split())
    review = job_dir(job) / "qa" / f"review-r{state['round']}.md"
    if decision not in ("approve", "changes"):
        return _no(job, 'the verdict is "approve" or "changes"')
    if config.env("FLEET_AGENT") and not review.is_file():
        return _no(job, f"write {marketing.rel(review)} first: the verdict rests on the written review")
    if decision == "approve":
        result = validate.run(job_dir(job))
        if result["blocking"]:
            return _no(job, "not approved: the validator still finds blocking problems (give a changes verdict)",
                       blocking=result["blocking"])
        return _move(state, "APPROVED", summary or "approved", sha256=post_hash(job), reviewed=state["round"])
    if not summary:
        return _no(job, "say in one line what has to change")
    if state["round"] >= rounds(state):
        return _move(state, "HOLD", f"review rounds used up ({rounds(state)}). Last verdict: {summary}",
                     reviewed=state["round"])
    return _move(state, "CHANGES", summary, round=state["round"] + 1, reviewed=state["round"])


def hold(job: str, note: str = "", agent: str = "") -> dict:
    """Stop a job where it is until someone releases or rejects it."""
    state, why = _open("hold", job, ("DRAFTING", "REVIEW", "CHANGES", "APPROVED", "ERROR"))
    return _no(job, why) if why else _decided("hold", _move(state, "HOLD", note or "held", agent), note)


def release(job: str, note: str = "") -> dict:
    """Put a held or stuck job back in front of the reviewer, for one more review. A job
    that has no post yet goes back to the writer instead."""
    state, why = _open("release", job, ("HOLD", "ERROR"))
    if why:
        return _no(job, why)
    if not post_hash(job):
        return _decided("release", _move(state, "DRAFTING", note or "released: no post yet, back to the writer"), note)
    again = state["round"] + 1 if state.get("reviewed", 0) >= state["round"] else state["round"]
    return _decided("release", _move(state, "REVIEW", note or "released for one more review", round=again,
                                     granted=max(int(state.get("granted", 0)), again), sha256=""), note)


def reject(job: str, note: str = "") -> dict:
    """End a job. Nothing of it is published."""
    state, why = _open("reject", job, ("DRAFTING", "REVIEW", "CHANGES", "APPROVED", "HOLD", "ERROR"))
    return _no(job, why) if why else _decided("reject", _move(state, "REJECTED", note or "rejected"), note)


def published(job: str, url: str, agent: str = "blog-publisher") -> dict:
    """APPROVED -> PUBLISHED. Only publish.py calls this, after the site took the post."""
    state, why = _open("publish", job, ("APPROVED",))
    return _no(job, why) if why else _move(state, "PUBLISHED", f"published at {url}", agent, url=url)


def stuck(job: str, agent: str = "runner") -> dict:
    """A runner cycle ended with the job where it was. The third such cycle is an ERROR."""
    state, why = _open("stuck", job, ("DRAFTING", "REVIEW", "CHANGES"))
    if why:
        return _no(job, why)
    state["cycles"] = int(state.get("cycles", 0)) + 1
    if state["cycles"] >= STUCK_CYCLES:
        return _move(state, "ERROR", f"still at {state['stage']} after {state['cycles']} runner cycles", agent)
    config.save_json(job_dir(job) / "STATE.json", state)
    return {"ok": True, "job": job, "stage": state["stage"], "cycles": state["cycles"]}


# ------------------------------------------------------------------ command line (what the agents may run)

def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command, args = (argv[0] if argv else ""), argv[1:]
    if command == "list" and not args:
        out = {"ok": True, "jobs": [{"job": s["job"], "stage": s["stage"], "type": s.get("type", ""),
                                     "round": s.get("round", 1), "updated": s.get("updated", "")} for s in jobs()]}
    elif command == "show" and len(args) == 1:
        out = show(args[0])
    elif command == "submit" and len(args) == 1:
        out = submit(args[0])
    elif command == "verdict" and len(args) >= 2:
        out = verdict(args[0], args[1], " ".join(args[2:]))
    elif command in ("hold", "release", "reject") and args:
        out = {"hold": hold, "release": release, "reject": reject}[command](args[0], " ".join(args[1:]))
    elif command == "new" and len(args) <= 2:
        try:
            job = new(int(args[0]) if args else 1, args[1] if len(args) > 1 else None)
            out = {"ok": True, "job": job, "stage": "DRAFTING"}
        except (PermissionError, FileExistsError, ValueError) as e:
            out = {"ok": False, "error": str(e)}
    else:
        print(__doc__)
        return 2
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
