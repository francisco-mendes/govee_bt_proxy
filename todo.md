# TODO

Open items for govee-ble. PROTOCOL.md marks what else is unverified.

## Hardware checks

- [ ] **Zones.** Hypothesis from L1 and L2 (PROTOCOL.md "Zones"): flag1 = 1 lights both zones, otherwise flag0 = 1 gives
  center only and flag0 = 0 gives ring only, and flag2 does nothing. To check: flag2 (`1,0,0` against `1,0,1`,
  `0,0,0` against `0,0,1`), the four new triples on L2, L3 and L4, and zone behavior while a scene plays.
- [ ] **Command `0x36`, two-byte form, on L2, L3, L4.** On L1, `33 36 00 00` switches the center off and `01 01`
  on, with no baseline.
- [ ] **Per-zone temperature edge cases.** Both zones white, other kelvin values, other lamps, dimming a white zone.
- [ ] **Type-2 (RGBIC) scenes.** Thunderstorm, Siren, Candy Cane and Carnival have been confirmed by eye. The other
  44 have not been looked at. Speed has not been seen on Thunderstorm or on the 21 of those 44 that offer it. Send a
  few per lamp through the running server.
- [ ] **Speed, Wave and type-5 Day and Night and Light.** Wave has no recorded observation; the other two were
  inconclusive (PROTOCOL.md "Speed"). Seen by eye: the other 6 V5 scenes, Siren, Candy Cane, Carnival, Stacking,
  Refresh, Forest (center only).
- [ ] **Real lamp drop and reconnect** (skipped for now). Covered by an offline test only. Power-cycle a lamp while
  the lamp server runs and check that the next command reconnects it.

## Features

- [ ] **Home Assistant: check the rest on the lamps.** Seen working on four lamps through ESPHome proxies (version
  `1ca4811`): connecting, on and off, brightness, dimming with a held button, and fades, with no flash when fading up
  from off. To check: Zone and Speed selects, effects, and the reconnect after a drop.
- [ ] **Home Assistant: the command path of 1.0.0-r1.** Rewritten after that test and run against fake lamps only. Repeat
  the held button and the fades, and turn a lamp off while a scene starts.

## Decisions and housekeeping

- [ ] Redistribution rights of `govee_h601e/data/scenes.json` (Govee's scene data) are unknown; no Govee terms found.
- [ ] The repository has no license, and the integration has no brand icon (HACS's validation asks for both).

## Known limits (accepted, documented in PROTOCOL.md or README.md)

- Between center only and ring only, the lamp shows both zones lit for about a second. The two-byte `00 00` does not
  avoid it.
- After ring only and a temperature, the lamp shows center only, but the next color lights both zones; the HA
  zone select then still shows center.
- Firmware ring effects (`33 50`) are acknowledged but never render; the 7.2.30 app has no such frame.
- The lamp has no known fade command and takes whole percents only, so the steps of a fade stay visible.
- Lamp server: a lamp that dropped is reconnected by the next command, and the command that found the link dead fails.
- Connecting or disconnecting a lamp over BlueZ is slow on this machine (about 21 s per extra connect, 10 s per
  disconnect); the lamp server exists to pay that once.
