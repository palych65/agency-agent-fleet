"""The onboarding document: the brief every job starts from.

What it is called and what it contains comes from the preset: a creative brief for a
production studio, a product spec for an app agency, a design brief, a campaign plan, a
website brief. The sections are the preset's; the content is written only from what the
client actually said and sent. Anything not known goes under "Open questions" instead of
being guessed.

Like every client-facing document it becomes a card first: the owner reads it, edits it
and taps Send.
"""
from __future__ import annotations

import datetime as dt
import re

from . import cards, config, documents, llm, preset, replier, store


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "client").lower()).strip("-")[:40] or "client"


def build(client_id: int, notes: str = "", post: bool = True) -> dict:
    """Write the document for a client. Returns {"document", "path", "markdown", "sections",
    "open_questions", "card"}."""
    client = store.client(client_id)
    if not client:
        raise ValueError(f"no client {client_id}")
    p = preset.load()
    agency = config.agency()
    onboarding = p.section("onboarding")
    sections = onboarding.get("sections") or []
    name = p.document
    spec = "\n".join(f'- "{s["id"]}" ({s["title"]}): {s["ask"]}' for s in sections)
    system = (
        replier.base_prompt() + "\n\n" + replier.client_file(client) + "\n\n"
        f"<how_to_write_it>\n{p.text('onboarding.md')}\n</how_to_write_it>\n\n"
        f"Write the {name} for this client from the conversation below and nothing else. Sections:\n{spec}\n\n"
        "Never fill a gap with a guess: if the client has not said it, leave it out of the section and add a "
        "question to open_questions. Plain text in each section; use lines starting with '- ' or '1. ' for lists.\n"
        'Answer with JSON only: {"title": "short title for this job", "sections": {"<section id>": "text", ...}, '
        '"open_questions": ["...", "..."]}'
    )
    user = "Everything the client has said and sent:\n\n" + (store.transcript(client_id, limit=80) or "(nothing yet)")
    if notes:
        user += f"\n\nNotes from the owner for this document:\n{notes}"
    answer = llm.complete(system, user, task="brief", as_json=True)
    written = answer.get("sections") if isinstance(answer.get("sections"), dict) else {}
    questions = [str(q).strip() for q in answer.get("open_questions") or [] if str(q).strip()]
    title = str(answer.get("title") or "").strip() or f"{name} for {store.client_label(client)}"

    blocks = [(s["title"], str(written.get(s["id"]) or "To be confirmed.").strip()) for s in sections]
    if questions:
        blocks.append(("Open questions", "\n".join(f"{i}. {q}" for i, q in enumerate(questions, 1))))
    today = dt.date.today()
    subtitle = f"{name} · {store.client_label(client)} · {agency.get('name')} · {today:%d %B %Y}"
    base = config.data("briefs", f"{_slug(store.client_label(client))}-{today.isoformat()}")
    markdown = f"# {title}\n\n{subtitle}\n\n" + "\n\n".join(f"## {h}\n\n{t}" for h, t in blocks) + "\n"
    base.with_suffix(".md").write_text(markdown, encoding="utf-8")
    path = documents.write_document(title, subtitle, blocks, base)
    result = {"document": name, "title": title, "path": str(path), "markdown": markdown,
              "sections": dict(blocks), "open_questions": questions}
    if post:
        result["card"] = _card(result, client, agency, name)
    return result


def _card(doc: dict, client: dict, agency: dict, name: str) -> dict:
    first = (client.get("name") or "").split(" ")[0] or "there"
    ask = ("There are a few open questions at the end; once you have answered those and are happy with the "
           "rest, reply to approve it and we will get going."
           if doc["open_questions"] else "Have a read and reply to approve it, or tell me what to change.")
    body = "\n\n".join((f"Hi {first},", f"Here is the {name.lower()} for your project, attached. {ask}",
                        agency.get("email_signoff", agency.get("owner", ""))))
    warnings = [f"{len(doc['open_questions'])} open question(s) for the client at the end of the document."] \
        if doc["open_questions"] else []
    if not client.get("email"):
        warnings.append("No email address on file for this client: add one before sending.")
    return cards.post("brief", client["id"], doc["title"], body, channel="email",
                      payload={"to": client.get("email", ""), "subject": f"{name}: {doc['title']}",
                               "attachments": [doc["path"]]}, warnings=warnings)
