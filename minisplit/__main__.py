"""
python3 -m minisplit            run against the real unit
python3 -m minisplit --mock     run against a pretend unit (no hardware needed)

Data and config live in $MINISPLIT_HOME (default ./data). The systemd unit
sets it to /var/lib/minisplit.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import signal
import socket
import sys
import threading
import time
from pathlib import Path

from . import __version__, midea
from .controller import Controller, Store, write_json_atomic
from .web import make_server

log = logging.getLogger("minisplit")

DEFAULT_CONFIG = {
    "serial_port": "/dev/ttyUSB0",  # better: the /dev/serial/by-id/... path
    "listen": "0.0.0.0",
    "http_port": 8080,
    "password": "",                 # generated on first run; "" turns login off
    "allowed_hosts": [],            # extra host names you browse to (IPs and <hostname>.local always work)
    "poll_seconds": 5,
    "beep": False,
    "display_fahrenheit": True,
    "history_days": 365,
    "power_format": "auto",         # auto / bcd / binary
    "freeze_safety_f": 46,          # room colder than this and the unit not heating: Freeze guard on. 0 = never
}


def load_config(path: Path) -> dict:
    """Create the config on first run (with a random password), then validate it."""
    if not path.exists():
        cfg = dict(DEFAULT_CONFIG, password=secrets.token_urlsafe(9))
        write_json_atomic(path, cfg)
        log.warning("created %s — web login is admin / %s", path, cfg["password"])
    try:
        user = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        sys.exit(f"config.json is not valid JSON: {e}")
    if not isinstance(user, dict):
        sys.exit("config.json must be a JSON object")
    unknown = set(user) - set(DEFAULT_CONFIG)
    if unknown:
        log.warning("ignoring unknown config keys: %s", ", ".join(sorted(unknown)))
    cfg = {**DEFAULT_CONFIG, **{k: v for k, v in user.items() if k in DEFAULT_CONFIG}}

    def need(ok: bool, msg: str):
        if not ok:
            sys.exit(f"config.json: {msg}")
    need(isinstance(cfg["serial_port"], str) and cfg["serial_port"], "serial_port must be a path")
    need(isinstance(cfg["http_port"], int) and 1 <= cfg["http_port"] <= 65535, "http_port must be 1-65535")
    need(isinstance(cfg["password"], str), "password must be a string")
    need(isinstance(cfg["allowed_hosts"], list) and all(isinstance(h, str) for h in cfg["allowed_hosts"]),
         "allowed_hosts must be a list of names")
    need(isinstance(cfg["poll_seconds"], (int, float)) and 2 <= cfg["poll_seconds"] <= 60, "poll_seconds must be 2-60")
    need(isinstance(cfg["history_days"], int) and 1 <= cfg["history_days"] <= 3650, "history_days must be 1-3650")
    need(cfg["power_format"] in ("auto", "bcd", "binary"), "power_format must be auto, bcd or binary")
    fs = cfg["freeze_safety_f"]
    need(isinstance(fs, (int, float)) and not isinstance(fs, bool) and (fs == 0 or 35 <= fs <= 60),
         "freeze_safety_f must be 35-60 (°F), or 0 to turn it off")
    if not cfg["password"] and cfg["listen"] not in ("127.0.0.1", "::1", "localhost"):
        log.warning("no password set: anyone on your network can control the unit")
    return cfg


def sd_notify(message: str) -> None:
    """Tell systemd we're ready / still alive (no-op outside systemd)."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(message.encode())
    except OSError:
        pass


def watchdog_loop(ctl: Controller, stop: threading.Event) -> None:
    """Ping systemd only while both worker threads are making progress."""
    while not stop.wait(20):
        now = time.monotonic()
        if all(now - t < 90 for t in ctl.heartbeat.values()):
            sd_notify("WATCHDOG=1")
        else:
            log.error("a worker thread is stuck; letting systemd restart us")


def main() -> None:
    ap = argparse.ArgumentParser(prog="minisplit")
    ap.add_argument("--mock", action="store_true", help="use a pretend unit instead of the serial port")
    ap.add_argument("--debug", action="store_true", help="log every frame sent and received")
    ap.add_argument("--home", help="data directory (default $MINISPLIT_HOME or ./data)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    home = Path(args.home or os.environ.get("MINISPLIT_HOME") or "data").resolve()
    home.mkdir(parents=True, exist_ok=True)
    cfg = load_config(home / "config.json")

    transport = None
    if args.mock:
        from .fake_ac import FakeSerial
        transport = FakeSerial()
    ac = midea.MideaAC(cfg["serial_port"], beep=cfg["beep"],
                       fahrenheit_display=cfg["display_fahrenheit"], transport=transport)
    ac.power_format = cfg["power_format"]
    ctl = Controller(ac, Store(home), cfg, home)
    ctl.note(f"Controller {__version__} started" + (" (mock unit)" if args.mock else ""))

    try:
        httpd = make_server(ctl, cfg)
    except OSError as e:
        sys.exit(f"can't listen on {cfg['listen']}:{cfg['http_port']} ({e.strerror}); is another copy running?")
    stop = threading.Event()
    threads = [threading.Thread(target=ctl.poll_loop, name="poll", daemon=True),
               threading.Thread(target=ctl.schedule_loop, name="schedule", daemon=True),
               threading.Thread(target=watchdog_loop, args=(ctl, stop), name="watchdog", daemon=True)]
    for t in threads:
        t.start()

    def shutdown(signum, _frame):
        log.info("stopping (signal %s)", signum)
        stop.set()
        ctl.stop()
        threading.Thread(target=httpd.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    log.info("listening on http://%s:%s", cfg["listen"], cfg["http_port"])
    sd_notify("READY=1")
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        ac.close()
        log.info("stopped")


if __name__ == "__main__":
    main()
