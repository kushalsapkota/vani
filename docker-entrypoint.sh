#!/usr/bin/env bash
# Vani container entrypoint and process supervisor (PID 1).
#
# Asterisk routes the emergency calls, so it depends on nothing else in here:
#  - web process crashes    -> only the web process restarts; calls continue
#  - config generation fails -> Asterisk starts with the last configuration that worked
#  - TLS or secret trouble  -> logged, never blocks Asterisk
#
# Subcommands: run (default) | healthcheck | selftest | renew-cert
# Anything else is executed as a command inside the image.
#
# No "set -e": as PID 1, one unexpected non-zero status must not end the phone service.
set -uo pipefail

DATA_DIR="${VANI_DATA_DIR:-/data}"
AST_ETC="${VANI_ASTERISK_DIR:-/etc/asterisk}"
AST_LOG="${VANI_ASTERISK_LOG_DIR:-/var/log/asterisk}"
SECRETS_DIR="$DATA_DIR/secrets"
TLS_DIR="$DATA_DIR/tls"
LAST_GOOD="$DATA_DIR/asterisk-last-good"
GENERATED_FILES="pjsip.conf extensions.conf"

export VANI_DB_PATH="${VANI_DB_PATH:-$DATA_DIR/vani.db}"
export VANI_ASTERISK_DIR="$AST_ETC"
export VANI_RECORDINGS_DIR="${VANI_RECORDINGS_DIR:-$DATA_DIR/recordings}"
export VANI_MODEL_DIR="${VANI_MODEL_DIR:-$DATA_DIR/models}"
export VANI_WHISPER_MODEL="${VANI_WHISPER_MODEL:-small}"
export VANI_HTTP_PORT="${VANI_HTTP_PORT:-8080}"
export VANI_HTTPS_PORT="${VANI_HTTPS_PORT:-8443}"
export VANI_ENABLE_SIP="${VANI_ENABLE_SIP:-0}"
export VANI_ENABLE_SIMULATOR="${VANI_ENABLE_SIMULATOR:-0}"

PY_BIN="${VANI_PYTHON:-/opt/vani-venv/bin/python}"
[ -x "$PY_BIN" ] || PY_BIN="python3"

log() { printf '%s [entrypoint] %s\n' "$(date '+%F %T')" "$*" >&2; }

is_root() { [ "$(id -u)" = 0 ]; }

# The web process shares Asterisk's account: it needs the same files and the control
# socket, and has no reason to be root.
as_asterisk() {
  if is_root; then
    setpriv --reuid asterisk --regid asterisk --init-groups --inh-caps=-all \
      env HOME="$DATA_DIR/home" "$@"
  else
    "$@"
  fi
}

own() { if is_root; then chown asterisk:asterisk "$@" || log "WARNING: chown failed: $*"; fi; }

random_secret() {
  "$PY_BIN" -c 'import secrets; print(secrets.token_urlsafe(24))' 2>/dev/null ||
    od -An -N24 -tx1 /dev/urandom | tr -d ' \n'
}

# stored_secret NAME: print the per-install secret, creating it on first use.
stored_secret() {
  local file="$SECRETS_DIR/$1" value
  if [ ! -s "$file" ]; then
    value="$(random_secret)"
    [ -n "$value" ] || return 1
    ( umask 077; printf '%s\n' "$value" >"$file.tmp" ) && mv -f "$file.tmp" "$file" || return 1
    own "$file"
  fi
  head -n 1 "$file"
}

prepare_dirs() {
  mkdir -p "$DATA_DIR/home" "$DATA_DIR/backups" "$SECRETS_DIR" "$TLS_DIR" "$LAST_GOOD" \
    "$VANI_RECORDINGS_DIR" "$VANI_MODEL_DIR" "$AST_ETC/keys" || log "ERROR: cannot create data directories"
  chmod 700 "$SECRETS_DIR" "$TLS_DIR" "$LAST_GOOD" "$DATA_DIR/backups" || true
  if is_root; then
    # Volumes from older releases hold root-owned files. Touch only those: a full
    # chown -R over years of recordings would delay the phone service.
    find "$DATA_DIR" "$AST_ETC" "$VANI_RECORDINGS_DIR" ! -user asterisk \
      -exec chown -h asterisk:asterisk {} + 2>/dev/null || true
  fi
  if [ -f "$VANI_DB_PATH" ]; then chmod 600 "$VANI_DB_PATH" || true; fi
}

setup_timezone() {
  export TZ="${TZ:-Asia/Kathmandu}"
  if [ ! -f "/usr/share/zoneinfo/$TZ" ]; then
    log "WARNING: unknown time zone '$TZ', using Asia/Kathmandu"
    export TZ=Asia/Kathmandu
  fi
  if is_root; then ln -sfn "/usr/share/zoneinfo/$TZ" /etc/localtime || true; fi
}

setup_secrets() {
  local conf="$AST_ETC/manager.conf" ami="${VANI_AMI_SECRET:-}"
  if [ -z "$ami" ] || [ "$ami" = "vani-ami-local" ]; then
    ami="$(stored_secret ami)" || ami=""
  elif [[ ! "$ami" =~ ^[A-Za-z0-9_.~+/=@%:,!*-]{12,128}$ ]]; then
    # ';' starts a comment in Asterisk files, and control characters would add lines.
    log "WARNING: VANI_AMI_SECRET is shorter than 12 characters or has unsupported characters; using a generated one"
    ami="$(stored_secret ami)" || ami=""
  fi
  if [ -z "$ami" ]; then
    log "ERROR: no AMI secret available; call transfer and conference will not work"
    unset VANI_AMI_SECRET
  else
    export VANI_AMI_SECRET="$ami"
    if [ -f "$conf" ]; then
      # awk reads the value from the environment, so no character in it is special.
      if ( umask 027
           awk '/^[ \t]*secret[ \t]*=/ { print "secret = " ENVIRON["VANI_AMI_SECRET"]; next } { print }' \
             "$conf" >"$conf.tmp" ) && [ -s "$conf.tmp" ]; then
        mv -f "$conf.tmp" "$conf"; own "$conf"; chmod 640 "$conf"
      else
        rm -f "$conf.tmp"; log "ERROR: could not write the AMI secret to $conf"
      fi
    fi
  fi

  case "${VANI_ADMIN_PASS:-}" in
    "" | change-me*)
      if VANI_ADMIN_PASS="$(stored_secret admin_password)"; then
        export VANI_ADMIN_PASS
        log "VANI_ADMIN_PASS is not set: using the first-login password in $SECRETS_DIR/admin_password (show it with: ./vani.sh admin-password)"
      else
        unset VANI_ADMIN_PASS
        log "ERROR: could not create an admin password"
      fi ;;
  esac
}

cert_matches_key() {
  local a b
  a="$(openssl x509 -in "$1" -noout -pubkey 2>/dev/null)" || return 1
  b="$(openssl pkey -in "$2" -pubout 2>/dev/null)" || return 1
  [ -n "$a" ] && [ "$a" = "$b" ]
}

generate_cert() {
  local name san="DNS:localhost,IP:127.0.0.1" host ip
  host="$(hostname 2>/dev/null || true)"
  [[ "$host" =~ ^[A-Za-z0-9.-]{1,63}$ ]] || host="vani-pbx"
  san="$san,DNS:$host"
  for ip in $(hostname -I 2>/dev/null || true); do
    if [[ "$ip" =~ ^[0-9]+(\.[0-9]+){3}$ ]]; then san="$san,IP:$ip"; fi
  done
  for name in ${VANI_PUBLIC_HOST//,/ }; do
    if [[ "$name" =~ ^[0-9]+(\.[0-9]+){3}$ ]]; then san="$san,IP:$name"
    elif [[ "$name" =~ ^[A-Za-z0-9.-]+$ ]]; then san="$san,DNS:$name"
    else log "WARNING: ignoring invalid VANI_PUBLIC_HOST entry"; fi
  done
  if ( umask 077
       openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days 3650 \
         -keyout "$TLS_DIR/new.key" -out "$TLS_DIR/new.crt" \
         -subj "/CN=$host" -addext "subjectAltName=$san" >/dev/null 2>&1 ) &&
     cert_matches_key "$TLS_DIR/new.crt" "$TLS_DIR/new.key"; then
    mv -f "$TLS_DIR/new.key" "$TLS_DIR/vani.key"
    mv -f "$TLS_DIR/new.crt" "$TLS_DIR/vani.crt"
    : >"$TLS_DIR/self-signed"
    own "$TLS_DIR/vani.key" "$TLS_DIR/vani.crt" "$TLS_DIR/self-signed"
    log "Created a TLS certificate for this installation ($san)"
  else
    rm -f "$TLS_DIR/new.key" "$TLS_DIR/new.crt"
    log "ERROR: could not create a TLS certificate; HTTPS and browser phones will not work"
    return 1
  fi
}

setup_tls() {
  local crt="$TLS_DIR/vani.crt" key="$TLS_DIR/vani.key"
  VANI_PUBLIC_HOST="${VANI_PUBLIC_HOST:-}"
  if [ -n "${VANI_TLS_CERT:-}" ] && [ -n "${VANI_TLS_KEY:-}" ] && [ "$VANI_TLS_CERT" != "$AST_ETC/keys/vani.crt" ]; then
    if cert_matches_key "$VANI_TLS_CERT" "$VANI_TLS_KEY"; then
      crt="$VANI_TLS_CERT"; key="$VANI_TLS_KEY"
    else
      log "ERROR: VANI_TLS_CERT and VANI_TLS_KEY are missing or do not match; using the certificate of this installation"
    fi
  fi
  if [ "$crt" = "$TLS_DIR/vani.crt" ]; then
    # Desktop phones trust this exact certificate, so an existing one is never replaced here.
    if [ ! -e "$crt" ] && [ ! -e "$key" ]; then
      generate_cert || true
    elif ! cert_matches_key "$crt" "$key"; then
      log "ERROR: $crt and vani.key are damaged or do not belong together. Restore a backup, or run ./vani.sh renew-cert (every desk must then confirm the new certificate)"
    fi
  fi
  if ! openssl x509 -in "$crt" -noout -checkend $((30 * 86400)) >/dev/null 2>&1; then
    log "WARNING: the TLS certificate is missing or expires within 30 days (self-signed: run ./vani.sh renew-cert)"
  fi
  if [ -s "$crt" ] && [ -s "$key" ]; then
    # Asterisk and the web server both read this copy.
    install -m 644 "$crt" "$AST_ETC/keys/vani.crt" && install -m 600 "$key" "$AST_ETC/keys/vani.key" ||
      log "ERROR: could not install the TLS certificate"
    own "$AST_ETC/keys/vani.crt" "$AST_ETC/keys/vani.key"
  fi
  export VANI_TLS_CERT="$AST_ETC/keys/vani.crt" VANI_TLS_KEY="$AST_ETC/keys/vani.key"
}

config_present() {
  local f
  for f in $GENERATED_FILES; do [ -s "$1/$f" ] || return 1; done
}

copy_config() { # from to; each file is replaced atomically
  local f
  for f in $GENERATED_FILES; do
    cmp -s "$1/$f" "$2/$f" && continue
    ( umask 027; cp "$1/$f" "$2/$f.tmp" ) && mv -f "$2/$f.tmp" "$2/$f" || return 1
    own "$2/$f"
  done
}

generate_config() {
  if as_asterisk timeout -k 5 60 "$PY_BIN" -c '
import os
from vani.db import Database
from vani.asterisk_gen import write_and_reload_asterisk
db = Database(os.environ["VANI_DB_PATH"])
write_and_reload_asterisk(db, os.environ["VANI_ASTERISK_DIR"])
db.close()
' && config_present "$AST_ETC"; then
    chmod 640 "$AST_ETC/pjsip.conf" "$AST_ETC/extensions.conf" || true
    copy_config "$AST_ETC" "$LAST_GOOD" || log "WARNING: could not save a copy of the phone configuration"
    return 0
  fi
  if config_present "$LAST_GOOD" && copy_config "$LAST_GOOD" "$AST_ETC"; then
    log "ERROR: could not generate the phone configuration (damaged database?). Asterisk starts with the last working configuration; recent changes may be missing"
  else
    log "ERROR: could not generate the phone configuration and no earlier copy exists. CALLS CANNOT BE ROUTED until this is fixed"
  fi
  return 1
}

run_asterisk() {
  if is_root; then exec asterisk -f -U asterisk -G asterisk; else exec asterisk -f; fi
}

run_web() {
  # If memory or CPU runs out (speech recognition is heavy), the kernel must pick this
  # process and never Asterisk.
  { echo 500 >/proc/self/oom_score_adj; } 2>/dev/null || true
  if is_root; then
    exec nice -n 5 setpriv --reuid asterisk --regid asterisk --init-groups --inh-caps=-all \
      env HOME="$DATA_DIR/home" "$PY_BIN" -m vani.server
  fi
  exec nice -n 5 "$PY_BIN" -m vani.server
}

# supervise NAME GRACE COMMAND: restart COMMAND for ever, until this subshell gets TERM.
supervise() {
  local name="$1" grace="$2" started rc delay=1 max="${VANI_RESTART_MAX_DELAY:-15}" killer=""
  shift 2
  stopping=0 child=""
  on_term() {
    stopping=1
    [ -n "$child" ] && kill -TERM "$child" 2>/dev/null
    return 0
  }
  trap on_term TERM
  while [ "$stopping" = 0 ]; do
    started=$SECONDS
    "$@" &
    child=$!
    [ "$stopping" = 1 ] && kill -TERM "$child" 2>/dev/null
    while :; do
      wait "$child"; rc=$?
      kill -0 "$child" 2>/dev/null || break
      if [ "$stopping" = 1 ] && [ -z "$killer" ]; then
        ( trap - TERM; sleep "$grace"; kill -KILL "$child" 2>/dev/null ) &
        killer=$!
      fi
    done
    child=""
    [ -n "$killer" ] && kill "$killer" 2>/dev/null
    [ "$stopping" = 1 ] && break
    [ $((SECONDS - started)) -ge 60 ] && delay=1
    log "$name stopped unexpectedly (status $rc); restarting in ${delay}s"
    sleep "$delay" &
    child=$!
    wait "$child"
    child=""
    delay=$((delay * 2))
    [ "$delay" -gt "$max" ] && delay=$max
  done
  log "$name stopped"
}

rotate_asterisk_logs() {
  local f limit="${VANI_ASTERISK_LOG_MAX_BYTES:-20971520}" big=0
  for f in "$AST_LOG"/messages "$AST_LOG"/messages.log "$AST_LOG"/security "$AST_LOG"/security.log "$AST_LOG"/full; do
    if [ -f "$f" ] && [ "$(stat -c %s "$f" 2>/dev/null || echo 0)" -gt "$limit" ]; then big=1; fi
  done
  if [ "$big" = 1 ]; then timeout 10 asterisk -rx "logger rotate" >/dev/null 2>&1 || true; fi
  # Keep the five newest rotated files of each log.
  for f in messages security full; do
    find "$AST_LOG" -maxdepth 1 -type f \( -name "$f.[0-9]*" -o -name "$f.log.[0-9]*" \) -printf '%T@ %p\n' 2>/dev/null |
      sort -rn | tail -n +6 | cut -d' ' -f2- | while IFS= read -r old; do rm -f -- "$old"; done
  done
}

number() { if [[ "${1:-}" =~ ^[0-9]{1,6}$ ]]; then echo $((10#$1)); else echo "$2"; fi; }

# once_a_day NAME HOUR COMMAND: runs COMMAND once per day from HOUR on; after a failure it
# is tried again an hour later.
once_a_day() {
  local name="$1" hour="$2" stamp="$DATA_DIR/.state/$1" today
  shift 2
  today="$(date +%F)"
  [ $((10#$(date +%H))) -ge "$hour" ] || return 0
  [ "$(cat "$stamp.done" 2>/dev/null)" != "$today" ] || return 0
  [ -z "$(find "$stamp.tried" -mmin -60 2>/dev/null)" ] || return 0
  mkdir -p "$DATA_DIR/.state" && : >"$stamp.tried" || return 0
  if "$@"; then echo "$today" >"$stamp.done"; rm -f "$stamp.tried"
  else log "ERROR: $name failed; next attempt in one hour"; fi
}

# Database only: recordings would fill the disk. This protects against a damaged database,
# not against a lost disk.
nightly_backup() {
  local dir="${VANI_BACKUP_DIR:-$DATA_DIR/backups}" free need
  need="$(number "${VANI_NIGHTLY_MIN_FREE_MB:-}" 1024)"
  free="$(df -Pm "$dir" 2>/dev/null | awk 'NR == 2 { print $4 }')"
  if [ "${free:-0}" -lt "$need" ]; then
    log "WARNING: backup skipped, only ${free:-0} MB of disk space free (needs $need MB)"
    return 1
  fi
  as_asterisk env -u VANI_RECORDINGS_DIR nice -n 10 "$PY_BIN" -m vani.maintenance backup \
    --db "$VANI_DB_PATH" --dest "$dir" --keep "$NIGHTLY_KEEP" >/dev/null
}

recording_retention() {
  as_asterisk nice -n 10 "$PY_BIN" -m vani.maintenance retention --db "$VANI_DB_PATH" \
    --recordings "$VANI_RECORDINGS_DIR" --days "$RETENTION_DAYS" --apply >&2
}

daily_jobs() {
  local hour
  hour="$(number "${VANI_NIGHTLY_HOUR:-}" 2)"
  [ "$hour" -le 23 ] || hour=2
  NIGHTLY_KEEP="$(number "${VANI_NIGHTLY_KEEP:-}" 7)"
  [ "$NIGHTLY_KEEP" -ge 1 ] || NIGHTLY_KEEP=7
  RETENTION_DAYS="$(number "${VANI_RECORDING_RETENTION_DAYS:-}" 0)"
  if [ "${VANI_NIGHTLY_BACKUP:-1}" != 0 ]; then once_a_day nightly-backup "$hour" nightly_backup; fi
  if [ "$RETENTION_DAYS" -gt 0 ]; then once_a_day recording-retention "$hour" recording_retention; fi
}

housekeeping() {
  trap 'exit 0' TERM
  while :; do
    sleep "${VANI_HOUSEKEEPING_SEC:-60}" & wait $!
    # Desks added in the dashboard must survive a later database failure as well.
    if config_present "$AST_ETC"; then copy_config "$AST_ETC" "$LAST_GOOD" || true; fi
    rotate_asterisk_logs
    daily_jobs
  done
}

find_gpu_libs() {
  local dirs
  dirs="$("$PY_BIN" -c "import glob; print(':'.join(glob.glob('/opt/vani-venv/lib/python*/site-packages/nvidia/*/lib')))" 2>/dev/null || true)"
  if [ -n "$dirs" ]; then export LD_LIBRARY_PATH="$dirs${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"; fi
}

run_all() {
  umask 027
  setup_timezone
  prepare_dirs
  setup_secrets
  setup_tls
  find_gpu_libs
  generate_config || true
  if [[ ! "${VANI_RECORDING_RETENTION_DAYS:-0}" =~ ^[0-9]{1,6}$ ]]; then
    log "WARNING: VANI_RECORDING_RETENTION_DAYS is not a number of days; all recordings are kept"
  fi

  local ast web house stop=0
  supervise "Asterisk" 10 run_asterisk &
  ast=$!
  supervise "Web dashboard" 5 run_web &
  web=$!
  housekeeping &
  house=$!
  trap 'stop=1' TERM INT
  log "Vani started (time zone $TZ)"

  # Supervisors never return by themselves. If one does, let Docker restart everything.
  while [ "$stop" = 0 ]; do
    wait -n "$ast" "$web"
    if ! kill -0 "$ast" 2>/dev/null || ! kill -0 "$web" 2>/dev/null; then break; fi
  done
  log "Shutting down"
  kill -TERM "$web" "$house" 2>/dev/null
  while kill -0 "$web" 2>/dev/null; do wait "$web"; done
  kill -TERM "$ast" 2>/dev/null
  while kill -0 "$ast" 2>/dev/null; do wait "$ast"; done
  [ "$stop" = 1 ] && exit 0
  exit 1
}

healthcheck() {
  local rc=0 body host="${VANI_HOST:-0.0.0.0}"
  case "$host" in 0.0.0.0 | "" | ::) host=127.0.0.1 ;; esac
  if ! timeout 4 asterisk -rx "core show uptime" >/dev/null 2>&1; then
    echo "Asterisk is not responding: CALLS ARE NOT BEING ROUTED"; rc=1
  fi
  # "degraded" (for example low disk space) is a warning, not a reason to be unhealthy.
  body="$(curl -sS --max-time 4 "http://$host:$VANI_HTTP_PORT/health" 2>&1)" || {
    echo "Web dashboard is not answering (Asterisk routes calls independently): $body"; return 1; }
  printf '%s\n' "$body"
  if [[ "$body" =~ \"status\":\ *\"down\" ]]; then rc=1; fi
  return $rc
}

# Checks a new image without touching live data: imports the server and renders a config.
selftest() {
  local dir rc=0
  dir="$(mktemp -d)" || return 1
  VANI_DB_PATH="$dir/vani.db" VANI_ASTERISK_DIR="$dir/asterisk" VANI_RECORDINGS_DIR="$dir/recordings" \
    "$PY_BIN" -c '
import os
import vani.server
from vani.db import Database
from vani.asterisk_gen import render_extensions_conf, render_pjsip_conf
db = Database(os.environ["VANI_DB_PATH"])
assert "exten => 100," in render_extensions_conf(db), "no route for 100"
assert "type=endpoint" in render_pjsip_conf(db), "no phones"
db.close()
' || rc=1
  command -v asterisk >/dev/null && command -v openssl >/dev/null && command -v curl >/dev/null || rc=1
  rm -rf "$dir"
  if [ "$rc" = 0 ]; then echo "Self-test passed"; else echo "Self-test FAILED"; fi
  return $rc
}

case "${1:-run}" in
  run) run_all ;;
  healthcheck) healthcheck ;;
  selftest) selftest ;;
  renew-cert)
    umask 027; VANI_PUBLIC_HOST="${VANI_PUBLIC_HOST:-}"
    if [ -s "$TLS_DIR/vani.crt" ] && [ ! -e "$TLS_DIR/self-signed" ]; then
      echo "The installed certificate was not created by Vani; replace $TLS_DIR/vani.crt and vani.key yourself."; exit 1
    fi
    mkdir -p "$TLS_DIR" && generate_cert ;;
  *) exec "$@" ;;
esac
