import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from minisplit import controller as c, midea
from minisplit.fake_ac import FakeSerial

CFG = {"poll_seconds": 5, "history_days": 30}


def make(tmp, schedules):
    home = Path(tmp)
    store = c.Store(home)
    store.set("schedules", c.clean_schedules(schedules))
    ac = midea.MideaAC("mock", transport=FakeSerial())
    ctl = c.Controller(ac, store, CFG, home)
    fired = []
    ctl.apply_schedule = lambda s, why: fired.append(s["name"])
    return ctl, fired


WED = datetime(2026, 11, 18)        # a Wednesday


class Scheduler(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def run_ticks(self, ctl, start, seconds, step=10):
        t = start
        while t <= start + timedelta(seconds=seconds):
            ctl.tick(t)
            t += timedelta(seconds=step)

    def test_fires_once(self):
        ctl, fired = make(self.tmp.name, [{"name": "A", "time": "06:30", "days": [2]}])
        self.run_ticks(ctl, WED.replace(hour=6, minute=29), 180)
        self.assertEqual(fired, ["A"])

    def test_wrong_day(self):
        ctl, fired = make(self.tmp.name, [{"name": "A", "time": "06:30", "days": [3]}])
        self.run_ticks(ctl, WED.replace(hour=6, minute=29), 180)
        self.assertEqual(fired, [])

    def test_late_tick_still_fires(self):
        ctl, fired = make(self.tmp.name, [{"name": "A", "time": "06:30", "days": [2]}])
        ctl.tick(WED.replace(hour=6, minute=29, second=50))
        ctl.tick(WED.replace(hour=6, minute=33))          # 3 min gap: busy Pi
        self.assertEqual(fired, ["A"])

    def test_clock_jump_does_not_replay(self):
        ctl, fired = make(self.tmp.name, [{"name": "A", "time": "06:30", "days": [2]}])
        ctl.tick(WED.replace(hour=1))                     # boot with a stale clock
        ctl.tick(WED.replace(hour=9))                     # NTP sync jumps 8 hours
        self.assertEqual(fired, [])

    def test_backwards_jump_does_not_refire(self):
        ctl, fired = make(self.tmp.name, [{"name": "A", "time": "01:30", "days": [2]}])
        self.run_ticks(ctl, WED.replace(hour=1, minute=29), 120)
        self.run_ticks(ctl, WED.replace(hour=1, minute=29), 120)   # DST fall-back repeat
        self.assertEqual(fired, ["A"])

    def test_midnight_crossing(self):
        ctl, fired = make(self.tmp.name, [{"name": "A", "time": "00:00", "days": [3]}])
        ctl.tick(WED.replace(hour=23, minute=59, second=55))
        ctl.tick(WED.replace(hour=23, minute=59, second=55) + timedelta(seconds=10))
        self.assertEqual(fired, ["A"])

    def test_paused(self):
        ctl, fired = make(self.tmp.name, [{"name": "A", "time": "06:30", "days": [2]}])
        ctl.store.set("schedules_enabled", False)
        self.run_ticks(ctl, WED.replace(hour=6, minute=29), 120)
        self.assertEqual(fired, [])

    def test_resume_skips_self_clean(self):
        ctl, _ = make(self.tmp.name, [
            {"name": "Heat", "time": "06:00", "days": [2], "mode": "heat"},
            {"name": "Clean", "time": "07:00", "days": [2], "mode": "self_clean"}])
        self.assertEqual(ctl.latest_schedule(WED.replace(hour=8))[1]["name"], "Heat")


class Validation(unittest.TestCase):
    def test_control(self):
        self.assertEqual(c.clean_control({"mode": "cool", "target_f": 72.4}), {"mode": "cool", "target_f": 72})
        for bad in ({"target_f": 1e400}, {"target_f": "nan"}, {"target_f": 200}, {"mode": "turbo"},
                    {"fan": ["auto"]}, {"target_f": True}, {}):
            with self.assertRaises(ValueError, msg=bad):
                c.clean_control(bad)

    def test_schedules(self):
        with self.assertRaises(ValueError):
            c.clean_schedules([{"time": "25:00"}])
        with self.assertRaises(ValueError):
            c.clean_schedules([{"time": "06:00"}] * (c.MAX_SCHEDULES + 1))
        s = c.clean_schedules([{"time": "6:05", "name": "  a   b ", "id": "../x", "days": [6, 0, 0]}])[0]
        self.assertEqual((s["time"], s["name"], s["days"]), ("06:05", "a b", [0, 6]))
        self.assertTrue(s["id"].isalnum())

    def test_minutes_and_price(self):
        for bad in (-1, 1e9, float("inf"), "x"):
            with self.assertRaises(ValueError):
                c.clean_minutes(bad)
        self.assertIsNone(c.clean_price(""))
        with self.assertRaises(ValueError):
            c.clean_price(50)

    def test_corrupt_state_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "state.json").write_text("{not json")
            store = c.Store(Path(tmp))
            self.assertTrue(store.get("schedules"))
            self.assertTrue(list(Path(tmp).glob("state.broken-*.json")))


class Energy(unittest.TestCase):
    def test_integration_skips_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctl, _ = make(tmp, [])
            day = datetime(2026, 11, 1)
            rows = ["time,mode,target_f,indoor_f,outdoor_f,power_w"]
            for i in range(61):                                   # 1 h at 1000 W
                rows.append(f"{(day + timedelta(minutes=i)).isoformat()},heat,70,68,40,1000")
            rows.append(f"{(day + timedelta(hours=5)).isoformat()},heat,70,68,40,1000")  # after a gap
            (ctl.history_dir / "2026-11-01.csv").write_text("\n".join(rows) + "\n")
            self.assertAlmostEqual(ctl.kwh_for(day.date()), 1.0, places=3)


if __name__ == "__main__":
    unittest.main()


class FreezeGuard(unittest.TestCase):
    """The pretend unit, like the real one, ignores the freeze flag when the frame says 16 °C."""

    def test_preset_turns_freeze_on_and_keeps_the_setpoint(self):
        ac = midea.MideaAC("mock", transport=FakeSerial())
        ac.control(mode="heat", target_c=18.0, preset="none")
        st = ac.control(preset="freeze")
        self.assertTrue(st.freeze)
        self.assertEqual(st.to_dict()["target_f"], 46)
        st = ac.control(preset="none")
        self.assertFalse(st.freeze)
        self.assertEqual((st.mode, st.target_c), ("heat", 18.0))

    def test_picking_a_temperature_ends_freeze_guard(self):
        ac = midea.MideaAC("mock", transport=FakeSerial())
        ac.control(mode="heat", target_c=18.0, preset="freeze")
        self.assertTrue(ac.status.freeze)
        st = ac.control(target_c=20.0)                  # the page's + and - buttons send only this
        self.assertFalse(st.freeze)
        self.assertEqual(st.target_c, 20.0)

    def test_next_event_shows_freeze_guard_as_46(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctl, _ = make(tmp, [{"name": "Leave", "time": "16:00", "days": [2], "mode": "heat",
                                 "target_f": 61, "fan": "auto", "preset": "freeze"}])
            nxt = ctl.next_events(now=WED.replace(hour=9))[0]
            self.assertEqual((nxt["mode"], nxt["target_f"]), ("heat", 46))

    def test_schedule_at_the_lowest_setpoint_still_turns_freeze_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            ctl = c.Controller(midea.MideaAC("mock", transport=FakeSerial()), c.Store(home), CFG, home)
            sched = c.clean_schedule({"name": "Leave", "time": "16:00", "days": [0], "mode": "heat",
                                      "target_f": 61, "fan": "auto", "preset": "freeze"})
            ctl.apply_schedule(sched, "Schedule")
            self.assertTrue(ctl.ac.status.freeze)
            self.assertEqual(ctl.ac.status.mode, "heat")
            wake = c.clean_schedule({"name": "Wake", "time": "06:30", "days": [0], "mode": "heat",
                                     "target_f": 68, "fan": "auto", "preset": "none"})
            ctl.apply_schedule(wake, "Schedule")
            self.assertFalse(ctl.ac.status.freeze)
            self.assertEqual(ctl.ac.status.to_dict()["target_f"], 68)
