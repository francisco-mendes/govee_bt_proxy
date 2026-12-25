"""The lamps the user names, and how command-line targets resolve to lamps. Pure: no Bluetooth.

The package ships no device addresses. A user names their lamps in a TOML file:

    $XDG_CONFIG_HOME/govee-h601e/lights.toml      (default: ~/.config/govee-h601e/lights.toml)

    [lights]
    L1 = "AA:00:00:00:00:01"
    L2 = "AA:00:00:00:00:02"

A missing file names no lamps; device addresses on the command line still work. A file that exists but cannot
be read or is not a valid lamp table raises ConfigError. Imports nothing above `errors`.
"""

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .errors import ConfigError

CONFIG_DIR_NAME = "govee-h601e"
CONFIG_FILE_NAME = "lights.toml"
_ADDRESS = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}")
RESERVED_NAMES = frozenset({"all", "scenes"})


@dataclass(frozen=True)
class Light:
    """A lamp to address: the name the user gave it and its device address (upper case)."""

    name: str
    address: str


@dataclass(frozen=True)
class ScanAll:
    """Every lamp that advertises in range."""


Targets = ScanAll | tuple[Light, ...]


@dataclass(frozen=True)
class LampTable:
    """The named lamps, in the order the file lists them. Empty when the file is absent."""

    lights: tuple[Light, ...] = ()

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(light.name for light in self.lights)

    def named(self, name: str) -> Light | None:
        """The lamp with this name, ignoring case, or None."""
        wanted = name.upper()
        for light in self.lights:
            if light.name.upper() == wanted:
                return light
        return None


def is_device_address(text: str) -> bool:
    return _ADDRESS.fullmatch(text) is not None


def parse_lamp_table(text: str) -> LampTable:
    """The lamp table in TOML text. Raises ConfigError for bad syntax, a bad address, or a duplicate name or address."""
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"lamp file is not valid TOML: {exc}") from exc
    unknown = sorted(set(document) - {"lights"})
    if unknown:
        raise ConfigError(f"lamp file: unknown section {', '.join(unknown)}; the only section is [lights]")
    entries = document.get("lights", {})
    if not isinstance(entries, dict):
        raise ConfigError("lamp file: [lights] must be a table of NAME = \"ADDRESS\" entries")
    lights: list[Light] = []
    for name, address in entries.items():
        _check_name(name)
        if not isinstance(address, str) or not is_device_address(address):
            raise ConfigError(f"lamp {name}: {address!r} is not a device address such as AA:00:00:00:00:01")
        lights.append(Light(name, address.upper()))
    _reject_duplicates([light.name.upper() for light in lights], "lamp name")
    _reject_duplicates([light.address for light in lights], "device address")
    return LampTable(tuple(lights))


def _reject_duplicates(values: list[str], what: str) -> None:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise ConfigError(f"lamp file: {what} {value} is listed twice")
        seen.add(value)


def _check_name(name: str) -> None:
    """Refuse a name no target can select. A target list is split at commas and its parts stripped, so a name with a
    comma or edge whitespace never matches. `all` and `scenes` are read as command-line words before any lamp name.
    A name that is a device address would win the lookup of that address, whatever lamp the address belongs to."""
    if not name or name != name.strip() or "," in name:
        raise ConfigError(f"lamp name {name!r} must not be empty, start or end with a space, or contain a comma")
    if name.lower() in RESERVED_NAMES:
        raise ConfigError(f"lamp name {name!r} is reserved: the command line reads it as a word of its own")
    if is_device_address(name):
        raise ConfigError(f"lamp name {name!r} looks like a device address; name the lamp, not its address")


def config_path(environ: Mapping[str, str] | None = None) -> Path:
    """The lamp file's location. A relative XDG_CONFIG_HOME is ignored, as the XDG specification requires."""
    env = os.environ if environ is None else environ
    base = env.get("XDG_CONFIG_HOME", "")
    root = Path(base) if base and os.path.isabs(base) else Path.home() / ".config"
    return root / CONFIG_DIR_NAME / CONFIG_FILE_NAME


def socket_path(environ: Mapping[str, str] | None = None) -> Path:
    """Where the lamp server listens: in XDG_RUNTIME_DIR when it is an absolute path, otherwise in a directory of its
    own in the user's home, where no other user can create it first. The directory is not created here: the lamp server
    creates it when it is missing and checks it before listening."""
    env = os.environ if environ is None else environ
    runtime = env.get("XDG_RUNTIME_DIR", "")
    if runtime and os.path.isabs(runtime):
        return Path(runtime) / f"{CONFIG_DIR_NAME}.sock"
    return Path.home() / ".cache" / CONFIG_DIR_NAME / f"{CONFIG_DIR_NAME}.sock"


def load_lamp_table(path: Path | None = None) -> LampTable:
    """The lamp table at `path`, or at config_path() when omitted. A missing file is an empty table."""
    location = config_path() if path is None else path
    try:
        text = location.read_text(encoding="utf-8")
    except FileNotFoundError:
        return LampTable()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read the lamp file {location}: {exc}") from exc
    return parse_lamp_table(text)


def light_for_address(address: str, table: LampTable) -> Light:
    """The named lamp for a known address, otherwise the address itself as the name."""
    upper = address.upper()
    for light in table.lights:
        if light.address == upper:
            return light
    return Light(upper, upper)


def resolve_light(token: str, table: LampTable) -> Light:
    """A lamp name from the table (any case) or a device address. Anything else is an error."""
    named = table.named(token)
    if named is not None:
        return named
    if is_device_address(token):
        return light_for_address(token, table)
    known = ", ".join(table.names) or "none configured"
    raise ValueError(f"unknown lamp {token!r}: lamp names in the lamp file are {known}; or use a device address")
