"""Vani HTTP API & Web Dashboard Server (Pure Python stdlib)."""

from __future__ import annotations

import base64
import datetime
import hmac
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
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from vani.ami_client import AsteriskMonitor
from vani.asterisk_gen import (
    render_extensions_conf,
    render_pjsip_conf,
    write_and_reload_asterisk,
)
from vani.db import Database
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


def browse_recordings_dir(
    rec_dir: str, rel_path: str = "", mode: str = "weekly", query: str = ""
) -> dict[str, Any]:
    """Browse recordings like a file manager (weekly->daily or daily folders)."""
    rec_abs = os.path.abspath(rec_dir)
    clean_rel = rel_path.strip("/\\")
    q = query.strip().lower()

    if not os.path.isdir(rec_abs):
        return {"path": "", "breadcrumbs": [], "folders": [], "files": []}

    # If search query is active, return matching files across all folders
    if q:
        matched: list[dict[str, Any]] = []
        for root_dir, _, filenames in os.walk(rec_abs):
            for fn in filenames:
                if not fn.lower().endswith(AUDIO_EXTS):
                    continue
                full = os.path.join(root_dir, fn)
                rel = os.path.relpath(full, rec_abs).replace(os.sep, "/")
                if q in rel.lower():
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
        return {"path": "", "breadcrumbs": [], "folders": [], "files": matched[:200]}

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

    def sync_asterisk(self) -> dict[str, Any]:
        return write_and_reload_asterisk(self.db, self.asterisk_dir)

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

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def _require_auth(self) -> bool:
            if ctx.check_auth(self.headers.get("Authorization")):
                return True
            body = json.dumps({"error": "Authentication required"}).encode("utf-8")
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("WWW-Authenticate", 'Basic realm="Vani Emergency PBX"')
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def _serve_static(self, rel_path: str) -> None:
            if rel_path in ("", "/"):
                rel_path = "index.html"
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

            if not self._require_auth():
                return

            if not path.startswith("/api/"):
                self._serve_static(path)
                return

            if path == "/api/status":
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
                        "asterisk_channels": ctx.monitor.get_active_channels() if ctx.monitor else [],
                        "auth_enabled": bool(ctx.admin_pass),
                        "sip_port": ctx.router.sip_port,
                        "extensions": ctx.db.list_extensions(),
                        "hunt_groups": ctx.db.list_hunt_groups(),
                        "trunks": ctx.db.list_trunks(),
                        "forward_presets": ctx.db.list_forward_presets(),
                        "active_calls": ctx.router.get_active_calls(),
                        "call_logs": ctx.db.list_call_logs(limit=30),
                        "triage_notes": ctx.db.list_triage_notes(limit=50),
                    }
                )
                return

            if path == "/api/triage":
                self._send_json({"triage_notes": ctx.db.list_triage_notes(limit=100)})
                return

            if path == "/api/reports":
                self._send_json(ctx.db.get_reports())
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
                self._send_json(browse_recordings_dir(rec_dir, rel_path, mode, query))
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
                self._send_json({"call_logs": ctx.db.list_call_logs(limit=50)})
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
            is_local_asterisk = self.client_address[0] in ("127.0.0.1", "::1")
            if not (path in ("/api/triage/ingest", "/api/calls/record") and is_local_asterisk):
                if not self._require_auth():
                    return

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
                self._send_json({"ext": ext, "status": status})
                return

            if path.startswith("/api/extensions/") and path.endswith("/answer"):
                ext = path.split("/")[3]
                res = ctx.router.answer_ringing_extension(ext)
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
                if not name or not host:
                    self._send_json({"error": "name and host are required"}, 400)
                    return
                try:
                    trunk = ctx.db.add_trunk(name, host, port, username, password)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 409)
                    return
                sync = ctx.sync_asterisk()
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
                if not label or not target_number:
                    self._send_json({"error": "label and target_number are required"}, 400)
                    return
                try:
                    preset = ctx.db.add_forward_preset(label, target_number)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 409)
                    return
                self._send_json({"preset": preset}, 201)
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

            if path == "/api/asterisk/reload":
                sync = ctx.sync_asterisk()
                self._send_json(sync)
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
                grp = ctx.db.update_hunt_group(
                    number,
                    name=body.get("name"),
                    ring_timeout=body.get("ring_timeout"),
                    member_exts=body.get("members"),
                )
                if not grp:
                    self._send_json({"error": "Hunt group not found"}, 404)
                    return
                sync = ctx.sync_asterisk()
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
                self._send_json({"deleted": pid})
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
