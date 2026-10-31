# govee-ble

Local Bluetooth LE control of four Govee H601E ceiling lights. `PROTOCOL.md` describes the wire protocol and
records what has been observed on a lamp and what has not.

Run from this directory with the project's virtualenv:

    .venv/bin/python -m govee_h601e TARGETS COMMAND [ARGS ...]

`TARGETS` is `all` (scan for every `GVH601E` in range; finding none is an error), or a comma-separated list
of `L1`..`L4` and/or device addresses. The target comes first:

    .venv/bin/python -m govee_h601e L2,L3 scene Cherry blossoms --speed 1

## Commands

| Command | Arguments | Effect |
| --- | --- | --- |
| `on`, `off` | | power |
| `bright` | `PCT` (0..100) | brightness |
| `temp` | `K` (2200..6500) | white color temperature |
| `color` | `R G B` (0..255) | color on the whole lamp |
| `ring` | `R G B` | color on the ring zone |
| `center` | `R G B` | color on the center zone |
| `zone` | `CENTER RING` (each 0 or 1) | switch the zones on or off |
| `fx solid` | `R G B` | solid ring color; takes no speed |
| `fx breathe`, `fx strobe`, `fx chase`, `fx gradient` | `R G B [--speed 0..255]` | built-in ring effect |
| `scene` | `NAME... [--speed 0..2]` | library scene by name, case-insensitive, spaces allowed; speed 0 slow, 1 default, 2 fast |
| `anim breathe`, `anim chase` | `R G B SECS PERIOD` | software ring animation in one color |
| `anim rainbow` | `SECS PERIOD` | software rainbow that rotates around the ring |
| `scenes` | | list the bundled scenes; needs no target and does not connect |

`--speed` for scenes works only where `scenes` lists `speed`. Each lamp prints one line: `ok L1`, or
`FAIL L1: reason`. The exit code is 1 if any lamp failed. `ok` means the lamp echoed the final command.

Examples:

    .venv/bin/python -m govee_h601e all on
    .venv/bin/python -m govee_h601e L1,L4 color 255 0 0
    .venv/bin/python -m govee_h601e L2 zone 1 0
    .venv/bin/python -m govee_h601e L3 scene Wave --speed 2
    .venv/bin/python -m govee_h601e L4 fx gradient 0 128 255 --speed 40
    .venv/bin/python -m govee_h601e L4 anim chase 0 0 255 12 2
    .venv/bin/python -m govee_h601e L4 anim rainbow 12 4
    .venv/bin/python -m govee_h601e scenes

Use `--help` after the target for any command, for example `... L1 scene --help`.

## Diagnostics

Not part of the control CLI:

    .venv/bin/python -m govee_h601e.diag TARGETS SUBCOMMAND [ARGS ...]

| Subcommand | Effect |
| --- | --- |
| `ident R G B` | power on, one solid color on every segment |
| `segtest` | each ring segment in its own color |
| `zonetest CR CG CB RR RG RB` | reset the zones, then center color and ring color |
| `zonecycle` | visual cycle through the zone combinations, 6 s each |
| `zones A B C` | raw zone flags (each 0 or 1) |
| `gatt` | list GATT services and characteristics; sends nothing |
| `round-a` | visual round on `L1,L2,L3,L4` at once |

## Tests

Offline, no Bluetooth:

    .venv/bin/python -m unittest discover -s tests -v

Hardware integration round. It talks to the four lamps, and exits 1 if a check fails:

    .venv/bin/python tests/hw_round_t.py T

## Layout

`govee_h601e/` is layered, and each module imports only modules below it:

    errors, values
      protocol
        frames, speed
          scenes
            session
              programs
                runner
                  cli
                  diag

`h601e_scenes.json` is the scene library. `govee.py` is not part of this package and was left unchanged.
