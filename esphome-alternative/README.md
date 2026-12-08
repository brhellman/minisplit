# ESPHome alternative (no Pi)

The same idea, running on a $15–25 ESP8266 dongle (SMLIGHT SLWF-01Pro) that
plugs straight into the indoor unit's port instead of the MrCool Wi-Fi stick.
Schedules run on the dongle; web page at http://mrcool-minisplit.local.

Use this if you'd rather not keep a Pi running. The Pi version has more:
history charts, monthly energy and cost, up to 50 schedules (six slots here),
self-clean, and the freeze-safety backstop.

This config has not been flashed or run by the author; treat it as a starting point.

    pip install esphome
    cp secrets.example.yaml secrets.yaml      # fill it in
    # set `timezone` at the top of mrcool-minisplit.yaml (schedules run on it),
    # and the `uart` pins if your dongle is older than r2.1
    esphome run mrcool-minisplit.yaml

Before flashing, check ESPHome's issue tracker for open Midea/ESP8266 UART
bugs on the version you're installing (issue #16601 reported RX trouble on
ESP8266 starting with 2026.1.0).
