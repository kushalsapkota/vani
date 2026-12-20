#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ICON_PATH="$ROOT_DIR/vani/static/icon-192.png"
URL="${1:-http://localhost:8080/phone}"

BROWSER=""
for b in google-chrome chromium chromium-browser brave-browser microsoft-edge; do
  if command -v "$b" >/dev/null 2>&1; then
    BROWSER="$(command -v "$b")"
    break
  fi
done

if [ -z "$BROWSER" ]; then
  EXEC_CMD="xdg-open $URL"
else
  EXEC_CMD="$BROWSER --app=$URL --class=VaniCleanPhone"
fi

mkdir -p "$HOME/.local/share/applications"
DESKTOP_FILE="$HOME/.local/share/applications/vani-clean-phone.desktop"

cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=Vani Clean Phone
Comment=Nepal Police & Emergency Services Softphone
Exec=$EXEC_CMD
Icon=$ICON_PATH
Terminal=false
Categories=Network;Telephony;
StartupWMClass=VaniCleanPhone
EOF

chmod +x "$DESKTOP_FILE"
mkdir -p "$HOME/.config/autostart"
cp "$DESKTOP_FILE" "$HOME/.config/autostart/vani-clean-phone.desktop"
if [ -d "$HOME/Desktop" ]; then
  cp "$DESKTOP_FILE" "$HOME/Desktop/Vani Clean Phone.desktop"
  chmod +x "$HOME/Desktop/Vani Clean Phone.desktop"
fi

echo "Installed Linux GUI shortcut: $DESKTOP_FILE"
echo "Enabled 24/7 login autostart: $HOME/.config/autostart/vani-clean-phone.desktop"
echo "You can now launch 'Vani Clean Phone' from your Applications menu or Desktop!"
