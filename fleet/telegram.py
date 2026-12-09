"""Telegram: where the fleet talks to its owners.

One group (TELEGRAM_CHAT_ID), ideally a forum with topics, so each kind of thing has its
own place: emails, instagram, clients, prospects, news, oversight. A topic without an id
(TG_TOPIC_<NAME>) falls back to the group's main chat.

Clients never hear from this module. It carries cards for the owners to approve, the
owners' own requests to the assistant, and alerts.
"""
from __future__ import annotations

import logging
from pathlib import Path

from . import config, http, store

TOPICS = ("general", "emails", "instagram", "clients", "prospects", "news", "oversight")
MAX_TEXT = 4000                      # Telegram's limit is 4096 characters


def _token() -> str:
    return config.env("TELEGRAM_BOT_TOKEN")


def _chat() -> str:
    return config.env("TELEGRAM_CHAT_ID")


def live() -> bool:
    """Telegram is the owners' side, so it works in a dry run; only FLEET_OFFLINE stops it."""
    return bool(_token() and _chat()) and not config.offline()


def topic_id(name: str):
    """The forum topic's message_thread_id, or None for the group's main chat."""
    value = config.env(f"TG_TOPIC_{(name or 'general').upper()}")
    return int(value) if value.lstrip("-").isdigit() else None


def allowed(user_id, chat_id=None) -> bool:
    """Only the owners may command the fleet: TELEGRAM_ALLOWED_USERS (comma-separated ids),
    or, when that is empty, anyone writing in the configured group."""
    allow = [x.strip() for x in config.env("TELEGRAM_ALLOWED_USERS").split(",") if x.strip()]
    if allow:
        return str(user_id) in allow
    return chat_id is not None and str(chat_id) == _chat()


def _fake_id() -> int:
    n = int(store.kv_get("tg_fake_id", 1000)) + 1
    store.kv_set("tg_fake_id", n)
    return n


def call(method: str, payload: dict, timeout: float = 20):
    """One Bot API call. Returns its "result", or None when Telegram refused it."""
    status, body = http.post_json(f"https://api.telegram.org/bot{_token()}/{method}", payload, timeout=timeout)
    if status == 200 and isinstance(body, dict) and body.get("ok"):
        return body.get("result")
    detail = body.get("description") if isinstance(body, dict) else str(body)
    logging.error("telegram %s failed (%s): %s", method, status, str(detail).replace(_token(), "***")[:300])
    return None


def _keyboard(buttons) -> dict:
    """buttons: rows of (label, callback_data)."""
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row]
                                for row in buttons or []]}


def _split(text: str) -> list:
    parts, rest = [], text or ""
    while len(rest) > MAX_TEXT:
        cut = rest.rfind("\n", 0, MAX_TEXT)
        cut = cut if cut > MAX_TEXT // 2 else MAX_TEXT
        parts.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    return parts + [rest]


def send(text: str, *, topic: str = "general", buttons=None, reply_to=None, thread=None):
    """Post to the group. Returns the message id (of the last part when the text was split).
    `thread` is a topic's message_thread_id, for answering in the topic a message came from."""
    if not live():
        entry = config.record("telegram", {"method": "sendMessage", "topic": topic, "text": text,
                                           "buttons": [label for row in buttons or [] for label, _ in row],
                                           "message_id": _fake_id()})
        return entry["message_id"]
    message_id, parts = None, _split(text)
    for i, part in enumerate(parts):
        payload = {"chat_id": _chat(), "text": part, "disable_web_page_preview": True}
        thread_id = thread or topic_id(topic)
        if thread_id:
            payload["message_thread_id"] = thread_id
        if reply_to:
            payload.update(reply_to_message_id=reply_to, allow_sending_without_reply=True)
        if buttons and i == len(parts) - 1:
            payload["reply_markup"] = _keyboard(buttons)
        result = call("sendMessage", payload)
        message_id = (result or {}).get("message_id", message_id)
    return message_id


def edit(message_id, text: str, buttons=None) -> bool:
    """Rewrite a message in place (a card after an edit, or after Send)."""
    if not live():
        config.record("telegram", {"method": "editMessageText", "message_id": message_id, "text": text,
                                   "buttons": [label for row in buttons or [] for label, _ in row]})
        return True
    payload = {"chat_id": _chat(), "message_id": message_id, "text": text[:MAX_TEXT],
               "disable_web_page_preview": True, "reply_markup": _keyboard(buttons)}
    return call("editMessageText", payload) is not None


def send_document(path, caption: str = "", *, topic: str = "general", reply_to=None):
    path = Path(path)
    if not live():
        entry = config.record("telegram", {"method": "sendDocument", "topic": topic, "file": path.name,
                                           "caption": caption, "message_id": _fake_id()})
        return entry["message_id"]
    fields = {"chat_id": _chat(), "caption": caption[:1000]}
    thread = topic_id(topic)
    if thread:
        fields["message_thread_id"] = thread
    if reply_to:
        fields["reply_to_message_id"] = reply_to
    status, body = http.post_multipart(f"https://api.telegram.org/bot{_token()}/sendDocument",
                                       fields, {"document": (path.name, path.read_bytes())})
    if status == 200 and isinstance(body, dict) and body.get("ok"):
        return body["result"].get("message_id")
    logging.error("telegram sendDocument failed (%s)", status)
    return None


def answer_callback(callback_id: str, text: str = "") -> None:
    """Stop the button's spinner, with a short toast."""
    if live() and callback_id:
        call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:190]})


def get_updates(offset, timeout: int = 25) -> list:
    """Long-poll for what the owners typed or tapped."""
    if not live():
        return []
    result = call("getUpdates", {"offset": offset, "timeout": timeout,
                                 "allowed_updates": ["message", "callback_query"]}, timeout=timeout + 10)
    return result or []
