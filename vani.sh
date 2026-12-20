#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

cmd="${1:-help}"

case "$cmd" in
  local)
    echo "Starting Vani in Local Mode (Web UI: http://localhost:8080 | SIP UDP: 5062)"
    export VANI_DB_PATH="${VANI_DB_PATH:-$ROOT_DIR/.vani_local/vani.db}"
    export VANI_ASTERISK_DIR="${VANI_ASTERISK_DIR:-$ROOT_DIR/.vani_local/asterisk}"
    export VANI_RECORDINGS_DIR="${VANI_RECORDINGS_DIR:-$ROOT_DIR/.vani_local/recordings}"
    export VANI_HTTP_PORT="${VANI_HTTP_PORT:-8080}"
    export VANI_SIP_PORT="${VANI_SIP_PORT:-5062}"
    export VANI_ENABLE_SIP=1
    exec python3 -m vani.server
    ;;
  local-start)
    mkdir -p "$ROOT_DIR/.vani_local"
    PID_FILE="$ROOT_DIR/.vani_local/vani.pid"
    LOG_FILE="$ROOT_DIR/.vani_local/vani.log"
    if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
      echo "Vani Local Mode is already running (PID $(cat "$PID_FILE"))."
      exit 0
    fi
    export VANI_DB_PATH="${VANI_DB_PATH:-$ROOT_DIR/.vani_local/vani.db}"
    export VANI_ASTERISK_DIR="${VANI_ASTERISK_DIR:-$ROOT_DIR/.vani_local/asterisk}"
    export VANI_RECORDINGS_DIR="${VANI_RECORDINGS_DIR:-$ROOT_DIR/.vani_local/recordings}"
    export VANI_HTTP_PORT="${VANI_HTTP_PORT:-8080}"
    export VANI_SIP_PORT="${VANI_SIP_PORT:-5062}"
    export VANI_ENABLE_SIP=1
    nohup python3 -m vani.server >"$LOG_FILE" 2>&1 </dev/null &
    NEW_PID=$!
    echo "$NEW_PID" > "$PID_FILE"
    sleep 1
    if kill -0 "$NEW_PID" 2>/dev/null; then
      echo "Vani started in Local Mode (PID $NEW_PID) | Web UI: http://localhost:${VANI_HTTP_PORT} | SIP UDP: ${VANI_SIP_PORT}"
    else
      rm -f "$PID_FILE"
      echo "Failed to start Vani Local Mode. Check $LOG_FILE"
      exit 1
    fi
    ;;
  local-stop)
    PID_FILE="$ROOT_DIR/.vani_local/vani.pid"
    STOPPED=0
    if [ -f "$PID_FILE" ]; then
      PID="$(cat "$PID_FILE")"
      if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
        kill "$PID" 2>/dev/null || true
        for _ in 1 2 3 4 5; do
          kill -0 "$PID" 2>/dev/null || break
          sleep 0.3
        done
        kill -9 "$PID" 2>/dev/null || true
        STOPPED=1
      fi
      rm -f "$PID_FILE"
    fi
    if pkill -f "python3 -m vani\.server" 2>/dev/null; then
      STOPPED=1
    fi
    if [ "$STOPPED" -eq 1 ]; then
      echo "Vani Local Mode stopped."
    else
      echo "Vani Local Mode is not running."
    fi
    ;;
  status)
    if command -v docker >/dev/null 2>&1 && [ -n "$(docker ps --filter 'name=^/vani-pbx$' --filter 'status=running' -q 2>/dev/null || true)" ]; then
      echo "Vani is RUNNING (Docker container: vani-pbx) | http://localhost:8080"
      exit 0
    fi
    PID_FILE="$ROOT_DIR/.vani_local/vani.pid"
    if { [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; } || pgrep -f "python3 -m vani\.server" >/dev/null 2>&1; then
      echo "Vani is RUNNING (Local Mode) | http://localhost:${VANI_HTTP_PORT:-8080}"
      exit 0
    fi
    echo "Vani is STOPPED."
    exit 1
    ;;
  toggle)
    DOCKER_RUNNING=""
    if command -v docker >/dev/null 2>&1; then
      DOCKER_RUNNING="$(docker ps --filter 'name=^/vani-pbx$' --filter 'status=running' -q 2>/dev/null || true)"
    fi
    PID_FILE="$ROOT_DIR/.vani_local/vani.pid"
    LOCAL_RUNNING=0
    if { [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; } || pgrep -f "python3 -m vani\.server" >/dev/null 2>&1; then
      LOCAL_RUNNING=1
    fi

    if [ -n "$DOCKER_RUNNING" ]; then
      echo "Stopping Vani (Docker)..."
      "$0" docker-down
      echo "Vani is now OFF."
    elif [ "$LOCAL_RUNNING" -eq 1 ]; then
      echo "Stopping Vani (Local Mode)..."
      "$0" local-stop
      echo "Vani is now OFF."
    else
      if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1 && docker image inspect vani-pbx:latest >/dev/null 2>&1; then
        echo "Starting Vani (Docker)..."
        "$0" docker-up
      else
        echo "Starting Vani (Local Mode)..."
        "$0" local-start
      fi
      echo "Vani is now ON."
    fi

    if [ "${2:-}" = "--pause" ]; then
      echo ""
      read -t 3 -r -p "Closing in 3 seconds (press Enter to close now)..." || true
    fi
    ;;
  docker-build)
    docker build -t vani-pbx:latest "$ROOT_DIR"
    ;;
  docker-up)
    docker volume create vani_data >/dev/null
    docker rm -f vani-pbx >/dev/null 2>&1 || true
    ENV_ARG=()
    if [ -f "$ROOT_DIR/.env" ]; then
      ENV_ARG=(--env-file "$ROOT_DIR/.env")
    fi
    GPU_ARG=()
    if docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -q '"nvidia"'; then
      GPU_ARG=(--gpus all -e VANI_WHISPER_DEVICE=cuda -e VANI_WHISPER_MODEL=Dragneel/whisper-medium-nepali-openslr-ct2)
      echo "NVIDIA GPU runtime detected -> enabling CUDA + Dragneel/whisper-medium-nepali-openslr-ct2"
    fi
    mkdir -p "$ROOT_DIR/desktop-app/dist"
    docker run -d \
      --name vani-pbx \
      --restart unless-stopped \
      --network host \
      --log-opt max-size=10m \
      --log-opt max-file=5 \
      "${GPU_ARG[@]}" \
      "${ENV_ARG[@]}" \
      -v vani_data:/data \
      -v "$ROOT_DIR/desktop-app/dist:/app/desktop-app/dist:ro" \
      vani-pbx:latest
    echo "Vani container started! Web UI: http://localhost:8080 | SIP: udp/tcp :5060"
    ;;
  docker-down)
    docker rm -f vani-pbx
    echo "Vani container stopped and removed (data preserved in vani_data volume)."
    ;;
  docker-logs)
    docker logs -f vani-pbx
    ;;
  backup)
    mkdir -p "$ROOT_DIR/backups"
    TS="$(date +%Y%m%d-%H%M%S)"
    OUT="$ROOT_DIR/backups/vani-backup-$TS.tar.gz"
    docker run --rm -v vani_data:/data:ro -v "$ROOT_DIR/backups:/backup" debian:bookworm-slim \
      tar -czf "/backup/vani-backup-$TS.tar.gz" -C /data .
    echo "Backup saved to $OUT"
    ;;
  test)
    python3 -m unittest discover -s tests -v
    ;;
  *)
    cat <<EOF
Vani - Nepal Police & Emergency Services SIP PBX

Usage: ./vani.sh <command>
  local         Run locally on Linux without Docker (Web UI :8080, SIP UDP :5062)
  local-start   Start local mode in the background
  local-stop    Stop local mode background server
  toggle        Start Vani if stopped, or stop it if running
  status        Show whether Vani is running or stopped
  test          Run automated hunt-group, SIP, and API tests
  docker-build  Build the lightweight Docker image (Asterisk + Vani)
  docker-up     Start Vani in Docker (host networking, auto-restart, .env support)
  docker-down   Stop Vani container
  docker-logs   View Vani container logs
  backup        Back up SQLite DB and call recordings from Docker volume
EOF
    ;;
esac
