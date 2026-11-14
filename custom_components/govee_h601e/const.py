"""Constants shared by the integration's modules."""

from datetime import timedelta

DOMAIN = "govee_h601e"
MANUFACTURER = "Govee"
MODEL = "H601E"

# The advertised local name starts with this; the bluetooth matcher in manifest.json uses the same pattern.
LOCAL_NAME_PREFIX = "GVH601E"

POLL_INTERVAL = timedelta(seconds=30)
# Pause before each reconnect attempt, in seconds. The last value repeats.
RECONNECT_DELAYS = (5, 10, 20, 40, 60)
