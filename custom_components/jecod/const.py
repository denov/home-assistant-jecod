# SPDX-License-Identifier: AGPL-3.0-or-later
"""Constants of the Jecod integration."""

from __future__ import annotations

DOMAIN = "jecod"
MANUFACTURER = "Jecod (Jebao)"

CONF_ADDRESS = "address"
CONF_PRODUCT_KEY = "product_key"
CONF_STAY_CONNECTED = "stay_connected"  # option: hold the connection instead of letting go when idle

# A poll connects, logs in, reads and lets go after IDLE_DISCONNECT_SECONDS, so the phone app
# can still connect between polls (the module takes one connection at a time). Commands reuse an
# open connection. With the device's Stay connected option, the connection is held instead.
SCAN_INTERVAL_SECONDS = 60
IDLE_DISCONNECT_SECONDS = 15
# The devices run their schedules by their own clocks: set them this often (and on setup).
CLOCK_SYNC_HOURS = 6

DEFAULT_PAUSE_MINUTES = 10
