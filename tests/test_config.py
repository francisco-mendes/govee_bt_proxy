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
    socket_path,
)
from govee_h601e.errors import ConfigError

TWO_LAMPS = '[lights]\nL1 = "AA:00:00:00:00:01"\nkitchen = "aa:00:00:00:00:02"\n'


class Parsing(unittest.TestCase):
    def test_names_and_addresses_are_read_in_file_order(self) -> None:
        table = parse_lamp_table(TWO_LAMPS)
        self.assertEqual(table.names, ("L1", "kitchen"))
        self.assertEqual(table.lights[1], Light("kitchen", "AA:00:00:00:00:02"))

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
        for bad in ('"AA:00:00:00:00"', '"not-an-address"', "5"):
            with self.subTest(value=bad), self.assertRaisesRegex(ConfigError, "^lamp L1: "):
                parse_lamp_table(f"[lights]\nL1 = {bad}\n")

    def test_duplicate_names_and_addresses_are_refused(self) -> None:
        with self.assertRaisesRegex(ConfigError, "lamp name L1 is listed twice"):
            parse_lamp_table('[lights]\nL1 = "AA:00:00:00:00:01"\nl1 = "AA:00:00:00:00:02"\n')
        with self.assertRaisesRegex(ConfigError, "device address AA:00:00:00:00:01 is listed twice"):
            parse_lamp_table('[lights]\nL1 = "AA:00:00:00:00:01"\nL2 = "aa:00:00:00:00:01"\n')

    def test_unknown_sections_are_refused(self) -> None:
        with self.assertRaisesRegex(ConfigError, "unknown section extra"):
            parse_lamp_table('[extra]\nx = 1\n[lights]\n')

    def test_lights_must_be_a_table(self) -> None:
        with self.assertRaisesRegex(ConfigError, "must be a table"):
            parse_lamp_table("lights = 5\n")

    def test_names_the_command_line_cannot_select_are_refused(self) -> None:
        for name in ('" L1"', '"L,2"', '"all"', '"SCENES"', '"AA:00:00:00:00:01"'):
            with self.subTest(name=name), self.assertRaisesRegex(ConfigError, "^lamp name "):
                parse_lamp_table(f'[lights]\n{name} = "AA:00:00:00:00:02"\n')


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

    def test_the_socket_is_in_an_absolute_xdg_runtime_dir(self) -> None:
        self.assertEqual(socket_path({"XDG_RUNTIME_DIR": "/run/user/1"}), Path("/run/user/1/govee-h601e.sock"))

    def test_without_a_usable_xdg_runtime_dir_the_socket_is_in_the_home_directory(self) -> None:
        want = Path.home() / ".cache" / "govee-h601e" / "govee-h601e.sock"
        for environ in ({}, {"XDG_RUNTIME_DIR": ""}, {"XDG_RUNTIME_DIR": "relative/dir"}):
            with self.subTest(environ=environ):
                self.assertEqual(socket_path(environ), want)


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
        self.assertEqual(resolve_light("aa:00:00:00:00:02", self.table).name, "kitchen")
        self.assertEqual(light_for_address("aa:00:00:00:00:01", self.table).name, "L1")

    def test_an_unknown_address_is_named_by_itself(self) -> None:
        self.assertEqual(light_for_address("de:ad:be:ef:00:01", self.table), Light("DE:AD:BE:EF:00:01", "DE:AD:BE:EF:00:01"))

    def test_an_unknown_name_lists_the_configured_names(self) -> None:
        with self.assertRaisesRegex(ValueError, "lamp names in the lamp file are L1, kitchen"):
            resolve_light("L9", self.table)

    def test_with_no_lamp_file_only_addresses_resolve(self) -> None:
        with self.assertRaisesRegex(ValueError, "none configured"):
            resolve_light("L1", LampTable())
        self.assertEqual(resolve_light("AA:00:00:00:00:01", LampTable()).name, "AA:00:00:00:00:01")

    def test_malformed_tokens_are_refused(self) -> None:
        for token in ("L", "", "lamp", "AA:00:00:00:00"):
            with self.subTest(token=token), self.assertRaisesRegex(ValueError, "unknown lamp"):
                resolve_light(token, self.table)


if __name__ == "__main__":
    unittest.main()
