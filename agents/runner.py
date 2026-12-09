"""Agent runner: one cycle of one scheduled agent. Your scheduler (launchd, cron, systemd)
calls this every `interval_seconds`; most cycles cost nothing.

  python agents/runner.py --list                     the agents and whether they are on
  python agents/runner.py prospector --precheck-only what the precheck decides, no Claude
  python agents/runner.py prospector --dry-run       precheck, then print the Claude command and prompt
  python agents/runner.py prospector --force --preview   a test cycle: nothing is posted or published
  python agents/runner.py prospector --force         one real cycle now

Order: agent lock -> pause check -> PRECHECK (plain Python, free: work / idle / problem)
-> for a `claude` agent, a run slot and one headless `claude -p` with that agent's own
instructions and permission list -> log line, transcript, cost tally. A `python` agent is
just its function.

The Claude login is handed to the CLI through a pipe, never the environment, and the run
never inherits the bot's .env: the environment is snapshotted before anything loads it.
The agent's own commands (python3 -m fleet....) read .env themselves, as code the agent
cannot change.
"""
from __future__ import annotations

import os

BASE_ENV = dict(os.environ)          # before fleet.config loads .env into this process

import argparse
import datetime as dt
import json
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from fleet import config, llm, telegram  # noqa: E402

WORK, IDLE, PROBLEM = "work", "idle", "problem"
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MARKETING = ("blog-writer", "blog-reviewer", "seo-auditor", "growth", "site-director")
MARKETING_JOBS = ("blog-publisher", "site-refresh")
# Which variable in secrets/claude.env is handed over, and through which descriptor.
LOGIN_FD = {"CLAUDE_CODE_OAUTH_TOKEN": "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
            "ANTHROPIC_API_KEY": "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR"}
# Everything that could carry a credential, or point Claude somewhere else.
STRIP_VARS = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", "ANTHROPIC_API_KEY",
              "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
              "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "TELEGRAM_BOT_TOKEN", "IG_ACCESS_TOKEN",
              "IG_APP_SECRET", "GMAIL_APP_PASSWORD", "WP_APP_PASSWORD", "SITE_WEBHOOK_SECRET")


# ------------------------------------------------------------------ basics

def agent_home() -> Path:
    return llm.agent_home()


def state_file() -> Path:
    return agent_home() / "agents-state.json"


def state() -> dict:
    return config.load_json(state_file(), {})


def settings() -> dict:
    return config.load_json(HERE / "config.json", {})


def acfg(agent: str) -> dict:
    return (settings().get("agents") or {}).get(agent, {})


def log(agent: str, message: str) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} [{agent}] {message}"
    with open(config.data("logs", f"agent-{agent}-{dt.date.today()}.log"), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def notify(agent: str, kind: str, text: str, every_hours: float = 6) -> None:
    """One Telegram notice per kind per every_hours, never one per cycle."""
    st = state()
    seen = st.setdefault("_notices", {})
    if time.time() - seen.get(f"{agent}:{kind}", 0) < every_hours * 3600:
        return
    telegram.send(text, topic="general")
    seen[f"{agent}:{kind}"] = time.time()
    config.save_json(state_file(), st)


def mark(agent: str, **fields) -> None:
    st = state()
    st.setdefault(agent, {}).update(last_run=dt.datetime.now().isoformat(timespec="seconds"), **fields)
    config.save_json(state_file(), st)


class Lock:
    """A mkdir lock holding its owner's pid; a lock whose process has gone is taken over."""

    def __init__(self, name: str):
        self.dir = agent_home() / "locks" / name
        self.held = False

    def __enter__(self):
        self.dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.dir.mkdir()
        except FileExistsError:
            try:
                os.kill(int((self.dir / "pid").read_text()), 0)
                return None                       # alive: someone else has it
            except (OSError, ValueError):
                pass                              # stale
        (self.dir / "pid").write_text(str(os.getpid()))
        self.held = True
        return self

    def __exit__(self, *exc):
        if self.held:
            shutil.rmtree(self.dir, ignore_errors=True)


def run_slot(wait_minutes: int):
    """At most `max_parallel_claude` agent runs at once."""
    slots = int((settings().get("runner") or {}).get("max_parallel_claude", 1))
    started = time.time()
    while True:
        for i in range(slots):
            lock = Lock(f"_slot-{i}")
            if lock.__enter__():
                return lock
        if time.time() - started > wait_minutes * 60:
            return None
        time.sleep(30)


def hhmm(text: str) -> dt.time:
    hour, minute = str(text).split(":")
    return dt.time(int(hour), int(minute))


def cost_today(agent: str) -> float:
    return float(((state().get(agent) or {}).get("cost") or {}).get(str(dt.date.today()), 0))


def add_cost(agent: str, usd: float) -> None:
    st = state()
    cost = st.setdefault(agent, {}).setdefault("cost", {})
    today = str(dt.date.today())
    cost[today] = round(float(cost.get(today, 0)) + float(usd or 0), 4)
    for day in sorted(cost)[:-30]:                # keep a month
        cost.pop(day)
    config.save_json(state_file(), st)


def stored_login():
    """(variable, value) from secrets/claude.env: a subscription token or an API key."""
    try:
        for line in (agent_home() / "secrets" / "claude.env").read_text().splitlines():
            key, eq, value = line.strip().partition("=")
            value = value.strip().strip("'\"")
            if eq and key in LOGIN_FD and value:
                return key, value
    except OSError:
        pass
    return None


# ------------------------------------------------------------------ prechecks (free)

def once_a_day(agent: str, force: bool) -> tuple:
    c = acfg(agent)
    if force:
        return WORK, "forced", {}
    if (state().get(agent) or {}).get("day") == str(dt.date.today()):
        return IDLE, "already ran today", {}
    if dt.datetime.now().time() < hhmm(c.get("after", "00:00")):
        return IDLE, f"not before {c.get('after')}", {}
    return WORK, "daily run due", {}


def pre_prospector(a) -> tuple:
    from fleet import prospects, store
    c, now = acfg("prospector"), dt.datetime.now()
    start, end = (hhmm(x) for x in (c.get("window") or ["09:00", "18:00"]))
    in_window = DAYS[now.weekday()] in (c.get("days") or DAYS[:5]) and start <= now.time() <= end
    if not in_window and not a.force:
        return IDLE, "outside the working window", {}
    queued = store.prospects("queued")
    done = ((state().get("prospector") or {}).get("slots") or {}).get(str(dt.date.today()), [])
    due = [s for s in c.get("discovery_slots") or [] if hhmm(s) <= now.time() and s not in done]
    left = max(int(c.get("daily_cap", 6)) - prospects.posted_today(), 0)
    finds = min(int(c.get("finds_per_slot", 3)), left) if (due or a.force) else 0
    if not queued and not finds:
        return IDLE, "daily cap reached" if (due and not left) else "nothing queued, no discovery slot due", {}
    ctx = {"mode": "live" if c.get("post_to_telegram") and not a.preview else "preview",
           "queued": len(queued), "find_target": finds, "daily_cap": int(c.get("daily_cap", 6)), "_slots": due}
    if not finds:
        ctx["note"] = "No discovery this run: handle the queued brands only."
    return WORK, f"{len(queued)} queued, discovery x{finds}", ctx


def precheck(agent: str, a) -> tuple:
    if agent == "prospector":
        return pre_prospector(a)
    if agent in MARKETING:
        from fleet.marketing import jobs
        return jobs.precheck(agent, force=a.force)
    if agent in ("news", "director-daily"):
        return once_a_day(agent, a.force)
    if agent in MARKETING_JOBS:
        return WORK, "python job", {}
    return PROBLEM, f"no precheck for '{agent}'", {}


def run_python(agent: str, a) -> tuple:
    """A plain-Python agent. Returns (ok, summary)."""
    if agent == "news":
        from fleet import digest
        result = digest.run(post=not a.preview)
        return True, f"{len(result['picks'])} pick(s)"
    if agent == "director-daily":
        from fleet import director
        result = director.daily(post=not a.preview)
        return True, f"{len(result['lessons'])} lesson(s) proposed"
    from fleet.marketing import crawl, jobs
    if a.preview:
        os.environ["FLEET_DRY"] = "1"             # the publisher honours it: nothing is published
    if agent == "site-refresh" and a.force:       # the crawl is read-only; a forced one ignores the weekly schedule
        code, reason = crawl.run()
    else:
        code, reason = jobs.python_job(agent)
    return code != PROBLEM, f"{code}: {reason}"


# ------------------------------------------------------------------ Claude

def claude_bin() -> str:
    pinned = agent_home() / "bin" / "claude"
    return str(pinned) if pinned.exists() else (config.env("CLAUDE_BIN") or shutil.which("claude") or "")


def command(agent: str, body: str) -> list:
    c, folder = acfg(agent), HERE / agent
    return [claude_bin() or "claude", "-p", body,
            "--model", c.get("model", "claude-sonnet-5-5"), "--effort", c.get("effort", "medium"),
            "--permission-mode", "dontAsk",
            "--settings", str(folder / "claude-settings.json"),
            "--setting-sources", "user",                    # a project .claude/settings.local.json never applies
            "--tools", c.get("tools", "Bash,Read,Write,Edit,Glob,Grep"),
            "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
            "--output-format", "stream-json", "--verbose",  # the whole transcript, result last
            "--max-budget-usd", str(c.get("max_budget_usd_per_run", 3))]


def run_claude(agent: str, ctx: dict, a):
    folder = HERE / agent
    shown = {k: v for k, v in ctx.items() if not k.startswith("_")}
    body = (f"{(folder / 'prompt.md').read_text(encoding='utf-8')}\n\n---\nThis cycle "
            f"({dt.datetime.now():%a %d %b %Y %H:%M}), prepared by the runner:\n```json\n"
            f"{json.dumps(shown, indent=2, ensure_ascii=False)}\n```\n")
    cmd = command(agent, body)
    if a.dry_run:
        print(" ".join(x if len(x) < 80 else x[:60] + "..." for x in cmd))
        print(body)
        return {"dry_run": True}
    if config.data_dir().resolve() != (ROOT / "data").resolve():
        log(agent, f"data folder is {config.data_dir()}, not ./data")
        return {"refused": "the agents' permission lists name ./data, so scheduled Claude agents need the data "
                           "folder there: unset FLEET_DATA for them"}
    login = stored_login()
    if not login or not claude_bin():
        log(agent, "no Claude login in secrets/claude.env, or no claude CLI found")
        notify(agent, "login", f"⚠️ {agent}: no Claude login or CLI. See docs/setup.md, 'Scheduled agents'.", 24)
        return None
    slot = run_slot(int((settings().get("runner") or {}).get("slot_wait_minutes", 20)))
    if slot is None:
        log(agent, "no free Claude run slot after waiting; skipped this cycle")
        return None
    try:
        return _run(agent, cmd, login, ctx, preview=a.preview)
    finally:
        slot.__exit__()


def _run(agent: str, cmd: list, login, ctx: dict, preview: bool):
    c = acfg(agent)
    out_dir = config.data("logs", agent, "x").parent
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_f, err_f = out_dir / f"run-{stamp}.jsonl", out_dir / f"run-{stamp}.err"
    for old in sorted(out_dir.glob("run-*"))[:-120]:        # keep about the last 60 runs
        old.unlink()
    env = {k: v for k, v in BASE_ENV.items() if k not in STRIP_VARS}
    env.update(CLAUDE_CONFIG_DIR=str(agent_home() / "claude-config"), DISABLE_AUTOUPDATER="1",
               FLEET_AGENT=agent, FLEET_DATA=str(config.data_dir()),
               PATH=f"{Path(sys.executable).parent}{os.pathsep}{BASE_ENV.get('PATH', '')}")
    if ctx.get("job"):
        env["FLEET_JOB"] = str(ctx["job"])
    if preview or not c.get("post_to_telegram", True):
        env.update(FLEET_PREVIEW="1", FLEET_DRY="1")         # drafts to a preview file, no stage changes
    read_fd, write_fd = os.pipe()                           # a few hundred bytes: the write can't block
    os.write(write_fd, login[1].encode())
    os.close(write_fd)
    env[LOGIN_FD[login[0]]] = str(read_fd)
    limit = int(c.get("max_run_minutes", 25)) * 60
    with open(out_f, "w") as so, open(err_f, "w") as se:
        try:                                                # stdin closed: claude -p appends piped stdin to the prompt
            proc = subprocess.Popen(cmd, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=so, stderr=se,
                                    start_new_session=True, env=env, pass_fds=(read_fd,))
        finally:
            os.close(read_fd)
        try:
            code = proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            for sig, wait in ((signal.SIGINT, 20), (signal.SIGTERM, 5), (signal.SIGKILL, 0)):
                if proc.poll() is not None:
                    break
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    break
                time.sleep(wait)
            code = -1
            log(agent, f"Claude run killed after {limit // 60} min")
    if err_f.stat().st_size == 0:
        err_f.unlink()
    result = {}
    for line in out_f.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            result = event
    summary = str(result.get("result") or result.get("subtype") or "").strip().replace("\n", " ")
    raw = summary or out_f.read_text(encoding="utf-8", errors="replace")[-2000:]
    failed = code != 0 or bool(result.get("is_error"))
    if failed and llm.LIMIT_RE.search(raw):
        until = llm.limit_reset(raw)                        # the same login as the bot: pause both
        llm.pause(until, raw)
        log(agent, f"usage limit; paused until {until:%a %H:%M}")
    elif failed and llm.AUTH_RE.search(raw):
        notify(agent, "auth", f"🔑 {agent} can't sign in to Claude. Check secrets/claude.env in {agent_home()}.", 12)
    add_cost(agent, result.get("total_cost_usd") or 0)
    denied = [d.get("tool_name", "?") for d in result.get("permission_denials") or []]
    log(agent, f"claude exit {code} turns={result.get('num_turns')} cost=${float(result.get('total_cost_usd') or 0):.2f}"
               f"{f' refused={denied}' if denied else ''} :: {summary[:400]}")
    return {"code": code, "failed": failed, "summary": summary, "limit": bool(failed and llm.LIMIT_RE.search(raw))}


# ------------------------------------------------------------------ one cycle

def cycle(agent: str, a) -> str:
    """Run one cycle. Returns a one-line outcome (also printed)."""
    c = acfg(agent)
    if not c:
        return f"unknown agent '{agent}' (see agents/config.json)"
    if not c.get("enabled") and not (a.force or a.dry_run or a.precheck_only):
        return f"{agent} is disabled in agents/config.json"
    with Lock(agent) as lock:
        if lock is None:
            log(agent, "previous run still going; skipped")
            return "previous run still going"
        until, _ = llm.paused()
        budget = float(c.get("budget_usd_day", 0) or 0)
        if until and not a.force and c.get("kind") == "claude":
            code, reason, ctx = IDLE, f"Claude is paused until {until:%a %H:%M}", {}
        elif budget and cost_today(agent) >= budget and not a.force:
            code, reason, ctx = IDLE, f"today's notional budget of ${budget:g} is used", {}
        else:
            try:
                code, reason, ctx = precheck(agent, a)
            except Exception as e:
                code, reason, ctx = PROBLEM, f"precheck crashed: {e}", {}
        if code == IDLE:
            return f"idle: {reason}"
        if code == PROBLEM:
            log(agent, f"problem: {reason}")
            notify(agent, "problem", f"⚠️ {agent}: {reason}")
            return f"problem: {reason}"
        log(agent, f"work: {reason}")
        if a.precheck_only:
            return f"work: {reason}\n" + json.dumps({k: v for k, v in ctx.items() if not k.startswith('_')},
                                                    indent=2, ensure_ascii=False)[:8000]
        if c.get("kind") == "python":
            if a.dry_run:
                return f"work: {reason} (python job, not run)"
            ok, summary = run_python(agent, a)
            if not a.preview:                         # a test cycle does not count as today's run
                mark(agent, day=str(dt.date.today()), ok=ok)
            log(agent, f"python job {'ok' if ok else 'FAILED'}: {summary}")
            return f"{'done' if ok else 'failed'}: {summary}"
        result = run_claude(agent, ctx, a)
        if not result or result.get("dry_run"):
            return "dry run" if result else "not run"
        if result.get("refused"):
            return f"problem: {result['refused']}"
        if a.preview:                                 # a test cycle leaves the schedule and the jobs as they were
            mark(agent, last_code=result["code"])
            return f"preview {'failed' if result['failed'] else 'done'}: {result['summary'][:300]}"
        today = str(dt.date.today())
        done = ((state().get(agent) or {}).get("slots") or {}).get(today, [])
        # A slot counts as done even when the run failed: a failing run must not retry every cycle.
        mark(agent, day=today, slots={today: done + ctx.get("_slots", [])}, last_code=result["code"])
        if agent == "prospector" and ctx.get("find_target"):
            from fleet import prospects
            prospects.note_sector(prospects.plan()["discovery"]["sector"])
        if agent in MARKETING and not result["limit"]:
            from fleet.marketing import jobs
            jobs.after_run(agent, ctx, not result["failed"])
        if result["failed"] and not result["limit"]:
            notify(agent, "failed", f"⚠️ {agent} run didn't finish (exit {result['code']}). "
                                    f"Transcript: data/logs/{agent}/.")
        return f"{'failed' if result['failed'] else 'done'}: {result['summary'][:300]}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("agent", nargs="?")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--force", action="store_true", help="ignore the schedule, window, budget and pause")
    ap.add_argument("--dry-run", action="store_true", help="precheck and print the prompt, no Claude")
    ap.add_argument("--precheck-only", action="store_true")
    ap.add_argument("--preview", action="store_true", help="a test cycle: nothing is posted or published")
    a = ap.parse_args(argv)
    if a.list or not a.agent:
        for name, c in (settings().get("agents") or {}).items():
            last = (state().get(name) or {}).get("last_run", "never")
            print(f"{name:16} {c.get('kind', '?'):7} {'on ' if c.get('enabled') else 'off'} last run: {last}")
        return 0
    print(cycle(a.agent, a))
    return 0


if __name__ == "__main__":
    sys.exit(main())
