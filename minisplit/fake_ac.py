"""A pretend indoor unit for trying the app without hardware: python3 -m minisplit --mock"""
import random
import threading
import time

from . import midea


class FakeSerial:
    def __init__(self):
        self.s = midea.Status(power=True, mode="heat", target_c=21.0, indoor_c=19.0, outdoor_c=4.0)
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._t = time.time()
        self.clean_until = 0.0       # self-clean runs for 2 minutes in the mock

    def _tick(self):
        dt = time.time() - self._t
        self._t = time.time()
        s = self.s
        goal = s.target_c if s.power and s.mode in ("heat", "cool", "auto") else 18.0
        s.indoor_c += (goal - s.indoor_c) * min(1, dt / 900) + random.uniform(-0.03, 0.03)

    def _status_frame(self):
        s = self.s
        b = bytearray(23)
        b[0] = 0xC0
        b[1] = 0x01 if s.power else 0
        whole = int(s.target_c)
        b[2] = (midea.MODE_CODES[s.mode] << 5) | (whole - 16) | (0x10 if s.target_c - whole else 0)
        b[3] = midea.FAN_SPEEDS[s.fan]
        b[7] = midea.SWING[s.swing]
        b[8] = 0x20 if s.turbo else 0
        b[9] = 0x10 if s.eco else 0
        b[10] = (0x01 if s.sleep else 0) | (0x02 if s.turbo else 0)
        ind = round(s.indoor_c, 1)
        b[11] = int(ind * 2) + 50
        b[12] = int(s.outdoor_c * 2) + 50
        b[15] = int(round(abs(ind) * 10)) % 10
        b[21] = 0x80 if s.freeze else 0
        return midea.build_frame(midea.MSG_QUERY, bytes(b) + b"\x01")

    def _watts(self):
        s = self.s
        if time.time() < self.clean_until:
            return 180.0
        if not s.power:
            return 4.0
        if s.mode in ("heat", "cool", "auto"):
            gap = abs(s.target_c - s.indoor_c)
            return 150 + min(gap, 4) * 220 + random.uniform(-15, 15) + (300 if s.turbo else 0)
        return 45.0

    def _reply(self, msg_type, body):
        with self._lock:
            self._buf += midea.build_frame(msg_type, bytes(body) + b"\x01")

    def write(self, frame):
        parsed = midea.parse_frame(bytes(frame))
        if not parsed:
            return
        msg_type, body = parsed
        self._tick()
        if self.clean_until and time.time() >= self.clean_until:
            self.clean_until, self.s.power = 0.0, False      # cycle ends, unit turns off
        if body[0] == 0x41 and body[1] == 0x21:               # power query
            w = int(self._watts() * 10)
            digits = f"{w:06d}"
            bcd = [int(digits[i:i + 2], 16) for i in (0, 2, 4)]
            return self._reply(msg_type, [0xC1, 0x21, 0x01, 0x44] + [0] * 12 + bcd)
        if body[0] == 0xB5:                                    # capabilities
            if body[2] == 0x00:
                return self._reply(msg_type, [0xB5, 3, 0x14, 0x02, 0x01, 0x01, 0x16, 0x02, 0x01, 0x02, 0x39, 0x00, 0x01, 0x01, 0x00])
            return self._reply(msg_type, [0xB5, 0, 0x00])
        if body[0] in (0xB0, 0xB1) and body[2] == 0x39:       # self-clean property
            if body[0] == 0xB0:
                on = body[5] == 1
                self.clean_until = time.time() + 120 if on else 0.0
                if on:
                    self.s.power = True
                else:
                    self.s.power = False
            running = 1 if time.time() < self.clean_until else 0
            return self._reply(msg_type, [body[0], 1, 0x39, 0x00, 0x00, 0x01, running])
        if body[0] == 0x40:                      # set command
            self.s.power = bool(body[1] & 1)
            self.s.mode = midea.MODES[(body[2] >> 5) & 7]
            self.s.target_c = (body[2] & 0x0F) + 16 + (0.5 if body[2] & 0x10 else 0)
            self.s.fan = midea._decode_fan(body[3])
            self.s.swing = {v: k for k, v in midea.SWING.items()}[body[7] & 0x0F]
            self.s.turbo = bool(body[8] & 0x20)
            self.s.eco = bool(body[9] & 0x80)
            self.s.sleep = bool(body[10] & 1)
            # Like the real unit: freeze protection only in heat, and not with a 16 °C setpoint.
            self.s.freeze = bool(body[21] & 0x80) and self.s.mode == "heat" and bool(body[2] & 0x0F)
        if body[0] in (0x40, 0x41) and body[1] != 0x61:
            with self._lock:
                self._buf += self._status_frame()

    def read(self, n=1):
        with self._lock:
            out, self._buf = bytes(self._buf[:n]), self._buf[n:]
        if not out:
            time.sleep(0.01)
        return out

    def reset_input_buffer(self):
        with self._lock:
            self._buf.clear()
