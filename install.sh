#!/usr/bin/env bash
# Vani production installer for Linux.
#   ./install.sh                  settings, firewall, build, start. Safe to run again:
#                                 an existing installation is upgraded, .env is kept.
#   sudo ./install.sh --firewall  only the firewall rules
#   ./install.sh --firewall-plan  only show the firewall rules
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"
ENV_FILE="${VANI_ENV_FILE:-$ROOT_DIR/.env}"

die() { echo "ERROR: $*" >&2; exit 1; }
warn() { echo "WARNING: $*" >&2; }

env_value() {
  local v=""
  if [ -r "$ENV_FILE" ]; then v="$(sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1)"; fi
  printf '%s\n' "${v:-$2}"
}

port_value() {
  local v
  v="$(env_value "$1" "$2")"
  [[ "$v" =~ ^[0-9]{1,5}$ ]] && [ "$v" -ge 1 ] && [ "$v" -le 65535 ] || die "$1 in $ENV_FILE is not a port number."
  printf '%s\n' "$v"
}

create_env() {
  if [ -f "$ENV_FILE" ]; then
    chmod 600 "$ENV_FILE" 2>/dev/null || warn "Could not make $ENV_FILE private (chmod 600)."
    echo "Using the existing settings in $ENV_FILE."
    return 0
  fi
  # Passwords stay blank: each installation creates its own at the first start and keeps
  # them in the data volume, so they are part of the backups.
  ( umask 077; cp "$ROOT_DIR/.env.example" "$ENV_FILE" )
  chmod 600 "$ENV_FILE"
  if [ -n "${SUDO_UID:-}" ]; then chown "$SUDO_UID:${SUDO_GID:-$SUDO_UID}" "$ENV_FILE"; fi
  echo "Created $ENV_FILE."
}

# ── Firewall ────────────────────────────────────────────────────────────────

valid_cidr() { [[ "$1" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}(/([0-9]|[12][0-9]|3[0-2]))?$ ]] && [ "$1" != 0.0.0.0/0 ]; }

# Networks this computer is connected to, without the virtual ones of Docker and VMs.
detect_lan() {
  ip -o -4 route show scope link 2>/dev/null |
    awk '{ dev = ""; for (i = 1; i < NF; i++) if ($i == "dev") dev = $(i + 1)
           if (dev !~ /^(docker|br-|veth|virbr|lxc|lxd|cni|podman)/ && $1 ~ /\// && $1 !~ /^169\.254\./) print $1 }' |
    sort -u
}

cidr_list() { # setting name; prints one valid network per line
  local c raw
  raw="$(env_value "$1" "")"
  for c in ${raw//,/ }; do
    valid_cidr "$c" || die "$1 in $ENV_FILE: '$c' is not a network such as 192.168.1.0/24."
    printf '%s\n' "$c"
  done
}

# Prints "network|port|protocol|comment" for every rule.
firewall_plan() {
  local lan trunk net http https rtp_start rtp_end rtp
  http="$(port_value VANI_HTTP_PORT 8080)" || exit 1
  https="$(port_value VANI_HTTPS_PORT 8443)" || exit 1
  rtp_start="$(sed -n 's/^rtpstart *= *\([0-9]*\).*/\1/p' asterisk/rtp.conf)"
  rtp_end="$(sed -n 's/^rtpend *= *\([0-9]*\).*/\1/p' asterisk/rtp.conf)"
  [ -n "$rtp_start" ] && [ -n "$rtp_end" ] || die "Cannot read the audio port range from asterisk/rtp.conf."
  rtp="$rtp_start:$rtp_end"
  lan="$(cidr_list VANI_LAN_CIDR)" || exit 1
  trunk="$(cidr_list VANI_TRUNK_CIDR)" || exit 1
  if [ -z "$lan" ]; then lan="$(detect_lan)"; fi
  [ -n "$lan" ] || die "Cannot find the local network. Set VANI_LAN_CIDR in $ENV_FILE."
  for net in $lan; do
    printf '%s|%s\n' \
      "$net" "5060|udp|Vani SIP" \
      "$net" "5060|tcp|Vani SIP" \
      "$net" "$rtp|udp|Vani call audio" \
      "$net" "$http|tcp|Vani dashboard" \
      "$net" "$https|tcp|Vani dashboard HTTPS" \
      "$net" "8088|tcp|Vani browser phone WS" \
      "$net" "8089|tcp|Vani browser phone WSS"
  done
  for net in $trunk; do
    printf '%s|%s\n' \
      "$net" "5060|udp|Vani SIP trunk" \
      "$net" "5060|tcp|Vani SIP trunk" \
      "$net" "$rtp|udp|Vani trunk audio"
  done
}

print_plan() {
  printf '%s\n' "$1" | while IFS='|' read -r net port proto comment; do
    printf '  from %-20s port %-12s %-4s %s\n' "$net" "$port" "$proto" "$comment"
  done
}

configure_firewall() {
  local plan status failed=0 net port proto comment http
  plan="$(firewall_plan)" || exit 1
  if ! command -v ufw >/dev/null 2>&1; then
    echo "The ufw firewall is not installed. If you use another firewall, allow:"
    print_plan "$plan"
    return 0
  fi
  if [ "$(id -u)" != 0 ]; then
    echo "Firewall rules need root. Check and add them with: sudo ./install.sh --firewall"
    return 0
  fi
  status="$(ufw status)" || die "ufw status failed."
  if ! grep -q '^Status: active' <<<"$status"; then
    # Not switched on here: that could lock out a remote administrator.
    warn "The ufw firewall is off, so every network can reach Vani. These rules are added and apply when you turn it on (allow SSH first)."
  fi
  while IFS='|' read -r net port proto comment; do
    ufw allow proto "$proto" from "$net" to any port "$port" comment "$comment" >/dev/null </dev/null ||
      { warn "Rule not added: $net $port/$proto"; failed=1; }
  done <<<"$plan"
  echo "Firewall rules:"
  print_plan "$plan"
  [ "$failed" = 0 ] || die "Some firewall rules could not be added."

  # Earlier versions of this installer opened the ports to every network.
  http="$(port_value VANI_HTTP_PORT 8080)"
  ufw --force delete allow "$http/tcp" >/dev/null 2>&1 </dev/null || true
  if grep -Eq '^(5060/(udp|tcp)|10000:10100/udp) +ALLOW +(IN +)?Anywhere' <<<"$status"; then
    # Removing these by guess could cut the line of the telephone company.
    warn "SIP is still open to every network because of older rules. If the telephone company's line
  works with the rules above (set VANI_TRUNK_CIDR if it is outside the local network), remove them:
    sudo ufw delete allow 5060/udp; sudo ufw delete allow 5060/tcp; sudo ufw delete allow 10000:10100/udp"
  fi
}

# ── Main ────────────────────────────────────────────────────────────────────

case "${1:-}" in
  --firewall) configure_firewall; exit 0 ;;
  --firewall-plan) plan="$(firewall_plan)" || exit 1; print_plan "$plan"; exit 0 ;;
  "") ;;
  *) die "Unknown option: $1" ;;
esac

echo "=== Vani - Nepal Police & Emergency Services SIP PBX Installer ==="
command -v docker >/dev/null 2>&1 || die "Docker is not installed. See https://docs.docker.com/engine/install/"
docker info >/dev/null 2>&1 || die "Cannot reach Docker. Start it, or run this script as a user who may use it."

create_env
configure_firewall

if docker container inspect vani-pbx >/dev/null 2>&1; then
  ./vani.sh upgrade
else
  ./vani.sh docker-build
  ./vani.sh docker-up
fi

cat <<EOF

Vani is running and starts again by itself after a reboot.

  First login:   ./vani.sh admin-password   (shows the user name and password)
  Certificate:   ./vani.sh cert             (fingerprint to compare on each desk phone)
  Backup:        ./vani.sh backup           (keep copies on another computer)
  New version:   git pull, then ./vani.sh upgrade
  All commands:  ./vani.sh help

Before using this for real emergency calls, make a test call to 100 from every desk and
from the public line.
EOF
