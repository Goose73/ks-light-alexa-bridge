#!/usr/bin/env bash
# Deploy the KS Light Alexa bridge on the Raspberry Pi (run on the Pi).
# Usage: bash install-pi.sh [source-dir]
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="${1:-$HERE}"
DEST=/home/pihub/ks-alexa-bridge

echo "Installing KS Light Alexa bridge to $DEST"
install -d "$DEST/skill" "$DEST/tests"
install -m 644 "$SRC/ks_bridge.py" "$DEST/ks_bridge.py"
install -m 644 "$SRC/skill/interaction-model-en-GB.json" "$DEST/skill/interaction-model-en-GB.json"
install -m 644 "$SRC/config.example.json" "$DEST/config.example.json"
install -m 644 "$SRC/tests/test_ks_bridge.py" "$DEST/tests/test_ks_bridge.py"
[ -f "$DEST/config.json" ] || install -m 644 "$SRC/config.example.json" "$DEST/config.json"
[ -f "$DEST/state.json" ] || echo '{"on": false, "r": 255, "g": 255, "b": 255, "brightness": 100}' > "$DEST/state.json"
chown -R pihub:pihub "$DEST"

echo "Running unit tests"
runuser -u pihub -- python3 -m unittest discover -s "$DEST/tests" -q

echo "Installing systemd service"
install -m 644 "$SRC/ks-light-bridge.service" /etc/systemd/system/ks-light-bridge.service
systemctl daemon-reload
systemctl enable ks-light-bridge.service
systemctl restart ks-light-bridge.service
sleep 2
systemctl --no-pager --full status ks-light-bridge.service | head -n 16 || true
echo "Health check:"
curl -sS --max-time 5 http://127.0.0.1:8791/health || true
echo
