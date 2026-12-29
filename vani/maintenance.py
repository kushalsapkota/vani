"""Backups, recording retention and health checks for Vani.

Command line:  python3 -m vani.maintenance backup|verify|restore|retention|health

A backup is one .tar.gz with vani.db, the recordings and a manifest of checksums.
It contains SIP and trunk passwords, so it is written with mode 0600.

Everything that reads the database opens its own connection, so a slow backup or
retention run never holds the lock that call routing uses.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime
import errno
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import sys
import tarfile
import tempfile
import threading
import time
import unicodedata
import zlib
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, BinaryIO

try:
    import fcntl
except ImportError:  # not Linux: in-use detection reports "unknown", so nothing is deleted
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger("vani.maintenance")

AUDIO_EXTS = (".wav", ".wav16", ".mp3")
REQUIRED_TABLES = ("extensions", "hunt_groups", "hunt_group_members", "sip_trunks", "call_logs")
MB = 1024 * 1024
DAY = 86400

ONLINE_COPY_SEC = 10.0  # small steps that let writers in between
COPY_LIMIT_SEC = 60.0  # then one uninterrupted step, given up after this
DISK_MARGIN_BYTES = 50 * MB
MANIFEST_LIMIT_BYTES = 256 * MB
MIN_IDLE_SEC = 3600  # a file changed within the last hour is never deleted
INCIDENT_WINDOW_SEC = 2 * 3600
TRIAGE_WINDOW_SEC = 15 * 60
LOW_DISK_BYTES = 2048 * MB
CRITICAL_DISK_BYTES = 200 * MB
STALE_BACKUP_SEC = 7 * DAY

DB_MEMBER, MANIFEST_MEMBER, REC_PREFIX = "vani.db", "manifest.json", "recordings/"
_OWN_BACKUP = re.compile(r"^vani-\d{8}-\d{6}-[0-9a-f]{6}\.tar\.gz$")  # may be pruned
_ANY_BACKUP = re.compile(r"^vani-.*\.tar\.gz$")
_NAME_TIME = re.compile(r"(?<!\d)(\d{8}-\d{6})(?!\d)")


class MaintenanceError(Exception):
    """An operation could not be completed; the message is safe to show to a user."""


# ── Database access ─────────────────────────────────────────────────────────


def _path_of(db: Any) -> str:
    """Accept a vani.db.Database or a path."""
    return os.path.abspath(os.fspath(getattr(db, "db_path", db)))


@contextlib.contextmanager
def _open(path: str, *, immutable: bool = False) -> Iterator[sqlite3.Connection]:
    """Open an existing database read-only; never creates one."""
    if not os.path.isfile(path):
        raise MaintenanceError("The database file does not exist.")
    uri = Path(path).resolve().as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
    conn = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        yield conn
    finally:
        conn.close()


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        )
    ]


def _row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    out = {}
    for name in _tables(conn):
        quoted = name.replace('"', '""')
        out[name] = conn.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0]
    return out


# ── Backup ──────────────────────────────────────────────────────────────────


def _copy_online(source: str, dest: str) -> None:
    """Copy a live database as one consistent snapshot.

    SQLite restarts the copy when another connection commits, so on a busy system small
    steps might never finish. After ONLINE_COPY_SEC the copy is made in a single step,
    during which writers wait.
    """

    def attempt(pages: int, limit: float) -> bool:
        deadline = time.monotonic() + limit

        def progress(status: int, _remaining: int, _total: int) -> None:
            if status != sqlite3.SQLITE_DONE and time.monotonic() > deadline:
                raise TimeoutError

        with _open(source) as src, contextlib.closing(sqlite3.connect(dest)) as dst:
            try:
                src.backup(dst, pages=pages, progress=progress, sleep=0.005)
            except TimeoutError:
                return False
            # A WAL source leaves the copy marked as WAL; make it one self-contained file.
            dst.execute("PRAGMA journal_mode = DELETE").fetchone()
            return True

    if not attempt(256, ONLINE_COPY_SEC) and not attempt(-1, COPY_LIMIT_SEC):
        raise MaintenanceError("The database stayed locked, so no backup was made. Try again.")


def _fsync(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _inspect(path: str) -> tuple[list[str], list[str], dict[str, int]]:
    """Check one database file without modifying it. Returns errors, warnings, row counts."""
    errors: list[str] = []
    warnings: list[str] = []
    counts: dict[str, int] = {}
    try:
        with _open(path, immutable=True) as conn:
            result = [r[0] for r in conn.execute("PRAGMA integrity_check(5)")]
            if result != ["ok"]:
                return ["The database is damaged: " + "; ".join(result)], warnings, counts
            counts = _row_counts(conn)
            missing = [t for t in REQUIRED_TABLES if t not in counts]
            if missing:
                errors.append("Not a complete Vani database; missing: " + ", ".join(missing))
            if conn.execute("PRAGMA foreign_key_check").fetchone():
                warnings.append("Some records refer to entries that no longer exist.")
            for table in ("extensions", "hunt_groups"):
                if counts.get(table) == 0:
                    warnings.append(f"The {table} table is empty.")
    except sqlite3.Error as exc:
        errors.append(f"The file cannot be read as a database: {exc}")
    return errors, warnings, counts


def _trial_restore(path: str) -> str | None:
    """Open a throwaway copy with the real application code. Returns an error or None."""
    from vani.db import Database

    parent = os.path.dirname(path)
    try:
        work = tempfile.mkdtemp(prefix=".vani-restore-", dir=parent)
    except OSError:  # backup kept on read-only media
        work = tempfile.mkdtemp(prefix="vani-restore-")
    try:
        copy = os.path.join(work, "vani.db")
        shutil.copyfile(path, copy)
        db = Database(copy)
        try:
            db.list_extensions()
            db.list_hunt_groups()
        finally:
            db.close()
    except (sqlite3.Error, OSError) as exc:
        return f"A trial restore failed: {exc}"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return None


def default_backup_dir(db: Any) -> str:
    return os.environ.get("VANI_BACKUP_DIR") or os.path.join(
        os.path.dirname(_path_of(db)), "backups"
    )


def _list_backups(dest_dir: str, pattern: re.Pattern[str]) -> list[tuple[float, str]]:
    """Backup archives in a directory, oldest first."""
    found = []
    with contextlib.suppress(FileNotFoundError):
        with os.scandir(dest_dir) as entries:
            for entry in entries:
                if pattern.match(entry.name) and entry.is_file(follow_symlinks=False):
                    found.append((entry.stat().st_mtime, entry.path))
    return sorted(found)


def _inside(path: str, parent: str) -> bool:
    path, parent = os.path.realpath(path), os.path.realpath(parent)
    return os.path.commonpath([path, parent]) == parent


class _HashingReader:
    """Reads exactly `size` bytes, as tar requires, even if the file shrinks meanwhile."""

    def __init__(self, f: BinaryIO, size: int) -> None:
        self._f = f
        self._left = size
        self._digest = hashlib.sha256()
        self.short = False

    def read(self, n: int = -1) -> bytes:
        n = self._left if n < 0 else min(n, self._left)
        data = self._f.read(n)
        if len(data) < n:
            self.short = True
            data += bytes(n - len(data))
        self._left -= len(data)
        self._digest.update(data)
        return data

    def hexdigest(self) -> str:
        return self._digest.hexdigest()


def _add_file(tar: tarfile.TarFile, path: str, name: str) -> tuple[dict[str, Any], bool]:
    """Add one regular file. Returns its manifest entry and whether it changed meanwhile."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Not a regular file")
        info = tarfile.TarInfo(name)
        info.size, info.mtime = st.st_size, int(st.st_mtime)
        info.mode = stat.S_IMODE(st.st_mode) & 0o666
        reader = _HashingReader(f, st.st_size)
        tar.addfile(info, reader)  # type: ignore[arg-type]
        after = os.fstat(fd)
    changed = reader.short or (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns)
    return {"size": info.size, "sha256": reader.hexdigest()}, changed


def _recording_files(rec_dir: str) -> tuple[list[tuple[str, int]], int]:
    """Relative path and size of every regular file, and how many other things were skipped."""
    files: list[tuple[str, int]] = []
    skipped = 0

    def fail(exc: OSError) -> None:
        raise exc  # an unreadable folder must not silently be left out

    for folder, dirs, names in os.walk(rec_dir, onerror=fail):
        skipped += sum(os.path.islink(os.path.join(folder, d)) for d in dirs)
        for name in sorted(names):
            path = os.path.join(folder, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode):
                files.append((os.path.relpath(path, rec_dir), st.st_size))
            else:
                skipped += 1
    return files, skipped


def backup(
    db: Any,
    out: str | None = None,
    *,
    recordings: str | None = None,
    dest_dir: str | None = None,
    keep: int = 0,
) -> dict[str, Any]:
    """Back up a live database, and optionally the recordings, to one .tar.gz file.

    The database part has passed integrity and trial-restore checks. The file appears
    under its final name only when complete. Without `out` a dated name in `dest_dir` is
    used; there, keep=N then removes all but the newest N such backups (0 keeps all).
    """
    if keep < 0:
        raise MaintenanceError("The number of backups to keep cannot be negative.")
    if out and (keep or dest_dir):
        raise MaintenanceError("Give either an output file, or a directory and a number to keep.")
    source = _path_of(db)
    if not os.path.isfile(source):
        raise MaintenanceError("The database file does not exist.")
    started = time.time()
    if out:
        final = os.path.abspath(out)
        if os.path.lexists(final):
            raise MaintenanceError("The output file already exists. Choose another name.")
    else:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(started))
        final = os.path.join(
            os.path.abspath(dest_dir or default_backup_dir(source)),
            f"vani-{stamp}-{secrets.token_hex(3)}.tar.gz",
        )
    dest_dir = os.path.dirname(final)
    if recordings and _inside(dest_dir, recordings):
        raise MaintenanceError("Backups cannot be stored inside the recordings directory.")

    warnings: list[str] = []
    work = ""
    try:
        os.makedirs(dest_dir, mode=0o700, exist_ok=True)
        size = os.path.getsize(source)
        with contextlib.suppress(FileNotFoundError):
            size += os.path.getsize(source + "-wal")
        need = 3 * size  # snapshot, trial restore and archive
        if recordings and os.path.isdir(recordings):
            need += sum(s for _, s in _recording_files(recordings)[0])
        if shutil.disk_usage(dest_dir).free < need + DISK_MARGIN_BYTES:
            raise MaintenanceError("Not enough free disk space for a backup.")

        work = tempfile.mkdtemp(prefix=".vani-backup-", dir=dest_dir)  # mode 0700
        snapshot = os.path.join(work, "vani.db")
        os.close(os.open(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        _copy_online(source, snapshot)
        errors, found, rows = _inspect(snapshot)
        warnings += found
        if not errors and (restore_error := _trial_restore(snapshot)):
            errors.append(restore_error)
        if errors:
            raise MaintenanceError("Backup failed its check and was discarded. " + " ".join(errors))

        partial = os.path.join(work, "backup.tar.gz")
        files: dict[str, dict[str, Any]] = {}
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as raw:
            # Level 1: a backup must not take the processor away from live calls.
            with tarfile.open(
                fileobj=raw, mode="w:gz", compresslevel=1, format=tarfile.PAX_FORMAT
            ) as tar:
                files[DB_MEMBER] = _add_file(tar, snapshot, DB_MEMBER)[0]
                # Listed after the snapshot, so every recording it mentions is included.
                if recordings and os.path.isdir(recordings):
                    listed, skipped = _recording_files(recordings)
                    changed = vanished = 0
                    for rel, _ in listed:
                        name = REC_PREFIX + rel
                        try:
                            files[name], moved = _add_file(
                                tar, os.path.join(recordings, rel), name
                            )
                            changed += moved
                        except FileNotFoundError:
                            vanished += 1
                    if changed:
                        warnings.append(f"{changed} recordings were still being written.")
                    if vanished:
                        warnings.append(f"{vanished} recordings were moved or deleted meanwhile.")
                    if skipped:
                        warnings.append(f"{skipped} links or special files were left out.")
                elif recordings:
                    warnings.append("The recordings directory does not exist; none were saved.")
                manifest = {
                    "format": 1,
                    "created_at": int(started),
                    "rows": rows,
                    "has_recordings": bool(recordings and os.path.isdir(recordings)),
                    "files": files,
                }
                data = json.dumps(manifest).encode()
                info = tarfile.TarInfo(MANIFEST_MEMBER)
                info.size, info.mtime, info.mode = len(data), int(started), 0o600
                tar.addfile(info, io.BytesIO(data))
            raw.flush()
            os.fsync(raw.fileno())
        if os.path.lexists(final):
            raise MaintenanceError("The output file already exists. Choose another name.")
        os.replace(partial, final)
        _fsync(dest_dir)
    except (OSError, sqlite3.Error, tarfile.TarError) as exc:
        raise MaintenanceError(f"Backup failed: {exc}") from exc
    finally:
        if work:
            shutil.rmtree(work, ignore_errors=True)

    removed = []
    if keep:
        others = [p for _, p in _list_backups(dest_dir, _OWN_BACKUP) if p != final]
        for old in others[: max(0, len(others) - (keep - 1))]:
            try:
                os.unlink(old)
                removed.append(old)
            except OSError as exc:
                warnings.append(f"An old backup could not be removed: {exc}")
    log.info("backup written to %s", final)
    return {
        "path": final,
        "created_at": int(started),
        "size_bytes": os.path.getsize(final),
        "rows": rows,
        "recordings": len(files) - 1,
        "duration_sec": round(time.time() - started, 2),
        "warnings": warnings,
        "removed": removed,
    }


# ── Verify and restore ──────────────────────────────────────────────────────


def _check_member(info: tarfile.TarInfo, seen: set[str]) -> None:
    """Accept only what backup() writes: plain files with simple relative names."""
    name = info.name
    if not info.isreg() or info.issparse():
        raise MaintenanceError(f"Unsafe archive: {name!a} is a link or special file.")
    known = name in (DB_MEMBER, MANIFEST_MEMBER) or name.startswith(REC_PREFIX)
    if not known or "\0" in name or any(part in ("", ".", "..") for part in name.split("/")):
        raise MaintenanceError(f"Unsafe archive: unexpected path {name!a}.")
    if name in seen:
        raise MaintenanceError(f"Unsafe archive: {name!a} appears twice.")
    seen.add(name)


def _read_archive(path: str, db_out: str, rec_out: str | None) -> dict[str, Any]:
    """Check every byte of an archive, extracting the database to db_out and, if rec_out
    is given, the recordings to that empty directory. Returns the manifest."""
    seen: set[str] = set()
    found: dict[str, dict[str, Any]] = {}
    manifest: Any = None
    try:
        with tarfile.open(path, "r:gz") as tar:
            for info in tar:
                _check_member(info, seen)
                src = tar.extractfile(info)
                assert src is not None  # guaranteed by isreg()
                if info.name == MANIFEST_MEMBER:
                    if info.size > MANIFEST_LIMIT_BYTES:
                        raise MaintenanceError("The manifest in this backup is too large.")
                    manifest = json.loads(src.read())
                    continue
                target = None
                if info.name == DB_MEMBER:
                    target = db_out
                elif rec_out is not None:
                    target = os.path.join(rec_out, info.name[len(REC_PREFIX):])
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                digest = hashlib.sha256()
                sink: Any = contextlib.nullcontext()
                if target:
                    free = shutil.disk_usage(os.path.dirname(target)).free
                    if free < info.size + DISK_MARGIN_BYTES:
                        raise MaintenanceError("Not enough free disk space to unpack the backup.")
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                    sink = os.fdopen(os.open(target, flags, 0o600), "wb")
                with sink as dst:
                    while chunk := src.read(MB):
                        digest.update(chunk)
                        if dst:
                            dst.write(chunk)
                if target:
                    # Retention goes by file time, so it has to survive a restore.
                    os.utime(target, (info.mtime, info.mtime))
                found[info.name] = {"size": info.size, "sha256": digest.hexdigest()}
        if manifest is None or DB_MEMBER not in found:
            raise MaintenanceError("This is not a complete Vani backup.")
        if manifest["format"] != 1:
            raise MaintenanceError("This backup was made by a newer version of Vani.")
        expected, rows = manifest["files"], manifest["rows"]
        manifest["has_recordings"], manifest["created_at"]
    except (OSError, EOFError, zlib.error, tarfile.TarError) as exc:
        raise MaintenanceError(f"The backup cannot be read: {exc}") from exc
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        raise MaintenanceError("The manifest in this backup is not valid.") from exc
    if found != expected:
        raise MaintenanceError("The contents do not match the manifest: the backup is damaged.")
    errors, warnings, counts = _inspect(db_out)
    if not errors and counts != rows:
        errors.append("The number of records does not match the manifest.")
    if not errors and (restore_error := _trial_restore(db_out)):
        errors.append(restore_error)
    if errors:
        raise MaintenanceError(" ".join(errors))
    manifest["warnings"] = warnings
    return manifest


def verify(path: str) -> dict[str, Any]:
    """Read a whole backup and prove that its database can be restored."""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise MaintenanceError("The backup file does not exist.")
    result: dict[str, Any] = {"ok": False, "path": path, "errors": [], "warnings": []}
    try:
        work = tempfile.mkdtemp(prefix=".vani-verify-", dir=os.path.dirname(path))
    except OSError:  # backup kept on read-only media
        work = tempfile.mkdtemp(prefix="vani-verify-")
    try:
        manifest = _read_archive(path, os.path.join(work, "vani.db"), None)
    except MaintenanceError as exc:
        result["errors"].append(str(exc))
    else:
        result.update(
            ok=True,
            warnings=manifest["warnings"],
            created_at=manifest["created_at"],
            rows=manifest["rows"],
            has_recordings=manifest["has_recordings"],
            recordings=len(manifest["files"]) - 1,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return result


def _match_owner(new: str, old: os.stat_result | None) -> None:
    """Give restored recordings the owner and folder mode of the directory they replace,
    so that Asterisk, which runs as another user, can still write there."""
    if old is None:
        os.chmod(new, 0o755)
        return
    for folder, _, names in os.walk(new):
        os.chmod(folder, stat.S_IMODE(old.st_mode))
        for path in [folder] + [os.path.join(folder, n) for n in names]:
            if path != folder:
                os.chmod(path, 0o640)
            if os.geteuid() == 0:
                os.chown(path, old.st_uid, old.st_gid)


def restore(path: str, db: Any, recordings: str | None = None) -> dict[str, Any]:
    """Replace the database and recordings with those in a backup. Stop Vani first.

    The whole backup is unpacked and verified beside the current data before anything is
    touched. The current data is then renamed to *.before-restore-<time>, never deleted.
    """
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise MaintenanceError("The backup file does not exist.")
    db_path = os.path.realpath(_path_of(db))
    rec_dir = os.path.realpath(recordings) if recordings else None
    if rec_dir and (_inside(db_path, rec_dir) or _inside(path, rec_dir)):
        raise MaintenanceError("The database and the backup must be outside the recordings directory.")
    suffix = time.strftime(".before-restore-%Y%m%d-%H%M%S-") + secrets.token_hex(3)
    warnings: list[str] = []

    def refuse_if_running() -> bool | None:
        used = _InUse().check(db_path) if os.path.exists(db_path) else False
        if used:
            raise MaintenanceError("The database is in use. Stop Vani, then restore.")
        return used

    staging: list[str] = []
    done: list[tuple[str, str]] = []  # renames made, for undoing
    try:
        if refuse_if_running() is None:
            warnings.append("Could not check whether Vani is stopped. It must not be running.")
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        staging.append(tempfile.mkdtemp(prefix=".vani-restore-", dir=os.path.dirname(db_path)))
        new_db = os.path.join(staging[0], "vani.db")
        new_rec = None
        if rec_dir:
            os.makedirs(os.path.dirname(rec_dir), exist_ok=True)
            staging.append(tempfile.mkdtemp(prefix=".vani-restore-", dir=os.path.dirname(rec_dir)))
            new_rec = os.path.join(staging[1], "recordings")
            os.mkdir(new_rec)
        manifest = _read_archive(path, new_db, new_rec)
        warnings += manifest["warnings"]
        if manifest["has_recordings"] and not rec_dir:
            raise MaintenanceError("This backup contains recordings; say where to restore them.")
        if rec_dir and not manifest["has_recordings"]:
            warnings.append("The backup has no recordings; the current ones were left in place.")
            rec_dir = None
        if os.path.exists(db_path):
            st = os.stat(db_path)
            os.chmod(new_db, stat.S_IMODE(st.st_mode))
            if os.geteuid() == 0:
                os.chown(new_db, st.st_uid, st.st_gid)
        if rec_dir:
            _match_owner(new_rec, os.stat(rec_dir) if os.path.isdir(rec_dir) else None)
        os.sync()

        moves = []
        if rec_dir:
            if os.path.lexists(rec_dir):
                moves.append((rec_dir, rec_dir + suffix))
            moves.append((new_rec, rec_dir))
        # Side files hold committed data of the old database, so they move with it.
        for side in ("", "-wal", "-shm", "-journal"):
            if os.path.lexists(db_path + side):
                moves.append((db_path + side, db_path + suffix + side))
        moves.append((new_db, db_path))
        refuse_if_running()
        try:
            for old, new in moves:
                os.rename(old, new)
                done.append((old, new))
        except BaseException:
            for old, new in reversed(done):
                os.rename(new, old)
            raise
        for folder in {os.path.dirname(p) for p in (db_path, rec_dir) if p}:
            _fsync(folder)
    except (OSError, sqlite3.Error) as exc:
        raise MaintenanceError(f"Restore failed; the current data was not replaced: {exc}") from exc
    finally:
        for folder in staging:
            shutil.rmtree(folder, ignore_errors=True)
    log.info("restored %s", path)
    return {
        "path": path,
        "created_at": manifest["created_at"],
        "rows": manifest["rows"],
        "recordings": len(manifest["files"]) - 1 if rec_dir else 0,
        "previous": [new for _, new in done if suffix in new],
        "warnings": warnings,
    }


# ── Recording retention ─────────────────────────────────────────────────────


def retention_days() -> int:
    """Configured retention in days; 0 (the default) means keep recordings forever."""
    raw = os.environ.get("VANI_RECORDING_RETENTION_DAYS", "").strip()
    if not raw:
        return 0
    try:
        days = int(raw)
    except ValueError:
        days = -1
    if days < 0:
        raise MaintenanceError("VANI_RECORDING_RETENTION_DAYS must be a whole number of days.")
    return days


def _digits(text: str) -> str:
    """ASCII digits of a phone number; accepts Nepali digits and punctuation."""
    return "".join(str(unicodedata.decimal(c)) for c in text if c.isdecimal())


class _Protected:
    """What must be kept because of open incidents, callbacks and triage notes.

    Recordings have no database link to an incident, so matching is deliberately broad:
    call id, caller number, stored audio path, or a time close to the incident.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.names: set[str] = set()
        self.call_ids: set[str] = set()
        self.numbers: set[str] = set()
        self.windows: list[tuple[float, float]] = []
        tables = set(_tables(conn))
        if "incidents" not in tables:
            raise MaintenanceError(
                "The incidents table was not found, so recordings of open incidents "
                "cannot be recognised."
            )
        for row in conn.execute("SELECT * FROM incidents WHERE UPPER(status) IS NOT 'CLOSED'"):
            self._add(dict(row), INCIDENT_WINDOW_SEC)
        if "callbacks" in tables:
            for row in conn.execute("SELECT * FROM callbacks WHERE UPPER(status) IS NOT 'DONE'"):
                self._add(dict(row), None)
        incident_calls = set(self.call_ids)
        for row in conn.execute("SELECT call_id, caller, started_at, ended_at FROM call_logs"):
            if row["call_id"] in incident_calls:
                self._add_number(row["caller"])
                end = max(row["started_at"], row["ended_at"] or 0)
                self.windows.append((row["started_at"], end))
        for row in conn.execute("SELECT call_id, audio_path, status, created_at FROM triage_notes"):
            if row["status"] != "RESOLVED":
                self._add(dict(row), TRIAGE_WINDOW_SEC)
            elif row["call_id"] in incident_calls:
                self._add_path(row["audio_path"])

    def _add(self, row: dict[str, Any], window: int | None) -> None:
        if row.get("call_id"):
            self.call_ids.add(str(row["call_id"]))
        self._add_number(row.get("caller"))
        for key, value in row.items():
            if value and isinstance(value, str) and ("audio" in key or "recording" in key):
                self._add_path(value)
        if window is not None:
            created = float(row["created_at"])
            self.windows.append((created - window, created + window))

    def _add_path(self, value: str | None) -> None:
        if value:
            self.names.add(os.path.basename(value))

    def _add_number(self, value: Any) -> None:
        digits = _digits(str(value or ""))
        if len(digits) >= 3:
            self.numbers.add(digits)

    def reason(self, name: str, start: float, end: float) -> str | None:
        if name in self.names:
            return "linked"
        if any(cid in name for cid in self.call_ids):
            return "linked"
        runs = [_digits(run) for run in re.findall(r"\d+", name)]
        for number in self.numbers:
            # Last 7 digits, so +977 and leading-zero forms of one number all match.
            if number in runs or (len(number) >= 7 and any(number[-7:] in run for run in runs)):
                return "linked"
        if any(start <= hi and end >= lo for lo, hi in self.windows):
            return "linked"
        return None


@contextlib.contextmanager
def _as_file_owner(fd: int) -> Iterator[None]:
    """Only a file's owner may lease it, and root in Docker lacks the capability to do so
    for others. Recordings belong to the asterisk user, so root borrows that identity,
    for file access in this thread only."""
    owner = os.fstat(fd).st_uid
    if os.geteuid() != 0 or owner == 0:
        yield
        return
    libc = ctypes.CDLL(None)
    libc.setfsuid(owner)
    try:
        yield
    finally:
        libc.setfsuid(0)


class _InUse:
    """Tells whether any process still has a recording open for writing."""

    def __init__(self) -> None:
        self._open: set[tuple[int, int]] = set()
        self._complete = False
        self._scanned = float("-inf")

    def check(self, path: str) -> bool | None:
        """True or False when certain, None when it cannot be determined."""
        by_lease = self._lease(path)
        if by_lease is not None:
            return by_lease
        if time.monotonic() - self._scanned > 5:
            self._scan()
        st = os.lstat(path)
        if (st.st_dev, st.st_ino) in self._open:
            return True
        return False if self._complete else None

    @staticmethod
    def _lease(path: str) -> bool | None:
        """The kernel refuses a read lease on a file that anyone has open for writing."""
        if fcntl is None or not hasattr(fcntl, "F_SETLEASE"):
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            # If a writer arrives while we hold the lease we are signalled. The default,
            # SIGIO, would kill the process; SIGURG is ignored by default.
            fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
            with _as_file_owner(fd):
                fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
                fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
            return False
        except OSError as exc:
            # EACCES: not our file. EINVAL and others: filesystem without leases.
            return True if exc.errno == errno.EAGAIN else None
        finally:
            os.close(fd)

    def _scan(self) -> None:
        self._open = set()
        # Only root can see the files of every process.
        self._complete = os.path.isdir("/proc/self/fd") and os.geteuid() == 0
        with contextlib.suppress(OSError):
            for pid in filter(str.isdigit, os.listdir("/proc")):
                try:
                    fds = os.listdir(f"/proc/{pid}/fd")
                except (FileNotFoundError, ProcessLookupError):
                    continue
                except OSError:
                    self._complete = False
                    continue
                for fd in fds:
                    with contextlib.suppress(OSError):
                        st = os.stat(f"/proc/{pid}/fd/{fd}")
                        self._open.add((st.st_dev, st.st_ino))
        self._scanned = time.monotonic()


def _recording_span(name: str, st: os.stat_result) -> tuple[float, float]:
    """Start and end of a recording, from the time in its name and its last change."""
    times = [st.st_mtime]
    for match in _NAME_TIME.findall(name):
        with contextlib.suppress(ValueError, OverflowError, OSError):
            times.append(datetime.datetime.strptime(match, "%Y%m%d-%H%M%S").timestamp())
    return min(times), max(times)


def retention(
    db: Any, rec_dir: str, days: int | None = None, *, dry_run: bool = True
) -> dict[str, Any]:
    """Delete recordings older than `days`. Off unless days (or the environment) is set.

    With dry_run (the default) nothing is deleted and `files` lists what would be.
    Refuses to run when it cannot tell which recordings belong to open incidents.
    """
    days = retention_days() if days is None else days
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise MaintenanceError("Retention must be a whole number of days.")
    kept = {"linked": 0, "in_use": 0, "unknown_use": 0}
    result: dict[str, Any] = {
        "enabled": days > 0,
        "dry_run": dry_run,
        "days": days,
        "scanned": 0,
        "files": [],
        "bytes": 0,
        "kept": kept,  # old enough to delete, but protected
        "errors": [],
    }
    if days == 0:
        return result

    root = os.path.realpath(rec_dir)
    if root in ("/", os.path.realpath(os.path.expanduser("~"))):
        raise MaintenanceError("This directory cannot be used as the recordings directory.")
    if not os.path.isdir(root):
        raise MaintenanceError("The recordings directory does not exist.")
    now = time.time()
    cutoff = now - days * DAY
    in_use = _InUse()

    def walk_error(exc: OSError) -> None:
        result["errors"].append(f"{exc.filename}: {exc.strerror}")

    try:
        with _open(_path_of(db)) as conn:

            def data_version() -> int:
                return conn.execute("PRAGMA data_version").fetchone()[0]

            version = data_version()
            protected = _Protected(conn)
            for folder, _, names in os.walk(root, onerror=walk_error, followlinks=False):
                for name in sorted(names):
                    if not name.lower().endswith(AUDIO_EXTS):
                        continue
                    path = os.path.join(folder, name)
                    rel = os.path.relpath(path, root)
                    try:
                        st = os.lstat(path)
                        if not stat.S_ISREG(st.st_mode):
                            continue
                        result["scanned"] += 1
                        start, end = _recording_span(name, st)
                        if end > cutoff or st.st_mtime > now - MIN_IDLE_SEC:
                            continue
                        # An incident may be opened or reopened while we work.
                        if (latest := data_version()) != version:
                            version, protected = latest, _Protected(conn)
                        if protected.reason(name, start, end):
                            kept["linked"] += 1
                            continue
                        busy = in_use.check(path)
                        if busy is not False:
                            kept["in_use" if busy else "unknown_use"] += 1
                            continue
                        if not dry_run:
                            again = os.lstat(path)
                            if (again.st_ino, again.st_size, again.st_mtime_ns) != (
                                st.st_ino, st.st_size, st.st_mtime_ns
                            ):
                                kept["in_use"] += 1
                                continue
                            os.unlink(path)
                            log.info("retention deleted recording %r", rel)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        result["errors"].append(f"{rel}: {exc.strerror}")
                        continue
                    result["files"].append(rel)
                    result["bytes"] += st.st_size
    except (sqlite3.Error, KeyError, IndexError, TypeError, ValueError) as exc:
        # Unreadable or unexpected incident data: stop rather than guess.
        raise MaintenanceError(
            f"Retention stopped because the database could not be checked: {exc}"
        ) from exc
    return result


# ── Health ──────────────────────────────────────────────────────────────────


def disk_check(path: str, low_bytes: int = LOW_DISK_BYTES) -> dict[str, Any]:
    """Free space on the disk that holds `path`."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return {"status": "degraded", "detail": "Free disk space cannot be read."}
    out = {"status": "ok", "free_bytes": usage.free, "total_bytes": usage.total}
    free = f"{usage.free / (1024 * MB):.1f} GB"
    if usage.free < CRITICAL_DISK_BYTES:
        out.update(status="degraded", critical=True, detail=f"Disk almost full: {free} free.")
    elif usage.free < low_bytes:
        out.update(status="degraded", detail=f"Disk space is low: {free} free.")
    else:
        out["detail"] = f"{free} free."
    return out


def _check_database(db: Any) -> dict[str, Any]:
    bad = {"status": "down"}
    try:
        if hasattr(db, "_conn"):
            # The live connection is the one that must work. Do not queue behind a stuck lock.
            if not db._lock.acquire(timeout=2):
                return {**bad, "detail": "The database is not responding."}
            try:
                groups = db._conn.execute("SELECT COUNT(*) FROM hunt_groups").fetchone()[0]
            finally:
                db._lock.release()
        else:
            with _open(_path_of(db)) as conn:
                if (found := conn.execute("PRAGMA quick_check(1)").fetchone()[0]) != "ok":
                    return {**bad, "detail": f"The database is damaged: {found}"}
                groups = conn.execute("SELECT COUNT(*) FROM hunt_groups").fetchone()[0]
    except MaintenanceError as exc:
        return {**bad, "detail": str(exc)}
    except sqlite3.Error:
        return {**bad, "detail": "The database cannot be read."}
    path = _path_of(db)
    if not os.path.isfile(path):
        return {**bad, "detail": "The database file is missing."}
    if not os.access(path, os.W_OK) or not os.access(os.path.dirname(path), os.W_OK):
        return {"status": "degraded", "detail": "The database is read-only."}
    if groups == 0:
        return {"status": "degraded", "detail": "No emergency numbers are configured."}
    return {"status": "ok", "detail": "Working."}


def health(
    db: Any, dirs: Mapping[str, str] | Iterable[str] = (), *, backup_dir: str | None = None
) -> dict[str, Any]:
    """Quick health summary, cheap enough to poll when given a Database.

    `dirs` maps a check name to a directory that must exist and be writable, for example
    {"recordings": path}. A plain list uses the directory names. Given a path instead of
    a Database, the whole file is also checked for damage. Only a database that cannot be
    used is "down"; everything else that needs attention is "degraded". Details contain
    no file paths.
    """
    if not isinstance(dirs, Mapping):
        dirs = {os.path.basename(os.path.normpath(d)): d for d in dirs}
    checks = {"database": _check_database(db)}
    checks["disk"] = disk_check(os.path.dirname(_path_of(db)))
    for name, path in dirs.items():
        if not os.path.isdir(path):
            checks[name] = {"status": "degraded", "detail": "The directory does not exist."}
        elif not os.access(path, os.W_OK | os.X_OK):
            checks[name] = {"status": "degraded", "detail": "The directory is not writable."}
        else:
            checks[name] = disk_check(path)
    if backup_dir is not None:
        try:
            made = _list_backups(backup_dir, _ANY_BACKUP)
        except OSError:
            made = []
        if not made:
            checks["backup"] = {"status": "degraded", "detail": "No backup has been made."}
        else:
            age = max(0, int(time.time() - made[-1][0]))
            checks["backup"] = {
                "status": "degraded" if age > STALE_BACKUP_SEC else "ok",
                "detail": f"Last backup was {age // DAY} days and {age % DAY // 3600} hours ago.",
                "last_backup_at": int(made[-1][0]),
            }
    states = {c["status"] for c in checks.values()}
    overall = "down" if "down" in states else "degraded" if "degraded" in states else "ok"
    return {"status": overall, "checks": checks}


def _dir_size(path: str, exts: tuple[str, ...] | None = None) -> tuple[int, int]:
    """Return (total_bytes, file_count) under `path`, ignoring unreadable entries."""
    if not path or not os.path.isdir(path):
        return 0, 0
    total = 0
    count = 0
    try:
        for root, _, files in os.walk(path):
            for fn in files:
                if exts and not fn.lower().endswith(exts):
                    continue
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                    count += 1
                except OSError:
                    pass
    except OSError:
        pass
    return total, count


def storage_summary(
    db_path: str, recordings_dir: str, backup_dir: str | None = None
) -> dict[str, Any]:
    """Disk capacity and Vani storage breakdown (database, recordings, backups)."""
    anchor = os.path.dirname(os.path.abspath(db_path))
    if not os.path.exists(anchor):
        anchor = "/"
    try:
        usage = shutil.disk_usage(anchor)
        total_b, used_b, free_b = int(usage.total), int(usage.used), int(usage.free)
    except OSError:
        total_b, used_b, free_b = 0, 0, 0

    db_bytes = 0
    db_files = 0
    for suffix in ("", "-wal", "-shm"):
        p = db_path + suffix
        if os.path.isfile(p):
            try:
                db_bytes += os.path.getsize(p)
                db_files += 1
            except OSError:
                pass

    rec_bytes, rec_files = _dir_size(recordings_dir)
    bkp_dir = backup_dir or default_backup_dir(db_path)
    bkp_bytes, bkp_files = _dir_size(bkp_dir, (".tar.gz", ".tar"))
    vani_bytes = db_bytes + rec_bytes + bkp_bytes
    other_bytes = max(0, used_b - vani_bytes)
    used_pct = round(100.0 * used_b / total_b, 1) if total_b > 0 else 0.0

    return {
        "disk": {
            "total_bytes": total_b,
            "used_bytes": used_b,
            "free_bytes": free_b,
            "used_pct": used_pct,
        },
        "categories": {
            "recordings": {"bytes": rec_bytes, "count": rec_files},
            "database": {"bytes": db_bytes, "count": db_files},
            "backups": {"bytes": bkp_bytes, "count": bkp_files},
            "other": {"bytes": other_bytes},
            "free": {"bytes": free_b},
        },
    }


def read_net_dev(proc_path: str = "/proc/net/dev") -> list[dict[str, Any]]:
    """Parse Linux /proc/net/dev interface counters; returns [] if unavailable."""
    try:
        with open(proc_path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return []

    out: list[dict[str, Any]] = []
    for line in lines[2:]:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        iface = iface.strip()
        cols = rest.split()
        if len(cols) < 16:
            continue
        try:
            out.append(
                {
                    "name": iface,
                    "rx_bytes": int(cols[0]),
                    "rx_packets": int(cols[1]),
                    "rx_errs": int(cols[2]),
                    "tx_bytes": int(cols[8]),
                    "tx_packets": int(cols[9]),
                    "tx_errs": int(cols[10]),
                }
            )
        except ValueError:
            continue
    return out


class NetworkSampler:
    """Thread-safe in-memory sampler for live network throughput history."""

    def __init__(self, maxlen: int = 60, proc_path: str = "/proc/net/dev") -> None:
        self._lock = threading.Lock()
        self._history: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._prev: tuple[float, int, int] | None = None
        self._proc_path = proc_path

    def sample(self) -> dict[str, Any]:
        """Take a network counter reading and update the throughput history."""
        now = time.time()
        ifaces = read_net_dev(self._proc_path)
        if not ifaces:
            return {
                "supported": False,
                "ts": int(now),
                "rx_bps": 0.0,
                "tx_bps": 0.0,
                "rx_total_bytes": 0,
                "tx_total_bytes": 0,
                "interfaces": [],
                "history": list(self._history),
            }

        non_lo = [i for i in ifaces if i["name"] != "lo"]
        active = non_lo if non_lo else ifaces
        cur_rx = sum(i["rx_bytes"] for i in active)
        cur_tx = sum(i["tx_bytes"] for i in active)

        with self._lock:
            rx_bps = 0.0
            tx_bps = 0.0
            if self._prev is not None:
                prev_ts, prev_rx, prev_tx = self._prev
                dt = now - prev_ts
                if dt >= 0.2:
                    rx_bps = round(max(0.0, (cur_rx - prev_rx) / dt), 1)
                    tx_bps = round(max(0.0, (cur_tx - prev_tx) / dt), 1)
                    if not self._history or dt >= 1.5:
                        self._history.append(
                            {"ts": int(now), "rx_bps": rx_bps, "tx_bps": tx_bps}
                        )
                        self._prev = (now, cur_rx, cur_tx)
            else:
                self._prev = (now, cur_rx, cur_tx)
                self._history.append({"ts": int(now), "rx_bps": 0.0, "tx_bps": 0.0})

            history = list(self._history)

        return {
            "supported": True,
            "ts": int(now),
            "rx_bps": rx_bps,
            "tx_bps": tx_bps,
            "rx_total_bytes": cur_rx,
            "tx_total_bytes": cur_tx,
            "interfaces": ifaces,
            "history": history,
        }


# ── Command line ────────────────────────────────────────────────────────────


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m vani.maintenance", description="Vani backup, retention and health."
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print the full result as JSON")
    with_db = argparse.ArgumentParser(add_help=False)
    with_db.add_argument("--db", help="database file (default: VANI_DB_PATH)")
    with_rec = argparse.ArgumentParser(add_help=False)
    with_rec.add_argument("--recordings", help="directory (default: VANI_RECORDINGS_DIR)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "backup", parents=[common, with_db, with_rec], help="back up database and recordings"
    )
    p.add_argument("--out", help="output .tar.gz file; must not exist yet")
    p.add_argument("--dest", help="directory for a dated file (default: VANI_BACKUP_DIR, or "
                   "backups/ beside the database)")
    p.add_argument("--keep", type=int, default=0, help="keep only the newest N backups (0: all)")

    p = sub.add_parser("verify", parents=[common], help="check that a backup can be restored")
    p.add_argument("path", help="backup file")

    p = sub.add_parser(
        "restore", parents=[common], help="put a backup in place; stop Vani first"
    )
    p.add_argument("path", help="backup file")
    p.add_argument("--db", required=True, help="database file to replace")
    p.add_argument("--recordings", help="recordings directory to replace")

    p = sub.add_parser(
        "retention",
        parents=[common, with_db, with_rec],
        help="list old recordings; deletes them only with --apply",
    )
    p.add_argument("--days", type=int, help="age limit (default: VANI_RECORDING_RETENTION_DAYS)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="only list files (the default)")
    mode.add_argument("--apply", action="store_true", help="really delete")

    p = sub.add_parser("health", parents=[common, with_db, with_rec], help="check the system")
    p.add_argument("--backups", help="backup directory to check")
    return parser


def _describe(command: str, r: dict[str, Any]) -> list[str]:
    if command == "backup":
        lines = [
            f"Backup saved: {r['path']} ({r['size_bytes']} bytes, {r['recordings']} recordings)"
        ]
        return lines + [f"Warning: {w}" for w in r["warnings"]]
    if command == "verify":
        lines = ["Backup is good." if r["ok"] else "BACKUP CANNOT BE TRUSTED."]
        lines += [f"Error: {e}" for e in r["errors"]]
        return lines + [f"Warning: {w}" for w in r["warnings"]]
    if command == "restore":
        lines = [f"Restored the database and {r['recordings']} recordings."]
        lines += [f"Previous data kept at: {p}" for p in r["previous"]]
        return lines + [f"Warning: {w}" for w in r["warnings"]]
    if command == "retention":
        if not r["enabled"]:
            return ["Retention is off: all recordings are kept."]
        verb = "Would delete" if r["dry_run"] else "Deleted"
        kept = r["kept"]
        lines = [f"{verb}: {f}" for f in r["files"]]
        lines.append(
            f"{verb} {len(r['files'])} of {r['scanned']} recordings, {r['bytes'] / MB:.1f} MB."
        )
        lines.append(
            f"Kept although old: {kept['linked']} linked to open cases, {kept['in_use']} in use, "
            f"{kept['unknown_use']} that could not be checked."
        )
        if kept["unknown_use"]:
            lines.append("Run as the owner of the recordings, or as root, to check them.")
        return lines + [f"Error: {e}" for e in r["errors"]]
    lines = [f"Overall: {r['status']}"]
    return lines + [f"  {n}: {c['status']} - {c['detail']}" for n, c in r["checks"].items()]


def main(argv: list[str] | None = None) -> int:
    """Exit codes: 0 good, 1 failed or degraded, 2 usage error or health is down."""
    args = _parser().parse_args(argv)
    # File names come from caller ID and may hold bytes the terminal cannot show.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    db_path = getattr(args, "db", None)
    if not db_path and args.command != "verify":
        from vani.db import DEFAULT_DB_PATH

        db_path = os.environ.get("VANI_DB_PATH") or DEFAULT_DB_PATH
    rec_dir = getattr(args, "recordings", None) or os.environ.get(
        "VANI_RECORDINGS_DIR", "/data/recordings"
    )
    code = 0
    try:
        if args.command == "backup":
            # No directory given and none configured: database only.
            recordings = args.recordings or os.environ.get("VANI_RECORDINGS_DIR")
            result = backup(
                db_path, args.out, recordings=recordings, dest_dir=args.dest, keep=args.keep
            )
            if not recordings:
                result["warnings"].append("Recordings are not included; use --recordings.")
        elif args.command == "verify":
            result = verify(args.path)
            code = 0 if result["ok"] else 1
        elif args.command == "restore":
            result = restore(args.path, args.db, args.recordings)
        elif args.command == "retention":
            result = retention(db_path, rec_dir, args.days, dry_run=not args.apply)
            code = 1 if result["errors"] else 0
        else:
            result = health(
                db_path,
                {"recordings": rec_dir},
                backup_dir=args.backups or default_backup_dir(db_path),
            )
            code = {"ok": 0, "degraded": 1, "down": 2}[result["status"]]
    except MaintenanceError as exc:
        print(json.dumps({"error": str(exc)}) if args.json else f"Error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(*_describe(args.command, result), sep="\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
