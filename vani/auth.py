"""Accounts, roles, sessions, login throttling and the audit log.

Design rule for throttling: a failed login never locks an *account*. Limits
belong to the place the guesses come from (address + username, address, or a
browser that already logged in), so somebody guessing passwords from another
machine cannot keep a dispatcher out of the console. Existing sessions are
never affected by throttling, waits are short and capped, and a blocked attempt
does not extend the block.

Nothing here is used by call routing: if this module or its tables fail, phones
still ring.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import math
import re
import secrets
import sqlite3
import sys
import threading
import time
import unicodedata
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Callable, Iterator

ROLES = ("operator", "supervisor", "admin")

IDLE_TIMEOUT = 8 * 3600
ABSOLUTE_TIMEOUT = 24 * 3600
DEVICE_TTL = 90 * 86400
MAX_DEVICES_PER_USER = 50
TOUCH_INTERVAL = 60
MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_BYTES = 1024
SCRYPT_PARAMS = (2**14, 8, 5)  # 16 MiB per hash
AUDIT_FAILURES_PER_MINUTE = 30

# Values published in this repository: never accept them as a real password.
PLACEHOLDER_PASSWORDS = frozenset({"change-me-strong-password"})
_WEAK_PASSWORDS = frozenset(
    {
        "1234567890", "0123456789", "0987654321", "password123", "password1234",
        "admin12345", "qwertyuiop", "qwerty12345", "nepal12345", "police12345",
        "emergency100", "letmein123", "changeme123",
    }
)
_USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,31}")
_EXT_RE = re.compile(r"[0-9]{2,6}")


class AuthError(Exception):
    """Base error; str(exc) is safe to show and .status is the HTTP status."""

    status = 400


class InvalidInput(AuthError, ValueError):
    status = 400


class InvalidCredentials(AuthError):
    status = 401


class Forbidden(AuthError):
    status = 403


class NotFound(AuthError):
    status = 404


class Conflict(AuthError):
    status = 409


class Throttled(AuthError):
    status = 429

    def __init__(self, wait: float) -> None:
        self.retry_after = max(1, math.ceil(wait))
        super().__init__(
            f"Too many failed attempts. Try again in {self.retry_after} seconds."
        )


class Busy(AuthError):
    status = 503
    retry_after = 2

    def __init__(self) -> None:
        super().__init__("The login service is busy. Try again in a few seconds.")


def has_role(user: dict[str, Any] | None, minimum: str) -> bool:
    """True when user holds at least the given role."""
    if not user or user.get("role") not in ROLES:
        return False
    return ROLES.index(user["role"]) >= ROLES.index(minimum)


def _parse_ip(ip: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        addr = ipaddress.ip_address(str(ip or "").strip().split("%", 1)[0])
    except ValueError:
        return None
    return getattr(addr, "ipv4_mapped", None) or addr


def is_loopback(ip: str) -> bool:
    addr = _parse_ip(ip)
    return bool(addr and addr.is_loopback)


def _ip_key(ip: str) -> str:
    """Throttle key: one IPv6 customer owns a whole /64, so group by it."""
    addr = _parse_ip(ip)
    if addr is None:
        return "unknown"
    if addr.version == 6 and not addr.is_loopback:
        return str(ipaddress.ip_network((addr, 64), strict=False))
    return str(addr)


def _clean(value: Any, limit: int) -> str:
    text = "".join(
        " " if unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") else c
        for c in str(value if value is not None else "")
    )
    return text.strip()[:limit]


def _norm_password(password: str) -> bytes:
    # NFC so that Devanagari typed on different keyboards compares equal.
    return unicodedata.normalize("NFC", password).encode("utf-8", "surrogatepass")


def _norm_username(username: Any) -> str:
    if not isinstance(username, str) or any(unicodedata.category(c) == "Cs" for c in username):
        return ""
    return unicodedata.normalize("NFKC", username[:256]).strip().lower()


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


def check_password_strength(password: Any, username: str = "") -> str:
    """Return the password, or raise InvalidInput saying what to change."""
    if not isinstance(password, str):
        raise InvalidInput("Password is required.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise InvalidInput(f"Password must have at least {MIN_PASSWORD_LENGTH} characters.")
    if len(_norm_password(password)) > MAX_PASSWORD_BYTES:
        raise InvalidInput("Password is too long.")
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in password):
        raise InvalidInput("Password must not contain control characters.")
    low = password.lower()
    if (
        low in PLACEHOLDER_PASSWORDS
        or low in _WEAK_PASSWORDS
        or len(set(low)) < 5
        or (len(username) >= 3 and username.lower() in low)
    ):
        raise InvalidInput("Password is too easy to guess. Choose a different one.")
    return password


class _Bucket:
    __slots__ = ("fails", "pending", "until", "last")

    def __init__(self, now: float) -> None:
        self.fails = 0
        self.pending = 0
        self.until = 0.0
        self.last = now


class LoginThrottle:
    """Failure counters keyed by origin, with short, capped back-off.

    Attempts still being checked count as pending, so parallel requests cannot
    slip past the limit. They wait for the pending ones instead of being
    refused, so parallel requests with the right password all succeed.
    """

    def __init__(
        self,
        clock: Callable[[], float],
        base: float = 2.0,
        cap: float = 30.0,
        forget: float = 900.0,
        max_buckets: int = 10000,
        wait_timeout: float = 5.0,
    ) -> None:
        self._clock = clock
        self._base = base
        self._cap = cap
        self._forget = forget
        self._max = max_buckets
        self._wait_timeout = wait_timeout
        self._cond = threading.Condition()
        self._buckets: OrderedDict[Any, _Bucket] = OrderedDict()  # least recent first

    def _bucket(self, key: Any, now: float) -> _Bucket:
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = _Bucket(now)
            if len(self._buckets) > self._max:
                for old, item in self._buckets.items():
                    if not item.pending and old != key:
                        del self._buckets[old]
                        break
        elif not bucket.pending and now - bucket.last > self._forget:
            bucket.fails, bucket.until = 0, 0.0
        return bucket

    def admit(self, limits: list[tuple[Any, int]]) -> None:
        """Reserve one attempt on every (key, free failures), or raise."""
        deadline = time.monotonic() + self._wait_timeout
        with self._cond:
            while True:
                now = self._clock()
                # First pass creates or evicts; the second reads the survivors.
                for key, _free in limits:
                    self._bucket(key, now)
                found = [(self._bucket(key, now), free) for key, free in limits]
                wait = max(b.until for b, _ in found) - now
                if wait > 0:
                    raise Throttled(min(wait, self._cap))
                if all(b.pending < max(1, free - b.fails) for b, free in found):
                    for bucket, _ in found:
                        bucket.pending += 1
                    return
                left = deadline - time.monotonic()
                if left <= 0 or not self._cond.wait(left):
                    raise Busy()

    def settle(self, limits: list[tuple[Any, int]], outcome: str) -> bool:
        """Finish an attempt ("ok", "fail" or "void"). True if a block began."""
        started = False
        with self._cond:
            now = self._clock()
            for index, (key, free) in enumerate(limits):
                bucket = self._buckets.get(key)
                if bucket is None:
                    continue
                bucket.pending = max(0, bucket.pending - 1)
                if outcome == "fail":
                    bucket.fails += 1
                    bucket.last = now
                    self._buckets.move_to_end(key)
                    over = bucket.fails - free
                    if over >= 0:
                        delay = min(self._cap, self._base * 2 ** min(over, 16))
                        bucket.until = max(bucket.until, now + delay)
                        started = started or over == 0
                elif outcome == "ok" and index == 0:
                    # Only this user's own counter: a valid account must not
                    # reset the address-wide counter for guessing other users.
                    bucket.fails, bucket.until = 0, 0.0
                if not bucket.pending and not bucket.fails:
                    del self._buckets[key]
            self._cond.notify_all()
        return started


class Auth:
    """Accounts, sessions and audit log stored in the shared database."""

    PAIR_FREE = 5  # failures per address + username before waits begin
    DEVICE_FREE = 10  # same, for a browser that has logged this user in before
    IP_FREE = 40  # failures per address over all usernames

    def __init__(
        self,
        db: Any,
        admin_user: str = "admin",
        admin_pass: str = "",
        *,
        clock: Callable[[], float] | None = None,
        idle_timeout: int = IDLE_TIMEOUT,
        absolute_timeout: int = ABSOLUTE_TIMEOUT,
        scrypt_params: tuple[int, int, int] = SCRYPT_PARAMS,
    ) -> None:
        self.db = db
        self._clock = clock or time.time
        self.idle_timeout = idle_timeout
        self.absolute_timeout = absolute_timeout
        self._scrypt = scrypt_params
        self.warnings: list[str] = []
        # Monotonic, so an NTP correction cannot stretch a wait.
        self.throttle = LoginThrottle(clock or time.monotonic)
        # Bounded hashing keeps a login flood from taking CPU and memory from
        # calls; known browsers have their own share.
        self._slots = {
            True: threading.BoundedSemaphore(2),
            False: threading.BoundedSemaphore(2),
        }
        self._slot_timeout = 5.0
        self._mem_lock = threading.Lock()
        self._mem_sessions: dict[str, dict[str, Any]] = {}
        self._revoked: set[str] = set()
        self._basic_key = secrets.token_bytes(32)
        self._basic_cache: OrderedDict[bytes, tuple[int, str]] = OrderedDict()
        self._fail_window = (0, 0, 0)  # minute, written, suppressed
        self._dummy_hash = self._hash(secrets.token_hex(16))
        self._init_schema()
        self._bootstrap(admin_user, admin_pass)

    # ------------------------------------------------------------- storage

    def _now(self) -> int:
        return int(self._clock())

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self.db._lock:
            conn = self.db._conn
            try:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self.db._lock:
            return self.db._conn.execute(sql, args).fetchone()

    def _init_schema(self) -> None:
        with self._tx() as conn:
            for statement in (
                """CREATE TABLE IF NOT EXISTS auth_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('operator','supervisor','admin')),
                    ext TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    last_login_at INTEGER NOT NULL DEFAULT 0
                )""",
                """CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
                    created_at INTEGER NOT NULL,
                    last_seen INTEGER NOT NULL,
                    ip TEXT NOT NULL DEFAULT ''
                )""",
                "CREATE INDEX IF NOT EXISTS auth_sessions_user ON auth_sessions(user_id)",
                # origin is a browser token hash, or "ip:<address>"
                """CREATE TABLE IF NOT EXISTS auth_devices (
                    origin TEXT NOT NULL,
                    user_id INTEGER NOT NULL REFERENCES auth_users(id) ON DELETE CASCADE,
                    last_used INTEGER NOT NULL,
                    PRIMARY KEY (origin, user_id)
                )""",
                "CREATE INDEX IF NOT EXISTS auth_devices_user ON auth_devices(user_id)",
                "CREATE TABLE IF NOT EXISTS auth_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                """CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at INTEGER NOT NULL,
                    username TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    ip TEXT NOT NULL DEFAULT ''
                )""",
                """CREATE TRIGGER IF NOT EXISTS audit_log_no_update
                    BEFORE UPDATE ON audit_log
                    BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END""",
                """CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
                    BEFORE DELETE ON audit_log
                    BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END""",
            ):
                conn.execute(statement)

    def _bootstrap(self, admin_user: str, admin_pass: str) -> None:
        """Create the first admin, or apply a *changed* configured password.

        Changing VANI_ADMIN_PASS and restarting is the recovery path for a lost
        password. An unchanged value never overrides a password set in the UI.
        """
        if not admin_pass:
            return
        if admin_pass in PLACEHOLDER_PASSWORDS:
            self._warn(
                "VANI_ADMIN_PASS is still the published example value and was ignored. "
                "Set a private password and restart."
            )
            return
        username = _norm_username(admin_user)
        if not username or len(username) > 64 or ":" in username or username != _clean(username, 64):
            self._warn("VANI_ADMIN_USER is not usable; the administrator is named 'admin'.")
            username = "admin"
        try:
            check_password_strength(admin_pass, username)
        except InvalidInput as exc:
            self._warn(f"VANI_ADMIN_PASS is weak: {exc}")
        applied = self._one("SELECT value FROM auth_meta WHERE key = 'admin_env'")
        has_admin = self._one("SELECT 1 FROM auth_users WHERE role = 'admin' AND enabled = 1")
        if has_admin and applied and self._verify_hash(f"{username}\0{admin_pass}", applied["value"]):
            return
        now = self._now()
        password_hash = self._hash(admin_pass)
        marker = self._hash(f"{username}\0{admin_pass}")
        with self._tx() as conn:
            row = conn.execute(
                "SELECT id FROM auth_users WHERE username = ?", (username,)
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE auth_users SET password_hash = ?, role = 'admin', enabled = 1, "
                    "updated_at = ? WHERE id = ?",
                    (password_hash, now, row["id"]),
                )
                conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (row["id"],))
            else:
                conn.execute(
                    "INSERT INTO auth_users (username, password_hash, role, display_name, "
                    "created_at, updated_at) VALUES (?, ?, 'admin', 'Administrator', ?, ?)",
                    (username, password_hash, now, now),
                )
            conn.execute(
                "INSERT INTO auth_meta (key, value) VALUES ('admin_env', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (marker,),
            )
            self._audit_row(
                conn, "system", "user.reset" if row else "user.create", username,
                "administrator set from server configuration", "",
            )

    def _warn(self, message: str) -> None:
        self.warnings.append(message)
        sys.stderr.write(f"[vani-auth] WARNING: {message}\n")

    # ------------------------------------------------------------- hashing

    def _hash(self, password: str) -> str:
        n, r, p = self._scrypt
        salt = secrets.token_bytes(16)
        key = hashlib.scrypt(
            _norm_password(password), salt=salt, n=n, r=r, p=p, dklen=32,
            maxmem=256 * n * r + 1024 * 1024,
        )
        return "scrypt${}${}${}${}${}".format(
            n, r, p, base64.b64encode(salt).decode(), base64.b64encode(key).decode()
        )

    @staticmethod
    def _verify_hash(password: str, stored: str) -> bool:
        try:
            scheme, n, r, p, salt, key = stored.split("$")
            if scheme != "scrypt":
                return False
            expected = base64.b64decode(key)
            actual = hashlib.scrypt(
                _norm_password(password), salt=base64.b64decode(salt),
                n=int(n), r=int(r), p=int(p), dklen=len(expected),
                maxmem=256 * int(n) * int(r) + 1024 * 1024,
            )
        except (ValueError, binascii.Error):
            return False
        return hmac.compare_digest(actual, expected)

    # --------------------------------------------------------------- login

    def _known(self, origin: str, user_id: int) -> bool:
        return self._one(
            "SELECT 1 FROM auth_devices WHERE origin = ? AND user_id = ? AND last_used > ?",
            (origin, user_id, self._now() - DEVICE_TTL),
        ) is not None

    def _check(
        self, username: Any, password: Any, ip: str, device: str | None,
        cache_key: bytes | None = None,
    ) -> sqlite3.Row:
        """Return the user row for correct credentials, else raise."""
        name = _norm_username(username)
        valid = isinstance(password, str) and len(password) <= MAX_PASSWORD_BYTES
        row = self._one("SELECT * FROM auth_users WHERE username = ?", (name[:65],))
        origin = _ip_key(ip)
        dev = _digest(device) if isinstance(device, str) and device else ""
        known = bool(row and dev and self._known(dev, row["id"]))
        limits: list[tuple[Any, int]]
        if known:
            limits = [(("device", dev, name), self.DEVICE_FREE)]
        else:
            limits = [(("pair", origin, name[:65]), self.PAIR_FREE)]
            # Guessing many names from a shared address must not hold up people
            # who normally log in from there.
            if not (row and self._known("ip:" + origin, row["id"])):
                limits.append((("ip", origin), self.IP_FREE))

        self.throttle.admit(limits)
        outcome = "void"
        try:
            ok = False
            if cache_key is not None and row and row["enabled"]:
                with self._mem_lock:
                    ok = self._basic_cache.get(cache_key) == (row["id"], row["password_hash"])
            if not ok:
                slot = self._slots[known]
                if not slot.acquire(timeout=self._slot_timeout):
                    raise Busy()
                try:
                    # Same work for unknown users, so timing reveals nothing.
                    ok = self._verify_hash(
                        password if valid else "",
                        row["password_hash"] if row else self._dummy_hash,
                    )
                finally:
                    slot.release()
                ok = bool(ok and valid and row and row["enabled"])
            outcome = "ok" if ok else "fail"
        finally:
            blocked = self.throttle.settle(limits, outcome)
        if not ok:
            self._audit_failure(row["username"] if row else None, ip, blocked)
            raise InvalidCredentials("Wrong username or password.")
        return row

    def _audit_failure(self, username: str | None, ip: str, blocked: bool) -> None:
        """Log a failure, limited per minute so a flood cannot fill the disk."""
        minute = self._now() // 60
        with self._mem_lock:
            last, written, suppressed = self._fail_window
            if minute != last:
                written = 0
            if written >= AUDIT_FAILURES_PER_MINUTE:
                self._fail_window = (minute, written, suppressed + 1)
                return
            self._fail_window = (minute, written + 1, 0)
        notes = []
        if blocked:
            notes.append("too many failures, now delayed")
        if suppressed:
            notes.append(f"{suppressed} earlier failures not listed")
        # An unknown name may be a password typed in the wrong box: never store it.
        self.audit(None, "login.failed", username or "(unknown user)", "; ".join(notes), ip)

    def login(
        self, username: Any, password: Any, ip: str = "", device: str | None = None
    ) -> tuple[str, dict[str, Any]]:
        """Return (session token, user). Raises InvalidCredentials, Throttled or Busy.

        device is the token from remember_device(), if the browser has one.
        """
        row = self._check(username, password, ip, device)
        if row["password_hash"].split("$")[1:4] != [str(v) for v in self._scrypt]:
            new_hash = self._hash(password)
        else:
            new_hash = row["password_hash"]
        token = secrets.token_urlsafe(32)
        now = self._now()
        try:
            with self._tx() as conn:
                # The password was checked outside the lock: reject if the
                # account was changed or disabled meanwhile.
                changed = conn.execute(
                    "UPDATE auth_users SET last_login_at = ?, password_hash = ? "
                    "WHERE id = ? AND enabled = 1 AND password_hash = ?",
                    (now, new_hash, row["id"], row["password_hash"]),
                ).rowcount
                if not changed:
                    raise InvalidCredentials("Wrong username or password.")
                conn.execute(
                    "DELETE FROM auth_sessions WHERE created_at < ? OR last_seen < ?",
                    (now - self.absolute_timeout, now - self.idle_timeout),
                )
                conn.execute("DELETE FROM auth_devices WHERE last_used < ?", (now - DEVICE_TTL,))
                conn.execute(
                    "INSERT INTO auth_sessions (token_hash, user_id, created_at, last_seen, ip) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (_digest(token), row["id"], now, now, _clean(ip, 64)),
                )
                self._remember(conn, "ip:" + _ip_key(ip), row["id"], now)
                self._audit_row(conn, row["username"], "login.ok", row["username"], "", ip)
        except sqlite3.Error as exc:
            # Disk full or read-only: dispatchers must still get in. This
            # session lives in memory until the server restarts.
            sys.stderr.write(f"[vani-auth] session kept in memory, database write failed: {exc}\n")
            current = self._one("SELECT * FROM auth_users WHERE id = ?", (row["id"],))
            if not current or not current["enabled"] or current["password_hash"] != row["password_hash"]:
                raise InvalidCredentials("Wrong username or password.") from exc
            with self._mem_lock:
                self._mem_sessions = {
                    key: s for key, s in self._mem_sessions.items() if self._live(s, now)
                }
                self._mem_sessions[_digest(token)] = {
                    "user_id": row["id"], "created_at": now, "last_seen": now,
                }
        user = self._one("SELECT * FROM auth_users WHERE id = ?", (row["id"],))
        if user is None:
            raise InvalidCredentials("Wrong username or password.")
        return token, self._public(user)

    def _remember(self, conn: sqlite3.Connection, origin: str, user_id: int, now: int) -> None:
        conn.execute(
            "INSERT INTO auth_devices (origin, user_id, last_used) VALUES (?, ?, ?) "
            "ON CONFLICT(origin, user_id) DO UPDATE SET last_used = excluded.last_used",
            (origin, user_id, now),
        )
        conn.execute(
            "DELETE FROM auth_devices WHERE user_id = ? AND rowid NOT IN (SELECT rowid "
            "FROM auth_devices WHERE user_id = ? ORDER BY last_used DESC, rowid DESC LIMIT ?)",
            (user_id, user_id, MAX_DEVICES_PER_USER),
        )

    def remember_device(self, user: dict[str, Any], device: str | None = None) -> str:
        """Mark a browser as known for this user; call after a successful login.

        Returns the value for a long-lived cookie. It grants no access: it only
        gives that browser its own failure counter, so guesses made elsewhere,
        even behind the same address, cannot delay it. Several users of one
        desk share the cookie. Never raises for database trouble.
        """
        token = device if isinstance(device, str) and 32 <= len(device) <= 128 else ""
        try:
            # Accept only tokens issued here, never a value chosen by a client.
            if not token or not self._one(
                "SELECT 1 FROM auth_devices WHERE origin = ?", (_digest(token),)
            ):
                token = secrets.token_urlsafe(32)
            with self._tx() as conn:
                self._remember(conn, _digest(token), int(user["id"]), self._now())
        except sqlite3.Error as exc:
            sys.stderr.write(f"[vani-auth] could not remember browser: {exc}\n")
        return token or secrets.token_urlsafe(32)

    # ------------------------------------------------------------ sessions

    def _live(self, session: Any, now: int) -> bool:
        return (
            now - session["created_at"] < self.absolute_timeout
            and now - session["last_seen"] < self.idle_timeout
        )

    def _session(self, token: Any) -> tuple[str, dict[str, Any], sqlite3.Row] | None:
        if not isinstance(token, str) or not 20 <= len(token) <= 200:
            return None
        key = _digest(token)
        with self._mem_lock:
            if key in self._revoked:
                return None
            memory = self._mem_sessions.get(key)
            session = dict(memory) if memory else None
        if session is None:
            row = self._one("SELECT * FROM auth_sessions WHERE token_hash = ?", (key,))
            if row is None:
                return None
            session = dict(row)
        if not self._live(session, self._now()):
            return None
        user = self._one(
            "SELECT * FROM auth_users WHERE id = ? AND enabled = 1", (session["user_id"],)
        )
        return (key, session, user) if user else None

    def user_for_token(self, token: Any, touch: bool = True) -> dict[str, Any] | None:
        """Return the user of a live session, or None.

        Role and account state are read fresh each time. Use touch=False for
        checks that are not user activity.
        """
        found = self._session(token)
        if not found:
            return None
        key, session, user = found
        now = self._now()
        if touch and abs(now - session["last_seen"]) >= TOUCH_INTERVAL:
            with self._mem_lock:
                memory = self._mem_sessions.get(key)
                if memory:
                    memory["last_seen"] = now
            if not memory:
                try:
                    with self._tx() as conn:
                        conn.execute(
                            "UPDATE auth_sessions SET last_seen = ? WHERE token_hash = ?",
                            (now, key),
                        )
                except sqlite3.Error as exc:
                    # Never throw an operator out because the disk is full: hold
                    # the session in memory unless it was just revoked.
                    sys.stderr.write(f"[vani-auth] could not update session: {exc}\n")
                    with self.db._lock:
                        if self._one("SELECT 1 FROM auth_sessions WHERE token_hash = ?", (key,)):
                            with self._mem_lock:
                                self._mem_sessions[key] = {
                                    "user_id": session["user_id"],
                                    "created_at": session["created_at"],
                                    "last_seen": now,
                                }
        return self._public(user)

    def session_expires_at(self, token: Any) -> int | None:
        """When the session ends without further activity, so the UI can warn."""
        found = self._session(token)
        if not found:
            return None
        session = found[1]
        return min(
            session["created_at"] + self.absolute_timeout,
            session["last_seen"] + self.idle_timeout,
        )

    def user_for_basic(self, header: Any, ip: str = "") -> dict[str, Any] | None:
        """User for an HTTP Basic header; None if missing, malformed or wrong.

        Raises Throttled or Busy like login().
        """
        if not isinstance(header, str) or header[:6].lower() != "basic ":
            return None
        try:
            raw = base64.b64decode(header[6:].strip(), validate=True)
            username, password = raw.decode("utf-8").split(":", 1)
        except ValueError:  # includes binascii and Unicode errors
            return None
        # Scripts send the password with every request; a keyed digest in memory
        # avoids a slow hash each time. Throttling still comes first.
        cache_key = hmac.new(self._basic_key, raw, hashlib.sha256).digest()
        try:
            row = self._check(username, password, ip, None, cache_key)
        except InvalidCredentials:
            return None
        with self._mem_lock:
            self._basic_cache[cache_key] = (row["id"], row["password_hash"])
            self._basic_cache.move_to_end(cache_key)
            while len(self._basic_cache) > 256:
                self._basic_cache.popitem(last=False)
        return self._public(row)

    def logout(self, token: Any, ip: str = "") -> bool:
        """End a session. Returns False if it did not exist."""
        found = self._session(token)
        if not found:
            return False
        key, _session, user = found
        with self._mem_lock:
            self._mem_sessions.pop(key, None)
        try:
            with self._tx() as conn:
                conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (key,))
                self._audit_row(conn, user["username"], "logout", user["username"], "", ip)
        except sqlite3.Error as exc:
            sys.stderr.write(f"[vani-auth] logout kept in memory, database write failed: {exc}\n")
            with self._mem_lock:
                self._revoked.add(key)
        return True

    def _end_sessions(
        self, conn: sqlite3.Connection, user_id: int, keep_token: str | None = None
    ) -> None:
        keep = _digest(keep_token) if keep_token else ""
        conn.execute(
            "DELETE FROM auth_sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep)
        )
        with self._mem_lock:
            self._mem_sessions = {
                k: s for k, s in self._mem_sessions.items()
                if s["user_id"] != user_id or k == keep
            }

    # ---------------------------------------------------------- setup mode

    @property
    def setup_mode(self) -> bool:
        return self._one("SELECT 1 FROM auth_users LIMIT 1") is None

    def setup_allowed(self, ip: str, forwarded: bool = False) -> bool:
        """Setup needs an empty user table and a direct connection from this machine.

        Pass forwarded=True when the request carries X-Forwarded-For/Forwarded,
        because then the loopback peer is only a proxy.
        """
        return is_loopback(ip) and not forwarded and self.setup_mode

    def setup(
        self, username: Any, password: Any, ip: str = "", forwarded: bool = False
    ) -> dict[str, Any]:
        """Create the first administrator."""
        if not self.setup_mode:
            raise Conflict("Setup is already complete. Log in instead.")
        if not is_loopback(ip) or forwarded:
            raise Forbidden("Setup is only possible on the server computer itself.")
        return self._insert_user(username, password, "admin", "", "", None, ip, first=True)

    # --------------------------------------------------------------- users

    @staticmethod
    def _public(row: Any) -> dict[str, Any]:
        user = {
            k: row[k] for k in (
                "id", "username", "role", "ext", "display_name", "enabled",
                "created_at", "updated_at", "last_login_at",
            )
        }
        user["enabled"] = bool(user["enabled"])
        return user

    @staticmethod
    def _role(value: Any) -> str:
        if not isinstance(value, str) or value not in ROLES:
            raise InvalidInput("Role must be operator, supervisor or admin.")
        return value

    @staticmethod
    def _ext(value: Any) -> str:
        text = "" if value is None else str(value).strip()
        if text and not _EXT_RE.fullmatch(text):
            raise InvalidInput("Extension must be 2 to 6 digits.")
        return text

    @staticmethod
    def _display_name(value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str) or len(value) > 80 or _clean(value, 80) != value.strip():
            raise InvalidInput("Display name must be one line of at most 80 characters.")
        return value.strip()

    def list_users(self) -> list[dict[str, Any]]:
        with self.db._lock:
            rows = self.db._conn.execute("SELECT * FROM auth_users ORDER BY username").fetchall()
        return [self._public(r) for r in rows]

    def get_user(self, user_id: Any) -> dict[str, Any]:
        row = self._one("SELECT * FROM auth_users WHERE id = ?", (self._id(user_id),))
        if row is None:
            raise NotFound("User not found.")
        return self._public(row)

    @staticmethod
    def _id(value: Any) -> int:
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            number = 0
        if not 0 < number < 2**63:
            raise NotFound("User not found.")
        return number

    def create_user(
        self, username: Any, password: Any, role: Any = "operator", display_name: Any = "",
        ext: Any = "", actor: Any = None, ip: str = "",
    ) -> dict[str, Any]:
        return self._insert_user(username, password, role, display_name, ext, actor, ip)

    def _insert_user(
        self, username: Any, password: Any, role: Any, display_name: Any, ext: Any,
        actor: Any, ip: str, first: bool = False,
    ) -> dict[str, Any]:
        name = _norm_username(username)
        if not _USERNAME_RE.fullmatch(name):
            raise InvalidInput(
                "Username must be 2 to 32 characters: English letters, digits, dot, dash or underscore."
            )
        role, display_name, ext = self._role(role), self._display_name(display_name), self._ext(ext)
        password_hash = self._hash(check_password_strength(password, name))
        now = self._now()
        try:
            with self._tx() as conn:
                if first and conn.execute("SELECT 1 FROM auth_users LIMIT 1").fetchone():
                    raise Conflict("Setup is already complete. Log in instead.")
                user_id = conn.execute(
                    "INSERT INTO auth_users (username, password_hash, role, ext, display_name, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (name, password_hash, role, ext, display_name, now, now),
                ).lastrowid
                self._audit_row(
                    conn, name if first else actor, "setup" if first else "user.create", name,
                    {"role": role, "ext": ext}, ip,
                )
        except sqlite3.IntegrityError as exc:
            raise Conflict("That username is already in use.") from exc
        return self.get_user(user_id)

    def update_user(
        self, user_id: Any, changes: Any, actor: Any = None, ip: str = "",
        keep_token: str | None = None,
    ) -> dict[str, Any]:
        """Change role, ext, display_name, enabled or password.

        A new password or disabling ends the user's sessions (except keep_token).
        A role change applies at once without logging a working operator out.
        """
        user_id = self._id(user_id)
        if not isinstance(changes, dict) or not changes:
            raise InvalidInput("Nothing to change.")
        unknown = set(changes) - {"role", "ext", "display_name", "enabled", "password"}
        if unknown:
            raise InvalidInput(f"Cannot change: {_clean(', '.join(sorted(map(str, unknown))), 100)}.")
        fields: dict[str, Any] = {}
        if "role" in changes:
            fields["role"] = self._role(changes["role"])
        if "ext" in changes:
            fields["ext"] = self._ext(changes["ext"])
        if "display_name" in changes:
            fields["display_name"] = self._display_name(changes["display_name"])
        if "enabled" in changes:
            if not isinstance(changes["enabled"], bool):
                raise InvalidInput("Enabled must be true or false.")
            fields["enabled"] = int(changes["enabled"])
        if "password" in changes:
            current = self.get_user(user_id)
            fields["password_hash"] = self._hash(
                check_password_strength(changes["password"], current["username"])
            )
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM auth_users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise NotFound("User not found.")
            if fields.get("role", row["role"]) != "admin" or not fields.get("enabled", row["enabled"]):
                self._keep_an_admin(conn, row)
            detail = {
                k: {"from": row[k], "to": v} for k, v in fields.items()
                if k != "password_hash" and row[k] != v
            }
            if "password_hash" in fields:
                detail["password"] = "changed"
            columns = ", ".join(f"{k} = ?" for k in fields)  # keys are fixed above
            conn.execute(
                f"UPDATE auth_users SET {columns}, updated_at = ? WHERE id = ?",
                (*fields.values(), self._now(), user_id),
            )
            if "password_hash" in fields or fields.get("enabled") == 0:
                self._end_sessions(conn, user_id, keep_token)
            self._audit_row(conn, actor, "user.update", row["username"], detail, ip)
        return self.get_user(user_id)

    def change_password(
        self, user: dict[str, Any], old_password: Any, new_password: Any, ip: str = "",
        token: str | None = None, device: str | None = None,
    ) -> None:
        """Let a user change their own password; other sessions are ended."""
        row = self._check(user["username"], old_password, ip, device)
        self.update_user(row["id"], {"password": new_password}, row["username"], ip, token)

    @staticmethod
    def _keep_an_admin(conn: sqlite3.Connection, row: Any) -> None:
        if row["role"] == "admin" and row["enabled"] and not conn.execute(
            "SELECT 1 FROM auth_users WHERE role = 'admin' AND enabled = 1 AND id != ? LIMIT 1",
            (row["id"],),
        ).fetchone():
            raise Conflict("This is the last administrator. Make another user an administrator first.")

    def delete_user(self, user_id: Any, actor: Any = None, ip: str = "") -> None:
        user_id = self._id(user_id)
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM auth_users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise NotFound("User not found.")
            self._keep_an_admin(conn, row)
            self._end_sessions(conn, user_id)
            conn.execute("DELETE FROM auth_devices WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM auth_users WHERE id = ?", (user_id,))
            self._audit_row(conn, actor, "user.delete", row["username"], {"role": row["role"]}, ip)

    # --------------------------------------------------------------- audit

    def _audit_row(
        self, conn: sqlite3.Connection, user: Any, action: str, target: Any, detail: Any, ip: Any
    ) -> None:
        if isinstance(user, dict):
            user = user.get("username")
        if isinstance(detail, (dict, list)):
            detail = json.dumps(detail, ensure_ascii=False, default=str) if detail else ""
        conn.execute(
            "INSERT INTO audit_log (created_at, username, action, target, detail, ip) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                self._now(), _clean(user, 64), _clean(action, 64), _clean(target, 200),
                _clean(detail, 1000), _clean(ip, 64),
            ),
        )

    def audit(
        self, user: Any, action: str, target: Any = "", detail: Any = "", ip: str = ""
    ) -> bool:
        """Record an action. Never raises for database trouble, so a full disk
        cannot make a completed call transfer look failed. False if not stored.
        """
        try:
            with self._tx() as conn:
                self._audit_row(conn, user, action, target, detail, ip)
            return True
        except sqlite3.Error as exc:
            sys.stderr.write(f"[vani-auth] audit entry not stored ({_clean(action, 64)}): {exc}\n")
            return False

    def list_audit(self, limit: Any = 100, before_id: Any = None) -> list[dict[str, Any]]:
        """Newest first; pass the last id as before_id for the next page."""
        try:
            limit = max(1, min(int(limit), 500))
            before = int(before_id) if before_id not in (None, "") else 2**63 - 1
            if not 0 <= before < 2**63:
                raise ValueError
        except (TypeError, ValueError, OverflowError) as exc:
            raise InvalidInput("limit and before_id must be numbers.") from exc
        with self.db._lock:
            rows = self.db._conn.execute(
                "SELECT * FROM audit_log WHERE id < ? ORDER BY id DESC LIMIT ?", (before, limit)
            ).fetchall()
        return [dict(r) for r in rows]
