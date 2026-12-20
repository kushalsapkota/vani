#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG_DIR="$(mktemp -d)"
OUT_DEB="$ROOT_DIR/dist/vani-clean-phone_1.0.0_amd64.deb"

mkdir -p "$ROOT_DIR/dist"
mkdir -p "$PKG_DIR/DEBIAN"
chmod 755 "$PKG_DIR/DEBIAN"
mkdir -p "$PKG_DIR/usr/bin"
mkdir -p "$PKG_DIR/usr/share/applications"
mkdir -p "$PKG_DIR/usr/share/icons/hicolor/512x512/apps"

cat > "$PKG_DIR/DEBIAN/control" <<'EOF'
Package: vani-clean-phone
Version: 1.0.0
Section: net
Priority: optional
Architecture: amd64
Maintainer: Vani Emergency PBX
Description: Vani Clean Phone - 24/7 Nepal Police & Emergency SIP Softphone
 Standalone desktop launcher for Vani Clean Phone with system integration.
EOF

cat > "$PKG_DIR/usr/bin/vani-clean-phone" <<'EOF'
#!/usr/bin/env bash
CFG_DIR="${HOME}/.config/vani-clean-phone"
CFG_FILE="${CFG_DIR}/server_ip"
mkdir -p "$CFG_DIR"

if [ -n "${1:-}" ]; then
  echo "$1" > "$CFG_FILE"
fi

if [ ! -f "$CFG_FILE" ]; then
  if command -v zenity >/dev/null 2>&1; then
    IP="$(zenity --entry --title="Vani Clean Phone" --text="Enter Vani Server IP (or localhost):" --entry-text="localhost" || true)"
    [ -n "$IP" ] && echo "$IP" > "$CFG_FILE"
  else
    echo "localhost" > "$CFG_FILE"
  fi
fi

SERVER_IP="$(cat "$CFG_FILE" 2>/dev/null || echo localhost)"
if [ "$SERVER_IP" = "localhost" ] || [ "$SERVER_IP" = "127.0.0.1" ]; then
  URL="http://${SERVER_IP}:8080/phone"
else
  URL="https://${SERVER_IP}:8443/phone"
fi

for b in google-chrome chromium chromium-browser brave-browser microsoft-edge; do
  if command -v "$b" >/dev/null 2>&1; then
    exec "$b" --app="$URL" --class=VaniCleanPhone --ignore-certificate-errors
  fi
done

exec xdg-open "$URL"
EOF
chmod 755 "$PKG_DIR/usr/bin/vani-clean-phone"

cp "$ROOT_DIR/icon.png" "$PKG_DIR/usr/share/icons/hicolor/512x512/apps/vani-clean-phone.png"

cat > "$PKG_DIR/usr/share/applications/vani-clean-phone.desktop" <<'EOF'
[Desktop Entry]
Version=1.0
Type=Application
Name=Vani Clean Phone
Comment=Nepal Police & Emergency Services Softphone
Exec=/usr/bin/vani-clean-phone
Icon=vani-clean-phone
Terminal=false
Categories=Network;Telephony;
StartupWMClass=VaniCleanPhone
EOF

dpkg-deb --build "$PKG_DIR" "$OUT_DEB"
rm -rf "$PKG_DIR"
echo "Built $OUT_DEB"
