#!/usr/bin/env bash
# Install or update the controller as a systemd service.
# Run from the project folder:  sudo ./deploy/install.sh
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo:  sudo ./deploy/install.sh" >&2
  exit 1
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || { echo "Needs Python 3.9 or newer." >&2; exit 1; }

echo "==> Installing pyserial"
apt-get install -y python3-serial >/dev/null

echo "==> Copying app to /opt/minisplit"
install -d -m 755 /opt/minisplit
rm -rf /opt/minisplit/minisplit
cp -r minisplit README.md /opt/minisplit/
find /opt/minisplit -name __pycache__ -prune -exec rm -rf {} +
python3 -m compileall -q /opt/minisplit/minisplit
chown -R root:root /opt/minisplit
chmod -R u=rwX,go=rX /opt/minisplit

echo "==> Installing service"
install -m 644 deploy/minisplit.service /etc/systemd/system/minisplit.service
systemctl daemon-reload
systemctl enable minisplit >/dev/null
systemctl restart minisplit || true   # fails on the first run next to the solar dashboard (port taken); fixed below
sleep 3

CFG=/var/lib/minisplit/config.json
IP=$(hostname -I 2>/dev/null | awk '{print $1}')

# Next to the shed solar dashboard (solar_tesla_charger): that one owns port 8080, the login
# and HTTPS, and shows this page as an add-on tab. So answer only the Pi itself, on 8081, with
# no second login (done once, while the port is still the default; later edits stay), and
# on every run register with the dashboard by dropping deploy/solar-addon.json into its addons/ folder.
SOLAR=""
if systemctl cat sungold-monitor.service >/dev/null 2>&1 && [ -f "$CFG" ]; then
  echo "==> Solar dashboard found: serving through its Mini split tab"
  python3 - "$CFG" <<'PY'
import json, sys
path = sys.argv[1]
cfg = json.load(open(path))
before = dict(cfg)
if cfg.get("http_port", 8080) == 8080:
    cfg.update(listen="127.0.0.1", http_port=8081, password="")
# The solar dashboard has serial adapters of its own (inverter, meter), and /dev/ttyUSB0 is one
# of them. Never poll a guessed port here: wait until the mini split's own adapter is named.
if cfg.get("serial_port", "/dev/ttyUSB0") == "/dev/ttyUSB0":
    cfg["serial_port"] = "/dev/serial/by-id/not-set-yet"
if cfg != before:
    with open(path, "w") as f:      # in place: keeps the service user's ownership and mode
        json.dump(cfg, f, indent=2)
        f.write("\n")
PY
  systemctl restart minisplit
  sleep 3
  SOLAR_DIR=$(systemctl show -p WorkingDirectory --value sungold-monitor)
  if [ -d "$SOLAR_DIR" ]; then
    install -d -o "$(stat -c %U "$SOLAR_DIR")" -g "$(stat -c %G "$SOLAR_DIR")" "$SOLAR_DIR/addons"
    install -m 644 -o "$(stat -c %U "$SOLAR_DIR")" -g "$(stat -c %G "$SOLAR_DIR")" deploy/solar-addon.json "$SOLAR_DIR/addons/minisplit.json"
  fi
  SOLAR=$(python3 -c "import json; print(json.load(open('$CFG'))['listen'] == '127.0.0.1' or '')")
fi
echo
systemctl --no-pager --lines=0 status minisplit | head -3 || true
echo
if [ -n "$SOLAR" ]; then
  echo "Open      : the solar dashboard, Mini split tab (same login; reload the page once)"
else
  if [ -f "$CFG" ]; then
    echo "Web login : admin / $(python3 -c "import json; print(json.load(open('$CFG'))['password'])")"
  fi
  echo "Open      : http://${IP:-<pi-address>}:8080   or   http://$(hostname).local:8080"
fi
echo "Settings  : sudo nano $CFG   then   sudo systemctl restart minisplit"
echo "Logs      : journalctl -u minisplit -f"
ADAPTER=""
for name in $(find /dev/serial/by-id -mindepth 1 -printf '%f\n' 2>/dev/null || true); do
  # not an adapter the solar dashboard is set to, or is reading right now (inverter, meter)
  if [ -n "$SOLAR" ] && grep -qsF "$name" "$SOLAR_DIR/config.json" "$SOLAR_DIR/settings.json" /run/solar/*.json; then
    continue
  fi
  ADAPTER=$name
  break
done
if [ -n "$ADAPTER" ]; then
  echo "Adapter   : $ADAPTER"
  echo "            put /dev/serial/by-id/<that name> in serial_port in the settings file"
else
  echo "Adapter   : none of its own detected yet; plug it in, then check  ls /dev/serial/by-id/"
fi
