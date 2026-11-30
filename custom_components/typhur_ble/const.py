"""Constants for the Typhur integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "typhur_ble"
MANUFACTURER: Final = "Typhur"

# Config entry data, filled in automatically after the first connection.
# user_id: the ID the base knows Home Assistant by (generated when pairing, or
# the Typhur account ID of a base set up in the app). paired: the base has
# accepted a session with it.
CONF_USER_ID: Final = "user_id"
CONF_PAIRED: Final = "paired"
CONF_MODEL: Final = "model"

# Option: the temperature unit the base's display is set to. The base adopts
# the unit sent at the start of every session, as it does with the phone app.
CONF_TEMPERATURE_UNIT: Final = "temperature_unit"
# Option values (selector options must be lowercase translation keys), and the
# unit letter the base expects for each.
UNIT_FAHRENHEIT: Final = "fahrenheit"
UNIT_CELSIUS: Final = "celsius"
BASE_UNITS: Final = {UNIT_FAHRENHEIT: "F", UNIT_CELSIUS: "C"}

# --- Advertisement (discovery) ---------------------------------------------
# Keep these in sync with the "bluetooth" matchers in manifest.json.
LOCAL_NAME_PREFIXES: Final = ("Typhur",)
# Some bases advertise TM-..., which is too generic on its own, so it is only
# trusted together with the BluFi service UUID.
GENERIC_NAME_PREFIXES: Final = ("TM-",)
ADVERTISED_SERVICE_UUID: Final = "0000ffff-0000-1000-8000-00805f9b34fb"

# --- Connection management -------------------------------------------------
# How often the connection watchdog runs.
WATCHDOG_INTERVAL: Final = timedelta(seconds=30)
# Minimum delay between failed connection attempts.
RECONNECT_BACKOFF_SECONDS: Final = 30.0
# Ask for a status report if none has arrived for this long.
STATUS_REQUEST_SECONDS: Final = 60.0
# Drop and re-establish the link if nothing has arrived for this long.
STALE_DATA_SECONDS: Final = 180.0
