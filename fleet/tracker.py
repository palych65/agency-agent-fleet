"""The client tracker: who is at which stage.

Stages come from the preset (enquiry -> quoted -> ... -> paid), so each kind of agency
sees its own pipeline. The board is plain text, readable in Telegram; `export_csv` writes
the same thing for a spreadsheet.
"""
from __future__ import annotations

import csv
import time
from pathlib import Path

from . import preset, store


def match(stage: str) -> str:
    """The preset stage a loosely typed name means ('' if none)."""
    wanted = (stage or "").strip().lower()
    stages = preset.load().stages
    for s in stages:
        if s.lower() == wanted:
            return s
    return next((s for s in stages if wanted and (wanted in s.lower() or s.lower() in wanted)), "")


def set_stage(client_id: int, stage: str) -> tuple:
    """(ok, message). The stage must be one of the preset's."""
    found = match(stage)
    if not found:
        return False, f"'{stage}' is not a stage. Stages: {', '.join(preset.load().stages)}."
    client = store.client_update(client_id, stage=found)
    return True, f"{store.client_label(client)} is now at '{found}'."


def advance(client_id: int, past: str) -> str:
    """Move a client to the stage after `past`, unless they are already beyond it."""
    stages = preset.load().stages
    client = store.client(client_id)
    if past not in stages or not client:
        return ""
    target = stages[min(stages.index(past) + 1, len(stages) - 1)]
    current = client.get("stage")
    if current in stages and stages.index(current) >= stages.index(target):
        return current
    store.client_update(client_id, stage=target)
    return target


def board() -> str:
    stages = preset.load().stages
    clients = store.clients()
    if not clients:
        return "No clients yet."
    lines = []
    for stage in stages + sorted({c["stage"] for c in clients} - set(stages)):
        here = [c for c in clients if c["stage"] == stage]
        if not here:
            continue
        lines.append(f"{stage.upper()} ({len(here)})")
        for c in here:
            days = int((time.time() - (c.get("updated") or time.time())) // 86400)
            via = "Instagram" if c.get("ig_id") else "email"
            lines.append(f"  {store.client_label(c)} · {via} · {days}d")
    return "\n".join(lines)


def export_csv(path) -> Path:
    path = Path(path)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "name", "company", "handle", "email", "stage", "notes", "updated"])
        for c in store.clients():
            writer.writerow([c["id"], c["name"], c["company"], c["handle"], c["email"], c["stage"], c["notes"],
                             time.strftime("%Y-%m-%d", time.localtime(c.get("updated") or 0))])
    return path
