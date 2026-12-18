import fcntl
import hashlib
import json
import logging
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import db, mailer
from .config import Rules, Settings, load_rules, load_settings, load_thresholds
from .fusion import Result, Triage
from .llm import make_arbiter
from .replies import build_reply
from .semantic import load_encoder
from .text import mask, one_line

log = logging.getLogger("mailtriage.worker")
MAX_ATTEMPTS = 3
MAX_BACKOFF = 300
INTERRUPTED = "Reply was interrupted; check the customer's mailbox before replying again"


class SendFailed(Exception):
    pass


def safe_error(exc: BaseException) -> str:
    return one_line(mask(f"{type(exc).__name__}: {exc}"), 300)


def ingest(conn: sqlite3.Connection, settings: Settings, raw: bytes, uidvalidity: int, uid: int) -> None:
    stamp = db.now()
    try:
        m = mailer.parse(raw, settings.mail_address, settings.require_auth)
    except Exception as exc:
        conn.execute(
            "INSERT OR IGNORE INTO emails (message_id, uidvalidity, imap_uid, from_addr, subject, received_at,"
            " status, reason, error, created_at, updated_at)"
            " VALUES (?, ?, ?, '(unknown)', '(unreadable message)', ?, 'needs_review', ?, ?, ?, ?)",
            (
                "<" + hashlib.sha256(raw).hexdigest() + "@unparsed.mailtriage>",
                uidvalidity,
                uid,
                stamp,
                "message could not be parsed",
                safe_error(exc),
                stamp,
                stamp,
            ),
        )
        return
    hold = m.hold_reason
    ours = "SELECT 1 FROM replies WHERE sent_message_id = ?"
    if not hold and m.in_reply_to and conn.execute(ours, (m.in_reply_to,)).fetchone():
        hold = "answer to one of our replies"
    conn.execute(
        "INSERT OR IGNORE INTO emails (message_id, uidvalidity, imap_uid, from_addr, from_name, reply_to, subject,"
        " body, in_reply_to, received_at, status, reason, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            m.message_id,
            uidvalidity,
            uid,
            m.from_addr,
            mask(m.from_name),
            m.reply_to,
            mask(m.subject),
            mask(m.body),
            m.in_reply_to,
            m.received_at,
            "skipped" if m.skip_reason else "new",
            m.skip_reason or hold,
            stamp,
            stamp,
        ),
    )


def save_votes(conn: sqlite3.Connection, email_id: int, result: Result) -> None:
    sem_category, sem_score = result.semantic.top
    rows = [
        (
            email_id,
            "keyword",
            result.keyword.category,
            float(result.keyword.hits),
            result.keyword_ms,
            json.dumps({"candidates": result.keyword.candidates}),
        ),
        (
            email_id,
            "semantic",
            sem_category,
            sem_score,
            result.semantic_ms,
            json.dumps(
                {
                    "margin": result.semantic.margin,
                    "ranked": result.semantic.ranked[:3],
                    "neighbours": [n.__dict__ for n in result.semantic.neighbours],
                }
            ),
        ),
    ]
    if result.llm:
        rows.append(
            (
                email_id,
                "llm",
                result.llm.category,
                None,
                result.llm.ms,
                json.dumps({"error": result.llm.error}),
            )
        )
    conn.executemany("INSERT OR REPLACE INTO votes VALUES (?, ?, ?, ?, ?, ?)", rows)


def throttle_reason(conn: sqlite3.Connection, settings: Settings, to_addr: str) -> str | None:
    recent = conn.execute(
        "SELECT count(*) FROM replies WHERE to_addr = ? AND created_at > ? AND status != 'failed'",
        (to_addr, db.ago(hours=settings.sender_cooldown_hours)),
    ).fetchone()[0]
    if recent:
        return f"sender already got an automatic reply in the last {settings.sender_cooldown_hours} h"
    hourly = conn.execute("SELECT count(*) FROM replies WHERE created_at > ?", (db.ago(hours=1),)).fetchone()[0]
    if hourly >= settings.max_replies_per_hour:
        return "hourly reply limit reached"
    return None


def send_reply(
    conn: sqlite3.Connection,
    settings: Settings,
    rules: Rules,
    email: sqlite3.Row,
    category_key: str,
    kind: str,
    sent_by: str,
) -> None:
    category = rules.categories[category_key]
    message = build_reply(rules.org, category, dict(email), settings.mail_address, datetime.now(UTC))
    with db.tx(conn):
        row = conn.execute(
            "INSERT INTO replies (email_id, kind, status, to_addr, subject, body, document, sent_message_id, sent_by,"
            " created_at) VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (email_id, kind) DO UPDATE SET status = 'pending', to_addr = excluded.to_addr,"
            " subject = excluded.subject, body = excluded.body, document = excluded.document,"
            " sent_message_id = excluded.sent_message_id, sent_by = excluded.sent_by,"
            " created_at = excluded.created_at, sent_at = NULL"
            " WHERE replies.status IN ('failed', 'unknown') RETURNING id",
            (
                email["id"],
                kind,
                email["from_addr"],
                str(message["Subject"]),
                message.get_body(("plain",)).get_content(),
                category.document,
                str(message["Message-ID"]),
                sent_by,
                db.now(),
            ),
        ).fetchone()
    if row is None:
        raise SendFailed(f"this email already has an {kind} that was sent or is being sent")
    reply_id = row[0]
    try:
        mailer.send(settings, message)
    except Exception as exc:
        conn.execute("UPDATE replies SET status = 'failed' WHERE id = ?", (reply_id,))
        raise SendFailed(safe_error(exc)) from exc
    conn.execute("UPDATE replies SET status = 'sent', sent_at = ? WHERE id = ?", (db.now(), reply_id))


def process(conn: sqlite3.Connection, settings: Settings, rules: Rules, triage: Triage, email: sqlite3.Row) -> None:
    result = triage.classify(f"{email['subject']}\n\n{email['body']}")
    decision = result.decision
    with db.tx(conn):
        save_votes(conn, email["id"], result)
    hold = email["reason"] or (
        throttle_reason(conn, settings, email["from_addr"]) if decision.auto or decision.human else None
    )
    common = {"predicted": decision.category, "path": decision.path, "human": int(decision.human)}

    if decision.human and not hold:
        if not db.transition(conn, email["id"], "new", "replying", **common):
            return
        try:
            send_reply(conn, settings, rules, email, decision.category, "ack", "worker")
        except SendFailed as exc:
            db.transition(
                conn, email["id"], "replying", "needs_review", error=str(exc), reason="acknowledgement failed"
            )
            return
        db.transition(
            conn,
            email["id"],
            "replying",
            "needs_review",
            reason=f"{rules.categories[decision.category].label} needs a person",
        )
        return

    if decision.auto and not hold:
        if not db.transition(conn, email["id"], "new", "replying", **common):
            return
        try:
            send_reply(conn, settings, rules, email, decision.category, "answer", "worker")
        except SendFailed as exc:
            db.transition(
                conn, email["id"], "replying", "needs_review", error=str(exc), reason="automatic reply failed"
            )
            return
        db.transition(conn, email["id"], "replying", "auto_replied", category=decision.category, resolved_at=db.now())
        return

    if decision.human:
        reason = f"{rules.categories[decision.category].label} needs a person; {hold}"
    else:
        reason = hold or ("the two layers disagree" if decision.path == "conflict" else "no layer is confident")
    db.transition(conn, email["id"], "new", "needs_review", reason=reason, **common)


def recover(conn: sqlite3.Connection) -> None:
    with db.tx(conn):
        conn.execute("UPDATE replies SET status = 'unknown' WHERE status = 'pending'")
        conn.execute(
            "UPDATE emails SET status = 'needs_review', reason = ?, updated_at = ? WHERE status = 'replying'",
            (INTERRUPTED, db.now()),
        )


def purge(conn: sqlite3.Connection, days: int) -> None:
    if days <= 0:
        return
    cutoff = db.ago(days=days)
    closed = ",".join("?" * len(db.CLOSED_STATUSES))
    with db.tx(conn):
        conn.execute(
            f"UPDATE emails SET body = '', subject = '(purged)' WHERE status IN ({closed}) AND updated_at < ?"
            " AND body != ''",
            (*db.CLOSED_STATUSES, cutoff),
        )
        conn.execute(
            f"UPDATE replies SET body = '' WHERE created_at < ? AND email_id IN"
            f" (SELECT id FROM emails WHERE status IN ({closed}))",
            (cutoff, *db.CLOSED_STATUSES),
        )


def poll_once(conn: sqlite3.Connection, settings: Settings, rules: Rules, triage: Triage) -> None:
    state = conn.execute("SELECT uidvalidity, last_uid FROM mailbox_state WHERE id = 1").fetchone()
    with mailer.imap(settings) as box:
        uidvalidity, last_uid, messages = mailer.fetch_new(box, state["uidvalidity"], state["last_uid"])
    conn.execute("UPDATE mailbox_state SET uidvalidity = ?, last_uid = ? WHERE id = 1", (uidvalidity, last_uid))
    for uid, raw in messages:
        with db.tx(conn):
            ingest(conn, settings, raw, uidvalidity, uid)
            conn.execute("UPDATE mailbox_state SET last_uid = ? WHERE id = 1", (uid,))

    process_pending(conn, settings, rules, triage)


def process_pending(conn: sqlite3.Connection, settings: Settings, rules: Rules, triage: Triage) -> None:
    for email in conn.execute("SELECT * FROM emails WHERE status = 'new' ORDER BY received_at, id").fetchall():
        try:
            process(conn, settings, rules, triage, email)
        except Exception as exc:
            attempts = email["attempts"] + 1
            log.warning("email %s failed (%s), attempt %s", email["id"], type(exc).__name__, attempts)
            conn.execute(
                "UPDATE replies SET status = 'unknown' WHERE email_id = ? AND status = 'pending'", (email["id"],)
            )
            if db.transition(
                conn,
                email["id"],
                "replying",
                "needs_review",
                attempts=attempts,
                error=safe_error(exc),
                reason=INTERRUPTED,
            ):
                continue
            db.transition(
                conn,
                email["id"],
                "new",
                "needs_review" if attempts >= MAX_ATTEMPTS else "new",
                attempts=attempts,
                error=safe_error(exc),
                reason="processing failed" if attempts >= MAX_ATTEMPTS else None,
            )


@contextmanager
def single_instance(db_path: str) -> Iterator[None]:
    with open(Path(db_path).with_suffix(".lock"), "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another worker is already running on this database") from None
        yield


def check_health(settings: Settings) -> int:
    conn = db.connect(settings.db_path)
    row = conn.execute("SELECT last_poll FROM mailbox_state WHERE id = 1").fetchone()
    stale_after = db.ago(seconds=settings.poll_seconds * 3 + 60)
    return 0 if row and row["last_poll"] and row["last_poll"] > stale_after else 1


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("mailtriage").setLevel(logging.INFO)
    settings = load_settings()
    if "--check" in sys.argv:
        raise SystemExit(check_health(settings))
    rules = load_rules()
    conn = db.connect(settings.db_path)
    db.init(conn)
    with single_instance(settings.db_path):
        run(conn, settings, rules)


def run(conn: sqlite3.Connection, settings: Settings, rules: Rules) -> None:
    db.sync_seed_examples(conn, rules.seed_examples())
    recover(conn)

    log.info("loading %s", settings.model_name)
    encoder = load_encoder(settings.model_name)
    signature = db.examples_signature(conn)
    triage = Triage(
        rules,
        encoder,
        db.active_examples(conn, rules.example_keys),
        load_thresholds(),
        make_arbiter(settings, rules),
    )
    triage.classify("warm up")
    if triage.arbiter:
        log.info("llm arbiter warm up: %s", triage.arbiter("warm up", list(rules.categories)[:2]).error or "ok")
    log.info("ready, polling every %ss", settings.poll_seconds)

    delay = settings.poll_seconds
    last_purge = 0.0
    while True:
        try:
            current = db.examples_signature(conn)
            if current != signature:
                triage.reload(db.active_examples(conn, rules.example_keys))
                signature = current
                log.info("semantic index rebuilt (%s examples)", current[0])
            poll_once(conn, settings, rules, triage)
            conn.execute("UPDATE mailbox_state SET last_poll = ?, last_error = NULL WHERE id = 1", (db.now(),))
            delay = settings.poll_seconds
        except Exception as exc:
            log.warning("poll failed: %s", type(exc).__name__)
            conn.execute("UPDATE mailbox_state SET last_error = ? WHERE id = 1", (safe_error(exc),))
            delay = min(delay * 2, MAX_BACKOFF)
        if time.monotonic() - last_purge > 86_400:
            purge(conn, settings.retention_days)
            last_purge = time.monotonic()
        time.sleep(delay)


if __name__ == "__main__":
    main()
