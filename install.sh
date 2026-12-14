#!/usr/bin/env bash
# Installe printcam sur un Raspberry Pi (Raspberry Pi OS / Debian Bookworm ou Trixie).
# À lancer depuis le dossier du dépôt, avec l'utilisateur qui fera tourner le service :
#   ./install.sh
set -euo pipefail

USER_NAME="$(id -un)"
HOME_DIR="$(eval echo "~$USER_NAME")"
DEST="$HOME_DIR/printcam"
REPO="$(cd "$(dirname "$0")" && pwd)"

echo "==> Paquets"
sudo apt-get update
sudo apt-get install -y python3 python3-paho-mqtt ffmpeg rpicam-apps

echo "==> Fichiers dans $DEST"
mkdir -p "$DEST" "$HOME_DIR/videos" "$HOME_DIR/printcam_frames"
install -m 755 "$REPO/printcam/printcam.py" "$DEST/printcam.py"
if [ ! -f "$DEST/config.json" ]; then
  sed -e "s#/home/pi#$HOME_DIR#g" "$REPO/printcam/config.example.json" > "$DEST/config.json"
  chmod 600 "$DEST/config.json"
  echo "   config.json créé : remplis ip, serial et access_code avant de démarrer."
fi

echo "==> Service systemd"
sed -e "s#/home/pi#$HOME_DIR#g" -e "s#^User=pi#User=$USER_NAME#" \
  "$REPO/systemd/printcam.service" | sudo tee /etc/systemd/system/printcam.service > /dev/null
sudo systemctl daemon-reload
sudo systemctl enable printcam.service

echo
echo "Terminé. Après avoir rempli $DEST/config.json :"
echo "  sudo systemctl start printcam"
echo "  journalctl -u printcam -f"
