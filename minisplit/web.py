"""
HTTP server: serves the page and a small JSON API. Standard library only.

Security model (LAN appliance, plain HTTP):
  * HTTP Basic auth (user "admin"), constant-time compare, 1 s delay on a wrong password.
  * Host header allow-list, so a DNS-rebinding page can't talk to the Pi.
  * POSTs must be application/json and same-origin, so another website open in a
    browser on your network can't send commands (CSRF).
  * Strict Content-Security-Policy, no inline script, no framing.
  * Request bodies capped at 64 KB; every input validated in controller.py.
"""
from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import logging
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import controller as c

log = logging.getLogger("minisplit.web")

STATIC = Path(__file__).resolve().parent / "static"
FILES = {                                   # the only files ever served
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
MAX_BODY = 64 * 1024

SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'self'; "
                                "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
                                "form-action 'none'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
}


class HTTPError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def allowed_host_names(cfg: dict) -> set:
    name = socket.gethostname().lower()
    return {"localhost", name, f"{name}.local", *(h.lower() for h in cfg.get("allowed_hosts", []))}


def host_ok(host_header: str | None, names: set) -> bool:
    if not host_header:
        return False
    host = host_header.strip().lower()
    if host.startswith("["):                    # [ipv6]:port
        host = host[1:host.find("]")] if "]" in host else host
    elif host.count(":") == 1:
        host = host.rsplit(":", 1)[0]
    try:
        ipaddress.ip_address(host)
        return True                             # numeric IPs can't be DNS-rebound
    except ValueError:
        return host in names


def make_server(ctl: c.Controller, cfg: dict) -> ThreadingHTTPServer:
    files = {path: ((STATIC / name).read_bytes(), ctype) for path, (name, ctype) in FILES.items()}
    names = allowed_host_names(cfg)
    expected = None
    if cfg.get("password"):
        expected = ("Basic " + base64.b64encode(f"admin:{cfg['password']}".encode()).decode()).encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "minisplit"
        sys_version = ""
        timeout = 20                            # drop stalled connections

        def log_message(self, fmt, *args):
            log.debug("%s " + fmt, self.address_string(), *args)

        # -- responses ------------------------------------------------------
        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in {**SECURITY_HEADERS, **(extra or {})}.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, obj, code: int = 200, extra: dict | None = None):
            self._send(code, json.dumps(obj).encode(), "application/json", extra)

        # -- checks ---------------------------------------------------------
        def _check_common(self):
            if not host_ok(self.headers.get("Host"), names):
                raise HTTPError(421, "unknown host name; add it to allowed_hosts in config.json")
            if expected is None:
                return
            given = (self.headers.get("Authorization") or "").encode()
            if hmac.compare_digest(given, expected):
                return
            if given:
                time.sleep(1.0)                 # slow down password guessing
            raise HTTPError(401, "login required")

        def _check_post(self):
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                raise HTTPError(415, "send JSON")
            site = self.headers.get("Sec-Fetch-Site")
            if site and site not in ("same-origin", "none"):
                raise HTTPError(403, "cross-site request refused")
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
                raise HTTPError(403, "cross-site request refused")

        def _body(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise HTTPError(400, "bad Content-Length") from None
            if length < 0:              # read(-1) would read until the client hangs up, past the cap
                raise HTTPError(400, "bad Content-Length")
            if length > MAX_BODY:
                raise HTTPError(413, "request too large")
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, UnicodeDecodeError):
                raise HTTPError(400, "invalid JSON") from None
            if not isinstance(body, dict):
                raise HTTPError(400, "expected a JSON object")
            return body

        # -- dispatch -------------------------------------------------------
        def _handle(self, fn):
            try:
                self._check_common()
                fn()
            except HTTPError as e:
                extra = {"WWW-Authenticate": 'Basic realm="Mini split", charset="UTF-8"'} if e.code == 401 else None
                self._json({"error": str(e)}, e.code, extra)
            except ValueError as e:
                self._json({"error": str(e)}, 400)
            except ConnectionError as e:
                self._json({"error": str(e)}, 503)
            except Exception:
                log.exception("request failed: %s %s", self.command, self.path)
                self._json({"error": "internal error, see the service log"}, 500)

        def do_GET(self):
            self._handle(self._get)

        def do_HEAD(self):
            self._handle(self._get)

        def do_POST(self):
            self._handle(self._post)

        def _get(self):
            url = urlparse(self.path)
            q = parse_qs(url.query)
            if url.path in files:
                body, ctype = files[url.path]
                self._send(200, body, ctype)
            elif url.path == "/api/state":
                self._json(ctl.snapshot())
            elif url.path == "/api/history":
                hours = c._number(q.get("hours", ["24"])[0], "hours")
                self._json(ctl.history(min(max(hours, 1), 24 * 31)))
            elif url.path == "/api/energy":
                days = int(c._number(q.get("days", ["14"])[0], "days"))
                self._json(ctl.energy(min(max(days, 1), 90)))
            else:
                raise HTTPError(404, "not found")

        def _post(self):
            self._check_post()
            body = self._body()
            path = urlparse(self.path).path
            if path == "/api/control":
                ctl.apply("Manual", **c.clean_control(body))
            elif path == "/api/schedules":
                ctl.store.set("schedules", c.clean_schedules(body.get("schedules")))
                ctl.note("Schedules saved")
            elif path == "/api/schedules_enabled":
                on = body.get("enabled")
                if not isinstance(on, bool):
                    raise ValueError("enabled must be true or false")
                ctl.store.set("schedules_enabled", on)
                ctl.note("Schedules resumed" if on else "Schedules paused (hold)")
            elif path == "/api/resume":
                latest = ctl.latest_schedule()
                if not latest:
                    raise ValueError("No schedule has run yet this week")
                ctl.store.set("schedules_enabled", True)
                ctl.apply_schedule(latest[1], "Resumed")
            elif path == "/api/off_timer":
                minutes = c.clean_minutes(body.get("minutes", 0))
                ctl.store.set("off_at", time.time() + minutes * 60 if minutes > 0 else None)
                ctl.note(f"Off timer set for {minutes:g} min" if minutes > 0 else "Off timer cancelled")
            elif path == "/api/self_clean":
                start = body.get("start", True)
                if not isinstance(start, bool):
                    raise ValueError("start must be true or false")
                ctl.start_self_clean("Manual", start)
            elif path == "/api/settings":
                if "price_per_kwh" in body:
                    ctl.store.set("price_per_kwh", c.clean_price(body["price_per_kwh"]))
                    ctl.note("Electricity rate updated")
            elif path == "/api/refresh":
                ctl.recheck()
            elif path == "/api/display_toggle":
                ctl.ac.toggle_display()
                ctl.note("Unit display toggled")
            else:
                raise HTTPError(404, "not found")
            self._json(ctl.snapshot())

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    return Server((cfg["listen"], cfg["http_port"]), Handler)
