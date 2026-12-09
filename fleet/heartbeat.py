"""Heartbeats: each loop of the bot says "still running" here, and the watchdog (a separate
process on its own schedule) reads them. One small JSON file, data/heartbeats.json:
{name: epoch seconds}.

Never raises: a heartbeat that can't be written must not take a loop down with it.
"""
from __future__ import annotations

import os
import threading
import time

from . import config

EVERY = 20                       # seconds: one name is written at most this often
_lock = threading.Lock()
_last: dict = {}


def beat(name: str) -> None:
    """This loop is alive now."""
    try:
        now = time.time()
        with _lock:
            if now - _last.get(name, 0) < EVERY:
                return
            _last[name] = now
            path = config.data("heartbeats.json")
            beats = config.load_json(path, {})
            beats = beats if isinstance(beats, dict) else {}
            beats.update({name: round(now, 1), "pid": os.getpid()})
            config.save_json(path, beats)
    except Exception:
        pass
