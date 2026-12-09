"""The bot: one process that never stops.

    Instagram   Meta calls /webhook the moment a DM arrives. The gate decides whether to
                answer; a reply is written and sent after a short, human-like pause.
    Gmail       the inbox is read every couple of minutes. Enquiries get a draft reply as
                a card; newsletters and receipts are dropped.
    Telegram    long-polled. Owners tap buttons on cards, type requests to the assistant,
                or use a few slash commands.

Instagram is the only lane where the fleet sends to a client by itself. Everything else
stops at a card until an owner taps Send.

Start it with `python fleet.py run`. Each handler below (`on_instagram`, `on_email`,
`on_update`) and each tick is a plain function, so the demo and the tests drive them
directly without the web server or the loops.
"""
from __future__ import annotations

import logging
import random
import threading
import time

from . import (assistant, briefs, cards, config, director, gmail, heartbeat, instagram, invoices, llm,
               preset, prospects, replier, store, telegram, tracker, triage)

HELP = """\
Talk to me in plain words, or reply to a card to change it. Commands:
/tracker            clients by stage
/cards              drafts waiting for Send
/invoices           the invoice book
/paid <number>      mark an invoice as paid
/brief <client>     write the onboarding document for a client
/prospect <@handle or website> [note]   queue a brand for the prospector
/prospects          the prospect queue
/handback <client>  let the bot answer that Instagram chat again
/director on|quiet|off   the independent check on cards and replies
/status             is everything connected"""
_DUE_LOCK = threading.Lock()


# ------------------------------------------------------------------ Instagram

def _label(client: dict) -> str:
    return store.client_label(client)


def on_instagram(m: dict) -> None:
    """One message from the webhook (see instagram.parse)."""
    if m.get("is_echo"):
        _on_echo(m)
        return
    seen = store.kv_get("ig_seen", [])
    if m.get("mid") and m["mid"] in seen:          # Meta redelivers; answer once
        return
    store.kv_set("ig_seen", (seen + [m.get("mid")])[-500:])
    client = store.client_upsert(ig_id=m["sender_id"])
    if not client.get("handle"):
        handle = instagram.username(m["sender_id"])
        if handle:
            client = store.client_update(client["id"], handle=handle)
    extra = "".join(f" [{a['type'] or 'attachment'}]" for a in m.get("attachments") or [])
    text = (m.get("text") or "").strip() + extra
    store.message_add(client["id"], "instagram", "in", text.strip(), {"mid": m.get("mid")})
    telegram.send(f"📩 {_label(client)}: {text.strip()}", topic="instagram")

    answer, reason, alert = triage.instagram_gate(client, text)
    if not answer:
        note = f"🤫 Not answering {_label(client)}: {reason}."
        if alert:
            note = f"✋ {_label(client)}: {reason}. /handback {client.get('handle') or client['id']} resets the count."
        telegram.send(note, topic="instagram")
        return
    low, high = (preset.load().section("lead").get("reply_delay_seconds") or [40, 180])[:2]
    _set_due(client["id"], time.time() + random.uniform(low, high))    # a burst of messages is answered once


def _on_echo(m: dict) -> None:
    """The business account's own outgoing message. If the fleet did not send it, an owner
    typed it in the Instagram app, and that chat is theirs until they hand it back."""
    if instagram.is_own_echo(m["recipient_id"], m.get("text", "")):
        return
    client = store.client_upsert(ig_id=m["recipient_id"])
    store.message_add(client["id"], "instagram", "owner", m.get("text", ""), {"mid": m.get("mid")})
    if not client.get("owner_active"):
        store.client_update(client["id"], owner_active=1)
        telegram.send(f"✋ {_label(client)}: you replied in Instagram yourself, so the bot is staying out of this "
                      f"chat. /handback {client.get('handle') or client['id']} gives it back.", topic="instagram")


def reply_instagram(client_id: int) -> str:
    """Write and send the next reply to a client. Returns what happened, for the log."""
    client = store.client(client_id)
    if not client or client.get("owner_active"):
        return "left to the owner"
    answer = replier.instagram_reply(client)
    if answer["reply"]:
        ok, error = instagram.send_text(client["ig_id"], answer["reply"])
        if not ok:
            telegram.send(f"❌ Reply to {_label(client)} not sent: {error}", topic="instagram")
            return f"not sent: {error}"
        store.message_add(client_id, "instagram", "out", answer["reply"])
        store.client_update(client_id, bot_replies=int(client.get("bot_replies") or 0) + 1)
        sent = "🧪 dry run, not delivered →" if config.dry_run() else "🤖 →"
        telegram.send(f"{sent} {_label(client)}: {answer['reply']}", topic="instagram")
        symbol = config.agency().get("currency_symbol", "$")
        if client["stage"] == "enquiry" and symbol in answer["reply"]:
            tracker.set_stage(client_id, "quoted")
        director.review_reply(client_id, answer["reply"])
    if answer["handover"]:
        store.client_update(client_id, owner_active=1)
        telegram.send(f"✋ Over to you: {_label(client)}. {answer['note'] or 'The rules reserve this for the owner.'} "
                      f"/handback {client.get('handle') or client_id} gives the chat back to the bot.", topic="instagram")
        return "handed over"
    _maybe_invoice(client_id)
    return "replied"


def _maybe_invoice(client_id: int) -> None:
    """A clear yes to a quote makes a deposit invoice card (once per client per day)."""
    client = store.client(client_id)
    key = f"accepted:{client_id}:{time.strftime('%Y-%m-%d')}"
    if store.kv_get(key) or any(c["kind"] == "invoice" for c in store.cards("open", client_id)):
        return
    verdict = replier.accepted(client)
    if not verdict.get("accepted"):
        return
    store.kv_set(key, True)
    inv = invoices.create(client_id, verdict["items"], deposit=True)
    tracker.advance(client_id, "quoted")
    telegram.send(f"🎉 {_label(client)} said yes: {verdict['summary']} Deposit invoice {inv['number']} is up as a card.",
                  topic="clients")


def tick_replies() -> int:
    """Send every Instagram reply whose pause is over. Returns how many were handled."""
    handled = 0
    for client_id, when in list(store.kv_get("ig_due", {}).items()):
        if when > time.time():
            continue
        _set_due(client_id, None)                    # claimed: a message arriving meanwhile sets a new timer
        try:
            reply_instagram(int(client_id))
        except llm.ModelUnavailable as e:            # hold the reply, try again after the pause
            _set_due(client_id, e.until.timestamp() + 30)
        except Exception as e:
            logging.exception("reply to client %s failed", client_id)
            telegram.send(f"❌ Could not write a reply for client {client_id}: {e}", topic="instagram")
        handled += 1
    return handled


def _set_due(client_id, when) -> None:
    """When the next Instagram reply to a client is due (None: not due)."""
    with _DUE_LOCK:
        due = store.kv_get("ig_due", {})
        if when is None:
            due.pop(str(client_id), None)
        else:
            due[str(client_id)] = when
        store.kv_set("ig_due", due)


# ------------------------------------------------------------------ email

def on_email(mail: dict) -> str:
    """Sort one email and, for an enquiry or a client, post a draft reply as a card."""
    kind, why = triage.email_kind(mail)
    config.log("email", {"from": mail.get("from_addr"), "subject": mail.get("subject"), "kind": kind, "why": why})
    if kind == "other":
        return f"dropped: {why}"
    client = store.client_upsert(email=mail["from_addr"], name=mail.get("from_name", ""))
    store.message_add(client["id"], "email", "in", f"Subject: {mail.get('subject', '')}\n\n{mail.get('body', '')}",
                      {"message_id": mail.get("message_id")})
    draft = replier.email_draft(client, mail)
    card = cards.post("email", client["id"], "New enquiry" if kind == "enquiry" else "Reply", draft["body"],
                      channel="email", warnings=[draft["note"]] if draft["note"] else [],
                      payload={"to": mail["from_addr"], "to_name": mail.get("from_name", ""), "subject": draft["subject"],
                               "in_reply_to": mail.get("message_id", ""), "references": mail.get("references", "")})
    director.review_card(card["id"])
    return f"card {card['id']}"


def tick_gmail() -> int:
    """Read new mail since the last one handled. Returns how many messages were looked at."""
    if not gmail.reading():
        return 0
    since = store.kv_get("gmail_uid")
    if since is None:                                # first start: begin from now, not from years of old mail
        store.kv_set("gmail_uid", gmail.max_uid())
        return 0
    count = 0
    for mail in gmail.fetch_new(int(since)):
        if not mail.get("skip"):
            try:
                on_email(mail)
            except llm.ModelUnavailable:             # leave it unread for the next tick
                break
            except Exception:
                logging.exception("email %s failed", mail.get("uid"))
        store.kv_set("gmail_uid", mail["uid"])
        count += 1
    return count


# ------------------------------------------------------------------ Telegram

def command(text: str, who: str = "") -> str:
    name, _, rest = text.strip().partition(" ")
    name, rest = name.split("@")[0].lower(), rest.strip()
    if name in ("/start", "/help"):
        return HELP
    if name == "/tracker":
        return tracker.board()
    if name == "/cards":
        waiting = store.cards("open")
        return "\n".join(f"#{c['id']} {c['kind']}: {c['title']}" for c in waiting) or "No cards are waiting."
    if name == "/invoices":
        return invoices.book()
    if name == "/paid":
        return invoices.mark_paid(rest) if rest else "Which invoice? /paid INV-0001"
    if name == "/brief":
        client = store.client_find(rest)
        if not client:
            return f"No client matches '{rest}'."
        doc = briefs.build(client["id"])
        return f"{doc['document']} '{doc['title']}' is up as a card."
    if name == "/prospect":
        target, _, note = rest.partition(" ")
        return prospects.queue(target, note)
    if name == "/prospects":
        return prospects.summary()
    if name == "/handback":
        client = store.client_find(rest)
        if not client:
            return f"No client matches '{rest}'."
        store.client_update(client["id"], owner_active=0, bot_replies=0)
        store.kv_set(f"ig_limit_told:{client['id']}", False)
        return f"The bot may answer {_label(client)} on Instagram again."
    if name == "/director":
        return director.set_mode(rest)
    if name == "/status":
        return "\n".join(status_lines())
    return "I don't know that command. /help lists them."


def on_update(update: dict) -> None:
    """One Telegram update: a button tap or a message from an owner."""
    if "callback_query" in update:
        cq = update["callback_query"]
        user, message = cq.get("from") or {}, cq.get("message") or {}
        if not telegram.allowed(user.get("id"), (message.get("chat") or {}).get("id")):
            telegram.answer_callback(cq.get("id", ""), "Not allowed.")
            return
        parts = str(cq.get("data") or "").split(":")
        toast = "Unknown button."
        if len(parts) == 3 and parts[0] == "card" and parts[1].isdigit():
            toast = cards.press(int(parts[1]), parts[2], who=user.get("first_name", ""))
        telegram.answer_callback(cq.get("id", ""), toast)
        return
    msg = update.get("message") or {}
    text = (msg.get("text") or "").strip()
    user = msg.get("from") or {}
    if not text or not telegram.allowed(user.get("id"), (msg.get("chat") or {}).get("id")):
        return
    who = user.get("first_name", "")
    if text.startswith("/"):
        out = command(text, who)
    else:
        replied = (msg.get("reply_to_message") or {}).get("message_id")
        card = store.card_by_message(replied) if replied else {}
        out = assistant.handle(text, who=who, card=card if card.get("status") == "open" else None)
        director.review_request(text, out)
    if out:
        telegram.send(out, reply_to=msg.get("message_id"),
                      thread=msg.get("message_thread_id") if msg.get("is_topic_message") else None)


def tick_telegram() -> int:
    offset = store.kv_get("tg_offset")
    updates = telegram.get_updates(offset)
    for update in updates:
        store.kv_set("tg_offset", update["update_id"] + 1)
        try:
            on_update(update)
        except Exception:
            logging.exception("telegram update failed")
    return len(updates)


# ------------------------------------------------------------------ process

def status_lines() -> list:
    p = preset.load()
    problems = preset.validate(p.id)
    lines = [f"Preset: {p.id} ({'ok' if not problems else str(len(problems)) + ' problem(s)'})",
             f"Agency: {config.agency().get('name')}",
             f"Claude: {llm.backend()} backend, smart={llm.SMART_MODEL}, fast={llm.FAST_MODEL}"]
    until, why = llm.paused()
    if until:
        lines.append(f"  paused until {until:%a %H:%M}: {why}")
    lines.append("Telegram: " + ("connected" if telegram.live() else "not configured (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)"))
    if instagram.configured():
        ok, message = instagram.token_status()
        lines.append(f"Instagram: {'ok ' if ok else 'PROBLEM: '}{message}")
    else:
        lines.append("Instagram: not configured (IG_ACCESS_TOKEN, IG_BUSINESS_ID)")
    if gmail.reading():
        ok, message = gmail.status()
        lines.append(f"Email: {'ok ' if ok else 'PROBLEM: '}{message}")
    else:
        lines.append("Email: not configured (GMAIL_ADDRESS, GMAIL_APP_PASSWORD)")
    lines.append(f"Director: {director.mode()}")
    if config.offline():
        lines.append("OFFLINE: no network at all; everything goes to data/outbox/")
    elif config.dry_run():
        lines.append("DRY RUN: Telegram is live, but nothing is sent to clients or published (see data/outbox/)")
    return lines


def check() -> int:
    lines = status_lines()
    print("\n".join(lines))
    return 1 if any("PROBLEM" in line for line in lines) else 0


def _loop(name: str, tick, every: float) -> None:
    while True:
        heartbeat.beat(name)
        try:
            tick()
        except Exception:
            logging.exception("%s loop", name)
        time.sleep(every)


def create_app():
    """The Flask app for the Instagram webhook."""
    from flask import Flask, abort, request

    app = Flask(__name__)

    @app.get("/webhook")
    def verify():
        args = request.args
        if args.get("hub.mode") == "subscribe" and args.get("hub.verify_token") == config.env("IG_VERIFY_TOKEN"):
            return args.get("hub.challenge", ""), 200
        abort(403)

    @app.post("/webhook")
    def receive():
        raw = request.get_data()
        if not instagram.verify_signature(raw, request.headers.get("X-Hub-Signature-256", "")):
            abort(403)
        body = request.get_json(silent=True) or {}

        def work():
            for message in instagram.parse(body):
                try:
                    on_instagram(message)
                except Exception:
                    logging.exception("instagram message failed")
        threading.Thread(target=work, daemon=True).start()     # answer Meta at once, work after
        return "ok", 200

    @app.get("/health")
    def health():
        return {"ok": True}, 200

    return app


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(config.data("logs", "app.log"))])
    print("\n".join(status_lines()))
    loops = [("replies", tick_replies, 5), ("gmail", tick_gmail, config.number("GMAIL_POLL_SECONDS", 120)),
             ("telegram", tick_telegram, 1)]
    for name, tick, every in loops:
        threading.Thread(target=_loop, args=(name, tick, every), name=name, daemon=True).start()
    host, port = config.env("HOST", "127.0.0.1"), int(config.number("PORT", 8787))
    try:
        web = create_app()
    except ImportError:
        logging.warning("flask is not installed: running without the Instagram webhook")
        while True:
            time.sleep(3600)
    try:
        from waitress import serve               # a production WSGI server, when installed
    except ImportError:
        web.run(host=host, port=port, threaded=True)
    else:
        logging.info("webhook listening on http://%s:%s/webhook", host, port)
        serve(web, host=host, port=port, threads=8)
    return 0
