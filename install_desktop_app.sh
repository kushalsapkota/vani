#!/usr/bin/env bash
# Adds a "Vani Clean Phone" shortcut that opens the phone page in a browser window.
# Usage: install_desktop_app.sh [SERVER] [--no-autostart]
#        install_desktop_app.sh --uninstall
# SERVER is an IP address, a name, or a full https:// link. Default: localhost.
set -euo pipefail

fail() { echo "Error: $*" >&2; exit 1; }

# Print the phone page URL for a server address, or fail with a reason.
phone_url() {
  local input="$1" scheme="" host port=""
  case "$input" in
    https://*) scheme=https; input="${input#https://}" ;;
    http://*)  scheme=http;  input="${input#http://}" ;;
    *://*) echo "The address must start with https:// or be just the server name or IP." >&2; return 1 ;;
  esac
  input="${input%%/*}"
  host="${input%%:*}"
  [[ "$input" == *:* ]] && port="${input#*:}"
  if ! [[ "$host" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || [[ "$host" == *..* ]]; then
    echo "'$host' is not a valid server name or IP address." >&2; return 1
  fi
  if [[ "$host" =~ ^[0-9.]+$ ]]; then
    local a b c d extra part
    IFS=. read -r a b c d extra <<<"$host"
    for part in "$a" "$b" "$c" "$d"; do
      if ! [[ "$part" =~ ^[0-9]{1,3}$ ]] || (( 10#$part > 255 )) || [ -n "$extra" ]; then
        echo "'$host' is not a complete IP address (four numbers from 0 to 255)." >&2; return 1
      fi
    done
  fi
  if [[ "$input" == *:* ]] && { ! [[ "$port" =~ ^[0-9]{1,5}$ ]] || (( 10#$port < 1 || 10#$port > 65535 )); }; then
    echo "The port must be a number from 1 to 65535." >&2; return 1
  fi
  if [ "$host" = localhost ] || [[ "$host" =~ ^127\.[0-9.]+$ ]]; then
    if [ -z "$scheme" ]; then
      if [ "$port" = 8443 ]; then scheme=https; else scheme=http; fi
    fi
  else
    if [ "$scheme" = http ] || [ "$port" = 8080 ]; then
      echo "The microphone needs a secure connection. Use https:// and port 8443." >&2; return 1
    fi
    scheme=https
  fi
  if [ -z "$port" ]; then
    if [ "$scheme" = https ]; then port=8443; else port=8080; fi
  fi
  echo "$scheme://$host:$port/phone"
}

# Quote one argument for a desktop entry Exec line.
exec_quote() {
  local s="$1"
  s="${s//\\/\\\\\\\\}"
  s="${s//\"/\\\\\"}"
  s="${s//\`/\\\\\`}"
  s="${s//\$/\\\\\$}"
  s="${s//%/%%}"
  printf '"%s"' "$s"
}

desktop_entry() {
  local exec_line="$1" icon="$2"
  cat <<ENTRY
[Desktop Entry]
Version=1.0
Type=Application
Name=Vani Clean Phone
Comment=Vani emergency softphone
Exec=$exec_line
Icon=$icon
Terminal=false
Categories=Network;Telephony;
StartupWMClass=VaniCleanPhone
ENTRY
}

main() {
  local server="" autostart=1 arg
  local data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
  local config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
  local entry="$data_home/applications/vani-clean-phone.desktop"
  local startup="$config_home/autostart/vani-clean-phone.desktop"
  local desktop_dir
  desktop_dir="$(xdg-user-dir DESKTOP 2>/dev/null || true)"
  # Without a Desktop folder configured, xdg-user-dir answers with the home folder.
  if [ -z "$desktop_dir" ] || [ "$desktop_dir" = "$HOME" ]; then desktop_dir="$HOME/Desktop"; fi
  local desktop_copy="$desktop_dir/Vani Clean Phone.desktop"

  for arg in "$@"; do
    case "$arg" in
      --uninstall)
        rm -f -- "$entry" "$startup" "$desktop_copy"
        echo "Removed the Vani Clean Phone shortcuts."
        return ;;
      --no-autostart) autostart=0 ;;
      -h|--help) sed -n '2,5s/^# //p' "${BASH_SOURCE[0]}"; return ;;
      -*) fail "Unknown option: $arg" ;;
      *) [ -z "$server" ] || fail "Give only one server address."; server="$arg" ;;
    esac
  done
  [ "$(id -u)" -ne 0 ] || fail "Run this as the desk operator, not as root."

  local url
  url="$(phone_url "${server:-localhost}")" || exit 1

  local browser="" b exec_line
  for b in google-chrome google-chrome-stable chromium chromium-browser brave-browser microsoft-edge; do
    if browser="$(command -v "$b")"; then break; fi
  done
  if [ -n "$browser" ]; then
    exec_line="$(exec_quote "$browser") $(exec_quote "--app=$url") --class=VaniCleanPhone"
  else
    exec_line="xdg-open $(exec_quote "$url")"
  fi

  # This script is also downloaded on its own, without the icon next to it.
  local root icon
  root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  icon="$root/vani/static/icon-192.png"
  [ -f "$icon" ] || icon="call-start"

  mkdir -p "$(dirname "$entry")"
  desktop_entry "$exec_line" "$icon" > "$entry"
  chmod 755 "$entry"
  if [ "$autostart" -eq 1 ]; then
    mkdir -p "$(dirname "$startup")"
    cp -- "$entry" "$startup"
  else
    rm -f -- "$startup"
  fi
  if [ -d "$desktop_dir" ]; then
    cp -- "$entry" "$desktop_copy"
    chmod 755 "$desktop_copy"
  fi

  echo "Installed the Vani Clean Phone shortcut for $url"
  if [ "$autostart" -eq 1 ]; then echo "It opens at login. Use --no-autostart to turn that off."; fi
  if [[ "$url" == https://* ]]; then
    echo "The browser may warn about the server's certificate the first time."
    echo "Continue only if its SHA-256 fingerprint matches the one shown on the server."
  fi
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main "$@"
fi
