"""Tests for vani.validation, including a round trip through the config generator."""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest

from vani import validation as v
from vani.asterisk_gen import render_extensions_conf, render_pjsip_conf
from vani.db import Database

CONTROLS = ["\n", "\r", "\r\n", "\x00", "\t", "\x1b", "\x7f", "\x85", "\u2028", "\u2029"]


def parse_conf(text: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """Read a config the way Asterisk does: strip comments, '=>' equals '='."""
    sections: list[tuple[str, list[tuple[str, str]]]] = []
    for raw in text.split("\n"):
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            sections.append((line[1 : line.index("]")], []))
            continue
        key, val = line.split("=", 1)
        sections[-1][1].append((key.strip(), val.removeprefix(">").strip()))
    return sections


class ValidationCase(unittest.TestCase):
    def rejects(self, func, *values, **kwargs) -> None:
        for value in values:
            with self.subTest(func=func.__name__, value=value):
                with self.assertRaises(ValueError) as cm:
                    func(value, **kwargs)
                self.assertRegex(str(cm.exception), r"^[A-Z0-9].{10,}")
                self.assertNotIn("\n", str(cm.exception))


class TestEveryValidator(ValidationCase):
    def test_control_characters_and_wrong_types(self) -> None:
        good = {
            v.config_safe: "abc",
            v.ext_number: "1001",
            v.hunt_number: "100",
            v.display_name: "Desk",
            v.extension_name: "Desk",
            v.sip_password: "Abcdef123",
            v.login_password: "correct horse battery",
            v.host: "pbx.example.np",
            v.port: "5060",
            v.phone_number: "9841000100",
            v.dial_target: "9841000100",
            v.timeout: "12",
            v.date: "2026-01-31",
        }
        for func, value in good.items():
            func(value)
            for ctl in CONTROLS:
                self.rejects(func, value + ctl, ctl + value, value[:2] + ctl + value[2:])
            self.rejects(func, None, True, 1.5, [], {}, b"1001", "\ud800")
        self.rejects(lambda x: v.choice(x, ["LOW"]), "LOW\n", None, 1)
        for ctl in CONTROLS:
            for pair in ((f"u{ctl}", "p"), ("u", f"p{ctl}")):
                with self.assertRaises(ValueError):
                    v.trunk_credentials(*pair)


class TestNumbers(ValidationCase):
    def test_ext_number(self) -> None:
        for value in ("1000", " 1001 ", 1099, "201", "2001", "10011", "654321", "80000", "7000"):
            self.assertEqual(v.ext_number(value), str(value).strip())
        self.rejects(
            v.ext_number, "", "10", "1234567", "0100", "001", "700", "800000", "899999", "1001-web", "a b", "_10XX", "१००१", "１００１"
        )

    def test_hunt_number(self) -> None:
        for value in ("100", "101", "102", "103", "112", "1100", "1001", "80000", 100):
            self.assertEqual(v.hunt_number(value), str(value))
        self.rejects(
            v.hunt_number, "", "10", "011", "_X.", "s", "700", "812345", "1234567", "100,1", "१००"
        )

    def test_hunt_members(self) -> None:
        self.assertEqual(v.hunt_members(["1003", 1001]), ["1003", "1001"])
        self.rejects(v.hunt_members, None, [], "1001", {"1001": 1}, ["1001", "1001"], ["700"], [None])

    def test_phone_number(self) -> None:
        for raw, clean in {
            "100": "100",
            "9841000100": "9841000100",
            "+977 984-100-0100": "+9779841000100",
            "(01) 555.1234": "015551234",
        }.items():
            self.assertEqual(v.phone_number(raw), clean)
        self.rejects(
            v.phone_number, "", "12", "+100", "1" * 16, "98+41000100", "*811001", "101 EXTRA ARGS", "$(id)", "Unknown"
        )

    def test_dial_target(self) -> None:
        for value in ("101", "1004", "700", "5551234", "015551234", "9841000100", "+9779841000100"):
            self.assertEqual(v.dial_target(value), value)
        self.assertEqual(v.dial_target("555-1234"), "5551234")
        self.assertEqual(v.dial_target("+977 984-1000100"), "+9779841000100")
        self.rejects(v.dial_target, "+100", "98+41000100", "#1", "*811001", "101@from-internal", "101 1", "101-102")

    def test_timeout_and_port(self) -> None:
        self.assertEqual([v.timeout(x) for x in (3, "12", 60)], [3, 12, 60])
        self.rejects(v.timeout, 2, 61, -5, "", "x", "1_0", "1e1", "१२", 10**30)
        self.assertEqual([v.port(x) for x in (1, "5060", 65535)], [1, 5060, 65535])
        self.rejects(v.port, 0, 65536, 99999999, -1, "abc", "", "+5060")


class TestNames(ValidationCase):
    def test_accepts_real_names(self) -> None:
        for name in (
            "Phone 1 - Dispatch Desk 1",
            "Police (Kathmandu), Ward 5/6 & Women's Cell",
            "नेपाल प्रहरी नियन्त्रण",
            "गर्\u200dयो",
            "क्\u200cष",
            "IP Phone (SIP)",
        ):
            self.assertEqual(v.display_name(name), name)
        self.assertEqual(v.display_name("  Desk   1 "), "Desk 1")

    def test_rejects_config_syntax(self) -> None:
        for ch in ';\\"`<>${}[]':
            self.rejects(v.display_name, f"Desk {ch} 1")
        self.rejects(
            v.display_name,
            "P\nexten => 999,1,System(id)",
            "${SHELL(id)}",
            "Desk \u037e x",  # NFC turns this into ';'
            "Desk \u1fef x",  # and this into '`'
            "Desk \u202e1",
            "Desk\u200b",
            "\ufeffDesk",
            "",
            "   ",
            "---",
            "\u200d\u200c",
            "x" * 65,
        )

    def test_extension_name_fits_caller_id_buffer(self) -> None:
        self.assertEqual(v.extension_name("क" * 26), "क" * 26)
        self.rejects(v.extension_name, "क" * 27)
        self.assertEqual(v.display_name("क" * 64), "क" * 64)

    def test_note_text(self) -> None:
        self.assertEqual(v.note_text(" a\r\nb\rc\td; ${x} <b> "), "a\nb\nc\td; ${x} <b>")
        self.assertEqual(v.note_text("\ufeffआगो\u200e लाग्यो"), "आगो लाग्यो")
        self.assertEqual(v.note_text("x" * 4000), "x" * 4000)
        self.rejects(v.note_text, "", " \n ", "\u200d", "a\x00b", "a\x1b[31m", "\ud800", "x" * 4001, None, 5)


class TestTrunks(ValidationCase):
    def test_host(self) -> None:
        for raw, clean in {
            "192.168.1.10": "192.168.1.10",
            "127.0.0.1": "127.0.0.1",
            " SIP.Example.com.np ": "sip.example.com.np",
            "gxw4104": "gxw4104",
            "3cx.example": "3cx.example",
        }.items():
            self.assertEqual(v.host(raw), clean)
        self.rejects(
            v.host,
            "", "10.0.0.0/0", "0.0.0.0", "255.255.255.255", "224.0.0.1", "256.1.1.1", "10.1", "123",
            "sip:host", "host:5060", "::1", "[::1]", "a b", "a,b", "-a.com", "a-.com", "a..b", "a.",
            "a_b", "host;x", "नेपाल", "a" * 64, ".".join(["a" * 60] * 5),
        )

    def test_credentials(self) -> None:
        self.assertEqual(v.trunk_credentials("", ""), ("", ""))
        self.assertEqual(v.trunk_credentials(None, None), ("", ""))
        self.assertEqual(v.trunk_credentials(" u.1+a@telco ", "=p$<&'\"x"), ("u.1+a@telco", "=p$<&'\"x"))
        for pair in (
            ("u", ""), ("", "p"), ("u v", "p"), ("u;v", "p"), ("u" * 65, "p"), ("u", "a;b"), ("u", "a\\b"),
            ("u", "a b"), ("u", ">ab"), ("u", "पास"), ("u", "x" * 129), (1, "p"), ("u", 1),
        ):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                v.trunk_credentials(*pair)


class TestPasswords(ValidationCase):
    def test_sip_password(self) -> None:
        self.assertEqual(v.sip_password("aB3!@#%^*_+=.~-"), "aB3!@#%^*_+=.~-")
        self.assertEqual(v.sip_password("vani1001"), "vani1001")
        self.assertEqual(v.sip_password("vani1002x", ext="1001"), "vani1002x")
        self.rejects(v.sip_password, "", "1001", "short12", "x" * 8, "abcd;efgh", "abc defgh", "x1y2z3" * 11)
        self.rejects(v.sip_password, "vani1001", "VANI1001", ext="1001")

    def test_login_password(self) -> None:
        for good in ("correct horse battery", "नेपाल प्रहरी १००", "admin-Kx82mq"):
            self.assertEqual(v.login_password(good, "admin"), good)
        self.rejects(
            v.login_password, "short", "a" * 12, "x1y2z3" * 22, "change-me-strong-password", "Admin12345", username="admin"
        )

    def test_messages_do_not_leak_secrets(self) -> None:
        for call in (
            lambda: v.sip_password("hunter2;secret"),
            lambda: v.login_password("hunter2\nsecret"),
            lambda: v.trunk_credentials("u", "hunter2;secret"),
        ):
            with self.assertRaises(ValueError) as cm:
                call()
            self.assertNotIn("hunter2", str(cm.exception))

    def test_strong_password(self) -> None:
        made = {v.strong_password() for _ in range(300)}
        self.assertEqual(len(made), 300)
        for pwd in made:
            self.assertEqual(len(pwd), 16)
            self.assertEqual(v.sip_password(pwd, ext="1001"), pwd)
            self.assertEqual(v.login_password(pwd, "admin"), pwd)
            self.assertFalse(set(pwd) & set("0O1lI"))
        self.assertEqual(len(v.strong_password(64)), 64)
        self.rejects(v.strong_password, 8, 65)


class TestDatesAndChoices(ValidationCase):
    def test_date(self) -> None:
        self.assertEqual(v.date(" 2028-02-29 "), "2028-02-29")
        self.rejects(
            v.date, "", "2026-02-29", "2026-13-01", "20260131", "2026-1-1", "31/01/2026", "2083-09-13", "2026-01-31T00:00"
        )

    def test_date_range_is_whole_nepal_days(self) -> None:
        start, before = v.date_range("2026-01-31", "2026-01-31")
        self.assertEqual(before - start, 86400)
        self.assertEqual(
            dt.datetime.fromtimestamp(start, dt.timezone.utc).isoformat(), "2026-01-30T18:15:00+00:00"
        )
        self.assertEqual(v.date_range(None, ""), (None, None))
        self.assertEqual(v.date_range("2026-01-31", None), (start, None))
        for pair in (("2026-02-01", "2026-01-31"), ("x", ""), ("", "2026-02-30")):
            with self.assertRaises(ValueError):
                v.date_range(*pair)

    def test_choice(self) -> None:
        self.assertEqual(v.choice(" low ", ("LOW", "HIGH"), "Priority"), "LOW")
        with self.assertRaisesRegex(ValueError, "Priority must be one of: LOW, HIGH"):
            v.choice("URGENT", ("LOW", "HIGH"), "Priority")


class TestAgainstDatabaseAndGenerator(ValidationCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(os.path.join(self.tmp.name, "v.db"))
        self.addCleanup(self.db.close)

    def test_existing_defaults_are_accepted(self) -> None:
        exts = self.db.list_extensions()
        groups = self.db.list_hunt_groups()
        self.assertTrue(exts and groups)
        for e in exts:
            self.assertEqual(v.ext_number(e["ext"]), e["ext"])
            self.assertEqual(v.extension_name(e["name"]), e["name"])
            self.assertEqual(v.display_name(e["device_type"]), e["device_type"])
            self.assertEqual(v.sip_password(e["password"]), e["password"])
        for g in groups:
            self.assertEqual(v.hunt_number(g["number"]), g["number"])
            self.assertEqual(v.display_name(g["name"]), g["name"])
            self.assertEqual(v.timeout(g["ring_timeout"]), g["ring_timeout"])
            members = [m["ext"] for m in g["members"]]
            self.assertEqual(v.hunt_members(members), members)
        for p in self.db.list_forward_presets():
            self.assertEqual(v.display_name(p["label"]), p["label"])
            self.assertEqual(v.dial_target(p["target_number"]), p["target_number"])

    def test_accepted_values_render_intact(self) -> None:
        """The most awkward accepted values add only the expected sections and lines."""
        ext_name = v.extension_name("डेस्क (५), A/B & C's #=!")
        ext_pwd = v.sip_password("=#aB3!@%^*_+.~-", ext="1050")
        self.db.add_extension(v.ext_number("1050"), ext_name, ext_pwd)
        user, pwd = v.trunk_credentials("977+1@telco", "=a>b$\"'[x]{#}")
        self.db.add_trunk(
            v.display_name("NTC मुख्य"), v.host("sip.ntc.example"), v.port("5080"), user, pwd
        )
        group_name = v.display_name("महिला सेल (२४/७), Women's & Children's #1")
        self.db.create_hunt_group(v.hunt_number("104"), group_name, v.timeout(20), v.hunt_members(["1050"]))

        pjsip = parse_conf(render_pjsip_conf(self.db))
        self.assertEqual([s for s, _ in pjsip].count("1050"), 3)
        endpoint, auth, _aor = (items for name, items in pjsip if name == "1050")
        self.assertIn(("callerid", f'"{ext_name}" <1050>'), endpoint)
        self.assertIn(("password", ext_pwd), auth)
        trunk_auth = next(dict(i) for n, i in pjsip if n == "trunk-1-auth")
        self.assertEqual((trunk_auth["username"], trunk_auth["password"]), (user, pwd))
        identify = next(dict(i) for n, i in pjsip if n == "trunk-1-identify")
        self.assertEqual(identify["match"], "sip.ntc.example")

        # Compared with plain names, nothing but the names may differ. This does
        # not depend on which sections or directives the generator emits.
        def shape() -> list[list[tuple[str, int]]]:
            return [
                [(name, len(items)) for name, items in parse_conf(render(self.db))]
                for render in (render_pjsip_conf, render_extensions_conf)
            ]

        awkward = shape()
        self.db.update_hunt_group("104", name="Plain")
        with self.db._lock:
            self.db._conn.execute("UPDATE extensions SET name = 'Plain' WHERE ext = '1050'")
            self.db._conn.commit()
        self.assertEqual(shape(), awkward)


if __name__ == "__main__":
    unittest.main()
