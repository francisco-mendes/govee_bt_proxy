# Govee H601E for Home Assistant

A Home Assistant integration that controls Govee H601E ceiling lights over Bluetooth, without the cloud. The lamps
connect through a Bluetooth adapter of the Home Assistant machine or through ESPHome Bluetooth proxies.

**This project is vibecoded:** AI agents wrote the code, tests and docs, directed by a human who tests on real lamps.

1.0.0-r1 works on four real lamps through ESPHome proxies. The Zone and Speed selects, effects, and reconnecting after a
dropped connection have no recorded test on real lamps of their own.

## Installation

HACS requires Home Assistant 2026.10.0 or later. Only 2026.10.4 has been tested.

- **HACS:** add `https://github.com/francisco-mendes/govee_bt_proxy` as a custom repository of type Integration and
  download Govee H601E.
- **By hand:** copy `custom_components/govee_h601e` from this repository to `/config/custom_components/`.

Then restart Home Assistant.

## Setup

A lamp in range appears under Settings > Devices & services for confirmation. You can also add it there with
Add integration > Govee H601E. Each lamp is an entry of its own, named after its Bluetooth name (`GVH601E...`).

A lamp accepts one connection, and Home Assistant keeps it open. Nothing else can control the lamp over Bluetooth
meanwhile; disable the lamp's entry to free it.

Each lamp takes one connection slot of the adapter or proxy it connects through. ESPHome proxies have three slots by
default, so a single proxy for four lamps must be configured with at least four.

## Entities

Each lamp has three:

- **Light:** on/off, brightness, RGB color, color temperature (2700-6500 K), transitions, and Govee's scenes as effects.
- **Zone** (select): `center`, `ring` or `both`. Choosing one also turns the lamp on.
- **Speed** (select): `slow`, `medium` or `fast`, for the effects that support it. If such an effect is playing, it
  restarts at the new speed. Otherwise the choice applies to the next one.

## Behavior

- **Zone and RGB cannot be read from the lamp.** Home Assistant shows the last value it sent, so it misses changes made
  elsewhere. After a restart it restores Zone; RGB is unknown until you set a color. A new lamp shows no zone until you
  choose one or play an effect.
- **Other commands can change the zone.** An effect lights both zones, and a color temperature turns `ring` into
  `center`. The Zone select follows. One gap: after `ring` and then a color temperature, the next color lights both
  zones while the select still shows `center`.
- **Fades are sent as small steps.** The lamp takes whole percents only, so the steps are visible, most of all at low
  brightness. Effects start without a transition; only their brightness fades.
- **After a fade to off, the lamp itself stays at 1 %.** Home Assistant restores the earlier brightness when it turns
  the lamp on. Turned on by the app or a remote, the lamp comes on at 1 %.
- **A new command cuts a running fade short** and continues from there. Effects and zone changes always finish first.
- **An overtaken command succeeds unconfirmed.** Commands are normally read back from the lamp. If a newer one arrives
  first, the earlier call succeeds without that check. A call with a transition succeeds as soon as the fade starts.
- Changes made elsewhere to power, brightness, color temperature or effect show up within about 30 seconds.

## Troubleshooting

- **A lamp is not found or does not connect.** Check that nothing else is connected to it, that it is in range, and that
  the adapter or proxy has a free slot.
- **A lamp is unavailable.** Home Assistant retries by itself, waiting 5 to 60 seconds between attempts. The first
  failed connection is logged as a warning, later ones only at debug level.
- **Commands fail with "no reply".** The lamp did not answer within 8 seconds, for example because the proxy's WiFi is
  weak. The command is not repeated. After three unanswered commands or state polls in a row the integration reconnects.
- **Fades arrive in clumps.** The integration asks for a faster Bluetooth connection, which old ESPHome firmware does
  not support; it logs a warning. Update the proxy.

For more detail, enable debug logging on the integration's page.

## Development

`uv sync` creates the environment in `.venv`, and `uv run pytest` runs the tests against simulated lamps.
[PROTOCOL.md](PROTOCOL.md) describes the Bluetooth protocol, [todo.md](todo.md) lists the open items.

## License

Copyright (c) 2026 Francisco Mendes. Licensed under the EUPL, version 1.2, see [LICENSE](LICENSE). Version 1.0.0-r1 was
released under the MIT license.

- The multi-packet upload is ported from `Beshelmek/govee_ble_lights` and stays under
  [its MIT license](custom_components/govee_h601e/LICENSE.MIT).
- The scene data in `custom_components/govee_h601e/core/data/scenes.json` is not covered: it is Govee's, and no terms
  for its reuse were found.
