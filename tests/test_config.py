"""Lamp file: parsing and validation, the XDG location, and how names and addresses resolve. Offline; every file
is a temporary one, so the user's own configuration is never read."""

import tempfile
import unittest
from pathlib import Path

from support import readme_lamp_file
from govee_h601e.config import (
    Light,
    LampTable,
    config_path,
    light_for_address,
    load_lamp_table,
    parse_lamp_table,
    resolve_light,
)
from govee_h601e.errors import ConfigError

TWO_LAMPS = '[lights]\nL1 = "0C:4E:A0:E1:68:4E"\nkitchen = "a8:46:74:2a:90:3e"\n'


class Parsing(unittest.TestCase):
    def test_names_and_addresses_are_read_in_file_order(self) -> None:
        table = parse_lamp_table(TWO_LAMPS)
        self.assertEqual(table.names, ("L1", "kitchen"))
        self.assertEqual(table.lights[1], Light("kitchen", "A8:46:74:2A:90:3E"))

    def test_the_readme_example_is_a_valid_table_of_four_lamps(self) -> None:
        table = parse_lamp_table(readme_lamp_file())
        self.assertEqual(table.names, ("L1", "L2", "L3", "L4"))
        self.assertEqual(len({light.address for light in table.lights}), 4)

    def test_an_empty_file_names_no_lamps(self) -> None:
        self.assertEqual(parse_lamp_table(""), LampTable())

    def test_invalid_toml_is_a_config_error(self) -> None:
        with self.assertRaisesRegex(ConfigError, "not valid TOML"):
            parse_lamp_table("[lights\nL1 = ")

    def test_a_bad_address_names_the_lamp(self) -> None:
        for bad in ('"0C:4E:A0:E1:68"', '"not-an-address"', "5"):
            with self.subTest(value=bad), self.assertRaisesRegex(ConfigError, "^lamp L1: "):
                parse_lamp_table(f"[lights]\nL1 = {bad}\n")

    def test_duplicate_names_and_addresses_are_refused(self) -> None:
        with self.assertRaisesRegex(ConfigError, "lamp name L1 is listed twice"):
            parse_lamp_table('[lights]\nL1 = "0C:4E:A0:E1:68:4E"\nl1 = "A8:46:74:2A:90:3E"\n')
        with self.assertRaisesRegex(ConfigError, "device address 0C:4E:A0:E1:68:4E is listed twice"):
            parse_lamp_table('[lights]\nL1 = "0C:4E:A0:E1:68:4E"\nL2 = "0c:4e:a0:e1:68:4e"\n')

    def test_unknown_sections_are_refused(self) -> None:
        with self.assertRaisesRegex(ConfigError, "unknown section extra"):
            parse_lamp_table('[extra]\nx = 1\n[lights]\n')

    def test_lights_must_be_a_table(self) -> None:
        with self.assertRaisesRegex(ConfigError, "must be a table"):
            parse_lamp_table("lights = 5\n")

    def test_names_the_command_line_cannot_select_are_refused(self) -> None:
        for name in ('" L1"', '"L,2"', '"all"', '"SCENES"', '"0C:4E:A0:E1:68:4E"'):
            with self.subTest(name=name), self.assertRaisesRegex(ConfigError, "^lamp name "):
                parse_lamp_table(f'[lights]\n{name} = "A8:46:74:2A:90:3E"\n')


class Location(unittest.TestCase):
    def test_xdg_config_home_is_used_when_absolute(self) -> None:
        self.assertEqual(
            config_path({"XDG_CONFIG_HOME": "/tmp/cfg"}),
            Path("/tmp/cfg/govee-h601e/lights.toml"),
        )

    def test_a_relative_xdg_config_home_is_ignored(self) -> None:
        self.assertEqual(
            config_path({"XDG_CONFIG_HOME": "relative/dir"}),
            Path.home() / ".config" / "govee-h601e" / "lights.toml",
        )

    def test_without_xdg_the_home_config_directory_is_used(self) -> None:
        self.assertEqual(config_path({}), Path.home() / ".config" / "govee-h601e" / "lights.toml")


class Loading(unittest.TestCase):
    def test_a_missing_file_names_no_lamps(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(load_lamp_table(Path(directory) / "absent.toml"), LampTable())

    def test_a_file_is_read_and_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lights.toml"
            path.write_text(TWO_LAMPS, encoding="utf-8")
            self.assertEqual(load_lamp_table(path).names, ("L1", "kitchen"))

    def test_a_file_that_is_not_utf8_is_a_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lights.toml"
            path.write_bytes(b"\xff\xfe[lights]\n")
            with self.assertRaisesRegex(ConfigError, "cannot read the lamp file"):
                load_lamp_table(path)


class Resolution(unittest.TestCase):
    def setUp(self) -> None:
        self.table = parse_lamp_table(TWO_LAMPS)

    def test_names_resolve_in_any_case(self) -> None:
        self.assertEqual(resolve_light("l1", self.table), self.table.lights[0])
        self.assertEqual(resolve_light("KITCHEN", self.table), self.table.lights[1])

    def test_a_known_address_is_named_from_the_table(self) -> None:
        self.assertEqual(resolve_light("a8:46:74:2a:90:3e", self.table).name, "kitchen")
        self.assertEqual(light_for_address("0c:4e:a0:e1:68:4e", self.table).name, "L1")

    def test_an_unknown_address_is_named_by_itself(self) -> None:
        self.assertEqual(light_for_address("de:ad:be:ef:00:01", self.table), Light("DE:AD:BE:EF:00:01", "DE:AD:BE:EF:00:01"))

    def test_an_unknown_name_lists_the_configured_names(self) -> None:
        with self.assertRaisesRegex(ValueError, "lamp names in the lamp file are L1, kitchen"):
            resolve_light("L9", self.table)

    def test_with_no_lamp_file_only_addresses_resolve(self) -> None:
        with self.assertRaisesRegex(ValueError, "none configured"):
            resolve_light("L1", LampTable())
        self.assertEqual(resolve_light("0C:4E:A0:E1:68:4E", LampTable()).name, "0C:4E:A0:E1:68:4E")

    def test_malformed_tokens_are_refused(self) -> None:
        for token in ("L", "", "lamp", "0C:4E:A0:E1:68"):
            with self.subTest(token=token), self.assertRaisesRegex(ValueError, "unknown lamp"):
                resolve_light(token, self.table)


if __name__ == "__main__":
    unittest.main()
