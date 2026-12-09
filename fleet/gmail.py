"""The mailbox, over IMAP and SMTP with an app password.

Works with Gmail out of the box (GMAIL_ADDRESS + GMAIL_APP_PASSWORD) and with any other
mailbox that speaks IMAP and SMTP (IMAP_HOST / SMTP_HOST). Reading never changes the
mailbox: messages are fetched with BODY.PEEK, so they stay unread for the owner.

    fetch_new(since_uid)  new messages in the inbox, oldest first
    send(...)             one email, as a reply in the same thread when references are given
"""
from __future__ import annotations

import email
import email.policy
import email.utils
import html
import imaplib
import logging
import re
import smtplib
from email.message import EmailMessage
from pathlib import Path

from . import config

TIMEOUT = 30
BODY_LIMIT = 12000


def _address() -> str:
    return config.env("GMAIL_ADDRESS").lower()


def _password() -> str:
    return config.env("GMAIL_APP_PASSWORD").replace(" ", "")


def reading() -> bool:
    """Can the inbox be read? (Yes in a dry run: reading changes nothing.)"""
    return bool(_address() and _password()) and not config.offline()


def live() -> bool:
    """Can email be sent? (Not in a dry run.)"""
    return bool(_address() and _password()) and not config.dry_run()


def own_addresses() -> set:
    extra = {a.strip().lower() for a in config.env("OWN_ADDRESSES").split(",") if a.strip()}
    return extra | ({_address()} if _address() else set())


def _imap():
    conn = imaplib.IMAP4_SSL(config.env("IMAP_HOST", "imap.gmail.com"), 993, timeout=TIMEOUT)
    conn.login(_address(), _password())
    return conn


def _text_body(msg) -> str:
    """The readable text of a message: its plain part, else its HTML with the tags removed."""
    part = msg.get_body(preferencelist=("plain",))
    if part is not None:
        text = part.get_content()
    else:
        part = msg.get_body(preferencelist=("html",))
        text = part.get_content() if part is not None else ""
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
        text = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"[ \t]+", " ", text).replace("\r", "")
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:BODY_LIMIT]


def _parse(uid: int, raw: bytes) -> dict:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = email.utils.parseaddr(str(msg.get("From", "")))
    return {
        "uid": uid, "from_name": name, "from_addr": addr.lower(),
        "to": str(msg.get("To", "")), "cc": str(msg.get("Cc", "")),
        "subject": str(msg.get("Subject", "")).strip(),
        "message_id": str(msg.get("Message-ID", "")).strip(),
        "references": str(msg.get("References", "")).strip(),
        "date": str(msg.get("Date", "")),
        "automated": bool(msg.get("List-Unsubscribe") or msg.get("Auto-Submitted", "no").lower() != "no"
                          or str(msg.get("Precedence", "")).lower() in ("bulk", "list", "junk")),
        "attachments": [p.get_filename() for p in msg.iter_attachments() if p.get_filename()],
        "body": _text_body(msg),
    }


def max_uid() -> int:
    """The newest message's UID, so a first start does not answer years of old mail."""
    conn = _imap()
    try:
        conn.select("INBOX", readonly=True)
        _, data = conn.uid("search", None, "ALL")
        uids = data[0].split() if data and data[0] else []
        return int(uids[-1]) if uids else 0
    finally:
        conn.logout()


def fetch_new(since_uid: int, limit: int = 15) -> list:
    """Inbox messages with a UID above since_uid, oldest first, the owner's own mail left out."""
    conn = _imap()
    try:
        conn.select("INBOX", readonly=True)
        _, data = conn.uid("search", None, f"UID {int(since_uid) + 1}:*")
        uids = [int(u) for u in (data[0].split() if data and data[0] else []) if int(u) > since_uid]
        out = []
        for uid in sorted(uids)[:limit]:
            _, parts = conn.uid("fetch", str(uid), "(BODY.PEEK[])")
            raw = next((p[1] for p in parts or [] if isinstance(p, tuple)), None)
            if raw:
                parsed = _parse(uid, raw)
                if parsed["from_addr"] not in own_addresses():
                    out.append(parsed)
                else:
                    out.append({"uid": uid, "skip": True})
        return out
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def send(to_addr: str, subject: str, body: str, *, to_name: str = "", in_reply_to: str = "",
         references: str = "", attachments=()) -> tuple:
    """Send one email. Returns (ok, error). With in_reply_to it lands in the same thread."""
    if not to_addr or "@" not in to_addr:
        return False, "no recipient address"
    if not live():
        config.record("email", {"to": to_addr, "subject": subject, "body": body,
                                "attachments": [Path(a).name for a in attachments]})
        return True, ""
    msg = EmailMessage()
    sender_name = config.agency().get("name", "")
    msg["From"] = email.utils.formataddr((sender_name, _address()))
    msg["To"] = email.utils.formataddr((to_name, to_addr))
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=_address().split("@")[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = f"{references} {in_reply_to}".strip()
    msg.set_content(body)
    for path in attachments:
        path = Path(path)
        kind = "pdf" if path.suffix.lower() == ".pdf" else "octet-stream"
        msg.add_attachment(path.read_bytes(), maintype="application", subtype=kind, filename=path.name)
    try:
        with smtplib.SMTP(config.env("SMTP_HOST", "smtp.gmail.com"), 587, timeout=TIMEOUT) as smtp:
            smtp.starttls()
            smtp.login(_address(), _password())
            smtp.send_message(msg)
    except Exception as e:
        logging.error("email to %s failed: %s", to_addr, e)
        return False, f"email not sent: {e}"
    return True, ""


def status() -> tuple:
    """(ok, message): can the mailbox be opened?"""
    if not (_address() and _password()):
        return False, "GMAIL_ADDRESS / GMAIL_APP_PASSWORD are not set"
    try:
        conn = _imap()
        conn.logout()
        return True, _address()
    except Exception as e:
        return False, f"IMAP login failed: {e}"
