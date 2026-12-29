"""Shared secret for calls from the local Asterisk to the web server.

Asterisk reports calls over HTTP on the same machine. Coming from 127.0.0.1 does
not prove anything (any local program or a proxy does), so those requests carry
this token in the X-Vani-Internal header.
"""

from __future__ import annotations

import contextlib
import hmac
import logging
import os
import re
import secrets
import stat

log = logging.getLogger("vani.internal")

INTERNAL_HEADER = "X-Vani-Internal"
TOKEN_FILE = "internal.token"
# The token is written into the dialplan and a shell command, so nothing that
# either of them could interpret is accepted.
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,256}")


def _read(path: str) -> str:
    """The stored token, or an empty string if there is no usable one."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError(f"{path} is not a regular file")
        text = f.read(1024).decode("ascii", "replace").strip()
        if info.st_mode & 0o077:
            # Others could have read or replaced it: use a new one.
            log.warning("%s was accessible to other users; making a new token", path)
            return ""
    return text if _TOKEN_RE.fullmatch(text) else ""


def get_internal_token(db_path: str | None = None) -> str:
    """VANI_INTERNAL_TOKEN, or a random token kept in a 0600 file beside the database."""
    configured = os.environ.get("VANI_INTERNAL_TOKEN", "").strip()
    if configured:
        if _TOKEN_RE.fullmatch(configured):
            return configured
        log.error(
            "VANI_INTERNAL_TOKEN is ignored: use at least 16 letters, digits, - or _. Using the token file instead."
        )
    if db_path is None:
        from vani.db import default_db_path

        db_path = default_db_path()
    directory = os.path.dirname(os.path.abspath(db_path))
    path = os.path.join(directory, TOKEN_FILE)
    token = _read(path)
    if token:
        return token

    os.makedirs(directory, mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}-{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(secrets.token_hex(32) + "\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            # link() fails if another process was first; then its token is used.
            os.link(tmp, path)
        except FileExistsError:
            if not _read(path):  # the existing file is unusable
                os.replace(tmp, path)
        except OSError:  # file system without hard links
            os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
    token = _read(path)
    if not token:
        raise OSError(f"Could not store the internal token in {path}")
    return token


def verify_internal_token(presented: str | None, db_path: str | None = None) -> bool:
    if not presented:
        return False
    expected = get_internal_token(db_path)
    return hmac.compare_digest(presented.strip().encode("utf-8", "replace"), expected.encode("ascii"))
