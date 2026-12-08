# CLAUDE.md

Project memory for Claude Code. Read this before changing anything.

## What this is

A local, cloud-free controller for a **MrCool DIY 12k BTU 5th-gen mini-split**
(Midea-built). A Raspberry Pi talks to the indoor unit over its "USB" port, which
is really **9600 8N1 UART** using the Midea serial protocol, and serves a web page
for control, schedules, power/cost, history and self-clean.

Owner's setup and preferences:
- Pi sits in a shed about 10 ft from the indoor unit. Wiring: Pi → 10 ft USB 2.0
  extension → DSD TECH SH-U09C2 (FTDI, jumper on 5V) → USB-A screw-terminal plug
  → indoor unit. TXD→D+, RXD→D−, GND→GND, VBUS unconnected.
- US user: **°F everywhere in the UI**. The wire protocol is °C (0.5 °C steps).
- Goals: no cloud, everything local, reliable, secure, nice-looking UI.
- Built against captured frames and a mock unit, then run on the owner's unit since
  2026-11-23: see "Verified on the owner's unit". Not yet tried there: self-clean, mode
  and fan changes from the page, comparing with the unit's display, the ESPHome config.

## Layout

    minisplit/
      __main__.py    entry point: config load/validate, threads, systemd notify/watchdog, signals
      midea.py       protocol: frame build/parse, CRC, MideaAC device class (locking, reconnect)
      controller.py  Store (state.json), validation (clean_*), Controller (poll, schedules, energy, history)
      web.py         ThreadingHTTPServer + JSON API + security checks
      fake_ac.py     pretend indoor unit used by --mock and the tests
      static/        index.html, app.js, app.css (no inline JS/CSS: the CSP forbids it)
    tests/           unittest suite (protocol vectors, scheduler, validation, web attacks, real pty serial)
    deploy/          minisplit.service (hardened systemd unit), install.sh, uninstall.sh,
                     solar-addon.json (registration as a tab of the solar dashboard)
    setup.sh         guided setup: asks for adapter, port, password, freeze safety, time zone,
                     then runs deploy/install.sh and applies the answers
    esphome-alternative/  ESPHome YAML for an ESP8266 dongle instead of the Pi (separate path)
    docs/screenshots/     UI previews

## Commands

    python3 -m minisplit --mock --home /tmp/ms    # run with the pretend unit, http://localhost:8080
    python3 -m minisplit --debug                  # real unit, logs every frame (>> sent, << received)
    python3 -m unittest discover -s tests -t .    # all tests (~2 s); must stay green
    python3 -m pyflakes minisplit tests           # lint (pip install pyflakes)
    sudo ./deploy/install.sh                      # on the Pi: install/update the service
    sudo ./setup.sh                               # the same, asking for the settings first (--dry-run to look)

The first run creates `<home>/config.json` with a random password and logs it.

## Hard rules

1. **Dependencies: Python stdlib + pyserial only.** No Flask, no asyncio rewrite,
   no npm. The Pi runs this for years; fewer moving parts wins.
2. **Never edit the hex vectors in tests/test_protocol.py.** They are real
   captured frames. If a vector fails, the code is wrong.
3. **Every value from HTTP goes through a `clean_*` validator** in controller.py (or an
   explicit type and range check in web.py) before it reaches the controller or disk. Add a test for each new field.
4. **Keep the web security checks** in web.py: Host allow-list (DNS rebinding),
   JSON-only + same-origin POSTs (CSRF), constant-time auth, 64 KB body cap,
   CSP headers. tests/test_web.py covers them; add a test for any new endpoint.
5. **No inline `<script>`, `style=""` or event-handler attributes** in HTML. The
   CSP is `script-src 'self'; style-src 'self'`. Set styles from JS via the CSSOM.
6. **All serial I/O goes through `MideaAC._transact` / `_send_only`**, which hold
   the lock and handle reconnects. Never touch `ac.ser` directly.
7. Writes to state.json go through `Store.set` (atomic + fsync). History is one
   append-only CSV per day.
8. UI copy is plain, friendly English. Temperatures in °F.

## Architecture

Three threads plus the HTTP server's per-request threads:
- **poll** (`Controller.poll_loop`): status query every `poll_seconds`; every 15 s
  also power and self-clean state; capability query (B5) once at start; writes a
  history row each minute.
- **schedule** (`Controller.schedule_loop`): every 10 s calls `tick(now)`: off
  timer, then `due_schedules(now)`, which fires each schedule whose time falls in
  (last tick, now]. Late ticks catch up; clock jumps over 10 min (NTP at boot,
  DST fall-back) don't replay; keys `id@YYYY-MM-DD HH:MM` prevent double firing.
  After each tick, in its own try block, it calls `freeze_safety()`: room under the config's
  `freeze_safety_f` (46 °F, the owner's choice on 2026-12-03 to buy time; 0 = off) for 60 s on a fresh reading and the unit not on in heat or
  auto → `control(preset="freeze")`. It ignores `schedules_enabled`, retries every 2 min if the
  unit doesn't take it (one activity note per failure streak), and waits at most
  `SELF_CLEAN_ASSUMED_MAX_S` for a running self-clean. Owner's reason: plants in the shed must
  never freeze, whatever the remote or the schedules last did. Not yet seen firing on the real unit.
- **watchdog**: sends `WATCHDOG=1` to systemd only while both heartbeats are under
  90 s old. WatchdogSec=120 in the unit, so a hung thread gets the service restarted.

`MideaAC` holds one lock per exchange, so polls, schedules and web commands never
interleave frames. On a port error (`PORT_ERRORS`: OSError or termios.error, adapter
unplugged) it closes the port and retries about every 5 s; 10 s was measured on the live
service. The reconnect logic is tested in tests/test_serial.py over a real pty.

Resources measured with the mock: ~24 MB RSS, 4 threads, CPU too small to measure
at 5 s polling.

## Protocol notes (what's verified and what isn't)

Frame: `AA len AC (len^AC) 00 00 00 00 proto type | body... | crc8(body) | checksum`
- `(len^AC)` is what our frames carry in byte 3; the unit sends 00 there and it is not checked.
- len = total length − 1; crc8 = CRC-8/MAXIM over the body; checksum = two's
  complement of the sum of bytes 1..n−1.
- Byte 8 (proto): units differ (0x00 / 0x02 / 0x03). The code adopts whatever the
  unit replies with and cycles through the variants if there's no answer.
- type 0x03 = query, 0x02 = set. Message id is the last body byte.

Verified byte-for-byte against captured traffic (vectors in tests):
- Status query `41 81 00 FF 03 FF 00 02` + 12×00 + `03` + id. Reply body starts `C0`.
- Set `40 ...` 24-byte body. body[1]: 0x01 power, 0x02 always, 0x40 beep.
  body[2]: mode<<5 | (°C−16) | 0x10 for +0.5. body[3] fan (20/40/60/80/100/102=auto).
  body[4..6] `7F 7F 00` (no unit-side timers). body[7] 0x30|swing (V=0x0C, H=0x03).
  body[8] 0x20 turbo, body[9] 0x80 eco, body[10] 0x01 sleep / 0x02 turbo / 0x04 °F display,
  body[21] 0x80 freeze protection.
- Status reply: target °C in body[2], indoor body[11], outdoor body[12] ((x−50)/2 with
  tenths in body[15]), eco body[9]&0x10, sleep body[10]&0x01, turbo body[8]&0x20 or body[10]&0x02.
- Display toggle `41 61 00 FF 02 00 02 00` + 13×00 + id (type 0x03).
- Power query `41 21 01 44` + 17×00 + `04` + id. Reply `C1 21 01 44 ...`, watts×10 in
  body[16..18]. **Format varies by unit: BCD or plain binary.** `power_format=auto`
  switches to binary for good once it sees a non-decimal nibble. Ambiguous values
  decode as BCD.
- Capabilities `B5 01 00` + id (page 0), `B5 01 01 01` + id (page 1). Entries are
  `id_lo id_hi len values...`; 0x0039 = self-clean, 0x0216 = energy.
- Properties: query `B1 count (id_lo id_hi)...`, set `B0 count (id_lo id_hi len value...)...`.
  Reply entries `id_lo id_hi flag len value`, where flag&0x10 means rejected.

**Not yet verified on this unit:**
- Self-clean via property 0x39 over UART. It's documented for the Wi-Fi/LAN path
  (midea-lan), and the dongle normally passes these frames through, but nobody has
  confirmed it on a MrCool 5th gen over serial. Fallback: the remote's Self Clean button.
- Whether the watts are right: about 10% under the inverter's load reading (below), but
  no reference meter has been compared yet.
- The ESPHome alternative: ESPHome issue #16601 reports ESP8266 UART RX trouble
  since 2026.1.0.

**Verified on the owner's unit (first hardware session, 2026-11-23):**
- It answers to proto byte `0x03`. Status polls and a setpoint change (65 → 66 → 65 °F,
  read back from the unit) work without a network-status handshake, but see "Short
  silences" below for what the unanswered queries cost.
- Capabilities reply arrives (B5); self-clean (0x39) is listed as supported, not yet run.
- Power is reported, auto-detected as `binary` (661 W heating, 8-12 W idle).
- Short silences: since at least 2026-11-25, ~300 polls/day (one every 4-5 min) get no reply to
  either try (4 s); the next poll 5 s later works, so the page never showed disconnected. They
  land at the same second of the minute, drifting ~1 s/hour against the Pi's NTP clock, so it is
  a once-a-minute event on the unit's own clock, not our poll rate (~1 small frame/s at most at
  9600 baud). Since 2026-12-01 a single miss logs at INFO as `missed one poll ... (heard: ...)`
  with whatever the unit sent (`poll_miss`: frames queued before our query, other frame types,
  stray bytes); WARNING only after 30 s of silence.
  **Captured 2026-12-01 19:09:38:** the unit sends a network-status query (type 0x63, proto 0x08,
  zero body) `aa 1e ac 00 00 00 00 00 08 63` + 19×00 (body) + `00` (crc) + `cb` before our poll, repeats it, and our
  C0 reply arrives garbled ("bad" frame) with stray bytes. So the misses are collisions with
  unanswered 0x63 requests. Since 2026-12-01 we play the Wi-Fi dongle, as MideaUART does
  (dudanov, NetworkNotifyData): every 0x63 seen (queued before a query or during one) gets an
  immediate 0x63 reply echoing its proto byte, 20-byte body `01 01 04 ip3 ip2 ip1 ip0 FF 00` + 11×00
  (byte 8 bit 0 = NOT connected), and every 2 min an unprompted 0x0D with the same body. A 0x63's
  proto byte is not adopted for our own frames. Capture and layout are in tests/test_serial.py.
  Check after deploying: `missed one poll` should become rare; the log says once
  "answered the unit's network-status query".
- Unplug/replug (7), 2026-11-24: failed at first. With the adapter gone, pyserial's
  `reset_input_buffer()` raises `termios.error`, which is **not** an `OSError`, so the port was
  never dropped and every poll logged a traceback until a restart. Now caught (`PORT_ERRORS` in
  midea.py, test in tests/test_serial.py). The adapter comes back under a new ttyUSB number,
  which the by-id path hides. The page's **Check now** button (`POST /api/refresh`) reopens the
  port and polls at once (4 s at most; the solar dashboard's proxy gives up after 20 s).
  Proven on the live service the same day by detaching the FTDI driver for 40 s
  (USBDEVFS_DISCONNECT/CONNECT, no root needed: the login user is in `plugdev`): back in 10 s.
  The poll loop also reopens the port after any unexpected exception.
- Watts vs the Sungold inverter's load reading (5-minute slots, night, car idle, 2026-11-23/24):
  slot-to-slot changes fit with slope 1.1, r 0.92, so the unit's figure is about 10% under the
  inverter's, within what two unmetered readings can show. Still no reference meter.
  The unit is fed from the inverter's output, so its energy is solar/battery unless the
  inverter is passing the grid through; this project doesn't know which, and the cost on the
  page is simply kWh x rate.
- Freeze protection ("Freeze guard 46°", body[21] 0x80), 2026-12-03: the unit **ignores the flag
  when the frame's setpoint is 16 °C** (body[2] low bits 0) and just heats to 17 °C; with 17 °C
  or more in the frame it turns freeze protection on (status body[21] 0x80 reads back, 8 W at
  68 °F indoors). `set_frame` therefore never sends freeze with less than `FREEZE_FRAME_MIN_C`.
  The accepted frame is a vector in tests/test_protocol.py; the pretend unit copies the rule.
  The B5 capability 0x0213 (freeze protection, msmart's id) reads 01 on this unit.
- 17 °C (63 °F) is the unit's real heat floor: 16 °C in body[2] reads back as 17, and so does
  16 °C sent msmart's way (body[2] low bits 0, body[18] = °C − 12 = 4), tried 2026-12-03.
  The page still offers 61 °F.
- Still to do from the checklist below: compare with the unit's display (3), mode and fan
  changes (4), self-clean (6).

Sources: esphome/esphome #16601, #19316, #21607; esphome/feature-requests #3192;
dudanov/MideaUART StatusData.cpp, PRs #37 and #56, issue #55; wuwentao/midea-lan #134
(self-clean property); mill1000/midea-msmart #142 (B5 frames); MrCool remote manual
(self-clean shows "CL" and ends itself after 20–45 min).

## First run on real hardware (checklist)

1. `python3 -m minisplit --debug` and confirm `<<` frames arrive. If not, swap
   TXD/RXD, check the adapter jumper is on 5V, check `dialout` group membership.
2. Note the logged proto byte and capabilities. Update "Not yet verified" above.
3. Compare the page's room temperature and setpoint with the unit's display.
4. Change mode, temperature and fan from the page; confirm the unit beeps/acts.
5. Watch the watts for a few minutes. If they look far too low, set
   `power_format: "binary"`; if they jump wildly, set `"bcd"`.
6. Try self-clean in Cool mode. Record whether the unit shows "CL".
7. Unplug the USB extension for 30 s and plug it back in. It should reconnect by itself.

## Long cable runs

Over roughly 15 ft: SH-U09C2 at the Pi → TTL-to-RS485 module (auto-direction) →
twisted pair (Cat5) → second module at the unit, powered from the port's VBUS
(5 V) → screw-terminal plug. A↔A, B↔B, plus a ground wire. Outdoor runs need
outdoor-rated cable.

## Add-on tab of the solar dashboard

On the owner's Pi this runs next to `solar_tesla_charger`, which owns
port 8080/8443, the login and TLS. The two projects are published separately: **no
mini-split code goes into the solar repo, and nothing here imports from it.** The solar
dashboard has a generic add-on mechanism (its README, "Add-ons"); we are one add-on.

`deploy/install.sh` detects the `sungold-monitor` unit, sets `listen 127.0.0.1`,
`http_port 8081`, `password ""`, and copies `deploy/solar-addon.json` (tab label, our URL,
our colour variables in the dashboard's navy and gold) to `<solar dir>/addons/minisplit.json`.
The dashboard then proxies `/addon/minisplit/*` here after its own login check and loads our
`index.html`, `app.css` and `app.js` into a shadow root. One copy of the UI: this one.
What the add-on contract needs from us:

- `<main data-app="minisplit">` in index.html: the tab copies that element (tested). The
  name must match the registration file's name.
- app.js is one IIFE (no globals), finds elements through `ROOT`
  (`document.currentScript.hostRoot`, the shadow root, else `document`), and prefixes API
  calls with the path it was loaded from.
- app.css sets variables on `:root,:host`; the registration file's `style` overrides the
  colours on the host element, and the dashboard sets `--bottom-gap`. Rules on
  `html`/`body` don't apply when embedded.
- Polling pauses while the tab is hidden; the dashboard sends a `show` event to refresh.

Serial adapters on the owner's Pi (`shed-pi`, three of them, so always use by-id paths):

- `/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_<serial>-if00-port0`: **the mini split's**
  SH-U09C2 (hub port 1.3). This is `serial_port` in `/var/lib/minisplit/config.json`.
  Seen and opened at 9600 8N1 on 2026-11-23, before it was wired to the indoor unit.
- `usb-FTDI_FT232R_USB_UART_<other serial>-if00-port0`: solar dashboard, same FTDI model, not ours.
- `usb-1a86_USB_Serial-if00-port0`: solar dashboard, the inverter (CH340), not ours.

## Security model

LAN appliance over plain HTTP. Threats handled: other devices on the LAN (login),
malicious websites opened on LAN browsers (CSRF + DNS rebinding), malformed input
(validation, body cap), process compromise (systemd sandbox: DynamicUser,
ProtectSystem=strict, IPAddressAllow private, link-local, multicast and the
Tailscale range only, no capabilities).
Not handled: someone sniffing LAN traffic (no TLS); put Caddy or nginx in front if
needed. Remote access should go through Tailscale/WireGuard, never port forwarding.

## Data

`$MINISPLIT_HOME` (`/var/lib/minisplit` under systemd, `./data` in dev):
- `config.json` (mode 600), validated at startup (every key but `listen`, `beep` and
  `display_fahrenheit`); unknown keys are ignored with a warning.
- `state.json`: schedules, hold, off timer, price per kWh. A corrupt file is moved
  aside and defaults are loaded.
- `history/YYYY-MM-DD.csv`: time, mode, target_f, indoor_f, outdoor_f, power_w,
  written once per minute. Daily kWh is the trapezoid integral of power_w, skipping
  gaps over 3 min.

## Ideas / backlog

- Hide modes, fans and presets the unit doesn't report in B5 capabilities.
- Follow Me (use a remote temperature sensor). ESPHome's midea component supports it;
  port the frame from MideaUART and add a captured vector to the tests first.
- Humidity setpoint and dry-mode target, if the unit supports them.
- Optional MQTT or Home Assistant bridge (must stay optional; no new hard deps).
- Read the unit's lifetime kWh counter (body[4..7] of the C1 0x44 reply; format varies).
- Vacation mode with a return date.
