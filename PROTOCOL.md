# Govee H601E local BLE protocol

What the code sends, what each part of it relies on, and how much of it has been observed on a lamp.
Everything not marked **verified** is derived from the sources below and has not been observed by this
project on a lamp.

## Sources

- Frame layout, handshake, encryption, colour and DIY frames: github.com/steinseifers/ha-govee-h601e-ble.
- Multi-packet upload: a port of `prepareMultiplePacketsData` in github.com/Beshelmek/govee_ble_lights.
- Scene upload and select frame: Govee Home 7.2.30 (`ScenesOp.parseSceneV1`, `MultiNewScenesController*`).
- Scene speed: Govee Home 7.2.30 (`SceneSpeedM.g`, `ParamsV2.parserRGBICEffectV2`).
- Scene library: `h601e_scenes.json`, app data for this model. 76 scenes carry a blob.

## Transport

| Item | Value |
| --- | --- |
| Advertised name prefix | `GVH601E` |
| Service | `00010203-0405-0607-0809-0a0b0c0d1910` |
| Write characteristic | `...2b11`, written without response |
| Notify characteristic | `...2b10` |
| Handshake key | ASCII `MakingLifeSmarte` |

BlueZ accepts one LE connect at a time (`org.bluez.Error.InProgress`). `Connector` serializes connects
through one lock. Sessions that are already open can be driven concurrently.

## Frame

A frame is 20 bytes: `[proType][cmd][payload, up to 17 bytes, zero padded][xor of bytes 0..18]`.

| proType | Meaning |
| --- | --- |
| `0x33` | write |
| `0xAA` | read; the answer carries the same proType and cmd, and the value in payload byte 0 |
| `0xA3` | multi-packet upload |
| `0xE7` | handshake |

Encryption: the first 16 bytes with AES-128-ECB, the last 4 bytes with RC4, both under one 16-byte key.
The handshake uses `MakingLifeSmarte`; afterwards the session key from HS1 is used in both directions.

Replies are matched on `(proType, cmd)` only. Reply checksums are not checked: the lamp is not known to
send valid ones.

## Handshake

1. Write HS1 (`E7 01`, random filler, valid xor) under the handshake key.
2. The lamp answers `E7 01` with the session key in payload bytes 0..15, under the handshake key.
3. Write HS2 (`E7 02`, same encoding).
4. The lamp answers `E7 02`.

A missing answer to either step raises `HandshakeError` after `HANDSHAKE_TIMEOUT` (6 s).

## Commands (proType `0x33`)

| cmd | Payload | Effect |
| --- | --- | --- |
| `0x01` | `01` / `00` | power on / off |
| `0x04` | percent | brightness, 0..100 |
| `0x05` | `15 01 R G B 00 00 00 00 00 m0 m1 m2` | colour on the segments in mask `m0 m1 m2` (little-endian) |
| `0x05` | `15 01 FF FF FF Kh Kl R G B FF FF FF` | white temperature `K` (2200..6500, rounded to 100) with an approximate colour |
| `0x05` | `04 code_lo code_hi 00 00` | select scene `code` |
| `0x36` | `a b c` | zone flags, see below |
| `0x50` | DIY payload | built-in ring effects: solid, breathe, strobe, chase, gradient |

Segment masks: bits 0..5 are the six ring segments, bits 6..13 the centre.
`RING` is `3F 00 00`, `CENTER` is `C0 3F 00`, `ALL` is `FF 3F 00`.
The temperature frame ends in `FF FF FF`. That is not the mask `ALL`, and whether the two are
equivalent on the lamp is unknown.

Observed on L2: a temperature frame with the `CENTER` mask (`C0 3F 00`) turns the center warm white
and switches the ring off. A `RING` colour frame sent afterwards relights the ring in that colour
while the center stays warm white, so center temperature plus ring colour works as that two-frame
sequence. The reverse differs: a temperature frame with the `RING` mask (`3F 00 00`) changes nothing
visible on its own (whole-lamp green stayed green for 25 s); a following `CENTER` colour frame then
shows both, the ring warm white and the center in the new colour. A `RING` colour frame with a scaled
colour (white at 15 %) dims only the ring; the center keeps its brightness, so per-zone dimming works
by scaling the colour.

Solid ring effect: the DIY payload carries a fixed speed byte `32`. The solid effect takes no speed.

Reads (proType `0xAA`): cmd `01` power, `04` brightness, `05` mode (payload byte 0 is `15` for colour or
`04` for scene), `36` zones. A read of `36` is the heartbeat the session sends.

## Multi-packet upload

`protocol.multi_packets(header, data)`:

- Packet 0: `A3 00 01 <count> <header> <data...>`. It carries `15 - len(header)` data bytes.
- Packets 1..n-2: `A3 <index> <17 data bytes>`, indexed from 1.
- Packet n-1: `A3 FF <remaining data>`.
- `count` is `n`. More than 255 packets raises `ValueError`. The largest scene the code sends needs 14.

## Scenes

The library's `sceneType` decides the upload:

| sceneType | Layout byte | Upload | Status |
| --- | --- | --- | --- |
| 6 (V5) | `0x0A` (19 scenes) | header `0A`, data = blob without its first byte | **verified** on lamps: the upload and select sequence below |
| 2 (RGBIC) | `01`..`05` (48 scenes) | header `02`, data = whole blob | **not verified**. A scene of this type was sent once in an earlier run and its rendering was not confirmed |
| 5 | `0x50` (9 scenes) | none known | refused with `SceneError` |

The select frame is `33 05 04 <code lo> <code hi> 00 00`.

### Verified scene sequence and pauses

Observed working on the lamps with this sequence, and kept exactly:

1. power on, pause 0.3 s (`POWER_SETTLE`);
2. zone baseline `33 36 01 01 01`, pause 0.3 s (`BASELINE_SETTLE`);
3. each upload packet, pause 0.05 s after each (`UPLOAD_GAP`);
4. pause 0.3 s (`SELECT_SETTLE`);
5. select frame.

Do not replace these pauses with a uniform gap. The scene program is the only place that sends uploads.

### Speed

`--speed 0|1|2` (slow, default, fast) rewrites speed fields in a layout `0x0A` blob from the library's
speed config. The library offers speed for 41 scenes. Speed is applied only to the 7 that also use layout
`0x0A`: Wave, Cherry blossoms, Fall, Karst Cave, Ghost, Starry Sky, Mars. The other speed-capable scenes
are refused with `SceneError`.

**Not verified:** that any speed level visibly changes a scene on a lamp. In the library data, for Wave,
Cherry blossoms, Fall, Karst Cave and Starry Sky the stored blob equals the level-1 output. For Mars it
equals level 0. For Ghost it equals none of the three.

## Zones: centre and ring

A zone flag triple `33 36 a b c` is **relative**: its effect depends on the state the previous zone frame
left behind. Every zone change therefore starts from the baseline `1,1,1`:

| centre | ring | frames after power on |
| --- | --- | --- |
| on | on | baseline `1,1,1`, then `1,1,1` |
| on | off | baseline `1,1,1`, then `1,0,0` |
| off | on | baseline `1,1,1`, then `0,0,1` |
| off | off | power off, no flags |

**Verified on lamp L2**, from a clean baseline (power on, then `1,1,1`):

- `1,0,0` lights the centre only;
- `0,1,0` lights both zones;
- `0,0,1` lights the ring only.

**Verified on lamp L2**, from a dark lamp: `1,1,1` lights the ring but not the centre.

**Not verified:**

- the other five flag triples, and `0,0,0`;
- whether the table holds on the other three lamps (only a one-shot check was made);
- the zone behaviour while a scene is playing.

The centre-on/ring-on entry is `1,1,1`. An earlier note also recorded `0,1,0` for "both" from the
baseline. The two disagree, and the table above follows the code, which was not changed.

## Pacing

| Pause | Value | Status |
| --- | --- | --- |
| Scene sequence | see "Verified scene sequence" | **verified** |
| Frame gap for ordinary multi-frame commands (`FRAME_GAP`) | 0.15 s | not verified on lamps |
| Zone: pause after power on (`POWER_SETTLE`, same constant as the scene) | 0.3 s | not verified as necessary; the lamp was probed at this pacing only in the old scene path |
| Heartbeat | read `36` after 4 s without a write | not verified; the idle timeout of the lamp is not measured |
| Animation frame gap, loop gap | 0.035 s, 0.02 s | not verified |

## Confirmation

Every program ends with a request on its final command frame. The lamp must echo that frame (same
proType and cmd) within `REQUEST_TIMEOUT` (2 s), or the program raises `NoReplyError` and the lamp is
reported `FAIL`. Whether each command type echoes on every lamp is **not verified** for these types: the scene
select, zone flags, DIY effects and the solid effect.

## Late replies

After a request times out, its key is held back for `LATE_REPLY_WINDOW` (0.5 s). The next request with
the same key waits out the window before it registers, so a reply that arrives inside the window is
dropped. A reply that arrives after the window is taken by the next request with that key, because the
two cannot be told apart.

## Physical layout

Room layout, top view: `L4 L3 / L1 L2`. Ring segments 0..5 run clockwise seen from below on all four lamps
(from the project notes; not re-checked by this refactor). The lamps are not aligned, so segment 0 sits at a
different physical spot on each.

## Layers

Imports point one way. `tests/test_architecture.py` checks this from the syntax trees.

| Layer | Modules | Holds |
| --- | --- | --- |
| 0 | `errors`, `values` | exception types; validated values |
| 1 | `protocol` | frame layout, checksum, AES/RC4, handshake, multi-packet framing; the only Crypto import |
| 2 | `frames`, `speed` | typed commands to frames; reply readers; speed config and `apply_speed` |
| 3 | `scenes` | library model and loading; scene to upload and select frames |
| 4 | `session` | BLE transport, handshake, request/reply correlation, pacing primitives, heartbeat; the only bleak import |
| 5 | `programs` | command sequences and their pacing constants |
| 6 | `runner` | lamp name table; one program on several lamps; one result per lamp |
| 7 | `cli` | argument parsing and output |
| 8 | `diag` | hardware diagnostics |
