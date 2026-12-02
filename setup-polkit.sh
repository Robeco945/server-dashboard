#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
install -m 0644 "$DIR/polkit/50-server-dashboard.rules" /etc/polkit-1/rules.d/50-server-dashboard.rules
systemctl restart polkit
echo "Installed polkit rule for shelf.service."
