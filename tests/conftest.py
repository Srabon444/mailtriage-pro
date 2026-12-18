import re
import zlib
from dataclasses import replace
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

import numpy as np
import pytest

from mailtriage import db, mailer
from mailtriage.config import Thresholds, load_rules, load_settings
from mailtriage.fusion import Triage


class FakeEncoder:
    dims = 512

    def encode(self, sentences, normalize_embeddings=True):
        out = np.zeros((len(sentences), self.dims), dtype=np.float32)
        for row, sentence in enumerate(sentences):
            for token in re.findall(r"[a-z]+", sentence.lower()):
                out[row, zlib.crc32(token.encode()) % self.dims] += 1
        norms = np.linalg.norm(out, axis=1, keepdims=True)
        return out / np.where(norms == 0, 1, norms)


@pytest.fixture
def rules():
    return load_rules()


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_TLS", "none")
    monkeypatch.setenv("INSECURE_LOCAL", "1")
    return replace(
        load_settings(),
        db_path=str(tmp_path / "test.db"),
        session_secret="s" * 40,
        require_auth=False,
        mail_address="support@demo.bank",
    )


@pytest.fixture
def conn(settings, rules):
    connection = db.connect(settings.db_path)
    db.init(connection)
    db.sync_seed_examples(connection, rules.seed_examples())
    yield connection
    connection.close()


@pytest.fixture
def triage(rules):
    th = Thresholds(t=0.30, t_low=0.20, t_strict=0.30, margin=0.0, human_gap=0.05, kw_min_hits=1)
    return Triage(rules, FakeEncoder(), rules.seed_examples(), th)


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "send", lambda settings, message: sent.append(message))
    return sent


def make_email(
    body="Please send me my bank statement for the last six months.",
    subject="Statement",
    sender="Rahim Uddin <rahim@example.com>",
    headers=None,
    html=False,
):
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "support@demo.bank"
    message["Subject"] = subject
    message["Date"] = formatdate()
    message["Message-ID"] = make_msgid(domain="example.com")
    for key, value in (headers or {}).items():
        message[key] = value
    message.set_content(body, subtype="html" if html else "plain")
    return message
