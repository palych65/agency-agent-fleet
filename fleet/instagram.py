"""Instagram direct messages through the Instagram API with Instagram Login.

Receiving: Meta calls the webhook (app.py) the moment a DM arrives. `parse()` turns the
payload into plain messages, `verify_signature()` proves the call came from Meta.

Sending: `send_text()`. Two platform rules shape it:
  - A business may message someone only within 24 hours of their last message. Outside
    that window the API refuses, and the error says so in plain words.
  - A text DM is at most 1,000 characters. A longer reply goes as several messages,
    split between paragraphs, then sentences, then words.

The API cannot start a conversation: the fleet only ever answers people who wrote first.

Echoes: Instagram also reports the business's own outgoing messages. Each message the
fleet sends is noted first, so its echo is recognised; an echo nobody noted means the
owner typed in the app, and that chat is theirs until they hand it back.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import random
import re
import time

from . import config, http, store

GRAPH = "https://graph.instagram.com"
DM_LIMIT = 1000
PART_MAX = 950
WINDOW_CLOSED = ("Outside Instagram's 24-hour window: their last message was over 24 hours ago, "
                 "so it can't go until they write again.")
EXPIRED = "The Instagram access token has expired. Generate a new one in the Meta dashboard and update IG_ACCESS_TOKEN."
_WINDOW_SUBCODES = (2534022, 2018278)


def _version() -> str:
    return config.env("GRAPH_VERSION", "v21.0")


def _token() -> str:
    return config.env("IG_ACCESS_TOKEN")


def _business_id() -> str:
    return config.env("IG_BUSINESS_ID")


def configured() -> bool:
    return bool(_token() and _business_id()) and not config.offline()


def live() -> bool:
    """Can messages be sent? (Not in a dry run.)"""
    return configured() and not config.dry_run()


# ------------------------------------------------------------------ receiving

def verify_signature(raw: bytes, header: str) -> bool:
    """X-Hub-Signature-256 is 'sha256=<hmac of the raw body with the app secret>'."""
    secret = config.env("IG_APP_SECRET")
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.split("=", 1)[1])


def parse(body: dict) -> list:
    """The messages in a webhook call:
    [{"sender_id", "recipient_id", "text", "mid", "is_echo", "attachments": [{"type", "url"}]}]"""
    out = []
    for entry in (body or {}).get("entry") or []:
        for event in entry.get("messaging") or []:
            message = event.get("message") or {}
            if not message or message.get("is_deleted"):
                continue
            attachments = [{"type": a.get("type", ""), "url": (a.get("payload") or {}).get("url", "")}
                           for a in message.get("attachments") or []]
            out.append({"sender_id": str((event.get("sender") or {}).get("id") or ""),
                        "recipient_id": str((event.get("recipient") or {}).get("id") or ""),
                        "text": message.get("text") or "", "mid": message.get("mid") or "",
                        "is_echo": bool(message.get("is_echo")), "attachments": attachments})
    return out


def username(igsid: str) -> str:
    """The @handle of someone who wrote in ('' if Instagram won't say)."""
    if not configured():
        return ""
    status, body = http.get_json(f"{GRAPH}/{_version()}/{igsid}",
                                 {"fields": "username,name", "access_token": _token()})
    return (body.get("username") or "") if status == 200 and isinstance(body, dict) else ""


# ------------------------------------------------------------------ echoes

def _fingerprint(text: str) -> str:
    return hashlib.sha1(re.sub(r"\s+", " ", text or "").strip().encode()).hexdigest()[:16]


def expect_echo(recipient_id: str, text: str) -> None:
    pending = [e for e in store.kv_get("ig_echoes", []) if time.time() - e[2] < 600]
    pending.append([recipient_id, _fingerprint(text), time.time()])
    store.kv_set("ig_echoes", pending[-200:])


def is_own_echo(recipient_id: str, text: str) -> bool:
    """Was this echo one of the fleet's own messages? (Each note is used once.)"""
    pending = store.kv_get("ig_echoes", [])
    mark = _fingerprint(text)
    for i, (who, fp, _) in enumerate(pending):
        if who == recipient_id and fp == mark:
            store.kv_set("ig_echoes", pending[:i] + pending[i + 1:])
            return True
    return False


# ------------------------------------------------------------------ sending

def dm_length(text: str) -> int:
    """Length as Instagram counts it: an emoji is 2 (UTF-16 code units)."""
    return len((text or "").encode("utf-16-le")) // 2


def _pieces(text: str, limit: int) -> list:
    """Units no longer than limit: paragraphs, else sentences, else words, else hard cuts."""
    units = []
    for para in [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]:
        if dm_length(para) <= limit:
            units.append((para, "\n\n"))
            continue
        first = True
        for sentence in re.split(r"(?<=[.!?])\s+", para):
            words = [sentence] if dm_length(sentence) <= limit else sentence.split(" ")
            for word in words:
                while dm_length(word) > limit:           # one "word" longer than a DM (a long link)
                    units.append((word[:limit // 2], "\n\n" if first else " "))
                    word, first = word[limit // 2:], False
                units.append((word, "\n\n" if first else " "))
                first = False
    return units


def split_dm(text: str, limit: int = PART_MAX) -> list:
    """The DMs a text goes as: itself when Instagram takes it, else parts of at most `limit`."""
    text = (text or "").strip()
    if dm_length(text) <= DM_LIMIT:
        return [text] if text else []
    parts, current = [], ""
    for piece, joiner in _pieces(text, limit):
        candidate = f"{current}{joiner}{piece}" if current else piece
        if current and dm_length(candidate) > limit:
            parts.append(current)
            current = piece
        else:
            current = candidate
    return [p.strip() for p in parts + [current] if p.strip()]


def _redact(text: str) -> str:
    token = _token()
    text = re.sub(r"access_token=[^&\s)'\"]+", "access_token=***", str(text or ""))
    return text.replace(token, "***") if len(token) >= 8 else text


def _post(recipient_id: str, message: dict) -> tuple:
    status, body = http.post_json(f"{GRAPH}/{_version()}/{_business_id()}/messages",
                                  {"recipient": {"id": recipient_id}, "message": message},
                                  params={"access_token": _token()})
    if status == 200:
        return True, ""
    if status == 0:
        return False, f"network error: {_redact(body)[:160]}"
    error = body.get("error", {}) if isinstance(body, dict) else {}
    detail = str(error.get("message") or body)
    logging.error("instagram send failed %s: %s", status, _redact(detail)[:300])
    if error.get("code") == 190 or "Session has expired" in detail or "access token" in detail.lower():
        return False, EXPIRED
    if error.get("error_subcode") in _WINDOW_SUBCODES or "allowed window" in detail.lower():
        return False, WINDOW_CLOSED
    return False, f"Instagram API {status}: {_redact(detail)[:160]}"


def send_text(recipient_id: str, text: str) -> tuple:
    """Send a text DM, split if it is long. Returns (ok, error). ok only if every part went."""
    parts = split_dm(text)
    if not parts:
        return False, "nothing to send"
    if not live():
        for part in parts:
            config.record("instagram", {"to": recipient_id, "text": part})
        return True, ""
    for i, part in enumerate(parts):
        if i:
            time.sleep(random.uniform(1.5, 3.0))
        expect_echo(recipient_id, part)
        ok, error = _post(recipient_id, {"text": part})
        if not ok:
            if i:
                error = f"only {i} of {len(parts)} parts went ({error})"
            return False, error
    return True, ""


def token_status() -> tuple:
    """(ok, message): a quick health check of the access token."""
    if not _token():
        return False, "IG_ACCESS_TOKEN is not set"
    status, body = http.get_json(f"{GRAPH}/{_version()}/me", {"fields": "username", "access_token": _token()})
    if status == 200 and isinstance(body, dict):
        return True, "@" + body.get("username", "?")
    return False, f"HTTP {status}: {_redact(body)[:140]}"
