#!/usr/bin/env bash
# Guided setup for the mini split controller. Run it on the Raspberry Pi, in this folder:
#
#   sudo ./setup.sh             ask the questions below, install, then apply your answers
#   ./setup.sh --dry-run        ask, show what would be done, change nothing (no sudo needed)
#
# It asks for the few things an install needs: which USB adapter goes to the indoor unit,
# the web page's port and password, the freeze-safety temperature and the Pi's time zone.
# Press Enter to keep the value shown in [brackets]. Running it again shows your current
# values, so it is safe to repeat; schedules and history are never touched.
#
# The installing itself is done by deploy/install.sh, which this runs for you. Your answers
# end up in /var/lib/minisplit/config.json (readable by root only). Nothing leaves the Pi.

set -euo pipefail
cd "$(dirname "$0")"

CFG=${MINISPLIT_CFG:-/var/lib/minisplit/config.json}   # where the service keeps its settings
ADAPTERS=${MINISPLIT_ADAPTERS:-/dev/serial/by-id}      # stable names of the USB serial adapters

DRY_RUN=""
case "${1:-}" in
  "") ;;
  --dry-run) DRY_RUN=1 ;;
  *) echo "usage: sudo ./setup.sh [--dry-run]"; exit 1 ;;
esac
if [ -z "$DRY_RUN" ] && [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo:  sudo ./setup.sh     (or ./setup.sh --dry-run to only look)"
  exit 1
fi
[ -t 0 ] || { echo "setup.sh asks questions, so run it in a terminal (deploy/install.sh asks nothing)"; exit 1; }

# current KEY DEFAULT: the value in the existing settings file, else DEFAULT.
current() {
  python3 - "$CFG" "$1" "$2" <<'PY'
import json, sys
path, key, default = sys.argv[1:4]
try:
    print(json.load(open(path)).get(key, default))
except (OSError, ValueError):
    print(default)
PY
}

say() { printf '\n%s\n' "$*"; }

# Next to the shed solar dashboard (solar_tesla_charger) this page is one of its tabs: the
# dashboard owns the port, the login and HTTPS, so those two questions are skipped.
SOLAR_DIR=""
if systemctl cat sungold-monitor.service >/dev/null 2>&1; then
  SOLAR_DIR=$(systemctl show -p WorkingDirectory --value sungold-monitor)
fi

echo "Mini split controller setup. Press Enter to keep a value shown in [brackets]."

# ---------------------------------------------------------------- 1. the USB adapter
say "1. The USB serial adapter that goes to the indoor unit"
PORT=$(current serial_port "")
case "$PORT" in /dev/ttyUSB0 | */not-set-yet) PORT="" ;; esac   # placeholders, not a choice
names=()
if [ -d "$ADAPTERS" ]; then
  while IFS= read -r name; do names+=("$name"); done < <(find "$ADAPTERS" -mindepth 1 -printf '%f\n' | sort)
fi
if [ ${#names[@]} -eq 0 ]; then
  echo "   No USB serial adapter is plugged in right now. That is fine: plug it in later and"
  echo "   run this again."
else
  for i in "${!names[@]}"; do
    note=""
    if [ -n "$SOLAR_DIR" ] && grep -qsF "${names[$i]}" "$SOLAR_DIR/config.json" "$SOLAR_DIR/settings.json" /run/solar/*.json; then
      note="   <- used by the solar dashboard, not this one"
    fi
    [ "$ADAPTERS/${names[$i]}" = "$PORT" ] && note="   <- current"
    printf '   %d) %s%s\n' "$((i + 1))" "${names[$i]}" "$note"
  done
  echo "   Not sure which? Unplug the mini split's adapter, run this again, and see which name goes."
  while true; do
    read -r -p "   Number of the adapter, or Enter to ${PORT:+keep the current one}${PORT:-decide later}: " answer
    [ -z "$answer" ] && break
    if [[ "$answer" =~ ^[0-9]+$ ]] && [ "$answer" -ge 1 ] && [ "$answer" -le ${#names[@]} ]; then
      PORT="$ADAPTERS/${names[$((answer - 1))]}"
      break
    fi
    echo "   Please give a number from the list."
  done
fi

# ---------------------------------------------------------------- 2. port and password
HTTP_PORT=""
PASSWORD=""        # empty = keep what is there (a random one is made on the first install)
if [ -n "$SOLAR_DIR" ]; then
  say "2. Web page"
  echo "   The solar dashboard is on this Pi, so this page becomes its \"Mini split\" tab, behind"
  echo "   the dashboard's own login. No port or password to choose."
else
  say "2. Web page"
  echo "   The page is served at http://<this Pi>:PORT, with the user name admin."
  HTTP_PORT=$(current http_port 8080)
  while true; do
    read -r -p "   Port [$HTTP_PORT]: " answer
    answer=${answer:-$HTTP_PORT}
    if [[ "$answer" =~ ^[0-9]+$ ]] && [ "$answer" -ge 1 ] && [ "$answer" -le 65535 ]; then
      HTTP_PORT=$answer
      break
    fi
    echo "   A port is a number from 1 to 65535."
  done
  echo "   Password: press Enter to keep the current one (the first install makes a random one"
  echo "   and shows it), or type your own, 8 characters or more. It is not shown as you type."
  while true; do
    read -r -s -p "   New password: " PASSWORD; echo
    [ -z "$PASSWORD" ] && break
    if [ ${#PASSWORD} -lt 8 ]; then
      echo "   Too short: 8 characters or more."
      continue
    fi
    read -r -s -p "   Once more: " again; echo
    [ "$PASSWORD" = "$again" ] && break
    echo "   Those two did not match."
  done
fi

# ---------------------------------------------------------------- 3. freeze safety
say "3. Freeze safety"
echo "   If the room gets colder than this (in °F) while the unit is not heating, the controller"
echo "   turns the unit's Freeze guard on, whoever switched it off. 35 to 60, or 0 for never."
FREEZE=$(current freeze_safety_f 46)
while true; do
  read -r -p "   Temperature [$FREEZE]: " answer
  answer=${answer:-$FREEZE}
  if [[ "$answer" =~ ^[0-9]+$ ]] && { [ "$answer" -eq 0 ] || { [ "$answer" -ge 35 ] && [ "$answer" -le 60 ]; }; }; then
    FREEZE=$answer
    break
  fi
  echo "   A whole number from 35 to 60, or 0."
done

# ---------------------------------------------------------------- 4. time zone
say "4. Time zone"
echo "   Schedules run on the Pi's clock. For example America/New_York or Europe/London"
echo "   (all of them: timedatectl list-timezones)."
ZONE_NOW=$(timedatectl show -p Timezone --value 2>/dev/null || echo UTC)
ZONE=$ZONE_NOW
while true; do
  read -r -p "   Time zone [$ZONE_NOW]: " answer
  answer=${answer:-$ZONE_NOW}
  if [ "$answer" = "$ZONE_NOW" ] || timedatectl list-timezones 2>/dev/null | grep -qx "$answer"; then
    ZONE=$answer
    break
  fi
  echo "   Not a time zone this Pi knows."
done

# ---------------------------------------------------------------- confirm
say "This is what will be done:"
echo "   adapter        ${PORT:-(decide later)}"
if [ -z "$SOLAR_DIR" ]; then
  echo "   web port       $HTTP_PORT"
  echo "   password       $([ -n "$PASSWORD" ] && echo "the one you typed" || echo "keep (or make a random one on the first install)")"
else
  echo "   web page       a tab of the solar dashboard"
fi
echo "   freeze safety  $([ "$FREEZE" -eq 0 ] && echo off || echo "$FREEZE °F")"
echo "   time zone      $ZONE"

if [ -n "$DRY_RUN" ]; then
  say "Dry run: nothing was changed."
  exit 0
fi
echo
read -r -p "Install and apply? [y]: " answer
case "${answer:-y}" in
  y | Y | yes) ;;
  *) echo "Nothing was changed."; exit 0 ;;
esac

# ---------------------------------------------------------------- do it
[ "$ZONE" = "$ZONE_NOW" ] || timedatectl set-timezone "$ZONE"

# Installs or updates the service. The first start creates the settings file.
./deploy/install.sh

for _ in $(seq 1 10); do [ -f "$CFG" ] && break; sleep 1; done
[ -f "$CFG" ] || { echo "The service did not create $CFG; see: journalctl -u minisplit -n 30"; exit 1; }

# Put the answers into the settings file, in place, so it keeps its owner and mode.
SETUP_PORT=$PORT SETUP_HTTP_PORT=$HTTP_PORT SETUP_PASSWORD=$PASSWORD SETUP_FREEZE=$FREEZE python3 - "$CFG" <<'PY'
import json, os, sys
path = sys.argv[1]
cfg = json.load(open(path))
if os.environ["SETUP_PORT"]:
    cfg["serial_port"] = os.environ["SETUP_PORT"]
if os.environ["SETUP_HTTP_PORT"]:
    cfg["http_port"] = int(os.environ["SETUP_HTTP_PORT"])
if os.environ["SETUP_PASSWORD"]:
    cfg["password"] = os.environ["SETUP_PASSWORD"]
cfg["freeze_safety_f"] = int(os.environ["SETUP_FREEZE"])
with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
PY
systemctl restart minisplit
sleep 3

say "Done. Your answers are applied:"
systemctl --no-pager --lines=0 status minisplit | head -3 || true
if [ -n "$SOLAR_DIR" ]; then
  echo "   Open     : the solar dashboard, Mini split tab (reload the page once)"
else
  echo "   Open     : http://$(hostname).local:${HTTP_PORT}   user admin"
  echo "   Password : $([ -n "$PASSWORD" ] && echo "the one you typed" || python3 -c "import json; print(json.load(open('$CFG'))['password'])")"
fi
[ -n "$PORT" ] || echo "   Adapter  : not chosen yet. Plug it in and run sudo ./setup.sh again."
echo "   Logs     : journalctl -u minisplit -f"
