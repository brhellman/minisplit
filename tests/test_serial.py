"""Real pyserial over a pseudo-terminal: unplug and replug the "adapter"."""
import os
import tempfile
import threading
import time
import unittest

from minisplit import midea
from minisplit.fake_ac import FakeSerial

import importlib.util

HAVE = importlib.util.find_spec("serial") is not None and os.name == "posix"
if HAVE:
    import pty


class FakeAdapter:
    """A pty whose far end behaves like the indoor unit. `path` is a stable symlink."""

    def __init__(self, link):
        self.link = link
        self.unit = FakeSerial()
        self.plug()

    def plug(self):
        self.master, slave = pty.openpty()
        import tty
        tty.setraw(slave)
        name = os.ttyname(slave)
        os.close(slave)
        tmp = self.link + ".new"
        os.symlink(name, tmp)
        os.replace(tmp, self.link)
        self.alive = True
        threading.Thread(target=self._serve, args=(self.master,), daemon=True).start()

    def _serve(self, fd):
        buf = bytearray()
        while self.alive:
            try:
                data = os.read(fd, 256)
            except OSError:
                time.sleep(0.05)
                continue
            buf += data
            while len(buf) >= 2 and buf[0] == 0xAA and len(buf) >= buf[1] + 1:
                n = buf[1] + 1
                self.unit.write(bytes(buf[:n]))
                del buf[:n]
                out = self.unit.read(4096)
                if out:
                    os.write(fd, out)
            if buf and buf[0] != 0xAA:
                buf.clear()

    def unplug(self):
        self.alive = False
        os.close(self.master)


class DeadPort(FakeSerial):
    """What a pulled USB adapter did on the Pi (2026-11-24): tcflush fails with
    termios.error, which is not an OSError."""

    def reset_input_buffer(self):
        import termios
        raise termios.error(5, "Input/output error")


@unittest.skipUnless(os.name == "posix", "needs termios")
class Unplugged(unittest.TestCase):
    def test_termios_error_drops_the_port(self):
        ac = midea.MideaAC("mock", transport=DeadPort())
        self.assertIsNone(ac.poll())                # no exception
        self.assertIsNone(ac.ser, "port should be dropped so it gets reopened")

    @unittest.skipUnless(HAVE, "pyserial not available")
    def test_recheck_reopens_a_silent_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            ac = midea.MideaAC(os.path.join(tmp, "missing"))
            ac.ser, ac.last_ok = DeadPort(), 0
            ac._reopen_at = time.time() + 60        # would normally wait
            self.assertIsNone(ac.recheck())
            self.assertGreater(ac._reopen_at, 0)
            self.assertLess(ac._reopen_at, time.time() + 10, "recheck should try to open at once")


class PollLoop(unittest.TestCase):
    def test_unexpected_error_reopens_the_port(self):
        from minisplit import controller as c
        with tempfile.TemporaryDirectory() as tmp:
            from pathlib import Path
            ac = midea.MideaAC("mock", transport=FakeSerial())
            ctl = c.Controller(ac, c.Store(Path(tmp)), {"poll_seconds": 0.01, "history_days": 30}, Path(tmp))
            calls = []
            ac.poll = lambda: (_ for _ in ()).throw(RuntimeError("surprise"))
            ac.reopen = lambda: (calls.append(1), ctl.stop())
            with self.assertLogs("minisplit", "ERROR"):
                t = threading.Thread(target=ctl.poll_loop, daemon=True)
                t.start()
                t.join(5)
            self.assertFalse(t.is_alive())
            self.assertEqual(calls, [1])


@unittest.skipUnless(HAVE, "pyserial/pty not available")
class Reconnect(unittest.TestCase):
    def test_unplug_and_replug(self):
        with tempfile.TemporaryDirectory() as tmp:
            link = os.path.join(tmp, "ttyUSB-fake")
            adapter = FakeAdapter(link)
            ac = midea.MideaAC(link)
            ac.REOPEN_DELAY = 0.2
            self.assertIsNotNone(ac.poll(), "first poll over a real port")

            adapter.unplug()
            for _ in range(3):
                ac.poll()
            self.assertIsNone(ac.ser, "port should be dropped after errors")

            adapter.plug()
            ok = None
            for _ in range(20):
                ok = ac.poll()
                if ok:
                    break
                time.sleep(0.3)
            self.assertIsNotNone(ok, "should reconnect after replug")
            ac.close()
            adapter.unplug()


if __name__ == "__main__":
    unittest.main()


class BusyUnit(FakeSerial):
    """A unit that has just sent a frame of its own and then ignores our queries
    for a moment, like the short silences seen every 4-5 minutes on 2026-12-01."""

    UNSOLICITED = midea.build_frame(0x63, bytes([0x63, 0x01, 0x02]))

    def __init__(self):
        super().__init__()
        self.quiet = True
        self._buf += self.UNSOLICITED

    @property
    def in_waiting(self):
        return len(self._buf)

    def write(self, frame):
        if not self.quiet:
            super().write(frame)


class MissDetail(unittest.TestCase):
    def test_a_miss_says_what_the_unit_sent(self):
        ac = midea.MideaAC("mock", transport=BusyUnit())
        ac.REPLY_TIMEOUT = 0.1
        self.assertIsNone(ac.poll())
        self.assertIn("before our query", ac.poll_miss)
        self.assertIn(BusyUnit.UNSOLICITED[:6].hex(), ac.poll_miss)
        self.assertIn("nothing at all", ac.poll_miss)                 # the retry heard nothing

    def test_a_single_miss_is_not_a_warning(self):
        from pathlib import Path
        from minisplit import controller as c
        with tempfile.TemporaryDirectory() as tmp:
            unit = BusyUnit()
            unit.quiet = False
            ac = midea.MideaAC("mock", transport=unit)
            ac.REPLY_TIMEOUT = 0.1
            ctl = c.Controller(ac, c.Store(Path(tmp)), {"poll_seconds": 5, "history_days": 30}, Path(tmp))
            self.assertIsNotNone(ac.poll())         # connected
            unit.quiet = True
            ctl._stop.wait = lambda s: ctl._stop.set()   # run the loop once
            with self.assertLogs("minisplit", level="INFO") as logs:
                ctl.poll_loop()
            self.assertTrue(any("missed one poll" in m and m.startswith("INFO") for m in logs.output), logs.output)
            self.assertFalse(any(m.startswith("WARNING") for m in logs.output), logs.output)
            # 30 s of silence: now it is a warning, once.
            ac.last_ok -= 60
            ctl._stop.clear()
            with self.assertLogs("minisplit", level="INFO") as logs:
                ctl.poll_loop()
            self.assertTrue(any(m.startswith("WARNING") and "30 s" in m for m in logs.output), logs.output)


# The unit's "network status?" query, captured on the owner's unit 2026-12-01 19:09:38.
CAPTURED_0x63 = bytes.fromhex("aa1eac000000000008630000000000000000000000000000000000000000cb")


class NetworkStatus(unittest.TestCase):
    def test_captured_query_parses(self):
        self.assertEqual(midea.parse_frame(CAPTURED_0x63), (0x63, bytes(19)))
        self.assertEqual(list(midea._frames_in(b"\x00\x13" + CAPTURED_0x63 + b"\xaa\x1e")), [CAPTURED_0x63])

    def test_reply_layout_matches_mideauart(self):
        f = midea.network_status_frame(0x63, (192, 168, 1, 50), proto=0x08)
        self.assertEqual(len(f), 32)
        self.assertEqual(f[:10], bytes([0xAA, 0x1F, 0xAC, 0x1F ^ 0xAC, 0, 0, 0, 0, 0x08, 0x63]))
        body = f[10:30]
        self.assertEqual(body[:9], bytes([0x01, 0x01, 4, 50, 1, 168, 192, 0xFF, 0x00]))  # online, IP reversed
        self.assertEqual(body[9:], bytes(11))
        self.assertEqual(midea.parse_frame(f), (0x63, body))

    def test_queries_are_answered_before_and_during_a_poll(self):
        class Asking(FakeSerial):
            """Sends a 0x63 before and right after each status query."""
            def __init__(self):
                super().__init__()
                self.answers = []
                self._buf += CAPTURED_0x63

            @property
            def in_waiting(self):
                return len(self._buf)

            def write(self, frame):
                parsed = midea.parse_frame(bytes(frame))
                if parsed and parsed[0] == 0x63:
                    self.answers.append(bytes(frame))
                    return
                with self._lock:
                    self._buf += CAPTURED_0x63
                super().write(frame)

        unit = Asking()
        ac = midea.MideaAC("mock", transport=unit)
        self.assertIsNotNone(ac.poll())
        self.assertEqual(len(unit.answers), 2)
        self.assertEqual(ac.network_answers, 2)
        self.assertTrue(all(a[8] == 0x08 and a[9] == 0x63 for a in unit.answers))  # echo the query's proto
        self.assertNotEqual(ac.proto, 0x08)          # the query's proto is not adopted for our polls

    def test_notify_is_sent(self):
        sent = []
        unit = FakeSerial()
        unit.write = lambda f: sent.append(bytes(f))
        ac = midea.MideaAC("mock", transport=unit)
        self.assertTrue(ac.network_notify())
        self.assertEqual(midea.parse_frame(sent[0])[0], 0x0D)
