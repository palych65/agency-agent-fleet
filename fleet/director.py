"""The director: an independent check on what the other agents produce.

Nothing in the fleet signs off its own work. The director is a separate Claude call, on
its own model and effort (DIRECTOR_MODEL, DIRECTOR_EFFORT), that reads:

    every card           against the client's own messages, shortly after it goes up.
                         A finding is added under the card as a warning; the draft is
                         never changed.
    every request        did the owner get what they asked the assistant for?
    every Instagram reply the bot sent, after it went (a shadow check). A serious problem
                         is flagged in the oversight topic.
    the last day         once a day (`python -m fleet.director daily`): what the owners
                         had to correct, and up to three lessons proposed as cards with
                         Keep / No buttons. A lesson becomes a rule only on Keep.

It never does the work itself, never edits a draft, and never changes its own standard.
That standard is `notes/director.md`: the owners' plain-text notes, read on every check.

    /director quiet   keep checking, post nothing
    /director off     stop
    /director on      back on

Every verdict is kept in data/oversight/reviews.jsonl.
"""
from __future__ import annotations

import json
import sys
import threading
import time

from . import cards, config, llm, preset, replier, store, telegram

MODEL = config.env("DIRECTOR_MODEL", "claude-opus-5-5")
EFFORT = config.env("DIRECTOR_EFFORT", "xhigh")
CARD_DELAY = 60          # seconds after a card goes up before it is read


def mode() -> str:
    return store.kv_get("director_mode", "on")


def set_mode(value: str) -> str:
    value = (value or "").strip().lower()
    if value not in ("on", "quiet", "off"):
        return f"The director is {mode()}. /director on, quiet or off."
    store.kv_set("director_mode", value)
    return {"on": "The director is on: it checks and posts what it finds.",
            "quiet": "The director is quiet: it keeps checking and logging, and posts nothing.",
            "off": "The director is off."}[value]


def _standard() -> str:
    try:
        return (config.ROOT / "notes" / "director.md").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _system(what: str) -> str:
    p = preset.load()
    return (
        f"You are the director of a {p.name.lower()}'s AI fleet: an independent reviewer. You did not write "
        f"what you are about to read and you never rewrite it. You judge {what} against the agency's "
        "playbook and the owners' standard, and you speak only when something is actually wrong: a wrong "
        "price, a promise the rules forbid, an invented fact, the client's question left unanswered, the "
        "owner's request not carried out. Style preferences are not findings.\n\n"
        f"<owners_standard>\n{_standard()}\n</owners_standard>\n\n"
        f"<services>\n{replier.services_text(p)}\n</services>\n\n{p.playbook()}\n\n{store.rules_text()}\n\n"
        'Answer with JSON only: {"ok": true or false, "serious": true or false, "finding": "what is wrong, '
        'the words that show it, and what it should be. Empty when ok."}'
    )


def _judge(what: str, material: str, task: str) -> dict:
    answer = llm.complete(_system(what), material, task=task, as_json=True, model=MODEL, effort=EFFORT)
    verdict = {"ok": answer.get("ok") is not False, "serious": bool(answer.get("serious")),
               "finding": str(answer.get("finding") or "").strip()}
    config.log("reviews", {"task": task, **verdict}, folder="oversight")
    return verdict


def _later(delay: float, fn, *args) -> None:
    """Run a check in the background. FLEET_SYNC=1 (demo, tests) runs it at once instead."""
    if mode() == "off":
        return
    if config.flag("FLEET_SYNC"):
        _safely(fn, *args)
        return
    timer = threading.Timer(delay, _safely, args=(fn, *args))
    timer.daemon = True
    timer.start()


def _safely(fn, *args) -> None:
    try:
        fn(*args)
    except llm.ModelUnavailable:
        pass                                  # a paused model is not the director's news to tell
    except Exception as e:
        config.log("reviews", {"task": fn.__name__, "error": str(e)[:300]}, folder="oversight")


# ------------------------------------------------------------------ the three live checks

def review_card(card_id: int) -> None:
    _later(CARD_DELAY, _review_card, card_id)


def _review_card(card_id: int) -> dict:
    card = store.card(card_id)
    if not card or card["status"] != "open" or card["kind"] in ("lesson", "prospect"):
        return {}
    payload = card.get("payload") or {}
    material = (f"A {card['kind']} card waiting for the owner to send.\n"
                f"To: {payload.get('to', '')}\nSubject: {payload.get('subject', '')}\n\n{card['body']}\n\n"
                f"What this client has said so far:\n{store.transcript(card['client_id'], limit=40) if card.get('client_id') else '(nothing)'}")
    verdict = _judge("a draft before it is sent to a client", material, "director.card")
    if not verdict["ok"] and verdict["finding"] and mode() == "on":
        cards.warn(card_id, f"Director: {verdict['finding']}")
    return verdict


cards.ON_EDIT.append(review_card)             # an edited card is read again


def review_reply(client_id: int, reply: str) -> None:
    _later(2, _review_reply, client_id, reply)


def _review_reply(client_id: int, reply: str) -> dict:
    client = store.client(client_id)
    material = (f"The bot sent this Instagram reply by itself:\n{reply}\n\n"
                f"The conversation it was answering:\n{store.transcript(client_id, 'instagram', limit=30)}")
    verdict = _judge("an Instagram reply the bot has already sent", material, "director.reply")
    if not verdict["ok"] and verdict["serious"] and mode() == "on":
        telegram.send(f"🧭 Director, on the bot's reply to {store.client_label(client)}: {verdict['finding']}",
                      topic="oversight")
    return verdict


def review_request(asked: str, outcome: str) -> None:
    _later(2, _review_request, asked, outcome)


def _review_request(asked: str, outcome: str) -> dict:
    open_cards = "\n\n".join(f"card {c['id']} ({c['kind']}): {c['title']}\n{c['body'][:1500]}"
                             for c in store.cards("open")[-6:]) or "(none)"
    material = (f"An owner asked the assistant:\n{asked}\n\nThe assistant answered:\n{outcome}\n\n"
                f"Cards open afterwards:\n{open_cards}")
    verdict = _judge("whether the owner got what they asked for", material, "director.request")
    if not verdict["ok"] and verdict["finding"] and mode() == "on":
        telegram.send(f"🧭 Director: that request may not have been done as asked. {verdict['finding']}",
                      topic="oversight")
    return verdict


# ------------------------------------------------------------------ the daily review

def _recent(name: str, since: float) -> list:
    out = []
    try:
        lines = config.data("logs", f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines[-400:]:
        try:
            entry = json.loads(line)
            stamp = time.mktime(time.strptime(entry.get("at", ""), "%Y-%m-%d %H:%M:%S"))
        except (ValueError, TypeError):
            continue
        if stamp >= since:
            out.append(entry)
    return out


def daily(post: bool = True) -> dict:
    """What went wrong in the last day, and lessons proposed with Keep / No."""
    since = time.time() - 86400
    card_events = _recent("cards", since)
    requests = _recent("telegram-chat", since)
    material = json.dumps({
        "cards_edited_by_owners": [e for e in card_events if e.get("event") == "edited"],
        "cards_skipped": [e for e in card_events if e.get("event") == "skip"],
        "cards_sent": sum(1 for e in card_events if e.get("event") == "send"),
        "requests_to_the_assistant": [{"asked": r.get("asked"), "outcomes": r.get("outcomes")} for r in requests][-30:],
        "rules_already_kept": [r["text"] for r in store.rules()],
    }, ensure_ascii=False, indent=1)
    system = (
        _system("the fleet's last day").rsplit("Answer with JSON only", 1)[0] +
        "From the day's record, say what went wrong (if anything) and propose at most three lessons: "
        "standing rules that would have prevented a correction the owners had to make. A lesson is one "
        "plain sentence an agent can follow. Propose none on a clean day, and never one that repeats a "
        'rule already kept.\nAnswer with JSON only: {"summary": "two or three sentences", "lessons": ["..."]}'
    )
    answer = llm.complete(system, material, task="director.daily", as_json=True, model=MODEL, effort=EFFORT)
    lessons = [str(x).strip() for x in answer.get("lessons") or [] if str(x).strip()][:3]
    result = {"date": time.strftime("%Y-%m-%d"), "summary": str(answer.get("summary") or "").strip(), "lessons": lessons}
    config.save_json(config.data("oversight", "daily.json"), dict(result, ran=time.time()))
    if post and mode() == "on":
        if result["summary"]:
            telegram.send(f"🧭 Director, daily review: {result['summary']}", topic="oversight")
        for lesson in lessons:
            cards.post("lesson", None, "Proposed lesson", lesson, channel="none")
    return result


if __name__ == "__main__":
    if sys.argv[1:] == ["daily"]:
        print(json.dumps(daily(), indent=2, ensure_ascii=False))
    else:
        print(__doc__)
