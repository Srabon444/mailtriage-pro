import getpass
import hashlib
import hmac
import os
import secrets
import sqlite3
import sys

from . import db
from .config import load_settings

ITERATIONS = 600_000
DUMMY_HASH = f"pbkdf2_sha256${ITERATIONS}${'00' * 16}${'00' * 32}"


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, iterations, salt, digest = stored.split("$")
        computed = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
    except ValueError:
        return False
    return hmac.compare_digest(computed.hex(), digest)


def authenticate(conn: sqlite3.Connection, name: str, password: str) -> bool:
    row = conn.execute("SELECT password_hash FROM users WHERE name = ?", (name,)).fetchone()
    ok = check_password(password, row["password_hash"] if row else DUMMY_HASH)
    return bool(row) and ok


def add_user(conn: sqlite3.Connection, name: str, password: str) -> None:
    if not name.isidentifier() or len(name) > 40:
        raise ValueError("user name must be letters, digits or underscore, max 40")
    if len(password) < 10:
        raise ValueError("password must be at least 10 characters")
    with db.tx(conn):
        conn.execute(
            "INSERT INTO users (name, password_hash, created_at) VALUES (?, ?, ?)"
            " ON CONFLICT (name) DO UPDATE SET password_hash = excluded.password_hash",
            (name, hash_password(password), db.now()),
        )


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] != "add":
        raise SystemExit("usage: python -m mailtriage.users add <name>   (password from MT_PASSWORD or prompt)")
    conn = db.connect(load_settings().db_path)
    db.init(conn)
    password = os.environ.get("MT_PASSWORD") or getpass.getpass("password: ")
    add_user(conn, sys.argv[2], password)
    print(f"user {sys.argv[2]} saved")


if __name__ == "__main__":
    main()
