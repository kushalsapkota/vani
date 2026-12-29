"""Tests for vani/auth.py: accounts, sessions, throttling, audit log, setup."""

from __future__ import annotations

import base64
import contextlib
import io
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from vani import auth as auth_mod  # noqa: E402
from vani.auth import (  # noqa: E402
    Auth, Busy, Conflict, Forbidden, InvalidCredentials, InvalidInput, NotFound,
    Throttled, has_role, is_loopback,
)
from vani.db import Database  # noqa: E402

ADMIN_PW = "np-secret-100"
OP_PW = "Dharahara-desk-7"
FAST = (16, 1, 1)  # cheap hashes; one test uses the real cost
DESK, ATTACKER = "192.168.1.20", "192.168.1.66"


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class AuthCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clock = Clock()
        self.db = Database(os.path.join(self._tmp.name, "vani.db"))
        self.addCleanup(self.db.close)
        self.err = io.StringIO()
        redirect = contextlib.redirect_stderr(self.err)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        self.auth = self.make()

    def make(self, user: str = "admin", pwd: str = ADMIN_PW, **kw) -> Auth:
        return Auth(self.db, user, pwd, clock=self.clock, scrypt_params=FAST, **kw)

    def operator(self, name: str = "sita", **kw) -> dict:
        return self.auth.create_user(name, OP_PW, **kw)

    def wrong(self, user: str, ip: str, times: int = 1, **kw) -> None:
        for _ in range(times):
            with self.assertRaises(InvalidCredentials):
                self.auth.login(user, "wrong-password", ip, **kw)

    def fail_until_blocked(self, user: str, ip: str, limit: int = 200, **kw) -> int:
        for count in range(limit):
            try:
                self.auth.login(user, "wrong-password", ip, **kw)
            except InvalidCredentials:
                continue
            except Throttled:
                return count
        raise AssertionError("never throttled")

    def actions(self) -> list[str]:
        return [e["action"] for e in self.auth.list_audit(500)]

    def break_writes(self) -> None:
        """Reads keep working, writes fail, as on a full disk."""
        self.db._conn.execute("PRAGMA query_only = ON")


class BootstrapAndSetup(AuthCase):
    def test_bootstrap_and_no_plaintext(self) -> None:
        token, user = self.auth.login("Admin ", ADMIN_PW, DESK)
        self.assertEqual((user["username"], user["role"]), ("admin", "admin"))
        self.assertNotIn("password_hash", user)
        self.assertFalse(self.auth.setup_mode)
        dump = "\n".join(self.db._conn.iterdump())
        self.assertNotIn(ADMIN_PW, dump)
        self.assertNotIn(token, dump)

    def test_restart_keeps_ui_password_but_changed_env_recovers(self) -> None:
        admin = self.auth.list_users()[0]
        self.auth.update_user(admin["id"], {"password": "Changed-in-the-ui"})
        self.auth = self.make()
        token, _ = self.auth.login("admin", "Changed-in-the-ui", DESK)
        self.auth = self.make(pwd="Recovery-from-env-1")
        self.assertIsNone(self.auth.user_for_token(token))
        self.auth.login("admin", "Recovery-from-env-1", DESK)

    def test_deleted_bootstrap_admin_is_not_resurrected(self) -> None:
        self.operator("boss", role="admin")
        self.auth.delete_user(self.auth.login("admin", ADMIN_PW, DESK)[1]["id"])
        self.auth = self.make()
        self.assertEqual([u["username"] for u in self.auth.list_users()], ["boss"])

    def test_non_ascii_password_and_normal_forms(self) -> None:
        self.auth.create_user("hari", "काठमाडौं-प्रहरी-१००é", role="operator")
        self.auth.login("hari", "काठमाडौं-प्रहरी-१००e\u0301", DESK)
        with self.assertRaises(InvalidCredentials):
            self.auth.login("admin", "पासवर्ड", DESK)


class SetupMode(AuthCase):
    def make(self, user: str = "admin", pwd: str = "", **kw) -> Auth:
        return super().make(user, pwd, **kw)

    def test_loopback_only(self) -> None:
        self.assertTrue(self.auth.setup_mode)
        for ip in (DESK, "", "localhost.evil", "::ffff:192.168.1.5", "0.0.0.0"):
            with self.assertRaises(Forbidden):
                self.auth.setup("chief", OP_PW, ip)
        with self.assertRaises(Forbidden):
            self.auth.setup("chief", OP_PW, "127.0.0.1", forwarded=True)
        self.assertFalse(self.auth.setup_allowed("127.0.0.1", forwarded=True))
        self.assertTrue(self.auth.setup_allowed("::ffff:127.0.0.1"))
        self.assertTrue(is_loopback("::1"))
        with self.assertRaises(InvalidInput):
            self.auth.setup("chief", "short", "127.0.0.1")
        user = self.auth.setup("chief", OP_PW, "127.0.0.1")
        self.assertEqual(user["role"], "admin")
        self.assertFalse(self.auth.setup_mode)
        with self.assertRaises(Conflict):
            self.auth.setup("second", OP_PW, "127.0.0.1")
        self.assertEqual(self.actions(), ["setup"])

    def test_concurrent_setup_creates_one_admin(self) -> None:
        barrier = threading.Barrier(8)
        # Force every thread past the early check, onto the transactional one.
        real_hash = self.auth._hash

        def slow_hash(password: str) -> str:
            barrier.wait(5)
            return real_hash(password)

        self.auth._hash = slow_hash  # type: ignore[method-assign]

        def run(i: int) -> str:
            try:
                self.auth.setup(f"chief{i}", OP_PW, "127.0.0.1")
                return "ok"
            except Conflict:
                return "conflict"

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(run, range(8)))
        self.assertEqual(sorted(results), ["conflict"] * 7 + ["ok"])
        self.assertEqual(len(self.auth.list_users()), 1)

    def test_published_placeholder_is_not_a_password(self) -> None:
        self.auth = self.make(pwd="change-me-strong-password")
        self.assertTrue(self.auth.setup_mode)
        self.assertTrue(self.auth.warnings)


class Sessions(AuthCase):
    def test_idle_expiry_and_activity(self) -> None:
        token, _ = self.auth.login("admin", ADMIN_PW, DESK)
        self.clock.now += self.auth.idle_timeout - 1
        self.assertIsNotNone(self.auth.user_for_token(token))  # activity: extends
        self.clock.now += self.auth.idle_timeout - 1
        self.assertIsNotNone(self.auth.user_for_token(token, touch=False))
        self.clock.now += 1
        self.assertIsNone(self.auth.user_for_token(token))

    def test_absolute_expiry_despite_activity(self) -> None:
        token, _ = self.auth.login("admin", ADMIN_PW, DESK)
        start = self.clock.now
        while self.clock.now < start + self.auth.absolute_timeout - 3600:
            self.clock.now += 3600
            self.assertIsNotNone(self.auth.user_for_token(token))
        self.assertEqual(
            self.auth.session_expires_at(token), int(start) + self.auth.absolute_timeout
        )
        self.clock.now = start + self.auth.absolute_timeout
        self.assertIsNone(self.auth.user_for_token(token))
        self.assertIsNone(self.auth.session_expires_at(token))

    def test_survives_restart_and_expired_rows_are_pruned(self) -> None:
        token, _ = self.auth.login("admin", ADMIN_PW, DESK)
        self.auth = self.make()
        self.assertIsNotNone(self.auth.user_for_token(token))
        self.clock.now += self.auth.absolute_timeout + 1
        self.auth.login("admin", ADMIN_PW, DESK)
        count = self.db._conn.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()[0]
        self.assertEqual(count, 1)

    def test_logout_and_bad_tokens(self) -> None:
        one, _ = self.auth.login("admin", ADMIN_PW, DESK)
        two, _ = self.auth.login("admin", ADMIN_PW, DESK)
        self.assertTrue(self.auth.logout(one, DESK))
        self.assertFalse(self.auth.logout(one, DESK))
        self.assertIsNone(self.auth.user_for_token(one))
        self.assertIsNotNone(self.auth.user_for_token(two))
        for bad in (None, "", "x", 5, "\ud800" * 30, "a" * 10000):
            self.assertIsNone(self.auth.user_for_token(bad))

    def test_role_change_is_live_password_and_disable_revoke(self) -> None:
        user = self.operator()
        token, _ = self.auth.login("sita", OP_PW, DESK)
        self.auth.update_user(user["id"], {"role": "supervisor"})
        self.assertEqual(self.auth.user_for_token(token)["role"], "supervisor")
        self.auth.update_user(user["id"], {"password": "Another-good-one"})
        self.assertIsNone(self.auth.user_for_token(token))
        token, _ = self.auth.login("sita", "Another-good-one", DESK)
        self.auth.update_user(user["id"], {"enabled": False})
        self.assertIsNone(self.auth.user_for_token(token))
        with self.assertRaises(InvalidCredentials):
            self.auth.login("sita", "Another-good-one", DESK)
        self.auth.update_user(user["id"], {"enabled": True})
        self.assertIsNone(self.auth.user_for_token(token))  # not revived

    def test_change_own_password_keeps_this_session(self) -> None:
        user = self.operator()
        here, _ = self.auth.login("sita", OP_PW, DESK)
        there, _ = self.auth.login("sita", OP_PW, "192.168.1.30")
        with self.assertRaises(InvalidCredentials):
            self.auth.change_password(user, "not-the-old-one", "Brand-new-pass", DESK, here)
        self.auth.change_password(user, OP_PW, "Brand-new-pass", DESK, here)
        self.assertIsNotNone(self.auth.user_for_token(here))
        self.assertIsNone(self.auth.user_for_token(there))

    def test_password_changed_while_login_is_hashing(self) -> None:
        user = self.operator()
        real = self.auth._verify_hash

        def verify(password: str, stored: str) -> bool:
            ok = real(password, stored)
            self.auth.update_user(user["id"], {"password": "Rotated-meanwhile"})
            return ok

        self.auth._verify_hash = verify  # type: ignore[method-assign]
        with self.assertRaises(InvalidCredentials):
            self.auth.login("sita", OP_PW, DESK)
        self.assertEqual(
            self.db._conn.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()[0], 0
        )

    def test_full_disk_does_not_keep_operators_out(self) -> None:
        self.operator()
        before, _ = self.auth.login("sita", OP_PW, DESK)
        self.break_writes()
        token, user = self.auth.login("sita", OP_PW, DESK)
        self.assertEqual(user["username"], "sita")
        # Both kinds of session stay alive past the idle limit while in use.
        for _ in range(2):
            self.clock.now += self.auth.idle_timeout - 1
            self.assertIsNotNone(self.auth.user_for_token(token))
            self.assertIsNotNone(self.auth.user_for_token(before))
        self.assertTrue(len(self.auth.remember_device(user)) >= 32)
        self.assertFalse(self.auth.audit(user, "call.transfer"))

    def test_logout_works_on_full_disk(self) -> None:
        token, _ = self.auth.login("admin", ADMIN_PW, DESK)
        self.break_writes()
        self.assertTrue(self.auth.logout(token))
        self.assertIsNone(self.auth.user_for_token(token))


class Throttling(AuthCase):
    def test_backoff_grows_is_capped_and_is_not_extended_by_hammering(self) -> None:
        self.assertEqual(self.fail_until_blocked("admin", ATTACKER), Auth.PAIR_FREE)
        waits = []
        for _ in range(8):
            with self.assertRaises(Throttled) as cm:
                self.auth.login("admin", ADMIN_PW, ATTACKER)  # right password is refused too
            waits.append(cm.exception.retry_after)
            for _ in range(20):
                with self.assertRaises(Throttled) as again:
                    self.auth.login("admin", "wrong-password", ATTACKER)
                self.assertEqual(again.exception.retry_after, waits[-1])
            self.clock.now += waits[-1]
            self.wrong("admin", ATTACKER)
        self.assertEqual(waits, [2, 4, 8, 16, 30, 30, 30, 30])
        self.clock.now += 30
        self.auth.login("admin", ADMIN_PW, ATTACKER)

    def test_attacker_elsewhere_cannot_lock_out_an_operator(self) -> None:
        self.operator()
        existing, _ = self.auth.login("sita", OP_PW, DESK)
        for host in range(100, 200):
            self.fail_until_blocked("sita", f"192.168.1.{host}")
        self.assertIsNotNone(self.auth.user_for_token(existing))
        self.auth.login("sita", OP_PW, DESK)
        self.auth.login("sita", OP_PW, "192.168.1.77")  # a machine never used before

    def test_attacker_behind_same_address_cannot_delay_a_known_browser(self) -> None:
        self.operator()
        self.operator("ram")
        _, user = self.auth.login("sita", OP_PW, DESK)
        device = self.auth.remember_device(user)
        self.fail_until_blocked("sita", DESK)
        with self.assertRaises(Throttled):
            self.auth.login("sita", OP_PW, DESK)
        self.auth.login("sita", OP_PW, DESK, device=device)
        # A next-shift user of the same browser is only covered after a login.
        self.fail_until_blocked("ram", DESK)
        with self.assertRaises(Throttled):
            self.auth.login("ram", OP_PW, DESK, device=device)
        self.clock.now += 30
        _, ram = self.auth.login("ram", OP_PW, DESK, device=device)
        self.assertEqual(self.auth.remember_device(ram, device), device)
        self.fail_until_blocked("ram", DESK)
        self.auth.login("ram", OP_PW, DESK, device=device)
        self.auth.login("sita", OP_PW, DESK, device=device)

    def test_known_browser_is_itself_limited_and_expires(self) -> None:
        _, user = self.auth.login("admin", ADMIN_PW, DESK)
        device = self.auth.remember_device(user)
        self.assertEqual(
            self.fail_until_blocked("admin", DESK, device=device), Auth.DEVICE_FREE
        )
        self.clock.now += auth_mod.DEVICE_TTL + 1
        self.assertEqual(self.fail_until_blocked("admin", DESK, device=device), Auth.PAIR_FREE)

    def test_forged_device_gives_nothing(self) -> None:
        user = self.operator()
        forged = "f" * 43
        self.assertEqual(self.fail_until_blocked("sita", ATTACKER, device=forged), Auth.PAIR_FREE)
        self.assertNotEqual(self.auth.remember_device(user, forged), forged)
        self.assertNotEqual(self.auth.remember_device(user, "ip:" + DESK), "ip:" + DESK)

    def test_spraying_names_is_limited_but_regulars_still_get_in(self) -> None:
        self.operator()
        self.auth.login("sita", OP_PW, DESK)
        blocked_at = None
        for i in range(100):
            try:
                self.auth.login(f"user{i}", "wrong-password", DESK)
            except InvalidCredentials:
                continue
            except Throttled:
                blocked_at = i
                break
        self.assertEqual(blocked_at, Auth.IP_FREE)
        self.auth.login("sita", OP_PW, DESK)
        # Her success must not reset the address counter for the sprayer.
        with self.assertRaises(Throttled):
            self.auth.login("user999", "wrong-password", DESK)

    def test_ipv6_rotation_inside_one_network_is_one_origin(self) -> None:
        for i in range(Auth.PAIR_FREE):
            self.wrong("admin", f"2001:db8::{i + 1:x}")
        with self.assertRaises(Throttled):
            self.auth.login("admin", "wrong-password", "2001:db8::ffff")
        self.auth.login("admin", ADMIN_PW, "2001:db8:0:1::1")

    def test_success_and_time_clear_failures(self) -> None:
        self.wrong("admin", DESK, Auth.PAIR_FREE - 1)
        self.auth.login("admin", ADMIN_PW, DESK)
        self.wrong("admin", DESK, Auth.PAIR_FREE - 1)
        self.clock.now += 901
        self.wrong("admin", DESK, Auth.PAIR_FREE - 1)

    def test_parallel_guesses_cannot_exceed_the_limit(self) -> None:
        checked = []
        real = self.auth._verify_hash

        def verify(password: str, stored: str) -> bool:
            checked.append(password)
            time.sleep(0.02)  # keep attempts overlapping
            return real(password, stored)

        self.auth._verify_hash = verify  # type: ignore[method-assign]

        def run(_i: int) -> str:
            try:
                self.auth.login("admin", "wrong-password", ATTACKER)
            except (InvalidCredentials, Throttled) as exc:
                return type(exc).__name__
            return "in"

        with ThreadPoolExecutor(40) as pool:
            results = list(pool.map(run, range(40)))
        self.assertEqual(len(checked), Auth.PAIR_FREE)
        self.assertEqual(results.count("InvalidCredentials"), Auth.PAIR_FREE)
        self.assertEqual(results.count("Throttled"), 40 - Auth.PAIR_FREE)

    def test_parallel_correct_logins_all_succeed(self) -> None:
        with ThreadPoolExecutor(30) as pool:
            tokens = {
                t for t, _ in pool.map(
                    lambda _i: self.auth.login("admin", ADMIN_PW, DESK), range(30)
                )
            }
        self.assertEqual(len(tokens), 30)
        self.assertFalse(self.auth.throttle._buckets)

    def test_hash_flood_leaves_capacity_for_known_browsers(self) -> None:
        _, user = self.auth.login("admin", ADMIN_PW, DESK)
        device = self.auth.remember_device(user)
        self.auth._slot_timeout = 0.05
        slots = self.auth._slots[False]
        self.assertTrue(slots.acquire(blocking=False) and slots.acquire(blocking=False))
        with self.assertRaises(Busy) as cm:
            self.auth.login("admin", ADMIN_PW, "192.168.1.99")
        self.assertEqual(cm.exception.status, 503)
        self.auth.login("admin", ADMIN_PW, DESK, device=device)
        slots.release()
        slots.release()
        self.auth.login("admin", ADMIN_PW, "192.168.1.99")  # Busy was not a failure

    def test_memory_is_bounded(self) -> None:
        self.auth.throttle._max = 50
        for i in range(300):
            self.wrong("admin", f"10.0.{i // 250}.{i % 250 + 1}")
        self.assertLessEqual(len(self.auth.throttle._buckets), 50)


class BasicAuth(AuthCase):
    @staticmethod
    def header(user: str, pwd: str) -> str:
        return "Basic " + base64.b64encode(f"{user}:{pwd}".encode()).decode()

    def test_basic(self) -> None:
        good = self.header("admin", ADMIN_PW)
        self.assertEqual(self.auth.user_for_basic(good, DESK)["username"], "admin")
        for bad in (None, "", "Bearer x", "Basic !!!", "Basic /w==", "Basic YWJj",
                    self.header("admin", "पासवर्ड")):
            self.assertIsNone(self.auth.user_for_basic(bad, DESK))

    def test_cache_skips_hashing_but_not_password_changes(self) -> None:
        good = self.header("admin", ADMIN_PW)
        self.auth.user_for_basic(good, DESK)
        real, calls = self.auth._verify_hash, []
        self.auth._verify_hash = (  # type: ignore[method-assign]
            lambda p, s: calls.append(1) or real(p, s)
        )
        for _ in range(50):
            self.assertIsNotNone(self.auth.user_for_basic(good, DESK))
        self.assertEqual(calls, [])
        self.auth.update_user(1, {"password": "Rotated-password"})
        self.assertIsNone(self.auth.user_for_basic(good, DESK))

    def test_basic_is_throttled_even_when_the_password_is_cached(self) -> None:
        good = self.header("admin", ADMIN_PW)
        self.auth.user_for_basic(good, ATTACKER)
        for _ in range(Auth.PAIR_FREE):
            self.assertIsNone(self.auth.user_for_basic(self.header("admin", "nope"), ATTACKER))
        with self.assertRaises(Throttled):
            self.auth.user_for_basic(good, ATTACKER)
        self.assertIsNotNone(self.auth.user_for_basic(good, DESK))


class Users(AuthCase):
    def test_roles(self) -> None:
        self.assertTrue(has_role({"role": "admin"}, "operator"))
        self.assertTrue(has_role({"role": "supervisor"}, "supervisor"))
        self.assertFalse(has_role({"role": "operator"}, "supervisor"))
        self.assertFalse(has_role(None, "operator"))
        self.assertFalse(has_role({"role": "root"}, "operator"))

    def test_create_validation(self) -> None:
        user = self.operator("Sita.K", display_name="सीता श्रेष्ठ", ext="1001")
        self.assertEqual(
            (user["username"], user["display_name"], user["ext"], user["role"]),
            ("sita.k", "सीता श्रेष्ठ", "1001", "operator"),
        )
        with self.assertRaises(Conflict):
            self.operator("SITA.K")
        for args in (
            ("a b", OP_PW), ("x", OP_PW), ("bad:name", OP_PW), (None, OP_PW), ("\ud800ab", OP_PW),
            ("okname", "short"), ("okname", "aaaaaaaaaaaa"), ("okname", "okname-12345"),
            ("okname", None), ("okname", "change-me-strong-password"), ("okname", OP_PW, "root"),
            ("okname", OP_PW, []), ("okname", OP_PW, "operator", "two\nlines"),
            ("okname", OP_PW, "operator", "", "10;01"),
        ):
            with self.subTest(args=args), self.assertRaises(InvalidInput):
                self.auth.create_user(*args)
        self.assertEqual(len(self.auth.list_users()), 2)

    def test_update_validation(self) -> None:
        user = self.operator()
        for changes in ({}, None, {"username": "x"}, {"enabled": "false"}, {"role": "god"}):
            with self.subTest(changes=changes), self.assertRaises(InvalidInput):
                self.auth.update_user(user["id"], changes)
        for missing in (999, "x", None, 2**80):
            with self.assertRaises(NotFound):
                self.auth.update_user(missing, {"ext": "1002"})
            with self.assertRaises(NotFound):
                self.auth.delete_user(missing)

    def test_last_admin_is_protected(self) -> None:
        for changes in ({"role": "operator"}, {"enabled": False}):
            with self.assertRaises(Conflict):
                self.auth.update_user(1, changes)
        with self.assertRaises(Conflict):
            self.auth.delete_user(1)
        off = self.operator("spare", role="admin")
        self.auth.update_user(off["id"], {"enabled": False})
        with self.assertRaises(Conflict):  # a disabled admin does not count
            self.auth.delete_user(1)

    def test_concurrent_demotion_leaves_one_admin(self) -> None:
        ids = [1] + [self.operator(f"boss{i}", role="admin")["id"] for i in range(7)]

        def demote(uid: int) -> bool:
            try:
                self.auth.update_user(uid, {"role": "operator"})
                return True
            except Conflict:
                return False

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(demote, ids))
        self.assertEqual(results.count(False), 1)
        self.assertEqual([u["role"] for u in self.auth.list_users()].count("admin"), 1)

    def test_delete_ends_sessions(self) -> None:
        user = self.operator()
        token, _ = self.auth.login("sita", OP_PW, DESK)
        self.auth.delete_user(user["id"], "admin", DESK)
        self.assertIsNone(self.auth.user_for_token(token))


class AuditLog(AuthCase):
    def test_changes_are_recorded_without_secrets(self) -> None:
        admin = self.auth.list_users()[0]
        user = self.auth.create_user("sita", OP_PW, actor=admin, ip=DESK)
        self.auth.update_user(
            user["id"], {"role": "supervisor", "password": "Secret-value-9"}, admin, DESK
        )
        self.auth.delete_user(user["id"], admin, DESK)
        rows = self.auth.list_audit()
        self.assertEqual(
            [r["action"] for r in rows], ["user.delete", "user.update", "user.create", "user.create"]
        )
        self.assertEqual((rows[0]["username"], rows[0]["ip"]), ("admin", DESK))
        self.assertIn("supervisor", rows[1]["detail"])
        self.assertNotIn("Secret-value-9", str(rows))

    def test_failed_change_leaves_no_entry(self) -> None:
        before = self.actions()
        with self.assertRaises(Conflict):
            self.auth.delete_user(1)
        self.assertEqual(self.actions(), before)
        self.assertFalse(self.db._conn.in_transaction)

    def test_password_typed_as_username_is_not_stored(self) -> None:
        self.wrong("My-Real-Passw0rd", DESK)
        self.assertNotIn("passw0rd", str(self.auth.list_audit()).lower())

    def test_paging_and_cleaning(self) -> None:
        for i in range(5):
            self.assertTrue(self.auth.audit("admin", "call.spy", f"100{i}", "a\r\nb\ud800", DESK))
        page = self.auth.list_audit(2)
        self.assertEqual([r["target"] for r in page], ["1004", "1003"])
        self.assertNotIn("\n", page[0]["detail"])
        self.assertEqual(
            [r["target"] for r in self.auth.list_audit("2", str(page[-1]["id"]))], ["1002", "1001"]
        )
        for bad in (("x", None), (5, "y"), (5, -1), (5, 2**70)):
            with self.assertRaises(InvalidInput):
                self.auth.list_audit(*bad)

    def test_append_only(self) -> None:
        for sql in ("DELETE FROM audit_log", "UPDATE audit_log SET username = 'x'"):
            with self.assertRaises(sqlite3.DatabaseError):
                self.db._conn.execute(sql)
        self.db._conn.rollback()

    def test_failure_flood_is_summarised(self) -> None:
        for i in range(100):
            self.wrong("admin", f"10.1.0.{i + 1}")
        self.assertEqual(self.actions().count("login.failed"), auth_mod.AUDIT_FAILURES_PER_MINUTE)
        self.clock.now += 60
        self.wrong("admin", "10.1.1.1")
        self.assertIn("70 earlier failures", self.auth.list_audit(1)[0]["detail"])


class RealCost(AuthCase):
    def test_default_parameters_and_upgrade_of_old_hashes(self) -> None:
        self.auth = Auth(self.db, "admin", ADMIN_PW, clock=self.clock)
        self.auth.login("admin", ADMIN_PW, DESK)  # stored with FAST, upgraded now
        stored = self.db._conn.execute("SELECT password_hash FROM auth_users").fetchone()[0]
        self.assertTrue(stored.startswith("scrypt$16384$8$5$"))
        self.auth.login("admin", ADMIN_PW, DESK)


if __name__ == "__main__":
    unittest.main()
