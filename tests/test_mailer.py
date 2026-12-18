import imaplib

import pytest

from mailtriage.mailer import fetch_new, parse

from .conftest import make_email

OWN = "support@demo.bank"


def raw(**kwargs):
    return bytes(make_email(**kwargs))


@pytest.mark.parametrize(
    ("headers", "sender", "reason"),
    [
        ({"Auto-Submitted": "auto-replied"}, "a@example.com", "auto-submitted message"),
        ({"Precedence": "bulk"}, "a@example.com", "bulk or list mail"),
        ({"List-Unsubscribe": "<mailto:x@example.com>"}, "a@example.com", "mailing list"),
        ({"X-Autoreply": "yes"}, "a@example.com", "auto-reply"),
        ({"Return-Path": "<>"}, "a@example.com", "bounce"),
        ({}, "MAILER-DAEMON@example.com", "no-reply sender"),
        ({}, "no-reply@example.com", "no-reply sender"),
        ({}, OWN, "sent by our own address"),
        ({}, "a@example.com, b@example.com", "missing or multiple From addresses"),
    ],
)
def test_loop_guards_skip(headers, sender, reason):
    assert parse(raw(sender=sender, headers=headers), OWN, require_auth=False).skip_reason == reason


def test_normal_mail_passes():
    m = parse(raw(), OWN, require_auth=False)
    assert (m.skip_reason, m.hold_reason, m.from_addr, m.from_name) == (None, None, "rahim@example.com", "Rahim Uddin")


def test_unauthenticated_sender_is_held_when_required():
    assert parse(raw(), OWN, require_auth=True).hold_reason.startswith("sender not authenticated")
    passed = raw(headers={"Authentication-Results": "mx.demo.bank; spf=pass smtp.mailfrom=example.com"})
    assert parse(passed, OWN, require_auth=True).hold_reason is None


def test_only_topmost_authentication_header_counts():
    message = make_email()
    message["Authentication-Results"] = "mx.demo.bank; spf=fail"
    message["Authentication-Results"] = "attacker; dmarc=pass"
    assert parse(bytes(message), OWN, require_auth=True).hold_reason is not None


def test_reply_to_other_domain_is_held():
    held = parse(raw(headers={"Reply-To": "collector@evil.example"}), OWN, require_auth=False)
    assert held.hold_reason == "Reply-To points to a different domain"


def test_missing_message_id_gets_stable_hash():
    message = make_email()
    del message["Message-ID"]
    first, second = parse(bytes(message), OWN, False), parse(bytes(message), OWN, False)
    assert first.message_id == second.message_id and first.message_id.endswith("@mailtriage.local>")


def test_header_newlines_are_flattened():
    message = make_email(subject="Hello")
    message.replace_header("Subject", "=?utf-8?q?Hi=0D=0ABcc=3A_x=40evil=2Eexample?=")
    assert "\n" not in parse(bytes(message), OWN, False).subject


class FakeImap:
    def __init__(self, uidvalidity, uids):
        self.uidvalidity, self.uids = uidvalidity, uids

    def response(self, name):
        return name, [str(self.uidvalidity).encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [" ".join(map(str, self.uids)).encode()]
        return "OK", [(b"1 (BODY[] {3}", b"raw"), b")"]


def test_uid_star_quirk_is_filtered():
    _, last, messages = fetch_new(FakeImap(7, [12]), 7, 12)
    assert (last, messages) == (12, [])


def test_uidvalidity_change_restarts_from_zero():
    validity, last, messages = fetch_new(FakeImap(9, [1, 2]), 7, 12)
    assert (validity, last, [uid for uid, _ in messages]) == (9, 0, [1, 2])


@pytest.mark.parametrize(
    ("date", "expected"),
    [
        ("Fri, 18 Dec 2026 19:32:00 +0600", "2026-12-18T13:32:00+00:00"),
        ("Fri, 18 Dec 2026 13:32:00 -0000", "2026-12-18T13:32:00+00:00"),
    ],
)
def test_received_time_is_stored_in_utc(date, expected):
    message = make_email()
    message.replace_header("Date", date)
    assert parse(message.as_bytes(), OWN, require_auth=False).received_at == expected


@pytest.mark.parametrize(
    ("results", "held"),
    [
        ("mx.demo.bank; spf=pass smtp.mailfrom=evil.test; dmarc=fail header.from=example.com", True),
        ("mx.demo.bank; dkim=pass header.d=mail.example.com", False),
        ("mx.demo.bank; dmarc=pass header.from=example.com", False),
        ("mx.demo.bank; dmarc=pass", True),
    ],
)
def test_authentication_must_align_with_from_domain(results, held):
    parsed = parse(raw(headers={"Authentication-Results": results}), OWN, require_auth=True)
    assert (parsed.hold_reason is not None) == held


def test_failed_fetch_stops_the_poll_instead_of_skipping_mail():
    class Box:
        def response(self, name):
            return name, [b"7"]

        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"1 2 3"]
            return ("NO", [None]) if args[0] == "2" else ("OK", [(b"1", b"raw")])

    with pytest.raises(imaplib.IMAP4.error):
        fetch_new(Box(), 7, 0)
