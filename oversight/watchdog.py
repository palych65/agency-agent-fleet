#!/usr/bin/env python3
"""The watchdog: a plain script, no AI, that checks the bot is alive.

  python oversight/watchdog.py check     every 10 minutes: one alarm per problem, a repeat
                                         every 3 hours, a line when it clears
  python oversight/watchdog.py morning   once a day: one message that always arrives.
                                         If it ever fails to arrive, the watchdog is down
  python oversight/watchdog.py status    print what it sees, post nothing

It imports nothing from the fleet, so it still works when the bot's code is broken. It
reads the same .env for the Telegram token and looks at files only:
data/heartbeats.json (written by the bot's loops), data/logs/app.log, data/llm-state.json
and the cards waiting in data/fleet.db.

A core loop stalled for 15 minutes gets the bot restarted, at most once an hour, if
WATCHDOG_RESTART_CMD is set (for example: launchctl kickstart -k gui/501/com.agencyfleet.bot).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIMITS = {"replies": 20 * 60,       # a reply being written can hold a tick for minutes
          "telegram": 10 * 60, "gmail": 20 * 60}
RESTART_AFTER = 15 * 60
RESTART_EVERY = 60 * 60
REPEAT = 3 * 3600                   # an alarm still unresolved is said again
PAUSED_ALARM = 3 * 3600             # Claude paused this long is worth an alarm
CARD_STALE_DAYS = 3


def load_env() -> dict:
    env = dict(os.environ)
    try:
        for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                env.setdefault(key.strip(), value.strip().strip("'\""))
    except OSError:
        pass
    return env


ENV = load_env()
DATA = Path(ENV.get("FLEET_DATA") or ROOT / "data").expanduser()
STATE = DATA / "oversight" / "watchdog.json"


def load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE)


def say(text: str) -> bool:
    """Post to the group's main chat. Prints instead when Telegram is not configured."""
    token, chat = ENV.get("TELEGRAM_BOT_TOKEN", ""), ENV.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat or ENV.get("FLEET_OFFLINE", "") not in ("", "0", "false"):
        print(text)
        return False
    fields = {"chat_id": chat, "text": text[:4000]}
    if ENV.get("TG_TOPIC_GENERAL", "").isdigit():
        fields["message_thread_id"] = ENV["TG_TOPIC_GENERAL"]
    try:
        request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                         data=urllib.parse.urlencode(fields).encode())
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status == 200
    except Exception as e:
        print(f"telegram failed: {str(e).replace(token, '***')}")
        return False


def ago(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h"


# ------------------------------------------------------------------ what it looks at

def port_open() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(ENV.get("PORT") or 8787)), timeout=3):
            return True
    except OSError:
        return False


def stale_loops() -> dict:
    """{loop: seconds since its last heartbeat} for loops past their limit."""
    beats = load(DATA / "heartbeats.json", {})
    now, out = time.time(), {}
    for name, limit in LIMITS.items():
        if name == "gmail" and not ENV.get("GMAIL_ADDRESS"):
            continue
        last = beats.get(name)
        if last is None or now - float(last) > limit:
            out[name] = now - float(last) if last else float("inf")
    return out


def claude_paused() -> tuple:
    state = load(DATA / "llm-state.json", {})
    try:
        until = dt.datetime.fromisoformat(state.get("cooldown_until") or "")
    except ValueError:
        return None, ""
    return (until, state.get("cooldown_reason", "")) if until > dt.datetime.now() else (None, "")


def new_errors(state: dict) -> list:
    """ERROR lines added to app.log since the last check."""
    log = DATA / "logs" / "app.log"
    try:
        size = log.stat().st_size
    except OSError:
        return []
    start = state.get("log_offset", 0)
    if start > size:                        # the log was rotated
        start = 0
    with open(log, "rb") as f:
        f.seek(start)
        chunk = f.read(200_000).decode("utf-8", "replace")
    state["log_offset"] = size
    return [line[:300] for line in chunk.splitlines() if " ERROR " in line][-5:]


def waiting_cards() -> list:
    """(id, kind, title, days) of cards open longer than CARD_STALE_DAYS."""
    path = DATA / "fleet.db"
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        rows = conn.execute("SELECT id, kind, title, created FROM cards WHERE status = 'open'").fetchall()
        conn.close()
    except sqlite3.Error:
        return []
    now = time.time()
    return [(r[0], r[1], r[2], int((now - (r[3] or now)) // 86400)) for r in rows]


def counts() -> dict:
    path = DATA / "fleet.db"
    out = {"open_cards": 0, "clients": 0, "messages_today": 0}
    if not path.exists():
        return out
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        start = dt.datetime.combine(dt.date.today(), dt.time.min).timestamp() - 86400
        out["open_cards"] = conn.execute("SELECT COUNT(*) FROM cards WHERE status = 'open'").fetchone()[0]
        out["clients"] = conn.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
        out["messages_today"] = conn.execute("SELECT COUNT(*) FROM messages WHERE ts >= ?", (start,)).fetchone()[0]
        conn.close()
    except sqlite3.Error:
        pass
    return out


def problems(state: dict) -> dict:
    """{key: sentence} for everything wrong right now."""
    found = {}
    webhook = bool(ENV.get("IG_ACCESS_TOKEN"))
    if webhook and not port_open():
        found["port"] = f"the bot is not answering on port {ENV.get('PORT') or 8787} (Instagram messages are not arriving)"
    for name, seconds in stale_loops().items():
        found[f"loop:{name}"] = (f"the {name} loop has never reported" if seconds == float("inf")
                                 else f"the {name} loop has been silent for {ago(seconds)}")
    until, why = claude_paused()
    if until and (until - dt.datetime.now()).total_seconds() > PAUSED_ALARM:
        found["paused"] = f"Claude is paused until {until:%a %H:%M} ({why[:120]})"
    errors = new_errors(state)
    if errors:
        found["errors"] = f"{len(errors)} new error(s) in the log, the latest: {errors[-1]}"
    stale = [c for c in waiting_cards() if c[3] >= CARD_STALE_DAYS]
    if stale:
        found["cards"] = f"{len(stale)} card(s) have waited over {CARD_STALE_DAYS} days, the oldest: #{stale[0][0]} {stale[0][2]}"
    return found


def restart(state: dict, why: str) -> bool:
    command = ENV.get("WATCHDOG_RESTART_CMD", "")
    if not command or time.time() - state.get("restarted", 0) < RESTART_EVERY:
        return False
    state["restarted"] = time.time()
    done = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=60)
    say(f"🔁 Watchdog restarted the bot ({why}). Exit code {done.returncode}.")
    return done.returncode == 0


# ------------------------------------------------------------------ commands

def check() -> int:
    state = load(STATE, {})
    alarms = state.setdefault("alarms", {})
    found, now = problems(state), time.time()
    for key, sentence in found.items():
        if key == "errors" or now - alarms.get(key, 0) >= REPEAT:   # new errors are always news
            say(f"🚨 Watchdog: {sentence}.")
            alarms[key] = now
    for key in [k for k in alarms if k not in found and k != "errors"]:
        say(f"✅ Watchdog: cleared ({key.replace('loop:', 'loop ')}).")
        alarms.pop(key)
    core = [seconds for name, seconds in stale_loops().items() if name in ("replies", "telegram")]
    if core and min(core) > RESTART_AFTER:
        restart(state, "a core loop is stuck")
    save_state(state)
    return 1 if found else 0


def morning() -> int:
    state = load(STATE, {})
    found = problems(state)
    c = counts()
    lines = [f"☀️ Morning check, {dt.date.today():%a %d %b}",
             "Everything is running." if not found else "Needs attention:"]
    lines += [f"  - {sentence}" for sentence in found.values()]
    lines.append(f"{c['open_cards']} card(s) waiting for Send · {c['clients']} client(s) · "
                 f"{c['messages_today']} message(s) since yesterday")
    daily = load(DATA / "oversight" / "daily.json", {})
    if daily.get("summary"):
        lines.append(f"Director ({daily.get('date')}): {daily['summary']}")
    say("\n".join(lines))
    save_state(state)
    return 0


def status() -> int:
    found = problems({})
    print(f"data: {DATA}")
    print(f"port {ENV.get('PORT') or 8787}: {'open' if port_open() else 'closed'}")
    for name, value in load(DATA / "heartbeats.json", {}).items():
        if name != "pid":
            print(f"loop {name}: {ago(time.time() - float(value))} ago")
    print(json.dumps(counts()))
    print("problems:", json.dumps(found, indent=2) if found else "none")
    return 0


if __name__ == "__main__":
    commands = {"check": check, "morning": morning, "status": status}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        print(__doc__)
        sys.exit(2)
    sys.exit(commands[sys.argv[1]]())
