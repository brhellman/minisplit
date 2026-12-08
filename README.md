# Mini split local controller

Runs a MrCool DIY (5th gen) mini-split from a Raspberry Pi,
over the indoor unit's "USB" port, which is really 9600-baud serial. No cloud, no
app, no account. You get a web page with schedules, an off timer, power use and
cost, temperature history, and self-clean. Other Midea-built units speak the same
protocol and should work, but only the MrCool has been tried (see **What has been
tested**).

![phone](docs/screenshots/phone-light.png)

(The screenshots show the built-in pretend unit, from before the Check now button,
the Freeze guard button and the freeze-safety line were added.)

## Hardware

| Part | Notes |
|---|---|
| MrCool DIY 12k BTU, 5th generation | the unit this was built and tested on; the Wi-Fi stick is unplugged and this takes its port |
| Raspberry Pi with Raspberry Pi OS | any model; here it sits about 10 ft from the indoor unit |
| DSD TECH SH-U09C2 USB-to-TTL adapter (FTDI) | set its jumper to **5V** |
| USB-A male to screw-terminal plug | goes into the indoor unit's port |
| USB 2.0 extension, A-male to A-female | 10 ft here; USB 2.0 allows about 16 ft |

Put the adapter **next to the indoor unit** and run the USB extension back to the
Pi; that keeps the fragile serial wires short. Wire adapter to plug:

    adapter TXD -> D+
    adapter RXD -> D-
    adapter GND -> GND (marked "-")
    5V / VBUS   -> leave unconnected

If the log says "no reply from the indoor unit", swap TXD and RXD.

Going much farther (another building)? An idea that has not been built or tested:
two TTL-to-RS485 modules and a Cat5 pair between them; see CLAUDE.md, "Long cable runs".

## Install on the Pi

Needs Raspberry Pi OS (Bullseye or newer, Python 3.9+).

    sudo apt install -y git
    git clone https://github.com/brhellman/minisplit.git
    cd minisplit
    sudo ./setup.sh

`setup.sh` asks which USB adapter goes to the indoor unit, the web page's port and
password, the freeze-safety temperature and the time zone, then installs the service
and applies your answers. Enter keeps the value shown, `./setup.sh --dry-run` only
shows what it would do, and it is safe to run again.

Or without questions: `sudo ./deploy/install.sh`. On a fresh install it prints your web
login (user `admin`, random password) and the address to open. Then point it at your
adapter by hand:

    ls /dev/serial/by-id/                         # copy the name
    sudo nano /var/lib/minisplit/config.json      # set "serial_port": "/dev/serial/by-id/..."
    sudo systemctl restart minisplit
    journalctl -u minisplit -f                    # watch it connect

Set the Pi's time zone once so schedules run at the right time:
`sudo timedatectl set-timezone <your zone>` (list them with `timedatectl list-timezones`).

Updating: `git pull`, then `sudo ./deploy/install.sh` again;
settings, schedules and history are kept. Removing: `sudo ./deploy/uninstall.sh`
(add `--purge` to delete data too).

## On the same Pi as the shed solar dashboard

If the Pi already runs the solar dashboard (`solar_tesla_charger`), `install.sh` notices
and sets this up as an add-on tab of that dashboard, **Mini split**. This service then
listens on `127.0.0.1:8081` only, with no login of its own, and registers itself by
copying `deploy/solar-addon.json` to the dashboard's `addons/minisplit.json`. The
dashboard passes the page through under `/addon/minisplit/`, behind its own login and
HTTPS. Reload the dashboard once and the tab appears; a dashboard opened while this
service is stopped does not show it (it looks again every minute). Nothing is reachable on port 8081 from the network, and the solar project holds
no mini-split code: the two stay separate.

The installer makes that switch only while `http_port` is still 8080, and it also sets
`serial_port` to a placeholder until you name the mini split's own adapter (`setup.sh`
asks; the solar dashboard has adapters of its own).

To go back to a page of its own, set `listen`, `password` and an `http_port` other than
8080 (the dashboard has that one) in the settings file, restart, and delete
`addons/minisplit.json` from the dashboard's folder. `install.sh` puts that file back on
every update; delete it again.

## Settings (`/var/lib/minisplit/config.json`)

| Key | Default | |
|---|---|---|
| serial_port | /dev/ttyUSB0 | use the `/dev/serial/by-id/...` path |
| http_port | 8080 | |
| listen | 0.0.0.0 | `127.0.0.1` to allow only the Pi itself |
| password | random | `""` turns the login off (not recommended) |
| allowed_hosts | [] | extra names you type in the address bar; IPs and `<hostname>.local` always work |
| poll_seconds | 5 | |
| beep | false | unit beeps on each command |
| display_fahrenheit | true | unit's own display |
| history_days | 365 | |
| power_format | auto | `binary` if watts look far too low, `bcd` if they jump around |
| freeze_safety_f | 46 | room colder than this (°F) while the unit isn't heating: Freeze guard 46° comes on. 35-60, or `0` to turn it off |

Restart after editing: `sudo systemctl restart minisplit`.

### Freeze safety

A backstop for anything in the room that must not freeze. Every 10 seconds the controller
looks at the room temperature the unit reports. If it has been under `freeze_safety_f` for a
minute and the unit is not heating (off, or in cool, dry or fan only), it turns Freeze guard
46° on and says so under Activity. It does this whoever turned the unit off (the remote, the
page, the off timer, a schedule) and while schedules are paused, so below that temperature
the unit can't be kept off: set `freeze_safety_f` to `0`, or cut its power, to work on it.
A running self-clean is given up to 50 minutes to finish first. The default is the 46 °F that
Freeze guard itself holds, so a unit that was switched off never lets the room get colder
than a unit left on Freeze guard would.
If a unit switches to heat but does not report freeze protection, it heats to its last
setpoint instead, and Activity says so.

It can only help while the Pi is running, the serial cable is connected and the unit has
power. The reading is the air at the indoor unit, high on the wall; the floor is colder.

## What has been tested

On the MrCool DIY 12k 5th gen, since November 2026:

* Works: status polling, setpoint changes, power readings (about 10% under what the
  inverter feeding the unit reports; no reference meter was used), Freeze guard,
  reconnecting after the adapter is unplugged, and answering the unit's network-status
  queries the way its Wi-Fi stick would.
* The page offers 61–86 °F, but this unit will not heat below 63 °F (17 °C): 61 and 62
  read back as 63.
* Not tried yet on the real unit: self-clean (the unit lists it as supported), mode,
  fan and louver changes from the page, the display toggle, and freeze safety actually
  firing (Freeze guard itself works; the backstop is covered by the tests only).
* Never tried: other Midea-built units, the ESPHome alternative, RS485 long runs.

## Try it without hardware

    python3 -m minisplit --mock          # then open http://localhost:8080
    python3 -m minisplit --debug         # real unit, log every frame

The first run creates `data/config.json` and prints the login.

## Security

Built for a home network, not the open internet.

* Login required by default; each wrong password is answered after a 1-second delay
  (there is no lockout).
* Requests from other websites are refused (CSRF and DNS-rebinding protection), so a
  bad web page on someone's phone can't change your thermostat.
* Strict Content-Security-Policy; every input is range-checked.
* The service runs as a throwaway user that can write only its own data folder, cannot
  see home folders, has no privileges, and may open serial ports; systemd only lets it
  talk to private, link-local and Tailscale-range addresses.
* Traffic is plain HTTP. **Don't port-forward it.** For access away from home use
  Tailscale or WireGuard.

## Development

    python3 -m unittest discover -s tests -t .     # 70 tests, no hardware needed (2 are skipped without pyserial)

See CLAUDE.md for architecture, protocol notes and conventions.

## ESPHome alternative

`esphome-alternative/` has a config for a $15–25 ESP8266 dongle instead of a Pi. It has
not been flashed or run by the author.

## Credits and license

The protocol was worked out from captured frames and from two MIT-licensed projects:
[MideaUART](https://github.com/dudanov/MideaUART) by dudanov (the basis of ESPHome's
midea component) and [msmart](https://github.com/mill1000/midea-msmart) by mill1000.
The code here is a separate implementation in Python of the protocol they document.

Copyright (C) 2026 Brian Hellman.

This program is free software; you can redistribute it and/or modify it under the terms
of the GNU General Public License as published by the Free Software Foundation; either
version 2 of the License, or (at your option) any later version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY;
without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
See [`LICENSE`](LICENSE) for the full text.
