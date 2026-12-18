from email import policy
from email.parser import BytesParser

import pytest

from mailtriage.text import body_text, clean, first_paragraph, html_to_text, mask, strip_reply

from .conftest import make_email


def test_masks_card_numbers_long_numbers_and_codes():
    text = mask("card 4111 1111 1111 1111, acct 1234567890123, otp is 482913, phone ০১৭১১২২৩৩৪৪")
    assert "4111 1111" not in text and "**** 1111" in text
    assert "1234567890123" not in text and "**** 0123" in text
    assert "482913" not in text and "otp is ***" in text
    assert "01711223344" not in text and "**** 3344" in text


def test_short_numbers_and_dates_stay():
    assert mask("I paid 25,000 on 2026-12-18") == "I paid 25,000 on 2026-12-18"


def test_html_drops_hidden_and_script_text():
    html = "<p>Need my <b>statement</b></p><script>alert(1)</script><div style='display:none'>loan loan</div><br>bye"
    text = html_to_text(html)
    assert "statement" in text and "bye" in text
    assert "loan" not in text and "alert" not in text


def test_strip_reply_drops_quoted_reply_and_signature_but_clean_keeps_them():
    quoted = "Thanks, got it.\n\nOn Mon, 1 Dec 2026 Demo Bank wrote:\n> statement request form attached"
    assert strip_reply(quoted).strip() == "Thanks, got it."
    assert strip_reply("Need a loan\n-- \nRahim\nCEO") == "Need a loan"
    assert "statement request form attached" in clean(quoted)


@pytest.mark.parametrize(
    "secret",
    [
        "card 1234.5678.9012.3456",
        "card 1234/5678/9012/3456",
        "card \uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19\uff10\uff11\uff12\uff13\uff14\uff15\uff16",
        "my pin number is 4821",
        "otp 123 456",
        "OTP: 12-34-56",
    ],
)
def test_masks_separated_and_wide_digits(secret):
    masked = mask(secret)
    assert not any(run in masked for run in ("5678", "4821", "123", "12-34", "\uff15\uff16\uff17"))


def test_unknown_charset_does_not_crash():
    raw = b"From: a@example.com\r\nSubject: x\r\nContent-Type: text/plain; charset=x-nonexistent\r\n\r\nhello statement"
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    assert "statement" in body_text(msg)


def test_html_only_email_body():
    msg = make_email("<p>Kindly provide my <b>account statement</b></p>", html=True)
    assert "account statement" in body_text(msg)


def test_first_paragraph_skips_greeting():
    assert first_paragraph("Dear team,\n\nPlease send my statement.\n\nThanks") == "Please send my statement."
