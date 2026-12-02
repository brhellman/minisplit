#!/usr/bin/env bash
# Remove the service and app. Keeps your data unless you pass --purge.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo" >&2; exit 1; }
systemctl disable --now minisplit 2>/dev/null || true
rm -f /etc/systemd/system/minisplit.service
# the tab in the shed solar dashboard, if this was registered as its add-on
SOLAR_DIR=$(systemctl show -p WorkingDirectory --value sungold-monitor 2>/dev/null || true)
[ -n "$SOLAR_DIR" ] && rm -f "$SOLAR_DIR/addons/minisplit.json"
systemctl daemon-reload
rm -rf /opt/minisplit
if [ "${1:-}" = "--purge" ]; then
  rm -rf /var/lib/private/minisplit /var/lib/minisplit
  echo "Removed app and data."
else
  echo "Removed app. Data kept in /var/lib/minisplit (use --purge to delete)."
fi
