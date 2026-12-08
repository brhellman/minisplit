"""Starts the real HTTP server against the mock unit and attacks it."""
import base64
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from minisplit import controller as c, midea
from minisplit.fake_ac import FakeSerial
from minisplit.web import make_server

PASSWORD = "correct-horse"
AUTH = "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()


class Web(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        home = Path(cls.tmp.name)
        cfg = {"listen": "127.0.0.1", "http_port": 0, "password": PASSWORD, "allowed_hosts": [],
               "poll_seconds": 5, "history_days": 30}
        ac = midea.MideaAC("mock", transport=FakeSerial())
        cls.ctl = c.Controller(ac, c.Store(home), cfg, home)
        ac.poll()
        cls.httpd = make_server(cls.ctl, cfg)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def req(self, method, path, body=None, headers=None, auth=True):
        h = {"Host": f"127.0.0.1:{self.port}"}
        if auth:
            h["Authorization"] = AUTH
        if body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r.status, r.headers, data

    def test_page_and_headers(self):
        status, headers, body = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"app.js", body)
        self.assertIn(b'<main data-app="minisplit">', body)   # the solar dashboard's tab looks for this
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertNotIn("Python", headers.get("Server", ""))

    def test_leaving_button_turns_freeze_guard_on_from_off(self):
        """The page's Leaving button posts only the preset: it must work whatever the unit was doing."""
        _, _, page = self.req("GET", "/")
        self.assertIn(b'id="leave"', page)
        self.req("POST", "/api/control", {"mode": "heat", "target_f": 68})
        self.req("POST", "/api/control", {"mode": "off"})
        status, _, body = self.req("POST", "/api/control", {"preset": "freeze"})
        st = json.loads(body)["status"]
        self.assertEqual(status, 200)
        self.assertEqual((st["effective_mode"], st["preset"], st["target_f"]), ("heat", "freeze", 46))
        _, _, body = self.req("POST", "/api/control", {"preset": "none"})   # the second tap
        st = json.loads(body)["status"]
        self.assertEqual((st["effective_mode"], st["preset"], st["target_f"]), ("heat", "none", 68))

    def test_login_required(self):
        status, headers, _ = self.req("GET", "/api/state", auth=False)
        self.assertEqual(status, 401)
        self.assertIn("Basic", headers["WWW-Authenticate"])
        status, _, _ = self.req("GET", "/", auth=False)
        self.assertEqual(status, 401)

    def test_wrong_password(self):
        bad = "Basic " + base64.b64encode(b"admin:nope").decode()
        status, _, _ = self.req("GET", "/api/state", headers={"Authorization": bad}, auth=False)
        self.assertEqual(status, 401)

    def test_dns_rebinding_host_refused(self):
        status, _, _ = self.req("GET", "/api/state", headers={"Host": "evil.example"})
        self.assertEqual(status, 421)

    def test_csrf_text_plain_refused(self):
        status, _, _ = self.req("POST", "/api/control", body='{"mode":"heat"}',
                                headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)

    def test_csrf_foreign_origin_refused(self):
        status, _, _ = self.req("POST", "/api/control", body={"mode": "heat"},
                                headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        status, _, _ = self.req("POST", "/api/control", body={"mode": "heat"},
                                headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)

    def test_bad_input_is_400_not_crash(self):
        for path, body in (("/api/control", [1, 2]), ("/api/control", {"target_f": 1e308 * 10}),
                           ("/api/off_timer", {"minutes": -5}), ("/api/schedules", {"schedules": "x"}),
                           ("/api/schedules_enabled", {"enabled": "yes"})):
            status, _, _ = self.req("POST", path, body=body)
            self.assertEqual(status, 400, (path, body))
        status, _, _ = self.req("GET", "/api/history?hours=abc")
        self.assertEqual(status, 400)
        status, _, _ = self.req("POST", "/api/control", body=b"{not json",
                                headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)

    def test_oversize_body(self):
        status, _, _ = self.req("POST", "/api/control", body=b"x" * 70000,
                                headers={"Content-Type": "application/json"})
        self.assertEqual(status, 413)

    def test_negative_content_length(self):
        """A negative length must not turn the 64 KB cap into read-until-the-client-hangs-up."""
        status, _, _ = self.req("POST", "/api/control", body=b"{}",
                                headers={"Content-Type": "application/json", "Content-Length": "-1"})
        self.assertEqual(status, 400)

    def test_no_path_traversal(self):
        for path in ("/../server.py", "/static/../web.py", "/%2e%2e/web.py", "/etc/passwd"):
            status, _, _ = self.req("GET", path)
            self.assertEqual(status, 404, path)

    def test_control_works(self):
        status, _, body = self.req("POST", "/api/control", body={"mode": "cool", "target_f": 74})
        self.assertEqual(status, 200)
        st = json.loads(body)["status"]
        self.assertEqual((st["effective_mode"], st["target_f"]), ("cool", 74))

    def test_refresh_rechecks_the_unit(self):
        self.ctl.ac.last_ok = 0                     # looks disconnected
        status, _, body = self.req("POST", "/api/refresh", body={})
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["connected"])
        self.assertIn("Check", data["activity"][0]["text"])
        status, _, _ = self.req("GET", "/api/refresh")
        self.assertEqual(status, 404)               # POST only, so the CSRF checks apply

    def test_same_origin_post_allowed(self):
        status, _, _ = self.req("POST", "/api/off_timer", body={"minutes": 30},
                                headers={"Origin": f"http://127.0.0.1:{self.port}", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
