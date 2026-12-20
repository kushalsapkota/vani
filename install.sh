#!/usr/bin/env bash
set -euo pipefail

# Vani Production Linux Installer
# Checks Docker, generates .env with random admin password, configures firewall (if ufw),
# builds the container, and starts Vani with auto-restart.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

echo "=== Vani — Nepal Police & Emergency Services SIP PBX Installer ==="

if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: Docker is not installed. Install Docker first:"
  echo "  curl -fsSL https://get.docker.com | sudo sh"
  exit 1
fi

if [ ! -f .env ]; then
  ADMIN_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(16))')"
  AMI_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(16))')"
  cat > .env <<EOF
VANI_HTTP_PORT=8080
VANI_ADMIN_USER=admin
VANI_ADMIN_PASS=$ADMIN_PASS
VANI_AMI_SECRET=$AMI_SECRET
VANI_RECORDINGS_DIR=/data/recordings
EOF
  chmod 600 .env
  echo "Generated .env with secure random credentials:"
  echo "  Web UI User: admin"
  echo "  Web UI Pass: $ADMIN_PASS"
else
  echo "Using existing .env configuration."
fi

if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  echo "Configuring UFW firewall rules for SIP (5060), RTP (10000:10100/udp), and Web UI (8080)..."
  ufw allow 5060/udp comment "Vani SIP UDP" || true
  ufw allow 5060/tcp comment "Vani SIP TCP" || true
  ufw allow 10000:10100/udp comment "Vani RTP Media" || true
  ufw allow 8080/tcp comment "Vani Web Dashboard" || true
fi

./vani.sh docker-build
./vani.sh docker-up

echo ""
echo "Vani is now running in production mode!"
echo "  Dashboard: http://$(hostname -I | awk '{print $1}'):8080"
echo "  SIP Server: $(hostname -I | awk '{print $1}'):5060 (UDP/TCP)"
echo "  Backup DB & recordings anytime with: ./vani.sh backup"
