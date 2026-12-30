"""Vani HTTP API & Web Dashboard Server (Pure Python stdlib)."""

from __future__ import annotations

import base64
import csv
import datetime
import hmac
import io
import json
import mimetypes
import os
import random
import re
import shutil
import ssl
import subprocess
import sys
import threading
import uuid
import zipfile
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from vani.ami_client import AsteriskMonitor, _run_asterisk_cli
from vani.asterisk_gen import (
    render_extensions_conf,
    render_pjsip_conf,
    write_and_reload_asterisk,
)
from vani.auth import Auth, AuthError, has_role
from vani.db import Database
from vani.events import EventHub, serve_sse
from vani.incidents import IncidentError, Incidents
from vani.maintenance import backup as maint_backup
from vani.maintenance import NetworkSampler, default_backup_dir, health as maint_health, storage_summary
from vani.sip_engine import HuntGroupRouter
from vani.transcriber import get_stt_status, inspect_wav, transcribe_and_triage

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
AUDIO_EXTS = (".wav", ".wav16", ".mp3")


def organize_recordings_dir(rec_dir: str) -> dict[str, int]:
    """Move any scattered audio files into YYYY-Www/YYYY-MM-DD/ folders."""
    moved = 0
    if not os.path.isdir(rec_dir):
        return {"moved": 0}
    rec_abs = os.path.abspath(rec_dir)
    for root_dir, _, filenames in os.walk(rec_abs):
        for fn in filenames:
            if not fn.lower().endswith(AUDIO_EXTS):
                continue
            full = os.path.join(root_dir, fn)
            rel = os.path.relpath(full, rec_abs)
            # Skip files already in YYYY-Www/YYYY-MM-DD/filename
            if re.match(r"^\d{4}-W\d{2}/\d{4}-\d{2}-\d{2}/[^/]+$", rel.replace(os.sep, "/")):
                continue
            dt = datetime.datetime.fromtimestamp(os.path.getmtime(full))
            iso = dt.isocalendar()
            week_dir = f"{iso.year}-W{iso.week:02d}"
            day_dir = dt.strftime("%Y-%m-%d")
            dest_dir = os.path.join(rec_abs, week_dir, day_dir)
            os.makedirs(dest_dir, exist_ok=True)
            dest = os.path.join(dest_dir, fn)
            if os.path.abspath(full) != os.path.abspath(dest):
                if os.path.exists(dest):
                    base, ext = os.path.splitext(fn)
                    dest = os.path.join(dest_dir, f"{base}_{int(dt.timestamp())}{ext}")
                shutil.move(full, dest)
                moved += 1
    # Clean up empty directories
    for root_dir, dirs, files in os.walk(rec_abs, topdown=False):
        if os.path.abspath(root_dir) != rec_abs and not dirs and not files:
            try:
                os.rmdir(root_dir)
            except OSError:
                pass
    return {"moved": moved}


_REC_UID_RE = re.compile(
    r"_((?:[A-Za-z][\w-]*-)?\d{9,}\.\d+)(?:_\d+)?\.(?:wav|wav16|mp3)$",
    re.IGNORECASE,
)


def _enrich_recording_files(
    files: list[dict[str, Any]], rec_abs: str, db: Database | None
) -> list[dict[str, Any]]:
    """Attach desk (answered_by / desk_name) and fallback call metadata from call_logs."""
    if not db or not files:
        return files
    ext_map = {str(e["ext"]): str(e.get("name") or "") for e in db.list_extensions()}
    path_to_idx: dict[str, int] = {}
    uid_to_idx: dict[str, int] = {}
    for idx, item in enumerate(files):
        rel = str(item.get("path") or "")
        fn = str(item.get("name") or "")
        if rel:
            path_to_idx[rel] = idx
            path_to_idx[os.path.join(rec_abs, rel)] = idx
        m = _REC_UID_RE.search(fn)
        if m:
            uid_to_idx[m.group(1)] = idx

    matched: dict[int, dict[str, Any]] = {}
    with db.reader() as conn:
        path_keys = list(path_to_idx.keys())
        for i in range(0, len(path_keys), 400):
            part = path_keys[i : i + 400]
            rows = conn.execute(
                f"SELECT call_id, caller, dialed_number, answered_by, status, outcome, duration_sec, recording_path "
                f"FROM call_logs WHERE recording_path IN ({','.join('?' * len(part))})",
                part,
            ).fetchall()
            for r in rows:
                idx = path_to_idx.get(r["recording_path"])
                if idx is not None and idx not in matched:
                    matched[idx] = dict(r)

        missing_uids = [uid for uid, idx in uid_to_idx.items() if idx not in matched]
        for i in range(0, len(missing_uids), 400):
            part = missing_uids[i : i + 400]
            rows = conn.execute(
                f"SELECT call_id, caller, dialed_number, answered_by, status, outcome, duration_sec, recording_path "
                f"FROM call_logs WHERE call_id IN ({','.join('?' * len(part))})",
                part,
            ).fetchall()
            for r in rows:
                idx = uid_to_idx.get(r["call_id"])
                if idx is not None and idx not in matched:
                    matched[idx] = dict(r)

    for idx, item in enumerate(files):
        row = matched.get(idx)
        if not row:
            item.setdefault("answered_by", "")
            item.setdefault("desk_name", "")
            continue
        ans = str(row.get("answered_by") or "")
        desk_name = f"{ans} {ext_map[ans]}".strip() if ans and ext_map.get(ans) else ans
        item["answered_by"] = ans
        item["desk_name"] = desk_name
        item["caller"] = str(row.get("caller") or "")
        item["dialed_number"] = str(row.get("dialed_number") or "")
        item["call_id"] = str(row.get("call_id") or "")
        if not item.get("duration_sec") and row.get("duration_sec"):
            item["duration_sec"] = float(row["duration_sec"])
    return files


def _filter_enriched_files(
    files: list[dict[str, Any]], desk: str = "", line: str = ""
) -> list[dict[str, Any]]:
    d_f = desk.strip()
    l_f = line.strip()
    if not d_f and not l_f:
        return files
    out = []
    for item in files:
        if d_f and str(item.get("answered_by") or "") != d_f:
            continue
        if l_f and str(item.get("dialed_number") or "") != l_f:
            continue
        out.append(item)
    return out


def _log_filters(qs: dict[str, list[str]]) -> dict[str, Any]:
    return {
        "q": (qs.get("q", [""])[0] or "").strip(),
        "status": (qs.get("status", [""])[0] or "").strip(),
        "from_": qs.get("from", [None])[0] or None,
        "to": qs.get("to", [None])[0] or None,
        "dialed_number": (qs.get("line", qs.get("dialed_number", [""]))[0] or "").strip(),
        "answered_by": (qs.get("desk", qs.get("answered_by", [""]))[0] or "").strip(),
    }


def _disk_warning(db_path: str) -> dict[str, Any] | None:
    try:
        warn_pct = int(os.environ.get("VANI_DISK_WARN_PCT", "80") or "80")
    except ValueError:
        warn_pct = 80
    anchor = os.path.dirname(os.path.abspath(db_path))
    if not os.path.exists(anchor):
        anchor = "/"
    try:
        usage = shutil.disk_usage(anchor)
    except OSError:
        return None
    if usage.total <= 0:
        return None
    used_pct = round(100.0 * usage.used / usage.total, 1)
    if used_pct < warn_pct:
        return None
    return {
        "used_pct": used_pct,
        "free_bytes": int(usage.free),
        "total_bytes": int(usage.total),
        "threshold_pct": warn_pct,
    }


def browse_recordings_dir(
    rec_dir: str,
    rel_path: str = "",
    mode: str = "weekly",
    query: str = "",
    db: Database | None = None,
    desk: str = "",
    line: str = "",
) -> dict[str, Any]:
    """Browse recordings like a file manager (weekly->daily or daily folders)."""
    rec_abs = os.path.abspath(rec_dir)
    clean_rel = rel_path.strip("/\\")
    q = query.strip().lower()
    desk_f = desk.strip()
    line_f = line.strip()

    if not os.path.isdir(rec_abs):
        return {"path": "", "breadcrumbs": [], "folders": [], "files": []}

    # If search query or root desk/line filter is active, return matching files across all folders
    if q or ((desk_f or line_f) and not clean_rel):
        matched: list[dict[str, Any]] = []
        for root_dir, _, filenames in os.walk(rec_abs):
            for fn in filenames:
                if not fn.lower().endswith(AUDIO_EXTS):
                    continue
                full = os.path.join(root_dir, fn)
                rel = os.path.relpath(full, rec_abs).replace(os.sep, "/")
                if q and q not in rel.lower():
                    continue
                wav_meta = inspect_wav(full) if fn.lower().endswith((".wav", ".wav16")) else {}
                matched.append(
                    {
                        "name": fn,
                        "path": rel,
                        "size_bytes": os.path.getsize(full),
                        "duration_sec": wav_meta.get("duration_sec", 0.0),
                        "mtime": int(os.path.getmtime(full)),
                        "url": f"/api/recordings/file?path={quote(rel)}",
                    }
                )
        matched.sort(key=lambda x: x["mtime"], reverse=True)
        limit = len(matched) if (desk_f or line_f) else 200
        top = _enrich_recording_files(matched[:limit], rec_abs, db)
        top = _filter_enriched_files(top, desk_f, line_f)[:200]
        return {"path": "", "breadcrumbs": [], "folders": [], "files": top}

    # Daily flat-folder virtual view (flattens YYYY-Www/YYYY-MM-DD into YYYY-MM-DD)
    if mode == "daily" and not clean_rel:
        day_map: dict[str, dict[str, Any]] = {}
        root_files: list[dict[str, Any]] = []
        for root_dir, _, filenames in os.walk(rec_abs):
            for fn in filenames:
                if not fn.lower().endswith(AUDIO_EXTS):
                    continue
                full = os.path.join(root_dir, fn)
                rel = os.path.relpath(full, rec_abs).replace(os.sep, "/")
                sz = os.path.getsize(full)
                m_day = re.search(r"(\d{4}-\d{2}-\d{2})", rel)
                if m_day:
                    day = m_day.group(1)
                    folder_rel = os.path.dirname(rel)
                    entry = day_map.setdefault(
                        day, {"name": day, "path": folder_rel, "item_count": 0, "total_bytes": 0}
                    )
                    entry["item_count"] += 1
                    entry["total_bytes"] += sz
                else:
                    wav_meta = inspect_wav(full) if fn.lower().endswith((".wav", ".wav16")) else {}
                    root_files.append(
                        {
                            "name": fn,
                            "path": rel,
                            "size_bytes": sz,
                            "duration_sec": wav_meta.get("duration_sec", 0.0),
                            "mtime": int(os.path.getmtime(full)),
                            "url": f"/api/recordings/file?path={quote(rel)}",
                        }
                    )
        folders = sorted(day_map.values(), key=lambda x: x["name"], reverse=True)
        _enrich_recording_files(root_files, rec_abs, db)
        return {"path": "", "breadcrumbs": [], "folders": folders, "files": root_files}

    # Standard hierarchical folder view (Weekly -> Daily -> Files)
    target_dir = os.path.normpath(os.path.join(rec_abs, clean_rel)) if clean_rel else rec_abs
    if not target_dir.startswith(rec_abs) or not os.path.isdir(target_dir):
        return {"path": "", "breadcrumbs": [], "folders": [], "files": []}

    folders: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for entry in sorted(os.scandir(target_dir), key=lambda e: e.name, reverse=True):
        if entry.is_dir():
            cnt = 0
            total_b = 0
            for r, _, fns in os.walk(entry.path):
                for fn in fns:
                    if fn.lower().endswith(AUDIO_EXTS):
                        cnt += 1
                        total_b += os.path.getsize(os.path.join(r, fn))
            if cnt > 0:
                rel_sub = os.path.relpath(entry.path, rec_abs).replace(os.sep, "/")
                folders.append(
                    {
                        "name": entry.name,
                        "path": rel_sub,
                        "item_count": cnt,
                        "total_bytes": total_b,
                    }
                )
        elif entry.is_file() and entry.name.lower().endswith(AUDIO_EXTS):
            rel_file = os.path.relpath(entry.path, rec_abs).replace(os.sep, "/")
            wav_meta = (
                inspect_wav(entry.path)
                if entry.name.lower().endswith((".wav", ".wav16"))
                else {}
            )
            files.append(
                {
                    "name": entry.name,
                    "path": rel_file,
                    "size_bytes": entry.stat().st_size,
                    "duration_sec": wav_meta.get("duration_sec", 0.0),
                    "mtime": int(entry.stat().st_mtime),
                    "url": f"/api/recordings/file?path={quote(rel_file)}",
                }
            )

    files.sort(key=lambda x: x["mtime"], reverse=True)
    _enrich_recording_files(files, rec_abs, db)
    files = _filter_enriched_files(files, desk_f, line_f)
    crumbs = []
    if clean_rel:
        acc = []
        for part in clean_rel.split("/"):
            acc.append(part)
            crumbs.append({"name": part, "path": "/".join(acc)})

    return {"path": clean_rel, "breadcrumbs": crumbs, "folders": folders, "files": files}


class VaniContext:
    """Shared application state for HTTP request handlers."""

    def __init__(
        self,
        db: Database,
        router: HuntGroupRouter,
        asterisk_dir: str,
        monitor: AsteriskMonitor | None = None,
        admin_user: str = "admin",
        admin_pass: str = "",
    ) -> None:
        self.db = db
        self.router = router
        self.asterisk_dir = asterisk_dir
        self.monitor = monitor
        self.admin_user = admin_user
        self.admin_pass = admin_pass
        self.auth = Auth(db, admin_user=admin_user, admin_pass=admin_pass)
        self.incidents = Incidents(db)
        self.events = EventHub()
        self.net_sampler = NetworkSampler()
        if hasattr(self.router, "set_event_callback"):
            self.router.set_event_callback(lambda kind, data=None: self.events.publish(kind, data))

    def emit(self, event_type: str, data: Any = None) -> None:
        try:
            self.events.publish(event_type, data)
        except Exception:
            pass

    def sync_asterisk(self) -> dict[str, Any]:
        return write_and_reload_asterisk(self.db, self.asterisk_dir)

    def trunk_health(self) -> dict[str, dict[str, str]]:
        trunks = self.db.list_trunks()
        if not trunks:
            return {}
        if shutil.which("asterisk") is None:
            return {str(t["id"]): {"status": "SIMULATOR", "detail": "Simulator mode"} for t in trunks}
        try:
            out = _run_asterisk_cli("pjsip show endpoints")
        except Exception:
            out = ""
        res: dict[str, dict[str, str]] = {}
        for t in trunks:
            tid = str(t["id"])
            ep = f"trunk-{tid}"
            state = "UNKNOWN"
            for line in out.splitlines():
                if ep in line and "Endpoint:" in line:
                    low = line.lower()
                    if "unavailable" in low:
                        state = "UNREACHABLE"
                    elif "not in use" in low or "in use" in low or "avail" in low:
                        state = "ONLINE"
                    break
            res[tid] = {"status": state, "endpoint": ep}
        return res

    def check_auth(self, auth_header: str | None) -> bool:
        """Verify HTTP Basic Auth when VANI_ADMIN_PASS is configured."""
        if not self.admin_pass:
            return True
        if not auth_header or not auth_header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            user, pwd = decoded.split(":", 1)
        except Exception:
            return False
        return hmac.compare_digest(user, self.admin_user) and hmac.compare_digest(
            pwd, self.admin_pass
        )


def make_handler(ctx: VaniContext) -> type[BaseHTTPRequestHandler]:
    """Create a request handler class bound to VaniContext."""

    class VaniHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if os.environ.get("VANI_QUIET_LOGS") != "1":
                sys.stderr.write(f"[vani-http] {self.address_string()} - {format % args}\n")

        def _send_json(self, payload: Any, status: int = 200, headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_auth_error(self, err: AuthError) -> None:
            headers = {}
            retry = getattr(err, "retry_after", None)
            if retry is not None:
                headers["Retry-After"] = str(int(retry))
            self._send_json(
                {"error": str(err), "code": type(err).__name__.lower()},
                getattr(err, "status", 400),
                headers=headers or None,
            )

        def _client_ip(self) -> str:
            return self.client_address[0] if self.client_address else ""

        def _session_token(self) -> str:
            raw = self.headers.get("Cookie", "")
            if not raw:
                return ""
            c = SimpleCookie()
            try:
                c.load(raw)
            except Exception:
                return ""
            m = c.get("vani_session")
            return m.value if m else ""

        def _current_user(self) -> dict[str, Any] | None:
            tok = self._session_token()
            if tok:
                u = ctx.auth.user_for_token(tok)
                if u:
                    return u
            auth_hdr = self.headers.get("Authorization")
            if auth_hdr:
                u = ctx.auth.user_for_basic(auth_hdr, ip=self._client_ip())
                if u:
                    return u
                if ctx.admin_pass and ctx.check_auth(auth_hdr):
                    return {"id": 0, "username": ctx.admin_user, "role": "admin", "display_name": ctx.admin_user, "ext": ""}
            return None

        def _require_auth(self, min_role: str = "operator") -> dict[str, Any] | None:
            user = self._current_user()
            if user:
                if not has_role(user, min_role):
                    self._send_json({"error": "Permission denied"}, 403)
                    return None
                return user
            if not ctx.admin_pass and not ctx.auth.list_users():
                return {"id": 0, "username": "local", "role": "admin", "display_name": "Local Operator", "ext": ""}
            body = json.dumps({"error": "Authentication required"}).encode("utf-8")
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", 'Basic realm="Vani Emergency PBX"')
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_auth_error(self, err: AuthError) -> None:
            headers = {}
            retry = getattr(err, "retry_after", None)
            if retry is not None:
                headers["Retry-After"] = str(int(retry))
            self._send_json(
                {"error": str(err), "code": type(err).__name__.lower()},
                getattr(err, "status", 400),
                headers=headers or None,
            )
            return None

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def _serve_static(self, rel_path: str) -> None:
            if rel_path in ("", "/"):
                rel_path = "index.html"
            elif rel_path in ("/login", "/login/"):
                rel_path = "login.html"
            elif rel_path in ("/phone", "/phone/"):
                rel_path = "phone.html"
            elif rel_path in ("/wallboard", "/wallboard/"):
                rel_path = "wallboard.html"
            elif rel_path in ("/app", "/app/"):
                rel_path = "app_download.html"
            rel_path = rel_path.lstrip("/")
            safe_path = os.path.normpath(os.path.join(STATIC_DIR, rel_path))
            if not safe_path.startswith(os.path.abspath(STATIC_DIR)) or not os.path.isfile(safe_path):
                self._send_json({"error": "Not found"}, 404)
                return
            ctype, _ = mimetypes.guess_type(safe_path)
            with open(safe_path, "rb") as f:
                data = f.read()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/health":
                self._send_json(
                    {
                        "status": "ok",
                        "asterisk_installed": shutil.which("asterisk") is not None,
                        "ami_synced": ctx.monitor.last_sync_ok if ctx.monitor else False,
                        "stt_status": get_stt_status(),
                    }
                )
                return

            if not path.startswith("/api/"):
                self._serve_static(path)
                return

            if path == "/api/me":
                user = self._current_user()
                if user:
                    self._send_json({"user": user, "setup_mode": False})
                    return
                if not ctx.admin_pass and not ctx.auth.list_users():
                    self._send_json({"user": None, "setup_mode": True})
                    return
                self._send_json({"error": "Authentication required"}, 401)
                return

            actor = self._require_auth()
            if not actor:
                return

            if path == "/api/events":
                serve_sse(self, ctx.events, authorized=lambda: self._current_user() is not None or (not ctx.admin_pass and not ctx.auth.list_users()))
                return

            if path == "/api/status":
                today_str = datetime.datetime.now().strftime("%Y-%m-%d")
                self._send_json(
                    {
                        "service": "Vani Emergency SIP PBX",
                        "version": "1.0.0",
                        "asterisk_installed": shutil.which("asterisk") is not None,
                        "ami_synced": ctx.monitor.last_sync_ok if ctx.monitor else False,
                        "stt_status": get_stt_status(),
                        "ai_triage_enabled": ctx.db.is_ai_triage_enabled(),
                        "call_stats": ctx.db.get_call_stats(),
                        "reports": ctx.db.get_reports(),
                        "today_report": ctx.db.get_reports(from_=today_str, to=today_str),
                        "disk_warning": _disk_warning(ctx.db.db_path),
                        "asterisk_channels": ctx.monitor.get_active_channels() if ctx.monitor else [],
                        "auth_enabled": bool(ctx.admin_pass) or bool(ctx.auth.list_users()),
                        "sip_port": ctx.router.sip_port,
                        "extensions": ctx.db.list_extensions(),
                        "hunt_groups": ctx.db.list_hunt_groups(),
                        "trunks": ctx.db.list_trunks(),
                        "forward_presets": ctx.db.list_forward_presets(),
                        "active_calls": ctx.router.get_active_calls(),
                        "call_logs": ctx.db.list_call_logs(limit=30),
                        "triage_notes": ctx.db.list_triage_notes(limit=50),
                        "incident_totals": ctx.incidents.incident_totals(),
                        "callback_totals": ctx.incidents.callback_totals(),
                        "shift_notes": ctx.incidents.list_shift_notes(),
                        "trunk_health": ctx.trunk_health(),
                        "caller_flags": ctx.db.list_caller_flags(),
                    }
                )
                return

            if path == "/api/incidents":
                qs = parse_qs(urlparse(self.path).query)
                status_f = (qs.get("status", [None])[0] or None)
                q = (qs.get("q", [""])[0] or "").strip()
                limit = int(qs.get("limit", ["50"])[0] or "50")
                before_id = qs.get("before_id", [None])[0]
                items = ctx.incidents.list(status=status_f, q=q, limit=limit, before_id=int(before_id) if before_id else None)
                self._send_json({"incidents": items})
                return

            if path.startswith("/api/incidents/"):
                inc_id = unquote(path.split("/")[3])
                try:
                    self._send_json({"incident": ctx.incidents.get(inc_id)})
                except IncidentError as e:
                    self._send_json({"error": str(e), "code": e.code}, e.status)
                return

            if path == "/api/callbacks":
                qs = parse_qs(urlparse(self.path).query)
                status_f = (qs.get("status", [None])[0] or None)
                limit = int(qs.get("limit", ["100"])[0] or "100")
                self._send_json({"callbacks": ctx.incidents.list_callbacks(status=status_f, limit=limit)})
                return

            if path.startswith("/api/callers/") and path.endswith("/history"):
                number = unquote(path.split("/")[3])
                qs = parse_qs(urlparse(self.path).query)
                limit = int(qs.get("limit", ["50"])[0] or "50")
                self._send_json(ctx.incidents.caller_history(number, limit=limit))
                return

            if path == "/api/users":
                if not self._require_auth("admin"):
                    return
                self._send_json({"users": ctx.auth.list_users()})
                return

            if path == "/api/audit":
                if not self._require_auth("admin"):
                    return
                qs = parse_qs(urlparse(self.path).query)
                limit = int(qs.get("limit", ["100"])[0] or "100")
                before_id = qs.get("before_id", [None])[0]
                self._send_json({"audit": ctx.auth.list_audit(limit=limit, before_id=int(before_id) if before_id else None)})
                return

            if path == "/api/health":
                if not self._require_auth("admin"):
                    return
                rec_dir = os.path.abspath(os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings"))
                bdir = default_backup_dir(ctx.db.db_path)
                res = maint_health(ctx.db.db_path, dirs=[rec_dir], backup_dir=bdir)
                res["asterisk_installed"] = shutil.which("asterisk") is not None
                res["db_path"] = ctx.db.db_path
                self._send_json(res)
                return

            if path == "/api/backups":
                if not self._require_auth("admin"):
                    return
                bdir = default_backup_dir(ctx.db.db_path)
                items = []
                if os.path.isdir(bdir):
                    for fn in sorted(os.listdir(bdir), reverse=True):
                        if not fn.endswith(".tar.gz"):
                            continue
                        full = os.path.join(bdir, fn)
                        if os.path.isfile(full):
                            st_f = os.stat(full)
                            items.append({"filename": fn, "size": st_f.st_size, "mtime": int(st_f.st_mtime), "url": f"/api/backup/download?file={quote(fn)}"})
                self._send_json({"backups": items, "backup_dir": bdir})
                return

            if path == "/api/backup/download":
                if not self._require_auth("admin"):
                    return
                bdir = os.path.abspath(default_backup_dir(ctx.db.db_path))
                qs = parse_qs(urlparse(self.path).query)
                fn = os.path.basename((qs.get("file", [""])[0] or "").strip())
                target = os.path.normpath(os.path.join(bdir, fn))
                if not fn or not fn.endswith(".tar.gz") or not target.startswith(bdir + os.sep) or not os.path.isfile(target):
                    self._send_json({"error": "Backup not found"}, 404)
                    return
                with open(target, "rb") as f:
                    data = f.read()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Disposition", f'attachment; filename="{fn}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/caller-flags":
                self._send_json({"caller_flags": ctx.db.list_caller_flags()})
                return

            if path.startswith("/api/extensions/") and path.endswith("/provisioning"):
                if not self._require_auth("admin"):
                    return
                ext = unquote(path.split("/")[3])
                row = ctx.db.get_extension(ext)
                if not row:
                    self._send_json({"error": "Extension not found"}, 404)
                    return
                qs = parse_qs(urlparse(self.path).query)
                fmt = (qs.get("format", ["json"])[0] or "json").strip().lower()
                srv = (qs.get("server", [""])[0] or self.headers.get("Host", "localhost").split(":")[0]).strip()
                sip_port = int(ctx.router.sip_port or 5060)
                if fmt == "cisco":
                    from xml.sax.saxutils import escape as xml_esc
                    mac = re.sub(r"[^0-9A-Fa-f]", "", qs.get("mac", ["000000000000"])[0] or "000000000000").upper()[:12] or "000000000000"
                    xml = (
                        f"<device>\n  <deviceProtocol>SIP</deviceProtocol>\n"
                        f"  <devicePool><callManagerGroup><members><member priority=\"0\"><callManager>"
                        f"<ports><sipPort>{sip_port}</sipPort></ports><processNodeName>{xml_esc(srv)}</processNodeName>"
                        f"</callManager></member></members></callManagerGroup></devicePool>\n"
                        f"  <sipProfile><sipLines><line button=\"1\">\n"
                        f"    <featureID>9</featureID>\n"
                        f"    <featureLabel>{xml_esc(row['name'])}</featureLabel>\n"
                        f"    <proxy>{xml_esc(srv)}</proxy>\n"
                        f"    <port>{sip_port}</port>\n"
                        f"    <name>{xml_esc(row['ext'])}</name>\n"
                        f"    <displayName>{xml_esc(row['name'])}</displayName>\n"
                        f"    <authName>{xml_esc(row['ext'])}</authName>\n"
                        f"    <authPassword>{xml_esc(row.get('sip_password', ''))}</authPassword>\n"
                        f"  </line></sipLines></sipProfile>\n</device>\n"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/xml; charset=utf-8")
                    self.send_header("Content-Disposition", f'attachment; filename="SEP{mac}.cnf.xml"')
                    self.send_header("Content-Length", str(len(xml)))
                    self.end_headers()
                    self.wfile.write(xml)
                    return
                self._send_json({
                    "ext": row["ext"],
                    "name": row["name"],
                    "server": srv,
                    "sip_port": sip_port,
                    "ws_port": 8089,
                    "sip_password": row.get("sip_password", ""),
                })
                return

            if path == "/api/shift-notes":
                self._send_json({"shift_notes": ctx.incidents.list_shift_notes()})
                return

            if path == "/api/logs.csv":
                qs = parse_qs(urlparse(self.path).query)
                flt = _log_filters(qs)
                raw_limit = (qs.get("limit", [""])[0] or "").strip()
                if raw_limit and raw_limit.lower() != "all":
                    logs = ctx.db.list_call_logs(limit=int(raw_limit), **flt)
                else:
                    logs = ctx.db.iter_call_logs(**flt)
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["id", "call_id", "caller", "dialed_number", "status", "answered_by", "duration_sec", "started_at", "simulated"])
                for r in logs:
                    w.writerow([r.get("id"), r.get("call_id"), r.get("caller"), r.get("dialed_number"), r.get("status"), r.get("answered_by"), r.get("duration_sec"), r.get("started_at"), r.get("simulated")])
                data = buf.getvalue().encode("utf-8")
                tag = "-".join(re.sub(r"[^A-Za-z0-9._-]", "", x) for x in (flt["from_"], flt["to"]) if x)
                fname = f"vani-call-log-{tag}.csv" if tag else "vani-call-log.csv"
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/logs/recordings.zip":
                qs = parse_qs(urlparse(self.path).query)
                flt = _log_filters(qs)
                rec_dir = os.path.abspath(os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings"))
                by_name: dict[str, str] | None = None
                seen_paths: set[str] = set()
                seen_arc: set[str] = set()
                zip_buf = io.BytesIO()
                added = 0
                with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_STORED) as zf:
                    for r in ctx.db.iter_call_logs(**flt):
                        rp = str(r.get("recording_path") or "").strip()
                        if not rp:
                            continue
                        target = ""
                        cand = os.path.normpath(rp if os.path.isabs(rp) else os.path.join(rec_dir, rp.lstrip("/\\")))
                        if cand.startswith(rec_dir + os.sep) and os.path.isfile(cand):
                            target = cand
                        elif os.path.isdir(rec_dir):
                            if by_name is None:
                                by_name = {}
                                for root_d, _, fns in os.walk(rec_dir):
                                    for fn in fns:
                                        if fn.lower().endswith(AUDIO_EXTS) and fn not in by_name:
                                            by_name[fn] = os.path.join(root_d, fn)
                            target = by_name.get(os.path.basename(rp), "")
                        if not target or target in seen_paths or not os.path.isfile(target):
                            continue
                        seen_paths.add(target)
                        arc = os.path.basename(target)
                        if arc in seen_arc:
                            base, ext = os.path.splitext(arc)
                            arc = f"{base}_{r.get('id')}{ext}"
                        seen_arc.add(arc)
                        zf.write(target, arcname=arc)
                        added += 1
                if added == 0:
                    self._send_json({"error": "No recordings found for this filter."}, 404)
                    return
                data = zip_buf.getvalue()
                tag = "-".join(re.sub(r"[^A-Za-z0-9._-]", "", x) for x in (flt["from_"], flt["to"]) if x)
                fname = f"vani-recordings-{tag}.zip" if tag else "vani-recordings.zip"
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/reports.csv":
                qs = parse_qs(urlparse(self.path).query)
                rep = ctx.db.get_reports(
                    from_=(qs.get("from", [None])[0] or None),
                    to=(qs.get("to", [None])[0] or None),
                )
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["metric", "value"])
                totals = rep.get("totals") or rep
                for k, v in totals.items():
                    if not isinstance(v, (list, dict)):
                        w.writerow([k, v])
                data = buf.getvalue().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="vani-reports.csv"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/triage":
                self._send_json({"triage_notes": ctx.db.list_triage_notes(limit=100)})
                return

            if path == "/api/reports":
                qs = parse_qs(urlparse(self.path).query)
                rep = ctx.db.get_reports(
                    from_=(qs.get("from", [None])[0] or None),
                    to=(qs.get("to", [None])[0] or None),
                )
                rep["sla"] = ctx.incidents.sla_summary()
                self._send_json(rep)
                return

            if path == "/api/analytics/system":
                if not self._require_auth("supervisor"):
                    return
                rec_dir = os.path.abspath(os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings"))
                bdir = default_backup_dir(ctx.db.db_path)
                self._send_json(
                    {
                        "storage": storage_summary(ctx.db.db_path, rec_dir, bdir),
                        "network": ctx.net_sampler.sample(),
                    }
                )
                return

            if path == "/api/forward-presets":
                self._send_json({"forward_presets": ctx.db.list_forward_presets()})
                return

            if path == "/api/app/files":
                dist_dir = os.environ.get(
                    "VANI_APP_DIST_DIR",
                    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "desktop-app", "dist")),
                )
                repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
                items: list[dict[str, Any]] = []
                if os.path.isdir(dist_dir):
                    for fn in sorted(os.listdir(dist_dir)):
                        full = os.path.join(dist_dir, fn)
                        if not os.path.isfile(full):
                            continue
                        low = fn.lower()
                        if low.endswith((".appimage", ".deb")):
                            os_name = "linux"
                            label = "Download Linux AppImage" if low.endswith(".appimage") else "Download Linux .deb"
                        elif low.endswith((".exe", ".zip")):
                            os_name = "windows"
                            label = "Download Windows .exe" if low.endswith(".exe") else "Download Windows App (.zip with .exe)"
                        else:
                            continue
                        mb = f"{os.path.getsize(full) / (1024 * 1024):.1f} MB"
                        items.append(
                            {
                                "os": os_name,
                                "label": label,
                                "filename": fn,
                                "size_mb": mb,
                                "url": f"/api/app/download?file={quote(fn)}",
                            }
                        )
                # Always include lightweight quick-launchers as fallback
                win_bat = os.path.join(repo_root, "Vani-Clean-Phone-Windows.bat")
                if os.path.isfile(win_bat):
                    items.append(
                        {
                            "os": "windows",
                            "label": "Windows Quick Launcher (.bat)",
                            "filename": "Vani-Clean-Phone-Windows.bat",
                            "size_mb": "1 KB",
                            "url": "/api/app/download?file=Vani-Clean-Phone-Windows.bat",
                        }
                    )
                lin_sh = os.path.join(repo_root, "install_desktop_app.sh")
                if os.path.isfile(lin_sh):
                    items.append(
                        {
                            "os": "linux",
                            "label": "Linux Desktop Shortcut Installer (.sh)",
                            "filename": "install_desktop_app.sh",
                            "size_mb": "1 KB",
                            "url": "/api/app/download?file=install_desktop_app.sh",
                        }
                    )
                self._send_json({"files": items})
                return

            if path == "/api/app/download":
                dist_dir = os.path.abspath(
                    os.environ.get(
                        "VANI_APP_DIST_DIR",
                        os.path.join(os.path.dirname(__file__), "..", "desktop-app", "dist"),
                    )
                )
                repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
                qs = parse_qs(urlparse(self.path).query)
                fn = os.path.basename((qs.get("file", [""])[0] or "").strip())
                cand = os.path.join(dist_dir, fn)
                if not os.path.isfile(cand) and fn in ("Vani-Clean-Phone-Windows.bat", "install_desktop_app.sh"):
                    cand = os.path.join(repo_root, fn)
                if not fn or not os.path.isfile(cand):
                    self._send_json({"error": "Installer not found"}, 404)
                    return
                with open(cand, "rb") as f:
                    data = f.read()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", f'attachment; filename="{fn}"')
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/recordings/browse":
                rec_dir = os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings")
                qs = parse_qs(urlparse(self.path).query)
                rel_path = (qs.get("path", [""])[0] or "").strip()
                mode = (qs.get("mode", ["weekly"])[0] or "weekly").strip()
                query = (qs.get("q", [""])[0] or "").strip()
                desk = (qs.get("desk", [""])[0] or "").strip()
                line = (qs.get("line", [""])[0] or "").strip()
                self._send_json(browse_recordings_dir(rec_dir, rel_path, mode, query, db=ctx.db, desk=desk, line=line))
                return

            if path == "/api/recordings/zip":
                rec_dir = os.path.abspath(os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings"))
                qs = parse_qs(urlparse(self.path).query)
                rel_path = (qs.get("path", [""])[0] or "").strip()
                mode = (qs.get("mode", ["weekly"])[0] or "weekly").strip()
                query = (qs.get("q", [""])[0] or "").strip()
                desk = (qs.get("desk", [""])[0] or "").strip()
                line = (qs.get("line", [""])[0] or "").strip()
                res = browse_recordings_dir(rec_dir, rel_path, mode, query, db=ctx.db, desk=desk, line=line)
                file_items = list(res.get("files") or [])
                if not file_items and rel_path:
                    # Folder may contain subfolders (e.g., weekly folder)
                    target_dir = os.path.normpath(os.path.join(rec_dir, rel_path.strip("/\\")))
                    if target_dir.startswith(rec_dir + os.sep) and os.path.isdir(target_dir):
                        walked: list[dict[str, Any]] = []
                        for r_dir, _, fns in os.walk(target_dir):
                            for fn in fns:
                                if fn.lower().endswith(AUDIO_EXTS):
                                    full = os.path.join(r_dir, fn)
                                    rel = os.path.relpath(full, rec_dir).replace(os.sep, "/")
                                    walked.append({"name": fn, "path": rel, "duration_sec": 0.0})
                        _enrich_recording_files(walked, rec_dir, ctx.db)
                        file_items = _filter_enriched_files(walked, desk, line)
                if not file_items:
                    self._send_json({"error": "No recordings found in this folder."}, 404)
                    return
                zip_buf = io.BytesIO()
                seen_arc: set[str] = set()
                with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_STORED) as zf:
                    for item in file_items:
                        target = os.path.normpath(os.path.join(rec_dir, str(item.get("path") or "")))
                        if not target.startswith(rec_dir + os.sep) or not os.path.isfile(target):
                            continue
                        arc = os.path.basename(target)
                        if arc in seen_arc:
                            base, ext = os.path.splitext(arc)
                            arc = f"{base}_{len(seen_arc)}{ext}"
                        seen_arc.add(arc)
                        zf.write(target, arcname=arc)
                data = zip_buf.getvalue()
                tag = re.sub(r"[^A-Za-z0-9._-]", "_", rel_path.strip("/\\") or "all")
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="vani-recordings-{tag}.zip"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/recordings":
                rec_dir = os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings")
                qs = parse_qs(urlparse(self.path).query)
                filter_date = (qs.get("date", [""])[0] or "").strip()
                query = (qs.get("q", [""])[0] or "").strip().lower()
                date_map: dict[str, dict[str, Any]] = {}
                files: list[dict[str, Any]] = []

                if os.path.isdir(rec_dir):
                    for root_dir, _, filenames in os.walk(rec_dir):
                        for fn in filenames:
                            if not fn.lower().endswith((".wav", ".wav16", ".mp3")):
                                continue
                            full = os.path.join(root_dir, fn)
                            rel = os.path.relpath(full, rec_dir)
                            parts = rel.split(os.sep)
                            date_folder = parts[0] if len(parts) > 1 else "root"
                            sz = os.path.getsize(full)
                            mtime = int(os.path.getmtime(full))

                            entry = date_map.setdefault(
                                date_folder, {"date": date_folder, "count": 0, "total_bytes": 0}
                            )
                            entry["count"] += 1
                            entry["total_bytes"] += sz

                            if filter_date and date_folder != filter_date:
                                continue
                            if query and query not in rel.lower():
                                continue

                            wav_meta = inspect_wav(full) if fn.lower().endswith((".wav", ".wav16")) else {}
                            files.append(
                                {
                                    "path": rel,
                                    "filename": fn,
                                    "date": date_folder,
                                    "size_bytes": sz,
                                    "duration_sec": wav_meta.get("duration_sec", 0.0),
                                    "mtime": mtime,
                                    "url": f"/api/recordings/file?path={quote(rel)}",
                                }
                            )

                files.sort(key=lambda x: x["mtime"], reverse=True)
                dates = sorted(date_map.values(), key=lambda d: d["date"], reverse=True)
                self._send_json({"dates": dates, "recordings": files[:200]})
                return

            if path == "/api/recordings/file":
                rec_dir = os.path.abspath(os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings"))
                qs = parse_qs(urlparse(self.path).query)
                rel = (qs.get("path", [""])[0] or "").strip()
                download = qs.get("download", ["0"])[0] == "1"
                target = os.path.normpath(os.path.join(rec_dir, rel))
                if not rel or not target.startswith(rec_dir + os.sep) or not os.path.isfile(target):
                    self._send_json({"error": "Recording not found"}, 404)
                    return
                with open(target, "rb") as f:
                    data = f.read()
                ctype = "audio/mpeg" if target.lower().endswith(".mp3") else "audio/wav"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Accept-Ranges", "bytes")
                if download:
                    self.send_header(
                        "Content-Disposition",
                        f'attachment; filename="{os.path.basename(target)}"',
                    )
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/extensions":
                self._send_json({"extensions": ctx.db.list_extensions()})
                return

            if path == "/api/hunt-groups":
                self._send_json({"hunt_groups": ctx.db.list_hunt_groups()})
                return

            if path == "/api/trunks":
                self._send_json({"trunks": ctx.db.list_trunks()})
                return

            if path == "/api/logs":
                qs = parse_qs(urlparse(self.path).query)
                flt = _log_filters(qs)
                items = ctx.db.list_call_logs(
                    limit=int(qs.get("limit", ["50"])[0] or "50"),
                    **flt,
                )
                summary = ctx.db.summarize_call_logs(**flt)
                self._send_json({"call_logs": items, "logs": items, "summary": summary})
                return

            if path == "/api/asterisk/config":
                self._send_json(
                    {
                        "pjsip_conf": render_pjsip_conf(ctx.db),
                        "extensions_conf": render_extensions_conf(ctx.db),
                    }
                )
                return

            self._send_json({"error": "Unknown API endpoint"}, 404)

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/api/login", "/api/logout", "/api/setup"):
                try:
                    body = self._read_json()
                except json.JSONDecodeError:
                    self._send_json({"error": "Invalid JSON body"}, 400)
                    return
                ip = self._client_ip()
                if path == "/api/login":
                    try:
                        token, user = ctx.auth.login(body.get("username", ""), body.get("password", ""), ip=ip)
                        cookie = f"vani_session={token}; HttpOnly; SameSite=Lax; Path=/"
                        self._send_json({"user": user}, 200, headers={"Set-Cookie": cookie})
                    except AuthError as e:
                        self._send_auth_error(e)
                    return
                if path == "/api/setup":
                    try:
                        fwd = bool(self.headers.get("X-Forwarded-For"))
                        ctx.auth.setup(body.get("username", ""), body.get("password", ""), ip=ip, forwarded=fwd)
                        token, user = ctx.auth.login(body.get("username", ""), body.get("password", ""), ip=ip)
                        cookie = f"vani_session={token}; HttpOnly; SameSite=Lax; Path=/"
                        self._send_json({"user": user}, 201, headers={"Set-Cookie": cookie})
                    except AuthError as e:
                        self._send_auth_error(e)
                    return
                if path == "/api/logout":
                    tok = self._session_token()
                    if tok:
                        ctx.auth.logout(tok, ip=ip)
                    cookie = "vani_session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
                    self._send_json({"ok": True}, 200, headers={"Set-Cookie": cookie})
                    return

            is_local_asterisk = self.client_address[0] in ("127.0.0.1", "::1")
            actor = None
            if not (path in ("/api/triage/ingest", "/api/calls/record") and is_local_asterisk):
                actor = self._require_auth()
                if not actor:
                    return
            actor_name = (actor or {}).get("username", "system")

            # Support raw audio/wav upload directly from Asterisk or Clean Phone app
            ctype = (self.headers.get("Content-Type") or "").lower()
            if path == "/api/triage/ingest" and "audio/wav" in ctype:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_audio = self.rfile.read(length) if length > 0 else b""
                rec_dir = os.environ.get("VANI_RECORDINGS_DIR", "/tmp/vani_data/recordings")
                os.makedirs(rec_dir, exist_ok=True)
                cid = f"triage-{uuid.uuid4().hex[:10]}"
                wav_path = os.path.join(rec_dir, f"{cid}.wav")
                with open(wav_path, "wb") as f:
                    f.write(raw_audio)
                caller = self.headers.get("X-Caller", "Unknown")
                dialed = self.headers.get("X-Dialed", "100")
                lang = self.headers.get("X-Language", "ne")
                result = transcribe_and_triage(audio_path=wav_path, language=lang)
                note = ctx.db.add_triage_note(
                    call_id=cid,
                    caller=caller,
                    dialed_number=dialed,
                    audio_path=wav_path,
                    **{k: v for k, v in result.items() if k != "matched_keywords"},
                )
                ctx.emit("triage", {"id": note.get("id")})
                self._send_json({"triage_note": note, "triage": result}, 201)
                return

            try:
                body = self._read_json()
            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON body"}, 400)
                return

            if path == "/api/triage/ingest":
                caller = str(body.get("caller", "9841000100")).strip() or "Unknown"
                dialed = str(body.get("dialed_number", "100")).strip() or "100"
                cid = str(body.get("call_id", f"triage-{uuid.uuid4().hex[:10]}"))
                audio_path = str(body.get("audio_path", "")).strip()
                text = str(body.get("text", "")).strip()
                nepali_text = str(body.get("nepali_text", "")).strip()
                lang = str(body.get("language", "ne")).strip() or "ne"
                result = transcribe_and_triage(
                    audio_path=audio_path,
                    text_override=text,
                    nepali_override=nepali_text,
                    language=lang,
                )
                note = ctx.db.add_triage_note(
                    call_id=cid,
                    caller=caller,
                    dialed_number=dialed,
                    audio_path=audio_path,
                    **{k: v for k, v in result.items() if k != "matched_keywords"},
                )
                ctx.emit("triage", {"id": note.get("id")})
                self._send_json({"triage_note": note, "triage": result}, 201)
                return

            if path.startswith("/api/triage/") and path.endswith("/claim"):
                try:
                    note_id = int(path.split("/")[3])
                except ValueError:
                    self._send_json({"error": "Invalid triage note id"}, 400)
                    return
                ext = str(body.get("assigned_ext", "1001")).strip()
                updated = ctx.db.update_triage_status(note_id, "ASSIGNED", ext)
                if not updated:
                    self._send_json({"error": "Triage note not found"}, 404)
                    return
                ctx.emit("triage", {"id": note_id})
                self._send_json({"triage_note": updated})
                return

            if path.startswith("/api/triage/") and path.endswith("/resolve"):
                try:
                    note_id = int(path.split("/")[3])
                except ValueError:
                    self._send_json({"error": "Invalid triage note id"}, 400)
                    return
                updated = ctx.db.update_triage_status(note_id, "RESOLVED", "")
                if not updated:
                    self._send_json({"error": "Triage note not found"}, 404)
                    return
                ctx.emit("triage", {"id": note_id})
                self._send_json({"triage_note": updated})
                return

            if path == "/api/extensions":
                ext = str(body.get("ext", "")).strip()
                name = str(body.get("name", "")).strip()
                password = str(body.get("password", f"vani{ext}"))
                device_type = str(body.get("device_type", "IP Phone (SIP)"))
                if not ext or not name:
                    self._send_json({"error": "ext and name are required"}, 400)
                    return
                try:
                    created = ctx.db.add_extension(ext, name, password, device_type)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 409)
                    return
                sync = ctx.sync_asterisk()
                ctx.emit("config", {"ext": ext})
                self._send_json({"extension": created, "asterisk": sync}, 201)
                return

            if path.startswith("/api/extensions/") and path.endswith("/status"):
                ext = path.split("/")[3]
                status = str(body.get("status", "")).upper()
                try:
                    ok = ctx.db.set_extension_status(ext, status)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                if not ok:
                    self._send_json({"error": "Extension not found"}, 404)
                    return
                ctx.emit("config", {"ext": ext})
                self._send_json({"ext": ext, "status": status})
                return

            if path.startswith("/api/extensions/") and path.endswith("/answer"):
                ext = path.split("/")[3]
                res = ctx.router.answer_ringing_extension(ext)
                ctx.emit("call", {"ext": ext})
                self._send_json(res)
                return

            if path.startswith("/api/extensions/") and path.endswith("/hangup"):
                ext = path.split("/")[3]
                res = ctx.router.hangup_extension(ext)
                self._send_json(res)
                return

            if path == "/api/hunt-groups":
                number = str(body.get("number", "")).strip()
                name = str(body.get("name", "")).strip()
                ring_timeout = int(body.get("ring_timeout", 12))
                members = body.get("members")
                if not number or not name:
                    self._send_json({"error": "number and name are required"}, 400)
                    return
                try:
                    grp = ctx.db.create_hunt_group(number, name, ring_timeout, members)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 409)
                    return
                sync = ctx.sync_asterisk()
                self._send_json({"hunt_group": grp, "asterisk": sync}, 201)
                return

            if path == "/api/trunks":
                name = str(body.get("name", "")).strip()
                host = str(body.get("host", "")).strip()
                port = int(body.get("port", 5060))
                username = str(body.get("username", "")).strip()
                password = str(body.get("password", ""))
                match_ip = str(body.get("match_ip", "")).strip()
                outbound_proxy = str(body.get("outbound_proxy", "")).strip()
                if not name or not host:
                    self._send_json({"error": "name and host are required"}, 400)
                    return
                try:
                    trunk = ctx.db.add_trunk(
                        name, host, port, username, password,
                        match_ip=match_ip, outbound_proxy=outbound_proxy,
                    )
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 409)
                    return
                sync = ctx.sync_asterisk()
                ctx.emit("config", {"trunk": trunk.get("id")})
                self._send_json({"trunk": trunk, "asterisk": sync}, 201)
                return

            if path == "/api/simulate/call":
                caller = str(body.get("caller", "9841000100")).strip() or "Anonymous"
                dialed = str(body.get("dialed_number", "100")).strip() or "100"
                auto_answer = bool(body.get("auto_answer", True))
                res = ctx.router.route_incoming_call(
                    caller=caller, dialed_number=dialed, auto_answer=auto_answer
                )
                self._send_json(res)
                return

            if path == "/api/settings/ai-triage":
                enabled = bool(body.get("enabled", True))
                ctx.db.set_ai_triage_enabled(enabled)
                sync = ctx.sync_asterisk()
                self._send_json({"ai_triage_enabled": enabled, "asterisk": sync})
                return

            if path == "/api/calls/record":
                ctx.db.record_completed_call(
                    call_id=str(body.get("call_id", f"ast-{uuid.uuid4().hex[:8]}")),
                    caller=str(body.get("caller", "Unknown")),
                    dialed_number=str(body.get("dialed_number", "100")),
                    answered_by=str(body.get("answered_by", "")),
                    status=str(body.get("status", "COMPLETED")),
                    duration_sec=int(body.get("duration_sec", 0) or 0),
                )
                self._send_json({"ok": True}, 201)
                return

            if path == "/api/forward-presets":
                label = str(body.get("label", "")).strip()
                target_number = str(body.get("target_number", "")).strip()
                short_code = str(body.get("short_code", "")).strip()
                if not label or not target_number:
                    self._send_json({"error": "label and target_number are required"}, 400)
                    return
                try:
                    preset = ctx.db.add_forward_preset(label, target_number, short_code=short_code)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 409)
                    return
                sync = ctx.sync_asterisk()
                ctx.emit("config", {"preset": preset.get("id")})
                if actor and actor.get("id"):
                    ctx.auth.audit(actor, "preset.add", str(preset.get("target_number", "")), preset.get("label", ""), ip=self._client_ip())
                self._send_json({"preset": preset, "asterisk": sync}, 201)
                return

            if path == "/api/calls/transfer":
                target = str(body.get("target", "")).strip()
                ext = str(body.get("ext", "")).strip()
                if not target:
                    self._send_json({"error": "target number is required"}, 400)
                    return
                redirected = False
                msg = "No active Asterisk channel found"
                if shutil.which("asterisk") and ctx.monitor:
                    channels = ctx.monitor.get_active_channels()
                    # Find peer channel bridged with this extension, or fallback to first non-ext channel
                    cand = next(
                        (
                            c["channel"]
                            for c in channels
                            if ext and not c["channel"].startswith(f"PJSIP/{ext}-")
                        ),
                        None,
                    )
                    if cand:
                        res = subprocess.run(
                            ["asterisk", "-rx", f"channel redirect {cand} from-internal {target} 1"],
                            capture_output=True,
                            text=True,
                            timeout=3,
                            check=False,
                        )
                        redirected = res.returncode == 0
                        msg = res.stdout.strip() or f"Redirected {cand} -> {target}"
                self._send_json({"redirected": redirected, "target": target, "message": msg})
                return

            if path == "/api/calls/conference":
                target = str(body.get("target", "")).strip()
                if not target:
                    self._send_json({"error": "target number is required"}, 400)
                    return
                room = f"8{random.randint(10000, 99999)}"
                merged = 0
                if shutil.which("asterisk") and ctx.monitor:
                    channels = ctx.monitor.get_active_channels()
                    for ch in channels[:2]:
                        res = subprocess.run(
                            ["asterisk", "-rx", f"channel redirect {ch['channel']} vani-conf {room} 1"],
                            capture_output=True,
                            text=True,
                            timeout=3,
                            check=False,
                        )
                        if res.returncode == 0:
                            merged += 1
                    subprocess.run(
                        [
                            "asterisk",
                            "-rx",
                            f"channel originate Local/{target}@from-internal extension {room}@vani-conf",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=3,
                        check=False,
                    )
                self._send_json({"room": room, "target": target, "merged_channels": merged})
                return

            if path == "/api/calls/spy":
                sup = str(body.get("supervisor_ext", "1004")).strip() or "1004"
                target = str(body.get("target_ext", "")).strip()
                mode = str(body.get("mode", "listen")).strip().lower()
                if not target:
                    self._send_json({"error": "target_ext is required"}, 400)
                    return
                prefix = {"listen": "*81", "whisper": "*82", "barge": "*83"}.get(mode, "*81")
                feature_code = f"{prefix}{target}"
                started = False
                if shutil.which("asterisk"):
                    res = subprocess.run(
                        [
                            "asterisk",
                            "-rx",
                            f"channel originate Local/{sup}@from-internal extension {feature_code}@from-internal",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=3,
                        check=False,
                    )
                    started = res.returncode == 0
                self._send_json(
                    {
                        "started": started,
                        "supervisor_ext": sup,
                        "target_ext": target,
                        "mode": mode,
                        "feature_code": feature_code,
                    }
                )
                return

            if path == "/api/recordings/organize":
                rec_dir = os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings")
                res = organize_recordings_dir(rec_dir)
                self._send_json(res)
                return

            if path == "/api/recordings/transcribe":
                rec_dir = os.path.abspath(os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings"))
                rel = str(body.get("path") or "").strip()
                target = os.path.normpath(os.path.join(rec_dir, rel.lstrip("/\\")))
                if not rel or not target.startswith(rec_dir + os.sep) or not os.path.isfile(target):
                    self._send_json({"error": "Recording not found"}, 404)
                    return
                res = transcribe_and_triage(audio_path=target)
                self._send_json(res)
                return

            if path == "/api/asterisk/reload":
                sync = ctx.sync_asterisk()
                ctx.emit("status")
                self._send_json(sync)
                return

            if path.startswith("/api/triage/") and path.endswith("/reopen"):
                try:
                    note_id = int(path.split("/")[3])
                except ValueError:
                    self._send_json({"error": "Invalid triage note id"}, 400)
                    return
                updated = ctx.db.reopen_triage_note(note_id, actor=actor_name)
                if not updated:
                    self._send_json({"error": "Triage note not found"}, 404)
                    return
                ctx.emit("triage", {"id": note_id})
                self._send_json({"triage_note": updated})
                return

            if path == "/api/incidents":
                try:
                    inc = ctx.incidents.create(body, user=actor_name, allow_duplicate=bool(body.get("allow_duplicate")))
                    ctx.emit("incident", {"id": inc.get("id")})
                    self._send_json({"incident": inc}, 201)
                except IncidentError as e:
                    payload: dict[str, Any] = {"error": str(e), "code": e.code}
                    if getattr(e, "current", None) is not None:
                        payload["current"] = e.current
                    self._send_json(payload, e.status)
                return

            if path.startswith("/api/incidents/") and path.endswith("/notes"):
                inc_id = unquote(path.split("/")[3])
                try:
                    inc = ctx.incidents.add_note(inc_id, body.get("text", ""), user=actor_name)
                    ctx.emit("incident", {"id": inc.get("id")})
                    self._send_json({"incident": inc})
                except IncidentError as e:
                    self._send_json({"error": str(e), "code": e.code}, e.status)
                return

            if path.startswith("/api/callbacks/") and path.split("/")[4:] in (["claim"], ["release"], ["attempt"], ["done"]):
                parts = path.split("/")
                cb_id = unquote(parts[3])
                verb = parts[4]
                force = bool(body.get("force"))
                try:
                    if verb == "claim":
                        cb = ctx.incidents.claim(cb_id, actor_name, force=force)
                    elif verb == "release":
                        cb = ctx.incidents.release(cb_id, actor_name, force=force)
                    elif verb == "attempt":
                        cb = ctx.incidents.record_attempt(cb_id, actor_name, body.get("note", ""), release=bool(body.get("release")))
                    else:
                        cb = ctx.incidents.done(cb_id, actor_name, body.get("outcome", ""), missed_count=body.get("missed_count"), force=force)
                    ctx.emit("callback", {"id": cb.get("id")})
                    self._send_json({"callback": cb})
                except IncidentError as e:
                    payload = {"error": str(e), "code": e.code}
                    if getattr(e, "current", None) is not None:
                        payload["current"] = e.current
                    self._send_json(payload, e.status)
                return

            if path == "/api/users":
                if not self._require_auth("admin"):
                    return
                try:
                    u = ctx.auth.create_user(
                        body.get("username", ""),
                        body.get("password", ""),
                        role=body.get("role", "operator"),
                        display_name=body.get("display_name", ""),
                        ext=body.get("ext", ""),
                        actor=actor,
                        ip=self._client_ip(),
                    )
                    self._send_json({"user": u}, 201)
                except AuthError as e:
                    self._send_auth_error(e)
                return

            if path == "/api/me/password":
                try:
                    ctx.auth.change_password(actor, body.get("old_password", ""), body.get("new_password", ""), ip=self._client_ip(), token=self._session_token() or None)
                    self._send_json({"ok": True})
                except AuthError as e:
                    self._send_auth_error(e)
                return

            if path == "/api/caller-flags":
                try:
                    flag = ctx.db.set_caller_flag(
                        body.get("number", ""),
                        body.get("tag", "KNOWN"),
                        body.get("note", ""),
                        updated_by=actor_name,
                    )
                    ctx.emit("status")
                    self._send_json({"caller_flag": flag}, 201)
                except ValueError as e:
                    self._send_json({"error": str(e)}, 400)
                return

            if path.startswith("/api/extensions/") and path.endswith("/password"):
                if not self._require_auth("admin"):
                    return
                ext = unquote(path.split("/")[3])
                if not ctx.db.get_extension(ext):
                    self._send_json({"error": "Extension not found"}, 404)
                    return
                new_pwd = ctx.db.set_extension_password(ext, body.get("password") or None)
                sync = ctx.sync_asterisk()
                ctx.emit("config", {"ext": ext})
                if actor and actor.get("id"):
                    ctx.auth.audit(actor, "extension.password", ext, ip=self._client_ip())
                self._send_json({"ext": ext, "sip_password": new_pwd, "asterisk": sync})
                return

            if path == "/api/shift-notes":
                try:
                    note = ctx.incidents.add_shift_note(body.get("message", ""), actor_name, level=body.get("level", "INFO"))
                    ctx.emit("status")
                    self._send_json({"shift_note": note}, 201)
                except IncidentError as e:
                    self._send_json({"error": str(e), "code": e.code}, e.status)
                return

            if path == "/api/backup":
                if not self._require_auth("admin"):
                    return
                rec_dir = os.path.abspath(os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings"))
                bdir = default_backup_dir(ctx.db.db_path)
                try:
                    res = maint_backup(ctx.db.db_path, recordings=rec_dir if os.path.isdir(rec_dir) else None, dest_dir=bdir)
                    fn = os.path.basename(res.get("path", ""))
                    res["filename"] = fn
                    res["url"] = f"/api/backup/download?file={quote(fn)}" if fn else ""
                    self._send_json(res)
                except Exception as e:
                    self._send_json({"error": str(e)}, 500)
                return

            self._send_json({"error": "Unknown API endpoint"}, 404)

        def do_PATCH(self) -> None:  # noqa: N802
            actor = self._require_auth()
            if not actor:
                return
            path = urlparse(self.path).path
            try:
                body = self._read_json()
            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON body"}, 400)
                return

            if path.startswith("/api/incidents/"):
                inc_id = unquote(path.split("/")[3])
                version = body.pop("version", None)
                try:
                    inc = ctx.incidents.update(inc_id, body, version, user=actor.get("username", ""))
                    ctx.emit("incident", {"id": inc.get("id")})
                    self._send_json({"incident": inc})
                except IncidentError as e:
                    payload: dict[str, Any] = {"error": str(e), "code": e.code}
                    if getattr(e, "current", None) is not None:
                        payload["current"] = e.current
                    self._send_json(payload, e.status)
                return

            if path.startswith("/api/caller-flags/"):
                num = unquote(path.split("/")[3])
                if not ctx.db.clear_caller_flag(num):
                    self._send_json({"error": "Caller flag not found"}, 404)
                    return
                ctx.emit("status")
                self._send_json({"deleted": num})
                return

            if path.startswith("/api/shift-notes/"):
                nid = unquote(path.split("/")[3])
                try:
                    note = ctx.incidents.clear_shift_note(nid, actor.get("username", "") if (actor := self._require_auth()) else "")
                    ctx.emit("status")
                    self._send_json({"shift_note": note})
                except IncidentError as e:
                    self._send_json({"error": str(e), "code": e.code}, e.status)
                return

            if path.startswith("/api/users/"):
                if not self._require_auth("admin"):
                    return
                uid = unquote(path.split("/")[3])
                try:
                    u = ctx.auth.update_user(uid, body, actor=actor, ip=self._client_ip(), keep_token=self._session_token() or None)
                    self._send_json({"user": u})
                except AuthError as e:
                    self._send_auth_error(e)
                return

            self._send_json({"error": "Unknown API endpoint"}, 404)

        def do_PUT(self) -> None:  # noqa: N802
            if not self._require_auth():
                return
            path = urlparse(self.path).path
            try:
                body = self._read_json()
            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON body"}, 400)
                return

            if path.startswith("/api/hunt-groups/"):
                number = path.split("/")[3]
                members = body.get("members") if body.get("members") is not None else body.get("ring_order")
                grp = ctx.db.update_hunt_group(
                    number,
                    name=body.get("name"),
                    ring_timeout=body.get("ring_timeout"),
                    member_exts=members,
                )
                if not grp:
                    self._send_json({"error": "Hunt group not found"}, 404)
                    return
                sync = ctx.sync_asterisk()
                ctx.emit("config", {"number": number})
                self._send_json({"hunt_group": grp, "asterisk": sync})
                return

            self._send_json({"error": "Unknown API endpoint"}, 404)

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._require_auth():
                return
            path = urlparse(self.path).path
            if path == "/api/recordings/file":
                rec_dir = os.path.abspath(os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings"))
                qs = parse_qs(urlparse(self.path).query)
                rel = (qs.get("path", [""])[0] or "").strip()
                target = os.path.normpath(os.path.join(rec_dir, rel))
                if not rel or not target.startswith(rec_dir + os.sep) or not os.path.isfile(target):
                    self._send_json({"error": "Recording not found"}, 404)
                    return
                os.remove(target)
                self._send_json({"deleted": rel})
                return

            if path.startswith("/api/extensions/"):
                ext = path.split("/")[3]
                if not ctx.db.delete_extension(ext):
                    self._send_json({"error": "Extension not found"}, 404)
                    return
                sync = ctx.sync_asterisk()
                self._send_json({"deleted": ext, "asterisk": sync})
                return

            if path.startswith("/api/forward-presets/"):
                try:
                    pid = int(path.split("/")[3])
                except ValueError:
                    self._send_json({"error": "Invalid preset id"}, 400)
                    return
                if not ctx.db.delete_forward_preset(pid):
                    self._send_json({"error": "Preset not found"}, 404)
                    return
                ctx.emit("config", {"preset": pid})
                u = self._current_user()
                if u and u.get("id"):
                    ctx.auth.audit(u, "preset.delete", str(pid), ip=self._client_ip())
                self._send_json({"deleted": pid})
                return

            if path.startswith("/api/caller-flags/"):
                num = unquote(path.split("/")[3])
                if not ctx.db.clear_caller_flag(num):
                    self._send_json({"error": "Caller flag not found"}, 404)
                    return
                ctx.emit("status")
                self._send_json({"deleted": num})
                return

            if path.startswith("/api/shift-notes/"):
                nid = unquote(path.split("/")[3])
                try:
                    note = ctx.incidents.clear_shift_note(nid, actor.get("username", "") if (actor := self._require_auth()) else "")
                    ctx.emit("status")
                    self._send_json({"shift_note": note})
                except IncidentError as e:
                    self._send_json({"error": str(e), "code": e.code}, e.status)
                return

            if path.startswith("/api/users/"):
                if not self._require_auth("admin"):
                    return
                uid = unquote(path.split("/")[3])
                try:
                    ctx.auth.delete_user(uid, actor=actor if False else self._current_user(), ip=self._client_ip())
                    self._send_json({"deleted": uid})
                except AuthError as e:
                    self._send_auth_error(e)
                return

            if path.startswith("/api/trunks/"):
                try:
                    tid = int(path.split("/")[3])
                except ValueError:
                    self._send_json({"error": "Invalid trunk id"}, 400)
                    return
                if not ctx.db.delete_trunk(tid):
                    self._send_json({"error": "Trunk not found"}, 404)
                    return
                sync = ctx.sync_asterisk()
                self._send_json({"deleted": tid, "asterisk": sync})
                return

            self._send_json({"error": "Unknown API endpoint"}, 404)

    return VaniHandler


def create_server(
    host: str = "0.0.0.0",
    http_port: int = 8080,
    sip_port: int = 5062,
    db_path: str | None = None,
    asterisk_dir: str | None = None,
    enable_sip_listener: bool = True,
    admin_user: str | None = None,
    admin_pass: str | None = None,
) -> tuple[ThreadingHTTPServer, VaniContext]:
    """Create and configure the Vani HTTP + SIP server."""
    db = Database(db_path or os.environ.get("VANI_DB_PATH", "/tmp/vani_data/vani.db"))
    ast_dir = asterisk_dir or os.environ.get("VANI_ASTERISK_DIR", "/tmp/vani_data/asterisk")
    router = HuntGroupRouter(db)
    if enable_sip_listener:
        router.start_sip_listener(host="0.0.0.0", port=sip_port)
    monitor = AsteriskMonitor(db)
    monitor.start()
    user = admin_user if admin_user is not None else os.environ.get("VANI_ADMIN_USER", "admin")
    pwd = admin_pass if admin_pass is not None else os.environ.get("VANI_ADMIN_PASS", "")
    ctx = VaniContext(db, router, ast_dir, monitor=monitor, admin_user=user, admin_pass=pwd)
    ctx.sync_asterisk()
    httpd = ThreadingHTTPServer((host, http_port), make_handler(ctx))
    return httpd, ctx


def main() -> None:
    http_port = int(os.environ.get("VANI_HTTP_PORT", "8080"))
    sip_port = int(os.environ.get("VANI_SIP_PORT", "5062"))
    host = os.environ.get("VANI_HOST", "0.0.0.0")
    enable_sip = os.environ.get("VANI_ENABLE_SIP", "1") == "1"

    httpd, ctx = create_server(
        host=host,
        http_port=http_port,
        sip_port=sip_port,
        enable_sip_listener=enable_sip,
    )
    print(f"Vani Emergency SIP PBX UI running on http://localhost:{httpd.server_address[1]}")
    if ctx.admin_pass:
        print(f"Authentication ENABLED (user: {ctx.admin_user})")
    if enable_sip:
        print(f"Vani Local SIP UDP listener active on udp://0.0.0.0:{ctx.router.sip_port}")

    httpsd = None
    tls_cert = os.environ.get("VANI_TLS_CERT", "/etc/asterisk/keys/vani.crt")
    tls_key = os.environ.get("VANI_TLS_KEY", "/etc/asterisk/keys/vani.key")
    https_port = int(os.environ.get("VANI_HTTPS_PORT", "8443"))
    if os.path.isfile(tls_cert) and os.path.isfile(tls_key):
        try:
            httpsd = ThreadingHTTPServer((host, https_port), make_handler(ctx))
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_ctx.load_cert_chain(certfile=tls_cert, keyfile=tls_key)
            httpsd.socket = ssl_ctx.wrap_socket(httpsd.socket, server_side=True)
            threading.Thread(target=httpsd.serve_forever, daemon=True, name="vani-https").start()
            print(f"Vani HTTPS UI & Clean Phone running on https://localhost:{https_port}/phone")
        except Exception as exc:
            print(f"HTTPS listener skipped: {exc}")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Vani...")
    finally:
        if httpsd:
            httpsd.shutdown()
            httpsd.server_close()
        if ctx.monitor:
            ctx.monitor.stop()
        ctx.router.stop_sip_listener()
        httpd.server_close()
        ctx.db.close()


if __name__ == "__main__":
    main()
