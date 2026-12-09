"""The whole fleet, offline, in about a second: `python fleet.py demo`.

No keys, no network, nothing sent. Claude is replaced by a small scripted stand-in
(`fake` below), every channel is offline (FLEET_OFFLINE), and each thing the fleet would have
posted, messaged or emailed is printed as it happens. The same handlers run here as in
production: only the model and the transports are swapped.

Try another agency type with `python fleet.py demo --preset web-agency`.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile

_shown: dict = {}


# ------------------------------------------------------------------ the stand-in for Claude

def _last(messages) -> str:
    content = messages[-1]["content"]
    return content if isinstance(content, str) else ""


def fake(task: str, system: str, messages: list, as_json: bool):
    """Scripted answers in the shape each call expects. Real runs use Claude."""
    from . import config, preset, store
    p = preset.load()
    agency = config.agency()
    symbol, service = agency.get("currency_symbol", "$"), p.services[0]
    user = _last(messages)

    if task == "triage.instagram":
        return {"enquiry": True, "why": "they ask whether the agency takes on new clients"}
    if task == "triage.email":
        return {"kind": "enquiry", "why": "a person asking about work the agency does"}
    if task == "reply.instagram":
        ours = len(re.findall(r"^US \(", user, flags=re.M))
        question = p.section("lead")["qualify"][0]
        if ours == 0:
            reply = f"Hi! Yes, we do. To point you the right way, could you tell me {question[0].lower()}{question[1:]}?"
        elif ours == 1:
            reply = (f"Thanks, that helps. For that I'd suggest {service['name'].lower()}: {symbol}{service['price']:g} "
                     f"{service['unit']}. {service['description']} Would you like to go ahead?")
        else:
            reply = "Great, thank you! I'll get the deposit invoice over to you. Which email address should it go to?"
        return {"reply": reply, "handover": False, "note": ""}
    if task == "acceptance":
        said = [line for line in user.splitlines() if line.startswith("CLIENT")]
        yes = bool(said) and re.search(r"\b(yes|go ahead)\b", said[-1], re.I)
        qty = 10 if service["unit"].startswith("per ") else 1
        return {"accepted": bool(yes), "items": [{"service": service["id"], "qty": qty}],
                "summary": f"They agreed to {service['name'].lower()}."}
    if task == "reply.email":
        name = re.search(r"From: (\w+)", user)
        asks = p.section("lead")["qualify"][:2]
        return {"subject": "", "note": "",
                "body": (f"Hi {name.group(1) if name else 'there'},\n\nThank you for getting in touch, this sounds like "
                         f"something we can help with. Two things I need to know so I can quote properly:\n"
                         f"- {asks[0]}\n- {asks[1]}\n\n{agency.get('email_signoff', agency.get('owner'))}")}
    if task == "brief":
        said = " ".join(line.split(": ", 1)[-1] for line in user.splitlines() if line.startswith("CLIENT"))[:220]
        sections = p.section("onboarding")["sections"]
        return {"title": f"{service['name']} for the new range",
                "sections": {s["id"]: f"From the conversation: \"{said}\"" for s in sections[:2]},
                "open_questions": [f"{s['title']}: {s['ask']}" for s in sections[2:5]]}
    if task == "assistant":
        if len(messages) > 1:
            return {"steps": []}
        asked = re.search(r"OWNER MESSAGE from [^:]*: (.*)\Z", user, re.S)
        asked = asked.group(1).strip() if asked else ""
        email = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", asked)
        if email:
            who = next((c for c in store.clients() if c["name"] and c["name"].split()[0].lower() in asked.lower()), {})
            return {"steps": [{"tool": "set_client", "args": {"client": who.get("name", ""), "fields": {"email": email.group(0)}}},
                              {"tool": "say", "args": {"text": f"Saved. The invoice card now goes to {email.group(0)}."}}]}
        card = re.search(r"replying to this card:\n<card (\d+) [^>]*>\n(.*?)\n</card \1>", user, re.S)
        if card and asked.lower().startswith("add that "):
            sentence = asked[9:].strip().rstrip(".")
            sentence = sentence[0].upper() + sentence[1:] + "."
            head, _, signoff = card.group(2).rpartition("\n\n")
            return {"steps": [{"tool": "edit_card", "args": {"card": int(card.group(1)), "body": f"{head}\n\n{sentence}\n\n{signoff}"}},
                              {"tool": "say", "args": {"text": "Added, in your words. The card is ready to send."}}]}
        return {"steps": [{"tool": "say", "args": {"text": "I can draft emails, invoices and briefs, move clients on the tracker and queue prospects."}}]}
    if task == "digest":
        return {"picks": [{"index": 0, "why": "Worth knowing before the next client asks about it. It changes what you should recommend this quarter."},
                          {"index": 2, "why": "A practical example you can point clients to. It shows the approach working on a small budget."}]}
    if task == "director.card":
        missed = "how soon" in user.lower() and "two weeks" not in user.lower()
        return {"ok": not missed, "serious": False,
                "finding": "They asked how soon you could start, and the draft does not answer it." if missed else ""}
    if task == "director.daily":
        return {"summary": "One draft missed a direct question about timing and an owner had to add the answer.",
                "lessons": ["When a client asks when work can start, answer it in the first reply or say an owner will confirm the date."]}
    return {"ok": True, "serious": False, "finding": ""}


# ------------------------------------------------------------------ printing

def _say(title: str) -> None:
    print(f"\n\033[1m{title}\033[0m")


def _show() -> None:
    """Print everything the fleet 'sent' since the last call, in the order it happened."""
    from . import config
    fresh = []
    for channel in ("instagram", "email", "telegram", "site"):
        entries = config.outbox(channel)
        fresh += [(e.get("at", 0), i, channel, e) for i, e in enumerate(entries[_shown.get(channel, 0):])]
        _shown[channel] = len(entries)
    for _, _, channel, e in sorted(fresh, key=lambda x: (x[0], x[1])):
        if channel == "telegram":
            where = "edit" if e["method"] == "editMessageText" else f"#{e.get('topic', '')}"
            text = e.get("text") or f"📎 {e.get('file')}"
            buttons = f"   [{' | '.join(e['buttons'])}]" if e.get("buttons") else ""
            print(f"  telegram {where}: " + text.replace("\n", "\n      ")[:700] + buttons)
        elif channel == "instagram":
            print(f"  INSTAGRAM REPLY → client: {e['text']}")
        elif channel == "email":
            files = f" (+ {', '.join(e['attachments'])})" if e.get("attachments") else ""
            print(f"  EMAIL SENT → {e['to']}: {e['subject']}{files}")
        else:
            print(f"  WEBSITE: {e.get('kind', 'post')} '{e.get('title', '')}' -> {e.get('url', '')}")


def _flush_replies() -> None:
    """Skip the human-like pause and send the Instagram replies that are waiting."""
    from . import app, store
    store.kv_set("ig_due", {k: 0 for k in store.kv_get("ig_due", {})})
    app.tick_replies()


def _dm(app, n: int, text: str) -> None:
    app.on_instagram({"sender_id": "ig-1001", "recipient_id": "ig-us", "text": text, "mid": f"m{n}",
                      "is_echo": False, "attachments": []})
    _flush_replies()
    _show()


def _owner(app, text: str, reply_to=None, update_id: int = 1) -> None:
    message = {"message_id": 9000 + update_id, "text": text, "from": {"id": 1, "first_name": "Owner"},
               "chat": {"id": os.environ["TELEGRAM_CHAT_ID"]}}
    if reply_to:
        message["reply_to_message"] = {"message_id": reply_to}
    app.on_update({"update_id": update_id, "message": message})
    _show()


def _tap(app, card: dict, action: str) -> None:
    app.on_update({"update_id": 50, "callback_query": {
        "id": "", "data": f"card:{card['id']}:{action}", "from": {"id": 1, "first_name": "Owner"},
        "message": {"chat": {"id": os.environ["TELEGRAM_CHAT_ID"]}}}})
    _show()


# ------------------------------------------------------------------ the story

def main(preset_id: str = "", keep: bool = False) -> int:
    folder = tempfile.mkdtemp(prefix="fleet-demo-")
    os.environ.update(FLEET_DATA=folder, FLEET_OFFLINE="1", FLEET_SYNC="1", TELEGRAM_CHAT_ID="-100",
                      TELEGRAM_ALLOWED_USERS="")
    if preset_id:
        os.environ["FLEET_PRESET"] = preset_id
    from . import app, config, digest, director, invoices, llm, preset, prospects, store, tracker
    llm.use_fake(fake)
    _shown.clear()
    try:
        p = preset.load()
        agency = config.agency()
        print(f"Preset: {p.name} ({p.id}) · agency: {agency['name']} · offline, scripted model, data in {folder}")

        _say("1. A stranger writes on Instagram. No enquiry word in it, so Claude reads it and the gate opens.")
        store.client_upsert(ig_id="ig-1001", handle="northwind.goods", name="Maya Chen", company="Northwind Goods")
        _dm(app, 1, "Hi, a friend recommended you. We're a small brand and could use some help. Do you take on new clients?")

        _say("2. She answers, and asks what it costs. The bot quotes from the price list; the tracker moves to 'quoted'.")
        _dm(app, 2, "It's for our new range, launching in about six weeks. What would that cost?")

        _say("3. She says yes. The bot replies, and a deposit invoice appears as a card. Nothing is emailed yet.")
        _dm(app, 3, "Yes, let's go ahead!")
        invoice_card = next(c for c in store.cards("open") if c["kind"] == "invoice")

        _say("4. The owner gives the assistant her email address in Telegram, then taps Send on the invoice card.")
        _owner(app, "Maya's email is maya@northwind.example", update_id=2)
        _tap(app, store.card(invoice_card["id"]), "send")

        _say("5. An enquiry arrives by email. A reply is drafted as a card; the director reads it and finds a gap.")
        app.on_email({"uid": 1, "from_name": "Sam Rivera", "from_addr": "sam@harbourlane.example",
                      "subject": "Help with our relaunch", "message_id": "<demo-1@harbourlane.example>",
                      "references": "", "attachments": [], "automated": False,
                      "body": "Hello, we are relaunching in the spring and need a partner for it. "
                              "Could you tell me what you would need from us, and how soon could you start?"})
        _show()
        email_card = next(c for c in store.cards("open") if c["kind"] == "email")

        _say("6. The owner replies to the card with a change. The assistant rewrites the card; the owner taps Send.")
        _owner(app, "add that we can start within two weeks", reply_to=email_card["tg_message_id"], update_id=3)
        _tap(app, store.card(email_card["id"]), "send")

        _say("7. A newsletter arrives. It is dropped on its headers, for free, and nobody is bothered.")
        print("  " + app.on_email({"uid": 2, "from_name": "Deals", "from_addr": "news@shop.example", "automated": True,
                                   "subject": "50% off this week", "body": "Unsubscribe", "message_id": "<n@x>"}))

        _say(f"8. The owner asks for the {p.document.lower()}. It is written only from what the client said; gaps become open questions.")
        _owner(app, "/brief northwind", update_id=4)

        _say("9. The owner forwards a brand to the prospector. (In production a headless agent researches it; here its draft is handed in directly.)")
        _owner(app, "/prospect @fernandfold saw them at the fair", update_id=5)
        queued = store.prospects("queued")[0]
        outcome = prospects.submit({
            "prospect_id": queued["id"], "name": "Fern & Fold", "handle": "fernandfold",
            "website": "https://fernandfold.example", "sector": next(iter(p.section("prospecting")["sectors"])),
            "source": "forwarded", "why": "A young brand with a launch coming and no partner for it yet.",
            "detail": "their autumn collection announced on the news page",
            "evidence": ["https://fernandfold.example/news"],
            "opener": ("Hi! I saw the autumn collection you announced on your news page, congratulations on getting it "
                       f"this far. I run {agency['name']} and we help brands at exactly this stage. Is outside help "
                       "for the launch on your list this season?")})
        print(f"  draft checked: {'passed' if outcome['ok'] else outcome['problems']}")
        _show()

        _say("10. The morning digest: feed items in, a few that matter out, each with why.")
        digest.run(items=[
            {"title": "A platform changed its rules for business listings", "link": "https://news.example/1", "summary": "New requirements from next month.", "source": "Trade News"},
            {"title": "Ten gift ideas", "link": "https://news.example/2", "summary": "Sponsored.", "source": "Trade News"},
            {"title": "How a small brand doubled its reach without ads", "link": "https://news.example/3", "summary": "A case study.", "source": "Industry Weekly"}])
        _show()

        _say("11. The director's daily review proposes a lesson. The owner taps Keep and it becomes a rule every agent follows.")
        director.daily()
        _show()
        lesson = next(c for c in store.cards("open") if c["kind"] == "lesson")
        _tap(app, lesson, "keep")

        _say("12. The marketing fleet: a blog post goes from draft, through review, to the website.")
        _marketing(p, agency)
        _show()

        _say("Where everything stands")
        print("  " + tracker.board().replace("\n", "\n  "))
        print("  " + invoices.book().replace("\n", "\n  "))
        print(f"  Rules kept: {[r['text'] for r in store.rules()]}")
        sent = {c: len(config.outbox(c)) for c in ("telegram", "instagram", "email")}
        print(f"\nThe fleet posted {sent['telegram']} Telegram messages, sent {sent['instagram']} Instagram replies by "
              f"itself and {sent['email']} emails after an owner tapped Send.\nNothing left this machine.")
        if keep:
            print(f"Demo data kept in {folder} (invoices/, briefs/, outbox/, fleet.db)")
        return 0
    finally:
        llm.use_fake(None)
        if not keep:
            shutil.rmtree(folder, ignore_errors=True)


def _marketing(p, agency) -> None:
    """Walk one blog job through its stages with the real state machine and validator."""
    try:
        from .marketing import publish, state
    except ImportError:
        print("  (the marketing package is not installed in this checkout)")
        return
    from . import config
    pillar = p.section("marketing")["pillar_pages"][0]
    job = state.new(slot=1, post_type=p.section("marketing")["post_types"][0]["id"])
    keyword = pillar["keyword"]
    intro = (f"Choosing a partner for {keyword} is easier when you know what to ask. This guide walks through the "
             "decisions in the order you will meet them, with the reasons behind each one. ")
    filler = ("Write down what the work has to achieve and who it is for before you ask anyone for a price. A clear "
              "goal makes every later decision quicker, and it lets two quotes be compared like for like. Ask what "
              "is included, what counts as a change, who signs off each stage and what happens if a date slips. ")
    body = "\n\n".join([
        intro + f"If you want the short version, our [{pillar['title'].lower()}]({agency['website']}/{pillar['slug']}) page covers what we do.",
        "## Start with what the work is for\n\n" + filler * 3,
        "## What to prepare before you ask for a quote\n\n" + filler * 3,
        "## How pricing usually works\n\n" + filler * 3,
        "## Questions to ask before you sign\n\n" + filler * 3
        + "Further reading: [Example guide](https://example.org/guide) and [Example checklist](https://example.org/checklist)."])
    post = (f"---\ntitle: How to choose {keyword}: a plain guide\nslug: how-to-choose-{pillar['slug']}\n"
            f"description: A plain guide to choosing {keyword}: what to prepare, what to ask, and how pricing works.\n"
            f"keyword: {keyword}\ntype: {p.section('marketing')['post_types'][0]['id']}\npillar: {pillar['slug']}\n---\n\n{body}\n")
    (config.data("marketing", "blog", job, "post.md")).write_text(post, encoding="utf-8")
    print(f"  blog writer: drafted {job}/post.md ({len(body.split())} words)")
    submitted = state.submit(job)
    print(f"  validator + submit: {submitted.get('stage') or submitted}"
          + (f" (warnings: {'; '.join(submitted['warnings'])})" if submitted.get("warnings") else ""))
    print(f"  blog reviewer: approve -> {state.verdict(job, 'approve', 'Facts and links checked.').get('stage')} (the post's hash is pinned)")
    code, reason = publish.run()
    print(f"  publisher: {reason}")
