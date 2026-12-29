#!/usr/bin/env bash
set -euo pipefail

# Semi-GUI Cisco IP Phone SIP setup helper (whiptail/dialog/text fallback)
# Default target:
#   Phone IP: 192.168.10.111
#   SIP server: 192.168.10.200:5060
#   Extension/User: 1001
# The SIP password has no default: it must match the extension's password in Vani.
# set-cisco-phone.sh writes the config, so both scripts always produce the same file.
umask 077

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TFTP_DIR="${VANI_TFTP_DIR:-$ROOT_DIR/tftp}"
WRITER="$ROOT_DIR/set-cisco-phone.sh"
[[ -f "$WRITER" ]] || { echo "Error: $WRITER is missing. Keep both scripts in the same folder." >&2; exit 1; }

have() { command -v "$1" >/dev/null 2>&1; }

UI="text"
if [[ "${VANI_SETUP_UI:-}" == text ]]; then UI="text";
elif have whiptail; then UI="whiptail";
elif have dialog; then UI="dialog";
fi

msg() {
  local title="$1" text="$2"
  case "$UI" in
    whiptail) whiptail --title "$title" --msgbox "$text" 20 78 ;;
    dialog) dialog --title "$title" --msgbox "$text" 20 78; clear ;;
    *) echo; echo "=== $title ==="; echo "$text"; echo ;;
  esac
}

yesno() {
  local title="$1" text="$2"
  case "$UI" in
    whiptail) whiptail --title "$title" --defaultno --yesno "$text" 24 78 ;;
    dialog) dialog --title "$title" --defaultno --yesno "$text" 24 78; local r=$?; clear; return $r ;;
    *) echo; echo "=== $title ==="; echo "$text"; read -r -p "Continue? [y/N]: " yn || return 1; [[ "${yn:-}" =~ ^[Yy]$ ]] ;;
  esac
}

input() {
  local title="$1" text="$2" def="$3" out
  case "$UI" in
    whiptail)
      out=$(whiptail --title "$title" --inputbox "$text" 10 78 "$def" 3>&1 1>&2 2>&3) || return 1
      ;;
    dialog)
      out=$(dialog --title "$title" --inputbox "$text" 10 78 "$def" 3>&1 1>&2 2>&3) || { clear; return 1; }
      clear
      ;;
    *)
      echo >&2
      read -r -p "$text [$def]: " out || return 1
      out="${out:-$def}"
      ;;
  esac
  printf '%s' "$out"
}

# Hidden input. The current password is never passed to whiptail/dialog, where the
# process list would show it.
secret_input() {
  local title="$1" text="$2" out
  case "$UI" in
    whiptail)
      out=$(whiptail --title "$title" --passwordbox "$text" 10 78 3>&1 1>&2 2>&3) || return 1
      ;;
    dialog)
      out=$(dialog --title "$title" --passwordbox "$text" 10 78 3>&1 1>&2 2>&3) || { clear; return 1; }
      clear
      ;;
    *)
      echo >&2
      IFS= read -rs -p "$text: " out || return 1
      echo >&2
      ;;
  esac
  printf '%s' "$out"
}

is_ip() {
  local o='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
  [[ "$1" =~ ^$o\.$o\.$o\.$o$ ]] && (( BASH_REMATCH[1] != 0 && BASH_REMATCH[1] != 127 && BASH_REMATCH[1] < 224 ))
}
is_host() { is_ip "$1" || { [[ "$1" =~ [A-Za-z] && "$1" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]]; }; }
is_port() { [[ "$1" =~ ^[1-9][0-9]{0,4}$ ]] && (( $1 <= 65535 )); }
is_ext() { [[ "$1" =~ ^[0-9]{3,6}$ && ! "$1" =~ ^(10[0-3]|700)$ ]]; }
is_mac() { [[ -z "$1" || "${1//[:.-]/}" =~ ^[0-9A-Fa-f]{12}$ ]]; }

# ask VARIABLE check "what is wrong" title text: repeats until valid; Cancel keeps the old value.
ask() {
  local -n target="$1"
  local check="$2" problem="$3" title="$4" text="$5" value
  value="$target"
  while true; do
    value=$(input "$title" "$text" "$value") || return 0
    if "$check" "$value"; then target="$value"; return 0; fi
    msg "Check $title" "'$value' cannot be used. $problem"
  done
}

ask_secret() {
  local value
  value=$(secret_input "Password" "SIP password of extension $EXT, as set in Vani (blank = no change)") || return 0
  [[ -z "$value" ]] || SECRET="$value"
}

secret_state() { if [[ -n "$SECRET" ]]; then printf 'entered (hidden)'; else printf '<not set>'; fi; }

menu() {
  local title="$1" text="$2"; shift 2
  local choice
  case "$UI" in
    whiptail)
      choice=$(whiptail --title "$title" --menu "$text" 20 78 10 "$@" 3>&1 1>&2 2>&3) || return 1
      ;;
    dialog)
      choice=$(dialog --title "$title" --menu "$text" 20 78 10 "$@" 3>&1 1>&2 2>&3) || { clear; return 1; }
      clear
      ;;
    *)
      echo >&2
      echo "=== $title ===" >&2
      echo "$text" >&2
      while [ $# -gt 0 ]; do
        echo "  $1) $2" >&2
        shift 2
      done
      read -r -p "Select: " choice || return 1
      ;;
  esac
  printf '%s' "$choice"
}

detect_local_ip() {
  local target="$1" ip
  ip=$(ip -4 route get "$target" 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}' || true)
  if [[ -z "$ip" ]]; then
    ip=$(hostname -I 2>/dev/null | awk '{print $1}' || true)
  fi
  printf '%s' "$ip"
}

fetch_mac() {
  local phone_ip="$1" page mac
  page=$(curl -fsS -m 5 --noproxy '*' "http://$phone_ip/CGI/Java/Serviceability?adapter=device.statistics.device" 2>/dev/null || true)
  if [[ -z "$page" ]]; then
    page=$(curl -fsS -m 5 --noproxy '*' "http://$phone_ip/" 2>/dev/null || true)
  fi
  mac=$(printf '%s' "$page" | tr '\r\n' '  ' | sed -n 's/.*MAC Address</</p' | sed 's/<[^>]*>/\n/g' |
    sed 's/&nbsp;/ /g; s/^[ :]*//; s/ *$//' | sed -n '/./{p;q;}' || true)
  mac="${mac//[:.-]/}"
  [[ "$mac" =~ ^[0-9A-Fa-f]{12}$ ]] || mac=""
  printf '%s' "$mac"
}

# Defaults
PHONE_IP="192.168.10.111"
SIP_SERVER="192.168.10.200"
SIP_PORT="5060"
EXT="1001"
SECRET=""
TFTP_IP="$(detect_local_ip "$PHONE_IP")"
PHONE_MAC=""

msg "Cisco Phone Setup" "This semi-GUI helper will prepare a Cisco SIP phone config.

Defaults:
  Phone IP:      $PHONE_IP
  SIP Server:    $SIP_SERVER:$SIP_PORT
  Extension:     $EXT
  Password:      you will be asked (it must match Vani)
  TFTP (this PC): ${TFTP_IP:-not detected, set it in option 1}

It will generate the SEP<MAC>.cnf.xml file for TFTP provisioning and guide you through the phone steps."

while true; do
  choice=$(menu "Cisco Phone Setup" "Choose an action:" \
    "1" "Set/check values (phone IP, SIP server, ext/pass)" \
    "2" "Detect phone MAC from phone web page" \
    "3" "Generate TFTP config (SEP MAC .cnf.xml)" \
    "4" "Show phone keypad steps (set phone IP / TFTP)" \
    "5" "Start TFTP server (dnsmasq)" \
    "6" "Show PBX/registration verify commands" \
    "7" "Show summary / done" \
    "0" "Exit") || exit 0

  case "$choice" in
    1)
      OLD_EXT="$EXT" OLD_IP="$PHONE_IP"
      ask PHONE_IP is_ip "Enter an IPv4 address such as 192.168.10.111." "Phone IP" "Phone IP address (set this on the phone):"
      ask SIP_SERVER is_host "Enter an IPv4 address or host name." "SIP Server" "SIP server / PBX IP:"
      ask SIP_PORT is_port "Enter a number from 1 to 65535." "SIP Port" "SIP port:"
      ask EXT is_ext "Enter a desk extension of 3 to 6 digits, such as 1001 (not a service number such as 100)." "Extension" "Extension / SIP username / auth ID:"
      # A password or MAC belongs to one extension or phone: do not carry it to the next.
      [[ "$EXT" == "$OLD_EXT" ]] || SECRET=""
      [[ "$PHONE_IP" == "$OLD_IP" ]] || PHONE_MAC=""
      ask_secret
      ask TFTP_IP is_ip "Enter this computer's IPv4 address." "TFTP Server" "TFTP server IP (this PC, reachable by phone):"
      ask PHONE_MAC is_mac "Enter 12 hex characters, such as 00CCFC4B1405, or leave it blank." "Phone MAC" "Phone MAC (12 hex chars, blank to auto-detect later):"
      ;;
    2)
      msg "Detect MAC" "Trying to read MAC from http://$PHONE_IP/ ..."
      detected=$(fetch_mac "$PHONE_IP")
      if [[ -n "$detected" ]]; then
        PHONE_MAC="$detected"
        msg "MAC Detected" "Detected phone MAC: $PHONE_MAC

Phone: http://$PHONE_IP/"
      else
        msg "MAC Not Found" "Could not auto-detect MAC from $PHONE_IP.

Make sure this PC can reach the phone web page, or enter MAC manually in option 1.

Example MAC: 00CCFC4B1405"
      fi
      ;;
    3)
      if [[ -z "$TFTP_IP" ]]; then
        msg "TFTP Server" "This computer's IP address was not detected. Set it in option 1."
        continue
      fi
      [[ -n "$PHONE_MAC" ]] || PHONE_MAC=$(fetch_mac "$PHONE_IP")
      if [[ -z "$PHONE_MAC" ]]; then
        ask PHONE_MAC is_mac "Enter 12 hex characters, such as 00CCFC4B1405." "Phone MAC" "Could not auto-detect. Enter phone MAC (12 hex chars, on the back of the phone):"
        [[ -n "$PHONE_MAC" ]] || continue
      fi
      [[ -n "$SECRET" ]] || ask_secret
      if [[ -z "$SECRET" ]]; then
        msg "Password needed" "Nothing was written. Enter the SIP password that extension $EXT has in Vani."
        continue
      fi
      # The password goes through stdin, never through an argument.
      WRITER_ARGS=(--mac "$PHONE_MAC" --port "$SIP_PORT" "$PHONE_IP" "$EXT" - "$SIP_SERVER" "$TFTP_IP")
      if ! plan=$(printf '%s\n' "$SECRET" | bash "$WRITER" --check "${WRITER_ARGS[@]}" 2>&1); then
        msg "Not written" "$plan"
        continue
      fi
      if ! yesno "Write this phone config?" "$plan

The phone will use it after its next restart."; then
        msg "Cancelled" "Nothing was changed."
        continue
      fi
      if result=$(printf '%s\n' "$SECRET" | bash "$WRITER" --yes "${WRITER_ARGS[@]}" 2>&1); then
        msg "Config Generated" "$(sed -n '/^Backup/p; /^Generated/,/share it\.$/p' <<<"$result")

Next: set phone IP/TFTP on the phone (option 4), then start TFTP (option 5), then restart phone."
      else
        msg "Not written" "$result"
      fi
      ;;
    4)
      msg "Phone Keypad Steps" "On Cisco 7945G (use keypad):

1) SET PHONE IP to ${PHONE_IP}
   - Press Settings button
   - Network Configuration
   - Press **# to unlock
   - IPv4 Configuration > DHCP = No (for static)
   - Set IP Address = ${PHONE_IP}
   - Set Subnet Mask / Default Router / DNS as needed for your LAN
   - Set TFTP Server 1 = ${TFTP_IP}  (this PC serving config)
   - Save/Apply

2) If phone was previously on CUCM and won't apply config:
   - Settings > Security Configuration > **# unlock
   - Erase CTL/ITL/Trust List (if present)
   - Restart phone

3) RESTART phone after saving TFTP/IP settings.
   The phone will download ${TFTP_DIR}/SEP<MAC>.cnf.xml from ${TFTP_IP}.

4) After restart, phone should register to:
   SIP server ${SIP_SERVER}:${SIP_PORT} as extension ${EXT}."
      ;;
    5)
      if ! have dnsmasq && [[ ! -x /usr/sbin/dnsmasq ]]; then
        msg "dnsmasq missing" "dnsmasq is not installed. Install it, or use another TFTP server with this folder:

$TFTP_DIR

The files are private to your account. Generate the config again with VANI_TFTP_GROUP=<group of that server> so that it can read them."
        continue
      fi
      if [[ -z "$TFTP_IP" || ! -d "$TFTP_DIR" ]]; then
        msg "Not ready" "Set the TFTP server IP (option 1) and generate a config (option 3) first."
        continue
      fi
      if (( EUID == 0 )); then
        msg "Do not run as root" "Run this helper as your normal user. It asks for sudo only to start TFTP; dnsmasq then reads the files as you."
        continue
      fi
      yesno "Start TFTP" "Will run a TFTP server (dnsmasq) on ${TFTP_IP} serving:
  $TFTP_DIR

While it runs, anyone on this network can download the phone configs, including the SIP passwords. Stop it with Ctrl+C as soon as the phone has restarted.

sudo may ask for your password in the terminal." || continue
      clear || true
      echo "Serving TFTP from: $TFTP_DIR"
      echo "Phone TFTP Server 1 should be: $TFTP_IP"
      echo "Press Ctrl+C to stop."
      echo
      # Own user: it can read the private files. No system config: that could turn on DHCP or DNS.
      trap ':' INT
      sudo dnsmasq --conf-file=/dev/null --no-daemon --port=0 --enable-tftp --tftp-root="$TFTP_DIR" \
        --listen-address="$TFTP_IP" --bind-interfaces --user="$(id -un)" --group="$(id -gn)" --log-queries ||
        echo "dnsmasq stopped with an error (see above). If the address is in use, another TFTP server is running."
      trap - INT
      echo
      read -r -p "TFTP stopped. Press Enter to return to menu..." _ || true
      ;;
    6)
      msg "Verify Registration" "Run on the PBX/SIP server (${SIP_SERVER}):

  asterisk -rx \"pjsip show contacts\" | grep ${EXT}
  asterisk -rx \"pjsip show endpoint ${EXT}\"
  tcpdump -ni any host ${PHONE_IP} and port ${SIP_PORT} -vv

Expected: contact for ${EXT} from ${PHONE_IP}.

If phone says 'Registering':
  - confirm it downloaded SEP config from TFTP (see dnsmasq log)
  - confirm SIP server is ${SIP_SERVER}:${SIP_PORT} UDP
  - confirm extension ${EXT} has the same password in Vani as in this config
  - reboot phone after config change"
      ;;
    7)
      msg "Summary" "Current settings:
  Phone IP:      ${PHONE_IP}
  SIP Server:    ${SIP_SERVER}:${SIP_PORT}
  Extension:     ${EXT}
  Password:      $(secret_state)
  Phone MAC:     ${PHONE_MAC:-<not set>}
  TFTP dir:      ${TFTP_DIR}
  TFTP server:   ${TFTP_IP:-<not set>}

Dial after registration:
  From phone dial another extension (e.g. 1002)
  From other extension dial ${EXT}"
      ;;
    0) exit 0 ;;
    *) : ;;
  esac
done
