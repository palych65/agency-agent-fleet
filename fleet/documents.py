"""Renders the two documents the fleet produces: invoices and onboarding documents.

With reportlab installed they are PDFs. Without it they are written as self-contained
HTML files with the same content, so the demo and the tests need no dependency.
"""
from __future__ import annotations

import html
from pathlib import Path
from xml.sax.saxutils import escape


def have_pdf() -> bool:
    try:
        import reportlab  # noqa: F401
        return True
    except ImportError:
        return False


def _para(text: str) -> str:
    return escape(str(text or "")).replace("\n", "<br/>")


def money(amount: float, symbol: str) -> str:
    return f"{symbol}{amount:,.2f}"


# ------------------------------------------------------------------ invoice

def write_invoice(inv: dict, client: dict, agency: dict, base: Path) -> Path:
    """inv: number, issued, due, kind, items [{description, qty, unit_price, amount}],
    subtotal, deposit_percent, due_now, tax_label, tax_percent, tax, total, notes."""
    symbol = agency.get("currency_symbol", "")
    bill_to = "\n".join(x for x in (client.get("billing_name") or client.get("company") or client.get("name"),
                                    client.get("billing_address"), client.get("email")) if x)
    seller = "\n".join(x for x in (agency.get("name"), agency.get("address"), agency.get("website")) if x)
    rows = [[i["description"], f"{i['qty']:g}", money(i["unit_price"], symbol), money(i["amount"], symbol)]
            for i in inv["items"]]
    totals = [("Subtotal", money(inv["subtotal"], symbol))]
    if inv["kind"] == "deposit":
        totals.append((f"Deposit due now ({inv['deposit_percent']:g}%)", money(inv["due_now"], symbol)))
    if inv["tax"]:
        totals.append((f"{inv['tax_label']} ({inv['tax_percent']:g}%)", money(inv["tax"], symbol)))
    totals.append(("Total due", money(inv["total"], symbol)))
    footer = "\n\n".join(x for x in (inv.get("notes"), agency.get("payment_details")) if x)
    title = "Deposit invoice" if inv["kind"] == "deposit" else "Invoice"
    if have_pdf():
        return _invoice_pdf(inv, title, seller, bill_to, rows, totals, footer, base.with_suffix(".pdf"))
    return _invoice_html(inv, title, seller, bill_to, rows, totals, footer, base.with_suffix(".html"))


def _invoice_pdf(inv, title, seller, bill_to, rows, totals, footer, path: Path) -> Path:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    normal, heading = styles["Normal"], styles["Title"]
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=20 * mm, rightMargin=20 * mm,
                            topMargin=18 * mm, bottomMargin=18 * mm, title=f"{title} {inv['number']}")
    story = [Paragraph(f"{title} {escape(inv['number'])}", heading), Spacer(1, 6 * mm)]
    head = Table([[Paragraph(f"<b>From</b><br/>{_para(seller)}", normal),
                   Paragraph(f"<b>Bill to</b><br/>{_para(bill_to)}", normal),
                   Paragraph(f"<b>Issued</b> {inv['issued']}<br/><b>Due</b> {inv['due']}", normal)]],
                 colWidths=[60 * mm, 60 * mm, 50 * mm])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story += [head, Spacer(1, 8 * mm)]
    table = Table([["Description", "Qty", "Unit price", "Amount"]]
                  + [[Paragraph(_para(r[0]), normal)] + r[1:] for r in rows],
                  colWidths=[95 * mm, 15 * mm, 30 * mm, 30 * mm], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0f0f0")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"), ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#cccccc")),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story += [table, Spacer(1, 4 * mm)]
    sums = Table([[label, value] for label, value in totals], colWidths=[140 * mm, 30 * mm])
    sums.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT"),
                              ("FONTNAME", (0, len(totals) - 1), (-1, len(totals) - 1), "Helvetica-Bold")]))
    story += [sums, Spacer(1, 10 * mm)]
    if footer:
        story.append(Paragraph(_para(footer), normal))
    doc.build(story)
    return path


def _invoice_html(inv, title, seller, bill_to, rows, totals, footer, path: Path) -> Path:
    e = html.escape
    body = [f"<h1>{e(title)} {e(inv['number'])}</h1>",
            f"<p><b>From</b><br>{e(seller).replace(chr(10), '<br>')}</p>",
            f"<p><b>Bill to</b><br>{e(bill_to).replace(chr(10), '<br>')}</p>",
            f"<p><b>Issued</b> {e(inv['issued'])} &nbsp; <b>Due</b> {e(inv['due'])}</p>",
            "<table><tr><th>Description</th><th>Qty</th><th>Unit price</th><th>Amount</th></tr>"]
    body += ["<tr>" + "".join(f"<td>{e(str(c))}</td>" for c in row) + "</tr>" for row in rows]
    body.append("</table>")
    body += [f"<p class='sum'>{e(label)}: <b>{e(value)}</b></p>" for label, value in totals]
    if footer:
        body.append(f"<p>{e(footer).replace(chr(10), '<br>')}</p>")
    path.write_text(_page(f"{title} {inv['number']}", "\n".join(body)), encoding="utf-8")
    return path


# ------------------------------------------------------------------ onboarding document

def write_document(title: str, subtitle: str, sections: list, base: Path) -> Path:
    """sections: [(heading, text)]. Lines starting with '- ' or '1. ' are kept as list lines."""
    if have_pdf():
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

        styles = getSampleStyleSheet()
        path = base.with_suffix(".pdf")
        doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=22 * mm, rightMargin=22 * mm,
                                topMargin=20 * mm, bottomMargin=20 * mm, title=title)
        story = [Paragraph(escape(title), styles["Title"]), Paragraph(escape(subtitle), styles["Normal"]),
                 Spacer(1, 8 * mm)]
        for heading, text in sections:
            story += [Paragraph(escape(heading), styles["Heading2"]), Paragraph(_para(text), styles["Normal"]),
                      Spacer(1, 4 * mm)]
        doc.build(story)
        return path
    e = html.escape
    body = [f"<h1>{e(title)}</h1>", f"<p>{e(subtitle)}</p>"]
    for heading, text in sections:
        body += [f"<h2>{e(heading)}</h2>", f"<p>{e(text).replace(chr(10), '<br>')}</p>"]
    path = base.with_suffix(".html")
    path.write_text(_page(title, "\n".join(body)), encoding="utf-8")
    return path


def _page(title: str, body: str) -> str:
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title><style>"
            "body{font:15px/1.5 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;max-width:760px;margin:40px auto;"
            "padding:0 20px;color:#111}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ccc;"
            "padding:6px 8px;text-align:left}.sum{text-align:right;margin:4px 0}</style></head><body>"
            f"{body}</body></html>")
