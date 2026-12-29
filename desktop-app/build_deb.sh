#!/usr/bin/env bash
# Builds the small browser launcher package. The full desktop app, which pins the
# server certificate, is built with "npm run build:linux".
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG_DIR="$(mktemp -d)"
trap 'rm -rf -- "$PKG_DIR"' EXIT
VERSION="$(sed -n 's/^  "version": "\(.*\)",$/\1/p' "$ROOT_DIR/package.json")"
[ -n "$VERSION" ] || { echo "Could not read the version from package.json" >&2; exit 1; }
OUT_DEB="$ROOT_DIR/dist/vani-clean-phone-launcher_${VERSION}_all.deb"

mkdir -p "$ROOT_DIR/dist"
mkdir -p "$PKG_DIR/DEBIAN"
chmod 755 "$PKG_DIR/DEBIAN"
mkdir -p "$PKG_DIR/usr/bin"
mkdir -p "$PKG_DIR/usr/share/applications"
mkdir -p "$PKG_DIR/usr/share/icons/hicolor/512x512/apps"

cat > "$PKG_DIR/DEBIAN/control" <<EOF
Package: vani-clean-phone-launcher
Version: $VERSION
Section: net
Priority: optional
Architecture: all
Conflicts: vani-clean-phone
Replaces: vani-clean-phone
Maintainer: Vani Emergency PBX
Description: Vani Clean Phone browser launcher
 Opens the Vani phone page in a Chrome, Chromium or Edge window.
EOF

cat > "$PKG_DIR/usr/bin/vani-clean-phone" <<'EOF'
#!/usr/bin/env bash
CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/vani-clean-phone"
CFG_FILE="$CFG_DIR/server_ip"
mkdir -p "$CFG_DIR"

valid_server() {
  [[ "$1" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]]
}

if [ -n "${1:-}" ]; then
  SERVER="$1"
else
  SERVER="$(head -n 1 "$CFG_FILE" 2>/dev/null || true)"
fi
while ! valid_server "$SERVER"; do
  if ! command -v zenity >/dev/null 2>&1; then
    echo "Usage: vani-clean-phone SERVER   (an IP address or name, for example 192.168.1.10)" >&2
    exit 1
  fi
  SERVER="$(zenity --entry --title="Vani Clean Phone" --text="Vani server IP address or name:" --entry-text="localhost")" || exit 0
done
printf '%s\n' "$SERVER" > "$CFG_FILE"

if [ "$SERVER" = "localhost" ] || [ "$SERVER" = "127.0.0.1" ]; then
  URL="http://${SERVER}:8080/phone"
else
  URL="https://${SERVER}:8443/phone"
fi

for b in google-chrome chromium chromium-browser brave-browser microsoft-edge; do
  if command -v "$b" >/dev/null 2>&1; then
    exec "$b" --app="$URL" --class=VaniCleanPhone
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
Comment=Vani emergency softphone
Exec=/usr/bin/vani-clean-phone
Icon=vani-clean-phone
Terminal=false
Categories=Network;Telephony;
StartupWMClass=VaniCleanPhone
EOF

dpkg-deb --root-owner-group --build "$PKG_DIR" "$OUT_DEB"
echo "Built $OUT_DEB"
