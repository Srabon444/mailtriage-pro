import hashlib
import imaplib
import re
import smtplib
import ssl
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime

from .config import Settings
from .db import now
from .text import body_text, clean, one_line

TIMEOUT = 30
BATCH = 50
NO_REPLY_SENDER = re.compile(
    r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster|bounces?|notifications?)([+.-].*)?$", re.I
)
ADDRESS = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
MESSAGE_ID = re.compile(r"^<[\x21-\x7e]{1,248}>$")
AUTH_PASS = re.compile(
    r"\b(?:dmarc|dkim|spf)=pass\b[^;]*?\b(?:header\.from|header\.d|header\.i|smtp\.mailfrom)=([^\s;]+)", re.I
)


@dataclass(frozen=True)
class Inbound:
    message_id: str
    from_addr: str
    from_name: str
    reply_to: str | None
    subject: str
    body: str
    in_reply_to: str | None
    received_at: str
    skip_reason: str | None
    hold_reason: str | None


def _context() -> ssl.SSLContext:
    return ssl.create_default_context()


@contextmanager
def imap(settings: Settings) -> Iterator[imaplib.IMAP4]:
    if settings.mail_tls == "ssl":
        conn = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, ssl_context=_context(), timeout=TIMEOUT)
    else:
        conn = imaplib.IMAP4(settings.imap_host, settings.imap_port, timeout=TIMEOUT)
        if settings.mail_tls == "starttls":
            conn.starttls(ssl_context=_context())
    try:
        conn.login(settings.mail_user, settings.mail_password)
        conn.select("INBOX", readonly=True)
        yield conn
    finally:
        with suppress(imaplib.IMAP4.error, OSError):
            conn.logout()


def fetch_new(
    conn: imaplib.IMAP4, known_uidvalidity: int | None, last_uid: int
) -> tuple[int, int, list[tuple[int, bytes]]]:
    uidvalidity = int(conn.response("UIDVALIDITY")[1][0])
    if uidvalidity != known_uidvalidity:
        last_uid = 0
    status, data = conn.uid("SEARCH", None, f"UID {last_uid + 1}:*")
    if status != "OK":
        raise imaplib.IMAP4.error(f"UID SEARCH failed: {status}")
    uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > last_uid)[:BATCH]
    messages = []
    for uid in uids:
        status, parts = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
        raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
        if status != "OK" or raw is None:
            raise imaplib.IMAP4.error(f"FETCH of UID {uid} failed: {status}")
        messages.append((uid, raw))
    return uidvalidity, last_uid, messages


def _domain(address: str) -> str:
    return address.rsplit("@", 1)[-1].lower()


def _skip_reason(msg: EmailMessage, sender: str, own_address: str) -> str | None:
    if msg.get("Auto-Submitted", "no").strip().lower() != "no":
        return "auto-submitted message"
    if msg.get("Precedence", "").strip().lower() in {"bulk", "list", "junk"}:
        return "bulk or list mail"
    if msg.get("List-Id") or msg.get("List-Unsubscribe"):
        return "mailing list"
    if msg.get("X-Autoreply") or msg.get("X-Autorespond"):
        return "auto-reply"
    if msg.get("Return-Path", "").strip() == "<>":
        return "bounce"
    if msg.get_content_type() == "multipart/report":
        return "delivery report"
    if NO_REPLY_SENDER.match(sender.split("@", 1)[0]):
        return "no-reply sender"
    if sender == own_address:
        return "sent by our own address"
    return None


def _aligned(a: str, b: str) -> bool:
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def _authenticated(msg: EmailMessage, sender: str) -> bool:
    results = msg.get_all("Authentication-Results") or []
    domains = AUTH_PASS.findall(str(results[0])) if results else []
    return any(_aligned(_domain(d.strip('<>"')), _domain(sender)) for d in domains)


def parse(raw: bytes, own_address: str, require_auth: bool) -> Inbound:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    senders = [a for _, a in getaddresses([str(v) for v in msg.get_all("From") or []]) if a]
    names = [n for n, _ in getaddresses([str(v) for v in msg.get_all("From") or []])]
    sender = senders[0].lower() if len(senders) == 1 else ""
    message_id = one_line(str(msg.get("Message-ID") or ""), 1000)
    if not MESSAGE_ID.match(message_id):
        message_id = "<" + hashlib.sha256(raw).hexdigest() + "@mailtriage.local>"
    try:
        sent_at = parsedate_to_datetime(str(msg.get("Date")))
        sent_at = sent_at if sent_at.tzinfo else sent_at.replace(tzinfo=UTC)
        received = sent_at.astimezone(UTC).isoformat(timespec="seconds")
    except (TypeError, ValueError, IndexError):
        received = now()
    reply_to = [a.lower() for _, a in getaddresses([str(v) for v in msg.get_all("Reply-To") or []]) if a]
    body = clean(body_text(msg))

    skip = None if ADDRESS.match(sender) else "missing or multiple From addresses"
    skip = skip or _skip_reason(msg, sender, own_address)
    hold = None
    if require_auth and not _authenticated(msg, sender):
        hold = "sender not authenticated (no SPF, DKIM or DMARC pass aligned with the From domain)"
    elif reply_to and (len(reply_to) > 1 or _domain(reply_to[0]) != _domain(sender)):
        hold = "Reply-To points to a different domain"
    elif not body:
        hold = "empty body"

    return Inbound(
        message_id=message_id,
        from_addr=sender or one_line(str(msg.get("From") or ""), 200),
        from_name=one_line(names[0] if names else "", 100),
        reply_to=reply_to[0] if reply_to else None,
        subject=one_line(str(msg.get("Subject") or ""), 300),
        body=body,
        in_reply_to=one_line(str(msg.get("In-Reply-To") or ""), 250) or None,
        received_at=received,
        skip_reason=skip,
        hold_reason=hold,
    )


def send(settings: Settings, message: EmailMessage) -> None:
    if settings.mail_tls == "ssl":
        client = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=TIMEOUT, context=_context())
    else:
        client = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=TIMEOUT)
    with client:
        client.ehlo()
        if settings.mail_tls == "starttls":
            client.starttls(context=_context())
            client.ehlo()
        if settings.mail_password and client.has_extn("auth"):
            client.login(settings.mail_user, settings.mail_password)
        client.send_message(message)
