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

# Waits for one session, in seconds. A reply travels lamp → proxy → WiFi → Home Assistant, and an ESPHome proxy with
# a weak WiFi uplink was seen holding replies back for about 10 s. The library's defaults (2 s per request, 6 s per
# handshake step) suit a local adapter and turned each such stall into a dropped link.
REQUEST_TIMEOUT = 8.0
HANDSHAKE_TIMEOUT = 15.0
# A reply that arrives after its request timed out is ignored for this long, so the next request does not take it.
LATE_REPLY_WINDOW = 2.0
# Commands in a row that the lamp leaves unanswered before a link that still reports itself up is replaced.
MAX_UNANSWERED = 3
# Connection interval 8.75 to 11.25 ms (in units of 1.25 ms), no skipped intervals, link timeout 8 s (in units of 10 ms).
FAST_LINK = (7, 9, 0, 800)
