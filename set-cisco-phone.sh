#!/usr/bin/env bash
set -euo pipefail
# In bash 5.2+ an unquoted "&" in ${var//x/y} means "the match"; xml_escape needs it literal.
shopt -u patsub_replacement 2>/dev/null || true
umask 077

usage() {
  cat <<'TXT'
Configure a Cisco 7945/79xx SIP phone by generating its TFTP SEP config.

Usage:
  ./set-cisco-phone.sh [options] <phone_ip> <extension> [secret|-] [pbx_ip] [tftp_server_ip]

Example (asks for the SIP password without showing it):
  ./set-cisco-phone.sh 192.168.10.201 1001 "" 192.168.179.53 192.168.179.252

SIP password: leave it "" to be asked, or use "-" to read one line from stdin,
or set VANI_SIP_SECRET. Typing it as an argument still works, but other users of
this computer can then read it in the process list. It must match the extension's
password in Vani.

Options:
  --mac <mac>    phone MAC address, when the phone's web page cannot be read
  --port <port>  SIP port of the PBX (default 5060)
  --check        show what would change, write nothing
  --yes          do not ask for confirmation
  --help         show this help

Environment (all optional):
  VANI_PHONE_TIMEZONE      Cisco time zone name (default "India Standard Time")
  VANI_NTP_SERVER          clock server for the phone (default: the PBX)
  VANI_PHONE_SSH_PASSWORD  phone SSH password, 12-31 letters/digits (default: random)
  VANI_TFTP_DIR            where configs are written (default ./tftp)
  VANI_TFTP_BACKUP_DIR     where old configs are kept (default ./backups/tftp)
  VANI_TFTP_GROUP          group of a separate TFTP server that must read the files
TXT
}

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
warn() { printf 'Warning: %s\n' "$*" >&2; }
have() { command -v "$1" >/dev/null 2>&1; }

valid_ip() {
  local o='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
  [[ "$1" =~ ^$o\.$o\.$o\.$o$ ]] || return 1
  # Not "this network", loopback, multicast or broadcast.
  (( BASH_REMATCH[1] != 0 && BASH_REMATCH[1] != 127 && BASH_REMATCH[1] < 224 ))
}

valid_host() {
  valid_ip "$1" && return 0
  # A name must contain a letter, so a mistyped IP is not taken for a host name.
  [[ ${#1} -le 253 && "$1" =~ [A-Za-z] && "$1" != localhost &&
     "$1" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*$ ]]
}

xml_escape() {
  local s="$1"
  s=${s//&/&amp;}
  s=${s//</&lt;}
  s=${s//>/&gt;}
  s=${s//\"/&quot;}
  s=${s//\'/&apos;}
  printf '%s' "$s"
}

# Text from the phone's web page is untrusted: printable ASCII only, short.
clean_text() { printf '%s' "$1" | LC_ALL=C tr -cd ' -~' | cut -c1-60; }

have_tty() { { : <>/dev/tty; } 2>/dev/null; }

check_secret() {
  local s="$1" i distinct=""
  [[ -n "$s" ]] || die "the SIP password is empty."
  [[ "$s" =~ ^[[:graph:]]+$ && "$s" != *[!\ -~]* ]] ||
    die "the SIP password may only contain ASCII letters, digits and symbols, without spaces."
  for ((i = 0; i < ${#s}; i++)); do
    [[ "$distinct" == *"${s:i:1}"* ]] || distinct+="${s:i:1}"
  done
  if [[ ${#s} -lt 8 || ${#distinct} -lt 4 || "${s,,}" == "vani$EXT" ||
        ( "$s" =~ ^[0-9]+$ && ${#s} -lt 12 ) ]]; then
    die "this SIP password is too easy to guess (anyone on the network could take over extension $EXT and receive its emergency calls).
Set a new one for extension $EXT in Vani: at least 8 characters, not only digits. Then run this again with the same password."
  fi
  [[ ${#s} -le 64 ]] || die "the SIP password is longer than 64 characters."
}

# ---- Arguments ---------------------------------------------------------------
ASSUME_YES=0 CHECK=0 MAC="" SIP_PORT=5060
ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --help|-h) usage; exit 0 ;;
    --yes) ASSUME_YES=1 ;;
    --check) CHECK=1 ;;
    --mac|--port)
      [[ $# -ge 2 ]] || die "$1 needs a value."
      if [[ "$1" == --mac ]]; then MAC="$2"; else SIP_PORT="$2"; fi
      shift ;;
    *) ARGS+=("$1") ;;
  esac
  shift
done
[[ ${#ARGS[@]} -le 5 ]] || { usage >&2; die "too many arguments."; }

PHONE_IP="${ARGS[0]:-192.168.10.201}"
EXT="${ARGS[1]:-1001}"
SECRET="${ARGS[2]:-}"
PBX_IP="${ARGS[3]:-192.168.179.53}"
TFTP_IP="${ARGS[4]:-}"
TIMEZONE="${VANI_PHONE_TIMEZONE:-India Standard Time}"
NTP_SERVER="${VANI_NTP_SERVER:-$PBX_IP}"

valid_ip "$PHONE_IP" || die "phone IP '$PHONE_IP' is not a usable IPv4 address (example: 192.168.10.201)."
[[ "$EXT" =~ ^[0-9]{3,6}$ ]] || die "extension '$EXT' must be 3 to 6 digits (example: 1001)."
case "$EXT" in
  100|101|102|103|700) die "$EXT is a service number, not a desk extension. Use one such as 1001." ;;
esac
valid_host "$PBX_IP" || die "PBX address '$PBX_IP' is not a usable IPv4 address or host name."
[[ "$PBX_IP" != "$PHONE_IP" ]] || die "the phone and the PBX cannot have the same address ($PHONE_IP)."
[[ "$SIP_PORT" =~ ^[1-9][0-9]{0,4}$ ]] && (( SIP_PORT <= 65535 )) || die "SIP port '$SIP_PORT' must be 1 to 65535."
valid_host "$NTP_SERVER" || die "VANI_NTP_SERVER '$NTP_SERVER' is not a usable address."
[[ "$TIMEZONE" =~ ^[A-Za-z0-9][A-Za-z0-9\ ./-]{0,62}$ ]] || die "VANI_PHONE_TIMEZONE '$TIMEZONE' is not a valid Cisco time zone name."

normalize_mac() {
  local m="${1//[:.-]/}"
  m="${m^^}"
  [[ "$m" =~ ^[0-9A-F]{12}$ && "$m" != 000000000000 && "$m" != FFFFFFFFFFFF ]] || return 1
  printf '%s' "$m"
}
if [[ -n "$MAC" ]]; then
  MAC=$(normalize_mac "$MAC") || die "the MAC address must be 12 hex characters (example: 00CCFC4B1405)."
fi

if [[ -z "$TFTP_IP" ]]; then
  TFTP_IP=$(ip -4 route get "$PHONE_IP" 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}' || true)
  [[ -n "$TFTP_IP" ]] || die "could not detect this computer's IP address. Pass it as the 5th argument."
fi
valid_ip "$TFTP_IP" || die "TFTP server IP '$TFTP_IP' is not a usable IPv4 address."

# ---- SIP password --------------------------------------------------------------
# Never printed, and never passed to another program as an argument.
if [[ "$SECRET" == "-" ]]; then
  IFS= read -r SECRET || [[ -n "$SECRET" ]] || die "no SIP password arrived on stdin."
elif [[ -n "$SECRET" ]]; then
  warn "a password typed on the command line can be seen in the process list and shell history. Leave it \"\" to be asked instead."
elif [[ -n "${VANI_SIP_SECRET:-}" ]]; then
  SECRET="$VANI_SIP_SECRET"
elif (( ! CHECK )); then
  have_tty || die "no SIP password given. Use \"-\" to read it from stdin, or set VANI_SIP_SECRET."
  IFS= read -rs -p "SIP password of extension $EXT (as set in Vani): " SECRET </dev/tty 2>/dev/tty || die "cancelled."
  echo >/dev/tty
fi
unset VANI_SIP_SECRET
ARGS=()
if (( ! CHECK )) || [[ -n "$SECRET" ]]; then check_secret "$SECRET"; fi

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TFTP_DIR="${VANI_TFTP_DIR:-$ROOT_DIR/tftp}"
BACKUP_DIR="${VANI_TFTP_BACKUP_DIR:-$ROOT_DIR/backups/tftp}"
TFTP_GROUP="${VANI_TFTP_GROUP:-}"
case "$BACKUP_DIR/" in
  "$TFTP_DIR"/*) die "the backup folder must be outside $TFTP_DIR, or the TFTP server would hand out old passwords." ;;
esac

# ---- Read the phone ------------------------------------------------------------
echo "Reading phone info from http://$PHONE_IP/ ..."
DEV_PAGE="" CURL_RC=0
for path in "CGI/Java/Serviceability?adapter=device.statistics.device" ""; do
  CURL_RC=0
  DEV_PAGE=$(curl -fsS -m 8 --noproxy '*' --max-filesize 1000000 "http://$PHONE_IP/$path" 2>/dev/null | tr -d '\0') || CURL_RC=$?
  [[ -z "$DEV_PAGE" ]] || break
done

# First text after a label, whatever table markup the firmware puts between them.
page_field() {
  printf '%s' "$DEV_PAGE" | tr '\r\n' '  ' | sed -n "s/.*$1</</p" | sed 's/<[^>]*>/\n/g' |
    sed 's/&nbsp;/ /g; s/^[ :]*//; s/ *$//' | sed -n '/./{p;q;}' || true
}
PAGE_MAC=$(normalize_mac "$(page_field 'MAC Address')" || true)
MODEL=$(clean_text "$(page_field 'Model Number')")
PHONE_DN=$(clean_text "$(page_field 'Phone DN')")
LOAD=$(clean_text "$(page_field 'Version')")
LOAD="${LOAD//\*/}"

if [[ -n "$MAC" && -n "$PAGE_MAC" && "$MAC" != "$PAGE_MAC" ]]; then
  die "the phone at $PHONE_IP has MAC $PAGE_MAC, not $MAC. Check the phone IP, or leave the MAC out to use the detected one."
fi
MAC="${MAC:-$PAGE_MAC}"
if [[ -z "$MAC" ]]; then
  case "$CURL_RC" in
    0) reason="its web page does not show a MAC address" ;;
    7) reason="it refused the connection (its web page may be off)" ;;
    22) reason="its web page returned an error" ;;
    28) reason="it did not answer in time" ;;
    127) reason="curl is not installed on this computer" ;;
    *) reason="its web page could not be read (curl error $CURL_RC)" ;;
  esac
  have_tty && (( ! CHECK )) ||
    die "could not detect the MAC of $PHONE_IP: $reason. Give it with --mac (it is printed on the back of the phone)."
  echo "Could not detect the MAC of $PHONE_IP: $reason."
  read -r -p "MAC from the back of the phone (example 00CCFC4B1405): " MAC </dev/tty 2>/dev/tty || die "cancelled."
  MAC=$(normalize_mac "$MAC") || die "the MAC address must be 12 hex characters (example: 00CCFC4B1405)."
fi

SEP="SEP${MAC}"
CFG="$TFTP_DIR/$SEP.cnf.xml"
MODEL="${MODEL:-Cisco IP Phone}"
DEFAULT_LOAD="SIP45.9-3-1SR4-1S"
if [[ ! "$LOAD" =~ ^SIP[A-Za-z0-9._-]+$ ]]; then
  [[ -z "$LOAD" ]] || warn "the phone reports firmware '$LOAD', which is not SIP firmware. The config asks for $DEFAULT_LOAD; the phone needs those firmware files on the TFTP server."
  LOAD="$DEFAULT_LOAD"
fi

# ---- Show the plan and confirm ---------------------------------------------------
config_ext() { sed -n 's/.*<authName>\([^<]*\)<.*/\1/p' "$1" 2>/dev/null | sed -n 1p || true; }

echo
echo "Phone      : $PHONE_IP  ($MODEL, MAC $MAC, now shows ${PHONE_DN:-unknown})"
echo "Extension  : $EXT"
echo "PBX        : $PBX_IP:$SIP_PORT (UDP)"
echo "TFTP server: $TFTP_IP"
echo "Firmware   : $LOAD"
if [[ -e "$CFG" ]]; then
  echo "Config     : REPLACES $CFG (extension $(clean_text "$(config_ext "$CFG")")); the old file is backed up"
else
  echo "Config     : new file $CFG"
fi
echo "Also writes: XMLDefault.cnf.xml, used by every phone that has no config of its own"
for other in "$TFTP_DIR"/SEP*.cnf.xml; do
  [[ -f "$other" && "$other" != "$CFG" ]] || continue
  if [[ "$(config_ext "$other")" == "$EXT" ]]; then
    warn "extension $EXT is already set on another phone ($(basename "$other")). Two phones on one extension push each other off, and calls can miss a desk."
  fi
done
if [[ "$TIMEZONE" == "India Standard Time" ]]; then
  warn "the phone's clock will show 15 minutes BEHIND Nepal time. The published zone lists for this phone have no Nepal zone (UTC+5:45); India (UTC+5:30) is the closest. Use the Vani dashboard for official times."
fi
if (( CHECK )); then echo "Check only: nothing was changed."; exit 0; fi

if (( ! ASSUME_YES )); then
  have_tty || die "not confirmed. Add --yes to run without a question."
  echo
  read -r -p "The phone will use this after its next restart. Write it for $PHONE_IP? [y/N]: " answer </dev/tty 2>/dev/tty || answer=""
  [[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]] || { echo "Cancelled. Nothing was changed."; exit 1; }
fi

# ---- Write -----------------------------------------------------------------------
mkdir -p "$TFTP_DIR" || die "cannot create $TFTP_DIR."
FILE_MODE=600 DIR_MODE=700
if [[ -n "$TFTP_GROUP" ]]; then
  chgrp -- "$TFTP_GROUP" "$TFTP_DIR" || die "cannot give $TFTP_DIR to group '$TFTP_GROUP'. You must be a member of that group."
  FILE_MODE=640 DIR_MODE=750
fi
chmod "$DIR_MODE" "$TFTP_DIR" || die "cannot protect $TFTP_DIR. Is it owned by another user?"

TMP=""
trap '[[ -z "$TMP" ]] || rm -f -- "$TMP" || true' EXIT

# Reads the new content on stdin; backs up a changed file, then replaces it in one step.
install_config() {
  local dest="$1" base backup stamp n=0
  base=$(basename "$dest")
  TMP=$(mktemp "$TFTP_DIR/.new.XXXXXX") || die "cannot write in $TFTP_DIR."
  cat >"$TMP" || die "could not write $dest (disk full?). The old file is unchanged."
  if have python3; then
    python3 -I -c 'import sys, xml.etree.ElementTree as e; e.parse(sys.argv[1])' "$TMP" 2>/dev/null ||
      die "the new $base is not valid XML. The old file is unchanged."
  fi
  [[ -z "$TFTP_GROUP" ]] || chgrp -- "$TFTP_GROUP" "$TMP"
  chmod "$FILE_MODE" "$TMP"
  if [[ -e "$dest" ]] && ! cmp -s "$TMP" "$dest"; then
    mkdir -p "$BACKUP_DIR" && chmod 700 "$BACKUP_DIR" || die "cannot create backup folder $BACKUP_DIR. Nothing was replaced."
    stamp=$(date +%Y%m%d-%H%M%S)
    backup="$BACKUP_DIR/$base.$stamp"
    while [[ -e "$backup" ]]; do n=$((n + 1)); backup="$BACKUP_DIR/$base.$stamp-$n"; done
    cp -- "$dest" "$backup" && chmod 600 "$backup" || die "could not back up $dest. It was not replaced."
    echo "Backup     : $backup"
  fi
  mv -f -- "$TMP" "$dest"
  TMP=""
}

# Keep the phone's SSH password between runs, but never the old "cisco" default.
SSH_PASSWORD="${VANI_PHONE_SSH_PASSWORD:-}"
unset VANI_PHONE_SSH_PASSWORD
if [[ -n "$SSH_PASSWORD" ]]; then
  [[ "$SSH_PASSWORD" =~ ^[A-Za-z0-9]{12,31}$ ]] || die "VANI_PHONE_SSH_PASSWORD must be 12 to 31 letters and digits."
else
  [[ ! -f "$CFG" ]] || SSH_PASSWORD=$(sed -n 's/.*<sshPassword>\([A-Za-z0-9]\{12,31\}\)<.*/\1/p' "$CFG" | sed -n 1p)
  if [[ -z "$SSH_PASSWORD" ]]; then
    SSH_PASSWORD=$(head -c 512 /dev/urandom | LC_ALL=C tr -dc 'A-Za-z0-9')
    SSH_PASSWORD="${SSH_PASSWORD:0:16}"
    [[ ${#SSH_PASSWORD} -eq 16 ]] || die "could not create a random SSH password."
  fi
fi

X_SECRET=$(xml_escape "$SECRET")
X_PBX=$(xml_escape "$PBX_IP")
X_NTP=$(xml_escape "$NTP_SERVER")
X_TIMEZONE=$(xml_escape "$TIMEZONE")

if [[ ! -f "$TFTP_DIR/dialplan.xml" ]]; then
  install_config "$TFTP_DIR/dialplan.xml" <<'XML'
<DIALTEMPLATE>
  <TEMPLATE MATCH="100" Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="101" Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="102" Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="103" Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="10.." Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="7.." Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="*.." Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="*81...." Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="*82...." Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="*83...." Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="9.........." Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="9........." Timeout="0" User="Phone"/>
  <TEMPLATE MATCH="......." Timeout="0" User="Phone"/>
</DIALTEMPLATE>
XML
elif [[ -n "$TFTP_GROUP" ]]; then
  chgrp -- "$TFTP_GROUP" "$TFTP_DIR/dialplan.xml" && chmod 640 "$TFTP_DIR/dialplan.xml" ||
    warn "group '$TFTP_GROUP' may not be able to read dialplan.xml."
fi

install_config "$TFTP_DIR/XMLDefault.cnf.xml" <<XML
<Default>
  <callManagerGroup>
    <members>
      <member priority="0">
        <callManager>
          <ports>
            <ethernetPhonePort>2000</ethernetPhonePort>
            <sipPort>${SIP_PORT}</sipPort>
          </ports>
          <processNodeName>${X_PBX}</processNodeName>
        </callManager>
      </member>
    </members>
  </callManagerGroup>

  <loadInformation8 model="IP Phone 7945">${LOAD}</loadInformation8>
  <authenticationURL></authenticationURL>
  <directoryURL></directoryURL>
  <idleURL></idleURL>
  <informationURL></informationURL>
  <messagesURL></messagesURL>
  <servicesURL></servicesURL>
</Default>
XML

# The phone's own file goes last, so it never points at files that are not there yet.
install_config "$CFG" <<XML
<device>
  <deviceProtocol>SIP</deviceProtocol>
  <sshUserId>admin</sshUserId>
  <sshPassword>${SSH_PASSWORD}</sshPassword>

  <devicePool>
    <dateTimeSetting>
      <dateTemplate>D-M-Y</dateTemplate>
      <timeZone>${X_TIMEZONE}</timeZone>
      <ntps>
        <ntp>
          <name>${X_NTP}</name>
          <ntpMode>Unicast</ntpMode>
        </ntp>
      </ntps>
    </dateTimeSetting>

    <callManagerGroup>
      <members>
        <member priority="0">
          <callManager>
            <ports>
              <ethernetPhonePort>2000</ethernetPhonePort>
              <sipPort>${SIP_PORT}</sipPort>
            </ports>
            <processNodeName>${X_PBX}</processNodeName>
          </callManager>
        </member>
      </members>
    </callManagerGroup>
  </devicePool>

  <sipProfile>
    <sipProxies>
      <backupProxy></backupProxy>
      <backupProxyPort></backupProxyPort>
      <emergencyProxy></emergencyProxy>
      <emergencyProxyPort></emergencyProxyPort>
      <outboundProxy></outboundProxy>
      <outboundProxyPort></outboundProxyPort>
      <registerWithProxy>true</registerWithProxy>
    </sipProxies>

    <sipCallFeatures>
      <cnfJoinEnabled>true</cnfJoinEnabled>
      <callForwardURI>x-cisco-serviceuri-cfwdall</callForwardURI>
      <callPickupURI>x-cisco-serviceuri-pickup</callPickupURI>
      <callPickupListURI>x-cisco-serviceuri-opickup</callPickupListURI>
      <callPickupGroupURI>x-cisco-serviceuri-gpickup</callPickupGroupURI>
      <meetMeServiceURI>x-cisco-serviceuri-meetme</meetMeServiceURI>
      <abbreviatedDialURI>x-cisco-serviceuri-abbrdial</abbreviatedDialURI>
      <rfc2543Hold>false</rfc2543Hold>
      <callHoldRingback>2</callHoldRingback>
      <localCfwdEnable>true</localCfwdEnable>
      <semiAttendedTransfer>true</semiAttendedTransfer>
      <anonymousCallBlock>2</anonymousCallBlock>
      <callerIdBlocking>2</callerIdBlocking>
      <dndControl>0</dndControl>
      <remoteCcEnable>true</remoteCcEnable>
    </sipCallFeatures>

    <sipStack>
      <sipInviteRetx>6</sipInviteRetx>
      <sipRetx>10</sipRetx>
      <timerInviteExpires>180</timerInviteExpires>
      <timerRegisterExpires>300</timerRegisterExpires>
      <timerRegisterDelta>5</timerRegisterDelta>
      <timerKeepAliveExpires>120</timerKeepAliveExpires>
      <timerSubscribeExpires>120</timerSubscribeExpires>
      <timerSubscribeDelta>5</timerSubscribeDelta>
      <timerT1>500</timerT1>
      <timerT2>4000</timerT2>
      <maxRedirects>70</maxRedirects>
      <remotePartyID>true</remotePartyID>
      <userInfo>None</userInfo>
    </sipStack>

    <autoAnswerTimer>1</autoAnswerTimer>
    <autoAnswerAltBehavior>false</autoAnswerAltBehavior>
    <autoAnswerOverride>true</autoAnswerOverride>
    <transferOnhookEnabled>false</transferOnhookEnabled>
    <enableVad>false</enableVad>
    <preferredCodec>g711ulaw</preferredCodec>
    <dtmfAvtPayload>101</dtmfAvtPayload>
    <dtmfDbLevel>3</dtmfDbLevel>
    <dtmfOutofBand>avt</dtmfOutofBand>
    <alwaysUsePrimeLine>false</alwaysUsePrimeLine>
    <alwaysUsePrimeLineVoiceMail>false</alwaysUsePrimeLineVoiceMail>
    <kpml>3</kpml>

    <natEnabled>false</natEnabled>
    <phoneLabel>${EXT}</phoneLabel>
    <stutterMsgWaiting>0</stutterMsgWaiting>
    <callStats>false</callStats>
    <silentPeriodBetweenCallWaitingBursts>10</silentPeriodBetweenCallWaitingBursts>
    <disableLocalSpeedDialConfig>false</disableLocalSpeedDialConfig>

    <startMediaPort>16384</startMediaPort>
    <stopMediaPort>32766</stopMediaPort>

    <sipLines>
      <line button="1">
        <featureID>9</featureID>
        <featureLabel>${EXT}</featureLabel>
        <proxy>USECALLMANAGER</proxy>
        <port>${SIP_PORT}</port>
        <name>${EXT}</name>
        <displayName>${EXT}</displayName>
        <autoAnswer>
          <autoAnswerEnabled>2</autoAnswerEnabled>
        </autoAnswer>
        <callWaiting>3</callWaiting>
        <authName>${EXT}</authName>
        <authPassword>${X_SECRET}</authPassword>
        <sharedLine>false</sharedLine>
        <messageWaitingLampPolicy>1</messageWaitingLampPolicy>
        <messagesNumber>*97</messagesNumber>
        <ringSettingIdle>4</ringSettingIdle>
        <ringSettingActive>5</ringSettingActive>
        <contact>${EXT}</contact>

        <forwardCallInfoDisplay>
          <callerName>true</callerName>
          <callerNumber>true</callerNumber>
          <redirectedNumber>false</redirectedNumber>
          <dialedNumber>true</dialedNumber>
        </forwardCallInfoDisplay>
      </line>
    </sipLines>

    <voipControlPort>${SIP_PORT}</voipControlPort>
    <dscpForAudio>184</dscpForAudio>
    <ringSettingBusyStationPolicy>0</ringSettingBusyStationPolicy>
    <dialTemplate>dialplan.xml</dialTemplate>
  </sipProfile>

  <commonProfile>
    <phonePassword></phonePassword>
    <backgroundImageAccess>true</backgroundImageAccess>
    <callLogBlfEnabled>2</callLogBlfEnabled>
  </commonProfile>

  <loadInformation>${LOAD}</loadInformation>
  <vendorConfig>
    <disableSpeaker>false</disableSpeaker>
    <disableSpeakerAndHeadset>false</disableSpeakerAndHeadset>
    <pcPort>0</pcPort>
    <settingsAccess>1</settingsAccess>
    <garp>0</garp>
    <voiceVlanAccess>0</voiceVlanAccess>
    <videoCapability>0</videoCapability>
    <autoSelectLineEnable>0</autoSelectLineEnable>
    <webAccess>0</webAccess>
    <spanToPCPort>1</spanToPCPort>
    <loggingDisplay>1</loggingDisplay>
    <loadServer></loadServer>
  </vendorConfig>

  <networkLocale>United_States</networkLocale>
  <networkLocaleInfo>
    <name>United_States</name>
    <uid>64</uid>
    <version>1.0.0.0-1</version>
  </networkLocaleInfo>

  <deviceSecurityMode>1</deviceSecurityMode>
  <authenticationURL></authenticationURL>
  <directoryURL></directoryURL>
  <idleURL></idleURL>
  <informationURL></informationURL>
  <messagesURL></messagesURL>
  <proxyServerURL></proxyServerURL>
  <servicesURL></servicesURL>
  <dscpForSCCPPhoneConfig>96</dscpForSCCPPhoneConfig>
  <dscpForSCCPPhoneServices>0</dscpForSCCPPhoneServices>
  <dscpForCm2Dvce>96</dscpForCm2Dvce>
  <transportLayerProtocol>2</transportLayerProtocol>
  <capfAuthMode>0</capfAuthMode>
  <capfList>
    <capf>
      <phonePort>3804</phonePort>
    </capf>
  </capfList>
  <certHash></certHash>
  <encrConfig>false</encrConfig>
</device>
XML

echo
echo "Generated: $CFG"
echo "It holds the SIP and SSH passwords in clear text: only your account${TFTP_GROUP:+ and group $TFTP_GROUP} can read it. Do not commit or share it."
echo
echo "Next:"
echo "  1) Serve TFTP:  ./phone-setup.sh, option 5   (TFTP has no password: stop it when the phone has its config)"
[[ -n "$TFTP_GROUP" ]] || echo "     Using another TFTP server? Run this again with VANI_TFTP_GROUP=<its group> so that it can read the files."
echo "  2) On phone: set TFTP Server 1 = $TFTP_IP, then restart phone"
echo "  3) Verify on PBX: asterisk -rx \"pjsip show contacts\" | grep $EXT"
