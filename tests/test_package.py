"""Packaging: pyproject metadata, the console script, and bundled data. No install is needed."""

import importlib
import importlib.metadata
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

import support
from govee_h601e.scenes import bundled_library


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split(".")[:3])


class Project(unittest.TestCase):
    def setUp(self) -> None:
        self.project = tomllib.loads((support.ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    def test_dependencies_are_bounded_and_the_installed_versions_meet_the_bounds(self) -> None:
        declared = {}
        for requirement in self.project["dependencies"]:
            name, _, bound = requirement.partition(">=")
            declared[name] = bound
        self.assertEqual(set(declared), {"bleak", "pycryptodome"})
        for name, bound in declared.items():
            installed = importlib.metadata.version(name)
            self.assertGreaterEqual(_version(installed), _version(bound), name)

    def test_console_script_points_at_a_callable(self) -> None:
        target = self.project["scripts"]["govee-h601e"]
        module_name, _, attribute = target.partition(":")
        self.assertTrue(callable(getattr(importlib.import_module(module_name), attribute)))

    def test_scene_library_ships_inside_the_package(self) -> None:
        self.assertTrue((support.ROOT / "govee_h601e" / "data" / "scenes.json").is_file())


class Vendoring(unittest.TestCase):
    def test_the_bundled_library_loads_when_the_package_is_imported_under_another_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(
                support.ROOT / "govee_h601e", Path(tmp) / "vendored_h601e", ignore=shutil.ignore_patterns("__pycache__")
            )
            code = (
                "import sys; sys.modules['govee_h601e'] = None; sys.path.insert(0, sys.argv[1]);"
                " from vendored_h601e.scenes import bundled_library; print(len(bundled_library()))"
            )
            result = subprocess.run(
                [sys.executable, "-c", code, tmp], capture_output=True, text=True, timeout=120, check=False
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(int(result.stdout), len(bundled_library()))



if __name__ == "__main__":
    unittest.main()
