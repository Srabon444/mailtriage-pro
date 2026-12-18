from datetime import UTC, datetime

import pytest

from mailtriage import db, mailer, worker
from mailtriage.replies import followup_note, safe_name

from .conftest import make_email


def handle(conn, settings, rules, triage, message):
    with db.tx(conn):
        worker.ingest(conn, settings, bytes(message), 1, 1)
    for email in conn.execute("SELECT * FROM emails WHERE status = 'new'").fetchall():
        worker.process(conn, settings, rules, triage, email)
    return conn.execute("SELECT * FROM emails ORDER BY id DESC LIMIT 1").fetchone()


def test_clear_email_gets_reply_with_document(conn, settings, rules, triage, outbox):
    email = handle(conn, settings, rules, triage, make_email())
    assert (email["status"], email["category"]) == ("auto_replied", "statement_request")
    [sent] = outbox
    assert sent["To"] == "rahim@example.com"
    assert sent["Auto-Submitted"] == "auto-replied"
    assert sent["In-Reply-To"] == email["message_id"]
    assert [p.get_filename() for p in sent.iter_attachments()] == ["statement-request-form.pdf"]
    assert "Dear Rahim Uddin" in sent.get_body(("plain",)).get_content()
    reply = conn.execute("SELECT * FROM replies").fetchone()
    assert (reply["status"], reply["sent_message_id"]) == ("sent", sent["Message-ID"])


def test_same_message_twice_is_stored_once(conn, settings, rules, triage, outbox):
    message = make_email()
    handle(conn, settings, rules, triage, message)
    handle(conn, settings, rules, triage, message)
    assert conn.execute("SELECT count(*) FROM emails").fetchone()[0] == 1
    assert len(outbox) == 1


def test_card_number_never_reaches_the_database(conn, settings, rules, triage, outbox):
    handle(conn, settings, rules, triage, make_email("I lost my card 4111 1111 1111 1111, block my card", "card"))
    dump = "\n".join(conn.iterdump())
    assert "4111 1111 1111 1111" not in dump and "**** 1111" in dump


def test_complaint_is_acknowledged_and_queued(conn, settings, rules, triage, outbox):
    email = handle(
        conn, settings, rules, triage, make_email("This is unacceptable, I want to file a complaint.", "Bad")
    )
    assert (email["status"], email["human"], email["predicted"]) == ("needs_review", 1, "complaint")
    assert conn.execute("SELECT kind FROM replies").fetchone()["kind"] == "ack"
    assert len(outbox) == 1


def test_second_email_from_same_sender_is_throttled(conn, settings, rules, triage, outbox):
    handle(conn, settings, rules, triage, make_email())
    email = handle(conn, settings, rules, triage, make_email("I want to open a new account, documents needed?", "acct"))
    assert email["status"] == "needs_review"
    assert "already got an automatic reply" in email["reason"]
    assert len(outbox) == 1


def test_bounce_is_skipped_and_never_answered(conn, settings, rules, triage, outbox):
    email = handle(conn, settings, rules, triage, make_email(sender="mailer-daemon@example.com"))
    assert (email["status"], email["reason"]) == ("skipped", "no-reply sender")
    assert outbox == []


def test_answer_to_our_own_reply_is_held(conn, settings, rules, triage, outbox):
    handle(conn, settings, rules, triage, make_email())
    follow = make_email("Thanks! statement statement", "Re: Statement", "Other <other@example.com>")
    follow["In-Reply-To"] = outbox[0]["Message-ID"]
    email = handle(conn, settings, rules, triage, follow)
    assert (email["status"], email["reason"]) == ("needs_review", "answer to one of our replies")


def test_send_failure_goes_to_review(conn, settings, rules, triage, monkeypatch):
    def broken(settings, message):
        raise OSError("connection refused")

    monkeypatch.setattr(mailer, "send", broken)
    email = handle(conn, settings, rules, triage, make_email())
    assert (email["status"], email["reason"]) == ("needs_review", "automatic reply failed")
    assert conn.execute("SELECT status FROM replies").fetchone()["status"] == "failed"


def test_crash_mid_send_is_never_resent(conn, settings, rules, triage, monkeypatch):
    def crash(settings, message):
        raise KeyboardInterrupt

    monkeypatch.setattr(mailer, "send", crash)
    with pytest.raises(KeyboardInterrupt):
        handle(conn, settings, rules, triage, make_email())
    worker.recover(conn)
    email = conn.execute("SELECT * FROM emails").fetchone()
    assert (email["status"], email["reason"]) == ("needs_review", worker.INTERRUPTED)
    assert conn.execute("SELECT status FROM replies").fetchone()["status"] == "unknown"


def test_poison_email_stops_after_three_attempts(conn, settings, rules, triage, outbox, monkeypatch):
    def boom(text, use_arbiter=True):
        raise ValueError("bad 4111111111111111")

    monkeypatch.setattr(triage, "classify", boom)
    with db.tx(conn):
        worker.ingest(conn, settings, bytes(make_email()), 1, 1)
    for _ in range(3):
        worker.process_pending(conn, settings, rules, triage)
    email = conn.execute("SELECT * FROM emails").fetchone()
    assert (email["status"], email["attempts"]) == ("needs_review", 3)
    assert "4111111111111111" not in email["error"]


def test_unparseable_bytes_still_get_a_row(conn, settings, monkeypatch):
    def explode(*args):
        raise ValueError("cannot parse")

    monkeypatch.setattr(mailer, "parse", explode)
    with db.tx(conn):
        worker.ingest(conn, settings, b"\x00garbage", 1, 1)
    email = conn.execute("SELECT * FROM emails").fetchone()
    assert (email["status"], email["subject"]) == ("needs_review", "(unreadable message)")


def test_transition_is_compare_and_swap(conn, settings, rules, triage, outbox):
    email = handle(conn, settings, rules, triage, make_email("hello there", "hi"))
    assert db.transition(conn, email["id"], "needs_review", "resolved")
    assert not db.transition(conn, email["id"], "needs_review", "dismissed")


def test_reply_name_is_sanitised():
    assert safe_name("Rahim Uddin") == "Rahim Uddin"
    assert safe_name("Md. Karim") == "Md. Karim"
    assert safe_name("আয়েশা সিদ্দিকা") == "আয়েশা সিদ্দিকা"
    assert safe_name("Visit evil.com now") == "Customer"
    assert safe_name("Call +8801711") == "Customer"
    assert safe_name("") == "Customer"


def test_followup_note_outside_office_hours(rules):
    friday = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)
    assert "Sunday, 20 December" in followup_note(rules.org, friday)
    sunday_noon = datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
    assert followup_note(rules.org, sunday_noon) == ""
    victory_day = datetime(2026, 12, 16, 6, 0, tzinfo=UTC)
    assert "Thursday, 17 December" in followup_note(rules.org, victory_day)


def test_failed_answer_can_be_sent_again(conn, settings, rules, triage, outbox, monkeypatch):
    def broken(settings, message):
        raise OSError("connection refused")

    with monkeypatch.context() as patch:
        patch.setattr(mailer, "send", broken)
        email = handle(conn, settings, rules, triage, make_email())
    assert db.transition(conn, email["id"], "needs_review", "replying")
    worker.send_reply(conn, settings, rules, email, "statement_request", "answer", "reviewer")
    assert len(outbox) == 1
    assert [tuple(r) for r in conn.execute("SELECT status, sent_by FROM replies")] == [("sent", "reviewer")]


def test_unexpected_error_while_replying_goes_to_review(conn, settings, rules, triage, outbox, monkeypatch):
    def missing(*args):
        raise FileNotFoundError("statement-request-form.pdf")

    monkeypatch.setattr(worker, "build_reply", missing)
    with db.tx(conn):
        worker.ingest(conn, settings, bytes(make_email()), 1, 1)
    worker.process_pending(conn, settings, rules, triage)
    email = conn.execute("SELECT * FROM emails").fetchone()
    assert (email["status"], email["attempts"]) == ("needs_review", 1)
    assert outbox == []


def test_complaint_below_signature_still_goes_to_a_person(conn, settings, rules, triage, outbox):
    body = "Please send me my bank statement.\n--\nAlso your staff was rude and this is unacceptable."
    email = handle(conn, settings, rules, triage, make_email(body=body))
    assert (email["status"], email["predicted"], email["human"]) == ("needs_review", "complaint", 1)
    assert "rude" in email["body"]
