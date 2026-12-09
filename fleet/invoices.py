"""Invoices: numbering, totals, the PDF, and the card that carries it.

An invoice is made from the agency's price list: each line is a service id and a quantity
(or a free line with its own description and unit price). Terms come from the preset
(deposit share, days to pay, tax) and can be overridden in agency.json.

The invoice is never emailed by this module. It becomes a card with the PDF attached and
a covering email; an owner reads it, edits it if needed and taps Send.
"""
from __future__ import annotations

import datetime as dt

from . import cards, config, documents, preset, store, telegram, tracker


def terms() -> dict:
    """The preset's invoice terms with the agency's own on top."""
    merged = dict(preset.load().section("invoice"))
    merged.update(config.agency().get("invoice") or {})
    return merged


def next_number() -> str:
    t = terms()
    return f"{t.get('prefix', 'INV-')}{int(t.get('start', 1)) + store.invoice_count():04d}"


def resolve(items: list) -> list:
    """[{service, qty}] or [{description, qty, unit_price}] -> full lines with amounts."""
    by_id = {s["id"]: s for s in preset.load().services}
    lines = []
    for item in items or []:
        qty = float(item.get("qty") or 1)
        service = by_id.get(item.get("service"))
        if service:
            description = item.get("description") or f"{service['name']} ({service['unit']})"
            unit_price = float(item.get("unit_price") or service["price"])
        elif item.get("description") and item.get("unit_price") is not None:
            description, unit_price = str(item["description"]), float(item["unit_price"])
        else:
            raise ValueError(f"invoice line needs a known service id or a description with a unit_price: {item}")
        lines.append({"description": description, "qty": qty, "unit_price": unit_price,
                      "amount": round(qty * unit_price, 2)})
    if not lines:
        raise ValueError("an invoice needs at least one line")
    return lines


def create(client_id: int, items: list, *, deposit: bool = False, notes: str = "", post: bool = True) -> dict:
    """Write an invoice, render it and (post=True) put its card in front of the owners."""
    client = store.client(client_id)
    if not client:
        raise ValueError(f"no client {client_id}")
    t, agency = terms(), config.agency()
    lines = resolve(items)
    subtotal = round(sum(line["amount"] for line in lines), 2)
    percent = float(t.get("deposit_percent", 50))
    due_now = round(subtotal * percent / 100, 2) if deposit else subtotal
    tax = round(due_now * float(t.get("tax_percent", 0)) / 100, 2)
    today = dt.date.today()
    inv = {"number": next_number(), "kind": "deposit" if deposit else "invoice", "items": lines,
           "subtotal": subtotal, "deposit_percent": percent, "due_now": due_now,
           "tax_label": t.get("tax_label", "Tax"), "tax_percent": float(t.get("tax_percent", 0)), "tax": tax,
           "total": round(due_now + tax, 2), "issued": today.isoformat(),
           "due": (today + dt.timedelta(days=int(t.get("terms_days", 14)))).isoformat(),
           "notes": notes or t.get("notes", "")}
    path = documents.write_invoice(inv, client, agency, config.data("invoices", inv["number"]))
    row = store.invoice_add(inv["number"], client_id, lines, subtotal, tax, inv["total"], kind=inv["kind"],
                            issued=inv["issued"], due=inv["due"], path=str(path), notes=inv["notes"])
    inv.update(id=row["id"], path=str(path))
    if post:
        inv["card"] = _card(inv, client, agency)
    return inv


def _card(inv: dict, client: dict, agency: dict) -> dict:
    first = (client.get("name") or "").split(" ")[0] or "there"
    total = documents.money(inv["total"], agency.get("currency_symbol", ""))
    what = "the deposit invoice" if inv["kind"] == "deposit" else "the invoice"
    body = "\n\n".join(x for x in (
        f"Hi {first},",
        f"Thank you for confirming. Please find {what} attached: {inv['number']}, {total}, due by {inv['due']}.",
        inv["notes"],
        agency.get("payment_details", ""),
        agency.get("email_signoff", agency.get("owner", "")),
    ) if x)
    warnings = []
    if not client.get("email"):
        warnings.append("No email address on file for this client: add one before sending.")
    if not (client.get("billing_name") or client.get("company")):
        warnings.append("No billing name on file: the invoice is made out to their display name.")
    return cards.post("invoice", client["id"], f"Invoice {inv['number']} · {total}", body, channel="email",
                      payload={"to": client.get("email", ""), "subject": f"Invoice {inv['number']} from {agency.get('name')}",
                               "attachments": [inv["path"]], "invoice": inv["number"]},
                      warnings=warnings)


def mark_paid(number: str) -> str:
    inv = store.invoice(number)
    if not inv:
        return f"No invoice {number}."
    store.invoice_update(inv["id"], status="paid")
    if inv["kind"] != "deposit":
        tracker.set_stage(inv["client_id"], "paid")
    client = store.client(inv["client_id"])
    line = f"💰 {inv['number']} marked as paid ({store.client_label(client)})."
    telegram.send(line, topic="clients")
    return line


def book() -> str:
    """The invoice book as text: one line per invoice."""
    symbol = config.agency().get("currency_symbol", "")
    rows = store.invoices()
    if not rows:
        return "No invoices yet."
    return "\n".join(f"{r['number']}  {r['issued']}  {documents.money(r['total'], symbol):>12}  {r['status']:6}  "
                     f"{store.client_label(store.client(r['client_id']))}" for r in rows)
