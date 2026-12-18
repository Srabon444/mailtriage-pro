import imaplib
import smtplib
import uuid
from dataclasses import replace
from email import message_from_bytes, policy

import pytest

from mailtriage import worker

from .conftest import make_email

pytestmark = pytest.mark.e2e

HOST, IMAP_PORT, SMTP_PORT = "localhost", 3143, 3025


def mailbox(address):
    box = imaplib.IMAP4(HOST, IMAP_PORT)
    box.login(address, address)
    box.select("INBOX")
    return box


def test_customer_receives_reply_with_form_over_real_mail_server(conn, settings, rules, triage):
    run = uuid.uuid4().hex[:8]
    support, customer = f"support-{run}@demo.bank", f"rahim-{run}@example.com"
    live = replace(
        settings,
        imap_host=HOST,
        imap_port=IMAP_PORT,
        smtp_host=HOST,
        smtp_port=SMTP_PORT,
        mail_address=support,
        mail_user=support,
        mail_password=support,
    )
    question = make_email(sender=f"Rahim Uddin <{customer}>")
    question.replace_header("To", support)
    with smtplib.SMTP(HOST, SMTP_PORT) as client:
        client.send_message(question)

    worker.poll_once(conn, live, rules, triage)

    row = conn.execute("SELECT status, category FROM emails").fetchone()
    assert (row["status"], row["category"]) == ("auto_replied", "statement_request")
    box = mailbox(customer)
    _, found = box.search(None, "ALL")
    _, parts = box.fetch(found[0].split()[-1], "(RFC822)")
    reply = message_from_bytes(parts[0][1], policy=policy.default)
    assert reply["In-Reply-To"] == question["Message-ID"]
    assert reply["Auto-Submitted"] == "auto-replied"
    assert [a.get_filename() for a in reply.iter_attachments()] == ["statement-request-form.pdf"]

    worker.poll_once(conn, live, rules, triage)
    assert conn.execute("SELECT count(*) FROM replies").fetchone()[0] == 1
