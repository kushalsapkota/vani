"""Tests for phone-setup.sh and set-cisco-phone.sh.

No test touches the network or the repository's tftp/ folder. The scripts run with a
private PATH: curl, ip, sudo and dnsmasq are stubs, and every other tool is a wrapper
that logs its arguments, so a password passed to any program is detected.
"""
import os
import pty
import re
import select
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash")
MAC = "00AABBCCDDEE"
SECRET = "Gk7-pQ2&<x>\"'$HOME\\1"
TOOLS = ("awk sed tr cut head cat mktemp mv cp cmp chmod chgrp mkdir rm date basename dirname "
         "python3 clear id hostname").split()

PAGE = (
    "<TR><TD><B>MAC Address</B></TD><td width=20></TD><TD><B>{mac}</B></TD></TR>\n"
    "<TR><TD><B>Phone DN</B></TD><td width=20></TD><TD><B>1009</B></TD></TR>\n"
    "<TR><TD><B>Version</B></TD><td width=20></TD><TD><B>{load}</B></TD></TR>\n"
    "<TR><TD><B>Model Number</B></TD><td width=20></TD><TD><B>CP-7945G{junk}</B></TD></TR>\n"
)


@unittest.skipUnless(BASH, "bash is needed")
class PhoneScriptCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.tftp = self.dir / "tftp"
        self.backups = self.dir / "backups"
        self.log = self.dir / "argv.log"
        self.log.touch()
        for tool in TOOLS:
            real = shutil.which(tool)
            if real:
                # The caller's PATH is restored so that a tool which is itself a shim finds its target.
                self.stub(tool, f'PATH={shlex.quote(os.environ["PATH"])} exec {shlex.quote(real)} "$@"')
        self.stub("bash", f'exec {BASH} "$@"')
        self.stub("ip", 'echo "192.0.2.10 dev lan src 192.0.2.5 uid 1000"')
        self.stub("dnsmasq", "exit 0")
        self.stub("sudo", "exit 0")
        self.phone_page()

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f'#!{BASH}\nprintf \'%s\\n\' "{name} $*" >>"{self.log}"\n{body}\n')
        path.chmod(0o755)

    def phone_page(self, mac=MAC, load="SIP45.9-4-2SR3-1S", junk=""):
        page = self.dir / "page.html"
        page.write_text(PAGE.format(mac=mac, load=load, junk=junk))
        self.stub("curl", f'exec {shutil.which("cat")} "{page}"')

    def env(self, **extra):
        return {"PATH": str(self.bin), "HOME": str(self.dir), "LANG": "C.UTF-8", "TERM": "dumb",
                "VANI_TFTP_DIR": str(self.tftp), "VANI_TFTP_BACKUP_DIR": str(self.backups),
                "VANI_SETUP_UI": "text", **extra}

    def run_cisco(self, *args, stdin=SECRET + "\n", **env):
        # A new session has no terminal, so the script can never wait for a person.
        return subprocess.run([BASH, str(ROOT / "set-cisco-phone.sh"), *args], input=stdin, text=True,
                              capture_output=True, env=self.env(**env), start_new_session=True, timeout=30)

    def write(self, *options, secret=SECRET, ext="1001", **env):
        return self.run_cisco("--yes", *options, "192.0.2.10", ext, "-", "192.0.2.20",
                              stdin=secret + "\n", **env)

    def terminal(self, script, args, steps, **env):
        """Run on a pseudo-terminal; steps are (text to wait for, reply)."""
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(BASH, [BASH, str(ROOT / script), *args], self.env(**env))
        out, seen, steps = "", 0, list(steps)
        deadline = time.time() + 15
        try:
            while time.time() < deadline:
                if steps and steps[0][0] in out[seen:]:
                    seen = out.index(steps[0][0], seen) + len(steps[0][0])
                    time.sleep(0.05)
                    os.write(fd, (steps.pop(0)[1] + "\n").encode())
                    continue
                if not select.select([fd], [], [], 0.5)[0]:
                    continue
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    data = b""
                if not data:
                    break
                out += data.decode("utf-8", "replace")
            else:
                os.kill(pid, 9)
                self.fail(f"timed out waiting for {steps[:1]}:\n{out}")
        finally:
            _, status = os.waitpid(pid, 0)
            os.close(fd)
        self.assertEqual(steps, [], out)
        return os.waitstatus_to_exitcode(status), out

    @property
    def config(self):
        return self.tftp / f"SEP{MAC}.cnf.xml"

    def value(self, tag, path=None):
        return ET.parse(path or self.config).find(f".//{tag}").text

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)


class SetCiscoPhoneTests(PhoneScriptCase):
    def test_config_round_trips_special_characters(self):
        r = self.write("--port", "5070")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.value("authPassword"), SECRET)
        self.assertEqual(self.value("authName"), "1001")
        self.assertEqual(self.value("processNodeName"), "192.0.2.20")
        for tag in ("sipPort", "port", "voipControlPort"):
            self.assertEqual(self.value(tag), "5070")
        self.assertEqual(self.value("loadInformation"), "SIP45.9-4-2SR3-1S")
        self.assertEqual(ET.parse(self.tftp / "XMLDefault.cnf.xml").getroot().tag, "Default")
        self.assertEqual(ET.parse(self.tftp / "dialplan.xml").getroot().tag, "DIALTEMPLATE")

    def test_secret_never_reaches_output_or_process_arguments(self):
        for env, stdin in (({}, SECRET + "\n"), ({"VANI_SIP_SECRET": SECRET}, "")):
            arg = "-" if stdin else ""
            r = self.run_cisco("--yes", "192.0.2.10", "1001", arg, "192.0.2.20", stdin=stdin, **env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.value("authPassword"), SECRET)
            ssh = self.value("sshPassword")
            for text in (r.stdout, r.stderr, self.log.read_text()):
                self.assertNotIn(SECRET, text)
                self.assertNotIn(ssh, text)

    def test_password_argument_still_works_with_a_warning(self):
        r = self.run_cisco("--yes", "192.0.2.10", "1001", SECRET, "192.0.2.20", "192.0.2.6")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("process list", r.stderr)
        self.assertIn("192.0.2.6", r.stdout)
        self.assertEqual(self.value("authPassword"), SECRET)

    def test_weak_or_unusable_passwords_are_refused(self):
        for bad in ("", "1001", "vani1001", "VANI1001", "12345678", "aaaaaaaaaaaa", "has space here",
                    "tab\there123", "पासवर्ड१२३४५", "x1Y" * 30):
            with self.subTest(bad):
                r = self.write(secret=bad)
                self.assertEqual(r.returncode, 1)
                self.assertIn("password", r.stderr)
                self.assertFalse(self.tftp.exists())

    def test_missing_password_is_an_error_not_a_default(self):
        r = self.run_cisco("--yes", "192.0.2.10", "1001", stdin="")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no SIP password given", r.stderr)
        self.assertFalse(self.tftp.exists())

    def test_invalid_arguments_are_refused_before_contacting_anything(self):
        good = ["192.0.2.10", "1001", "-", "192.0.2.20", "192.0.2.5"]
        cases = [(0, "192.0.2.256"), (0, "192.0.2"), (0, "127.0.0.1"), (0, "192.0.2.010"), (0, "a/../b"),
                 (1, "100"), (1, "700"), (1, "10 01"), (1, "1001</name>"), (1, "1001\n5"),
                 (3, "192.0.2.300"), (3, "pbx<x>"), (3, "192.0.2.10"), (3, "localhost"), (4, "224.0.0.1")]
        for index, bad in cases:
            with self.subTest(bad):
                args = list(good)
                args[index] = bad
                r = self.run_cisco("--yes", *args)
                self.assertEqual(r.returncode, 1)
                self.assertIn("Error:", r.stderr)
        for option in (["--port", "0"], ["--port", "65536"], ["--port", "x"], ["--mac", "00AABBCCDDEG"],
                       ["--mac", "00:00:00:00:00:00"]):
            with self.subTest(option):
                self.assertEqual(self.run_cisco("--yes", *option, *good).returncode, 1)
        self.assertNotIn("curl ", self.log.read_text())
        self.assertFalse(self.tftp.exists())

    def test_refuses_without_confirmation(self):
        r = self.run_cisco("192.0.2.10", "1001", "-", "192.0.2.20")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--yes", r.stderr)
        self.assertFalse(self.tftp.exists())

    def test_check_shows_plan_and_writes_nothing(self):
        r = self.run_cisco("--check", "192.0.2.10", "1001", "", "192.0.2.20", stdin="")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(MAC, r.stdout)
        self.assertIn("nothing was changed", r.stdout)
        self.assertFalse(self.tftp.exists())

    def test_terminal_prompt_hides_password_and_no_cancels(self):
        args = ["192.0.2.10", "1001", "", "192.0.2.20"]
        code, out = self.terminal("set-cisco-phone.sh", args, [("SIP password", SECRET), ("[y/N]", "")])
        self.assertEqual(code, 1)
        self.assertIn("Nothing was changed", out)
        self.assertNotIn(SECRET, out)
        self.assertFalse(self.tftp.exists())
        code, out = self.terminal("set-cisco-phone.sh", args, [("SIP password", SECRET), ("[y/N]", "y")])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.value("authPassword"), SECRET)

    def test_files_are_private_and_old_config_is_backed_up(self):
        self.tftp.mkdir()
        self.tftp.chmod(0o775)
        old = "<device><sshPassword>cisco</sshPassword><authName>1005</authName></device>"
        self.config.write_text(old)
        dialplan = self.tftp / "dialplan.xml"
        dialplan.write_text("<DIALTEMPLATE><!-- mine --></DIALTEMPLATE>")
        r = self.write()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("REPLACES", r.stdout)
        self.assertIn("1005", r.stdout)
        saved = list(self.backups.iterdir())
        self.assertEqual([p.read_text() for p in saved], [old])
        self.assertIn("mine", dialplan.read_text())
        self.assertEqual(self.mode(self.tftp), 0o700)
        self.assertEqual(self.mode(self.backups), 0o700)
        for path in (*saved, self.config, self.tftp / "XMLDefault.cnf.xml"):
            self.assertEqual(self.mode(path), 0o600, path)
        # "cisco" is replaced, then the new password is kept; an identical run makes no backup.
        ssh = self.value("sshPassword")
        self.assertRegex(ssh, r"^[A-Za-z0-9]{16}$")
        self.assertEqual(self.write().returncode, 0)
        self.assertEqual(self.value("sshPassword"), ssh)
        self.assertEqual(len(list(self.backups.iterdir())), 1)
        # Two changes within one second keep separate backups.
        for port in ("5071", "5072"):
            self.assertEqual(self.write("--port", port).returncode, 0)
        self.assertEqual(len([p for p in self.backups.iterdir() if p.name.startswith("SEP")]), 3)
        self.assertEqual(list(self.tftp.glob(".new.*")), [])

    def test_backup_inside_tftp_folder_is_refused(self):
        r = self.write(VANI_TFTP_BACKUP_DIR=str(self.tftp / "old"))
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.tftp.exists())

    def test_failed_backup_leaves_old_config(self):
        self.tftp.mkdir()
        self.config.write_text("<device/>")
        self.backups.write_text("a file, not a folder")
        r = self.write()
        self.assertEqual(r.returncode, 1)
        self.assertIn("backup folder", r.stderr)
        self.assertEqual(self.config.read_text(), "<device/>")
        self.assertEqual(list(self.tftp.glob(".new.*")), [])

    def test_group_option_lets_another_tftp_server_read(self):
        r = self.write(VANI_TFTP_GROUP=str(os.getgid()))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode(self.tftp), 0o750)
        for path in self.tftp.iterdir():
            self.assertEqual(self.mode(path), 0o640)

    def test_warns_when_extension_is_on_another_phone(self):
        self.tftp.mkdir()
        (self.tftp / "SEP001122334455.cnf.xml").write_text("<a><authName>1001</authName></a>")
        self.assertIn("already set on another phone", self.write().stderr)
        self.assertNotIn("already set on another phone", self.write(ext="1002").stderr)

    def test_wrong_phone_at_address_is_refused(self):
        r = self.write("--mac", "001122334455")
        self.assertEqual(r.returncode, 1)
        self.assertIn(MAC, r.stderr)
        self.assertFalse(self.tftp.exists())

    def test_mac_is_found_in_other_table_layouts(self):
        for markup in ("MAC Address</TD><TD></TD><B>%s</B>", "MAC Address</B></TD>\n<TD>&nbsp;</TD>\n<TD>%s</TD>",
                       "MAC Address</B></TD><td width=20></TD><TD><B>%s</B>"):
            with self.subTest(markup):
                (self.dir / "page.html").write_text("<HTML><TR><TD><B>" + markup % MAC + "</TR></HTML>")
                r = self.run_cisco("--check", "192.0.2.10", "1001", "", "192.0.2.20", stdin="")
                self.assertIn(MAC, r.stdout, r.stderr)

    def test_unreachable_phone_explains_and_accepts_mac(self):
        self.stub("curl", "exit 28")
        r = self.write()
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not answer in time", r.stderr)
        r = self.write("--mac", "00:aa:bb:cc:dd:ee")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.config.exists())

    def test_undetected_local_ip_explains(self):
        self.stub("ip", "exit 2")
        self.assertIn("5th argument", self.write().stderr)

    def test_hostile_phone_page_is_not_trusted(self):
        self.phone_page(load="SIP45&amp;$(touch x)", junk="\x1b[2J")
        r = self.write()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("\x1b", r.stdout + r.stderr)
        self.assertEqual(self.value("loadInformation"), "SIP45.9-3-1SR4-1S")

    def test_time_zone(self):
        r = self.write()
        self.assertEqual(self.value("timeZone"), "India Standard Time")
        self.assertIn("15 minutes BEHIND", r.stderr)
        r = self.write(VANI_PHONE_TIMEZONE="Nepal Standard Time", VANI_NTP_SERVER="192.0.2.30")
        self.assertEqual(self.value("timeZone"), "Nepal Standard Time")
        self.assertEqual(self.value("ntp/name"), "192.0.2.30")
        self.assertNotIn("BEHIND", r.stderr)


class PhoneSetupTests(PhoneScriptCase):
    def settings(self, secret=SECRET, ext="1002"):
        return [("Select:", "1"), ("set this on the phone", "192.0.2.10"), ("PBX IP", "192.0.2.20"),
                ("SIP port", ""), ("Extension / SIP", ext), ("SIP password", secret),
                ("TFTP server IP", ""), ("Phone MAC", "")]

    def test_generate_through_menu(self):
        code, out = self.terminal("phone-setup.sh", [], [
            *self.settings(), ("Select:", "3"), ("[y/N]", "y"), ("Config Generated", ""),
            ("Select:", "7"), ("Select:", "6"), ("Select:", "0")])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.value("authName"), "1002")
        self.assertEqual(self.value("authPassword"), SECRET)
        self.assertEqual(self.mode(self.config), 0o600)
        self.assertNotIn(SECRET, out)
        self.assertNotIn(SECRET, self.log.read_text())

    def test_declining_changes_nothing(self):
        _, out = self.terminal("phone-setup.sh", [], [
            *self.settings(), ("Select:", "3"), ("[y/N]", "n"), ("Nothing was changed", ""), ("Select:", "0")])
        self.assertFalse(self.tftp.exists(), out)

    def test_weak_and_missing_passwords_write_nothing(self):
        self.terminal("phone-setup.sh", [], [
            ("Select:", "3"), ("SIP password", ""), ("Nothing was written", ""),
            *self.settings(secret="1002"), ("Select:", "3"), ("too easy to guess", ""), ("Select:", "0")])
        self.assertFalse(self.tftp.exists())

    def test_bad_value_is_asked_again(self):
        steps = self.settings()
        steps.insert(1, ("set this on the phone", "999.1.1.1"))
        _, out = self.terminal("phone-setup.sh", [], [*steps, ("Select:", "0")])
        self.assertIn("cannot be used", out)

    def test_end_of_input_exits(self):
        r = subprocess.run([BASH, str(ROOT / "phone-setup.sh")], stdin=subprocess.DEVNULL, text=True,
                           capture_output=True, env=self.env(), start_new_session=True, timeout=20)
        self.assertEqual(r.returncode, 0)

    @unittest.skipIf(os.geteuid() == 0, "the TFTP option refuses to run as root")
    def test_tftp_server_command(self):
        self.tftp.mkdir()
        self.terminal("phone-setup.sh", [], [
            ("Select:", "5"), ("[y/N]", "n"), ("Select:", "5"), ("[y/N]", "y"),
            ("Press Enter", ""), ("Select:", "0")])
        calls = re.findall(r"^sudo .*", self.log.read_text(), re.M)
        self.assertEqual(len(calls), 1)
        for part in ("--conf-file=/dev/null", "--listen-address=192.0.2.5", "--port=0", f"--tftp-root={self.tftp}"):
            self.assertIn(part, calls[0])

    def test_whiptail_never_receives_the_password(self):
        self.stub("whiptail", f'''
n=$(cat "{self.dir}/n" 2>/dev/null || echo 0)
case "$*" in
  *--menu*) n=$((n + 1)); echo $n >"{self.dir}/n"
    case $n in 1) printf 3 >&2;; 2) printf 7 >&2;; *) printf 0 >&2;; esac ;;
  *--passwordbox*) cat "{self.dir}/secret" >&2 ;;
esac''')
        (self.dir / "secret").write_text(SECRET)
        r = subprocess.run([BASH, str(ROOT / "phone-setup.sh")], stdin=subprocess.DEVNULL, text=True,
                           capture_output=True, env=self.env(VANI_SETUP_UI=""), start_new_session=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.value("authPassword"), SECRET)
        log = self.log.read_text()
        self.assertIn("whiptail --title Summary", log)
        self.assertNotIn(SECRET, log)


if __name__ == "__main__":
    unittest.main()
