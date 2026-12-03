"""Protocol tests. Every hex vector below was captured from real units
(ESPHome/MideaUART issue logs and msmart debug output; sources in CLAUDE.md).
If one of these fails, the frame format is broken: do not "fix" the vector."""
import unittest

from minisplit import midea


def frame(proto, msg_type, body):
    body = bytes(body)
    length = 10 + len(body) + 2 - 1
    f = bytes([0xAA, length, 0xAC, length ^ 0xAC, 0, 0, 0, 0, proto, msg_type]) + body
    f += bytes([midea.crc8(body)])
    return f + bytes([midea.checksum(f)])


class RealFrames(unittest.TestCase):
    def test_status_query(self):
        midea._msg_id = 0x21                      # next id = 0x22
        got = midea.query_frame(0x00)
        self.assertEqual(got.hex(" ").upper(),
                         "AA 21 AC 8D 00 00 00 00 00 03 41 81 00 FF 03 FF 00 02 "
                         "00 00 00 00 00 00 00 00 00 00 00 00 03 22 A8 11")

    def test_status_query_proto3(self):
        midea._msg_id = 0x3B
        self.assertTrue(midea.query_frame(0x03).hex(" ").upper().endswith("03 3C 2A 72"))

    def test_display_toggle(self):
        body = [0x41, 0x61, 0x00, 0xFF, 0x02, 0x00, 0x02, 0x00] + [0] * 13 + [0x98]
        self.assertTrue(frame(0x03, 0x03, body).hex(" ").upper().endswith("98 30 33"))

    def test_set_frames(self):
        for b1, tail in ((0x43, "24 AD"), (0x42, "B6 1C")):
            body = [0x40, b1, 0xAA, 0x66, 0x7F, 0x7F, 0x00, 0x3C] + [0] * 16
            self.assertTrue(frame(0x02, 0x02, body).hex(" ").upper().endswith(tail))

    def test_power_query_crc(self):
        body = [0x41, 0x21, 0x01, 0x44] + [0] * 17 + [0x04, 0xE9]
        self.assertTrue(frame(0x02, 0x03, body).hex(" ").upper().endswith("E9 62 A9"))

    def test_capability_query_crc(self):
        self.assertEqual(midea.crc8(bytes([0xB5, 1, 0, 1])), 0xE5)
        self.assertEqual(midea.crc8(bytes([0xB5, 1, 1, 1, 2])), 0xC1)

    def test_parse_real_status(self):
        raw = bytes.fromhex("AA 28 AC 00 00 00 00 00 03 03 C0 01 55 66 7F 7F 00 00 00 00 00 5D 6B 09 00 89 "
                            "00 00 00 00 00 00 00 00 00 00 00 00 3C 2E E8")
        parsed = midea.parse_frame(raw)
        self.assertIsNotNone(parsed)
        s = midea.parse_status(parsed[1])
        self.assertTrue(s.power)
        self.assertEqual((s.mode, s.target_c, s.fan), ("cool", 21.5, "auto"))
        self.assertAlmostEqual(s.indoor_c, 21.9, places=1)

    def test_power_binary_vs_bcd(self):
        body = bytes.fromhex("C1210144000029B9000000000000000000008C00")
        self.assertFalse(midea._is_bcd(0x00, 0x00, 0x8C))
        self.assertEqual(midea.parse_power(body, "binary"), 14.0)
        self.assertEqual(midea.parse_power(body, "bcd"), 9.2)

    def test_capabilities(self):
        caps, more = midea.parse_capabilities(bytes.fromhex(
            "b5091e0201011302010122020100190201003900010142000101090001010a000101300001010000"))
        self.assertFalse(more)
        self.assertEqual(caps[midea.PROP_SELF_CLEAN], b"\x01")

    def test_props_reply(self):
        self.assertEqual(midea.parse_props(bytes.fromhex("b10139000001 00".replace(" ", ""))),
                         {0x39: b"\x00"})


class RoundTrip(unittest.TestCase):
    def test_set_frame_is_valid(self):
        s = midea.Status(power=True, mode="heat", target_c=21.5, fan="silent", swing="vertical", eco=True)
        f = midea.set_frame(s, beep=False, fahrenheit_display=True)
        msg_type, body = midea.parse_frame(f)
        self.assertEqual(msg_type, midea.MSG_SET)
        self.assertEqual(body[1] & 0x43, 0x03)          # power + always-on 0x02, no beep
        self.assertEqual((body[2] >> 5) & 7, midea.MODE_CODES["heat"])
        self.assertEqual(body[2] & 0x1F, 0x15)          # 21 -> 5, plus the .5 flag
        self.assertEqual(body[7], 0x3C)                 # 0x30 | vertical swing

    def test_freeze_frame_the_unit_accepted(self):
        # Sent to the owner's unit on 2026-12-03: it turned freeze protection on. The same
        # frame with 16 °C in body[2] (0x80) was ignored, so freeze never goes out with 16.
        accepted = bytes.fromhex("40 03 82 66 7f 7f 00 30 00 00 04" + " 00" * 10 + " 80 00")
        s = midea.Status(power=True, mode="heat", target_c=18.0, fan="auto", freeze=True)
        _, body = midea.parse_frame(midea.set_frame(s, beep=False, fahrenheit_display=True, proto=3))
        self.assertEqual(body[:-1], accepted)           # all but the message id
        s.target_c = 16.0
        _, body = midea.parse_frame(midea.set_frame(s, beep=False, fahrenheit_display=True, proto=3))
        self.assertEqual(body[2] & 0x1F, 0x01)          # sent as 17 °C
        self.assertEqual(body[21], 0x80)
        s.freeze = False
        _, body = midea.parse_frame(midea.set_frame(s, beep=False, fahrenheit_display=True, proto=3))
        self.assertEqual(body[2] & 0x1F, 0x00)          # without freeze, 16 °C goes out as asked

    def test_temperature_conversion(self):
        for f in range(61, 87):
            self.assertEqual(midea.c_to_f(midea.f_to_c(f)), f)

    def test_bad_frames_rejected(self):
        good = midea.query_frame()
        self.assertIsNone(midea.parse_frame(good[:-1] + bytes([good[-1] ^ 1])))
        self.assertIsNone(midea.parse_frame(b"\xAA\x05garbage"))


if __name__ == "__main__":
    unittest.main()
