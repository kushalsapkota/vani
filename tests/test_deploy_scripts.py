"""Tests for docker-entrypoint.sh, vani.sh and install.sh.

Docker, Asterisk and the firewall are stub commands on a private PATH: this proves the
logic of the scripts, not that the image builds or that Asterisk routes calls.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

ASTERISK_STUB = r"""#!/usr/bin/env bash
if [ "$1" = -rx ]; then
  case "$2" in
    "core show uptime") [ -e "$STUB/asterisk.pid" ] && kill -0 "$(cat "$STUB/asterisk.pid")" ;;
  esac
  exit
fi
echo $$ >"$STUB/asterisk.pid"
echo start >>"$STUB/asterisk.starts"
cp "$VANI_ASTERISK_DIR/pjsip.conf" "$STUB/pjsip.at-start" 2>/dev/null
trap 'echo term >>"$STUB/asterisk.term"; exit 0' TERM
while :; do sleep 0.05; done
"""

# Runs real Python, except for the long-running web server.
PYTHON_STUB = r"""#!/usr/bin/env bash
if [ "$1 $2" = "-m vani.server" ]; then
  if [ -e "$STUB/web.hang" ]; then trap '' TERM; fi
  printf '%s' "$VANI_ADMIN_PASS" >"$STUB/web.admin"
  printf '%s' "$VANI_AMI_SECRET" >"$STUB/web.ami"
  echo $$ >"$STUB/web.pid"
  echo start >>"$STUB/web.starts"
  if [ -e "$STUB/web.crash" ]; then exit 3; fi
  while :; do sleep 0.05; done
fi
if [ "$1 $2 $3" = "-m vani.maintenance retention" ]; then echo "$*" >"$STUB/retention"; exit; fi
exec "$REAL_PYTHON" "$@"
"""

# A tiny Docker: images are files with an id, containers are files with an image id.
DOCKER_STUB = r'''#!/usr/bin/env python3
import os, pathlib, shutil, subprocess, sys, tempfile
s = pathlib.Path(os.environ["STUB"]); a = sys.argv[1:]
for d in ("images", "containers", "volumes"): (s / d).mkdir(exist_ok=True)
def img(n): return s / "images" / n.replace(":", "@")
def con(n): return s / "containers" / n
def need(p):
    if not p.exists(): sys.exit(1)
    return p.read_text()
def note(x):
    with open(s / "docker.log", "a") as f: f.write(x + "\n")
c = a[0]
if c == "info": print("{}")
elif c == "ps":
    if con("vani-pbx").exists() and "running" in con("vani-pbx").read_text(): print("abc")
elif c == "container": need(con(a[-1]))
elif c == "inspect": print("healthy")
elif c == "image": print(need(img(a[-1])))
elif c == "volume":
    if a[1] == "inspect": sys.exit(0 if (s / "volumes" / a[2]).exists() else 1)
    if a[1] == "create": (s / "volumes" / a[2]).mkdir()
    if a[1] == "ls": print("\n".join(p.name for p in (s / "volumes").iterdir()))
elif c == "build": img(a[a.index("-t") + 1]).write_text((s / "next-build").read_text().strip())
elif c == "tag": img(a[2]).write_text(img(a[1]).read_text() if img(a[1]).exists() else a[1])
elif c == "rmi": img(a[1]).unlink()
elif c in ("stop", "start"):
    note(c)
    p = con(a[-1]); p.write_text(need(p).split()[0] + (" running" if c == "start" else " stopped"))
elif c == "rm":
    need(con(a[-1])); con(a[-1]).unlink()
elif c == "rename":
    need(con(a[1])); con(a[1]).rename(con(a[2]))
elif c == "exec":
    if need(con("vani-pbx")).split()[0] == "broken": sys.exit(1)
    if "count" in " ".join(a):
        n = (s / "calls").read_text().strip() if (s / "calls").exists() else "0"
        print(f"{n} active channels\n{n} active calls")
    elif "curl" in a: print('{"status": "ok"}')
elif c == "run" and "--name" in a:
    if con("vani-pbx").exists(): sys.exit(125)
    image = need(img(a[-1])).strip()
    if image == "uncreatable": sys.exit(125)
    con("vani-pbx").write_text(image + " running")
elif c == "run" and a[-1] == "selftest":
    sys.exit(1 if need(img(a[-2])).strip() == "badtest" else 0)
elif c == "run":
    i = a.index("-c"); need(img(a[i - 1]))
    mounted = "vani_data:/data" in a
    if mounted and a[-1] == "restore":
        note("restore while " + need(con("vani-pbx")).split()[1])
        if (s / "restore-fails").exists(): sys.exit(1)
    data = str(s / "volumes" / "vani_data") if mounted else tempfile.mkdtemp(dir=s)
    os.environ["VANI_RECORDINGS_DIR"] = data + "/recordings"
    args = [data if x == "/data" else sys.executable if x.endswith("/bin/python") else x for x in a[i + 1:]]
    rc = subprocess.run(["bash", "-c", *args], cwd=os.environ["REPO"]).returncode
    if not mounted: shutil.rmtree(data)
    sys.exit(rc)
'''


def write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


def set_marker(path: Path, marker: str) -> None:
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("UPDATE extensions SET name = ? WHERE ext = '1001'", (marker,))
    conn.close()


def get_marker(path: Path) -> str:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT name FROM extensions WHERE ext = '1001'").fetchone()[0]
    finally:
        conn.close()


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class ScriptCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vani-deploy-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("VANI_")}
        self.env.update(
            PATH=f"{self.bin}:/usr/sbin:/usr/bin:/sbin:/bin",
            STUB=str(self.tmp),
            REPO=str(ROOT),
            REAL_PYTHON=sys.executable,
            TMPDIR=str(self.tmp),
            VANI_ENV_FILE=str(self.tmp / "env"),
        )
        write_exec(self.bin / "python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')

    def run_script(self, name: str, *args: str, ok: bool = True, stdin: str = "") -> str:
        r = subprocess.run(
            ["bash", str(ROOT / name), *args], cwd=ROOT, env=self.env, input=stdin,
            capture_output=True, text=True, timeout=120,
        )
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode == 0, ok, out)
        return out


def wait_for(check, seconds: float = 20.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if check():
                return
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    raise AssertionError("timed out")


@unittest.skipIf(os.geteuid() == 0, "as root the entrypoint would change accounts and /etc")
@unittest.skipUnless(shutil.which("openssl"), "openssl is needed")
class EntrypointTests(ScriptCase):
    def setUp(self) -> None:
        super().setUp()
        self.data = self.tmp / "data"
        self.etc = self.tmp / "etc"
        self.etc.mkdir()
        shutil.copy(ROOT / "asterisk" / "manager.conf", self.etc)
        write_exec(self.bin / "asterisk", ASTERISK_STUB)
        write_exec(self.bin / "vani-python", PYTHON_STUB)
        (self.tmp / "log").mkdir()
        self.env.update(
            VANI_DATA_DIR=str(self.data), VANI_ASTERISK_DIR=str(self.etc),
            VANI_ASTERISK_LOG_DIR=str(self.tmp / "log"), VANI_PYTHON=str(self.bin / "vani-python"),
            VANI_RESTART_MAX_DELAY="1", VANI_HOUSEKEEPING_SEC="1", VANI_NIGHTLY_BACKUP="0",
        )
        self.proc: subprocess.Popen | None = None
        self.addCleanup(self.stop)

    def start(self) -> None:
        for f in ("asterisk.pid", "web.pid"):
            (self.tmp / f).unlink(missing_ok=True)
        self.log = open(self.tmp / "out.log", "a")
        self.proc = subprocess.Popen(
            ["bash", str(ROOT / "docker-entrypoint.sh")], cwd=ROOT, env=self.env,
            stdout=self.log, stderr=self.log, start_new_session=True,
        )
        wait_for(lambda: self.pid("asterisk") and self.pid("web"))

    def stop(self) -> int | None:
        if self.proc is None:
            return None
        proc, self.proc = self.proc, None
        proc.terminate()
        try:
            return proc.wait(20)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # leftovers of a failed test
            except ProcessLookupError:
                pass
            self.log.close()

    def pid(self, name: str) -> int:
        return int((self.tmp / f"{name}.pid").read_text())

    def output(self) -> str:
        return (self.tmp / "out.log").read_text()

    def test_web_crash_does_not_touch_asterisk(self) -> None:
        self.start()
        asterisk, web = self.pid("asterisk"), self.pid("web")
        os.kill(web, signal.SIGKILL)
        wait_for(lambda: self.pid("web") != web)
        self.assertEqual(self.pid("asterisk"), asterisk)
        os.kill(asterisk, 0)
        self.assertEqual((self.tmp / "asterisk.starts").read_text().count("start"), 1)

    def test_web_that_always_crashes_does_not_stop_asterisk(self) -> None:
        (self.tmp / "web.crash").touch()
        self.start()
        wait_for(lambda: (self.tmp / "web.starts").read_text().count("start") >= 3)
        os.kill(self.pid("asterisk"), 0)
        self.assertIsNone(self.proc.poll())

    def test_asterisk_crash_is_restarted(self) -> None:
        self.start()
        asterisk, web = self.pid("asterisk"), self.pid("web")
        os.kill(asterisk, signal.SIGKILL)
        wait_for(lambda: self.pid("asterisk") != asterisk)
        self.assertEqual(self.pid("web"), web)

    def test_stop_is_clean_even_if_web_hangs(self) -> None:
        (self.tmp / "web.hang").touch()
        self.start()
        web, asterisk = self.pid("web"), self.pid("asterisk")
        self.assertEqual(self.stop(), 0)
        for pid in (web, asterisk):
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        self.assertTrue((self.tmp / "asterisk.term").exists())

    def test_secrets_and_certificate_are_per_install_and_stable(self) -> None:
        self.env["VANI_ADMIN_PASS"] = "change-me-strong-password"
        self.start()
        self.stop()
        secret = (self.data / "secrets/ami").read_text().strip()
        admin = (self.data / "secrets/admin_password").read_text().strip()
        cert = (self.data / "tls/vani.crt").read_bytes()
        self.assertGreaterEqual(len(secret), 24)
        self.assertNotEqual(secret, admin)
        self.assertEqual(mode(self.data / "secrets/admin_password"), 0o600)
        self.assertEqual(mode(self.data / "tls/vani.key"), 0o600)
        self.assertEqual((self.tmp / "web.admin").read_text(), admin)
        self.assertEqual((self.tmp / "web.ami").read_text(), secret)
        conf = (self.etc / "manager.conf").read_text()
        self.assertIn(f"secret = {secret}\n", conf)
        self.assertNotIn("vani-ami-local", conf)
        self.assertEqual((self.etc / "keys/vani.crt").read_bytes(), cert)
        # An upgrade gets a fresh /etc/asterisk but the same volume.
        shutil.rmtree(self.etc / "keys")
        self.start()
        self.stop()
        self.assertEqual((self.data / "tls/vani.crt").read_bytes(), cert)
        self.assertEqual((self.etc / "keys/vani.crt").read_bytes(), cert)
        self.assertEqual((self.data / "secrets/ami").read_text().strip(), secret)
        for value in (secret, admin):
            self.assertNotIn(value, self.output())

    def test_both_tls_ports_use_the_same_certificate(self) -> None:
        conf = (ROOT / "asterisk/http.conf").read_text()
        self.assertRegex(conf, r"tlscertfile\s*=\s*/etc/asterisk/keys/vani\.crt")
        self.assertRegex(conf, r"tlsprivatekey\s*=\s*/etc/asterisk/keys/vani\.key")

    def test_ami_secret_with_sed_characters(self) -> None:
        self.env["VANI_AMI_SECRET"] = "a/b&c:d%e@f=g,h!12"
        self.start()
        self.stop()
        self.assertIn("secret = a/b&c:d%e@f=g,h!12\n", (self.etc / "manager.conf").read_text())

    def test_ami_secret_that_would_break_the_file_is_replaced(self) -> None:
        self.env["VANI_AMI_SECRET"] = "aaaaaaaaaaaa\nwrite = all"
        self.start()
        self.stop()
        conf = (self.etc / "manager.conf").read_text()
        self.assertNotIn("write = all", conf)
        self.assertEqual(conf.count("secret ="), 1)

    def test_damaged_certificate_is_reported_not_replaced(self) -> None:
        self.start()
        self.stop()
        (self.data / "tls/vani.key").write_text("damaged")
        cert = (self.data / "tls/vani.crt").read_bytes()
        self.start()
        self.stop()
        self.assertEqual((self.data / "tls/vani.crt").read_bytes(), cert)
        self.assertIn("damaged or do not belong together", self.output())

    def test_damaged_database_uses_last_working_configuration(self) -> None:
        self.start()
        self.stop()
        good = (self.etc / "pjsip.conf").read_bytes()
        (self.data / "vani.db").write_bytes(b"not a database" * 500)
        for f in ("pjsip.conf", "extensions.conf"):
            (self.etc / f).unlink()
        self.start()
        self.stop()
        self.assertEqual((self.tmp / "pjsip.at-start").read_bytes(), good)
        self.assertIn("last working configuration", self.output())

    def test_later_configuration_changes_are_kept_as_last_working(self) -> None:
        self.start()
        (self.etc / "pjsip.conf").write_text("[1099]\ntype=endpoint\n")
        wait_for(lambda: "1099" in (self.data / "asterisk-last-good/pjsip.conf").read_text())

    def nightly(self) -> list[Path]:
        return list((self.data / "backups").glob("vani-*.tar.gz"))

    def test_nightly_backup_is_database_only_and_once_a_day(self) -> None:
        self.env.update(VANI_NIGHTLY_BACKUP="1", VANI_NIGHTLY_HOUR="0")
        (self.data / "recordings").mkdir(parents=True)
        (self.data / "recordings/a.wav").write_bytes(b"RIFF")
        self.start()
        wait_for(self.nightly)
        time.sleep(2.5)
        self.assertEqual(len(self.nightly()), 1)
        with tarfile.open(self.nightly()[0]) as tar:
            self.assertFalse([n for n in tar.getnames() if n.startswith("recordings")])
        self.assertFalse((self.tmp / "retention").exists())  # off unless configured

    def test_low_disk_skips_the_nightly_backup(self) -> None:
        self.env.update(VANI_NIGHTLY_BACKUP="1", VANI_NIGHTLY_HOUR="0", VANI_NIGHTLY_MIN_FREE_MB="999999")
        write_exec(self.bin / "df", "#!/bin/sh\nprintf 'h\\nx 9 9 100 9%% /\\n'\n")
        self.start()
        wait_for(lambda: "backup skipped, only 100 MB" in self.output())
        self.assertEqual(self.nightly(), [])

    def test_retention_runs_when_configured(self) -> None:
        self.env.update(VANI_NIGHTLY_HOUR="0", VANI_RECORDING_RETENTION_DAYS="90")
        self.start()
        wait_for(lambda: (self.tmp / "retention").exists())
        self.assertIn("--days 90 --apply", (self.tmp / "retention").read_text())

    def test_selftest(self) -> None:
        write_exec(self.bin / "curl", "#!/bin/sh\n")
        self.assertIn("Self-test passed", self.run_script("docker-entrypoint.sh", "selftest"))


class HealthcheckTests(ScriptCase):
    def check(self, asterisk: int, curl: str, ok: bool) -> str:
        write_exec(self.bin / "asterisk", f"#!/bin/sh\nexit {asterisk}\n")
        write_exec(self.bin / "curl", f"#!/bin/sh\n{curl}\n")
        return self.run_script("docker-entrypoint.sh", "healthcheck", ok=ok)

    def test_healthcheck(self) -> None:
        self.check(0, """echo '{"status": "ok"}'""", True)
        self.check(0, """echo '{"status": "degraded"}'""", True)
        self.check(0, """echo '{"status":"down"}'""", False)
        self.assertIn("not answering", self.check(0, "exit 7", False))
        self.assertIn("NOT BEING ROUTED", self.check(1, """echo '{"status": "ok"}'""", False))


class DataCase(ScriptCase):
    def fill(self, data: Path) -> None:
        for name in ("recordings/2026-W01", "secrets", "tls"):
            (data / name).mkdir(parents=True)
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        code = "import sys; from vani.db import Database; Database(sys.argv[1]).close()"
        subprocess.run([sys.executable, "-c", code, str(data / "vani.db")], env=env, check=True, capture_output=True)
        set_marker(data / "vani.db", "Before")
        (data / "recordings/2026-W01/call one.wav").write_bytes(b"RIFF-one")
        (data / "secrets/ami").write_text("s3cret")
        (data / "tls/vani.crt").write_text("pinned")
        (data / "tls/vani.key").write_text("key")

    def setUp(self) -> None:
        super().setUp()
        self.local = self.tmp / "local"
        self.out = self.tmp / "backups"
        self.env.update(VANI_LOCAL_DIR=str(self.local), VANI_HOST_BACKUP_DIR=str(self.out))
        self.fill(self.local)

    def archive(self) -> Path:
        files = list(self.out.glob("*.tar"))
        self.assertEqual(len(files), 1)
        return files[0]


class BackupTests(DataCase):
    def test_backup_and_restore(self) -> None:
        self.run_script("vani.sh", "backup", "--local")
        archive = self.archive()
        self.assertEqual(mode(archive), 0o600)
        self.run_script("vani.sh", "verify", str(archive), "--local")

        set_marker(self.local / "vani.db", "After")
        (self.local / "recordings/2026-W01/call one.wav").unlink()
        (self.local / "tls/vani.crt").write_text("other")
        self.run_script("vani.sh", "restore", str(archive), "--local", ok=False, stdin="no\n")
        self.assertEqual(get_marker(self.local / "vani.db"), "After")

        self.run_script("vani.sh", "restore", str(archive), "--local", stdin="RESTORE\n")
        self.assertEqual(get_marker(self.local / "vani.db"), "Before")
        self.assertEqual((self.local / "recordings/2026-W01/call one.wav").read_bytes(), b"RIFF-one")
        self.assertEqual((self.local / "tls/vani.crt").read_text(), "pinned")
        old = [p for p in self.local.glob("vani.db.before-restore-*") if not p.name.endswith(("-wal", "-shm"))]
        self.assertEqual([get_marker(p) for p in old], ["After"])
        self.assertEqual(list(self.local.glob(".restore-*")) + list(self.local.glob(".backup-*")), [])

    def test_restore_after_everything_was_lost(self) -> None:
        self.run_script("vani.sh", "backup", "--local")
        shutil.rmtree(self.local)
        self.run_script("vani.sh", "restore", str(self.archive()), "--local", "--yes")
        self.assertEqual(get_marker(self.local / "vani.db"), "Before")
        self.assertEqual((self.local / "tls/vani.key").read_text(), "key")

    def test_restore_automatic_backup_by_name(self) -> None:
        env = {**self.env, "PYTHONPATH": str(ROOT)}
        subprocess.run(
            [sys.executable, "-m", "vani.maintenance", "backup", "--db", str(self.local / "vani.db"),
             "--dest", str(self.local / "backups")], env=env, check=True, capture_output=True,
        )
        name = next((self.local / "backups").glob("vani-*.tar.gz")).name
        self.assertIn(name, self.run_script("vani.sh", "backups", "--local"))
        set_marker(self.local / "vani.db", "After")
        self.run_script("vani.sh", "restore", name, "--local", "--yes")
        self.assertEqual(get_marker(self.local / "vani.db"), "Before")
        self.assertTrue((self.local / "recordings/2026-W01/call one.wav").exists())

    def test_damaged_and_foreign_backups_change_nothing(self) -> None:
        self.run_script("vani.sh", "backup", "--local")
        damaged = self.archive()
        data = bytearray(damaged.read_bytes())
        data[2000] ^= 0xFF  # inside data.tar.gz
        damaged.write_bytes(data)
        paths = [damaged]
        for kind in ("empty", "link"):
            path = self.tmp / f"{kind}.tar"
            with tarfile.open(path, "w") as tar:
                info = tarfile.TarInfo("data.tar.gz")
                if kind == "link":
                    info.type, info.linkname = tarfile.SYMTYPE, "/etc"
                tar.addfile(info, io.BytesIO(b""))
            paths.append(path)
        for path in paths:
            self.run_script("vani.sh", "restore", str(path), "--local", "--yes", ok=False)
        self.assertEqual(get_marker(self.local / "vani.db"), "Before")
        self.assertEqual(list(self.local.glob("*before-restore*")), [])

    def test_backup_without_database_leaves_no_file(self) -> None:
        (self.local / "vani.db").unlink()
        self.run_script("vani.sh", "backup", "--local", ok=False)
        self.assertEqual(list(self.out.iterdir()), [])


class DockerCommandTests(DataCase):
    def setUp(self) -> None:
        super().setUp()
        write_exec(self.bin / "docker", DOCKER_STUB)
        self.env.update(VANI_START_TIMEOUT="1", VANI_POLL_SEC="0.2")
        self.volume = self.tmp / "volumes" / "vani_data"
        self.fill(self.volume)
        (self.tmp / "images").mkdir()
        self.set_image("latest", "v1")
        (self.tmp / "next-build").write_text("v2")

    def set_image(self, tag: str, image: str) -> None:
        (self.tmp / "images" / f"vani-pbx@{tag}").write_text(image)

    def image(self, tag: str) -> str:
        return (self.tmp / "images" / f"vani-pbx@{tag}").read_text().strip()

    def container(self, name: str = "vani-pbx") -> str:
        path = self.tmp / "containers" / name
        return path.read_text() if path.exists() else ""

    def test_backup_and_restore_use_the_volume_and_stop_vani(self) -> None:
        self.run_script("vani.sh", "docker-up")
        self.run_script("vani.sh", "backup")
        set_marker(self.volume / "vani.db", "After")
        set_marker(self.local / "vani.db", "Local")
        self.run_script("vani.sh", "restore", str(self.archive()), "--yes")
        self.assertEqual(get_marker(self.volume / "vani.db"), "Before")
        self.assertEqual(get_marker(self.local / "vani.db"), "Local")
        log = (self.tmp / "docker.log").read_text().splitlines()
        self.assertEqual(log, ["stop", "restore while stopped", "start"])
        self.assertEqual(self.container(), "v1 running")

    def test_vani_restarts_after_a_failed_restore(self) -> None:
        self.run_script("vani.sh", "docker-up")
        self.run_script("vani.sh", "backup")
        (self.tmp / "restore-fails").touch()
        self.run_script("vani.sh", "restore", str(self.archive()), "--yes", ok=False)
        self.assertEqual(self.container(), "v1 running")

    def test_active_calls_block_restart(self) -> None:
        self.run_script("vani.sh", "docker-up")
        (self.tmp / "calls").write_text("2")
        for command in ("docker-up", "docker-down", "upgrade", "toggle"):
            self.assertIn("in progress", self.run_script("vani.sh", command, ok=False))
            self.assertEqual(self.container(), "v1 running")
        self.run_script("vani.sh", "docker-down", "--force")
        self.assertEqual(self.container(), "")

    def test_upgrade_and_rollback(self) -> None:
        self.run_script("vani.sh", "docker-up")
        self.run_script("vani.sh", "upgrade")
        self.assertEqual((self.container(), self.image("previous")), ("v2 running", "v1"))
        self.archive()
        self.run_script("vani.sh", "rollback")
        self.assertEqual((self.container(), self.image("previous")), ("v1 running", "v2"))
        self.assertEqual(self.container("vani-pbx-old"), "")

    def test_failed_upgrades_return_to_the_old_version(self) -> None:
        self.run_script("vani.sh", "docker-up")
        for build in ("badtest", "uncreatable", "broken"):
            (self.tmp / "next-build").write_text(build)
            self.run_script("vani.sh", "upgrade", ok=False)
            self.assertEqual((self.container(), self.image("latest")), ("v1 running", "v1"), build)
            self.assertEqual(self.container("vani-pbx-old"), "")

    def test_failed_restart_brings_the_old_container_back(self) -> None:
        self.run_script("vani.sh", "docker-up")
        self.set_image("latest", "uncreatable")
        self.run_script("vani.sh", "docker-up", ok=False)
        self.assertEqual(self.container(), "v1 running")

    def test_old_compose_volume_is_not_ignored(self) -> None:
        self.volume.rename(self.volume.with_name("call_vani_data"))
        self.assertIn("call_vani_data", self.run_script("vani.sh", "docker-up", ok=False))
        self.assertFalse(self.volume.exists())


class FirewallTests(ScriptCase):
    def setUp(self) -> None:
        super().setUp()
        write_exec(
            self.bin / "ip",
            "#!/bin/sh\necho '192.168.5.0/24 dev eth0 proto kernel'\necho '172.17.0.0/16 dev docker0 proto kernel'\n",
        )

    def test_plan_covers_every_port_and_only_the_lan(self) -> None:
        out = self.run_script("install.sh", "--firewall-plan")
        rtp = dict(re.findall(r"^(rtpstart|rtpend)\s*=\s*(\d+)", (ROOT / "asterisk/rtp.conf").read_text(), re.M))
        for port in ("5060", "8080", "8443", "8088", "8089", f"{rtp['rtpstart']}:{rtp['rtpend']}"):
            self.assertRegex(out, rf"192\.168\.5\.0/24 +port {port} ")
        self.assertNotIn("172.17", out)
        self.assertNotIn("5038", out)

    def test_plan_uses_settings(self) -> None:
        (self.tmp / "env").write_text("VANI_HTTP_PORT=9000\nVANI_LAN_CIDR=10.1.0.0/16\nVANI_TRUNK_CIDR=203.0.113.9\n")
        out = self.run_script("install.sh", "--firewall-plan")
        self.assertRegex(out, r"10\.1\.0\.0/16 +port 9000 ")
        self.assertRegex(out, r"203\.0\.113\.9 +port 5060 ")
        self.assertNotRegex(out, r"203\.0\.113\.9 +port 9000 ")
        self.assertNotIn("192.168.5", out)

    def test_bad_settings_are_refused(self) -> None:
        for line in ("VANI_LAN_CIDR=0.0.0.0/0", "VANI_LAN_CIDR=$(id)", "VANI_HTTP_PORT=abc"):
            (self.tmp / "env").write_text(line + "\n")
            self.run_script("install.sh", "--firewall-plan", ok=False)

    def test_ufw_gets_scoped_rules(self) -> None:
        write_exec(self.bin / "id", "#!/bin/sh\necho 0\n")
        write_exec(
            self.bin / "ufw",
            '#!/bin/sh\necho "$*" >>"$STUB/ufw.log"\n'
            '[ "$1" = status ] && printf "Status: active\\n5060/udp                   ALLOW       Anywhere\\n"\nexit 0\n',
        )
        out = self.run_script("install.sh", "--firewall")
        rules = [r for r in (self.tmp / "ufw.log").read_text().splitlines() if r.startswith("allow")]
        self.assertEqual(len(rules), 7)
        self.assertTrue(all("from 192.168.5.0/24" in r for r in rules), rules)
        self.assertIn("still open to every network", out)


class SecretsInRepositoryTests(unittest.TestCase):
    def test_example_has_no_passwords(self) -> None:
        text = (ROOT / ".env.example").read_text()
        self.assertRegex(text, r"(?m)^VANI_ADMIN_PASS=$")
        self.assertRegex(text, r"(?m)^VANI_AMI_SECRET=$")

    def test_image_has_no_key(self) -> None:
        self.assertNotIn("openssl req", (ROOT / "Dockerfile").read_text())

    def test_phone_files_are_ignored(self) -> None:
        self.assertIn("tftp/*.cnf.xml", (ROOT / ".gitignore").read_text().splitlines())


if __name__ == "__main__":
    unittest.main()
