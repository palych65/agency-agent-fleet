"""The Telegram assistant: what the owners ask for in the group, done.

It is a small agent loop. For each message it sees the recent chat, the clients the
message is about, every open card in full and the card being replied to. It answers with
steps from a fixed tool list; the steps run, and what came of them goes back to it so it
can put things right or say plainly what it could not do. At most three rounds.

There is no "send" tool. The assistant can write and rewrite cards; only an owner tapping
Send delivers anything to a client.

`notes/assistant.md` is the owners' own plain-text notes on how it should behave. It is
read on every message: edit the file, no restart.
"""
from __future__ import annotations

import json
import logging
import re

from . import briefs, cards, config, invoices, llm, preset, replier, store, tracker

ROUNDS = 3
TOOLS = """\
- say {"text"}: reply to the owner in the group. Use it for answers, and to say what you could not do.
- look {"client"}: read a client's whole file (messages, cards, invoices). Do this before writing about a client you have not been shown.
- tracker {}: the client board, by stage.
- draft_email {"client", "subject", "body"}: a new email card for a client. Write the whole email.
- draft_dm {"client", "text"}: a new Instagram message card for a client.
- edit_card {"card", "body", "subject"?}: replace the text of an open card. Write the full new text yourself, exactly as the owner asked.
- make_invoice {"client", "items", "deposit", "notes"?}: items are [{"service": "<service id>", "qty": 1}] or [{"description", "qty", "unit_price"}].
- make_brief {"client", "notes"?}: write the onboarding document for a client.
- set_stage {"client", "stage"}: move a client on the tracker.
- set_client {"client", "fields"}: update name, company, email, billing_name, billing_address or notes.
- mark_paid {"invoice"}: an invoice number that has been paid.
- add_rule {"text"}: keep a standing rule every agent follows from now on. Only when the owner states one.
- queue_prospect {"target", "note"?}: a brand (@handle or website) for the prospector to research.
- handback {"client"}: let the bot answer this client's Instagram chat again."""


def _notes() -> str:
    try:
        return (config.ROOT / "notes" / "assistant.md").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _card_text(card: dict) -> str:
    client = store.client(card["client_id"]) if card.get("client_id") else {}
    payload = card.get("payload") or {}
    head = f"card {card['id']} ({card['kind']}, {card['channel']}) for {store.client_label(client) if client else 'nobody'}"
    if card["channel"] == "email":
        head += f"\nTo: {payload.get('to', '')}\nSubject: {payload.get('subject', '')}"
    return f"<{head}>\n{card['body']}\n</card {card['id']}>"


def _mentioned(text: str) -> list:
    """Clients the message seems to be about: by @handle, email, name or company."""
    low, found = text.lower(), []
    for c in store.clients():
        keys = [c.get("handle"), c.get("email"), c.get("company"), c.get("name"),
                (c.get("name") or "").split(" ")[0]]
        if any(k and len(k) > 2 and k.lower() in low for k in keys):
            found.append(c)
    return found[:4]


def _context(text: str, card: dict) -> str:
    parts = []
    chat = store.kv_get("tg_chat", [])[-12:]
    if chat:
        parts.append("<recent_chat>\n" + "\n".join(f"{t['who']}: {t['text']}" for t in chat) + "\n</recent_chat>")
    if card:
        parts.append("The owner is replying to this card:\n" + _card_text(card))
    open_cards = [c for c in store.cards("open") if not card or c["id"] != card["id"]][:8]
    if open_cards:
        parts.append("<open_cards>\n" + "\n\n".join(_card_text(c) for c in open_cards) + "\n</open_cards>")
    about = _mentioned(text) or ([store.client(card["client_id"])] if card and card.get("client_id") else [])
    for c in about:
        parts.append(f"{replier.client_file(c)}\n<their_messages>\n{store.transcript(c['id'], limit=15)}\n</their_messages>")
    parts.append("<tracker>\n" + tracker.board() + "\n</tracker>")
    return "\n\n".join(parts)


def handle(text: str, *, who: str = "", card: dict = None) -> str:
    """Do what the owner asked. Returns what to say back in the group."""
    p = preset.load()
    system = (
        replier.base_prompt() + "\n\n"
        f"You are the assistant in the owners' private Telegram group. The people writing here run the "
        f"agency: do what they ask. Stages on the tracker: {', '.join(p.stages)}. The onboarding document "
        f"is called the {p.document}.\n\n"
        f"<owner_notes>\n{_notes()}\n</owner_notes>\n\n"
        f"Your tools:\n{TOOLS}\n\n"
        "You cannot send anything to a client. You write cards; an owner taps Send. When asked to change "
        "wording, keep the owner's wording exactly.\n"
        'Answer with JSON only: {"steps": [{"tool": "name", "args": {...}}, ...]}. Use "say" for anything '
        "the owner should read. No steps at all means you are finished."
    )
    user = f"{_context(text, card or {})}\n\nOWNER MESSAGE from {who or 'the owner'}: {text}"
    said, turns = [], [{"role": "user", "content": user}]
    for round_no in range(1, ROUNDS + 1):
        try:
            answer = llm.complete(system, turns, task="assistant", as_json=True)
        except llm.ModelUnavailable as e:
            return f"Claude is paused until {e.until:%a %H:%M}. Ask me again after that."
        steps = [s for s in answer.get("steps") or [] if isinstance(s, dict) and s.get("tool")]
        if not steps:
            if round_no == 1 and not answer:
                config.log("assistant-unreadable", {"who": who, "text": text})
                return "I could not read my own answer to that. Could you say it another way?"
            break
        outcomes, needs_follow_up = [], False
        for step in steps:
            tool, args = step["tool"], step.get("args") if isinstance(step.get("args"), dict) else {}
            if tool == "say":
                said.append(str(args.get("text") or "").strip())
                continue
            try:
                ok, outcome = _run(tool, args, who)
            except Exception as e:
                logging.exception("assistant step %s failed", tool)
                ok, outcome = False, f"failed: {e}"
            outcomes.append(f"{tool}: {outcome}")
            needs_follow_up = needs_follow_up or not ok or tool in ("look", "tracker")
        config.log("telegram-chat", {"who": who, "asked": text, "round": round_no, "steps": steps, "outcomes": outcomes})
        if not needs_follow_up:
            if not said:                           # it did the work and said nothing: show what happened
                said += outcomes
            break
        turns += [{"role": "assistant", "content": json.dumps(answer, ensure_ascii=False)},
                  {"role": "user", "content": "What came of your steps:\n" + "\n".join(outcomes) +
                   "\n\nIf something failed or is missing, put it right or say so plainly with say. "
                   "If you looked something up, carry on with what was asked. If all is done, answer with no steps."}]
    reply = "\n".join(s for s in said if s) or "Done."
    chat = store.kv_get("tg_chat", []) + [{"who": who or "owner", "text": text}, {"who": "assistant", "text": reply}]
    store.kv_set("tg_chat", chat[-30:])
    return reply


# ------------------------------------------------------------------ tools

def _client(args: dict) -> dict:
    client = store.client_find(args.get("client"))
    if not client:
        raise ValueError(f"no client matches '{args.get('client')}'")
    return client


def _run(tool: str, args: dict, who: str) -> tuple:
    """(ok, what happened). ok False means the assistant should look again."""
    if tool == "tracker":
        return True, tracker.board()
    if tool == "look":
        c = _client(args)
        open_cards = "\n\n".join(_card_text(x) for x in store.cards("open", c["id"])) or "(no open cards)"
        bills = "\n".join(f"{i['number']} {i['total']:.2f} {i['status']}" for i in store.invoices(c["id"])) or "(no invoices)"
        return True, (f"{replier.client_file(c)}\nEmail: {c.get('email') or '-'}\n\n{store.transcript(c['id'], limit=60)}"
                      f"\n\n{open_cards}\n\nInvoices:\n{bills}")
    if tool == "draft_email":
        c = _client(args)
        card = cards.post("email", c["id"], "Email", str(args.get("body") or ""), channel="email",
                          payload={"to": c.get("email", ""), "to_name": c.get("name", ""),
                                   "subject": str(args.get("subject") or "")},
                          warnings=[] if c.get("email") else ["No email address on file for this client."])
        return True, f"email card {card['id']} is up for {store.client_label(c)}"
    if tool == "draft_dm":
        c = _client(args)
        if not c.get("ig_id"):
            return False, f"{store.client_label(c)} has never written on Instagram, so there is no chat to send into"
        card = cards.post("dm", c["id"], "Instagram message", str(args.get("text") or ""), channel="instagram")
        return True, f"Instagram card {card['id']} is up for {store.client_label(c)}"
    if tool == "edit_card":
        card = cards.edit(int(args.get("card") or 0), args.get("body"), subject=args.get("subject"), who=who)
        return (True, f"card {card['id']} updated") if card else (False, "no open card with that number")
    if tool == "make_invoice":
        c = _client(args)
        inv = invoices.create(c["id"], args.get("items") or [], deposit=bool(args.get("deposit")),
                              notes=str(args.get("notes") or ""))
        return True, f"invoice {inv['number']} for {inv['total']:.2f} is up as card {inv['card']['id']}"
    if tool == "make_brief":
        c = _client(args)
        doc = briefs.build(c["id"], notes=str(args.get("notes") or ""))
        return True, (f"{doc['document']} '{doc['title']}' is up as card {doc['card']['id']}"
                      f" with {len(doc['open_questions'])} open question(s)")
    if tool == "set_stage":
        return tracker.set_stage(_client(args)["id"], str(args.get("stage") or ""))
    if tool == "set_client":
        c = _client(args)
        allowed = ("name", "company", "email", "billing_name", "billing_address", "notes")
        fields = {k: str(v).strip() for k, v in (args.get("fields") or {}).items() if k in allowed}
        if "email" in fields:
            fields["email"] = fields["email"].lower()
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", fields["email"]):
                return False, f"'{fields['email']}' is not an email address"
        if not fields:
            return False, f"nothing to update (fields can be: {', '.join(allowed)})"
        store.client_update(c["id"], **fields)
        if "email" in fields:                       # open email cards for them now have somewhere to go
            for card in store.cards("open", c["id"]):
                if card["channel"] == "email" and not (card.get("payload") or {}).get("to"):
                    store.card_update(card["id"], payload=dict(card["payload"], to=fields["email"]),
                                      warnings=[w for w in card.get("warnings") or [] if "email address" not in w])
                    cards.edit(card["id"])
        return True, f"updated {', '.join(fields)} for {store.client_label(store.client(c['id']))}"
    if tool == "mark_paid":
        return True, invoices.mark_paid(str(args.get("invoice") or ""))
    if tool == "add_rule":
        text = str(args.get("text") or "").strip()
        if not text:
            return False, "no rule text"
        store.rule_add(text, source=f"{who or 'owner'} in Telegram")
        return True, f"kept as a rule: {text}"
    if tool == "queue_prospect":
        from . import prospects
        return True, prospects.queue(str(args.get("target") or ""), str(args.get("note") or ""))
    if tool == "handback":
        c = _client(args)
        store.client_update(c["id"], owner_active=0, bot_replies=0)
        store.kv_set(f"ig_limit_told:{c['id']}", False)
        return True, f"the bot may answer {store.client_label(c)} on Instagram again"
    return False, f"there is no tool called '{tool}'"
