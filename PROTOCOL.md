# Govee H601E local BLE protocol

What the code sends, what each part relies on, and what has been observed on a lamp. Each claim is either
**verified** (observed by this project on a lamp) or **unverified** (taken from the sources below or from the code,
and not observed). Nothing else is claimed.

## Sources

- Frame layout, handshake, encryption, color and DIY frames: github.com/steinseifers/ha-govee-h601e-ble.
- Multi-packet upload: a port of `prepareMultiplePacketsData` in github.com/Beshelmek/govee_ble_lights.
- Scene upload and select frame: Govee Home 7.2.30 (`ScenesOp.parseSceneV1`, `MultiNewScenesController*`).
- Scene speed: Govee Home 7.2.30 (`SceneSpeedM.g`, `ParamsV2.parserRGBICEffectV2`).
- Scene library: `govee_h601e/data/scenes.json`, app data for this model. 76 scenes carry a blob.

## Transport

| Item | Value |
| --- | --- |
| Advertised name prefix | `GVH601E` |
| Service | `00010203-0405-0607-0809-0a0b0c0d1910` |
| Write characteristic | `...2b11`, written without response |
| Notify characteristic | `...2b10` |
| Handshake key | ASCII `MakingLifeSmarte` |

BlueZ accepts one LE connect at a time (`org.bluez.Error.InProgress`). The `Connector` serializes connects
through one lock and owns connect and disconnect. A `Session` works on a transport that is already connected;
it starts notifications, runs the handshake and the heartbeat, and never connects or disconnects.
Sessions that are already open can be driven concurrently.

## Frame

A frame is 20 bytes: `[proType][cmd][payload, up to 17 bytes, zero padded][xor of bytes 0..18]`.

| proType | Meaning |
| --- | --- |
| `0x33` | write |
| `0xAA` | read; the answer carries the same proType and cmd, and the value in the payload |
| `0xA3` | multi-packet upload |
| `0xE7` | handshake |

Encryption: the first 16 bytes with AES-128-ECB, the last 4 bytes with RC4, both under one 16-byte key.
The handshake uses `MakingLifeSmarte`; afterwards the session key from HS1 is used in both directions.

Replies are matched on `(proType, cmd)` only. Reply checksums are not checked. **Unverified:** that the lamp
sends valid checksums, and that its replies are the same shape as the sources describe.

## Handshake

1. Write HS1 (`E7 01`, random filler, valid xor) under the handshake key.
2. The lamp answers `E7 01` with the session key in payload bytes 0..15, under the handshake key.
3. Write HS2 (`E7 02`, same encoding).
4. The lamp answers `E7 02`.

A missing answer to either step raises `HandshakeError` after the handshake timeout (6 s, `SessionTiming`).

## Commands (proType `0x33`)

| cmd | Payload | Effect |
| --- | --- | --- |
| `0x01` | `01` / `00` | power on / off |
| `0x04` | percent | brightness, 0..100 |
| `0x05` | `15 01 R G B 00 00 00 00 00 m0 m1 m2` | color on the segments in mask `m0 m1 m2` (little-endian) |
| `0x05` | `15 01 FF FF FF Kh Kl R G B m0 m1 m2` | white at `K` (2200..6500, rounded to 100) with an approximate color, on the segments in mask `m0 m1 m2` |
| `0x05` | `04 code_lo code_hi 00 00` | select scene `code` |
| `0x36` | `a b c` | zone flags, see "Zones" |
| `0x50` | DIY payload | built-in ring effects: solid, breathe, strobe, chase, gradient |

Segment masks: bits 0..5 are the six ring segments, bits 6..13 the center.
`RING` is `3F 00 00`, `CENTER` is `C0 3F 00`, `ALL` is `FF 3F 00`.

A temperature frame sent without segments carries `FF FF FF` in the mask position. That is not `ALL`
(`FF 3F 00`). **Unverified:** whether the two differ on the lamp.

### Observations on L2 (verified)

- A temperature frame with the `CENTER` mask turns the center warm white and switches the ring off.
- A `RING` color frame sent after that relights the ring in its color, and the center stays warm white.
  So center temperature followed by ring color is one sequence, `center_temperature_then_ring_color_program`.
- A temperature frame with the `RING` mask changes nothing visible by itself: whole-lamp green stayed green for
  25 s. A `CENTER` color frame sent after it shows both: the ring warm white, the center in the new color.
  So ring temperature followed by center color is one sequence, `ring_temperature_then_center_color_program`.
- A `RING` color frame with a scaled color (white at 15 %) dims only the ring; the center keeps its brightness.
  Per-zone dimming therefore works by scaling the color.

The two sequences are sent by programs of their own, and `diag center-then-ring` and `diag ring-then-center`
send them. They are the only verified multi-frame color sequences.

### Solid and ring effects

The DIY payload carries the speed byte of each effect. Solid has no speed parameter: the lamp receives the
fixed byte `0x32` (`SOLID_SPEED_BYTE`). **Unverified:** that the effects render as described, and that the speed
byte has the meaning the sources give.

## Reads (proType `0xAA`)

| cmd | Answer | Used by |
| --- | --- | --- |
| `01` | payload byte 0: `1` on, `0` off | confirmation of power, zone programs and the effects |
| `04` | payload byte 0: brightness | confirmation of brightness |
| `05` | payload bytes 0..2: the mode, see below | confirmation of color, temperature, scene and animations |
| `36` | all zeros (observed) | the heartbeat only; its answer is dropped |

**Unverified:** that the power and brightness reads answer as above on a lamp. A lamp that did not answer them
would fail every program that confirms with them. The MODE layouts below were observed.

### MODE reply (`05`), observed on L2 (verified)

The reply is three bytes, and its first byte is the mode:

| Mode | Layout | Observed after |
| --- | --- | --- |
| color | `15 <temperature field, big-endian>` | ALL red, ALL blue, RING green: `15 00 00` (no temperature). Temperature 2700 K: `15 0a 8c`. 6500 K: `15 19 64`. 4000 K with the `CENTER` mask: `15 0f a0`. |
| scene | `04 <code, little-endian>` | Rainbow (code 13821, 0x35FD): `04 fd 35`. Aurora (code 13822, 0x35FE): `04 fe 35`. |

The temperature field is the kelvin value, which the lamp reports exactly for a temperature frame. A color frame
leaves it zero. So a read after a color frame shows color mode but not which color.

Observed without a MODE change: DIY solid red and breathe blue sent after 4000 K left the reply at `15 0f a0`.
Zone flag frames left the reply unchanged. A reply after a mixed two-frame sequence was not probed.

**Unverified:** MODE after a `CENTER` color frame (no observation of the reply for that mask), and whether the
temperature field is ever non-zero for a `RING`-only temperature frame.

## Multi-packet upload

`protocol.multi_packets(data)`, where `data` is the whole upload:

- Packet 0: `A3 00 01 <count> <data...>`. It carries the first 15 data bytes, from byte 4.
- Packets 1..n-2: `A3 <index> <17 data bytes>`, indexed from 1.
- Packet n-1: `A3 FF <remaining data>`.
- `count` is `n`. More than 255 packets raises `ValueError`. The largest scene the code sends needs 14.

## Scenes

The library's `sceneType` decides the upload. The upload is the bytes that follow the `A3` header:

| sceneType | Layout byte | Upload | Status |
| --- | --- | --- | --- |
| 6 (V5) | `0x0A` (19 scenes) | the whole blob, unchanged | **verified** on lamps, with the sequence below |
| 2 (RGBIC) | `01`..`05` (48 scenes) | header `02`, then the whole blob | **unverified**. One scene of this type was sent once in an earlier run and its rendering was not confirmed |
| 5 | `0x50` (9 scenes) | none known | refused with `SceneError` |

The select frame is `33 05 04 <code lo> <code hi> 00 00`.

### Verified scene sequence and pauses

Observed working on the lamps with this sequence, and kept exactly:

1. power on, pause 0.3 s (`POWER_SETTLE`);
2. zone baseline `33 36 01 01 01`, pause 0.3 s (`BASELINE_SETTLE`);
3. each upload packet, pause 0.05 s after each (`UPLOAD_GAP`);
4. pause 0.3 s (`SELECT_SETTLE`), before the select frame;
5. select frame, then pause 0.15 s (`FRAME_GAP`) and the confirming read of MODE.

Steps 1 to 4 are verified. The pause and read in step 5 are not. The scene's `ok` is the MODE read that
returns the selected code (see "Confirmation").
Do not replace these pauses with a uniform gap. `programs.scene_program` is the only place that sends uploads.

### Speed

`--speed 0|1|2` (slow, default, fast) rewrites speed fields in a layout `0x0A` blob from the library's speed
config. The library offers speed for 41 scenes. Speed is applied only to the 7 that also use layout `0x0A`:
Wave, Cherry blossoms, Fall, Karst Cave, Ghost, Starry Sky, Mars. The other speed-offering scenes are refused
with `SceneError`.

**Unverified:** that any speed level visibly changes a scene on a lamp. In the library data, for Wave, Cherry
blossoms, Fall, Karst Cave and Starry Sky the stored blob equals the level-1 output. For Mars it equals level 0.
For Ghost it equals none of the three.

## Zones: center and ring

A zone flag triple `33 36 a b c` is **relative**: its effect depends on the state the previous zone frame left.
Every zone change therefore starts from the baseline `1,1,1`. The three bytes are named by position only:
`flag0` (byte 0), `flag1` (byte 1), `flag2` (byte 2). No byte is named for a zone in the code, because the
observations below do not establish which byte drives which zone.

The code's table, `frames.ZONE_FLAGS`:

| center | ring | frames after power on |
| --- | --- | --- |
| on | on | baseline `1,1,1`, then `1,1,1` |
| on | off | baseline `1,1,1`, then `1,0,0` |
| off | on | baseline `1,1,1`, then `0,0,1` |
| off | off | power off, no flags |

**Verified on L2**, from a clean baseline (power on, then `1,1,1`):

- `1,0,0` lights the center only;
- `0,1,0` lights both zones;
- `0,0,1` lights the ring only.

**Verified on L2**, from a dark lamp: `1,1,1` lights the ring but not the center.

**Unverified:**

- the both-on entry `1,1,1` as sent from the baseline. It is the code's entry, and is not settled by any observation;
- the other five flag triples, and `0,0,0`;
- whether the table holds on the other three lamps (only L2 was checked, once);
- the zone behavior while a scene is playing.

**No zone state can be read back.** The zone read `36` returns all zeros on every observation, and the MODE reply
does not change with a zone frame. So a zone command is confirmed only as power on or off (see "Confirmation").
Round T shows the zone states for a person to compare.

## Pacing

| Pause | Value | Status |
| --- | --- | --- |
| Scene sequence | see "Verified scene sequence and pauses" | steps 1 to 4 **verified** |
| Frame gap for ordinary multi-frame commands (`FRAME_GAP`), also before a confirming read | 0.15 s | **unverified** |
| Zone: pause after power on (`POWER_SETTLE`, same constant as the scene) | 0.3 s | **unverified** as necessary; only the scene path was probed at this pacing |
| Heartbeat: read `36` after 4 s without a write (`heartbeat_interval`) | 4 s | **unverified**; the lamp's idle timeout is not measured |
| Animation frame gap, loop gap (`ANIM_FRAME_GAP`, `ANIM_LOOP_GAP`) | 0.035 s, 0.02 s | **unverified** |
| Request timeout (`request_timeout`) | 2 s | **unverified** |

## Confirmation

Each program ends with exactly one read, sent after its last frame. It reports `ok` only when the lamp's answer
shows the state the program aimed for. The table lists what each `ok` proves. Rows marked *partly* say what
the read cannot show.

| Program | Read | `ok` proves |
| --- | --- | --- |
| power on / off | `01` power | the power state |
| zone, power on | `01` power on | power only. Zone flags are not read: *partly* |
| zone, both off | `01` power off | power off. Zone flags do not exist here |
| brightness | `04` brightness | the brightness percent |
| color, `ALL` or `RING` mask | `05` MODE | color mode with a zero temperature field: the color mode, not the color. *partly* |
| color, `CENTER` mask | `05` MODE | the color submode only (the reply for this mask was not observed). *partly* |
| temperature `K` | `05` MODE | the temperature: the reply must equal `15` and the kelvin rounded to 100 |
| scene | `05` MODE | the selected scene: the reply must equal `04` and the scene code |
| two-frame color sequences | `05` MODE | color submode only. The reply after a mixed sequence was not probed. *partly* |
| animations (`anim breathe`, `chase`, `rainbow`) | `05` MODE | color submode only. The frames of the animation are not read. *partly* |
| fx solid, breathe, strobe, chase, gradient (DIY) | `01` power | only that the lamp answered a power read after the frames. The effect is not confirmed |
| raw zone frames (`diag zones`) | `01` power | only that the lamp answered. The flags are not confirmed |

A write's own echo is never used for `ok`. A confirming read is answered by the lamp's state, so a dropped
frame is caught when that state differs from the one aimed for. Two limits follow from the observed layouts:

- A color or temperature check passes when the lamp already reports the state it checks for, even if the
  frame was dropped. The regression tests pin this limit.
- An undecodable reply is not a pass. It is a failure that reports the reply's bytes.

**Unverified:** that the power and brightness reads answer as described on a lamp (see "Reads").

## Late replies

After a request times out, its key is held back for the late-reply window (0.5 s, `SessionTiming`). The next
request with the same key waits out the window before it registers, so a reply that arrives inside the window is
dropped. A reply that arrives after the window is taken by the next request with that key, because the two
cannot be told apart.

## Physical layout

Top view, as the project's notes use it: `L4 L3 / L1 L2`. The package holds no layout and no addresses: lamp
names live in the user's lamp file (see `README.md`).
**Unverified:** the numbering of ring segments 0..5 (clockwise seen from below) on each lamp. The lamps are not
aligned, so segment 0 need not sit at the same physical spot on each.

## Layers

Imports point one way: a module imports only modules in a strictly lower layer. `tests/test_architecture.py`
checks this from the syntax trees, along with the confinement of third-party imports.

| Layer | Modules | Holds |
| --- | --- | --- |
| 0 | `errors`, `values` | exception types; validated values |
| 1 | `protocol`, `config`, `speed` | frame layout, checksum, AES/RC4, handshake, multi-packet framing; the lamp file; speed config |
| 2 | `frames`, `session`, `arguments` | typed commands to frames and reply readers; correlation, handshake and heartbeat on a connected transport; argparse types |
| 3 | `scenes`, `connector` | library model and loading; connect, disconnect, the connect lock and discovery |
| 4 | `programs` | command sequences, read-back and pacing |
| 5 | `runner` | one program on several lamps; one result per lamp; the failure text |
| 6 | `console` | per-lamp output, logging and discovery naming |
| 7 | `cli`, `diag` | the control CLI; hardware diagnostics |

Only `session` and `connector` import bleak. Only `protocol` imports Crypto. `programs` imports from `protocol`
only the reply type. `config` and `arguments` reach neither the wire layers nor bleak, directly or transitively.
