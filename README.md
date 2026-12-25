# govee-ble

Local Bluetooth LE control of Govee H601E ceiling lights, from Home Assistant or the command line. It has been used with
four lamps. `PROTOCOL.md` describes the wire protocol and records what has been observed on a lamp and what has not.

## Home Assistant

### Install

With HACS: add `https://github.com/francisco-mendes/govee_bt_proxy` as a custom repository of type Integration,
download Govee H601E, and restart Home Assistant. By hand, from a copy of this repository:

    mkdir -p /config/custom_components
    cp -r custom_components/govee_h601e /config/custom_components/

Then restart Home Assistant.

HACS requires Home Assistant 2026.10.0 or later; only 2026.10.4 has been tested. The command code of 1.0.0-r1 has run
against fake lamps only. With an earlier version, on/off, brightness, held-button dimming and fades were observed
working on four lamps through ESPHome proxies; the steps of a fade were visible. The Zone and Speed selects, effects
and reconnecting after a drop are unverified on lamps from Home Assistant.

### Setup

Home Assistant reaches the lamps through its Bluetooth stack. Each lamp uses one connection slot of the
adapter or proxy it connects through. An ESPHome Bluetooth proxy that serves four lamps alone needs at least four slots
(ESPHome's default is three).

Home Assistant keeps each lamp's only connection open. Disable a lamp's config entry before using the CLI, the lamp
server or the diagnostics on it, and stop the lamp server before Home Assistant connects.

A lamp in range, whose Bluetooth name starts with `GVH601E`, appears under Settings > Devices & services for
confirmation. It can also be added there with Add integration > Govee H601E. One config entry is one lamp; the entry
title is the advertised name.

### Entities

Each lamp has three entities:

- `light`: on/off, brightness, RGB, color temperature 2700-6500 K, transitions, and an effect list of the library
  scenes.
- `select` Zone: `center`, `ring` or `both`. Sends the zone frame, which also turns the lamp on.
- `select` Speed: `slow`, `medium` or `fast`.

### Behavior

What the lamp does not report:

- The lamp cannot be read for its zone or RGB. Home Assistant shows the last value sent. After a restart, Zone and Speed
  are restored, and RGB is unknown until a color is sent. Zone is unknown until it is set or an effect is played; Speed
  starts at `medium`.
- Whole-lamp commands change the zone as the lamp does: a color or brightness change leaves the zone alone, a
  color temperature keeps `both` and `center` but turns `ring` into `center`, and a scene drives `both`. The Zone
  select follows that rule. One known gap: after `ring` and a temperature, the lamp's next color lights both zones
  while the select shows `center`.
- The Speed select holds the speed an effect starts with when the scene supports speed. If the lamp is on and plays
  such a scene, changing the select also replays that scene at the new speed; otherwise nothing is sent. The choice is
  kept even if the replay fails.

Transitions and command speed:

- `transition` works on `light.turn_on` and `light.turn_off`, for brightness, RGB and color temperature. The lamp has no
  known fade command, so Home Assistant sends the steps, at most 28 frames per second and lamp. Brightness moves in
  steps of equal ratio, which look even; the lamp only takes whole percents, so the lowest few are visible steps.
  Between a white and a color, the white is approximated. From a scene or an unknown color, the new color appears at
  once and only the brightness fades. A scene starts without a transition; only its brightness fades.
- At the first command after connecting, Home Assistant asks the Bluetooth adapter or proxy for a short connection
  interval, so that the steps of a fade arrive evenly. An ESPHome proxy whose firmware is too old for this logs a
  warning.
- The service call returns when the fade starts, and the light shows the end state at once.
- A new command cuts a running fade short and continues from where the lamp is. What the new command does not name still
  goes to the value the fade was heading for.
- After a fade to off, the lamp itself is left at 1 % brightness. Home Assistant restores the earlier brightness when it
  turns the lamp on; turned on by the app or a remote, the lamp comes on at 1 %.
- From off, the lamp is powered on before it is dimmed, so it could show its old brightness for an instant. No flash was
  seen in fades from off with an earlier version.
- Color, temperature, brightness and power of one call are sent back to back and read back afterwards. A newer command
  does not wait for that read-back or for a poll; a call overtaken this way succeeds without being confirmed.
- An effect or a zone change always runs to its end. A command that arrives meanwhile follows it.
- A held button may send steps faster than the Bluetooth link takes them. The light shows each step's target at once, so
  the next step adds to it; steps the link has no time for are skipped, and the last one always arrives. This also holds
  for automations in `restart` mode, which cancel the call before.

Polling and reconnecting:

- The state is polled every 30 s while connected. A request waits up to 8 s for the lamp's reply and a handshake step up
  to 15 s, because a reply through a WiFi proxy can be held up for several seconds.
- A state poll with an unanswered read is repeated once. A command the lamp leaves unanswered is not repeated: it fails,
  but the link and the entities stay available. Three unanswered commands or polls in a row replace the link.
- After a Bluetooth disconnect the entities become unavailable, and the lamp reconnects with a backoff of 5 s to 60 s.
  When no adapter or proxy hears the lamp, its next advertisement ends the wait at once; after a failed connect to a
  lamp that is still listed, the wait runs out. The first failed connect of an outage is logged as a warning, the
  retries after it at debug level.
- When Home Assistant stops, it disconnects the lamps.

## Command line

### Requirements

The command line requires Python 3.14 (the only version tested), and `bleak` and `pycryptodome` (declared in
`pyproject.toml`). Anything that connects to a lamp needs a Bluetooth adapter and a running BlueZ.

### Dev shell

Development happens in a VM without a Bluetooth adapter, where only the offline tests run. Python and uv come from the
dev shell in `flake.nix`, which direnv loads on entering this directory (`direnv allow` once). Loading it also creates
the `.venv` with `uv sync` against `uv.lock`, and `mise test` runs the offline suite.

### Usage

Run from this directory:

    .venv/bin/python -m govee_h601e TARGETS COMMAND [ARGS ...]

`TARGETS` is `all` (scan for every `GVH601E` in range; finding none is an error), or a comma-separated list of
lamp names and/or device addresses. With a lamp server running (below), `all` means the lamps the server holds and
nothing is scanned. The target comes first:

    .venv/bin/python -m govee_h601e L2,L3 scene Cherry blossoms --speed 1

### Lamp server

Reaching a lamp over BlueZ is slow. Measured on one machine with an adapter: about 2-9 s to connect a lamp that is alone, about 21 s for each
further lamp while others stay connected, and about 10 s to disconnect one. Four lamps take about 80 s per command
that way. The lamp server connects once and keeps every lamp's session open:

    .venv/bin/python -m govee_h601e.server [TARGETS]

`TARGETS` names the lamps to hold (lamp names and/or addresses); by default it is every lamp in the lamp file. The
server connects them one after another, which takes about 70 s for four lamps, and prints `listening on PATH` and one
line per lamp. Stop it with Ctrl-C or SIGTERM; it then disconnects all lamps (about 10 s).

While it runs, the control CLI hands each command to it automatically and prints the same `ok` / `FAIL` lines. A
command on held lamps then takes the time of the command itself (four scene uploads in 6.6 s). If a command names a
lamp the server does not hold, the whole command is rejected. A lamp whose link dropped is reconnected by the next
command that needs it, and the command that found the link dead fails. Without a server, the CLI connects directly.

The server owns its lamps, and a lamp allows one connection, so stop it before running anything that connects
directly, such as the diagnostics or `tests/hw_round_t.py`. The socket is `$XDG_RUNTIME_DIR/govee-h601e.sock`
(when that variable is an absolute path) or `~/.cache/govee-h601e/govee-h601e.sock`. The socket
and its directory are private to the user, and the CLI refuses a server that runs as another user.

### Lamp file

Lamp names are not in the package. They come from a TOML file that you keep yourself:

    $XDG_CONFIG_HOME/govee-h601e/lights.toml    (used when XDG_CONFIG_HOME is an absolute path)
    ~/.config/govee-h601e/lights.toml           (otherwise)

It maps each name to a device address, under a `[lights]` table:

```toml
[lights]
L1 = "AA:00:00:00:00:01"
L2 = "AA:00:00:00:00:02"
L3 = "AA:00:00:00:00:03"
L4 = "AA:00:00:00:00:04"
```

Names are case-insensitive. Without a lamp file, only device addresses work as targets, and `--help` says that
none are configured. A malformed file is reported as a failure before any lamp is contacted.

To find the addresses, run `.venv/bin/python -m govee_h601e.diag all gatt`. It lists the lamps in range and sends no
command.

### Commands

| Command | Arguments | Effect |
| --- | --- | --- |
| `on`, `off` | | power |
| `bright` | `PCT` (0..100) | brightness |
| `temp` | `K` (2700..6500) | white color temperature, rounded to 100 K |
| `color` | `R G B` (0..255) | color on the whole lamp |
| `ring` | `R G B` | color on the ring zone |
| `center` | `R G B` | color on the center zone |
| `zone` | `CENTER RING` (each 0 or 1) | switch the zones on or off; both 0 is power off |
| `scene` | `NAME... [--speed 0..2]` | library scene by name, case-insensitive, spaces allowed; speed 0 slow, 1 medium, 2 fast |
| `anim breathe`, `anim chase` | `R G B SECS PERIOD` | software ring animation in one color |
| `anim rainbow` | `SECS PERIOD` | software rainbow that rotates around the ring |
| `scenes` | | list the bundled scenes; needs no target and does not connect |

`--speed` for scenes works only where `scenes` lists `speed`. The scene library ships inside the package, at
`govee_h601e/data/scenes.json`.

For `anim`, `SECS` is how long it runs and `PERIOD` the seconds per cycle; both may be fractions. The center is set to
black.

Only `on`, `scene` and `zone` (except `0 0`) send power on. Use `on` first for the others.

Each lamp prints one line: `ok L1`, or `FAIL L1: reason`. A failure that concerns no single lamp prints `FAIL: reason`.
A scan with `all` first prints the lamps it found. The exit code is 0 if every lamp is ok, 1 after any failure, 2 for an
invalid command line, and 130 after Ctrl-C.

`ok` means that, after the command, the lamp's reply to a read-back showed the commanded state. What is read back
depends on the command, and `PROTOCOL.md` ("Confirmation") lists it per command, including the commands whose
result is not shown by any read. Briefly:

- power, brightness, temperature, color and scene: the lamp reports the value (or, for color, the color mode).
- zone: power only. The lamp does not report its zone state, so a zone command is confirmed only as power on
  or off.
- the software animations: the lamp reports color mode; the effect itself is checked by eye.

`ok` does not mean that a frame was echoed.

Add `-v` or `--verbose` before or after the command for debug detail, including the traceback of any
unexpected error.

Examples:

    .venv/bin/python -m govee_h601e all on
    .venv/bin/python -m govee_h601e L1,L4 color 255 0 0
    .venv/bin/python -m govee_h601e L2 zone 1 0
    .venv/bin/python -m govee_h601e L3 scene Wave --speed 2
    .venv/bin/python -m govee_h601e L4 anim chase 0 0 255 12 2
    .venv/bin/python -m govee_h601e L4 anim rainbow 12 4
    .venv/bin/python -m govee_h601e scenes

Use `--help` after the target for any command, for example `... L1 scene --help`.

### Diagnostics

Not part of the control CLI:

    .venv/bin/python -m govee_h601e.diag TARGETS SUBCOMMAND [ARGS ...]

| Subcommand | Effect |
| --- | --- |
| `ident R G B` | power on, one solid color on every segment |
| `segtest` | each ring segment in its own color |
| `zonetest CR CG CB RR RG RB` | reset the zones, then center color and ring color |
| `zonecycle` | visual cycle through the zone combinations, 6 s each |
| `zones A B C` | one raw zone frame with flags A B C (each 0 or 1); does not turn the lamp on; `ok` means only that the lamp answered |
| `center-then-ring K R G B` | center temperature K, then ring color (two frames) |
| `ring-then-center K R G B` | ring temperature K, then center color (two frames) |
| `gatt` | list GATT services and characteristics; sends no command |

Every subcommand reports `ok` or `FAIL` per lamp, as the control CLI does.

## Tests

Offline, no Bluetooth:

    .venv/bin/python -m unittest discover -s tests -v

The offline tests never read your lamp file and never reach an adapter: every lamp is a fake.

The HA tests use fake lamps and a pytest configuration at the repository root. They need their own environment, a
CPython 3.14 venv that is git-ignored (`.venv-ha/`), with Home Assistant and the test plugin:

    python3.14 -m venv .venv-ha
    .venv-ha/bin/python -m pip install pytest-homeassistant-custom-component
    .venv-ha/bin/python -m pip install -c .venv-ha/lib/python3.14/site-packages/homeassistant/package_constraints.txt \
        habluetooth bleak pycryptodome aiousbwatcher serialx
    .venv-ha/bin/python -m pytest tests_ha -q

Hardware integration round T. It reads the lamp file, needs exactly four lamps in it, and exits 1 if a checked
step fails:

    .venv/bin/python tests/hw_round_t.py

Round T checks each step by read-back: power, brightness, scene, color, temperature and the two-frame sequence.
Zone states are checked as power only. Lines marked `VISUAL` are not checked by any
read: for those, compare the lamps by eye.

## Layout

`custom_components/govee_h601e/` is a native Home Assistant integration. The package lives inside it, as
`custom_components/govee_h601e/core/`; the top-level `govee_h601e` is a relative symlink to that folder, so the CLI,
the server and the tests import it unchanged. The integration folder holds only real files, so HACS and plain copies
install it whole. Home Assistant 2026.10.4 was tested on Python 3.14. Older releases may lack APIs the integration
uses (`probatio`, `bluetooth.async_register_advertisement_callback`).

`govee_h601e/` is layered, and each module imports only modules in a strictly lower layer:

    errors, values
      protocol, config, speed, wire
        frames, session, arguments, client
          scenes, connector
            programs, pool
              looks, runner, commands
                console
                  cli, diag, server

`pyproject.toml` declares the package, its dependencies and the console scripts `govee-h601e` (`govee_h601e.cli:main`)
and `govee-h601e-server` (`govee_h601e.server:main`).

## License

MIT, see `LICENSE`. This does not cover the scene library, `custom_components/govee_h601e/core/data/scenes.json`: it is
Govee's data, and no terms for its reuse were found.
