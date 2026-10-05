#!/usr/bin/env bash
set -euo pipefail

# Run this as your normal user (NOT with sudo in front).
# It asks for sudo itself where that is needed.
if [ "$(id -u)" -eq 0 ]; then
  echo "ERROR: run this script as your normal user, not with sudo."
  echo "Usage: ./install_headless.sh"
  exit 1
fi

# Works for any username. Raspberry Pi OS Bookworm no longer has a fixed 'pi'
# user: the first-boot wizard lets you choose your own name.
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="$(id -un)"
RUN_GROUP="$(id -gn)"
SERVICE_NAME="crypto-scanner.service"
SERVICE_PATH="/etc/systemd/system/$SERVICE_NAME"
VENV_DIR="$APP_DIR/venv"
SCANNER="scanner_headless.py"
# --no-service: install everything but leave systemd alone (run it by hand instead).
NO_SERVICE=0
[ "${1:-}" = "--no-service" ] && NO_SERVICE=1

echo "Installing into: $APP_DIR (user: $RUN_USER)"

echo "[1/7] Installing system packages..."
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip sqlite3

echo "[2/7] Checking project files..."
missing=0
for f in "$SCANNER" scanner_core.py secrets_store.py scanner_admin.py config_editor.py crypto-scanner.service.template; do
  if [ ! -f "$APP_DIR/$f" ]; then
    echo "  MISSING: $f"
    missing=1
  fi
done
if [ "$missing" -ne 0 ]; then
  echo "ERROR: copy all files to $APP_DIR first, then run this script again."
  exit 1
fi

echo "[3/7] Creating the virtual environment..."
if [ ! -d "$VENV_DIR" ]; then
  python3 -m venv "$VENV_DIR"
fi

echo "[4/7] Installing Python packages..."
"$VENV_DIR/bin/pip" install --upgrade pip
"$VENV_DIR/bin/pip" install requests websocket-client python-dotenv cryptography

echo "[5/7] Telegram credentials (stored encrypted)..."
if [ -f "$APP_DIR/.env" ]; then
  chmod 600 "$APP_DIR/.env"
  # Encryption is the standard: convert any plain credentials left from before.
  "$VENV_DIR/bin/python" "$APP_DIR/secrets_store.py" encrypt | sed 's/^/  /'
fi
"$VENV_DIR/bin/python" "$APP_DIR/secrets_store.py" status | sed 's/^/  /'

if [ "$NO_SERVICE" -eq 1 ]; then
  echo "[6/7] Skipping the service (--no-service)."
  echo "Done. Start it by hand with: cd $APP_DIR && ./venv/bin/python $SCANNER"
  exit 0
fi

echo "[6/7] Installing the service file..."
sed -e "s|__APP_DIR__|$APP_DIR|g" \
    -e "s|__USER__|$RUN_USER|g" \
    -e "s|__GROUP__|$RUN_GROUP|g" \
    "$APP_DIR/crypto-scanner.service.template" | sudo tee "$SERVICE_PATH" > /dev/null

echo "[7/7] Enabling and starting the service..."
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE_NAME"
sudo systemctl restart "$SERVICE_NAME"
sleep 3
sudo systemctl status "$SERVICE_NAME" --no-pager || true

printf '\nUseful commands:\n'
echo "  Follow the logs:     journalctl -u $SERVICE_NAME -f"
echo "  Stop the service:    sudo systemctl stop $SERVICE_NAME"
echo "  Restart the service: sudo systemctl restart $SERVICE_NAME"
echo "  Change settings:     cd $APP_DIR && ./venv/bin/python config_editor.py"
echo "  Telegram details:    cd $APP_DIR && ./venv/bin/python secrets_store.py set"
echo "  After changing:      sudo systemctl restart $SERVICE_NAME"
