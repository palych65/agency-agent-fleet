"""Settings, paths and the dry-run switch. Standard library only.

Everything the fleet learns or produces at run time lives under one folder, `data/`
(FLEET_DATA), which is git-ignored: the client database, invoices, briefs, drafts, logs.

Two switches:
  FLEET_DRY_RUN=1  nothing reaches a client or your website. Telegram still works, and
                   real Instagram messages and emails are still read, so you can watch
                   the fleet work and tap Send; what it would have sent to a client or
                   published is written to `data/outbox/<channel>.jsonl` instead.
  FLEET_OFFLINE=1  no network at all, Telegram included. The demo and the tests run
                   this way.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_LOCK = threading.Lock()


def _load_env(path: Path) -> None:
    """KEY=VALUE lines from .env into the environment, without overriding what is set."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


_load_env(ROOT / ".env")


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def flag(name: str, default: bool = False) -> bool:
    value = env(name)
    if not value:
        return default
    return value.lower() not in ("0", "false", "no", "off")


def number(name: str, default: float) -> float:
    try:
        return float(env(name) or default)
    except ValueError:
        return default


def offline() -> bool:
    return flag("FLEET_OFFLINE")


def dry_run() -> bool:
    return flag("FLEET_DRY_RUN") or offline()


def data_dir() -> Path:
    path = Path(env("FLEET_DATA") or ROOT / "data").expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path


def data(*parts: str) -> Path:
    """A path under the data folder; its parent folders are created."""
    path = data_dir().joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def load_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path: Path, value) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def record(channel: str, payload: dict) -> dict:
    """Write what would have been sent to data/outbox/<channel>.jsonl (dry run, demo, tests)."""
    entry = dict(payload, at=round(time.time(), 2))
    with _LOCK:
        with open(data("outbox", f"{channel}.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def outbox(channel: str) -> list:
    """Everything recorded for a channel, oldest first."""
    try:
        lines = data("outbox", f"{channel}.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [json.loads(line) for line in lines if line.strip()]


def log(name: str, entry: dict, folder: str = "logs") -> None:
    """One JSON line in data/<folder>/<name>.jsonl."""
    entry = dict(entry, at=time.strftime("%Y-%m-%d %H:%M:%S"))
    with _LOCK:
        with open(data(folder, f"{name}.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def agency() -> dict:
    """Who the fleet works for: the preset's defaults with `agency.json` on top.

    Copy agency.example.json to agency.json (git-ignored) and fill it in. Until then the
    preset's placeholder studio is used, which is fine for the demo.
    """
    from . import preset
    merged = dict(preset.load().data.get("agency") or {})
    for path in (ROOT / "agency.json", data_dir() / "agency.json"):
        own = load_json(path, None)
        if isinstance(own, dict):
            merged.update({k: v for k, v in own.items() if v not in ("", None, [])})
    return merged
