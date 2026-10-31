# govee-ble

Local Bluetooth LE control of four Govee H601E ceiling lights. `PROTOCOL.md` describes the wire protocol and
records what has been observed on a lamp and what has not.

Requires Python 3.14 (the only version tested), and `bleak` and `pycryptodome` (declared in `pyproject.toml`).

Development happens in the dev container (`.devcontainer/`). It uses the host's Bluetooth through the host's BlueZ:
the host's system D-Bus socket is mounted into the container, so the host needs BlueZ running and nothing else.
Python, uv and the `.venv` come from `mise.toml`: `mise bootstrap` (run by the container's start command) installs
the tools and runs the `bootstrap` task, which runs `uv sync` against `uv.lock`. `mise run test` runs the offline
suite. Before the first start, create `.devcontainer/lights.toml` (the lamp file below; it is git-ignored and mounted
into the container). Run from this directory inside the container:

    .venv/bin/python -m govee_h601e TARGETS COMMAND [ARGS ...]

`TARGETS` is `all` (scan for every `GVH601E` in range; finding none is an error), or a comma-separated list of
lamp names and/or device addresses. The target comes first:

    .venv/bin/python -m govee_h601e L2,L3 scene Cherry blossoms --speed 1

## Lamp file

Lamp names are not in the package. They come from a TOML file that you keep yourself:

    $XDG_CONFIG_HOME/govee-h601e/lights.toml    (used when XDG_CONFIG_HOME is an absolute path)
    ~/.config/govee-h601e/lights.toml           (otherwise)

It maps each name to a device address, under a `[lights]` table. In the dev container this file is
`.devcontainer/lights.toml` on the host. For the four lamps of this project:

```toml
[lights]
L1 = "0C:4E:A0:E1:68:4E"
L2 = "A8:46:74:2A:90:3E"
L3 = "0C:4E:A0:E1:70:26"
L4 = "0C:4E:A0:E1:82:DE"
```

Names are case-insensitive. Without a lamp file, only device addresses work as targets, and `--help` says that
none are configured. A malformed file is reported as a failure before any lamp is contacted.

The scene library ships inside the package, at `govee_h601e/data/scenes.json`.

## Commands

| Command | Arguments | Effect |
| --- | --- | --- |
| `on`, `off` | | power |
| `bright` | `PCT` (0..100) | brightness |
| `temp` | `K` (2200..6500) | white color temperature |
| `color` | `R G B` (0..255) | color on the whole lamp |
| `ring` | `R G B` | color on the ring zone |
| `center` | `R G B` | color on the center zone |
| `zone` | `CENTER RING` (each 0 or 1) | switch the zones on or off; both 0 is power off |
| `fx solid` | `R G B` | solid ring color; takes no speed |
| `fx breathe`, `fx strobe`, `fx chase`, `fx gradient` | `R G B [--speed 0..255]` | built-in ring effect |
| `scene` | `NAME... [--speed 0..2]` | library scene by name, case-insensitive, spaces allowed; speed 0 slow, 1 default, 2 fast |
| `anim breathe`, `anim chase` | `R G B SECS PERIOD` | software ring animation in one color |
| `anim rainbow` | `SECS PERIOD` | software rainbow that rotates around the ring |
| `scenes` | | list the bundled scenes; needs no target and does not connect |

`--speed` for scenes works only where `scenes` lists `speed`.

Each lamp prints one line: `ok L1`, or `FAIL L1: reason`. The exit code is 1 if any lamp failed.

`ok` means that, after the command, the lamp's reply to a read-back showed the commanded state. What is read back
depends on the command, and `PROTOCOL.md` ("Confirmation") lists it per command, including the commands whose
result is not shown by any read. Briefly:

- power, brightness, temperature, color and scene: the lamp reports the value (or, for color, the color mode).
- zone: power only. The lamp does not report its zone state, so a zone command is confirmed only as power on
  or off.
- `fx` and the software animations: the lamp answered; the effect itself is checked by eye.

`ok` does not mean that a frame was echoed.

Add `-v` or `--verbose` before or after the command for debug detail, including the traceback of any
unexpected error.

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
| `zones A B C` | one raw zone frame with flags A B C (each 0 or 1); confirmed as power on only |
| `center-then-ring K R G B` | center temperature K, then ring color (two frames) |
| `ring-then-center K R G B` | ring temperature K, then center color (two frames) |
| `gatt` | list GATT services and characteristics; sends nothing; `all` with no lamp found is a failure |
| `round-a` | visual round on `L1,L2,L3,L4` (the four names from the lamp file) at once |

Every subcommand except `gatt` reports `ok` or `FAIL` per lamp, as the control CLI does. `round-a` builds its
whole plan before it connects to any lamp; a missing scene in the library fails the round with nothing connected.
Its lamps play concurrently, and one lamp's failure does not stop the others.

## Tests

Offline, no Bluetooth:

    .venv/bin/python -m unittest discover -s tests -v

The offline tests never read your lamp file and never reach an adapter: every lamp is a fake.

Hardware integration round T. It reads the lamp file, needs exactly four lamps in it, and exits 1 if a checked
step fails:

    .venv/bin/python tests/hw_round_t.py

Round T checks each step by read-back: power, brightness, scene, color, temperature, the two-frame sequence and
the fx effect (answer only). Zone states are checked as power only. Lines marked `VISUAL` are not checked by any
read: for those, compare the lamps by eye. Lines marked `OBSERVED` are the raw replies of each lamp, logged
without judgment.

## Layout

`govee_h601e/` is layered, and each module imports only modules in a strictly lower layer:

    errors, values
      protocol, config, speed
        frames, session, arguments
          scenes, connector
            programs
              runner
                console
                  cli, diag

`pyproject.toml` declares the package, its dependencies and the `govee-h601e` console script (`govee_h601e.cli:main`).
`govee.py` is not part of this package and was left unchanged.
