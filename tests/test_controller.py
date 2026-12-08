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


class FreezeSafety(unittest.TestCase):
    """Cold room and the unit not heating: Freeze guard comes on, whoever turned the unit off."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.unit = FakeSerial()
        self.ctl = c.Controller(midea.MideaAC("mock", transport=self.unit), c.Store(home),
                                dict(CFG, freeze_safety_f=41), home)

    def tearDown(self):
        self.tmp.cleanup()

    def unit_is(self, indoor_c, **state):
        """What the remote (or anything else) left the unit doing, then one poll."""
        self.unit.s.indoor_c = indoor_c
        for k, v in state.items():
            setattr(self.unit.s, k, v)
        self.assertIsNotNone(self.ctl.ac.poll())

    def watch(self, seconds, start=1000.0):
        """Run the check every 10 s, as the schedule thread does."""
        t = start
        while t <= start + seconds:
            self.ctl.freeze_safety(now=t)
            t += 10
        return t

    def notes(self):
        return [a["text"] for a in self.ctl.activity if a["text"].startswith("Freeze safety")]

    def test_cold_and_off_turns_freeze_guard_on_after_a_minute(self):
        self.unit_is(3.0, power=False)                  # 37 °F, switched off with the remote
        self.watch(50)
        self.assertFalse(self.unit.s.power)             # not on one cold reading
        self.watch(70)
        st = self.ctl.ac.status
        self.assertEqual((st.power, st.mode, st.freeze), (True, "heat", True))
        self.assertEqual(len(self.notes()), 1)
        self.assertIn("37°F with the unit off", self.notes()[0])
        self.watch(600, start=2000.0)                   # heating now: nothing more to do
        self.assertEqual(len(self.notes()), 1)

    def test_turned_off_again_comes_back_on(self):
        self.unit_is(3.0, power=False)
        self.watch(70)
        self.unit_is(3.0, power=False)                  # the remote again
        self.watch(70, start=2000.0)
        self.assertTrue(self.unit.s.power and self.unit.s.freeze)
        self.assertEqual(len(self.notes()), 2)

    def test_works_while_schedules_are_paused(self):
        self.ctl.store.set("schedules_enabled", False)
        self.unit_is(3.0, power=False)
        self.watch(70)
        self.assertTrue(self.unit.s.freeze)

    def test_cold_in_a_mode_that_does_not_heat(self):
        for mode in ("cool", "dry", "fan_only"):
            self.unit_is(3.0, power=True, mode=mode, freeze=False)
            self.watch(70, start=1000.0 + 5000 * len(self.notes()))
            self.assertEqual((self.unit.s.mode, self.unit.s.freeze), ("heat", True), mode)

    def test_leaves_a_unit_that_is_heating_alone(self):
        for state in ({"mode": "heat", "target_c": 20.0}, {"mode": "auto", "target_c": 20.0},
                      {"mode": "heat", "target_c": 17.0, "freeze": True}):
            self.unit_is(3.0, power=True, **state)
            before = (self.unit.s.mode, self.unit.s.target_c, self.unit.s.freeze)
            self.watch(600)
            self.assertEqual((self.unit.s.mode, self.unit.s.target_c, self.unit.s.freeze), before)
        self.assertEqual(self.notes(), [])

    def test_off_in_a_warm_room_stays_off(self):
        self.unit_is(5.5, power=False)                  # 41.9 °F: just above the limit
        self.watch(600)
        self.assertFalse(self.unit.s.power)

    def test_a_short_dip_does_not_count(self):
        self.unit_is(3.0, power=False)
        t = self.watch(40)
        self.unit_is(8.0)
        self.ctl.freeze_safety(now=t)
        self.unit_is(3.0)
        self.watch(40, start=t + 10)                    # cold again, but the minute starts over
        self.assertFalse(self.unit.s.power)

    def test_setting_zero_turns_it_off(self):
        self.ctl.cfg["freeze_safety_f"] = 0
        self.unit_is(3.0, power=False)
        self.watch(600)
        self.assertFalse(self.unit.s.power)

    def test_does_not_act_on_a_stale_reading(self):
        self.unit_is(3.0, power=False)
        self.ctl.ac.last_ok -= 60                       # the unit stopped answering a minute ago
        self.watch(600)
        self.assertFalse(self.unit.s.power)

    def test_no_reply_is_reported_once_and_retried(self):
        self.unit_is(3.0, power=False)
        real = self.ctl.ac.control
        calls = []

        def dead(**kw):
            calls.append(kw)
            raise ConnectionError("The indoor unit did not confirm the change")
        self.ctl.ac.control = dead
        t = self.watch(600)
        self.assertGreaterEqual(len(calls), 4)          # every 2 minutes
        self.assertLessEqual(len(calls), 6)
        self.assertEqual(len(self.notes()), 1)
        self.assertIn("didn't come on", self.notes()[0])
        self.ctl.ac.control = real
        self.watch(130, start=t)
        self.assertTrue(self.unit.s.freeze)
        self.assertEqual(len(self.notes()), 2)

    def test_waits_for_a_self_clean_but_not_for_ever(self):
        self.unit_is(3.0, power=False)
        self.ctl.self_clean_running = True
        t = self.watch(c.SELF_CLEAN_ASSUMED_MAX_S - 20)
        self.assertFalse(self.unit.s.power)
        self.watch(60, start=t)
        self.assertTrue(self.unit.s.freeze)

    def test_the_schedule_thread_runs_it_even_when_a_schedule_fails(self):
        ran = []

        def boom(now):
            raise RuntimeError("schedule bug")

        class Once:                                     # one pass through the loop
            def __init__(self): self.n = 0
            def is_set(self): self.n += 1; return self.n > 1
            def wait(self, s): pass
        self.ctl.tick, self.ctl.freeze_safety, self.ctl._stop = boom, lambda: ran.append(1), Once()
        with self.assertLogs("minisplit", level="ERROR"):
            self.ctl.schedule_loop()
        self.assertEqual(ran, [1])

    def test_the_page_is_told_the_limit(self):
        self.assertEqual(self.ctl.snapshot()["freeze_safety_f"], 41)


class Config(unittest.TestCase):
    def load(self, **keys):
        import json
        from minisplit.__main__ import load_config
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(dict({"password": "x"}, **keys)))
            return load_config(path)

    def test_freeze_safety_defaults_to_46_for_a_config_written_before_it_existed(self):
        self.assertEqual(self.load()["freeze_safety_f"], 46)

    def test_freeze_safety_values(self):
        self.assertEqual(self.load(freeze_safety_f=0)["freeze_safety_f"], 0)
        self.assertEqual(self.load(freeze_safety_f=45)["freeze_safety_f"], 45)
        for bad in (20, 75, "41", True, None):
            with self.assertRaises(SystemExit, msg=repr(bad)):
                self.load(freeze_safety_f=bad)
