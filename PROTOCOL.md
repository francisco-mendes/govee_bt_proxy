# Govee H601E Bluetooth protocol

Reference for `custom_components/govee_h601e/core/`. **Verified** and **observed** mean seen by this project on a lamp;
L1 to L4 are the four test lamps. **Unverified** means taken from the sources or the code and not seen on a lamp.

## Sources

- Frames, handshake, encryption, colors: github.com/steinseifers/ha-govee-h601e-ble.
- Multi-packet upload: `prepareMultiplePacketsData` in github.com/Beshelmek/govee_ble_lights.
- Scene upload, scene speed: the decompiled app, Govee Home 7.2.30 (`ScenesOp.parseSceneV1`,
  `MultiNewScenesController*`, `SceneSpeedM.g`, `ParamsV2.parserRGBICEffectV2`). It calls this family H601EF (goodsType
  311).
- Scene library: app data for this model, `core/data/scenes.json`; 76 scenes carry a blob.

## Transport and frame

The advertised name starts with `GVH601E`. Service `00010203-0405-0607-0809-0a0b0c0d1910`; the characteristics share its
base: `...2b11` is written without response, `...2b10` notifies.

A frame is 20 bytes: `[proType][cmd][payload, up to 17 bytes, zero padded][xor of bytes 0..18]`. The proType is `33` for
a write, `AA` for a read, `A3` for an upload packet and `E7` for the handshake.

Encryption: bytes 0..15 with AES-128-ECB, bytes 16..19 with RC4, both under the same 16-byte key.

Replies carry the proType and cmd of the request and are matched on those alone. Their checksum is not checked;
**unverified** that the lamp sends valid ones.

## Handshake

Both steps are encrypted with the ASCII key `MakingLifeSmarte`; all later frames, both ways, use the session key.

1. Write `E7 01` with random filler. The lamp answers `E7 01` with the session key in payload bytes 0..15.
2. Write `E7 02` with random filler. The lamp answers `E7 02`.

## Commands

| Frame | Effect |
| --- | --- |
| `33 01 <01 or 00>` | power on / off |
| `33 04 <percent>` | brightness, 0..100 |
| `33 05 15 01 R G B 00 00 00 00 00 m0 m1 m2` | color on the segments in the mask |
| `33 05 15 01 FF FF FF Kh Kl R G B m0 m1 m2` | white at K kelvin (2700..6500, steps of 100, big-endian) with its approximate color, on the segments in the mask |
| `33 05 04 <code lo> <code hi> 00 00` | select a scene, see "Scenes" |
| `33 36 a b c` | zone flags, see "Zones" |

Segment mask, little-endian: bits 0..5 are the ring segments, bits 6..13 the center. Whole lamp is `FF 3F 00`, ring `3F
00 00`, center `C0 3F 00`. **Unverified:** where ring segment 0 sits on each lamp, and the order (clockwise from below).

A whole-lamp temperature must use `FF 3F 00`: observed to turn both zones white (L1), whereas `FF FF FF` whitened only
the center and switched the ring off (L2, L4), as did a ring frame then a center frame (L2) and the reverse (L3).

Different looks per zone, **verified** on L2 (the integration sends only the whole-lamp mask):

- A center temperature switches the ring off; a ring color sent after it lights the ring again beside the white center.
- A ring temperature shows nothing until a center color follows; then both show.
- A ring color scaled to 15 % dims only the ring.

## Reads

| Read | Answer (payload) |
| --- | --- |
| `AA 01` | byte 0: `1` on, `0` off. Answered on L2; **unverified** that it reports both states correctly |
| `AA 04` | byte 0: brightness in percent; **unverified** |
| `AA 05` | the mode, below; **verified** on L2 |
| `AA 36` | all zeros in every observation; used as the heartbeat, its answer is ignored |

MODE reply:

- `15 <kelvin, big-endian>` in color mode. A temperature frame is reported exactly (2700 K: `15 0A 8C`), also with the
  center mask. After a whole-lamp or ring color the field is zero, so the color itself cannot be read.
- `04 <code, little-endian>` while a scene is selected (Rainbow, 13821: `04 FD 35`).

Zone frames do not change it. **Unverified:** the reply after a center color, after a ring temperature, and after a
temperature and a color on different zones.

## Confirmation

A write's own echo is not trusted: after its last frame, a command reads back the state it aimed for. A match proves

- for power, brightness and temperature: the state, percentage or kelvin sent;
- for a color (a zero kelvin field): color mode, not which color;
- for a scene: the selected code, not its speed;
- for a zone: only that the lamp is on.

A dropped frame goes unnoticed if the lamp already reported the expected state.

## Multi-packet upload

- First packet: `A3 00 01 <count> <first 15 data bytes>`; `count` includes the first and last packet, at most 255.
- Middle packets: `A3 <index from 1> <17 data bytes>`.
- Last packet: `A3 FF <remaining data>`.

## Scenes

A scene is sent as power on, the zone baseline `1,1,1`, the upload, and its select frame. A select frame alone replays
the last uploaded blob, whatever its code (observed on L1). Codes above `FF` work (13821, 13822).

| sceneType | Blob starts with | Upload | Status |
| --- | --- | --- | --- |
| 6 (V5), 19 scenes | `0A`, page count | the blob | **verified** |
| 2 (RGBIC), 48 scenes | page count | `02`, then the blob | **verified** by eye for Thunderstorm, Siren, Candy Cane and Carnival; the other 44 were not looked at |
| 5, 9 scenes | `50` | `58`, then the blob without its first byte | **verified** by eye for all nine |

### Speed

The library offers speed for 37 scenes: 7 of type 6, 25 of type 2, 5 of type 5. Four more of type 5 (Christmas Bell B,
Spin, Windmill, Mysterious) are flagged for speed but list no values. Setting a speed overwrites bytes of the blob with
the library's value for that level.

**Types 6 and 2:** the page count is followed by pages of `[length][page bytes]`. The app does this for types 2 and 4
only; type 4 is not in the library. A page is, in order, with the speed byte marked `S`:

- header, 5 bytes: area/order, type, range (2 bytes), brightness flag;
- brightness effects: a count, then 6 bytes each, `[. . . S . .]`;
- color: `[type][S][duration][count]`, then `count` times RGB;
- move within the area: `[order][offset][S]`;
- move of the area: `[order][offset][S][priority]`.

**Type 5:** `[50][length lo][length hi]`, then two blocks of `[length][body][trailer]`; the speed is `body[3]` of each.
The app has no code for this. The position was found by matching library values to the blobs, and that each pair of
values means (first block, second block) is an assumption.

Effect of the levels, by eye (higher is faster):

- **verified:** Cherry blossoms, Fall, Karst Cave, Ghost, Starry Sky, Mars (hard to tell), Siren, Candy Cane, Carnival,
  Stacking, Refresh, Forest (center only);
- inconclusive: Day and Night, Light;
- **unverified:** Wave and the other 22 scenes of type 2.

A scene seems to restart about a second after each upload, which makes short comparisons misleading.

## Zones

Zone flags are **relative** to the previous zone frame, so every change first sends the baseline `1,1,1`. Observed right
after the baseline:

| Flags | Lit | Seen on |
| --- | --- | --- |
| `1,1,1` | both | **verified** on all four; sent to use both zones |
| `1,0,0` | center | **verified** on all four; sent to use the center |
| `0,0,1` | ring | **verified** on all four; sent to use the ring |
| `0,1,0` | both | L2 |
| `0,0,0` | ring | L1 |
| `1,0,1` | center | L1 |
| `0,1,1`, `1,1,0` | both | L1 |

Hypothesis that fits all eight: flag 1 set lights both; otherwise flag 0 set lights the center and flag 0 clear the
ring; flag 2 does nothing. **Unverified:** that flag 2 never matters, the last four triples on L2 to L4, and zone frames
while a scene plays. The code therefore sends only the first three.

Other observations:

- From a dark lamp, `1,1,1` lights the ring but not the center (L2).
- Without the baseline, `0,0,1` sent from center only leaves the ring off (L2).
- From center only to ring only, both zones show for about a second, on all four lamps. Pauses of 0 to 0.6 s after the
  baseline did not avoid it (L2), nor did the two-byte form (L1).
- The app's two-byte form needs no baseline: `33 36 00 00` switches the center off, `33 36 01 01` seems to switch it on
  (L1 only).

What other commands do to a zone that is off, observed:

- A color (L1) or a brightness (L3) leaves the zones alone; a scene lights both (L4).
- A temperature keeps center only (L1). It turns ring only into center only, and the next color then lights both (L2).

## Pauses

| Pause | Seconds | Status |
| --- | --- | --- |
| Scene: after power on; after the baseline; after each upload packet; before the select frame | 0.3; 0.3; 0.05; 0.3 | **verified** as a sequence; do not replace with a uniform gap |
| Zone: after power on | 0.3 | **unverified** as necessary |
| Before a confirming read | 0.15 | **unverified** |
| Between the frames of a light command | 0.02 | the app's own gap; **observed** to work on four lamps |
| Before repeating the frames sent to a dark lamp | 0.15 | **unverified** as necessary |
| After each frame of a fade | 0.035 | **observed** to work on four lamps |
| Idle time before a heartbeat | 4 | **unverified**; the lamp's idle timeout is not known |

After a timeout, the next request with the same proType and cmd waits 2 s first, and a reply that arrives meanwhile is
dropped. A reply later than that cannot be told from the new request's own and is taken for it.

## Research notes

**Unverified** on a lamp unless marked otherwise.

- **No fade command.** Brightness, power, color and temperature frames carry no duration in the app's shared code, and
  the app does not offer its "gradual" setting for the H601E. The H601E's own screen is a separate download that was not
  read. The sleep and wake-up timers (`33 11`, `33 12`) seem to dim on the lamp, in whole minutes. Over Matter the lamps
  did not fade either (reported by the owner).
- **Ring effects (`33 50`)** come from steinseifers, who cite app 7.3.15 and saw no effect; app 7.2.30 has no such
  frame. **Observed** on L2: the lamp keeps answering, but the ring does not change.
- **Several lamps.** The app has no broadcast: it opens one connection per lamp and leaves 20 ms between frames.
  **Observed:** four lamps driven at once over separate connections change together, with barely noticeable lag.
