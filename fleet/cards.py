"""Approval cards: the one human gate.

Everything meant for a client outside a live Instagram chat (an email reply, an invoice,
a brief, a first message to a prospect) stops here as a card in Telegram with buttons.
Nothing goes out until an owner taps Send. Checks may add a warning line to a card; they
never replace the wording that was asked for.

    post()   put a draft in front of the owners
    edit()   change its text (the owner replied to the card, or asked the assistant)
    press()  a button was tapped: send / edit / skip, or a prospect or lesson choice
"""
from __future__ import annotations

import logging
import time

from . import config, store, telegram

ICONS = {"email": "✉️", "dm": "💬", "invoice": "🧾", "brief": "📋", "prospect": "🔎", "lesson": "🧠"}
SEND_BUTTONS = (("✅ Send", "send"), ("✏️ Edit", "edit"), ("⏭ Skip", "skip"))
PROSPECT_BUTTONS = (("✅ Sent", "sent"), ("🔁 Redraft", "redraft"), ("⏭ Not for us", "drop"))
LESSON_BUTTONS = (("👍 Keep", "keep"), ("👎 No", "no"))
TOPIC = {"email": "emails", "dm": "instagram", "invoice": "clients", "brief": "clients",
         "prospect": "prospects", "lesson": "oversight"}
SENDERS: dict = {}          # channel -> fn(card) -> (ok, error)
ON_EDIT: list = []          # fn(card_id), called after a card's text changes (the director re-reads it)
SHOWN = 3400                # characters of the body shown on the card


def sender(channel: str):
    """Register how a card on this channel is delivered when Send is tapped."""
    def wrap(fn):
        SENDERS[channel] = fn
        return fn
    return wrap


def _buttons(card: dict) -> list:
    labels = {"prospect": PROSPECT_BUTTONS, "lesson": LESSON_BUTTONS}.get(card["kind"], SEND_BUTTONS)
    return [[(label, f"card:{card['id']}:{action}") for label, action in labels]]


def render(card: dict, footer: str = "") -> str:
    client = store.client(card["client_id"]) if card.get("client_id") else {}
    payload = card.get("payload") or {}
    lines = [f"{ICONS.get(card['kind'], '📌')} {card['title']}"]
    if client:
        lines[0] += f" · {store.client_label(client)}"
    if card["channel"] == "email":
        lines.append(f"To: {payload.get('to', '?')}")
        lines.append(f"Subject: {payload.get('subject', '')}")
    for name in payload.get("attachments") or []:
        lines.append(f"📎 {str(name).rsplit('/', 1)[-1]}")
    body = card["body"] or ""
    if len(body) > SHOWN:
        body = body[:SHOWN] + "\n… (the full text is sent)"
    lines += ["", body]
    for warning in card.get("warnings") or []:
        lines += ["", f"⚠️ {warning}"]
    if footer:
        lines += ["", footer]
    return "\n".join(lines)


def post(kind: str, client_id, title: str, body: str, *, channel: str, payload: dict = None,
         warnings: list = None) -> dict:
    """Create a card and put it in its Telegram topic. Returns the card."""
    card = store.card_add(kind, client_id, channel, title, body, payload)
    if warnings:
        card = store.card_update(card["id"], warnings=list(warnings))
    message_id = telegram.send(render(card), topic=TOPIC.get(kind, "general"), buttons=_buttons(card))
    for path in (payload or {}).get("attachments") or []:
        telegram.send_document(path, topic=TOPIC.get(kind, "general"), reply_to=message_id)
    card = store.card_update(card["id"], tg_message_id=message_id)
    config.log("cards", {"event": "posted", "card": card["id"], "kind": kind, "client": client_id})
    return card


def _redraw(card: dict, footer: str = "", buttons: bool = True) -> None:
    if card.get("tg_message_id"):
        telegram.edit(card["tg_message_id"], render(card, footer), _buttons(card) if buttons else None)


def edit(card_id: int, body: str = None, *, subject: str = None, who: str = "") -> dict:
    """Change an open card's text. The wording given is kept exactly."""
    card = store.card(card_id)
    if not card or card["status"] != "open":
        return {}
    fields = {}
    if body is not None:
        fields["body"] = body
    if subject is not None:
        fields["payload"] = dict(card.get("payload") or {}, subject=subject)
    changed = bool(fields)
    if changed:                                   # the director's notes were about the old text
        fields["warnings"] = [w for w in card.get("warnings") or [] if not w.startswith("Director:")]
    card = store.card_update(card_id, **fields)
    _redraw(card)
    if changed:
        config.log("cards", {"event": "edited", "card": card_id, "by": who})
        for hook in ON_EDIT:
            hook(card_id)
    return card


def warn(card_id: int, text: str) -> dict:
    """Add a warning line under a card (a check found something). The draft is untouched."""
    card = store.card(card_id)
    if not card or card["status"] != "open":
        return {}
    card = store.card_update(card_id, warnings=list(card.get("warnings") or []) + [text])
    _redraw(card)
    return card


def press(card_id: int, action: str, who: str = "") -> str:
    """A button was tapped. Returns the short line shown to whoever tapped it."""
    card = store.card(card_id)
    if not card:
        return "That card is gone."
    if card["status"] != "open":
        return f"Already {card['status']}."
    stamp = f"{who or 'someone'}, {time.strftime('%d %b %H:%M')}"
    config.log("cards", {"event": action, "card": card_id, "by": who})

    if action == "edit":
        return "Reply to the card with the new text, or say what to change."
    if action in ("skip", "no"):
        store.card_update(card_id, status="skipped")
        _redraw(card, f"⏭ Skipped ({stamp})", buttons=False)
        return "Skipped."
    if action == "send":
        deliver = SENDERS.get(card["channel"])
        if deliver is None:
            return f"Nothing is set up to send on '{card['channel']}'."
        try:
            ok, error = deliver(card)
        except Exception as e:                       # the card stays open, so it can be retried
            logging.exception("sending card %s failed", card_id)
            ok, error = False, str(e)
        if not ok:
            _redraw(card, f"❌ Not sent: {error}")
            return f"Not sent: {error}"[:190]
        store.card_update(card_id, status="sent")
        if card.get("client_id"):
            store.message_add(card["client_id"], card["channel"], "out", card["body"], {"card": card_id})
        _after_send(card)
        if config.dry_run():                         # say so plainly: the client has not received it
            _redraw(card, f"🧪 Dry run: kept in data/outbox, not delivered ({stamp})", buttons=False)
            return "Dry run: recorded, not delivered."
        _redraw(card, f"✅ Sent ({stamp})", buttons=False)
        return "Sent."
    if card["kind"] == "prospect":
        return _prospect(card, action, stamp)
    if card["kind"] == "lesson" and action == "keep":
        store.rule_add(card["body"], source=f"lesson card {card_id}")
        store.card_update(card_id, status="kept")
        _redraw(card, f"👍 Kept as a rule ({stamp})", buttons=False)
        return "Kept. Every agent follows it from now on."
    return "Unknown button."


@sender("email")
def _send_email(card: dict) -> tuple:
    from . import gmail
    payload = card.get("payload") or {}
    return gmail.send(payload.get("to", ""), payload.get("subject", ""), card["body"],
                      to_name=payload.get("to_name", ""), in_reply_to=payload.get("in_reply_to", ""),
                      references=payload.get("references", ""), attachments=payload.get("attachments") or ())


@sender("instagram")
def _send_dm(card: dict) -> tuple:
    from . import instagram
    client = store.client(card["client_id"]) if card.get("client_id") else {}
    if not client.get("ig_id"):
        return False, "this client has no Instagram chat"
    return instagram.send_text(client["ig_id"], card["body"])


def _after_send(card: dict) -> None:
    """What a sent card changes: the client's stage, the invoice's status."""
    payload = card.get("payload") or {}
    if payload.get("stage") and card.get("client_id"):
        store.client_update(card["client_id"], stage=payload["stage"])
    if payload.get("invoice"):
        inv = store.invoice(payload["invoice"])
        if inv:
            store.invoice_update(inv["id"], status="sent")


def _prospect(card: dict, action: str, stamp: str) -> str:
    """Prospect cards are sent by hand: the owner copies the opener into Instagram or email."""
    prospect_id = (card.get("payload") or {}).get("prospect")
    outcome = {"sent": ("contacted", "✅ Sent by hand", "Marked as contacted."),
               "redraft": ("queued", "🔁 Back in the queue for a redraft", "Queued for a redraft."),
               "drop": ("dropped", "⏭ Not for us", "Dropped.")}.get(action)
    if not outcome:
        return "Unknown button."
    status, footer, toast = outcome
    if prospect_id:
        store.prospect_update(prospect_id, status=status)
    store.card_update(card["id"], status="sent" if action == "sent" else "skipped")
    _redraw(card, f"{footer} ({stamp})", buttons=False)
    return toast
