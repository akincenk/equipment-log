"""Staff accounts: PIN hashing, login with a lockout, sessions and roles."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
from datetime import datetime, timedelta

from .store import LogError, clean_staff, stamp

ROLES = ("inspector", "maintenance", "admin")  # each role can also do everything the ones before it can
PIN_RE = re.compile(r"^[0-9]{6,12}$")
MAX_FAILED = 5
LOCK = timedelta(minutes=5)
SESSION = timedelta(hours=12)
# One message for every refused login, so it does not tell which staff IDs exist or are locked.
REFUSED = f"Wrong staff ID or PIN. After {MAX_FAILED} wrong PINs an account is locked for 5 minutes."


def _hash(pin: str, salt: bytes) -> bytes:
    # One of the scrypt settings in the OWASP Password Storage Cheat Sheet (16 MiB, p=5).
    # Changing these numbers makes every stored PIN invalid.
    return hashlib.scrypt(pin.encode(), salt=salt, n=2**14, r=8, p=5)


def _new_pin(pin: str) -> tuple[bytes, bytes]:
    if not PIN_RE.match(pin):
        raise LogError("The PIN must be 6 to 12 digits.")
    if len(set(pin)) == 1 or pin in "01234567890" or pin in "09876543210":
        raise LogError("That PIN is too easy to guess (one repeated digit or a simple sequence).")
    salt = secrets.token_bytes(16)
    return salt, _hash(pin, salt)


def _role(role: str) -> str:
    if role not in ROLES:
        raise LogError(f"Role must be one of: {', '.join(ROLES)}.")
    return role


def allowed(role: str, needed: str) -> bool:
    return ROLES.index(role) >= ROLES.index(needed)


def login_required(conn: sqlite3.Connection) -> bool:
    """True once any account exists. Disabled ones count, so disabling accounts never opens the app."""
    return conn.execute("SELECT EXISTS (SELECT 1 FROM account)").fetchone()[0] == 1


def list_accounts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT staff_id, role, active FROM account ORDER BY staff_id").fetchall()


def add_account(conn: sqlite3.Connection, staff_id: str, role: str, pin: str, now: datetime) -> None:
    staff_id, role = clean_staff(staff_id), _role(role)
    if role != "admin" and not login_required(conn):
        raise LogError("The first account turns the login on, so it must have the role admin.")
    salt, digest = _new_pin(pin)
    try:
        with conn:
            conn.execute(
                "INSERT INTO account (staff_id, role, pin_salt, pin_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                (staff_id, role, salt, digest, stamp(now)),
            )
    except sqlite3.IntegrityError:
        raise LogError(f"Account {staff_id} already exists.") from None


def update_account(
    conn: sqlite3.Connection,
    staff_id: str,
    role: str | None = None,
    pin: str | None = None,
    active: bool | None = None,
) -> None:
    """Change what is given. A new PIN also lifts a lock; a new PIN or disabling ends the account's sessions."""
    account = conn.execute("SELECT * FROM account WHERE staff_id = ?", (staff_id.strip(),)).fetchone()
    if account is None:
        raise LogError(f"No account {staff_id}.")
    role = account["role"] if role is None else _role(role)
    is_active = bool(account["active"]) if active is None else active
    salt, digest = (account["pin_salt"], account["pin_hash"]) if pin is None else _new_pin(pin)
    with conn:
        conn.execute(
            "UPDATE account SET role = ?, active = ?, pin_salt = ?, pin_hash = ? WHERE id = ?",
            (role, int(is_active), salt, digest, account["id"]),
        )
        if not conn.execute("SELECT 1 FROM account WHERE role = 'admin' AND active = 1").fetchone():
            raise LogError(f"{account['staff_id']} is the last active admin. Make someone else admin first.")
        if pin is not None:
            conn.execute("UPDATE account SET failed_logins = 0, locked_until = NULL WHERE id = ?", (account["id"],))
        if pin is not None or not is_active:
            conn.execute("DELETE FROM session WHERE account_id = ?", (account["id"],))


def log_in(conn: sqlite3.Connection, staff_id: str, pin: str, now: datetime) -> str:
    """Check the PIN and return a new session token for the cookie."""
    account = conn.execute("SELECT * FROM account WHERE staff_id = ?", (staff_id.strip(),)).fetchone()
    # Hash for unknown IDs too, so they take as long as known ones. No valid PIN is longer than 12 characters.
    digest = _hash(pin[:13], account["pin_salt"] if account else b"no such account!")
    locked = account and account["locked_until"] and account["locked_until"] > stamp(now)
    if not account or not account["active"] or locked:
        raise LogError(REFUSED)
    if not hmac.compare_digest(digest, account["pin_hash"]):
        with conn:
            # The count is only reset by a correct PIN: after a lock ends, one more wrong PIN locks again.
            conn.execute(
                "UPDATE account SET failed_logins = failed_logins + 1,"
                " locked_until = CASE WHEN failed_logins + 1 >= ? THEN ? END WHERE id = ?",
                (MAX_FAILED, stamp(now + LOCK), account["id"]),
            )
        raise LogError(REFUSED)
    token = secrets.token_urlsafe(32)
    with conn:
        conn.execute("UPDATE account SET failed_logins = 0, locked_until = NULL WHERE id = ?", (account["id"],))
        conn.execute("DELETE FROM session WHERE expires_at <= ?", (stamp(now),))
        conn.execute(
            "INSERT INTO session (token_hash, account_id, expires_at) VALUES (?, ?, ?)",
            (_token_hash(token), account["id"], stamp(now + SESSION)),
        )
    return token


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def session_account(conn: sqlite3.Connection, token: str, now: datetime) -> sqlite3.Row | None:
    """The account behind a session cookie, read fresh so a role change applies to the next request."""
    return conn.execute(
        "SELECT a.staff_id, a.role FROM session s JOIN account a ON a.id = s.account_id"
        " WHERE s.token_hash = ? AND s.expires_at > ? AND a.active = 1",
        (_token_hash(token), stamp(now)),
    ).fetchone()


def log_out(conn: sqlite3.Connection, token: str) -> None:
    with conn:
        conn.execute("DELETE FROM session WHERE token_hash = ?", (_token_hash(token),))
