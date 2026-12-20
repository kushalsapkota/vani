#!/usr/bin/env bash
set -euo pipefail

mkdir -p /data/recordings /data/models /etc/asterisk
chown -R asterisk:asterisk /data/recordings /data/models

# Sync AMI secret if provided via environment
if [ -n "${VANI_AMI_SECRET:-}" ] && [ -f /etc/asterisk/manager.conf ]; then
  sed -i "s/^secret = .*/secret = ${VANI_AMI_SECRET}/" /etc/asterisk/manager.conf
fi

PY_BIN="/opt/vani-venv/bin/python"
if [ ! -x "$PY_BIN" ]; then
  PY_BIN="python3"
else
  NV_LIBS="$($PY_BIN -c "import os, glob; pkgs = glob.glob('/opt/vani-venv/lib/python*/site-packages/nvidia/*/lib'); print(':'.join(pkgs))" 2>/dev/null || true)"
  if [ -n "$NV_LIBS" ]; then
    export LD_LIBRARY_PATH="${NV_LIBS}${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  fi
fi

# Generate initial pjsip.conf and extensions.conf from Vani DB before starting Asterisk
"$PY_BIN" -c "
from vani.db import Database
from vani.asterisk_gen import write_and_reload_asterisk
db = Database('/data/vani.db')
write_and_reload_asterisk(db, '/etc/asterisk')
db.close()
"

# Start Asterisk in the background
asterisk -f -U asterisk -G asterisk &
AST_PID=$!

# Start Vani Web UI & Control Plane (Asterisk handles SIP :5060)
export VANI_DB_PATH="/data/vani.db"
export VANI_ASTERISK_DIR="/etc/asterisk"
export VANI_RECORDINGS_DIR="${VANI_RECORDINGS_DIR:-/data/recordings}"
export VANI_MODEL_DIR="${VANI_MODEL_DIR:-/data/models}"
export VANI_WHISPER_MODEL="${VANI_WHISPER_MODEL:-small}"
export VANI_HTTP_PORT="${VANI_HTTP_PORT:-8080}"
export VANI_ENABLE_SIP="${VANI_ENABLE_SIP:-0}"

"$PY_BIN" -m vani.server &
VANI_PID=$!

trap 'kill -TERM $VANI_PID $AST_PID 2>/dev/null || true' SIGTERM SIGINT
wait -n $AST_PID $VANI_PID
