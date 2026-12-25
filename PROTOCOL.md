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
through one lock (the Home Assistant integration turns it off: Home Assistant's Bluetooth manager allocates
connections, so lamps connect in parallel) and owns connect and disconnect. A `Session` works
on a transport that is already connected; it starts notifications, runs the handshake and the heartbeat, and never
connects or disconnects.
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
| `0x05` | `15 01 FF FF FF Kh Kl R G B m0 m1 m2` | white at `K` (2700..6500, rounded to 100) with an approximate color, on the segments in mask `m0 m1 m2` |
| `0x05` | `04 code_lo code_hi 00 00` | select scene `code` |
| `0x36` | `a b c` | zone flags, see "Zones" |
| `0x50` | DIY payload | built-in ring effects: solid, breathe, strobe, chase, gradient |

Segment masks: bits 0..5 are the six ring segments, bits 6..13 the center.
`RING` is `3F 00 00`, `CENTER` is `C0 3F 00`, `ALL` is `FF 3F 00`.

The whole-lamp temperature frame carries the `ALL` mask. **Observed** (by eye, two rounds, 2700 K from all red):
`ALL` (`FF 3F 00`) turned both zones warm white (L1). The mask `FF FF FF`, used before, turned only the center
white and switched the ring off (L4, and L2 earlier). So did two frames, `RING` then `CENTER` (L2), and `CENTER`
then `RING` (L3). The MODE read reported 2700 K in every case, so it cannot tell these apart.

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

**Observed on L2** (by eye, 5 identical cycles of whole-lamp green, `fx breathe` blue, whole-lamp red): the ring
showed no blue and no breathing. The lamp only toggled between green and red. The frames are sent and the lamp
answers a power read, so the effects are acknowledged but not rendered. Only `breathe` was tried in this run;
earlier runs found the same for the other DIY effects (not re-observed since the refactor).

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
| 2 (RGBIC) | `01`..`05` (48 scenes) | header `02`, then the whole blob | **verified** by eye for Thunderstorm (layout `05`, L3), and for Siren, Candy Cane and Carnival at three speeds; the other scenes of this type were not looked at |
| 5 | `0x50` (9 scenes) | command byte `58`, then the blob without its layout byte | **verified** by eye for all nine scenes; speed for five of them, see "Speed" |

The select frame is `33 05 04 <code lo> <code hi> 00 00`.

A select frame alone replays the blob the lamp received last: L1, sent only the select frame for Forest, played the
Aurora it had been given earlier. So a select frame without its upload is not a scene send.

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

`--speed 0|1|2` (slow, medium, fast) rewrites speed fields in the blob from the library's speed config. The
library offers speed for 41 scenes. Speed is applied to 37 of them: the 7 V5 scenes with layout `0x0A` (Wave,
Cherry blossoms, Fall, Karst Cave, Ghost, Starry Sky, Mars), 25 of the 48 sceneType 2 scenes, and 5 of the 9 type-5
scenes (Forest, Stacking, Refresh, Day and Night, Light). The other 4 type-5 scenes (Christmas Bell B, Spin, Windmill,
Mysterious) are flagged as speed-capable but their config is `{}`, with no speed values; the app shows no speed
control for such a scene, and `--speed` is refused with "does not support speed".

Both framings carry the same page layout, so one patcher serves both. A V5 blob is `[0x0A][page count]` then pages;
an RGBIC blob is `[page count]` then pages; each page is `[length][page bytes]`. A page is: 5 header bytes
(`[0]` area/order, `[1]` type, `[2..3]` range, `[4]` brightness flag), `[5]` brightness-effect count `n`, `n` six-byte
brightness effects, a color block `[type][speed][duration][count][3*count RGB]`, a three-byte in-area move
`[order][offset][speed]`, and a four-byte area move `[order][offset][speed][priority]`. The speed config patches one
byte in each: brightness `[3]`, color `[1]`, in-area move `[2]`, area move `[2]`, taking the config's level-indexed
value for that page index. This is `ParamsV2.parser` and `SceneSpeedM.g` in the app, which reserializes the parsed
effects; patching the bytes in place gives the same result when nothing else changes.

**Observed on lamps** (by eye, three lamps side by side, one level each): Siren (brightness speed), Candy Cane
(in-area move and color) and Carnival (area move and color, brightness): a higher level is faster, and the
level-to-level differences follow the config. Candy Cane's color speed is `244, 252, 252`, so medium and fast look
alike on the part it drives (the center, as seen). Carnival's color speed is `181, 181, 183`, nearly flat.

**Type-5 blobs** have a third framing: `[0x50][length lo][length hi]`, then two blocks of `[length][body][trailer]`.
The speed is `body[3]` of each block, and the config is `{"defSpeedIndex":n,"speeds":[[a,b],[c,d],[e,f]]}`: one
`[first block, second block]` pair per level. This is the app's `SpeedInfoH601EF` shape. The decompiled app has no
code that applies it; the byte position was found by matching the config values to the blob. Forest, Light and
Day and Night store exactly a level's values at those two bytes, and Stacking and Refresh stay close. The app's
meaning of the pair as (first block, second block) was not read and is an assumption.

Observed on lamps (by eye): Stacking at speed 0 and 2 on one lamp, three rounds each way, differs in speed on both
the center and the ring. Refresh at three levels on three lamps showed a clear difference. Day and Night, Light and
Forest were inconclusive side by side and in a same-lamp A/B at 15 s. Forest on one lamp at 5 s per level, speed 0
against speed 2 (bytes 10/15 against 40/70), four rounds: the center was visibly faster at level 2; on the ring it
showed more effects, not clearly more speed. The scene seems to restart a second or so after each upload, which
makes short A/B runs harder to judge.

The six V5 scenes Cherry blossoms, Fall, Karst Cave, Ghost, Starry Sky and Mars were each shown at levels 0, 1 and 2
on L1, L2 and L3: faster from level 0 to 2 on all six, with Mars hard to tell.

**Unverified:** the 22 RGBIC scenes; Day and Night and Light speed. In the library data the stored blob equals level
1 for 25 of the 37 scenes. It equals level 0 for Mars, Thanksgiving, Earth, Forest and Day and Night, level 2 for
Energetic and Heartbeat, and none of the three for Ghost, Summer, Jack-o'-lantern, Stacking and Refresh.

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

**Observed on L2** (by eye, 5 identical cycles per run): going from center only to ring only shows both zones lit
for about a second before the ring-only state appears. Center only from an all-on state and "both" show no such
step. The pause between the baseline and the flags frame (0.6 s, 0.15 s, 0.05 s, 0 s) was varied: 0.05 s looked
shorter, and with no pause the phase remained. The flags frame `0,0,1` sent alone from center only, with no
baseline, left the ring off. So the baseline is required, and no known frame sequence avoids the intermediate
state. It is accepted as lamp behavior and left open: other flag triples were not tried.

**Observed on L1** (by eye, 3 rounds each): from center only, the two-byte `33 36 00 00` (center off, see Research
notes), then a ring color frame, showed both zones lit just like the baseline-plus-`0,0,1` path. So the two-byte
center-off does not avoid the intermediate state. Which of the two frames lit the center again was not isolated.

**Observed on L1, L3, L4** (by eye, one cycle per lamp, run twice): green, center only, ring only, both, red looked
the same as on L2 on every lamp, including the intermediate "both" before ring only. So the table holds on all four
lamps, and `1,1,1` sent after the baseline lit both zones.

**Observed on L1** (by eye; the lamp first got the baseline `1,1,1` and yellow, green, blue or red on the center and
cyan, magenta, orange or green on the ring; then the baseline again and the triple, held 4 s, three sends each):

| triple (after the baseline) | seen |
| --- | --- |
| `0,0,0` | the center went off (on and off again every 4 s, as each round reset it) and the ring stayed lit |
| `0,1,1` | no visible change, both zones stayed lit |
| `1,0,1` | the ring went off and the center stayed lit |
| `1,1,0` | no visible change, both zones stayed lit |

Together with the L2 results above, every one of the eight triples (each sent right after the baseline) fits this
rule: if flag1 is 1, both zones are lit; if flag1 is 0 and flag0 is 1, only the center is lit; if flag1 and flag0
are 0, only the ring is lit; flag2 made no visible difference. It also fits the two-byte form of Research notes:
`00 00` is flag0 = flag1 = 0, ring only. This is a hypothesis; the code still sends the verified triples only and
names the flags by position.

**Unverified:** that flag2 never matters, the rule on L2, L3 and L4 for the four new triples, and the zone behavior
while a scene is playing.

**Observed on all four lamps** (by eye, two rounds; each lamp first set to center only, then to ring only, then
one command): what other commands do to a zone that is off.

| Command | Lamp | From center only | From ring only |
| --- | --- | --- | --- |
| color, whole lamp | L1 | stays center only | stays ring only |
| brightness | L3 | stays center only | stays ring only |
| scene (Rainbow) | L4 | both lit | both lit |
| temperature, old mask `FF FF FF` | L2 | center only, white | center only, white: the center lights and the ring goes off (three more rounds at 25 % brightness) |

So color and brightness keep the zones, a scene lights both, and the old-mask temperature left center only.

**Observed with the `ALL`-mask temperature** (by eye, three rounds, 2700 K): from center only (L1), the center
turned white and the ring stayed off; from ring only (L2), the center turned white and the ring went off, and the
next whole-lamp color lit both zones (L1 stayed center only). From both zones lit, both turn white (see
"Commands"). So a temperature keeps both and center only, and turns ring only into center only, after which the
next color lights both zones.

**No zone state can be read back.** The zone read `36` returns all zeros on every observation, and the MODE reply
does not change with a zone frame. So a zone command is confirmed only as power on or off (see "Confirmation").
Round T shows the zone states for a person to compare.

## Pacing

| Pause | Value | Status |
| --- | --- | --- |
| Scene sequence | see "Verified scene sequence and pauses" | steps 1 to 4 **verified** |
| Frame gap for ordinary multi-frame commands (`FRAME_GAP`), also before a confirming read | 0.15 s | **unverified** |
| Zone: pause after power on (`POWER_SETTLE`, same constant as the scene) | 0.3 s | **unverified** as necessary; only the scene path was probed at this pacing |
| Zone: baseline to flags (no pause) | 0 s | the intermediate "both" state remains; see "Zones" |
| Heartbeat: read `36` after 4 s without a write (`heartbeat_interval`) | 4 s | **unverified**; the lamp's idle timeout is not measured |
| Animation frame gap, loop gap (`ANIM_FRAME_GAP`, `ANIM_LOOP_GAP`) | 0.035 s, 0.02 s | **unverified** |
| Home Assistant light command: between frames (`WRITE_GAP`) | 0.02 s | **unverified** on a lamp for mixed commands; the app's own gap, see "Research notes" |
| Home Assistant light command to a dark lamp: frames sent again after `FRAME_GAP` | 0.15 s | **unverified** as necessary |
| Fade: after each frame (`FADE_GAP`) | 0.035 s | **unverified** |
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

## Research notes (read from sources)

From the decompiled Govee Home 7.2.30, the public projects steinseifers/ha-govee-h601e-ble,
Beshelmek/govee_ble_lights and wez/govee2mqtt, and egold555/Govee-Reverse-Engineering issue 11. Every item is
**unverified** on a lamp unless it says it was tried. The app calls this family H601EF (goodsType 311).

- **Scene select frame.** `33 05 04 <code lo> <code hi>` is stated by two other projects. One commenter reports it
  as unreliable for codes above 0xFF; codes 13821 and 13822 work on these lamps.
- **Layout `0x50` (sceneType 5).** `CommonDiyParseConfig.getSceneControl` sends first byte 80 to
  `MultiDiyFixedDeviceController`, command byte `0x58`, which drops the layout byte and adds no prefix. Tried on
  lamps: A3 upload of `58` plus the blob without its first byte, then the select frame, shows Forest. This is the
  sender in "Scenes". The MTU prefix the app may add was not needed.
- **Type-2 scene speed.** `SceneSpeedM.g` rewrites one speed byte per effect block (color `[1]`, area move `[2]`,
  in-area move `[2]`, brightness `[3]`) from per-page arrays in the scene's speed config JSON, indexed by speed
  level. Only for sceneType 2 and 4. Implemented for sceneType 2; see "Speed". sceneType 4 is not sent.
- **Command `0x36`.** The app's one use on the H601EF path ("close center" in night mode) sends two-byte payloads,
  inferred as `33 36 01 01` then `33 36 00 00`. **Observed on L1** (by eye; lamp set to a colored center and ring by
  the baseline `1,1,1` and two color frames, then the two-byte frame alone, three sends 8 s apart): `01 01` changed
  nothing; `00 00` switched the center off and left the ring; `01 01` then `00 00` blinked the center on briefly,
  then off. So `00 00` is the center-off form without a baseline. From an off state, alternating `00 00` and
  `01 01` 4 s apart (3 rounds) made the center blink off and on every few seconds, which fits `01 01` = center on;
  the on and off phases were not each confirmed separately. Only L1 was tried.
- **DIY ring effects (`33 50`).** The 7.2.30 app has no such frame: its DIY frames use commands 3, 4, 9 and `0x57`,
  and the `KmpSubEffect*` classes the payload comments cite do not exist in that tree. The only source for `33 50` is
  steinseifers, who cite app 7.3.15 and report no visible change on their units. That agrees with what was observed
  here.
- **Ring color through a segment mask.** The app's night-mode color path sends command `0x05`, sub-mode `0x15`, with
  a seven-flag mask (six ring segments on, center off). Consistent with the `RING` mask above; bit packing not read.
- **Scene data license.** No Govee terms covering reuse of the scene library were found.
- **Controlling several lamps at once.** The 7.2.x app has no broadcast: it uses no BLE advertising API for sending,
  and every command is a GATT write on a per-device connection. Its group control opens one connection per lamp,
  starts the connects without waiting for each other, and writes the frames one after another from one thread with
  a 20 ms sleep between frames. No group or sync code names H601E. **Observed on all four lamps** (by eye): one
  `all color` command, alone every 2 s and in bursts of ten back to back, changed the lamps together, with a lag
  that was barely noticeable. Separate CLI calls, one per lamp, are sequential and not meant for this.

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
| 1 | `protocol`, `config`, `speed`, `wire` | frame layout, checksum, AES/RC4, handshake, multi-packet framing; the lamp file and socket path; speed config; the socket messages |
| 2 | `frames`, `session`, `arguments`, `client` | typed commands to frames and reply readers; correlation, handshake and heartbeat on a connected transport; argparse types; the CLI's side of the server socket |
| 3 | `scenes`, `connector` | library model and loading; connect, disconnect, the connect lock and discovery |
| 4 | `programs`, `pool` | command sequences, read-back and pacing; lamp sessions that stay open between commands |
| 5 | `looks`, `runner`, `commands` | brightness and color as one look, and fades between looks; one program on several lamps; one result per lamp; the failure text; the argument parser and the command it builds |
| 6 | `console` | per-lamp output, logging and discovery naming |
| 7 | `cli`, `diag`, `server` | the control CLI; hardware diagnostics; the lamp server |

Only `session` and `connector` import bleak. Only `protocol` imports Crypto. `programs` imports from `protocol`
only the reply type. `config` and `arguments` reach neither the wire layers nor bleak, directly or transitively.
