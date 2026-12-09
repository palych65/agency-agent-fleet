"""Every Claude call in the fleet goes through `complete()`.

Two tiers:
  smart - Claude Opus 5.5 (SMART_MODEL). Anything that reasons about a client or writes
          something a client will read.
  fast  - Claude Haiku 5.5 (FAST_MODEL). High-volume sorting only: is this email an
          enquiry or a newsletter, is this DM worth answering.

Three backends, picked by FLEET_LLM or automatically:
  api  - the Anthropic SDK (ANTHROPIC_API_KEY, or an `ant auth login` profile).
  cli  - a headless `claude -p` run of the Claude Code CLI on its own login, kept in
         its own folder (FLEET_AGENT_HOME, default ~/.agency-fleet). No tools, no hooks,
         no MCP, sessions not saved: text in, text out.
  fake - a function you register with use_fake(); the demo and the tests use it, so
         they need no key and cost nothing.

A usage limit or a broken login raises ModelUnavailable instead of a plain error. Callers
that would otherwise lose work (an unanswered DM, an unread enquiry) keep the work and
retry after `until`; Telegram hears about the pause once.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import config

SMART_MODEL = config.env("SMART_MODEL", "claude-opus-5-5")
FAST_MODEL = config.env("FAST_MODEL", "claude-haiku-5-5")
SMART_EFFORT = config.env("SMART_EFFORT", "high")        # low | medium | high | xhigh | max
FAST_EFFORT = config.env("FAST_EFFORT", "low")
MAX_TOKENS = {True: 16000, False: 2000}                   # smart / fast
CLI_TIMEOUT = {True: 300, False: 120}                     # seconds, smart / fast
CLI_PARALLEL = threading.BoundedSemaphore(2)              # Claude runs at once from the bot

# Models that take the server-side refusal fallback (the API re-runs a declined request
# on a fallback model inside the same call). Set FLEET_FALLBACKS=0 to turn it off.
FALLBACK_MODELS = ("claude-opus-5", "claude-sonnet-5-5", "claude-fable-5", "claude-mythos-5")
FALLBACK_BETA = "server-side-fallback-2026-07-01"

LIMIT_RE = re.compile(r"(hit your (session|weekly|opus|sonnet)? ?limit|usage limit|"
                      r"rate limit reached|limit reached)", re.I)
AUTH_RE = re.compile(r"(invalid api key|oauth token|authenticat|unauthori[sz]ed|\b401\b|"
                     r"please run /login|not logged in|token (has )?expired)", re.I)

_api_client = None
_fake = None
_state_lock = threading.Lock()


class ModelUnavailable(RuntimeError):
    """Claude can't be used until `until` (usage limit, or the login needs fixing)."""

    def __init__(self, until: dt.datetime, why: str):
        super().__init__(f"Claude unavailable until {until:%a %H:%M}: {why}")
        self.until = until
        self.why = why


class Refused(RuntimeError):
    """Claude declined the request (stop_reason "refusal"), fallback included."""


def use_fake(fn) -> None:
    """Answer every call with fn(task, system, messages, as_json) instead of Claude.
    Pass None to go back to the real backends."""
    global _fake
    _fake = fn


def backend() -> str:
    chosen = config.env("FLEET_LLM").lower()
    if _fake is not None or chosen == "fake":
        return "fake"
    if chosen in ("api", "cli"):
        return chosen
    return "cli" if _token() and _claude_bin() else "api"


def complete(system: str, messages, *, task: str = "", smart: bool = True, as_json: bool = False,
             max_tokens: int = 0, effort: str = "", model: str = "", timeout: int = 0):
    """One Claude call. Returns the text, or a dict when as_json.

    `messages` is a string (one user turn) or a list of {"role", "content"} turns.
    `task` names the call ("triage.email", "reply.instagram"...): it is logged, and a
    fake backend uses it to know what shape of answer is wanted.
    Parsing problems never raise (as_json gives {} when no JSON object can be read).
    """
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    model = model or (SMART_MODEL if smart else FAST_MODEL)
    which = backend()
    started = time.time()
    try:
        if which == "fake":
            if _fake is None:
                raise RuntimeError("FLEET_LLM=fake but no fake is registered (llm.use_fake)")
            out = _fake(task, system, messages, as_json)
            if as_json:
                return out if isinstance(out, dict) else parse_json_loose(str(out))
            return out if isinstance(out, str) else json.dumps(out)
        if config.offline():
            raise RuntimeError("FLEET_OFFLINE is set: no Claude call is made (register a stand-in with llm.use_fake)")
        until = _cooldown_until()
        if until:                                   # paused: fail fast, the caller keeps the work
            raise ModelUnavailable(until, _load_state().get("cooldown_reason", "paused"))
        if which == "cli":
            text = _complete_cli(system, messages, smart=smart, model=model,
                                 timeout=timeout, effort=effort)
        else:
            text = _complete_api(system, messages, smart=smart, model=model, effort=effort,
                                 max_tokens=max_tokens or MAX_TOKENS[smart], timeout=timeout)
    except Exception as e:
        _log_call(task, model, which, started, f"{type(e).__name__}: {str(e)[:160]}")
        raise
    _log_call(task, model, which, started, "ok")
    return parse_json_loose(text) if as_json else text


def parse_json_loose(raw: str) -> dict:
    """A JSON object out of model output that may be fenced or have prose around it."""
    cleaned = (raw or "").strip()
    fenced = cleaned.split("```")[1::2] if "```" in cleaned else []
    # Fenced blocks first, longest first, then the whole text.
    for chunk in sorted(fenced, key=len, reverse=True) + [cleaned]:
        chunk = chunk.lstrip()
        if chunk.lower().startswith("json"):
            chunk = chunk[4:]
        start, end = chunk.find("{"), chunk.rfind("}")
        if start == -1 or end <= start:
            continue
        try:
            out = json.loads(chunk[start:end + 1])
        except (ValueError, TypeError):
            continue
        if isinstance(out, dict):
            return out
    if cleaned:
        logging.warning("could not read a JSON object from the model's answer")
    return {}


def _log_call(task, model, which, started, outcome) -> None:
    try:
        with open(config.data("logs", f"claude-{dt.date.today()}.log"), "a", encoding="utf-8") as f:
            f.write(f"{dt.datetime.now():%H:%M:%S} {task or '-'} {which} {model} "
                    f"{time.time() - started:.0f}s {outcome}\n")
    except OSError:
        pass


# ---------------------------------------------------------------- api backend

def _complete_api(system, messages, *, smart, model, effort, max_tokens, timeout) -> str:
    global _api_client
    import anthropic
    if _api_client is None:
        _api_client = anthropic.Anthropic()
    client = _api_client.with_options(timeout=float(timeout)) if timeout else _api_client
    kwargs = {"model": model, "max_tokens": max_tokens, "messages": messages,
              # Thinking is adaptive by default on the current models; effort is the control.
              "output_config": {"effort": effort or (SMART_EFFORT if smart else FAST_EFFORT)}}
    if system:
        kwargs["system"] = system
    try:
        if config.flag("FLEET_FALLBACKS", True) and model.startswith(FALLBACK_MODELS):
            resp = client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
        else:
            resp = client.messages.create(**kwargs)
    except anthropic.RateLimitError as e:
        try:
            wait = int(e.response.headers.get("retry-after", "60"))
        except (TypeError, ValueError):
            wait = 60
        raise _pause(dt.datetime.now() + dt.timedelta(seconds=max(wait, 60)), str(e), "rate limit")
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
        raise _pause(dt.datetime.now() + dt.timedelta(minutes=30), str(e), "login problem")
    if resp.stop_reason == "refusal":
        details = getattr(resp, "stop_details", None)
        raise Refused(f"Claude declined this request ({getattr(details, 'category', None) or 'no category'})")
    if resp.stop_reason == "max_tokens":
        logging.warning("Claude's answer was cut off at max_tokens=%s", max_tokens)
    # Thinking blocks can come before the text, so never read content[0].
    return "".join(b.text for b in resp.content if b.type == "text").strip()


# ---------------------------------------------------------------- cli backend

def agent_home() -> Path:
    return Path(config.env("FLEET_AGENT_HOME", "~/.agency-fleet")).expanduser()


def _claude_bin() -> str:
    pinned = agent_home() / "bin" / "claude"       # a pinned copy that never updates itself
    if pinned.exists():
        return str(pinned)
    return config.env("CLAUDE_BIN") or shutil.which("claude") or ""


def _token() -> str:
    """The login from secrets/claude.env, read on every call so a new one needs no restart."""
    try:
        for line in (agent_home() / "secrets" / "claude.env").read_text().splitlines():
            if line.strip().startswith("CLAUDE_CODE_OAUTH_TOKEN="):
                return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


def _render(messages: list) -> str:
    """claude -p takes one prompt, so a multi-turn history becomes a transcript."""
    def text(content) -> str:
        if isinstance(content, str):
            return content
        return "\n".join(b.get("text", "") for b in content or []
                         if isinstance(b, dict) and b.get("type") == "text")

    if len(messages) == 1 and messages[0].get("role") == "user":
        return text(messages[0]["content"])
    turns = "\n\n".join(f"<{m['role']}>\n{text(m['content'])}\n</{m['role']}>" for m in messages)
    return ("The conversation so far, oldest first. <user> turns are from the other "
            "person, <assistant> turns are yours.\n\n" + turns +
            "\n\nWrite your next assistant turn now, exactly as your instructions ask.")


def no_tools_settings() -> Path:
    """Settings for the bot's own calls: every tool denied, no hooks."""
    path = agent_home() / "claude-settings.json"
    if not path.exists():
        config.save_json(path, {"permissions": {"defaultMode": "dontAsk", "allow": [], "deny": [
            "Bash", "Read", "Write", "Edit", "Glob", "Grep", "WebSearch", "WebFetch",
            "Agent", "Task", "Skill", "NotebookEdit"]}, "disableAllHooks": True})
    return path


def _complete_cli(system, messages, *, smart, model, timeout=0, effort="") -> str:
    home = agent_home()
    (home / "run").mkdir(parents=True, exist_ok=True)
    cmd = [_claude_bin(), "-p",
           "--system-prompt", system or "You are a helpful assistant.",
           "--model", model, "--tools", "",
           "--permission-mode", "dontAsk",
           "--settings", str(no_tools_settings()),
           "--strict-mcp-config", "--disable-slash-commands",
           "--no-session-persistence", "--output-format", "json",
           "--effort", effort or (SMART_EFFORT if smart else FAST_EFFORT)]
    # The stored login must be the credential in charge: an API key in the environment
    # would outrank it, so none reaches the CLI.
    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")}
    env.update(CLAUDE_CODE_OAUTH_TOKEN=_token(), CLAUDE_CONFIG_DIR=str(home / "claude-config"),
               DISABLE_AUTOUPDATER="1")
    limit = timeout or CLI_TIMEOUT[smart]
    with CLI_PARALLEL:
        proc = subprocess.Popen(cmd, cwd=str(home / "run"), env=env, text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
        try:
            out, err = proc.communicate(_render(messages), timeout=limit)
        except subprocess.TimeoutExpired:
            # SIGINT ends the turn cleanly, then SIGTERM, then SIGKILL.
            for sig, wait in ((signal.SIGINT, 10), (signal.SIGTERM, 5), (signal.SIGKILL, 2)):
                if proc.poll() is not None:
                    break
                try:
                    os.killpg(proc.pid, sig)
                    proc.wait(timeout=wait)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    pass
            raise TimeoutError(f"claude -p timed out after {limit}s")
    try:
        res = json.loads(out or "{}")
    except ValueError:
        res = {"is_error": True, "result": (out or "").strip()[-400:]}
    result = (res.get("result") or "").strip()
    if proc.returncode != 0 or res.get("is_error") or not result:
        why = result or (err or "").strip()[-400:] or f"exit {proc.returncode}"
        if LIMIT_RE.search(why):
            raise _pause(limit_reset(why), why, "usage limit")
        if AUTH_RE.search(why):
            raise _pause(dt.datetime.now() + dt.timedelta(minutes=30), why, "login problem")
        raise RuntimeError(f"claude -p failed: {why[:300]}")
    return result


# ---------------------------------------------------------------- pauses

def _state_file() -> Path:
    return config.data("llm-state.json")


def _load_state() -> dict:
    return config.load_json(_state_file(), {})


def _cooldown_until():
    try:
        until = dt.datetime.fromisoformat(_load_state().get("cooldown_until") or "")
    except ValueError:
        return None
    return until if until > dt.datetime.now() else None


def paused() -> tuple:
    """(until, reason) while Claude is paused, else (None, "")."""
    until = _cooldown_until()
    return (until, _load_state().get("cooldown_reason", "")) if until else (None, "")


def limit_reset(text: str) -> dt.datetime:
    """'resets 3:45pm' -> that time (tomorrow if already past); '|1729...' epoch;
    otherwise an hour from now. Plus five minutes' slack."""
    now = dt.datetime.now()
    until = now + dt.timedelta(hours=1)
    m = re.search(r"resets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", text, re.I)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        if m.group(3):
            hour = hour % 12 + (12 if m.group(3).lower() == "pm" else 0)
        if 0 <= hour < 24 and 0 <= minute < 60:
            until = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if until <= now:
                until += dt.timedelta(days=1)
    else:
        m = re.search(r"\|(\d{10})\b", text)
        if m:
            until = dt.datetime.fromtimestamp(int(m.group(1)))
    return until + dt.timedelta(minutes=5)


def pause(until: dt.datetime, why: str, kind: str = "usage limit") -> None:
    """Pause every Claude call until `until` (the agent runner calls this when a scheduled
    agent hits the plan's limit: it is the same login, so the bot should wait too)."""
    _pause(until, why, kind)


def _pause(until: dt.datetime, why: str, kind: str) -> ModelUnavailable:
    """Record the pause and tell Telegram once; every call until then fails fast."""
    stamp = until.isoformat(timespec="minutes")
    with _state_lock:
        state = _load_state()
        already = state.get("cooldown_until") == stamp
        state.update(cooldown_until=stamp, cooldown_reason=f"{kind}: {why[:200]}")
        config.save_json(_state_file(), state)
    logging.warning("Claude %s, paused until %s: %s", kind, until, why[:200])
    if not already:
        try:
            from . import telegram
            telegram.send(f"⏸ Claude {kind}: replies and drafts are on hold until "
                          f"{until:%a %H:%M}. Nothing is dropped, they go out after that.\n\n{why[:300]}",
                          topic="general")
        except Exception:
            logging.debug("pause notice failed", exc_info=True)
    return ModelUnavailable(until, why)
