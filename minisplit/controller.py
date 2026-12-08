"""
Storage, scheduling, polling, energy and history. No web code in here.
"""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import threading
import time
import uuid
from collections import deque
from datetime import date, datetime, timedelta
from pathlib import Path

from . import midea

log = logging.getLogger("minisplit")

MAX_SCHEDULES = 50
SETPOINT_MIN_F, SETPOINT_MAX_F = 61, 86
OFF_TIMER_MAX_MIN = 24 * 60
SELF_CLEAN_ASSUMED_MAX_S = 50 * 60     # MrCool: cycle ends on its own after 20-45 min
FREEZE_SAFETY_AFTER_S = 60             # the room must read cold this long before freeze safety acts
FREEZE_SAFETY_RETRY_S = 120            # between tries when the unit doesn't take the command

DEFAULT_SCHEDULES = [
    {"name": "Wake",    "time": "06:30", "days": [0, 1, 2, 3, 4], "mode": "heat", "target_f": 70, "fan": "auto",   "preset": "none"},
    {"name": "Leave",   "time": "08:30", "days": [0, 1, 2, 3, 4], "mode": "heat", "target_f": 64, "fan": "auto",   "preset": "none"},
    {"name": "Home",    "time": "17:00", "days": [0, 1, 2, 3, 4], "mode": "heat", "target_f": 70, "fan": "auto",   "preset": "none"},
    {"name": "Weekend", "time": "08:00", "days": [5, 6],          "mode": "heat", "target_f": 70, "fan": "auto",   "preset": "none"},
    {"name": "Sleep",   "time": "22:30", "days": [0, 1, 2, 3, 4, 5, 6], "mode": "heat", "target_f": 66, "fan": "silent", "preset": "sleep"},
]


# --------------------------------------------------------------------------
# Validation (everything coming from the web goes through these)
# --------------------------------------------------------------------------
def _number(value, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number")
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
    if not math.isfinite(n):
        raise ValueError(f"{name} must be a number")
    return n


def _choice(value, allowed, name: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"unknown {name}: {value!r}")
    return value


def clean_control(body: dict) -> dict:
    """Validate a manual control request. Returns kwargs for Controller.apply."""
    out = {}
    if "mode" in body:
        out["mode"] = _choice(body["mode"], ("off", *midea.MODE_CODES), "mode")
    if "target_f" in body:
        t = round(_number(body["target_f"], "setpoint"))
        if not SETPOINT_MIN_F <= t <= SETPOINT_MAX_F:
            raise ValueError(f"setpoint must be {SETPOINT_MIN_F}–{SETPOINT_MAX_F} °F")
        out["target_f"] = t
    if "fan" in body:
        out["fan"] = _choice(body["fan"], midea.FAN_SPEEDS, "fan speed")
    if "swing" in body:
        out["swing"] = _choice(body["swing"], midea.SWING, "louver setting")
    if "preset" in body:
        out["preset"] = _choice(body["preset"], midea.PRESETS, "preset")
    if not out:
        raise ValueError("nothing to change")
    return out


def clean_schedule(s) -> dict:
    if not isinstance(s, dict):
        raise ValueError("each schedule must be an object")
    try:
        t = datetime.strptime(str(s["time"]), "%H:%M").strftime("%H:%M")
    except (KeyError, ValueError):
        raise ValueError("schedule time must look like 06:30") from None
    days = s.get("days", [])
    if not isinstance(days, list):
        raise ValueError("days must be a list")
    days = sorted({int(_number(d, "day")) for d in days})
    if any(not 0 <= d <= 6 for d in days):
        raise ValueError("days must be 0 (Mon) to 6 (Sun)")
    mode = _choice(s.get("mode", "heat"), ("off", "self_clean", *midea.MODE_CODES), "mode")
    fan = _choice(s.get("fan", "auto"), midea.FAN_SPEEDS, "fan speed")
    preset = _choice(s.get("preset", "none"), midea.PRESETS, "preset")
    target = round(_number(s.get("target_f", 70), "setpoint"))
    if not SETPOINT_MIN_F <= target <= SETPOINT_MAX_F:
        raise ValueError(f"setpoint must be {SETPOINT_MIN_F}–{SETPOINT_MAX_F} °F")
    sid = str(s.get("id") or "")
    if not (sid.isalnum() and len(sid) <= 16):
        sid = uuid.uuid4().hex[:8]
    name = " ".join(str(s.get("name", "Schedule")).split())[:30] or "Schedule"
    return {"id": sid, "name": name, "enabled": bool(s.get("enabled", True)),
            "time": t, "days": days, "mode": mode,
            "target_f": target, "fan": fan, "preset": preset}


def clean_schedules(items) -> list:
    if not isinstance(items, list):
        raise ValueError("schedules must be a list")
    if len(items) > MAX_SCHEDULES:
        raise ValueError(f"at most {MAX_SCHEDULES} schedules")
    out, seen = [], set()
    for item in items:
        s = clean_schedule(item)
        while s["id"] in seen:
            s["id"] = uuid.uuid4().hex[:8]
        seen.add(s["id"])
        out.append(s)
    return out


def clean_minutes(value) -> float:
    m = _number(value, "minutes")
    if not 0 <= m <= OFF_TIMER_MAX_MIN:
        raise ValueError(f"off timer must be 0–{OFF_TIMER_MAX_MIN} minutes")
    return m


def clean_price(value):
    if value in (None, ""):
        return None
    p = _number(value, "rate")
    if not 0 <= p < 5:
        raise ValueError("rate should be in dollars per kWh, like 0.15")
    return round(p, 4)


# --------------------------------------------------------------------------
# Persistent settings
# --------------------------------------------------------------------------
def write_json_atomic(path: Path, data, mode: int = 0o600) -> None:
    """Write, fsync, then rename, so a power cut never leaves a half-written file."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


class Store:
    """Schedules and settings in state.json. All access is locked."""

    def __init__(self, home: Path):
        self.path = home / "state.json"
        self.lock = threading.RLock()
        self.data = self._load()
        self.data.setdefault("schedules_enabled", True)
        self.data.setdefault("schedules", [])
        self.data.setdefault("off_at", None)
        self.data.setdefault("price_per_kwh", None)
        self.save()

    def _load(self) -> dict:
        if not self.path.exists():
            return {"schedules": clean_schedules(DEFAULT_SCHEDULES)}
        try:
            data = json.loads(self.path.read_text())
            if not isinstance(data, dict):
                raise ValueError("not an object")
            data["schedules"] = clean_schedules(data.get("schedules", []))
            off_at = data.get("off_at")
            data["off_at"] = off_at if isinstance(off_at, (int, float)) and math.isfinite(off_at) else None
            data["price_per_kwh"] = clean_price(data.get("price_per_kwh"))
            data["schedules_enabled"] = bool(data.get("schedules_enabled", True))
            return data
        except (OSError, ValueError) as e:
            backup = self.path.with_suffix(f".broken-{int(time.time())}.json")
            log.error("state.json unreadable (%s); moved to %s and starting fresh", e, backup.name)
            try:
                os.replace(self.path, backup)
            except OSError:
                pass
            return {"schedules": clean_schedules(DEFAULT_SCHEDULES)}

    def save(self) -> None:
        with self.lock:
            write_json_atomic(self.path, self.data)

    def get(self, key):
        with self.lock:
            return json.loads(json.dumps(self.data[key]))

    def set(self, key, value) -> None:
        with self.lock:
            self.data[key] = value
            self.save()


# --------------------------------------------------------------------------
# Controller
# --------------------------------------------------------------------------
class Controller:
    def __init__(self, ac: midea.MideaAC, store: Store, cfg: dict, home: Path):
        self.ac, self.store, self.cfg = ac, store, cfg
        self.history_dir = home / "history"
        self.history_dir.mkdir(exist_ok=True)
        self.activity: deque = deque(maxlen=60)
        self._fired: dict[str, datetime] = {}       # "id@YYYY-MM-DD HH:MM" -> when fired
        self._last_tick: datetime | None = None
        self._last_history = 0.0
        self._last_extras = 0.0
        self._cap_attempts = 0
        self._silent = False                        # warned that the unit stopped answering
        self._last_notify = 0.0                     # last "dongle online" notice to the unit
        self.heartbeat = {"poll": time.monotonic(), "schedule": time.monotonic()}
        # power
        self.power_w: float | None = None
        self.power_supported: bool | None = None
        self._power_misses = 0
        self._energy_cache: dict[str, float] = {}
        self._today_cache = (0.0, 0.0)              # (computed at, kWh)
        # self-clean
        self.self_clean_running: bool | None = None
        self.self_clean_started: float | None = None
        # freeze safety
        self._cold_since: float | None = None       # monotonic: cold and not heating since then
        self._safety_tried: float | None = None     # monotonic: last command sent
        self._safety_failed = False                 # the failure is already in the activity list
        self._stop = threading.Event()

    def note(self, text: str) -> None:
        log.info(text)
        self.activity.appendleft({"t": datetime.now().strftime("%a %H:%M"), "text": text})

    def stop(self) -> None:
        self._stop.set()

    def recheck(self) -> bool:
        """Forced check from the page: reopen the port if needed and poll once, now."""
        ok = self.ac.recheck() is not None
        if ok:
            self._last_extras = 0.0                 # power and self-clean on the next poll too
        self.note("Check: the unit is answering" if ok else "Check: no reply from the unit")
        return ok

    # -- applying settings -------------------------------------------------
    def apply(self, source: str, mode=None, target_f=None, fan=None, swing=None, preset=None) -> None:
        target_c = None if target_f is None else midea.f_to_c(float(target_f))
        self.ac.control(mode=mode, target_c=target_c, fan=fan, swing=swing, preset=preset)
        parts = [p for p in (
            mode and mode.replace("_", " "),
            target_f is not None and mode != "off" and f"{int(target_f)}°F",
            fan and mode != "off" and f"fan {fan}",
            swing and f"louver {swing}",
            preset and preset != "none" and mode != "off" and preset,
        ) if p]
        self.note(f"{source}: {', '.join(parts) or 'updated'}")

    def start_self_clean(self, source: str, on: bool = True) -> None:
        state = self.ac.set_self_clean(on)
        if on:
            self.self_clean_started = time.time()
            self.self_clean_running = True if state is None else state
            self.note(f"{source}: self-clean started")
        else:
            self.self_clean_started = None
            self.self_clean_running = False if state is None else state
            self.note(f"{source}: self-clean stopped")

    def apply_schedule(self, s: dict, why: str) -> None:
        label = f"{why} {s['name']}"
        if s["mode"] == "self_clean":
            self.start_self_clean(label)
        elif s["mode"] == "off":
            self.apply(label, mode="off")
        else:
            self.apply(label, mode=s["mode"], target_f=s["target_f"], fan=s["fan"], preset=s["preset"])

    # -- freeze safety -----------------------------------------------------
    def freeze_safety(self, now: float | None = None) -> None:
        """Turn Freeze guard on when the room is cold and the unit isn't heating.

        This is the backstop behind the schedules: it doesn't care who turned the unit off
        (remote, page, off timer, a schedule) and it runs while schedules are paused. It only
        acts on a fresh reading that has stayed under `freeze_safety_f` for a minute.
        """
        limit_f = self.cfg.get("freeze_safety_f", 0)
        now = time.monotonic() if now is None else now
        st = self.ac.status
        cold = bool(limit_f and st is not None and self.ac.connected and st.indoor_c is not None
                    and st.indoor_c * 1.8 + 32 < limit_f
                    and not (st.power and st.mode in ("heat", "auto")))
        if not cold:
            self._cold_since, self._safety_tried, self._safety_failed = None, None, False
            return
        if self._cold_since is None:
            self._cold_since = now
        waited = now - self._cold_since
        if waited < FREEZE_SAFETY_AFTER_S:
            return
        if self.self_clean_running and waited < SELF_CLEAN_ASSUMED_MAX_S:
            return                                  # let a self-clean finish, but never wait for ever
        if self._safety_tried is not None and now - self._safety_tried < FREEZE_SAFETY_RETRY_S:
            return
        self._safety_tried = now
        room = f"{st.indoor_c * 1.8 + 32:.0f}°F"
        was = st.effective_mode.replace("_", " ")
        try:
            after = self.ac.control(preset="freeze")
            ok = after.power and after.mode == "heat"
            problem = "the unit didn't switch to heat"
        except (ConnectionError, ValueError) as e:
            ok, problem = False, str(e)
        if ok:
            self._safety_failed = False
            holding = "Freeze guard 46° is on" if after.freeze else f"heating to {midea.c_to_f(after.target_c)}°F"
            self.note(f"Freeze safety: room at {room} with the unit {'off' if was == 'off' else 'in ' + was}, "
                      f"so {holding}")
        elif not self._safety_failed:               # say it once, keep trying quietly
            self._safety_failed = True
            log.warning("freeze safety could not turn the heat on: %s", problem)
            self.note(f"Freeze safety: room at {room} but the heat didn't come on ({problem}). Trying again")

    # -- schedule maths ----------------------------------------------------
    @staticmethod
    def _occurrence(s: dict, day: date) -> datetime:
        h, m = map(int, s["time"].split(":"))
        return datetime(day.year, day.month, day.day, h, m)

    def latest_schedule(self, now: datetime | None = None):
        """The climate schedule entry that should be in effect now (self-clean entries skipped)."""
        now = now or datetime.now()
        best = None
        for s in self.store.get("schedules"):
            if not s["enabled"] or not s["days"] or s["mode"] == "self_clean":
                continue
            for back in range(8):
                day = (now - timedelta(days=back)).date()
                if day.weekday() in s["days"]:
                    when = self._occurrence(s, day)
                    if when <= now:
                        if best is None or when > best[0]:
                            best = (when, s)
                        break
        return best

    def next_events(self, count: int = 6, now: datetime | None = None):
        now = now or datetime.now()
        events = []
        for s in self.store.get("schedules"):
            if not s["enabled"]:
                continue
            for ahead in range(8):
                day = (now + timedelta(days=ahead)).date()
                when = self._occurrence(s, day)
                if day.weekday() in s["days"] and when > now:
                    events.append((when, s))
                    break
        events.sort(key=lambda e: e[0])
        def shown(s):                               # freeze guard is always heat at 46 °F
            freeze = s["preset"] == "freeze" and s["mode"] not in ("off", "self_clean")
            return ("heat", midea.c_to_f(midea.FREEZE_PROTECT_C)) if freeze else (s["mode"], s["target_f"])
        return [{"at": w.isoformat(timespec="minutes"), "name": s["name"], "mode": shown(s)[0],
                 "target_f": shown(s)[1]} for w, s in events[:count]]

    def due_schedules(self, now: datetime) -> list:
        """Schedules whose time fell in (last tick, now].

        Catches up if a tick was late (busy Pi, slow serial) and fires each
        occurrence once. If the clock jumps (NTP sync after boot, DST fall-back)
        by more than 10 minutes, nothing is replayed.
        """
        last = self._last_tick
        self._last_tick = now
        if last is None or now <= last or now - last > timedelta(minutes=10):
            last = now - timedelta(seconds=15)
        due = []
        for s in self.store.get("schedules"):
            if not s["enabled"]:
                continue
            for day in {last.date(), now.date()}:
                if day.weekday() not in s["days"]:
                    continue
                when = self._occurrence(s, day)
                key = f"{s['id']}@{when:%Y-%m-%d %H:%M}"
                if last < when <= now and key not in self._fired:
                    self._fired[key] = now
                    due.append(s)
        cutoff = now - timedelta(days=2)
        for k in [k for k, t in self._fired.items() if t < cutoff]:
            del self._fired[k]
        return due

    # -- background loops --------------------------------------------------
    def poll_loop(self) -> None:
        while not self._stop.is_set():
            self.heartbeat["poll"] = time.monotonic()
            try:
                if self.ac.poll() is None:
                    # A single miss is routine (the unit goes quiet for a few seconds about every
                    # 4-5 minutes); the page only calls it disconnected after 30 s of silence.
                    if self.ac.connected:
                        log.info("missed one poll, will retry (heard: %s)", self.ac.poll_miss)
                    elif not self._silent:
                        self._silent = True
                        log.warning("no reply from the indoor unit for 30 s (heard: %s)", self.ac.poll_miss)
                else:
                    if self._silent:
                        self._silent = False
                        log.info("the indoor unit is answering again")
                    if time.time() - self._last_extras >= 15:
                        self._last_extras = time.time()
                        self._poll_extras()
                self._record_history()
            except Exception:
                # Whatever went wrong, never keep polling a port that may be dead
                # (2026-11-24: an error pyserial didn't wrap repeated for 90 minutes).
                log.exception("poll failed, reopening the serial port")
                self.ac.reopen()
            self._stop.wait(self.cfg["poll_seconds"])

    def _poll_extras(self) -> None:
        """Capabilities once, then power and self-clean state every 15 s."""
        if self.ac.capabilities is None and self._cap_attempts < 3:
            self._cap_attempts += 1
            self.ac.read_capabilities()

        if self.power_supported is not False:
            w = self.ac.read_power()
            if w is None:
                self._power_misses += 1
                if self._power_misses >= 8 and self.power_supported is None:
                    self.power_supported = False
                    self.note("This unit doesn't report power use")
            else:
                self._power_misses = 0
                self.power_w = w
                if w > 0:
                    self.power_supported = True

        if self.ac.supports_self_clean is not False:
            running = self.ac.read_self_clean()
            if running is not None:
                if self.self_clean_running and not running:
                    self.note("Self-clean finished")
                    self.self_clean_started = None
                self.self_clean_running = running
        if self.self_clean_started and time.time() - self.self_clean_started > SELF_CLEAN_ASSUMED_MAX_S:
            self.self_clean_started = None          # no state from the unit; assume it finished

        # Play the Wi-Fi dongle: tell the unit every 2 minutes that we are online. Last, so the
        # unit has the 5 s until the next poll to digest it.
        if time.time() - self._last_notify >= 120:
            self._last_notify = time.time()
            self.ac.network_notify()

    def schedule_loop(self) -> None:
        while not self._stop.is_set():
            self.heartbeat["schedule"] = time.monotonic()
            try:
                self.tick(datetime.now())
            except Exception as e:
                log.exception("schedule tick failed")
                self.note(f"Schedule error: {e}")
            try:                                    # on its own, so a schedule error can't stop it
                self.freeze_safety()
            except Exception:
                log.exception("freeze safety check failed")
            self._stop.wait(10)

    def tick(self, now: datetime) -> None:
        off_at = self.store.get("off_at")
        if off_at and now.timestamp() >= off_at:
            try:
                self.apply("Off timer", mode="off")
                self.store.set("off_at", None)
            except ConnectionError:
                self.store.set("off_at", now.timestamp() + 60)
                self.note("Off timer: unit didn't answer, trying again in a minute")

        due = self.due_schedules(now)               # always called, so the window keeps moving
        if not self.store.get("schedules_enabled"):
            return
        for s in due:
            try:
                self.apply_schedule(s, "Schedule")
            except (ConnectionError, ValueError) as e:
                self.note(f"Schedule {s['name']} failed: {e}")

    # -- history -----------------------------------------------------------
    def _record_history(self) -> None:
        if time.time() - self._last_history < 60 or not self.ac.status or not self.ac.connected:
            return
        self._last_history = time.time()
        st = self.ac.status.to_dict()
        path = self.history_dir / f"{datetime.now():%Y-%m-%d}.csv"
        new = not path.exists()
        with path.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "mode", "target_f", "indoor_f", "outdoor_f", "power_w"])
            w.writerow([datetime.now().isoformat(timespec="seconds"), st["effective_mode"],
                        st["target_f"], st["indoor_f"], st["outdoor_f"],
                        "" if self.power_w is None else round(self.power_w, 1)])
        if new:
            self._prune_history()

    def _prune_history(self) -> None:
        cutoff = datetime.now() - timedelta(days=self.cfg["history_days"])
        for p in self.history_dir.glob("*.csv"):
            try:
                if datetime.strptime(p.stem, "%Y-%m-%d") < cutoff:
                    p.unlink()
            except (ValueError, OSError):
                pass

    def _read_day(self, day: date) -> list:
        p = self.history_dir / f"{day}.csv"
        if not p.exists():
            return []
        try:
            with p.open(newline="") as f:
                return list(csv.DictReader(f))
        except (OSError, csv.Error):
            return []

    def _day_kwh(self, day: date) -> float:
        wh, prev = 0.0, None
        for r in self._read_day(day):
            try:
                w = float(r.get("power_w") or "nan")
                t = datetime.fromisoformat(r["time"]).timestamp()
            except (ValueError, KeyError, TypeError):
                prev = None
                continue
            if not math.isfinite(w):
                prev = None
                continue
            if prev and 0 < t - prev[0] <= 180:     # skip gaps when the Pi was off
                wh += (w + prev[1]) / 2 * (t - prev[0]) / 3600
            prev = (t, w)
        return wh / 1000

    def kwh_for(self, day: date) -> float:
        if day == date.today():
            at, val = self._today_cache
            if time.time() - at > 60:
                val = self._day_kwh(day)
                self._today_cache = (time.time(), val)
            return val
        key = str(day)
        if key not in self._energy_cache:
            if len(self._energy_cache) > 400:
                self._energy_cache.clear()
            self._energy_cache[key] = self._day_kwh(day)
        return self._energy_cache[key]

    def energy(self, days: int) -> list:
        today = date.today()
        return [{"date": str(d), "kwh": round(self.kwh_for(d), 3)}
                for d in (today - timedelta(days=i) for i in range(days - 1, -1, -1))]

    def history(self, hours: float) -> list:
        since = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
        rows, day = [], (datetime.now() - timedelta(hours=hours)).date()
        while day <= date.today():
            rows += [r for r in self._read_day(day) if r.get("time", "") >= since]
            day += timedelta(days=1)
        step = max(1, len(rows) // 400)             # keep the payload small
        return rows[::step]

    # -- snapshot for the page ----------------------------------------------
    def snapshot(self) -> dict:
        st = self.ac.status.to_dict() if self.ac.status else None
        latest = self.latest_schedule()
        today = date.today()
        month = sum(self.kwh_for(today.replace(day=d)) for d in range(1, today.day + 1))
        return {
            "connected": self.ac.connected,
            "status": st,
            "power": {
                "supported": self.power_supported,
                "watts": self.power_w,
                "today_kwh": round(self.kwh_for(today), 3),
                "month_kwh": round(month, 2),
                "price_per_kwh": self.store.get("price_per_kwh"),
            },
            "self_clean": {
                "supported": self.ac.supports_self_clean,
                "running": self.self_clean_running,
                "started_at": self.self_clean_started,
            },
            "schedules_enabled": self.store.get("schedules_enabled"),
            "schedules": self.store.get("schedules"),
            "off_at": self.store.get("off_at"),
            "freeze_safety_f": self.cfg.get("freeze_safety_f", 0),
            "current_schedule": latest[1]["name"] if latest else None,
            "next": self.next_events(),
            "activity": list(self.activity)[:25],
            "now": datetime.now().isoformat(timespec="seconds"),
        }
