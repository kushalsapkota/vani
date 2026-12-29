#!/usr/bin/env bash
# Installs the NVIDIA container toolkit so speech recognition can use the GPU.
# This restarts Docker, and with it Vani: calls in progress are cut off.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FORCE="${1:-}"

die() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "Run this as root: sudo ./enable_gpu.sh"
command -v apt-get >/dev/null 2>&1 || die "This script supports Ubuntu and Debian only."
command -v docker >/dev/null 2>&1 || die "Docker is not installed."
nvidia-smi >/dev/null 2>&1 || die "The NVIDIA driver does not work (nvidia-smi failed). Install the driver first."

check_calls() {
  local n
  n="$(docker exec vani-pbx timeout 5 asterisk -rx 'core show channels count' 2>/dev/null |
    sed -n 's/^\([0-9][0-9]*\) active call.*/\1/p' | head -n 1)" || n=""
  if [ "${n:-0}" != 0 ] && [ "$FORCE" != --force ]; then
    die "$n call(s) in progress would be cut off. Try again later, or add --force."
  fi
}

check_calls
echo "=== Enabling NVIDIA GPU support for Vani ==="

# Download everything first. A failed download must not leave a broken package source.
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey -o "$TMP/key"
curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list -o "$TMP/list"
grep -q '^deb https://nvidia.github.io/' "$TMP/list" || die "Unexpected answer from the NVIDIA package server."
gpg --dearmor --yes -o "$TMP/keyring.gpg" "$TMP/key"
sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
  "$TMP/list" >"$TMP/list.signed"
install -m 644 "$TMP/keyring.gpg" /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
install -m 644 "$TMP/list.signed" /etc/apt/sources.list.d/nvidia-container-toolkit.list

apt-get update
apt-get install -y nvidia-container-toolkit
if [ -f /etc/docker/daemon.json ]; then cp -p /etc/docker/daemon.json /etc/docker/daemon.json.before-vani-gpu; fi
nvidia-ctk runtime configure --runtime=docker

check_calls
systemctl restart docker

echo "=== Restarting Vani with the GPU ==="
"$SCRIPT_DIR/vani.sh" docker-up ${FORCE:+"$FORCE"}
