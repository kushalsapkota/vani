#!/usr/bin/env bash
# Vani control script. Run without arguments for the list of commands.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SELF="$ROOT_DIR/$(basename "${BASH_SOURCE[0]}")"
cd "$ROOT_DIR"

IMAGE="vani-pbx"
CONTAINER="vani-pbx"
VOLUME="vani_data"
LOCAL_DIR="${VANI_LOCAL_DIR:-$ROOT_DIR/.vani_local}"
BACKUP_DIR="${VANI_HOST_BACKUP_DIR:-$ROOT_DIR/backups}"
ENV_FILE="${VANI_ENV_FILE:-$ROOT_DIR/.env}"
PID_FILE="$LOCAL_DIR/vani.pid"
LOG_FILE="$LOCAL_DIR/vani.log"
START_TIMEOUT="${VANI_START_TIMEOUT:-90}"
FORCE=0

die() { echo "ERROR: $*" >&2; exit 1; }
warn() { echo "WARNING: $*" >&2; }

# env_value NAME DEFAULT: read one setting from .env without executing the file.
env_value() {
  local v=""
  if [ -r "$ENV_FILE" ]; then v="$(sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1)"; fi
  printf '%s\n' "${v:-$2}"
}

# ── Local mode ──────────────────────────────────────────────────────────────

local_env() {
  umask 077 # the database and generated configuration contain SIP passwords
  mkdir -p "$LOCAL_DIR"
  export TZ="${TZ:-Asia/Kathmandu}"
  export VANI_DB_PATH="${VANI_DB_PATH:-$LOCAL_DIR/vani.db}"
  export VANI_ASTERISK_DIR="${VANI_ASTERISK_DIR:-$LOCAL_DIR/asterisk}"
  export VANI_RECORDINGS_DIR="${VANI_RECORDINGS_DIR:-$LOCAL_DIR/recordings}"
  export VANI_HTTP_PORT="${VANI_HTTP_PORT:-8080}"
  export VANI_SIP_PORT="${VANI_SIP_PORT:-5062}"
  export VANI_ENABLE_SIP="${VANI_ENABLE_SIP:-1}"
  export VANI_ENABLE_SIMULATOR="${VANI_ENABLE_SIMULATOR:-1}"
}

# Prints the PID only if it is really a Vani server: PIDs are reused after a reboot.
local_pid() {
  local pid
  [ -f "$PID_FILE" ] || return 1
  pid="$(head -n 1 "$PID_FILE")"
  [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null || return 1
  tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | grep -q 'vani\.server' || return 1
  printf '%s\n' "$pid"
}

local_start() {
  local pid
  if pid="$(local_pid)"; then
    echo "Vani Local Mode is already running (PID $pid)."
    return 0
  fi
  local_env
  if [ -f "$LOG_FILE" ]; then mv -f "$LOG_FILE" "$LOG_FILE.1"; fi
  nohup python3 -m vani.server >"$LOG_FILE" 2>&1 </dev/null &
  pid=$!
  echo "$pid" >"$PID_FILE"
  for _ in $(seq 1 40); do
    if ! kill -0 "$pid" 2>/dev/null; then break; fi
    if grep -q 'running on http' "$LOG_FILE" 2>/dev/null || local_answers; then
      echo "Vani started in Local Mode (PID $pid) | Web UI: http://localhost:${VANI_HTTP_PORT} | SIP UDP: ${VANI_SIP_PORT}"
      return 0
    fi
    sleep 0.25
  done
  if kill -0 "$pid" 2>/dev/null; then
    warn "Vani is running (PID $pid) but does not answer yet. Check $LOG_FILE"
    return 0
  fi
  rm -f "$PID_FILE"
  tail -n 15 "$LOG_FILE" >&2 || true
  die "Vani Local Mode did not start. Full log: $LOG_FILE"
}

local_answers() {
  python3 -c 'import sys, urllib.request, urllib.error
try: urllib.request.urlopen(sys.argv[1], timeout=2)
except urllib.error.HTTPError: pass
except Exception: sys.exit(1)' "http://127.0.0.1:${VANI_HTTP_PORT}/health" 2>/dev/null
}

local_stop() {
  local pid
  if ! pid="$(local_pid)"; then
    rm -f "$PID_FILE"
    echo "Vani Local Mode is not running."
    return 0
  fi
  kill "$pid" 2>/dev/null || true
  for _ in $(seq 1 25); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.2
  done
  kill -9 "$pid" 2>/dev/null || true
  rm -f "$PID_FILE"
  echo "Vani Local Mode stopped."
}

# ── Docker mode ─────────────────────────────────────────────────────────────

need_docker() {
  command -v docker >/dev/null 2>&1 || die "Docker is not installed."
  docker info >/dev/null 2>&1 || die "Cannot reach Docker. Is it running, and may this user use it?"
}

docker_running() {
  command -v docker >/dev/null 2>&1 &&
    [ -n "$(docker ps --filter "name=^/$CONTAINER\$" --filter 'status=running' -q 2>/dev/null || true)" ]
}
container_exists() { docker container inspect "$1" >/dev/null 2>&1; }
image_id() { docker image inspect -f '{{.Id}}' "$1" 2>/dev/null; }

# Asterisk is asked directly and not through docker-entrypoint.sh: the entrypoint of
# images from before this version would start a second copy of everything.
guard_calls() {
  local n
  docker_running || return 0
  n="$(docker exec "$CONTAINER" timeout 5 asterisk -rx 'core show channels count' 2>/dev/null |
    sed -n 's/^\([0-9][0-9]*\) active call.*/\1/p' | head -n 1)" || n=""
  if [ -z "$n" ]; then warn "Could not ask Asterisk about active calls."; return 0; fi
  [ "$n" = 0 ] && return 0
  if [ "$FORCE" = 1 ]; then warn "Disconnecting $n active call(s) (--force)."; return 0; fi
  die "$n call(s) in progress would be cut off. Try again later, or add --force."
}

check_volume() {
  local other
  docker volume inspect "$VOLUME" >/dev/null 2>&1 && return 0
  other="$(docker volume ls -q 2>/dev/null | grep "_$VOLUME\$" | head -n 1)" || other=""
  if [ -n "$other" ]; then
    die "Data from an earlier 'docker compose' start is in volume '$other', but Vani uses '$VOLUME'.
Stop the old container, then copy the data and try again:
  docker run --rm -v $other:/from:ro -v $VOLUME:/to --entrypoint cp $IMAGE:latest -a /from/. /to/"
  fi
  docker volume create "$VOLUME" >/dev/null
}

run_container() { # extra docker arguments...
  local env_arg=()
  if [ -f "$ENV_FILE" ]; then env_arg=(--env-file "$ENV_FILE"); fi
  # No CPU limit: it would also slow down Asterisk. The entrypoint gives speech
  # recognition a lower priority and makes it the first victim when memory runs out.
  docker run -d \
    --name "$CONTAINER" \
    --restart unless-stopped \
    --network host \
    --stop-timeout 30 \
    --memory "$(env_value VANI_MEMORY_LIMIT 4g)" \
    --pids-limit 2048 \
    --ulimit nofile=65536:65536 \
    --oom-score-adj=-500 \
    --security-opt no-new-privileges \
    --log-opt max-size=10m \
    --log-opt max-file=5 \
    "${env_arg[@]}" \
    "$@" \
    -v "$VOLUME:/data" \
    -v "$ROOT_DIR/desktop-app/dist:/app/desktop-app/dist:ro" \
    "$IMAGE:latest" >/dev/null
}

# Replaces the running container. If the new one cannot be created, the old one returns.
start_container() {
  local gpu=() old="$CONTAINER-old"
  image_id "$IMAGE:latest" >/dev/null || die "There is no image yet. Run: ./vani.sh docker-build"
  check_volume
  guard_calls
  mkdir -p "$ROOT_DIR/desktop-app/dist"
  if docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -q '"nvidia"'; then
    gpu=(--gpus all)
    [ -n "$(env_value VANI_WHISPER_DEVICE "")" ] || gpu+=(-e VANI_WHISPER_DEVICE=cuda)
    [ -n "$(env_value VANI_WHISPER_MODEL "")" ] || gpu+=(-e VANI_WHISPER_MODEL=Dragneel/whisper-medium-nepali-openslr-ct2)
  fi
  if container_exists "$CONTAINER"; then
    if container_exists "$old"; then docker rm -f "$old" >/dev/null; fi
    docker stop -t 30 "$CONTAINER" >/dev/null || true
    docker rename "$CONTAINER" "$old"
  fi
  if [ "${#gpu[@]}" -gt 0 ]; then
    if run_container "${gpu[@]}"; then
      echo "NVIDIA GPU enabled for speech recognition."
      container_exists "$old" && docker rm "$old" >/dev/null
      return 0
    fi
    warn "Could not start with the GPU. Starting without it."
    docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  fi
  if run_container; then
    if container_exists "$old"; then docker rm "$old" >/dev/null; fi
    return 0
  fi
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  if container_exists "$old"; then
    docker rename "$old" "$CONTAINER"
    docker start "$CONTAINER" >/dev/null || true
    die "The new container could not be created. The previous one was started again."
  fi
  die "The container could not be created."
}

wait_ready() {
  local port deadline=$((SECONDS + START_TIMEOUT)) body
  port="$(env_value VANI_HTTP_PORT 8080)"
  while [ "$SECONDS" -lt "$deadline" ]; do
    if docker exec "$CONTAINER" timeout 5 asterisk -rx 'core show uptime' >/dev/null 2>&1 &&
      body="$(docker exec "$CONTAINER" curl -sS --max-time 4 "http://127.0.0.1:$port/health" 2>/dev/null)" &&
      ! [[ "$body" =~ \"status\":\ *\"down\" ]]; then
      return 0
    fi
    sleep "${VANI_POLL_SEC:-2}"
  done
  return 1
}

show_addresses() {
  local ip
  ip="$(hostname -I 2>/dev/null | awk '{print $1}')" || ip=""
  ip="${ip:-localhost}"
  echo "  Dashboard:      http://$ip:$(env_value VANI_HTTP_PORT 8080)"
  echo "  Browser phone:  https://$ip:$(env_value VANI_HTTPS_PORT 8443)/phone"
  echo "  SIP phones:     $ip:5060 (UDP/TCP)"
}

docker_up() {
  need_docker
  start_container
  if wait_ready; then
    echo "Vani is running (Asterisk and dashboard both answer)."
    show_addresses
  else
    docker logs --tail 30 "$CONTAINER" >&2 || true
    die "Vani was started but is not ready after ${START_TIMEOUT}s. See: ./vani.sh docker-logs"
  fi
}

upgrade() {
  need_docker
  local had_image=0 name
  if image_id "$IMAGE:latest" >/dev/null; then had_image=1; fi
  echo "1/4 Building the new version (the running system is not touched)..."
  docker build -t "$IMAGE:candidate" "$ROOT_DIR"
  echo "2/4 Testing the new version..."
  docker run --rm --network none "$IMAGE:candidate" selftest || die "The new version failed its self-test. Nothing was changed."
  guard_calls
  if [ "$had_image" = 0 ]; then
    docker tag "$IMAGE:candidate" "$IMAGE:latest"
    docker_up
    return 0
  fi
  echo "3/4 Backing up..."
  if docker volume inspect "$VOLUME" >/dev/null 2>&1; then
    MODE=docker TOOL_IMAGE="$IMAGE:candidate" backup --no-recordings || die "The backup failed. Nothing was changed."
    name="$LAST_BACKUP"
  fi
  if [ "$(image_id "$IMAGE:latest")" != "$(image_id "$IMAGE:candidate")" ]; then
    docker tag "$IMAGE:latest" "$IMAGE:previous"
  fi
  echo "4/4 Switching to the new version..."
  docker tag "$IMAGE:candidate" "$IMAGE:latest"
  if ( start_container ) && wait_ready; then
    echo "Upgrade finished. To go back: ./vani.sh rollback"
    show_addresses
    return 0
  fi
  docker logs --tail 30 "$CONTAINER" >&2 || true
  warn "The new version is not working. Returning to the previous one."
  image_id "$IMAGE:previous" >/dev/null || die "There is no previous version to return to."
  docker tag "$IMAGE:previous" "$IMAGE:latest"
  FORCE=1
  start_container
  wait_ready || die "The previous version does not answer either. Database backup: ${name:-none}"
  die "Upgrade failed; the previous version is running again. Database backup from before: ${name:-none}"
}

rollback() {
  need_docker
  image_id "$IMAGE:previous" >/dev/null || die "There is no previous version. It exists after the first upgrade."
  guard_calls
  docker tag "$IMAGE:latest" "$IMAGE:rolled-back"
  docker tag "$IMAGE:previous" "$IMAGE:latest"
  docker tag "$IMAGE:rolled-back" "$IMAGE:previous"
  docker rmi "$IMAGE:rolled-back" >/dev/null 2>&1 || true
  docker_up
  echo "Running the previous version. The data was kept; run rollback again to undo."
  echo "If this version cannot read the data: ./vani.sh restore <backup made by the upgrade>"
}

# ── Backup and restore ──────────────────────────────────────────────────────
# The same scripts run inside the image (Docker) or on this computer (local mode).
# Data directory layout in both cases: vani.db recordings/ secrets/ tls/ internal.token
#
# A backup file is a tar with data.tar.gz (database and recordings, written and checked by
# vani.maintenance) and beside it the certificate and secrets of the installation. The
# database backups that vani.maintenance makes by itself (nightly, dashboard) work as well.

# Writes the backup to standard output; every message goes to standard error.
BACKUP_SCRIPT='
set -euo pipefail
umask 077
data=$1 py=$2 with_recordings=$3
work=$(mktemp -d "$data/.backup-XXXXXX")
trap "rm -rf \"$work\"" EXIT
rec=${VANI_RECORDINGS_DIR:-$data/recordings}
unset VANI_RECORDINGS_DIR
args=()
if [ "$with_recordings" = 1 ]; then args=(--recordings "$rec"); fi
"$py" -m vani.maintenance backup --db "$data/vani.db" "${args[@]}" --out "$work/data.tar.gz" >&2
items=()
for i in secrets tls internal.token; do if [ -e "$data/$i" ]; then items+=("$i"); fi; done
if [ "${#items[@]}" -gt 0 ]; then items=(-C "$data" "${items[@]}"); fi
tar -cf - -C "$work" data.tar.gz "${items[@]}"
'

# Reads a backup from standard input. "verify" checks all of it and changes nothing;
# "restore" lets vani.maintenance replace the data, then puts the certificate back.
RESTORE_SCRIPT='
set -euo pipefail
umask 077
data=$1 py=$2 action=$3
mkdir -p "$data"
work=$(mktemp -d "$data/.restore-XXXXXX")
trap "rm -rf \"$work\"" EXIT
cat >"$work/in"
names=$(tar -tf "$work/in")
mkdir "$work/x"
if grep -qx "data.tar.gz" <<<"$names"; then
  tar -xf "$work/in" -C "$work/x" --no-same-owner
  rm "$work/in"
  if [ -n "$(find "$work/x" ! -type f ! -type d -print -quit)" ]; then
    echo "The backup contains links or special files; refusing it." >&2; exit 1
  fi
else
  mv "$work/in" "$work/x/data.tar.gz"
fi
"$py" -m vani.maintenance verify "$work/x/data.tar.gz" >&2
if [ -e "$work/x/tls/vani.crt" ] && [ ! -s "$work/x/tls/vani.key" ]; then
  echo "The certificate in this backup has no key." >&2; exit 1
fi
[ "$action" = restore ] || exit 0
"$py" -m vani.maintenance restore "$work/x/data.tar.gz" --db "$data/vani.db" \
  --recordings "${VANI_RECORDINGS_DIR:-$data/recordings}" >&2
suffix=.before-restore-$(date +%Y%m%d-%H%M%S)
for i in secrets tls internal.token; do
  if [ -e "$work/x/$i" ]; then
    if [ -e "$data/$i" ]; then mv "$data/$i" "$data/$i$suffix"; fi
    mv "$work/x/$i" "$data/$i"
  fi
done
sync
'

LIST_SCRIPT='cd "${VANI_BACKUP_DIR:-$1/backups}" 2>/dev/null && ls -lt vani-*.tar.gz 2>/dev/null || echo "None."'
FETCH_SCRIPT='exec cat "${VANI_BACKUP_DIR:-$1/backups}/$3"'

pick_mode() {
  [ -z "${MODE:-}" ] || return 0
  if command -v docker >/dev/null 2>&1 && docker volume inspect "$VOLUME" >/dev/null 2>&1; then
    MODE=docker
  else
    MODE=local
  fi
}

# data_tool SCRIPT DATA_DIR [ARGS]: DATA_DIR is a scratch directory, or "" for the real data.
data_tool() {
  local script="$1" dir="$2"
  shift 2
  if [ "$MODE" = docker ]; then
    local mount=(-v "$VOLUME:/data")
    if [ -n "$dir" ]; then mount=(--tmpfs /data); fi
    docker run --rm -i --network none "${mount[@]}" -w /app --entrypoint bash \
      "${TOOL_IMAGE:-$IMAGE:latest}" -c "$script" vani-data /data /opt/vani-venv/bin/python "$@"
  else
    bash -c "$script" vani-data "${dir:-$LOCAL_DIR}" python3 "$@"
  fi
}

LAST_BACKUP=""
backup() {
  local recordings=1 out suffix=""
  if [ "${1:-}" = --no-recordings ]; then recordings=0; suffix="-no-recordings"; fi
  pick_mode
  umask 077
  mkdir -p "$BACKUP_DIR"
  out="$BACKUP_DIR/vani-backup-$(date +%Y%m%d-%H%M%S)$suffix.tar"
  if ! data_tool "$BACKUP_SCRIPT" "" "$recordings" >"$out.partial"; then
    rm -f "$out.partial"
    echo "ERROR: the backup failed; no file was written." >&2
    return 1
  fi
  if ! verify_backup "$out.partial"; then
    rm -f "$out.partial"
    echo "ERROR: the backup did not pass its check; it was discarded." >&2
    return 1
  fi
  mv "$out.partial" "$out"
  LAST_BACKUP="$out"
  echo "Backup saved and checked ($MODE mode): $out"
  local sync_dest
  sync_dest="$(env_value VANI_BACKUP_SYNC_DEST "")"
  if [ -n "$sync_dest" ]; then
    sync_backup_file "$out" "$sync_dest" || warn "Off-box backup sync to $sync_dest failed."
  else
    echo "It contains passwords, the certificate key and call recordings. Copy it to another"
    echo "computer: a backup on this disk is lost together with the disk."
  fi
}

sync_backup_file() {
  local src="$1" dest="$2"
  [ -n "$dest" ] || die "Set VANI_BACKUP_SYNC_DEST in $ENV_FILE (e.g. backup@192.168.1.10:/backups/vani/)."
  if command -v rsync >/dev/null 2>&1; then
    rsync -az "$src" "$dest"
  else
    scp "$src" "$dest"
  fi
  echo "Synced backup to $dest"
}

backup_sync() {
  local dest latest
  dest="$(env_value VANI_BACKUP_SYNC_DEST "")"
  [ -n "$dest" ] || die "Set VANI_BACKUP_SYNC_DEST in $ENV_FILE (e.g. backup@192.168.1.10:/backups/vani/)."
  [ -d "$BACKUP_DIR" ] || die "No backups directory at $BACKUP_DIR. Run ./vani.sh backup first."
  if command -v rsync >/dev/null 2>&1; then
    rsync -az "$BACKUP_DIR/" "$dest"
  else
    latest="$(ls -1t "$BACKUP_DIR"/vani-backup-*.tar 2>/dev/null | head -n 1 || true)"
    [ -n "$latest" ] || die "No backup files found in $BACKUP_DIR."
    scp "$latest" "$dest"
  fi
  echo "Synced backups to $dest"
}

# Checks in an empty scratch directory; the real data is not touched.
verify_backup() {
  local tmp rc=0
  tmp="$(mktemp -d "${TMPDIR:-/var/tmp}/vani-verify-XXXXXX")" || return 1
  data_tool "$RESTORE_SCRIPT" "$tmp" verify <"$1" || rc=1
  rm -rf "$tmp"
  return $rc
}

# Sets FILE_PATH. A name shown by "backups" is first copied out of the data directory.
find_backup() {
  FILE_PATH="$1"
  [ ! -f "$1" ] || return 0
  [[ "$1" =~ ^vani-[0-9a-f-]+\.tar\.gz$ ]] || die "Backup file not found: $1"
  umask 077
  mkdir -p "$BACKUP_DIR"
  FILE_PATH="$BACKUP_DIR/$1"
  [ ! -f "$FILE_PATH" ] || return 0
  if ! data_tool "$FETCH_SCRIPT" "" "$1" >"$FILE_PATH.partial"; then
    rm -f "$FILE_PATH.partial"
    die "Backup file not found: $1"
  fi
  mv "$FILE_PATH.partial" "$FILE_PATH"
}

restart_after_restore() {
  trap - EXIT INT TERM
  if [ "$MODE" = docker ]; then
    docker start "$CONTAINER" >/dev/null && wait_ready ||
      { echo "ERROR: Vani does not answer after the restore. See: ./vani.sh docker-logs" >&2; return 1; }
  else
    ( local_start )
  fi
}

restore() {
  local file="$1" answer rc=0
  echo "Checking the backup ($MODE mode)..."
  verify_backup "$file" || die "This backup cannot be restored. Nothing was changed."
  if [ "$MODE" = docker ]; then need_docker; guard_calls; fi
  if [ "$YES" != 1 ]; then
    echo "This replaces extensions, passwords, incidents, call logs and (if the backup has them)"
    echo "recordings with those in $(basename "$file"). Emergency calls are NOT answered during the"
    echo "restore. The present data is kept beside it as *.before-restore-*."
    read -r -p "Type RESTORE to continue: " answer || answer=""
    [ "$answer" = RESTORE ] || die "Cancelled. Nothing was changed."
  fi
  # Vani and Asterisk both stop, and start again whatever happens to the restore.
  if [ "$MODE" = docker ] && docker_running; then
    guard_calls
    trap 'restart_after_restore || true' EXIT
    trap 'exit 130' INT TERM
    docker stop -t 30 "$CONTAINER" >/dev/null
  elif [ "$MODE" = local ] && local_pid >/dev/null; then
    trap 'restart_after_restore || true' EXIT
    trap 'exit 130' INT TERM
    local_stop
  else
    restart_after_restore() { :; }
  fi
  data_tool "$RESTORE_SCRIPT" "" restore <"$file" || rc=1
  restart_after_restore || rc=1
  [ "$rc" = 0 ] || die "The restore did not finish correctly; see the messages above. Earlier data is kept as *.before-restore-*."
  echo "Restore finished."
}

# ── Commands ────────────────────────────────────────────────────────────────

usage() {
  cat <<EOF
Vani - Nepal Police & Emergency Services SIP PBX

Usage: ./vani.sh <command>

Production (Docker)
  docker-build     Build the image (the running container is not changed)
  docker-up        Start or restart Vani; refuses while calls are active (--force)
  docker-down      Stop Vani; the data is kept (--force)
  docker-logs      Follow the log
  upgrade          Build, test, back up and switch; returns to the old version on failure.
                   Get the new files first (for example: git pull). (--force)
  rollback         Go back to the version before the last upgrade (--force)
  admin-password   Show the generated first-login password
  cert             Show the certificate fingerprint and expiry, to compare on each desk
  renew-cert       Create a new self-signed TLS certificate (then: docker-up).
                   Every desktop phone must then confirm the new fingerprint.

Lost administrator password
  Write a new VANI_ADMIN_PASS=... into .env and run ./vani.sh docker-up. This resets that
  account and signs it out everywhere; other accounts are not changed.

Data (Docker if its data volume exists, otherwise local; or add --docker / --local)
  backup           Save database, recordings, certificate and secrets to backups/
                   (--no-recordings: much smaller)
  backup-sync      Copy backups/ to VANI_BACKUP_SYNC_DEST (rsync or scp)
  backups          List the automatic nightly backups (database only)
  verify FILE      Check a backup without touching the real data
  restore FILE     Replace the data with a backup; FILE may be a name from "backups".
                   Vani and Asterisk stop meanwhile. (--yes: do not ask)

  BACKUPS ON THE SAME DISK DO NOT PROTECT AGAINST A DISK FAILURE. The nightly backups and
  backups/ are both on this computer. Copy backups to another computer regularly, and
  keep them private: they contain passwords.

  Settings in .env: VANI_NIGHTLY_BACKUP, VANI_NIGHTLY_HOUR, VANI_NIGHTLY_KEEP, and
  VANI_RECORDING_RETENTION_DAYS (deletes old recordings; off unless set).

Local test mode (no real phone calls)
  local            Run in this terminal (Web UI :8080, SIP UDP :5062)
  local-start      Run in the background
  local-stop       Stop the background server
  toggle           Start Vani if stopped, stop it if running
  status           Show whether Vani is running
  test             Run the automated tests
EOF
}

cmd="${1:-help}"
[ $# -gt 0 ] && shift
YES=0 PAUSE=0 FILE="" RECORDINGS_ARG=""
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    --yes) YES=1 ;;
    --pause) PAUSE=1 ;;
    --local) MODE=local ;;
    --docker) MODE=docker ;;
    --no-recordings) RECORDINGS_ARG="$arg" ;;
    -*) die "Unknown option: $arg" ;;
    *) FILE="$arg" ;;
  esac
done

case "$cmd" in
  local)
    if pid="$(local_pid)"; then die "Vani Local Mode is already running (PID $pid)."; fi
    local_env
    echo "Starting Vani in Local Mode (Web UI: http://localhost:$VANI_HTTP_PORT | SIP UDP: $VANI_SIP_PORT)"
    echo $$ >"$PID_FILE" # exec keeps this PID, so status and toggle can find it
    exec python3 -m vani.server
    ;;
  local-start) local_start ;;
  local-stop) local_stop ;;
  status)
    if docker_running; then
      echo "Vani is RUNNING (Docker container: $CONTAINER) | http://localhost:$(env_value VANI_HTTP_PORT 8080)"
      health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$CONTAINER" 2>/dev/null)" || health=""
      if [ "$health" = unhealthy ]; then
        warn "The health check fails:"
        docker inspect -f '{{range .State.Health.Log}}{{.Output}}{{end}}' "$CONTAINER" | tail -n 3 >&2
      fi
      exit 0
    fi
    if pid="$(local_pid)"; then
      echo "Vani is RUNNING (Local Mode, PID $pid) | http://localhost:${VANI_HTTP_PORT:-8080}"
      exit 0
    fi
    echo "Vani is STOPPED."
    exit 1
    ;;
  toggle)
    rc=0
    extra=()
    if [ "$FORCE" = 1 ]; then extra=(--force); fi
    if docker_running; then
      echo "Stopping Vani (Docker)..."
      "$SELF" docker-down "${extra[@]}" && echo "Vani is now OFF." || rc=$?
    elif local_pid >/dev/null; then
      echo "Stopping Vani (Local Mode)..."
      "$SELF" local-stop && echo "Vani is now OFF." || rc=$?
    elif command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1 && image_id "$IMAGE:latest" >/dev/null; then
      echo "Starting Vani (Docker)..."
      "$SELF" docker-up && echo "Vani is now ON." || rc=$?
    else
      echo "Starting Vani (Local Mode)..."
      "$SELF" local-start && echo "Vani is now ON." || rc=$?
    fi
    if [ "$PAUSE" = 1 ]; then
      echo ""
      # A failure stays on the screen until somebody has read it.
      if [ "$rc" = 0 ]; then read -t 3 -r -p "Closing in 3 seconds (press Enter to close now)..." || true
      else read -r -p "Press Enter to close." || true; fi
    fi
    exit "$rc"
    ;;
  docker-build)
    need_docker
    before="$(image_id "$IMAGE:latest" || true)"
    docker build -t "$IMAGE:latest" "$ROOT_DIR"
    if [ -n "$before" ] && [ "$before" != "$(image_id "$IMAGE:latest")" ]; then
      docker tag "$before" "$IMAGE:previous"
      echo "The earlier image is kept as $IMAGE:previous (./vani.sh rollback)."
    fi
    ;;
  docker-up) docker_up ;;
  docker-down)
    need_docker
    container_exists "$CONTAINER" || { echo "Vani container is not present."; exit 0; }
    guard_calls
    docker stop -t 30 "$CONTAINER" >/dev/null
    docker rm "$CONTAINER" >/dev/null
    echo "Vani container stopped and removed (data preserved in the $VOLUME volume)."
    ;;
  docker-logs) docker logs --tail 200 -f "$CONTAINER" ;;
  upgrade) upgrade ;;
  rollback) rollback ;;
  admin-password)
    need_docker
    pass="$(env_value VANI_ADMIN_PASS "")"
    case "$pass" in
      "" | change-me*)
        echo "User: $(env_value VANI_ADMIN_USER admin)"
        echo "First-login password (not valid any more if it was changed in the dashboard):"
        docker exec "$CONTAINER" cat /data/secrets/admin_password || die "No generated password was found."
        ;;
      *) echo "The administrator password is VANI_ADMIN_PASS in $ENV_FILE." ;;
    esac
    ;;
  cert)
    need_docker
    docker_running || die "Vani is not running. Start it first: ./vani.sh docker-up"
    # openssl directly, not the entrypoint: images from before this version lack the command.
    docker exec "$CONTAINER" openssl x509 -in /etc/asterisk/keys/vani.crt -noout \
      -fingerprint -sha256 -enddate -ext subjectAltName
    echo "Ports 8443 (dashboard, browser phone) and 8089 (calls) both use this certificate."
    ;;
  renew-cert)
    need_docker
    docker_running || die "Vani is not running. Start it first: ./vani.sh docker-up"
    if [ "$YES" != 1 ]; then
      echo "Every desktop phone stops connecting until its user confirms the new fingerprint."
      read -r -p "Type RENEW to continue: " answer || answer=""
      [ "$answer" = RENEW ] || die "Cancelled. Nothing was changed."
    fi
    docker exec "$CONTAINER" test -d /data/tls || die "This version has no renew-cert. Run ./vani.sh upgrade first."
    docker exec "$CONTAINER" docker-entrypoint.sh renew-cert
    echo "It is used after: ./vani.sh docker-up   Then show the fingerprint with: ./vani.sh cert"
    ;;
  backup)
    backup ${RECORDINGS_ARG:+"$RECORDINGS_ARG"} || exit 1
    ;;
  backup-sync) backup_sync ;;
  backups) pick_mode; data_tool "$LIST_SCRIPT" "" ;;
  verify)
    [ -n "$FILE" ] || die "Usage: ./vani.sh verify FILE"
    pick_mode
    find_backup "$FILE"
    verify_backup "$FILE_PATH" || die "This backup cannot be restored."
    echo "This backup is good."
    ;;
  restore)
    [ -n "$FILE" ] || die "Usage: ./vani.sh restore FILE [--yes]"
    pick_mode
    find_backup "$FILE"
    restore "$FILE_PATH"
    ;;
  test) exec python3 -m unittest discover -s tests -v ;;
  help | -h | --help) usage ;;
  *) usage >&2; die "Unknown command: $cmd" ;;
esac
