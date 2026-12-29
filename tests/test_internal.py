"""Tests for vani/internal.py."""

from __future__ import annotations

import logging
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from vani.internal import get_internal_token, verify_internal_token

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class InternalToken(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        env = {k: v for k, v in os.environ.items() if k != "VANI_INTERNAL_TOKEN"}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = os.path.join(tmp.name, "data", "vani.db")
        self.file = os.path.join(tmp.name, "data", "internal.token")

    def test_created_once_and_private(self) -> None:
        token = get_internal_token(self.db_path)
        self.assertRegex(token, r"\A[0-9a-f]{64}\Z")
        self.assertEqual(get_internal_token(self.db_path), token)
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)
        self.assertEqual(os.listdir(os.path.dirname(self.file)), ["internal.token"])

    def test_environment(self) -> None:
        os.environ["VANI_INTERNAL_TOKEN"] = "abcdefgh-12345678"
        self.assertEqual(get_internal_token(self.db_path), "abcdefgh-12345678")
        self.assertFalse(os.path.exists(self.file))
        for unsafe in ("short", 'x"; rm -rf / #aaaaaaaa', "${SHELL(id)}aaaaaaaaaa"):
            os.environ["VANI_INTERNAL_TOKEN"] = unsafe
            self.assertRegex(get_internal_token(self.db_path), r"\A[0-9a-f]{64}\Z")

    def test_unusable_file_is_replaced(self) -> None:
        first = get_internal_token(self.db_path)
        for content, mode in (("", 0o600), ("bad token\n", 0o600), (first, 0o644)):
            with open(self.file, "w") as f:
                f.write(content)
            os.chmod(self.file, mode)
            token = get_internal_token(self.db_path)
            self.assertRegex(token, r"\A[0-9a-f]{64}\Z")
            self.assertNotEqual(token, first)
            self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)

    def test_symlink_is_refused(self) -> None:
        os.makedirs(os.path.dirname(self.file))
        os.symlink("/etc/hostname", self.file)
        with self.assertRaises(OSError):
            get_internal_token(self.db_path)

    def test_processes_starting_together_agree(self) -> None:
        code = "import sys; from vani.internal import get_internal_token; print(get_internal_token(sys.argv[1]))"
        procs = [
            subprocess.Popen([sys.executable, "-c", code, self.db_path], cwd=ROOT, stdout=subprocess.PIPE, text=True)
            for _ in range(8)
        ]
        self.assertEqual(len({p.communicate()[0] for p in procs}), 1)

    def test_verify(self) -> None:
        token = get_internal_token(self.db_path)
        self.assertTrue(verify_internal_token(token, self.db_path))
        for bad in (None, "", token[:-1], token + "0", "नेपाल", "\ud800"):
            self.assertFalse(verify_internal_token(bad, self.db_path))


if __name__ == "__main__":
    unittest.main()
