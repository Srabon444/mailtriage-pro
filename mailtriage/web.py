import json
import os
import re
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from collections.abc import Iterator
from datetime import UTC, datetime

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from starlette.middleware.sessions import SessionMiddleware

from . import db
from .config import PACKAGE, Rules, Settings, load_rules, load_settings
from .replies import reference
from .text import first_paragraph, strip_reply
from .users import add_user, authenticate
from .worker import safe_error, send_reply

LOGIN_LIMIT = 5
LOGIN_WINDOW = 600
PAGE_SIZE = 100
STATUS_LABELS = {
    "new": "New",
    "replying": "Replying",
    "auto_replied": "Auto replied",
    "needs_review": "Needs review",
    "resolved": "Resolved",
    "dismissed": "Dismissed",
    "skipped": "Skipped",
    "error": "Error",
}
PATH_LABELS = {
    "both": "Both layers agree",
    "keyword": "Keyword layer alone",
    "semantic": "Semantic layer alone",
    "llm": "LLM tie-break",
    "conflict": "Layers disagree",
    "none": "No confident layer",
}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self';"
    " frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


class LoginRequired(Exception):
    pass


def highlight(text: str, phrases: list[str]) -> Markup:
    if not phrases:
        return escape(text)
    pattern = re.compile(
        r"\b(" + "|".join(re.escape(p) for p in sorted(phrases, key=len, reverse=True)) + r")\b", re.I | re.ASCII
    )
    out, last = [], 0
    for match in pattern.finditer(text):
        out.append(escape(text[last : match.start()]))
        out.append(Markup("<mark>") + escape(match.group(0)) + Markup("</mark>"))
        last = match.end()
    out.append(escape(text[last:]))
    return Markup("").join(out)


def age_badge(received_at: str) -> tuple[str, str]:
    try:
        received = datetime.fromisoformat(received_at)
    except ValueError:
        return "unknown", "late"
    if received.tzinfo is None:
        received = received.replace(tzinfo=UTC)
    minutes = max(0, int((datetime.now(UTC) - received).total_seconds() // 60))
    label = f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"
    if minutes >= 24 * 60:
        label = f"{minutes // 1440} d"
    tone = "fresh" if minutes < 60 else "aging" if minutes < 240 else "late"
    return label, tone


def create_app(settings: Settings | None = None, rules: Rules | None = None) -> FastAPI:
    settings = settings or load_settings()
    rules = rules or load_rules()
    if len(settings.session_secret) < 32:
        raise SystemExit("SESSION_SECRET must be set to a random string of at least 32 characters")

    setup = db.connect(settings.db_path)
    db.init(setup)
    db.sync_seed_examples(setup, rules.seed_examples())
    admin_password = os.environ.get("ADMIN_PASSWORD", "")
    if admin_password and not setup.execute("SELECT 1 FROM users").fetchone():
        add_user(setup, os.environ.get("ADMIN_USER", "admin"), admin_password)
    setup.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        session_cookie="mailtriage",
        max_age=8 * 3600,
        same_site="lax",
        https_only=settings.https_only,
    )
    app.mount("/static", StaticFiles(directory=PACKAGE / "static"), name="static")
    templates = Jinja2Templates(directory=PACKAGE / "templates")
    templates.env.filters["highlight"] = highlight
    templates.env.globals.update(
        STATUS_LABELS=STATUS_LABELS, PATH_LABELS=PATH_LABELS, rules=rules, reference=reference, age_badge=age_badge
    )
    failures: dict[tuple[str, str], deque] = defaultdict(deque)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        if request.url.path not in {"/healthz"} and not request.url.path.startswith("/static"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(LoginRequired)
    async def to_login(request: Request, exc: LoginRequired):
        return RedirectResponse("/login", status_code=303)

    def get_db() -> Iterator[sqlite3.Connection]:
        conn = db.connect(settings.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def current_user(request: Request, conn: sqlite3.Connection = Depends(get_db)) -> str:
        user = request.session.get("user")
        row = conn.execute("SELECT signed_out_at FROM users WHERE name = ?", (user,)).fetchone() if user else None
        if not row or request.session.get("since", 0) <= row["signed_out_at"]:
            request.session.clear()
            raise LoginRequired()
        return user

    def csrf_token(request: Request) -> str:
        if "csrf" not in request.session:
            request.session["csrf"] = secrets.token_urlsafe(32)
        return request.session["csrf"]

    def check_csrf(request: Request, token: str) -> None:
        expected = request.session.get("csrf", "")
        if not expected or not secrets.compare_digest(expected, token):
            raise HTTPException(403, "Form expired. Reload the page and try again.")

    def render(request: Request, name: str, conn: sqlite3.Connection | None = None, **context) -> HTMLResponse:
        review_count = (
            conn.execute("SELECT count(*) FROM emails WHERE status = 'needs_review'").fetchone()[0] if conn else 0
        )
        return templates.TemplateResponse(
            request,
            name,
            {
                "user": request.session.get("user"),
                "csrf": csrf_token(request),
                "review_count": review_count,
                "flash": request.session.pop("flash", None),
                **context,
            },
        )

    def flash(request: Request, message: str) -> None:
        request.session["flash"] = message

    def load_email(conn: sqlite3.Connection, email_id: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM emails WHERE id = ?", (email_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Email not found")
        return row

    @app.get("/healthz")
    def healthz(conn: sqlite3.Connection = Depends(get_db)):
        row = conn.execute("SELECT last_poll FROM mailbox_state WHERE id = 1").fetchone()
        fresh = bool(row["last_poll"]) and row["last_poll"] > db.ago(seconds=settings.poll_seconds * 3 + 60)
        return JSONResponse({"ok": fresh, "last_poll": row["last_poll"]}, status_code=200 if fresh else 503)

    @app.get("/login")
    def login_form(request: Request):
        return render(request, "login.html")

    @app.post("/login")
    def login(
        request: Request,
        username: str = Form(..., max_length=40),
        password: str = Form(..., max_length=200),
        csrf: str = Form(""),
        conn: sqlite3.Connection = Depends(get_db),
    ):
        check_csrf(request, csrf)
        client = (request.client.host if request.client else "unknown", username.lower())
        recent = failures[client]
        while recent and recent[0] < time.monotonic() - LOGIN_WINDOW:
            recent.popleft()
        if len(recent) >= LOGIN_LIMIT:
            raise HTTPException(429, "Too many failed sign-ins. Try again in a few minutes.")
        if not authenticate(conn, username, password):
            recent.append(time.monotonic())
            return render(request, "login.html", error="Wrong user name or password.")
        recent.clear()
        request.session.clear()
        request.session["user"] = username
        request.session["since"] = time.time()
        return RedirectResponse("/review", status_code=303)

    @app.post("/logout")
    def logout(request: Request, csrf: str = Form(""), conn: sqlite3.Connection = Depends(get_db)):
        check_csrf(request, csrf)
        user = request.session.get("user")
        if user:
            conn.execute("UPDATE users SET signed_out_at = ? WHERE name = ?", (time.time(), user))
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/")
    def home(user: str = Depends(current_user)):
        return RedirectResponse("/inbox", status_code=303)

    @app.get("/inbox")
    def inbox(
        request: Request,
        status: str = "",
        category: str = "",
        user: str = Depends(current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ):
        where, args = [], []
        if status in STATUS_LABELS:
            where.append("status = ?")
            args.append(status)
        if category in rules.categories:
            where.append("coalesce(category, predicted) = ?")
            args.append(category)
        sql = "SELECT * FROM emails" + (" WHERE " + " AND ".join(where) if where else "")
        rows = conn.execute(sql + " ORDER BY received_at DESC, id DESC LIMIT ?", (*args, PAGE_SIZE)).fetchall()
        return render(request, "inbox.html", conn, emails=rows, status=status, category=category)

    @app.get("/review")
    def review(request: Request, user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
        rows = conn.execute(
            "SELECT * FROM emails WHERE status = 'needs_review' ORDER BY received_at, id LIMIT ?", (PAGE_SIZE,)
        ).fetchall()
        return render(request, "review.html", conn, emails=rows)

    @app.get("/emails/{email_id}")
    def email_detail(
        request: Request, email_id: int, user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)
    ):
        email = load_email(conn, email_id)
        votes = {
            v["layer"]: {**dict(v), "detail": json.loads(v["detail"])}
            for v in conn.execute("SELECT * FROM votes WHERE email_id = ?", (email_id,))
        }
        replies = conn.execute("SELECT * FROM replies WHERE email_id = ? ORDER BY id", (email_id,)).fetchall()
        matched = [p for ps in votes.get("keyword", {}).get("detail", {}).get("candidates", {}).values() for p in ps]
        learned = conn.execute("SELECT 1 FROM examples WHERE email_id = ?", (email_id,)).fetchone()
        return render(
            request, "email.html", conn, email=email, votes=votes, replies=replies, matched=matched, learned=learned
        )

    @app.post("/emails/{email_id}/resolve")
    def resolve(
        request: Request,
        email_id: int,
        category: str = Form(...),
        learn: str = Form(""),
        csrf: str = Form(""),
        user: str = Depends(current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ):
        check_csrf(request, csrf)
        if category not in rules.categories or rules.categories[category].human:
            raise HTTPException(400, "Pick one of the reply categories.")
        email = load_email(conn, email_id)
        answered = "SELECT 1 FROM replies WHERE email_id = ? AND kind = 'answer' AND status IN ('pending', 'sent')"
        if conn.execute(answered, (email_id,)).fetchone():
            raise HTTPException(409, "This email already has an answer.")
        if not db.transition(conn, email_id, "needs_review", "replying", category=category, reviewed_by=user):
            flash(request, "Someone else already handled this email.")
            return RedirectResponse(f"/emails/{email_id}", status_code=303)
        try:
            send_reply(conn, settings, rules, email, category, "answer", user)
        except Exception as exc:
            conn.execute("UPDATE replies SET status = 'unknown' WHERE email_id = ? AND status = 'pending'", (email_id,))
            db.transition(
                conn, email_id, "replying", "needs_review", error=safe_error(exc), reason="reply failed to send"
            )
            flash(request, "The reply could not be sent. It is back in the review queue.")
            return RedirectResponse(f"/emails/{email_id}", status_code=303)
        db.transition(conn, email_id, "replying", "resolved", resolved_at=db.now())
        if learn and email["body"]:
            with db.tx(conn):
                conn.execute(
                    "INSERT OR IGNORE INTO examples (category, text, source, email_id, created_by, created_at)"
                    " VALUES (?, ?, 'review', ?, ?, ?)",
                    (category, first_paragraph(strip_reply(email["body"])), email_id, user, db.now()),
                )
        flash(request, f"Reply sent as {rules.categories[category].label}.")
        return RedirectResponse("/review", status_code=303)

    def close(request: Request, conn: sqlite3.Connection, email_id: int, user: str, csrf: str, to_status: str):
        check_csrf(request, csrf)
        load_email(conn, email_id)
        if not db.transition(conn, email_id, "needs_review", to_status, reviewed_by=user, resolved_at=db.now()):
            flash(request, "Someone else already handled this email.")
            return RedirectResponse(f"/emails/{email_id}", status_code=303)
        flash(request, "Closed without a reply." if to_status == "resolved" else "Dismissed.")
        return RedirectResponse("/review", status_code=303)

    @app.post("/emails/{email_id}/close")
    def close_without_reply(
        request: Request,
        email_id: int,
        csrf: str = Form(""),
        user: str = Depends(current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ):
        return close(request, conn, email_id, user, csrf, "resolved")

    @app.post("/emails/{email_id}/dismiss")
    def dismiss(
        request: Request,
        email_id: int,
        csrf: str = Form(""),
        user: str = Depends(current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ):
        return close(request, conn, email_id, user, csrf, "dismissed")

    @app.get("/rules")
    def rules_page(request: Request, user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
        counts = dict(
            conn.execute("SELECT category, count(*) FROM examples WHERE active = 1 GROUP BY category").fetchall()
        )
        return render(request, "rules.html", conn, counts=counts)

    @app.get("/examples")
    def examples_page(request: Request, user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
        rows = conn.execute("SELECT * FROM examples ORDER BY source DESC, id DESC").fetchall()
        return render(request, "examples.html", conn, examples=rows)

    @app.post("/examples/{example_id}/toggle")
    def toggle_example(
        request: Request,
        example_id: int,
        csrf: str = Form(""),
        user: str = Depends(current_user),
        conn: sqlite3.Connection = Depends(get_db),
    ):
        check_csrf(request, csrf)
        example = conn.execute("SELECT category FROM examples WHERE id = ?", (example_id,)).fetchone()
        if not example:
            raise HTTPException(404, "Example not found")
        if example["category"] in rules.human_keys:
            raise HTTPException(400, "Examples that send emails to a person cannot be turned off here.")
        conn.execute("UPDATE examples SET active = 1 - active WHERE id = ?", (example_id,))
        return RedirectResponse("/examples", status_code=303)

    @app.get("/eval")
    def eval_page(request: Request, user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
        run = conn.execute("SELECT * FROM eval_runs ORDER BY id DESC LIMIT 1").fetchone()
        metrics = json.loads(run["metrics"]) if run else None
        thresholds = json.loads(run["thresholds"]) if run else None
        return render(request, "eval.html", conn, run=run, metrics=metrics, thresholds=thresholds)

    @app.get("/stats")
    def stats(request: Request, user: str = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
        by_status = dict(conn.execute("SELECT status, count(*) FROM emails GROUP BY status").fetchall())
        by_path = dict(
            conn.execute("SELECT path, count(*) FROM emails WHERE path IS NOT NULL GROUP BY path").fetchall()
        )
        by_category = dict(
            conn.execute(
                "SELECT coalesce(category, predicted), count(*) FROM emails"
                " WHERE coalesce(category, predicted) IS NOT NULL GROUP BY 1"
            ).fetchall()
        )
        per_day = conn.execute(
            "SELECT substr(created_at, 1, 10) AS day, count(*) AS n FROM replies WHERE status = 'sent'"
            " GROUP BY day ORDER BY day DESC LIMIT 14"
        ).fetchall()
        state = conn.execute("SELECT * FROM mailbox_state WHERE id = 1").fetchone()
        classified = sum(by_status.get(s, 0) for s in ("auto_replied", "needs_review", "resolved", "dismissed"))
        auto = by_status.get("auto_replied", 0)
        return render(
            request,
            "stats.html",
            conn,
            by_status=by_status,
            by_path=by_path,
            by_category=by_category,
            per_day=list(reversed(per_day)),
            state=state,
            classified=classified,
            auto=auto,
            hours_saved=auto * settings.minutes_per_email / 60,
            minutes_per_email=settings.minutes_per_email,
        )

    return app
