# TODO

Open items for govee-ble. Status as of the last session; everything not listed here is done and verified.

## Hardware checks

- [ ] **Zones.** Hypothesis from L1 and L2 (PROTOCOL.md "Zones"): flag1 = 1 lights both zones, otherwise flag0 = 1 gives
  center only and flag0 = 0 gives ring only, and flag2 does nothing. To check: flag2 (`1,0,0` against `1,0,1`,
  `0,0,0` against `0,0,1`), the four new triples on L2, L3 and L4, and zone behavior while a scene plays.
- [ ] **Command `0x36`, two-byte form, on L2, L3, L4.** On L1, `33 36 00 00` switches the center off and `01 01`
  on, with no baseline.
- [ ] **Per-zone temperature edge cases.** Both zones white, other kelvin values, other lamps, dimming a white zone.
- [ ] **Type-2 (RGBIC) scenes.** Thunderstorm, Siren, Candy Cane and Carnival have been confirmed by eye. The other
  44 have not been looked at, and 22 of them offer speed that has not been seen. Send a few per lamp through the
  running server.
- [ ] **Speed, type-5 Day and Night and Light.** No visible difference at the library's levels (PROTOCOL.md "Speed").
  Seen by eye: all 7 V5 scenes, Siren, Candy Cane, Carnival, Stacking, Refresh, Forest (center only).
- [ ] **Real lamp drop and reconnect** (skipped for now). Covered by an offline test only. Power-cycle a lamp while
  the lamp server runs and check that the next command reconnects it.

## Features

- [ ] **Home Assistant integration: install and check on the real HA.** Built in `custom_components/govee_h601e/`
  (tests in `tests_ha/`, run with `.venv-ha/bin/python -m pytest tests_ha`). Not yet run outside the test harness.
  To check: the ESP32 proxy has at least 4 connection slots and discovers the lamps by name (`GVH601E*`, possibly
  only with active scanning); all four lamps connect and stay connected; light, zone select, speed select (replay
  of a playing scene) and reconnect after a drop behave as in README "Home Assistant". The lamp server here must be
  stopped while HA holds the lamps.
- [ ] **Home Assistant transitions and fast commands: check on a lamp.** Tested against fake lamps only. To check: 20 ms
  between the frames of one command, whether a dark lamp takes frames right after power on, smoothness of a fade at
  28 frames per second (one lamp, then four through the proxy), whether the short connection interval (`FAST_LINK`)
  makes fades arrive more evenly, and the flash when fading up from off.

## Decisions and housekeeping

- [ ] Redistribution rights of `govee_h601e/data/scenes.json` (Govee's scene data) are unknown; no Govee terms found.

## Known limits (accepted, documented in PROTOCOL.md)

- Between center only and ring only, the lamp shows both zones lit for about a second. The two-byte `00 00` does not
  avoid it.
- After ring only and a temperature, the lamp shows center only, but the next color lights both zones; the HA
  zone select then still shows center.
- Firmware ring effects (`fx`) are acknowledged but never render; the 7.2.30 app has no `33 50` frame.
- A lamp that dropped is reconnected by the next command, and the command that found the link dead fails.
- Connecting or disconnecting a lamp over BlueZ is slow on this machine (about 21 s per extra connect, 10 s per
  disconnect); the lamp server exists to pay that once.
