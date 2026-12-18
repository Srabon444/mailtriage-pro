import re

import pytest
from fastapi.testclient import TestClient

from mailtriage import db
from mailtriage.users import add_user
from mailtriage.web import create_app

from .conftest import make_email
from .test_worker import handle


@pytest.fixture
def client(settings, rules, conn):
    add_user(conn, "reviewer", "correct horse battery")
    return TestClient(create_app(settings, rules))


def csrf(client, path="/login"):
    return re.search(r'name="csrf" value="([^"]+)"', client.get(path).text).group(1)


def login(client):
    client.post("/login", data={"username": "reviewer", "password": "correct horse battery", "csrf": csrf(client)})


def test_pages_need_login(client):
    for path in ["/inbox", "/review", "/emails/1", "/rules", "/examples", "/eval", "/stats"]:
        response = client.get(path, follow_redirects=False)
        assert (response.status_code, response.headers["location"]) == (303, "/login")


def test_login_needs_csrf_and_right_password(client):
    assert client.post("/login", data={"username": "reviewer", "password": "correct horse battery"}).status_code == 403
    wrong = client.post("/login", data={"username": "reviewer", "password": "nope", "csrf": csrf(client)})
    assert "Wrong user name or password" in wrong.text
    login(client)
    assert client.get("/review").status_code == 200


def test_login_is_throttled(client):
    token = csrf(client)
    for _ in range(5):
        client.post("/login", data={"username": "reviewer", "password": "nope", "csrf": token})
    assert client.post("/login", data={"username": "reviewer", "password": "nope", "csrf": token}).status_code == 429


def test_security_headers(client):
    response = client.get("/login")
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["x-frame-options"] == "DENY"


def test_email_body_is_escaped_even_when_highlighted(client, conn, settings, rules, triage, outbox):
    body = "<script>alert(1)</script> I need my bank statement <img src=x onerror=alert(2)>"
    email = handle(conn, settings, rules, triage, make_email(body, subject="<b>hi</b>"))
    login(client)
    page = client.get(f"/emails/{email['id']}").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page
    assert "<img src=x" not in page
    assert "<mark>statement</mark>" in page.lower() or "<mark>bank statement</mark>" in page.lower()


def review_item(conn, settings, rules, triage):
    return handle(conn, settings, rules, triage, make_email("Could someone help me with something?", "help"))


def test_resolve_sends_reply_and_learns(client, conn, settings, rules, triage, outbox):
    email = review_item(conn, settings, rules, triage)
    assert email["status"] == "needs_review"
    login(client)
    token = csrf(client, f"/emails/{email['id']}")
    client.post(f"/emails/{email['id']}/resolve", data={"category": "loan_inquiry", "learn": "1", "csrf": token})
    row = conn.execute("SELECT * FROM emails WHERE id = ?", (email["id"],)).fetchone()
    assert (row["status"], row["category"], row["reviewed_by"]) == ("resolved", "loan_inquiry", "reviewer")
    assert len(outbox) == 1
    example = conn.execute("SELECT * FROM examples WHERE source = 'review'").fetchone()
    assert (example["category"], example["created_by"]) == ("loan_inquiry", "reviewer")


def test_resolve_rejects_unknown_or_human_category(client, conn, settings, rules, triage, outbox):
    email = review_item(conn, settings, rules, triage)
    login(client)
    token = csrf(client, f"/emails/{email['id']}")
    for category in ["drop_tables", "complaint"]:
        response = client.post(f"/emails/{email['id']}/resolve", data={"category": category, "csrf": token})
        assert response.status_code == 400
    assert outbox == []


def test_resolve_without_csrf_is_refused(client, conn, settings, rules, triage, outbox):
    email = review_item(conn, settings, rules, triage)
    login(client)
    response = client.post(f"/emails/{email['id']}/resolve", data={"category": "loan_inquiry", "csrf": "forged"})
    assert response.status_code == 403
    assert outbox == []


def test_second_reviewer_cannot_double_send(client, conn, settings, rules, triage, outbox):
    email = review_item(conn, settings, rules, triage)
    login(client)
    token = csrf(client, f"/emails/{email['id']}")
    db.transition(conn, email["id"], "needs_review", "dismissed")
    client.post(f"/emails/{email['id']}/resolve", data={"category": "loan_inquiry", "csrf": token})
    assert outbox == []
    assert conn.execute("SELECT status FROM emails WHERE id = ?", (email["id"],)).fetchone()[0] == "dismissed"


def test_dismiss_sends_nothing(client, conn, settings, rules, triage, outbox):
    email = review_item(conn, settings, rules, triage)
    login(client)
    token = csrf(client, f"/emails/{email['id']}")
    client.post(f"/emails/{email['id']}/dismiss", data={"csrf": token})
    assert conn.execute("SELECT status FROM emails WHERE id = ?", (email["id"],)).fetchone()[0] == "dismissed"
    assert outbox == []


def test_every_page_renders(client, conn, settings, rules, triage, outbox):
    handle(conn, settings, rules, triage, make_email())
    login(client)
    for path in [
        "/inbox",
        "/inbox?status=auto_replied&category=statement_request",
        "/review",
        "/emails/1",
        "/rules",
        "/examples",
        "/eval",
        "/stats",
    ]:
        assert client.get(path).status_code == 200, path


def test_healthz_reports_stale_worker(client, conn):
    assert client.get("/healthz").status_code == 503
    conn.execute("UPDATE mailbox_state SET last_poll = ?", (db.now(),))
    assert client.get("/healthz").json()["ok"] is True


def test_logout_revokes_the_old_session_cookie(client):
    login(client)
    cookie = client.cookies.get("mailtriage")
    client.post("/logout", data={"csrf": csrf(client, "/review")})
    client.cookies.set("mailtriage", cookie)
    assert client.get("/review", follow_redirects=False).status_code == 303


def test_complaint_examples_cannot_be_turned_off(client, conn):
    login(client)
    example = conn.execute("SELECT id FROM examples WHERE category = 'complaint'").fetchone()
    token = csrf(client, "/examples")
    assert client.post(f"/examples/{example['id']}/toggle", data={"csrf": token}).status_code == 400
    assert conn.execute("SELECT active FROM examples WHERE id = ?", (example["id"],)).fetchone()[0] == 1
