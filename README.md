# Mini split local controller

Runs a MrCool DIY (5th gen) or other Midea-built mini-split from a Raspberry Pi,
over the indoor unit's "USB" port, which is really 9600-baud serial. No cloud, no
app, no account. You get a web page with schedules, an off timer, power use and
cost, temperature history, and self-clean.

![phone](docs/screenshots/phone-light.png)

## Hardware

| Part | Notes |
|---|---|
| DSD TECH SH-U09C2 USB-to-TTL adapter | set its jumper to **5V** |
| USB-A male to screw-terminal plug | goes into the indoor unit's port |
| USB 2.0 extension, A-male to A-female | any length up to ~15 ft |

Put the adapter **next to the indoor unit** and run the USB extension back to the
Pi; that keeps the fragile serial wires short. Wire adapter to plug:

    adapter TXD -> D+
    adapter RXD -> D-
    adapter GND -> GND (marked "-")
    5V / VBUS   -> leave unconnected

If the log says "no reply from the indoor unit", swap TXD and RXD.

Going much farther (another building)? Use two TTL-to-RS485 modules and a Cat5
pair between them; see CLAUDE.md, "Long cable runs".

## Install on the Pi

Needs Raspberry Pi OS (Bullseye or newer, Python 3.9+).

    unzip minisplit.zip && cd minisplit
    sudo ./deploy/install.sh

The script prints your web login (user `admin`, random password) and the address
to open. Then point it at your adapter:

    ls /dev/serial/by-id/                         # copy the name
    sudo nano /var/lib/minisplit/config.json      # set "serial_port": "/dev/serial/by-id/..."
    sudo systemctl restart minisplit
    journalctl -u minisplit -f                    # watch it connect

Set the Pi's time zone once so schedules run at the right time:
`sudo timedatectl set-timezone <your zone>` (list them with `timedatectl list-timezones`).

Updating: copy the new folder over and run `sudo ./deploy/install.sh` again;
settings, schedules and history are kept. Removing: `sudo ./deploy/uninstall.sh`
(add `--purge` to delete data too).

## On the same Pi as the shed solar dashboard

If the Pi already runs the solar dashboard (`solar_tesla_charger`), `install.sh` notices
and sets this up as an add-on tab of that dashboard, **Mini split**. This service then
listens on `127.0.0.1:8081` only, with no login of its own, and registers itself by
copying `deploy/solar-addon.json` to the dashboard's `addons/minisplit.json`. The
dashboard passes the page through under `/addon/minisplit/`, behind its own login and
HTTPS. Reload the dashboard once and the tab appears; it goes away while this service is
stopped. Nothing is reachable on port 8081 from the network, and the solar project holds
no mini-split code: the two stay separate.

To go back to a page of its own, set `listen`, `http_port` and `password` in the
settings file, restart, and delete `addons/minisplit.json` from the dashboard's folder.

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

It can only help while the Pi is running, the serial cable is connected and the unit has
power. The reading is the air at the indoor unit, high on the wall; the floor is colder.

## Try it without hardware

    python3 -m minisplit --mock          # then open http://localhost:8080
    python3 -m minisplit --debug         # real unit, log every frame

The first run creates `data/config.json` and prints the login.

## Security

Built for a home network, not the open internet.

* Login required by default; wrong passwords are slowed down.
* Requests from other websites are refused (CSRF and DNS-rebinding protection), so a
  bad web page on someone's phone can't change your thermostat.
* Strict Content-Security-Policy; every input is range-checked.
* The service runs as a locked-down throwaway user with no access to the rest of
  the Pi, and systemd only lets it talk to private network addresses.
* Traffic is plain HTTP. **Don't port-forward it.** For access away from home use
  Tailscale or WireGuard.

## Development

    python3 -m unittest discover -s tests -t .     # 38 tests, no hardware needed

See CLAUDE.md for architecture, protocol notes and conventions.

## ESPHome alternative

`esphome-alternative/` has a config for a $20 ESP8266 dongle instead of a Pi.
