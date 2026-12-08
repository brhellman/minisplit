"""
Midea serial (UART) protocol for MrCool DIY / Midea-built mini-splits.

Frame layouts here were checked byte-for-byte against real captured traffic
(see tests/test_protocol.py for the vectors and CLAUDE.md for sources).

The indoor unit's "USB" port is really 9600-baud 8N1 serial. This module
builds and parses the same frames the Wi-Fi dongle uses, based on the
open-source MideaUART library (the basis of ESPHome's midea component) and
msmart. Nothing here talks to the network (the Pi's own LAN address is looked up
locally, to tell the unit what its Wi-Fi stick would).
"""
from __future__ import annotations

import copy
import logging
import math
import threading
import time
from dataclasses import dataclass, asdict

try:                                    # tcflush() on an unplugged adapter raises termios.error,
    import termios                      # which is not an OSError (pyserial doesn't wrap it)
    PORT_ERRORS: tuple = (OSError, termios.error)
except ImportError:                     # not on Unix
    PORT_ERRORS = (OSError,)

log = logging.getLogger("midea")

APPLIANCE_AC = 0xAC
MSG_SET = 0x02
MSG_QUERY = 0x03
MSG_NETWORK_NOTIFY = 0x0D     # dongle -> unit, unprompted, every 2 min; no reply
MSG_QUERY_NETWORK = 0x63      # unit -> dongle "are you online?"; the dongle answers at once

MODES = {1: "auto", 2: "cool", 3: "dry", 4: "heat", 5: "fan_only"}
MODE_CODES = {v: k for k, v in MODES.items()}
FAN_SPEEDS = {"silent": 20, "low": 40, "medium": 60, "high": 80, "turbo": 100, "auto": 102}
SWING = {"off": 0x0, "vertical": 0xC, "horizontal": 0x3, "both": 0xF}
PRESETS = ("none", "eco", "sleep", "boost", "freeze")

MIN_C, MAX_C = 16.0, 30.0
FREEZE_PROTECT_C = 8.0        # what the unit holds in freeze protection (46 °F)
# The setpoint a freeze-protection frame must still carry. With 16 °C in it the owner's unit
# ignores the freeze flag and just heats to its 17 °C floor (seen 2026-12-03); with 17 °C or
# more it turns freeze protection on.
FREEZE_FRAME_MIN_C = 17.0


# --------------------------------------------------------------------------
# Frame helpers
# --------------------------------------------------------------------------
def crc8(data: bytes) -> int:
    """CRC-8/MAXIM (Dallas 1-Wire), as used on the frame body."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8C if crc & 1 else crc >> 1
    return crc


def checksum(frame: bytes) -> int:
    """Two's-complement sum of every byte after the 0xAA start byte."""
    return (-sum(frame[1:])) & 0xFF


_msg_id = 0


def _next_id() -> int:
    global _msg_id
    _msg_id = (_msg_id + 1) & 0xFF
    return _msg_id


def build_frame(msg_type: int, body: bytes, proto: int = 0) -> bytes:
    body = bytes(body)
    total_len = 10 + len(body) + 2              # header + body + crc + checksum
    length = total_len - 1
    header = bytes([0xAA, length, APPLIANCE_AC, length ^ APPLIANCE_AC,
                    0, 0, 0, 0, proto, msg_type])
    frame = header + body + bytes([crc8(body)])
    return frame + bytes([checksum(frame)])


def parse_frame(frame: bytes) -> tuple[int, bytes] | None:
    """Returns (msg_type, body without crc) or None if the frame is invalid."""
    if len(frame) < 13 or frame[0] != 0xAA or frame[1] != len(frame) - 1:
        return None
    if checksum(frame[:-1]) != frame[-1]:
        log.debug("bad checksum: %s", frame.hex(" "))
        return None
    body, crc = frame[10:-2], frame[-2]
    if crc8(body) != crc:
        log.debug("bad crc: %s", frame.hex(" "))
        return None
    return frame[9], body


def network_status_frame(msg_type: int, ip: tuple = (0, 0, 0, 0), proto: int = 0, signal: int = 4) -> bytes:
    """What a Wi-Fi dongle tells the unit about itself: online, good signal, its IP.
    Layout from MideaUART's NetworkNotifyData (dudanov): 20 bytes, [2] signal 1-4,
    [3..6] IP last octet first, [8] bit 0 set = NOT connected. No message id.
    Without these answers the unit keeps asking (type 0x63) and its repeats garble
    our status replies (captured 2026-12-01)."""
    body = bytes([0x01, 0x01, signal, ip[3], ip[2], ip[1], ip[0], 0xFF, 0x00]) + bytes(11)
    return build_frame(msg_type, body, proto)


def local_ip() -> tuple:
    """This Pi's LAN address for the network-status answer (a UDP connect sends nothing)."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))         # TEST-NET; only picks the outgoing interface
            return tuple(int(x) for x in s.getsockname()[0].split("."))
    except (OSError, ValueError):
        return (0, 0, 0, 0)


def query_frame(proto: int = 0) -> bytes:
    body = bytes([0x41, 0x81, 0x00, 0xFF, 0x03, 0xFF, 0x00, 0x02]) + bytes(12) + bytes([0x03, _next_id()])
    return build_frame(MSG_QUERY, body, proto)


def display_toggle_frame(proto: int = 0) -> bytes:
    """Toggles the LED display on the indoor unit (experimental on UART)."""
    body = bytes([0x41, 0x61, 0x00, 0xFF, 0x02, 0x00, 0x02, 0x00]) + bytes(13) + bytes([_next_id()])
    return build_frame(MSG_QUERY, body, proto)


def power_query_frame(proto: int = 0) -> bytes:
    """Asks for power draw / energy (group 0x44). Reply starts C1 21 01 44."""
    body = bytes([0x41, 0x21, 0x01, 0x44]) + bytes(17) + bytes([0x04, _next_id()])
    return build_frame(MSG_QUERY, body, proto)


def capabilities_frame(page: int, proto: int = 0) -> bytes:
    """B5 capability query. Page 0 first, page 1 for the rest."""
    body = bytes([0xB5, 0x01, 0x00]) if page == 0 else bytes([0xB5, 0x01, 0x01, 0x01])
    return build_frame(MSG_QUERY, body + bytes([_next_id()]), proto)


PROP_SELF_CLEAN = 0x0039


def props_query_frame(props, proto: int = 0) -> bytes:
    body = bytearray([0xB1, len(props)])
    for p in props:
        body += bytes([p & 0xFF, p >> 8])
    return build_frame(MSG_QUERY, bytes(body) + bytes([_next_id()]), proto)


def props_set_frame(props: dict, proto: int = 0) -> bytes:
    body = bytearray([0xB0, len(props)])
    for p, value in props.items():
        value = bytes(value)
        body += bytes([p & 0xFF, p >> 8, len(value)]) + value
    return build_frame(MSG_SET, bytes(body) + bytes([_next_id()]), proto)


def parse_props(b: bytes) -> dict:
    """B0/B1 reply -> {property id: value bytes} (properties the unit rejected are left out)."""
    out, off = {}, 2
    for _ in range(b[1] if len(b) > 1 else 0):
        if off + 4 > len(b):
            break
        pid, flag, size = b[off] | b[off + 1] << 8, b[off + 2], b[off + 3]
        if not flag & 0x10:
            out[pid] = bytes(b[off + 4: off + 4 + size])
        off += 4 + size
    return out


def parse_capabilities(b: bytes) -> tuple[dict, bool]:
    """B5 reply -> ({capability id: values}, more_pages)."""
    caps, off = {}, 2
    for _ in range(b[1] if len(b) > 1 else 0):
        if off + 3 > len(b):
            break
        cid, size = b[off] | b[off + 1] << 8, b[off + 2]
        caps[cid] = bytes(b[off + 3: off + 3 + size])
        off += 3 + size
    more = off < len(b) and b[off] != 0
    return caps, more


def _bcd(byte: int) -> int:
    return 10 * (byte >> 4) + (byte & 0x0F)


def _is_bcd(*values: int) -> bool:
    return all((v >> 4) <= 9 and (v & 0x0F) <= 9 for v in values)


def parse_power(b: bytes, fmt: str = "bcd") -> float | None:
    """Watts from a C1 21 01 44 reply. Bytes 16-18, tenths of a watt."""
    if len(b) < 19 or b[0] != 0xC1 or b[3] != 0x44:
        return None
    hi, mid, lo = b[16], b[17], b[18]
    if fmt == "binary":
        raw = hi << 16 | mid << 8 | lo
    else:
        raw = _bcd(hi) * 10000 + _bcd(mid) * 100 + _bcd(lo)
    return raw / 10


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
@dataclass
class Status:
    power: bool = False
    mode: str = "cool"           # auto / cool / dry / heat / fan_only
    target_c: float = 24.0
    fan: str = "auto"
    swing: str = "off"
    eco: bool = False
    turbo: bool = False
    sleep: bool = False
    freeze: bool = False
    indoor_c: float | None = None
    outdoor_c: float | None = None
    error: bool = False
    fahrenheit_display: bool = False

    @property
    def preset(self) -> str:
        if self.freeze:
            return "freeze"
        if self.turbo:
            return "boost"
        if self.eco:
            return "eco"
        if self.sleep:
            return "sleep"
        return "none"

    @property
    def effective_mode(self) -> str:
        return self.mode if self.power else "off"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["preset"] = self.preset
        d["effective_mode"] = self.effective_mode
        d["target_f"] = c_to_f(FREEZE_PROTECT_C) if self.freeze else c_to_f(self.target_c)
        d["indoor_f"] = None if self.indoor_c is None else round(self.indoor_c * 1.8 + 32, 1)
        d["outdoor_f"] = None if self.outdoor_c is None else round(self.outdoor_c * 1.8 + 32)
        return d


def f_to_c(f: float) -> float:
    """°F to °C, rounded to the unit's 0.5 °C steps."""
    return round(((f - 32) / 1.8) * 2) / 2


def c_to_f(c: float) -> int:
    return round(c * 1.8 + 32)


def _decode_temp(integer: int, decimal: int, fahrenheit: bool) -> float | None:
    if integer in (0x00, 0xFF):
        return None
    integer -= 50
    if not fahrenheit and decimal > 0:
        return int(integer / 2) + decimal * (0.1 if integer >= 0 else -0.1)
    if decimal >= 5:
        return int(integer / 2) + (0.5 if integer >= 0 else -0.5)
    return integer * 0.5


def _decode_fan(raw: int) -> str:
    if raw > 100:
        return "auto"
    return min(FAN_SPEEDS, key=lambda k: abs(FAN_SPEEDS[k] - raw) if k != "auto" else 999)


def parse_status(b: bytes) -> Status | None:
    if len(b) < 16 or b[0] != 0xC0:
        return None
    fahrenheit = bool(b[10] & 0x04)
    return Status(
        power=bool(b[1] & 0x01),
        error=bool(b[1] & 0x80),
        mode=MODES.get((b[2] >> 5) & 0x07, "auto"),
        target_c=(b[2] & 0x0F) + 16 + (0.5 if b[2] & 0x10 else 0.0),
        fan=_decode_fan(b[3] & 0x7F),
        swing={v: k for k, v in SWING.items()}.get(b[7] & 0x0F, "off"),
        turbo=bool(b[8] & 0x20 or b[10] & 0x02),
        eco=bool(b[9] & 0x10),
        sleep=bool(b[10] & 0x01),
        fahrenheit_display=fahrenheit,
        indoor_c=_decode_temp(b[11], b[15] & 0x0F, fahrenheit),
        outdoor_c=_decode_temp(b[12], b[15] >> 4, fahrenheit),
        freeze=len(b) > 21 and bool(b[21] & 0x80),
    )


def set_frame(s: Status, beep: bool, fahrenheit_display: bool, proto: int = 0) -> bytes:
    b = bytearray(23)
    b[0] = 0x40
    b[1] = (0x01 if s.power else 0) | 0x02 | (0x40 if beep else 0)
    t = min(max(s.target_c, MIN_C), MAX_C)
    if s.freeze:
        t = max(t, FREEZE_FRAME_MIN_C)
    whole = int(t)
    b[2] = ((MODE_CODES[s.mode] << 5) & 0xE0) | ((whole - 16) & 0x0F) | (0x10 if t - whole >= 0.5 else 0)
    b[3] = FAN_SPEEDS[s.fan]
    b[4], b[5], b[6] = 0x7F, 0x7F, 0x00          # no on/off timers on the unit itself
    b[7] = 0x30 | SWING[s.swing]
    b[8] = 0x20 if s.turbo else 0
    b[9] = 0x80 if s.eco else 0
    b[10] = (0x01 if s.sleep else 0) | (0x02 if s.turbo else 0) | (0x04 if fahrenheit_display else 0)
    b[21] = 0x80 if s.freeze else 0
    return build_frame(MSG_SET, bytes(b) + bytes([_next_id()]), proto)


def _frames_in(data: bytes):
    """Complete, valid frames found in a chunk of received bytes."""
    i = data.find(b"\xAA")
    while 0 <= i < len(data) - 1:
        frame = data[i:i + data[i + 1] + 1]
        if len(frame) == data[i + 1] + 1 and parse_frame(frame):
            yield frame
            i = data.find(b"\xAA", i + len(frame))
        else:
            i = data.find(b"\xAA", i + 1)


# --------------------------------------------------------------------------
# Device
# --------------------------------------------------------------------------
class MideaAC:
    """Talks to the indoor unit over a serial port.

    Thread-safe: every exchange holds one lock, so the poller, the scheduler
    and web requests never interleave frames. If the USB adapter is unplugged
    or the port errors, the port is closed and reopened automatically.
    """

    REOPEN_DELAY = 5.0
    REPLY_TIMEOUT = 2.0                   # seconds to wait for each reply

    def __init__(self, port: str, beep: bool = False, fahrenheit_display: bool = True, transport=None):
        self.port = port
        self.beep = beep
        self.fahrenheit_display = fahrenheit_display
        self.ser = transport
        self._can_reopen = transport is None
        self._reopen_at = 0.0
        self.status: Status | None = None
        self.last_ok = 0.0
        # Header byte 8. Most units accept 0x00; some only answer 0x02/0x03.
        # Whatever the unit uses in its replies is adopted.
        self.proto = 0x00
        self.power_format = "auto"        # auto / bcd / binary
        self.capabilities: dict | None = None
        self._lock = threading.Lock()
        # What the last exchange that got no wanted reply saw, for the log (see miss_detail).
        self._rx_junk = 0
        self._seen: list[str] = []
        self._pending = b""
        self.poll_miss = ""
        self.network_answers = 0              # 0x63 queries from the unit answered so far
        self._ip: tuple | None = None

    # -- port handling -----------------------------------------------------
    def _open(self) -> bool:
        if self.ser is not None:
            return True
        if not self._can_reopen or time.time() < self._reopen_at:
            return False
        try:
            import serial  # pyserial
            self.ser = serial.Serial(self.port, 9600, bytesize=8, parity="N", stopbits=1,
                                     timeout=0.2, write_timeout=1, exclusive=True)
            log.info("opened %s", self.port)
            return True
        except (*PORT_ERRORS, ValueError) as e:
            self._reopen_at = time.time() + self.REOPEN_DELAY
            log.warning("can't open %s: %s (retrying in %ds)", self.port, e, self.REOPEN_DELAY)
            return False

    def _drop(self, err: Exception) -> None:
        log.warning("serial error, will reopen: %s", err)
        try:
            self.ser.close()
        except Exception:
            pass
        self.ser = None
        self._reopen_at = time.time() + 1.0

    def close(self) -> None:
        with self._lock:
            if self.ser is not None and self._can_reopen:
                try:
                    self.ser.close()
                except Exception:
                    pass
                self.ser = None

    # -- low level ---------------------------------------------------------
    def _read_frame(self, deadline: float) -> bytes | None:
        while time.time() < deadline:
            start = self.ser.read(1)
            if start != b"\xAA":
                self._rx_junk += len(start)
                continue
            length = self.ser.read(1)
            if not length or length[0] < 12:
                self._rx_junk += 1 + len(length)
                continue
            rest = bytearray()
            need = length[0] - 1
            while len(rest) < need and time.time() < deadline:
                rest += self.ser.read(need - len(rest))
            if len(rest) == need:
                return b"\xAA" + length + bytes(rest)
        return None

    def _transact(self, make_frame, want=lambda b: b[0] == 0xC0) -> bytes | None:
        """Send one frame and return the first reply body that `want` accepts.
        Status replies (C0) seen on the way always refresh self.status."""
        with self._lock:
            if not self._open():
                return None
            frame = make_frame(self.proto)
            self._rx_junk, self._seen = 0, []
            try:
                # Anything the unit sent on its own since the last exchange is thrown away below;
                # keep a copy so a miss can show it (the unit may have been asking us something).
                waiting = getattr(self.ser, "in_waiting", 0) or 0
                self._pending = self.ser.read(min(waiting, 256)) if waiting else b""
                if self._pending:
                    log.debug("<< unsolicited %s", self._pending.hex(" "))
                    for raw in _frames_in(self._pending):
                        if raw[9] == MSG_QUERY_NETWORK:
                            self._answer_network_query(raw)
                self.ser.reset_input_buffer()
                log.debug(">> %s", frame.hex(" "))
                self.ser.write(frame)
                deadline = time.time() + self.REPLY_TIMEOUT
                while True:
                    raw = self._read_frame(deadline)
                    if raw is None:
                        return None
                    log.debug("<< %s", raw.hex(" "))
                    parsed = parse_frame(raw)
                    if parsed is None:
                        self._seen.append("bad " + raw[:12].hex())
                        continue
                    _, body = parsed
                    if raw[9] == MSG_QUERY_NETWORK:
                        self._answer_network_query(raw)
                        self._seen.append("answered 0x63")
                        continue
                    if not body:
                        self._seen.append(f"type {raw[9]:02x} empty")
                        continue
                    self.proto = raw[8]
                    if body[0] == 0xC0:
                        status = parse_status(body)
                        if status:
                            self.status = status
                            self.last_ok = time.time()
                    if want(body):
                        self.last_ok = time.time()
                        return body
                    # anything else (network-status pings etc.) is ignored, but noted for miss_detail
                    self._seen.append(f"type {raw[9]:02x} {raw[10:24].hex()}")
            except PORT_ERRORS as e:            # SerialException is an OSError
                self._drop(e)
                return None

    def _answer_network_query(self, query: bytes) -> None:
        """Reply to the unit's 0x63 like a dongle that is online. Caller holds the lock."""
        if self._ip is None:
            self._ip = local_ip()
        reply = network_status_frame(MSG_QUERY_NETWORK, self._ip, proto=query[8])
        log.debug(">> network status %s", reply.hex(" "))
        self.ser.write(reply)
        self.network_answers += 1
        if self.network_answers == 1:
            log.info("answered the unit's network-status query, as its Wi-Fi dongle would")

    def network_notify(self) -> bool:
        """The dongle's unprompted 'still online' (0x0D), sent every 2 minutes; no reply."""
        if self._ip is None:
            self._ip = local_ip()
        return self._send_only(network_status_frame(MSG_NETWORK_NOTIFY, self._ip, proto=self.proto))

    def _send_only(self, frame: bytes) -> bool:
        with self._lock:
            if not self._open():
                return False
            try:
                self.ser.write(frame)
                return True
            except PORT_ERRORS as e:
                self._drop(e)
                return False

    # -- public ------------------------------------------------------------
    def poll(self) -> Status | None:
        misses = []
        for _ in range(2):
            if self._transact(query_frame):
                return self.status
            misses.append(self.miss_detail)
        self.poll_miss = " / ".join(misses)
        if not self.connected and self.ser is not None:   # try the other header variants
            for proto in (0x00, 0x03, 0x02):
                self.proto = proto
                if self._transact(query_frame):
                    log.info("unit answers with protocol byte 0x%02X", proto)
                    return self.status
        return None

    @property
    def miss_detail(self) -> str:
        """What came back during the last exchange that got no wanted reply, for the log."""
        parts = []
        if self._pending:
            parts.append(f"unit had sent {self._pending[:40].hex()} before our query")
        if self._seen:
            parts.append("frames " + "; ".join(self._seen[:4]))
        if self._rx_junk:
            parts.append(f"{self._rx_junk} stray bytes")
        return ", ".join(parts) or "nothing at all"

    def reopen(self) -> None:
        """Close the port; the next exchange opens it afresh."""
        with self._lock:
            if self._can_reopen:
                if self.ser is not None:
                    try:
                        self.ser.close()
                    except Exception:
                        pass
                    self.ser = None
                self._reopen_at = 0.0

    def recheck(self) -> Status | None:
        """Ask the unit right now (the page's Check now button). If it hasn't been
        answering, close the port and open it again first. Takes 4 s at most."""
        if not self.connected:
            self.reopen()
        for _ in range(2):
            if self._transact(query_frame):
                return self.status
        return None

    @property
    def connected(self) -> bool:
        return time.time() - self.last_ok < 30

    def control(self, mode=None, target_c=None, fan=None, swing=None, preset=None) -> Status:
        """Change any combination of settings. mode may be 'off'."""
        if self.status is None and self.poll() is None:
            raise ConnectionError("No reply from the indoor unit")
        s = copy.deepcopy(self.status)

        if mode == "off":
            s.power = False
        elif mode is not None:
            if mode not in MODE_CODES:
                raise ValueError(f"unknown mode {mode}")
            s.power, s.mode = True, mode
            s.freeze = s.freeze and mode == "heat"
        if target_c is not None:
            target_c = float(target_c)
            if not math.isfinite(target_c):
                raise ValueError("setpoint must be a number")
            s.target_c = min(max(target_c, MIN_C), MAX_C)
            if preset is None:
                s.freeze = False                 # picking a temperature ends freeze guard
        if fan is not None:
            if fan not in FAN_SPEEDS:
                raise ValueError(f"unknown fan speed {fan}")
            s.fan = fan
        if swing is not None:
            if swing not in SWING:
                raise ValueError(f"unknown swing {swing}")
            s.swing = swing
        if preset is not None:
            if preset not in PRESETS:
                raise ValueError(f"unknown preset {preset}")
            s.eco = preset == "eco"
            s.turbo = preset == "boost"
            s.sleep = preset == "sleep"
            s.freeze = preset == "freeze"
            if s.freeze:                         # the setpoint stays, for when freeze guard ends
                s.power, s.mode = True, "heat"

        make = lambda proto: set_frame(s, self.beep, self.fahrenheit_display, proto)
        for _ in range(3):
            if self._transact(make):
                return self.status
        raise ConnectionError("The indoor unit did not confirm the change")

    def toggle_display(self) -> None:
        if not self._send_only(display_toggle_frame(self.proto)):
            raise ConnectionError("Couldn't reach the indoor unit")

    # -- extras: capabilities, power, self-clean ---------------------------
    def read_capabilities(self) -> dict | None:
        caps = {}
        for page in (0, 1):
            body = self._transact(lambda proto, p=page: capabilities_frame(p, proto),
                                  want=lambda b: b[0] == 0xB5)
            if body is None:
                break
            got, more = parse_capabilities(body)
            caps.update(got)
            if not more:
                break
        if caps:
            self.capabilities = caps
            log.info("capabilities: %s", {hex(k): v.hex() for k, v in caps.items()})
        return self.capabilities

    @property
    def supports_self_clean(self) -> bool | None:
        if self.capabilities is None:
            return None
        v = self.capabilities.get(PROP_SELF_CLEAN)
        return bool(v and v[0] == 1)

    def read_power(self) -> float | None:
        body = self._transact(power_query_frame,
                              want=lambda b: b[0] == 0xC1 and len(b) > 3 and b[3] == 0x44)
        if body is None or len(body) < 19:
            return None
        fmt = self.power_format
        if fmt == "auto":
            if not _is_bcd(body[16], body[17], body[18]):
                self.power_format = fmt = "binary"     # a non-decimal digit means plain binary
                log.info("power is reported in binary on this unit")
            else:
                fmt = "bcd"
        return parse_power(body, fmt)

    def read_self_clean(self) -> bool | None:
        body = self._transact(lambda proto: props_query_frame([PROP_SELF_CLEAN], proto),
                              want=lambda b: b[0] == 0xB1)
        if body is None:
            return None
        value = parse_props(body).get(PROP_SELF_CLEAN)
        return None if not value else bool(value[0])

    def set_self_clean(self, on: bool) -> bool | None:
        """Start (on=True) or stop the coil self-clean cycle. Returns the unit's reported state."""
        frame = lambda proto: props_set_frame({PROP_SELF_CLEAN: [1 if on else 0]}, proto)
        for _ in range(3):
            body = self._transact(frame, want=lambda b: b[0] == 0xB0)
            if body is not None:
                value = parse_props(body).get(PROP_SELF_CLEAN)
                return None if not value else bool(value[0])
        raise ConnectionError("The indoor unit did not answer the self-clean command")
