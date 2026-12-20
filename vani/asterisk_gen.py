"""Asterisk PJSIP & Dialplan configuration generator for Vani."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Any

from vani.db import Database

DEFAULT_ASTERISK_DIR = os.environ.get("VANI_ASTERISK_DIR", "/etc/asterisk")


def render_pjsip_conf(db: Database) -> str:
    """Render Asterisk pjsip.conf from extensions and SIP trunks."""
    extensions = [e for e in db.list_extensions() if e["enabled"]]
    trunks = [t for t in db.list_trunks() if t["enabled"]]

    lines = [
        "; =============================================================================",
        "; Vani - Nepal Police & Emergency Services SIP PBX (Auto-generated pjsip.conf)",
        "; =============================================================================",
        "",
        "[transport-udp]",
        "type=transport",
        "protocol=udp",
        "bind=0.0.0.0:5060",
        "",
        "[transport-tcp]",
        "type=transport",
        "protocol=tcp",
        "bind=0.0.0.0:5060",
        "",
        "[transport-ws]",
        "type=transport",
        "protocol=ws",
        "bind=0.0.0.0:8088",
        "",
        "[transport-wss]",
        "type=transport",
        "protocol=wss",
        "bind=0.0.0.0:8089",
        "",
        "; --- Registered IP Phones & Vani Clean Phone WebRTC Extensions ---",
    ]

    for ext in extensions:
        eid = ext["ext"]
        pwd = ext["password"]
        callerid = f'"{ext["name"]}" <{eid}>'
        lines.extend(
            [
                "",
                f"[{eid}]",
                "type=endpoint",
                "context=from-internal",
                "disallow=all",
                "allow=g722",
                "allow=ulaw",
                "allow=alaw",
                "transport=transport-udp",
                f"auth={eid}",
                f"aors={eid}",
                f"callerid={callerid}",
                "direct_media=no",
                "rtp_symmetric=yes",
                "force_rport=yes",
                "rewrite_contact=yes",
                "device_state_busy_at=1",
                "",
                f"[{eid}]",
                "type=auth",
                "auth_type=userpass",
                f"password={pwd}",
                f"username={eid}",
                "",
                f"[{eid}]",
                "type=aor",
                "max_contacts=1",
                "remove_existing=yes",
                "qualify_frequency=30",
                "",
                f"[{eid}-web]",
                "type=endpoint",
                "context=from-internal",
                "disallow=all",
                "allow=opus",
                "allow=g722",
                "allow=ulaw",
                "allow=alaw",
                "webrtc=yes",
                "dtls_auto_generate_cert=yes",
                "use_avpf=yes",
                "media_encryption=dtls",
                "ice_support=yes",
                "rtcp_mux=yes",
                "media_use_received_transport=yes",
                "rtp_symmetric=yes",
                "force_rport=yes",
                "rewrite_contact=yes",
                f"auth={eid}",
                f"aors={eid}-web",
                f"callerid={callerid}",
                "device_state_busy_at=1",
                "",
                f"[{eid}-web]",
                "type=aor",
                "max_contacts=2",
                "remove_existing=yes",
            ]
        )

    if trunks:
        lines.extend(["", "; --- External SIP Trunks (Telco / Gateway) ---"])
        for t in trunks:
            tid = f"trunk-{t['id']}"
            host = t["host"]
            port = t["port"]
            lines.extend(
                [
                    "",
                    f"[{tid}]",
                    "type=endpoint",
                    "context=from-trunk",
                    "disallow=all",
                    "allow=g722",
                    "allow=ulaw",
                    "allow=alaw",
                    "dtmf_mode=rfc4733",
                    "transport=transport-udp",
                    f"aors={tid}",
                    "direct_media=no",
                    "rtp_symmetric=yes",
                    "force_rport=yes",
                ]
            )
            if t["username"] and t["password"]:
                lines.append(f"outbound_auth={tid}-auth")
                lines.extend(
                    [
                        "",
                        f"[{tid}-auth]",
                        "type=auth",
                        "auth_type=userpass",
                        f"username={t['username']}",
                        f"password={t['password']}",
                    ]
                )
            lines.extend(
                [
                    "",
                    f"[{tid}]",
                    "type=aor",
                    f"contact=sip:{host}:{port}",
                    "qualify_frequency=60",
                    "",
                    f"[{tid}-identify]",
                    "type=identify",
                    f"endpoint={tid}",
                    f"match={host}",
                ]
            )

    lines.append("")
    return "\n".join(lines)


def render_extensions_conf(db: Database) -> str:
    """Render Asterisk extensions.conf with sequential hunt-group failover."""
    groups = [g for g in db.list_hunt_groups() if g["enabled"]]

    lines = [
        "; =============================================================================",
        "; Vani - Nepal Police & Emergency Services Dialplan (Auto-generated)",
        "; =============================================================================",
        "",
        "[general]",
        "static=yes",
        "writeprotect=no",
        "",
        "[vani-conf]",
        "exten => _8XXXXX,1,NoOp(Joining 3-Way Conference ${EXTEN})",
        " same => n,Answer()",
        " same => n,ConfBridge(${EXTEN},vani_bridge,vani_user)",
        " same => n,Hangup()",
        "",
        "[from-trunk]",
        "; Incoming calls from Analog FXO Gateways (GXW4104) & Digital SIP Trunks",
        "exten => s,1,NoOp(Incoming analog/trunk call without DID -> routing to 100)",
        " same => n,Goto(from-internal,100,1)",
        "exten => _X.,1,NoOp(Incoming trunk call to ${EXTEN} from ${CALLERID(all)})",
        " same => n,Goto(from-internal,${EXTEN},1)",
        "",
        "[from-internal]",
        "; Direct extension-to-extension calling (rings both IP Phone and Vani Clean Phone WebRTC)",
        "exten => _10XX,1,NoOp(Direct call to extension ${EXTEN})",
        f" same => n,Set(REC_WEEK=${{STRFTIME(${{EPOCH}},,%Y-W%V)}})",
        f" same => n,Set(REC_DATE=${{STRFTIME(${{EPOCH}},,%Y-%m-%d)}})",
        f" same => n,Set(REC_TS=${{STRFTIME(${{EPOCH}},,%Y%m%d-%H%M%S)}})",
        f" same => n,System(mkdir -p {os.environ.get('VANI_RECORDINGS_DIR', '/data/recordings').rstrip('/')}/${{REC_WEEK}}/${{REC_DATE}})",
        f" same => n,MixMonitor({os.environ.get('VANI_RECORDINGS_DIR', '/data/recordings').rstrip('/')}/${{REC_WEEK}}/${{REC_DATE}}/${{CALLERID(num)}}_${{EXTEN}}_${{REC_TS}}.wav,b)",
        " same => n,Dial(PJSIP/${EXTEN}&PJSIP/${EXTEN}-web,25,tT)",
        " same => n,StopMixMonitor()",
        " same => n,Hangup()",
        "",
        "; External / Forwarded numbers (7+ digits) routed through first active SIP/GXW4104 trunk",
        "exten => _XXXXXXX.,1,NoOp(Outbound/Forwarded call to ${EXTEN})",
        " same => n,Dial(PJSIP/${EXTEN}@trunk-1,45,tT)",
        " same => n,Hangup()",
        "",
        "; Supervisor ChanSpy: *81<ext> Silent Listen, *82<ext> Whisper, *83<ext> Barge-In",
        "exten => _*8110XX,1,NoOp(Supervisor silent listen on ${EXTEN:3})",
        " same => n,Answer()",
        " same => n,ChanSpy(PJSIP/${EXTEN:3},q)",
        " same => n,Hangup()",
        "exten => _*8210XX,1,NoOp(Supervisor whisper to ${EXTEN:3})",
        " same => n,Answer()",
        " same => n,ChanSpy(PJSIP/${EXTEN:3},qw)",
        " same => n,Hangup()",
        "exten => _*8310XX,1,NoOp(Supervisor barge-in on ${EXTEN:3})",
        " same => n,Answer()",
        " same => n,ChanSpy(PJSIP/${EXTEN:3},qB)",
        " same => n,Hangup()",
        "",
        "; AI Voice Triage Line (700) - Answers, asks problem, records & transcribes in Nepali",
        "exten => 700,1,NoOp(AI Triage call from ${CALLERID(all)})",
        " same => n,Answer()",
        " same => n,Wait(1)",
        " same => n,Playback(/var/lib/asterisk/sounds/custom/vani-greeting)",
        " same => n,Playback(beep)",
        f" same => n,Set(TRIAGE_WAV={os.environ.get('VANI_RECORDINGS_DIR', '/data/recordings').rstrip('/')}/triage-${{UNIQUEID}}.wav)",
        " same => n,Record(${TRIAGE_WAV},3,20,q)",
        " same => n,System(curl -sS -X POST -H 'Content-Type: audio/wav' -H \"X-Caller: ${CALLERID(num)}\" -H 'X-Dialed: 100' --data-binary @${TRIAGE_WAV} http://127.0.0.1:8080/api/triage/ingest >/dev/null 2>&1 &)",
        " same => n,Playback(vm-goodbye)",
        " same => n,Hangup()",
        "",
    ]

    ai_triage = db.is_ai_triage_enabled()
    rec_dir = os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings").rstrip("/")
    for grp in groups:
        num = grp["number"]
        name = grp["name"]
        lines.extend(
            [
                f"; Emergency Service {num} - {name}",
                f"exten => {num},1,NoOp(Emergency call to {num} [{name}] from ${{CALLERID(all)}})",
            ]
        )
        if ai_triage:
            lines.extend(
                [
                    " same => n,Answer()",
                    " same => n,Wait(1)",
                    " same => n,Playback(/var/lib/asterisk/sounds/custom/vani-greeting)",
                    " same => n,Playback(beep)",
                    f" same => n,Set(TRIAGE_WAV={rec_dir}/triage-${{UNIQUEID}}.wav16)",
                    " same => n,Record(${TRIAGE_WAV},5,25,q)",
                    f" same => n,System(curl -sS -X POST -H 'Content-Type: audio/wav' -H \"X-Caller: ${{CALLERID(num)}}\" -H 'X-Dialed: {num}' --data-binary @${{TRIAGE_WAV}} http://127.0.0.1:8080/api/triage/ingest >/dev/null 2>&1 &)",
                ]
            )
        else:
            lines.append(" same => n,Ringing()")
        lines.extend(
            [
                f" same => n,Set(REC_WEEK=${{STRFTIME(${{EPOCH}},,%Y-W%V)}})",
                f" same => n,Set(REC_DATE=${{STRFTIME(${{EPOCH}},,%Y-%m-%d)}})",
                f" same => n,Set(REC_TS=${{STRFTIME(${{EPOCH}},,%Y%m%d-%H%M%S)}})",
                f" same => n,System(mkdir -p {rec_dir}/${{REC_WEEK}}/${{REC_DATE}})",
                f" same => n,MixMonitor({rec_dir}/${{REC_WEEK}}/${{REC_DATE}}/${{CALLERID(num)}}-{num}_${{REC_TS}}.wav,b)",
                f" same => n,Gosub(hunt-{num},s,1)",
                " same => n,StopMixMonitor()",
                f" same => n,System(curl -sS -X POST -H 'Content-Type: application/json' -d '{{\"call_id\":\"'${{UNIQUEID}}'\",\"caller\":\"'${{CALLERID(num)}}'\",\"dialed_number\":\"{num}\",\"status\":\"'${{DIALSTATUS:-COMPLETED}}'\",\"duration_sec\":'${{CDR(billsec):-0}}'}}' http://127.0.0.1:8080/api/calls/record >/dev/null 2>&1 &)",
                " same => n,Hangup()",
                "",
            ]
        )

    for grp in groups:
        num = grp["number"]
        timeout = grp["ring_timeout"]
        members = [m for m in grp["members"] if m["enabled"]]
        lines.extend(
            [
                f"[hunt-{num}]",
                f"; Sequential Hunt Group for {num} ({grp['name']}): Phone 1 -> Phone 2 -> Phone 3...",
                "; Retries up to 5 rounds if all dispatch desks are momentarily busy",
                "exten => s,1,NoOp(Starting sequential hunt for " + num + ")",
                " same => n,Set(HUNT_ROUND=1)",
                " same => n(round_start),NoOp(Hunt round ${HUNT_ROUND} for " + num + ")",
            ]
        )
        for idx, m in enumerate(members, start=1):
            ext = m["ext"]
            lines.extend(
                [
                    f" same => n,NoOp(Hop {idx}: Checking Phone {ext} [{m['name']}])",
                    f" same => n,GotoIf($[\"${{DEVICE_STATE(PJSIP/{ext})}}\" = \"BUSY\" | \"${{DEVICE_STATE(PJSIP/{ext})}}\" = \"INUSE\"]?skip_{idx})",
                    f" same => n,Dial(PJSIP/{ext}&PJSIP/{ext}-web,{timeout},tT)",
                    " same => n,GotoIf($[\"${DIALSTATUS}\" = \"ANSWER\"]?answered)",
                    f" same => n(skip_{idx}),NoOp(Phone {ext} busy/unavailable/no-answer, moving to next)",
                ]
            )
        lines.extend(
            [
                " same => n,Set(HUNT_ROUND=$[${HUNT_ROUND} + 1])",
                " same => n,GotoIf($[${HUNT_ROUND} <= 5]?retry_wait:all_busy)",
                " same => n(retry_wait),Wait(2)",
                " same => n,Goto(round_start)",
                " same => n(all_busy),NoOp(All operators busy after 5 rounds for " + num + ")",
                " same => n,Busy(5)",
                " same => n(answered),Return()",
                "",
            ]
        )

    return "\n".join(lines)


def write_and_reload_asterisk(
    db: Database, asterisk_dir: str = DEFAULT_ASTERISK_DIR
) -> dict[str, Any]:
    """Write pjsip.conf and extensions.conf, and reload Asterisk if installed."""
    pjsip_text = render_pjsip_conf(db)
    ext_text = render_extensions_conf(db)

    os.makedirs(asterisk_dir, exist_ok=True)
    pjsip_path = os.path.join(asterisk_dir, "pjsip.conf")
    ext_path = os.path.join(asterisk_dir, "extensions.conf")

    with open(pjsip_path, "w", encoding="utf-8") as f:
        f.write(pjsip_text)
    with open(ext_path, "w", encoding="utf-8") as f:
        f.write(ext_text)

    reloaded = False
    reload_msg = "Asterisk binary not found (config written only; local simulator active)"
    if shutil.which("asterisk"):
        try:
            subprocess.run(
                ["asterisk", "-rx", "pjsip reload"],
                check=False,
                capture_output=True,
                text=True,
                timeout=3,
            )
            subprocess.run(
                ["asterisk", "-rx", "dialplan reload"],
                check=False,
                capture_output=True,
                text=True,
                timeout=3,
            )
            reloaded = True
            reload_msg = "Asterisk PJSIP and dialplan reloaded"
        except Exception as exc:
            reload_msg = f"Asterisk reload skipped: {exc}"

    return {
        "pjsip_path": pjsip_path,
        "extensions_path": ext_path,
        "reloaded": reloaded,
        "message": reload_msg,
    }
