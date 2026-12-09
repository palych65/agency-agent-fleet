"""Schedules for the bot, the watchdog and the agents. This script only writes files and
prints commands; it never loads anything into your system by itself.

  python agents/schedule.py cron              crontab lines (Linux, or macOS if you prefer cron)
  python agents/schedule.py launchd           write launchd plists to data/launchd/ (macOS) and
                                              print the commands that load them

Only agents with "enabled": true in agents/config.json are included, plus three fixed
entries: the bot itself (kept running), the watchdog check every 10 minutes, and the
morning check at 08:15 that always arrives.
"""
from __future__ import annotations

import sys
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from fleet import config  # noqa: E402

LABEL = "com.agencyfleet"


def python() -> str:
    venv = ROOT / ".venv" / "bin" / "python"
    return str(venv) if venv.exists() else sys.executable


def entries() -> list:
    """(name, argv, schedule) where schedule is ("keepalive",), ("every", seconds) or ("at", hour, minute)."""
    py = python()
    out = [("bot", [py, str(ROOT / "fleet.py"), "run"], ("keepalive",)),
           ("watchdog", [py, str(ROOT / "oversight" / "watchdog.py"), "check"], ("every", 600)),
           ("morning", [py, str(ROOT / "oversight" / "watchdog.py"), "morning"], ("at", 8, 15))]
    agents = config.load_json(HERE / "config.json", {}).get("agents") or {}
    for name, c in agents.items():
        if c.get("enabled"):
            out.append((name, [str(HERE / "run_job.sh"), name], ("every", int(c.get("interval_seconds", 3600)))))
    return out


def cron() -> str:
    lines = [f"# agency-agent-fleet ({ROOT})"]
    for name, argv, schedule in entries():
        command = " ".join(argv) + f" >> {ROOT}/data/logs/cron-{name}.log 2>&1"
        if schedule[0] == "keepalive":
            lines.append(f"@reboot cd {ROOT} && {command}")
        elif schedule[0] == "at":
            lines.append(f"{schedule[2]} {schedule[1]} * * * cd {ROOT} && {command}")
        else:
            minutes = max(schedule[1] // 60, 1)
            when = f"*/{minutes} * * * *" if minutes < 60 else f"0 */{max(minutes // 60, 1)} * * *"
            lines.append(f"{when} cd {ROOT} && {command}")
    return "\n".join(lines)


def plist(name: str, argv: list, schedule: tuple) -> str:
    args = "\n".join(f"    <string>{escape(a)}</string>" for a in argv)
    if schedule[0] == "keepalive":
        timing = "  <key>KeepAlive</key><true/>\n  <key>RunAtLoad</key><true/>"
    elif schedule[0] == "at":
        timing = (f"  <key>StartCalendarInterval</key>\n  <dict><key>Hour</key><integer>{schedule[1]}</integer>"
                  f"<key>Minute</key><integer>{schedule[2]}</integer></dict>")
    else:
        timing = f"  <key>StartInterval</key><integer>{schedule[1]}</integer>"
    log = escape(str(ROOT / "data" / "logs" / f"launchd-{name}.log"))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}.{name}</string>
  <key>ProgramArguments</key>
  <array>
{args}
  </array>
  <key>WorkingDirectory</key><string>{escape(str(ROOT))}</string>
{timing}
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict>
</plist>
"""


def launchd() -> str:
    folder = config.data("launchd", "x").parent
    folder.mkdir(parents=True, exist_ok=True)
    lines = [f"Wrote {len(entries())} plist(s) to {folder}. To load them:", ""]
    for name, argv, schedule in entries():
        path = folder / f"{LABEL}.{name}.plist"
        path.write_text(plist(name, argv, schedule), encoding="utf-8")
        lines.append(f"cp {path} ~/Library/LaunchAgents/ && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/{path.name}")
    lines += ["", f"To stop one: launchctl bootout gui/$(id -u)/{LABEL}.<name>",
              f"To restart the bot: launchctl kickstart -k gui/$(id -u)/{LABEL}.bot"]
    return "\n".join(lines)


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else ""
    if what == "cron":
        print(cron())
    elif what == "launchd":
        print(launchd())
    else:
        print(__doc__)
