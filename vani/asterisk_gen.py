"""Asterisk 20 PJSIP and dialplan generator for Vani.

Rules this file keeps:
* An emergency caller is never sent Busy or hung up on. The hunt loops until
  somebody answers or the caller hangs up.
* The call path never waits for the web app. Logging and triage upload run from
  a detached script (vani-post.sh) that keeps undelivered items on disk.
* A bad database row is skipped or cleaned and reported as a warning. It never
  stops 100 to 103 from being generated.
* Caller-controlled text is filtered to a whitelist before it reaches a shell,
  a file name or JSON.
* Files are replaced atomically, and success is reported only after the running
  Asterisk shows that it has loaded the new dialplan.
* A waiting caller stays in the context hunt-<number>: ami_client.py reads the
  service number from it, and callcontrol.py dials Local/s@hunt-<number>.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from vani import validation
from vani.db import Database

DEFAULT_ASTERISK_DIR = os.environ.get("VANI_ASTERISK_DIR", "/etc/asterisk")
SOUNDS_DIR = "/var/lib/asterisk/sounds/custom"

EMERGENCY_NUMBERS = {
    "100": "Police",
    "101": "Fire Brigade",
    "102": "Ambulance",
    "103": "Traffic Police",
}

DEFAULT_SPY_EXTENSIONS = "1004"  # the seeded supervisor desk
DEFAULT_RING_TIMEOUT = 12
SEQUENTIAL_MAX_SEC = 60  # one-by-one ringing per round, then ring all free desks
ANSWER_AFTER_SEC = 45  # many telcos drop a call that stays unanswered longer
RING_ALL_BATCH = 20  # desks rung at once
RING_ALL_SEC = 20
OVERFLOW_AFTER_SEC = 60
OVERFLOW_REPEAT_SEC = 60
OVERFLOW_RING_SEC = 30
OUTBOUND_RING_SEC = 45
CAUSE_MEDIA_LOST = "44"  # set by res_pjsip when rtp_timeout expires

PJSIP_MODULES = (
    "res_pjsip.so",
    "res_pjsip_authenticator_digest.so",
    "res_pjsip_endpoint_identifier_ip.so",
    "res_pjsip_outbound_registration.so",
)

_PATH_RE = re.compile(r"/[A-Za-z0-9._/-]+")
_VERSION_RE = re.compile(r"vani-config ([0-9a-f]{16})")
_SYNC_LOCK = threading.Lock()


# ── Cleaning database rows ──────────────────────────────────────────────────


@dataclass
class _Plan:
    """Validated view of the database, shared by both config files."""

    extensions: list[dict[str, Any]] = field(default_factory=list)
    groups: list[dict[str, Any]] = field(default_factory=list)
    trunks: list[dict[str, Any]] = field(default_factory=list)
    dids: dict[str, str] = field(default_factory=dict)
    short_codes: list[str] = field(default_factory=list)
    code_aliases: list[tuple[str, str]] = field(default_factory=list)
    spies: list[str] = field(default_factory=list)
    overflow: str = ""
    overflow_after: int = OVERFLOW_AFTER_SEC
    ai_triage: bool = False
    warnings: list[str] = field(default_factory=list)


def _clean_name(value: Any, fallback: str) -> str:
    """A name that is safe inside a config line, for rows saved before validation."""
    try:
        return validation.extension_name(value)
    except ValueError:
        pass
    text = unicodedata.normalize("NFC", str(value or ""))
    text = "".join(" " if unicodedata.category(ch)[0] in "CZ" else ch for ch in text)
    text = " ".join(re.sub(r'[;\\"`<>${}\[\]()|&,]', " ", text).split())
    text = text.encode("utf-8")[: validation.EXT_NAME_MAX_BYTES].decode("utf-8", "ignore").strip()
    return text or fallback


def _conf_password(value: Any) -> str:
    """Password as written in pjsip.conf. ValueError if it cannot be represented."""
    text = value if isinstance(value, str) else ""
    if (
        not re.fullmatch(r"[ -~]{1,128}", text)
        or text != text.strip()
        or text.startswith(">")
        or "\\;" in text
    ):
        raise ValueError("its password is empty or has characters that Asterisk cannot read")
    return text.replace(";", "\\;")


def _shown(value: Any) -> str:
    """Short printable form of a bad value for a warning."""
    return ascii(str(value))[:60]


def _setting(db: Database, key: str, env: str) -> str:
    return (db.get_setting(key, "") or os.environ.get(env, "")).strip()


def _did_variants(did: str) -> list[str]:
    """Ways a telco may write the same Nepali number (+977..., 00977..., 0...)."""
    digits = did.lstrip("+")
    out = [did, digits, "+" + digits]
    national = ""
    for prefix in ("00977", "977"):
        if digits.startswith(prefix) and len(digits) - len(prefix) >= 7:
            national = digits[len(prefix):]
            break
    else:
        if not did.startswith("+") and len(digits) >= 8:
            national = digits.lstrip("0")
    if national:
        out += [national, "0" + national, "977" + national, "+977" + national, "00977" + national]
    return list(dict.fromkeys(out))


def _load_plan(db: Database) -> _Plan:
    plan = _Plan()
    warn = plan.warnings.append

    groups: dict[str, dict[str, Any]] = {}
    for row in db.list_hunt_groups():
        try:
            groups[validation.hunt_number(row["number"])] = row
        except ValueError as exc:
            warn(f"Service number {_shown(row['number'])} was skipped: {exc}")

    all_rows = db.list_extensions()
    for row in all_rows:
        if not row["enabled"]:
            continue
        try:
            ext = validation.ext_number(row["ext"])
            if ext in groups or ext in EMERGENCY_NUMBERS:
                raise ValueError("a service uses the same number")
            password = _conf_password(row["password"])
        except ValueError as exc:
            warn(f"Extension {_shown(row['ext'])} was skipped: {exc}")
            continue
        plan.extensions.append(
            {"ext": ext, "name": _clean_name(row["name"], ext), "password": password}
        )
    all_exts = [e["ext"] for e in plan.extensions]
    if not all_exts:
        warn("No usable extension exists, so nobody can answer emergency calls.")

    wanted = {n for n in groups if groups[n]["enabled"]} | set(EMERGENCY_NUMBERS)
    for number in sorted(wanted):
        row = groups.get(number)
        if row is None:
            warn(f"Service {number} is missing. Its calls ring every desk.")
            row = {"name": "", "members": [], "ring_timeout": DEFAULT_RING_TIMEOUT}
        else:
            if not row["enabled"]:
                warn(f"Service {number} is switched off, but its calls are still routed.")
        members = [m["ext"] for m in row["members"] if m["enabled"] and m["ext"] in all_exts]
        if not members:
            if number in groups:
                warn(f"Service {number} has no usable desk. Its calls ring every desk.")
            members = all_exts
        try:
            ring = validation.timeout(row["ring_timeout"])
        except ValueError:
            ring = DEFAULT_RING_TIMEOUT
            warn(f"Service {number} has an invalid ring time. {ring} seconds is used.")
        name = _clean_name(row["name"], EMERGENCY_NUMBERS.get(number, number))
        plan.groups.append(
            {"number": number, "name": name, "ring": ring, "members": list(dict.fromkeys(members))}
        )
    numbers = {g["number"] for g in plan.groups}

    hosts: set[str] = set()
    for row in db.list_trunks():
        if not row["enabled"]:
            continue
        label = f"Trunk {_clean_name(row['name'], str(row['id']))}"
        try:
            host = validation.host(row["host"])
            port = validation.port(row["port"])
            user, password = validation.trunk_credentials(row["username"], row["password"])
        except ValueError as exc:
            warn(f"{label} was skipped: {exc}")
            continue
        shared = host in hosts
        if shared:
            warn(f"{label} has the same host as another trunk. Incoming calls use the first one.")
        hosts.add(host)
        if not re.fullmatch(r"[0-9.]+", host):
            warn(f"{label} uses a host name. An IP address keeps working when DNS is down.")
        plan.trunks.append(
            {
                "id": f"trunk-{int(row['id'])}",
                "host": host,
                "port": port,
                "username": user,
                "password": password,
                "match_ip": str(row.get("match_ip") or "").strip(),
                "outbound_proxy": str(row.get("outbound_proxy") or "").strip(),
                "identify": not shared,
            }
        )

    try:
        did_map = json.loads(_setting(db, "did_map", "VANI_DID_MAP") or "{}")
        if not isinstance(did_map, dict):
            raise ValueError
    except ValueError:
        did_map = {}
        warn("The telephone number map (did_map) is not valid. All its calls go to 100.")
    for did, number in did_map.items():
        if not re.fullmatch(r"\+?[0-9]{3,15}", str(did)) or str(number) not in numbers:
            warn(f"Telephone number {_shown(did)} was skipped. Its calls go to 100.")
            continue
        for variant in _did_variants(str(did)):
            if variant not in numbers:
                plan.dids.setdefault(variant, str(number))

    # Short external numbers (hotlines such as 1149) have no pattern of their
    # own, because a mistyped extension must not reach the telephone network.
    taken = set(groups) | numbers | {str(r["ext"]) for r in all_rows}
    for row in db.list_forward_presets():
        target = str(row["target_number"])
        sc = str(row.get("short_code") or "").strip()
        if sc and re.fullmatch(r"[*#0-9]{2,16}", sc) and sc not in taken:
            try:
                num = validation.phone_number(target)
                plan.code_aliases.append((sc, num))
                if sc.endswith("#") and len(sc) > 2:
                    plan.code_aliases.append((sc[:-1], num))
            except ValueError as exc:
                warn(f"Short code {_shown(sc)} was skipped: {exc}")
        if len(target) <= 6 and target not in taken:
            try:
                plan.short_codes.append(validation.ext_number(target))
            except ValueError as exc:
                warn(f"Forward number {_shown(target)} was skipped: {exc}")

    for spy in re.split(r"[\s,]+", os.environ.get("VANI_SPY_EXTENSIONS", DEFAULT_SPY_EXTENSIONS)):
        if not spy:
            continue
        try:
            plan.spies.append(validation.ext_number(spy))
        except ValueError as exc:
            warn(f"VANI_SPY_EXTENSIONS entry {_shown(spy)} was skipped: {exc}")

    raw = _setting(db, "overflow_number", "VANI_OVERFLOW_NUMBER")
    if raw:
        try:
            overflow = validation.phone_number(raw)
            if overflow in numbers:
                raise ValueError("it is an emergency service number")
            if overflow not in all_exts and not plan.trunks:
                raise ValueError("no trunk is available to dial it")
            plan.overflow = overflow
        except ValueError as exc:
            warn(f"The overflow number is not used: {exc}")
    raw = _setting(db, "overflow_after_sec", "VANI_OVERFLOW_AFTER_SEC")
    if raw:
        try:
            plan.overflow_after = validation.timeout(raw, "Overflow delay", low=0, high=600)
        except ValueError as exc:
            warn(f"{exc} {plan.overflow_after} seconds is used.")

    plan.ai_triage = db.is_ai_triage_enabled()
    return plan


def config_warnings(db: Database) -> list[str]:
    """Problems in the stored settings that the generator had to work around."""
    return _load_plan(db).warnings


# ── pjsip.conf ──────────────────────────────────────────────────────────────


def render_pjsip_conf(db: Database) -> str:
    """Render pjsip.conf from extensions and SIP trunks. Contains passwords."""
    return _render_pjsip(_load_plan(db))


def _section(name: str, *options: str) -> list[str]:
    return [f"[{name}]", *options, ""]


def _render_pjsip(plan: _Plan) -> str:
    lines = [
        "; =============================================================================",
        "; Vani - Nepal Police & Emergency Services SIP PBX (Auto-generated pjsip.conf)",
        "; =============================================================================",
        "",
    ]
    for name, port in (("udp", 5060), ("tcp", 5060), ("ws", 8088), ("wss", 8089)):
        lines += _section(
            f"transport-{name}", "type=transport", f"protocol={name}", f"bind=0.0.0.0:{port}"
        )

    # Opus is left out: Asterisk cannot convert it without the separate
    # codec_opus module, and an answered call would then have no sound.
    codecs = ["disallow=all", "allow=g722", "allow=ulaw", "allow=alaw"]
    nat = ["direct_media=no", "rtp_symmetric=yes", "force_rport=yes"]
    # The RTP timeouts stop a dead phone from keeping its desk marked busy.
    desk = ["rewrite_contact=yes", "device_state_busy_at=1", "rtp_timeout=120", "rtp_timeout_hold=900"]

    lines += ["; --- Desk phones and Vani Clean Phone (WebRTC) ---", ""]
    for e in plan.extensions:
        ext = e["ext"]
        callerid = f'callerid="{e["name"]}" <{ext}>'
        lines += _section(
            ext, "type=endpoint", "context=from-internal", *codecs,
            f"auth={ext}", f"aors={ext}", callerid, *nat, *desk,
        )
        lines += _section(
            ext, "type=auth", "auth_type=userpass", f"password={e['password']}", f"username={ext}"
        )
        lines += _section(
            ext, "type=aor", "max_contacts=1", "remove_existing=yes",
            "qualify_frequency=30", "qualify_timeout=5",
        )
        lines += _section(
            f"{ext}-web", "type=endpoint", "context=from-internal", *codecs,
            "webrtc=yes", "dtls_auto_generate_cert=yes", "use_avpf=yes", "media_encryption=dtls",
            "ice_support=yes", "rtcp_mux=yes", "media_use_received_transport=yes",
            f"auth={ext}", f"aors={ext}-web", callerid, *nat, *desk,
        )
        # One contact: Dial() rings only one, so it must be the newest page.
        lines += _section(
            f"{ext}-web", "type=aor", "max_contacts=1", "remove_existing=yes",
            "qualify_frequency=30", "qualify_timeout=8",
        )

    if plan.trunks:
        lines += ["; --- External SIP Trunks (Telco / Gateway) ---", ""]
    trunk_codecs = ("disallow=all", "allow=ulaw", "allow=alaw")
    for t in plan.trunks:
        tid = t["id"]
        login: list[str] = []
        contact_user = "100"
        aor_contact = f"sip:{t['host']}:{t['port']}"
        if t["username"]:
            u_parts = t["username"].split("@", 1)
            login = [f"outbound_auth={tid}-auth", f"from_user={u_parts[0]}"]
            if len(u_parts) == 2 and u_parts[1]:
                login += [f"from_domain={u_parts[1]}", f"contact_user={u_parts[0]}", "send_pai=yes", "send_connected_line=no"]
                contact_user = u_parts[0]
                aor_contact = f"sip:{u_parts[0]}@{t['host']}:{t['port']}"
        proxy_lines: list[str] = []
        if t.get("outbound_proxy"):
            raw_p = t["outbound_proxy"]
            proxy_host = raw_p.removeprefix("sip:").split(";")[0]
            if ":" not in proxy_host:
                proxy_host = f"{proxy_host}:{t['port']}"
            proxy_lines = [f"outbound_proxy=sip:{proxy_host}\\;lr"]
        lines += _section(
            tid, "type=endpoint", "context=from-trunk", *trunk_codecs, "dtmf_mode=auto",
            "transport=transport-udp", f"aors={tid}", *nat,
            # Long, because gateways may send nothing while the caller is silent.
            "rtp_timeout=300", "rtp_timeout_hold=900",
            # The outside party may not redirect or subscribe to anything.
            "allow_transfer=no", "allow_subscribe=no", *login, *proxy_lines,
        )
        lines += _section(tid, "type=aor", f"contact={aor_contact}", "qualify_frequency=60", *proxy_lines)
        if t["identify"]:
            match_val = t.get("match_ip") or t["host"]
            lines += _section(f"{tid}-identify", "type=identify", f"endpoint={tid}", f"match={match_val}")
        if t["username"]:
            port_sfx = "" if int(t["port"]) == 5060 else f":{t['port']}"
            lines += _section(
                f"{tid}-auth", "type=auth", "auth_type=userpass",
                f"username={t['username']}", f"password={t['password']}",
            )
            lines += _section(
                f"{tid}-reg", "type=registration", "transport=transport-udp",
                f"outbound_auth={tid}-auth", f"server_uri=sip:{t['host']}{port_sfx}",
                f"client_uri=sip:{t['username'].split('@')[0]}@{t['host']}{port_sfx}",
                f"contact_user={contact_user}", f"endpoint={tid}", "line=yes", "expiration=900",
                "retry_interval=60", "forbidden_retry_interval=300", "fatal_retry_interval=300",
                "max_retries=1000000", "auth_rejection_permanent=no", *proxy_lines,
            )
    return "\n".join(lines)


# ── extensions.conf ─────────────────────────────────────────────────────────


def _safe_path(path: str, what: str) -> str:
    """Folders end up in shell commands and dialplan arguments."""
    text = os.path.abspath(path)
    if not _PATH_RE.fullmatch(text):
        raise ValueError(f"the {what} folder may only contain letters, digits and . _ - /")
    return text


def _recordings_dir() -> str:
    return _safe_path(os.environ.get("VANI_RECORDINGS_DIR") or "/data/recordings", "recordings")


def _exten(name: str, *steps: str) -> list[str]:
    """One extension. A step written as "label: App()" becomes a labelled priority."""
    out = []
    for i, step in enumerate(steps):
        m = re.match(r"([a-z][a-z0-9_]*): ", step)
        label, app = (f"({m.group(1)})", step[m.end():]) if m else ("", step)
        out.append(f"exten => {name},1{label},{app}" if i == 0 else f" same => n{label},{app}")
    return out + [""]


def _any_equal(var: str, *values: str) -> str:
    return "$[" + " | ".join(f'"{var}" = "{v}"' for v in values) + "]"


def _dial_opts(flags: str, outside: str = "") -> str:
    """Dial options. g: continue here afterwards. vani-answered notes who answered."""
    return f"{flags}gU(vani-answered^${{CHANNEL(name)}}{'^' + outside if outside else ''})"


# t: only the desk may transfer. i: ignore call forwarding set on a phone.
# r: the caller always hears ringing.
_HUNT_OPTS = _dial_opts("tir")
_UID = "${FILTER(0-9A-Za-z.,${UNIQUEID})}"
_EMERGENCY = '"${VANI_TYPE}" = "emergency"'


def render_extensions_conf(db: Database, asterisk_dir: str = DEFAULT_ASTERISK_DIR) -> str:
    """Render extensions.conf."""
    return _render_extensions(_load_plan(db), asterisk_dir)


def _render_extensions(plan: _Plan, asterisk_dir: str) -> str:
    rec_dir = _recordings_dir()
    post = f"/bin/sh {_safe_path(asterisk_dir, 'Asterisk')}/vani-post.sh"
    lines = [
        "; =============================================================================",
        "; Vani - Nepal Police & Emergency Services Dialplan (Auto-generated)",
        "; =============================================================================",
        "",
        "[general]",
        "static=yes",
        "writeprotect=yes",
        "clearglobalvars=no",
        "",
        *_entry_contexts(plan, rec_dir),
    ]
    for grp in plan.groups:
        lines += _hunt_context(plan, grp, rec_dir)
    lines += _shared_contexts(plan, rec_dir, post)
    version = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:16]
    lines += ["[vani-version]", *_exten("s", f"NoOp(vani-config {version})", "Hangup()")]
    return "\n".join(lines)


def _number_routes(plan: _Plan) -> list[str]:
    """Desks and outgoing numbers, for both from-internal and vani-transfer."""
    lines = []
    for e in plan.extensions:
        lines += _exten(e["ext"], f"Set(VANI_EXT={e['ext']})", "Goto(vani-direct,s,1)")
    lines += ["; Outgoing: 7 digits or more, with or without +, and saved short numbers"]
    patterns = ("_XXXXXXX", "_XXXXXXX.", "_+XXXXXXX", "_+XXXXXXX.", *sorted(set(plan.short_codes)))
    for pattern in patterns:
        lines += _exten(pattern, "Set(VANI_NUM=${FILTER(0-9+,${EXTEN})})", "Goto(vani-out,s,1)")
    seen_codes: set[str] = set()
    for code, target in plan.code_aliases:
        if code in seen_codes:
            continue
        seen_codes.add(code)
        lines += _exten(code, f"Set(VANI_NUM={target})", "Goto(vani-out,s,1)")
    return lines


def _entry_contexts(plan: _Plan, rec_dir: str) -> list[str]:
    numbers = [g["number"] for g in plan.groups]
    lines = [
        "[from-trunk]",
        "; Outside callers reach emergency services only. The dialled number is never",
        "; passed on, so they cannot reach desks, feature codes or outgoing lines.",
    ]
    lines += [f"exten => {num},1,Goto(hunt-{num},s,1)" for num in numbers]
    lines += [f"exten => {did},1,Goto(hunt-{num},s,1)" for did, num in sorted(plan.dids.items())]
    # Everything else goes to 100. Asterisk runs "h" itself at hangup, so a
    # single "h" must stay unmatched.
    for pattern in ("s", "_[+*0-9A-Za-gi-z]!", "_h[0-9A-Za-z]!"):
        lines.append(f"exten => {pattern},1,Goto(hunt-100,s,1)")

    lines += ["", "[vani-emergency]"]
    lines += [f"exten => {num},1,Goto(hunt-{num},s,1)" for num in numbers]

    lines += ["", "[from-internal]", "include => vani-emergency", "", *_number_routes(plan)]
    lines += ["; Supervisor listen, whisper and barge. The phone's own login decides who may."]
    allowed = [name for s in plan.spies for name in (s, f"{s}-web")] or ["nobody"]
    gate = _any_equal("${CHANNEL(endpoint)}", *allowed)
    for e in plan.extensions:
        for code, opts in (("81", "qES"), ("82", "qwES"), ("83", "qBES")):
            lines += _exten(
                f"*{code}{e['ext']}",
                f"GotoIf({gate}?allowed)",
                "Hangup(21)",
                "allowed: Answer()",
                # The dash keeps 101 from matching 1012. It matches 101 and 101-web.
                f"ChanSpy(PJSIP/{e['ext']}-,{opts})",
                "Hangup()",
            )
    lines += ["; AI triage test line. An emergency caller sent here goes back to the desks."]
    lines += _exten(
        "700",
        "Gosub(vani-begin,s,1(internal,700))",
        *_triage_steps("100", rec_dir),
        f"no_triage: GotoIf($[{_EMERGENCY}]?vani-return,s,1)",
        "Playback(vm-goodbye)",
        "Hangup()",
    )

    lines += [
        "[vani-transfer]",
        "; Transferred callers. If the target does not answer they go back to the desks.",
        "include => vani-emergency",
        "",
        *_number_routes(plan),
        "[vani-conf]",
        "; Conference rooms. Reached only when the web app moves a call here.",
        *_exten("_8XXXXX", "Answer()", "ConfBridge(${EXTEN},vani_bridge,vani_user)", "Hangup()"),
    ]
    return lines


def _triage_steps(num: str, rec_dir: str) -> list[str]:
    """Greeting and voice message. The caller must define the label no_triage."""
    greeting = f"{SOUNDS_DIR}/vani-greeting"
    return [
        # Without the greeting the caller would hear only a beep: skip it all.
        f'GotoIf($["${{STAT(e,{greeting}.wav)}}" != "1" & "${{STAT(e,{greeting}.wav16)}}" != "1"]?no_triage)',
        "Answer()",
        f"Playback({greeting}&beep)",
        f"Set(VANI_TRIAGE_NUM={num})",
        f"Set(VANI_WAV={rec_dir}/triage-{_UID}.wav16)",
        # k keeps the message when the caller hangs up while speaking. The hangup
        # handler then uploads it.
        "TryExec(Record(${VANI_WAV},3,15,kq))",
        "Gosub(vani-upload,s,1)",
    ]


def _hunt_context(plan: _Plan, grp: dict[str, Any], rec_dir: str) -> list[str]:
    num, ring, members = grp["number"], grp["ring"], grp["members"]
    elapsed = "${EPOCH} - ${VANI_T0}"
    # A conference invitation (Local/s@hunt-N) must not count as answered, or
    # play messages into the room, before a desk picks up.
    answer = f'ExecIf($["${{VANI_INVITE}}" != "1" & {elapsed} >= {ANSWER_AFTER_SEC}]?Answer())'
    steps = [
        "Ringing()",
        f"Gosub(vani-begin,s,1(emergency,{num}))",
        'Set(VANI_INVITE=${IF($["${CHANNEL(channeltype)}" = "Local"]?1:0)})',
        "Set(VANI_T0=${EPOCH})",
        "Set(HUNT_ROUND=0)",
        "Set(VANI_OVF_NEXT=0)",
        "round_start: Set(HUNT_ROUND=$[${HUNT_ROUND} + 1])",
        "Set(VANI_ROUND_T0=${EPOCH})",
    ]
    for i, ext in enumerate(members, start=1):
        steps += [
            f"NoOp(Service {num} desk {i} is {ext})",
            answer,
            f"GotoIf($[${{EPOCH}} - ${{VANI_ROUND_T0}} >= {SEQUENTIAL_MAX_SEC}]?ring_all)",
            f"Gosub(vani-desk,s,1({ext}))",
            f'GotoIf($["${{GOSUB_RETVAL}}" != "FREE"]?skip_{i})',
            f"Set(VANI_CLAIM={ext})",
            f"Set(GLOBAL(VANI_CLAIM_{ext})=$[${{EPOCH}} + {ring}])",
            f"Dial(PJSIP/{ext}&PJSIP/{ext}-web,{ring},{_HUNT_OPTS})",
            f"Set(GLOBAL(VANI_CLAIM_{ext})=)",
            "Set(VANI_CLAIM=)",
            'GotoIf($["${DIALSTATUS}" = "ANSWER"]?answered)',
            f"skip_{i}: NoOp(Desk {ext} busy, offline or not answering)",
        ]
    steps.append("ring_all: NoOp(Ringing every free desk together)")
    for b, start in enumerate(range(0, len(members), RING_ALL_BATCH), start=1):
        steps.append("Set(VANI_ALL=)")
        for ext in members[start:start + RING_ALL_BATCH]:
            steps += [
                f"Gosub(vani-desk,s,1({ext}))",
                f'ExecIf($["${{GOSUB_RETVAL}}" = "FREE"]?Set(VANI_ALL=${{VANI_ALL}}&PJSIP/{ext}&PJSIP/{ext}-web))',
            ]
        steps += [
            answer,
            f'GotoIf($["${{VANI_ALL}}" = ""]?batch_{b})',
            f"Dial(${{VANI_ALL:1}},{RING_ALL_SEC},{_HUNT_OPTS})",
            'GotoIf($["${DIALSTATUS}" = "ANSWER"]?answered)',
            f"batch_{b}: NoOp(Nobody answered together)",
        ]
    steps += [
        'GotoIf($["${VANI_INVITE}" = "1"]?hold)',
        # Nobody answered. Take the call so that the telco keeps the line open.
        "Answer()",
    ]
    if plan.ai_triage:
        steps += [
            'GotoIf($["${VANI_TRIAGED}" = "1"]?no_triage)',
            "Set(VANI_TRIAGED=1)",
            *_triage_steps(num, rec_dir),
            "no_triage: NoOp(Voice message step finished)",
        ]
    steps.append(
        f'ExecIf($["${{STAT(e,{SOUNDS_DIR}/vani-hold.wav)}}" = "1"]?Playback({SOUNDS_DIR}/vani-hold))'
    )
    if plan.overflow:
        steps += [
            f"GotoIf($[{elapsed} < {plan.overflow_after}]?hold)",
            "GotoIf($[${EPOCH} < ${VANI_OVF_NEXT}]?hold)",
        ]
        opts = _dial_opts("ir", plan.overflow)
        if plan.overflow in {e["ext"] for e in plan.extensions}:
            devices = [f"PJSIP/{plan.overflow}&PJSIP/{plan.overflow}-web"]
        else:
            devices = [f"PJSIP/{plan.overflow}@{t['id']}" for t in plan.trunks]
        for device in devices:
            steps += [
                f"Dial({device},{OVERFLOW_RING_SEC},{opts})",
                'GotoIf($["${DIALSTATUS}" = "ANSWER"]?answered)',
                f"GotoIf({_any_equal('${DIALSTATUS}', 'BUSY', 'NOANSWER')}?overflow_done)",
            ]
        steps.append(f"overflow_done: Set(VANI_OVF_NEXT=$[${{EPOCH}} + {OVERFLOW_REPEAT_SEC}])")
    steps += [
        "hold: Ringing()",
        "Wait(3)",
        "Goto(round_start)",
        # Cause 44: the desk lost power or network and the caller is still here.
        f'answered: GotoIf($["${{HANGUPCAUSE}}" != "{CAUSE_MEDIA_LOST}"]?done)',
        "Gosub(vani-begin,s,1(emergency,${VANI_DIALED}))",
        "Ringing()",
        "Goto(round_start)",
        "done: Hangup()",
    ]
    return [
        f"[hunt-{num}]",
        f"; {num} - {grp['name']}. Desks in order: {', '.join(members) or 'none'}",
        *_exten("s", *steps),
    ]


def _shared_contexts(plan: _Plan, rec_dir: str, post: str) -> list[str]:
    in_use = ("BUSY", "INUSE", "RINGING", "RINGINUSE", "ONHOLD")
    week = "${STRFTIME(${EPOCH},,%G-W%V)}/${STRFTIME(${EPOCH},,%Y-%m-%d)}"
    stamp = "${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}"

    lines = [
        "[vani-begin]",
        "; Start of every call leg. ARG1 = emergency, internal or outbound. ARG2 = number.",
        "; One call stays one record, also after a transfer.",
    ]
    lines += _exten(
        "s",
        "Set(TRANSFER_CONTEXT=vani-transfer)",
        'GotoIf($["${VANI_LOG}" = "1"]?again)',
        "Set(VANI_TYPE=${ARG1})",
        "Set(VANI_DIALED=${ARG2})",
        # The web app starts helper legs (Local/) that are not calls of their own.
        'GotoIf($["${CHANNEL(channeltype)}" = "Local" & "${ARG1}" != "outbound"]?done)',
        "Set(VANI_LOG=1)",
        "Set(VANI_CID=${FILTER(0-9+,${CALLERID(num)})})",
        "Set(VANI_CID=${VANI_CID:0:32})",
        'ExecIf($["${VANI_CID}" = ""]?Set(VANI_CID=unknown))',
        "Set(VANI_START=${EPOCH})",
        "Set(CHANNEL(hangup_handler_push)=vani-end,s,1)",
        f"Set(VANI_REC={rec_dir}/{week}/${{VANI_CID}}-${{VANI_DIALED}}_{stamp}_{_UID}.wav)",
        "TryExec(MixMonitor(${VANI_REC},b))",
        "Return()",
        "again: Gosub(vani-keep-answer,s,1)",
        "Set(SHARED(VANI_ANS_BY)=)",
        f'GotoIf($[{_EMERGENCY} | "${{ARG1}}" != "emergency"]?done)',
        "Set(VANI_TYPE=emergency)",
        "Set(VANI_DIALED=${ARG2})",
        "done: Return()",
    )
    lines += ["[vani-keep-answer]", "; Remember who answered first."]
    lines += _exten(
        "s",
        'GotoIf($["${VANI_FIRST_AT}" != "" | "${SHARED(VANI_ANS_BY)}" = ""]?done)',
        "Set(VANI_FIRST_BY=${SHARED(VANI_ANS_BY)})",
        "Set(VANI_FIRST_AT=${SHARED(VANI_ANS_AT)})",
        "done: Return()",
    )
    lines += [
        "[vani-answered]",
        "; Runs on the answering phone. ARG1 = caller channel, ARG2 = outside number.",
    ]
    lines += _exten(
        "s",
        "Set(TRANSFER_CONTEXT=vani-transfer)",
        "Set(VANI_BY=${FILTER(0-9,${CHANNEL(endpoint)})})",
        'ExecIf($["${ARG2}" != ""]?Set(VANI_BY=${ARG2}))',
        "Set(SHARED(VANI_ANS_AT,${ARG1})=${EPOCH})",
        "Set(SHARED(VANI_ANS_BY,${ARG1})=${VANI_BY})",
        'ExecIf($["${ARG2}" = ""]?Set(GLOBAL(VANI_CLAIM_${VANI_BY})=))',
        "Return()",
    )
    lines += ["[vani-desk]", "; Is desk ARG1 free on both its phone and its web phone?"]
    lines += _exten(
        "s",
        "Set(VANI_ST=${DEVICE_STATE(PJSIP/${ARG1})})",
        f"GotoIf({_any_equal('${VANI_ST}', *in_use)}?busy)",
        "Set(VANI_ST=${DEVICE_STATE(PJSIP/${ARG1}-web)})",
        f"GotoIf({_any_equal('${VANI_ST}', *in_use)}?busy)",
        # Another caller chose this desk a moment ago and it is about to ring.
        "GotoIf($[0${GLOBAL(VANI_CLAIM_${ARG1})} > ${EPOCH}]?busy)",
        "Return(FREE)",
        "busy: Return(BUSY)",
    )

    lines += ["[vani-direct]", "; Call to the desk VANI_EXT."]
    lines += _exten(
        "s",
        "Gosub(vani-begin,s,1(internal,${VANI_EXT}))",
        f"Set(VANI_T=${{IF($[{_EMERGENCY}]?t:tT)}})",
        f"Dial(PJSIP/${{VANI_EXT}}&PJSIP/${{VANI_EXT}}-web,25,{_dial_opts('${VANI_T}')})",
        'GotoIf($["${DIALSTATUS}" = "ANSWER"]?done:vani-unanswered,s,1)',
        "done: Hangup()",
    )
    lines += ["[vani-out]", "; Outgoing call: each enabled trunk in turn until one accepts the call."]
    steps = ["Gosub(vani-begin,s,1(outbound,${VANI_NUM}))", "Set(DIALSTATUS=CHANUNAVAIL)"]
    for t in plan.trunks:
        steps += [
            f"Dial(PJSIP/${{VANI_NUM}}@{t['id']},{OUTBOUND_RING_SEC},{_dial_opts('', '${VANI_NUM}')})",
            'GotoIf($["${DIALSTATUS}" = "ANSWER"]?done)',
            f"GotoIf({_any_equal('${DIALSTATUS}', 'BUSY', 'NOANSWER')}?failed)",
        ]
    lines += _exten("s", *steps, "failed: Goto(vani-unanswered,s,1)", "done: Hangup()")

    lines += [
        "[vani-unanswered]",
        "; A person who dialled hears the reason. Somebody who was transferred, and any",
        "; emergency caller, goes back to the desks. BLINDTRANSFER is set by Asterisk.",
    ]
    lines += _exten(
        "s",
        f'GotoIf($[{_EMERGENCY} | "${{BLINDTRANSFER}}" != ""]?vani-return,s,1)',
        'ExecIf($["${DIALSTATUS}" = "BUSY"]?Busy(10))',
        "Congestion(10)",
        "Hangup()",
    )
    lines += ["[vani-return]", "; Back to the service that was dialled first, or 100 if unknown."]
    lines += _exten(
        "s",
        "Set(VANI_BACK=100)",
        f"ExecIf($[{_EMERGENCY}]?Set(VANI_BACK=${{VANI_DIALED}}))",
        'GotoIf($["${DIALPLAN_EXISTS(vani-emergency,${VANI_BACK},1)}" = "1"]?vani-emergency,${VANI_BACK},1)',
        "Goto(vani-emergency,100,1)",
    )

    lines += ["[vani-upload]", "; Send the voice message. The script accepts each recording once."]
    lines += _exten(
        "s",
        'GotoIf($["${VANI_WAV}" = ""]?done)',
        f"System({post} triage '{_UID}' '${{VANI_CID}}' '${{VANI_TRIAGE_NUM}}' '${{VANI_WAV}}')",
        "Set(VANI_WAV=)",
        "done: Return()",
    )
    lines += ["[vani-end]", "; Hangup handler: runs however the call ends, including caller abandon."]
    lines += _exten(
        "s",
        'ExecIf($["${VANI_CLAIM}" != ""]?Set(GLOBAL(VANI_CLAIM_${VANI_CLAIM})=))',
        "Gosub(vani-upload,s,1)",
        "Gosub(vani-keep-answer,s,1)",
        "Set(VANI_BY=)",
        "Set(VANI_DUR=0)",
        "Set(VANI_STATUS=MISSED)",
        "Set(VANI_WAIT=$[${EPOCH} - ${VANI_START}])",
        'ExecIf($["${VANI_FIRST_AT}" != ""]?Set(VANI_WAIT=$[${VANI_FIRST_AT} - ${VANI_START}]))',
        # Empty when the last leg (for example after a transfer) was not answered.
        'GotoIf($["${SHARED(VANI_ANS_BY)}" != ""]?answered)',
        # An unanswered emergency call is always MISSED, so that it gets a callback.
        f"GotoIf($[{_EMERGENCY}]?send)",
        'ExecIf($["${DIALSTATUS}" = "BUSY"]?Set(VANI_STATUS=BUSY))',
        f"ExecIf({_any_equal('${DIALSTATUS}', 'CHANUNAVAIL', 'CONGESTION')}?Set(VANI_STATUS=FAILED))",
        "Goto(send)",
        "answered: Set(VANI_STATUS=ANSWERED)",
        "Set(VANI_DUR=$[${EPOCH} - ${VANI_FIRST_AT}])",
        "Set(VANI_BY=${VANI_FIRST_BY})",
        f"send: System({post} call '{_UID}' '${{VANI_CID}}' '${{VANI_DIALED}}' '${{VANI_BY}}' "
        "'${VANI_STATUS}' '${VANI_DUR}' '${VANI_REC}' '${VANI_TYPE}' '${VANI_START}' '${VANI_WAIT}' "
        "'${VANI_FIRST_BY}')",
        "Return()",
    )
    return lines


# ── Delivery script ─────────────────────────────────────────────────────────

_POST_SCRIPT = r"""#!/bin/sh
# Vani: deliver call records and voice messages to the web app (auto-generated).
# Started by the dialplan. Returns at once and works in the background. Items are
# kept in $SPOOL until the web app accepts them, so an outage loses nothing.
#   vani-post.sh call UID CALLER DIALED ANSWERED_BY STATUS SECONDS RECORDING TYPE START WAIT FIRST_BY
#   vani-post.sh triage UID CALLER DIALED WAVFILE
#   vani-post.sh drain
URL='@URL@'
SPOOL='@SPOOL@'
CURLRC='@CURLRC@'
TRIES="${VANI_POST_TRIES:-24}"
PAUSE="${VANI_POST_PAUSE:-5}"
umask 027

safe() { case "$1" in *[!0-9A-Za-z.+_/-]*) printf '%s' "$2" ;; *) printf '%s' "$1" ;; esac; }
int() { case "$1" in ''|*[!0-9]*) printf 0 ;; *) printf '%s' "$1" ;; esac; }

send() { # prints the HTTP status, 000 when there was no answer
  curl -q -K "$CURLRC" -sS -o /dev/null -w '%{http_code}' --connect-timeout 3 "$@" 2>/dev/null
}

deliver() { # true when the item needs no further attempt
  f="$1"
  case "$f" in
    *.call)
      code=$(send --max-time 10 -H 'Content-Type: application/json' --data-binary "@$f" "$URL/api/calls/record") ;;
    *.triage)
      { read -r uid; read -r caller; read -r dialed; read -r wav; } < "$f"
      [ -s "$wav" ] || { rm -f "$f"; return 0; }
      code=$(send --max-time 20 -H 'Content-Type: audio/wav' -H "X-Caller: $caller" -H "X-Dialed: $dialed" \
        -H "X-Call-Id: $uid" --data-binary "@$wav" "$URL/api/triage/ingest") ;;
  esac
  case "$code" in
    2??) rm -f "$f" ;;
    400|404|409|413|415|422) mv -f "$f" "$f.rejected" ;;
    *) return 1 ;;
  esac
}

drain() { # $1 = call or triage. One worker per kind.
  exec 9>"$SPOOL/.lock-$1" || return
  flock -w 900 9 || return
  n=0
  while [ "$n" -lt "$TRIES" ]; do
    left=0
    for f in "$SPOOL"/*."$1"; do
      [ -f "$f" ] || continue
      deliver "$f" || { left=1; break; }
    done
    [ "$left" = 0 ] && return
    n=$((n + 1))
    sleep "$PAUSE"
  done
}

kind="$1"
uid=$(safe "$2" '' | tr -d '/')
[ -n "$uid" ] || uid="$(date +%s).$$"
mkdir -p "$SPOOL" 2>/dev/null
case "$kind" in
  call)
    json=$(printf '{"call_id":"%s","caller":"%s","dialed_number":"%s","answered_by":"%s","status":"%s","duration_sec":%s,"recording_path":"%s","call_type":"%s","started_at":%s,"wait_sec":%s,"first_answered_by":"%s"}' \
      "$uid" "$(safe "$3" unknown)" "$(safe "$4" '')" "$(safe "$5" '')" "$(safe "$6" MISSED)" "$(int "$7")" \
      "$(safe "$8" '')" "$(safe "$9" '')" "$(int "${10}")" "$(int "${11}")" "$(safe "${12}" '')")
    if printf '%s\n' "$json" 2>/dev/null > "$SPOOL/.$uid.tmp" && mv -f "$SPOOL/.$uid.tmp" "$SPOOL/$uid.call"; then
      drain call </dev/null >/dev/null 2>&1 &
    else # disk full or read-only: try once without a file
      send --max-time 10 -H 'Content-Type: application/json' --data-binary "$json" "$URL/api/calls/record" </dev/null >/dev/null 2>&1 &
    fi ;;
  triage)
    # The marker makes a second request for the same recording do nothing.
    if ( set -C; : > "$SPOOL/$uid.sent" ) 2>/dev/null; then
      printf '%s\n%s\n%s\n%s\n' "$uid" "$(safe "$3" unknown)" "$(safe "$4" 100)" "$(safe "$5" '')" > "$SPOOL/.$uid.ttmp" &&
        mv -f "$SPOOL/.$uid.ttmp" "$SPOOL/$uid.triage"
      drain triage </dev/null >/dev/null 2>&1 &
    fi ;;
  drain)
    find "$SPOOL" -name '*.sent' -mtime +1 -delete 2>/dev/null
    drain call </dev/null >/dev/null 2>&1 &
    drain triage </dev/null >/dev/null 2>&1 & ;;
esac
exit 0
"""


def _http_port() -> int:
    try:
        return validation.port(os.environ.get("VANI_HTTP_PORT") or "8080")
    except ValueError:
        return 8080


def render_post_script(asterisk_dir: str = DEFAULT_ASTERISK_DIR) -> str:
    """Shell script that the dialplan uses to reach the web app."""
    return (
        _POST_SCRIPT.replace("@URL@", f"http://127.0.0.1:{_http_port()}")
        .replace("@SPOOL@", f"{_recordings_dir()}/.spool")
        .replace("@CURLRC@", f"{_safe_path(asterisk_dir, 'Asterisk')}/vani-curl.conf")
    )


def _render_curlrc(db: Database, warnings: list[str]) -> str:
    """curl options. The token is here so that no process list or dialplan shows it."""
    from vani.internal import INTERNAL_HEADER, get_internal_token

    text = '# Vani internal API token (auto-generated)\nnoproxy = "*"\n'
    try:
        return text + f'header = "{INTERNAL_HEADER}: {get_internal_token(db.db_path)}"\n'
    except OSError as exc:  # routing matters more than logging
        warnings.append(f"Call records cannot be delivered, no internal token: {exc}")
        return text


def drain_call_spool(asterisk_dir: str = DEFAULT_ASTERISK_DIR) -> bool:
    """Deliver records kept while the web app was down. Call after HTTP starts."""
    script = os.path.join(asterisk_dir, "vani-post.sh")
    if not os.path.isfile(script):
        return False
    subprocess.run(["/bin/sh", script, "drain"], check=False, timeout=10)
    return True


# ── Checking a dialplan before it is written ────────────────────────────────

Dialplan = dict[str, dict[str, list[tuple[str, str]]]]


def parse_dialplan(text: str) -> Dialplan:
    """{context: {exten: [(label, application)]}}; includes are under "include"."""
    contexts: Dialplan = {}
    steps: list[tuple[str, str]] | None = None
    current: dict[str, list[tuple[str, str]]] | None = None
    for lineno, raw in enumerate(text.split("\n"), start=1):
        line = raw.strip()
        if not line or line.startswith(";"):
            continue
        if m := re.fullmatch(r"\[([A-Za-z0-9_-]+)\]", line):
            if m.group(1) in contexts:
                raise ValueError(f"line {lineno}: context {m.group(1)} is defined twice")
            current, steps = contexts.setdefault(m.group(1), {}), None
        elif current is None:
            raise ValueError(f"line {lineno}: text outside a context")
        elif m := re.fullmatch(r"include => ([A-Za-z0-9_-]+)", line):
            current.setdefault("include", []).append(("", m.group(1)))
        elif re.fullmatch(r"[a-z]+=[a-z]+", line):
            continue
        elif m := re.fullmatch(r"exten => ([^,\s]+),1(?:\(([a-z0-9_]+)\))?,(.+)", line):
            if m.group(1) in current:
                raise ValueError(f"line {lineno}: {m.group(1)} priority 1 is defined twice")
            steps = current[m.group(1)] = [(m.group(2) or "", m.group(3))]
        elif (m := re.fullmatch(r"same => n(?:\(([a-z0-9_]+)\))?,(.+)", line)) and steps:
            if m.group(1) and any(m.group(1) == label for label, _ in steps):
                raise ValueError(f"line {lineno}: label {m.group(1)} is defined twice")
            steps.append((m.group(1) or "", m.group(2)))
        else:
            raise ValueError(f"line {lineno}: not understood: {line[:80]}")
    return contexts


def _jump_targets(app: str) -> list[str]:
    """Goto, GotoIf, Gosub, U() and hangup-handler destinations used by one step."""
    found = re.findall(r"\bGoto\(([^()]*)\)", app)
    found += re.findall(r"\bGosub\(([^()]*)", app)
    found += [f"{ctx},s,1" for ctx in re.findall(r"U\(([a-z-]+)\^", app)]
    found += re.findall(r"hangup_handler_push\)=([^()]*)\)", app)
    if app.startswith("GotoIf("):
        found += [b for b in app[app.rindex("]?") + 2:-1].split(":") if b]
    return found


def check_dialplan(text: str) -> list[str]:
    """Structural errors: unknown jump targets, duplicates, missing emergency routes."""
    try:
        contexts = parse_dialplan(text)
    except ValueError as exc:
        return [str(exc)]
    errors = []
    for ctx, extens in contexts.items():
        for exten, steps in extens.items():
            if exten == "include":
                errors += [f"[{ctx}] includes unknown {n}" for _, n in steps if n not in contexts]
                continue
            for prio, (_label, app) in enumerate(steps, start=1):
                where = f"[{ctx}] {exten},{prio}"
                if any(app.count(a) != app.count(b) for a, b in ("()", "{}", "[]")):
                    errors.append(f"{where}: unbalanced brackets")
                for target in _jump_targets(app):
                    parts = target.split(",")
                    tctx, text_ext, label = [ctx, exten][: 3 - len(parts)] + parts
                    if tctx not in contexts:
                        errors.append(f"{where}: unknown context {tctx}")
                    elif "${" not in text_ext:
                        dest = contexts[tctx].get(text_ext, [])
                        if not (label == "1" and dest) and label not in {s[0] for s in dest if s[0]}:
                            errors.append(f"{where}: unknown destination {target}")
    for number in EMERGENCY_NUMBERS:
        for ctx in ("from-trunk", "vani-emergency"):
            if number not in contexts.get(ctx, {}):
                errors.append(f"{number} is missing from [{ctx}]")
    return errors


# ── Writing files ───────────────────────────────────────────────────────────


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def _write_temp(path: str, text: str, warnings: list[str]) -> str:
    """Write text to a synced temporary file next to path, readable by Asterisk."""
    folder = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=f".{os.path.basename(path)}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            mode = 0o640
            # Asterisk runs as another user than root. Its group is taken from the
            # old file, or from the folder.
            owner = os.stat(path) if os.path.exists(path) else os.stat(folder)
            if owner.st_gid == 0:
                owner = os.stat(folder)
            if os.geteuid() == 0:
                os.fchown(f.fileno(), owner.st_uid, owner.st_gid)
                if owner.st_uid == 0 and owner.st_gid == 0:
                    mode = 0o644
                    warnings.append(
                        f"{path} is readable by every local user, because its folder belongs to root."
                    )
            elif owner.st_gid != os.getegid():
                try:
                    os.fchown(f.fileno(), -1, owner.st_gid)
                except OSError:
                    warnings.append(f"Asterisk may be unable to read {path}: check its group.")
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
    except BaseException:
        os.unlink(tmp)
        raise
    return tmp


def _sync_dir(folder: str) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _install(files: dict[str, str], warnings: list[str]) -> dict[str, str | None]:
    """Replace all files or none. Returns the previous contents of changed files."""
    before = {path: _read(path) for path in files}
    changed = [path for path, text in files.items() if before[path] != text]
    temps: dict[str, str] = {}
    replaced: list[str] = []
    try:
        for path in changed:
            temps[path] = _write_temp(path, files[path], warnings)
        for path in changed:
            if os.path.exists(path):
                shutil.copy2(path, path + ".bak")
                os.chmod(path + ".bak", 0o600)
        for path in changed:
            os.replace(temps[path], path)
            replaced.append(path)
    except OSError:
        for path in replaced:
            if before[path] is None:
                os.unlink(path)
            else:
                os.replace(_write_temp(path, before[path] or "", []), path)
        raise
    finally:
        for tmp in temps.values():
            if os.path.exists(tmp):
                os.unlink(tmp)
    if changed:
        _sync_dir(os.path.dirname(changed[0]))
    return {path: before[path] for path in changed}


# ── Reloading Asterisk ──────────────────────────────────────────────────────

_CLI_ERRORS = (
    "unable to connect",
    "no such command",
    "usage:",
    "failure",
    "failed",
    "not found",
    "not properly initialized",
    "not running",
)


def _cli(command: str, timeout: float = 10.0) -> tuple[bool, str]:
    """Run one CLI command. `asterisk -rx` may exit 0 on errors, so read its text."""
    try:
        res = subprocess.run(
            ["asterisk", "-rx", command], check=False, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return False, "Asterisk did not answer in time"
    except OSError as exc:
        return False, f"Asterisk could not be asked: {exc}"
    output = (res.stdout + res.stderr).strip()
    bad = res.returncode != 0 or any(word in output.lower() for word in _CLI_ERRORS)
    return not bad, output


def _live_version() -> str:
    """Fingerprint of the dialplan that the running Asterisk uses, or an empty string."""
    m = _VERSION_RE.search(_cli("dialplan show s@vani-version")[1])
    return m.group(1) if m else ""


def _version_of(text: str | None) -> str:
    m = _VERSION_RE.search(text or "")
    return m.group(1) if m else ""


def _reload_pjsip(plan: _Plan) -> str:
    """Reload phone accounts and trunks. Returns the problem, or an empty string."""
    ok, out = _cli("module reload " + " ".join(PJSIP_MODULES))
    if not ok:
        return f"Phone accounts were not reloaded: {out[:300] or 'no answer'}"
    shown = _cli("pjsip show endpoints")[1]
    live = set(re.findall(r"^\s*Endpoint:\s+([A-Za-z0-9_-]+)", shown, re.MULTILINE))
    expected = {t["id"] for t in plan.trunks}
    for e in plan.extensions:
        expected |= {e["ext"], f"{e['ext']}-web"}
    missing = sorted(expected - live)
    return f"Asterisk did not load: {', '.join(missing[:10])}" if missing else ""


def _reload_dialplan(want: str, previous: str | None, ext_path: str) -> tuple[str, bool]:
    """Returns (problem or empty string, whether the previous file was put back)."""
    ok, out = _cli("dialplan reload")
    live = _live_version()
    if live == want:
        return "", False
    if ok and previous is not None and live and live == _version_of(previous):
        # Asterisk reads this folder and refused the new file. Keep the working one
        # on disk, or the next restart would have no routing.
        os.replace(_write_temp(ext_path, previous, []), ext_path)
        _cli("dialplan reload")
        return "Asterisk refused the new call routing. The previous routing stays active.", True
    return f"The new call routing is not active: {out[:300] or 'no answer'}", False


def write_and_reload_asterisk(
    db: Database, asterisk_dir: str = DEFAULT_ASTERISK_DIR, *, force: bool = False
) -> dict[str, Any]:
    """Write the config files and make a running Asterisk use them. Never raises for
    bad settings, disk errors or a stopped Asterisk; read ``ok`` and ``message``.

    ok: files are written and, if Asterisk is installed, it runs the new config.
    written: the new files are on disk. reloaded: Asterisk confirmed the new config.
    """
    asterisk_dir = os.path.abspath(asterisk_dir)
    pjsip_path = os.path.join(asterisk_dir, "pjsip.conf")
    ext_path = os.path.join(asterisk_dir, "extensions.conf")
    marker = os.path.join(asterisk_dir, ".vani-pending")
    result: dict[str, Any] = {
        "ok": False,
        "written": False,
        "reloaded": False,
        "restored": False,
        "changed": [],
        "warnings": [],
        "pjsip_path": pjsip_path,
        "extensions_path": ext_path,
        "message": "",
    }
    # Rendering is inside the lock: the last writer always has the newest data.
    with _SYNC_LOCK:
        try:
            plan = _load_plan(db)
            result["warnings"] = plan.warnings
            files = {
                os.path.join(asterisk_dir, "vani-curl.conf"): _render_curlrc(db, plan.warnings),
                os.path.join(asterisk_dir, "vani-post.sh"): render_post_script(asterisk_dir),
                pjsip_path: _render_pjsip(plan),
                ext_path: _render_extensions(plan, asterisk_dir),
            }
            if errors := check_dialplan(files[ext_path]):
                raise ValueError("generated call routing is not valid: " + "; ".join(errors[:3]))
            os.makedirs(asterisk_dir, exist_ok=True)
            before = _install(files, plan.warnings)
        except (OSError, ValueError, sqlite3.Error) as exc:
            result["message"] = f"Phone system NOT updated, the previous settings stay active: {exc}"
            print(f"[vani] {result['message']}", file=sys.stderr, flush=True)
            return result
        result["written"] = True
        result["changed"] = sorted(os.path.basename(p) for p in before)

        if not shutil.which("asterisk"):
            result["ok"] = True
            result["message"] = "Asterisk binary not found (config written only; local simulator active)"
            return result

        # Work that failed earlier is remembered, also across restarts of this process.
        pending = set((_read(marker) or "").split()) & {"pjsip", "dialplan"}
        want = _version_of(files[ext_path])
        if force or pjsip_path in before:
            pending.add("pjsip")
        if force or _live_version() != want:
            pending.add("dialplan")
        problems: list[str] = []
        left: set[str] = set()
        try:
            if "pjsip" in pending and (problem := _reload_pjsip(plan)):
                problems.append(problem)
                left.add("pjsip")
            if "dialplan" in pending:
                problem, result["restored"] = _reload_dialplan(want, before.get(ext_path), ext_path)
                if problem:
                    problems.append(problem)
                    left.add("dialplan")
            if left:
                with open(marker, "w", encoding="utf-8") as f:
                    f.write(" ".join(sorted(left)))
            elif os.path.exists(marker):
                os.unlink(marker)
        except OSError as exc:
            problems.append(f"Reload state could not be saved: {exc}")
        result["written"] = not result["restored"]
        result["ok"] = result["reloaded"] = not problems
        if problems:
            result["message"] = "Phone system NOT updated. " + " ".join(problems)
            print(f"[vani] {result['message']}", file=sys.stderr, flush=True)
        else:
            result["message"] = "Asterisk is running the current phone and call routing settings"
        return result
