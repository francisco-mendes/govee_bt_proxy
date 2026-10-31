"""Architecture: the layering, the confinement of third-party imports, and the purity of the lower layers.

Checks parse each module's syntax tree; no text is searched.
"""

import ast
import subprocess
import sys
import unittest


import support

PACKAGE = support.ROOT / "govee_h601e"

# Each module may import only package modules of a strictly lower layer.
LAYER = {
    "errors": 0,
    "values": 0,
    "protocol": 1,
    "frames": 2,
    "speed": 2,
    "scenes": 3,
    "session": 4,
    "programs": 5,
    "runner": 6,
    "cli": 7,
    "diag": 8,
}
PURE_LAYERS = ("errors", "values", "protocol", "frames", "speed", "scenes")
THIRD_PARTY_OWNERS = {"bleak": "session", "Crypto": "protocol"}
# Only these modules may touch the wire format. Programs, runner, CLI and diagnostics compose frames.
WIRE_CONSUMERS = {"protocol", "frames", "scenes", "session"}
# Modules that deal with the command line or output must never wait on the transport themselves.
NO_TIMING_MODULES = ("cli", "diag", "runner")


def _tree(module: str) -> ast.Module:
    return ast.parse((PACKAGE / f"{module}.py").read_text(encoding="utf-8"))


def imports_of(module: str) -> tuple[set[str], set[str]]:
    """(package modules imported, top-level third-party or stdlib modules imported) for `module`."""
    internal: set[str] = set()
    external: set[str] = set()
    for node in ast.walk(_tree(module)):
        if isinstance(node, ast.ImportFrom):
            if node.level == 1:
                if node.module:
                    internal.add(node.module.split(".")[0])
                else:
                    internal.update(alias.name for alias in node.names)
            elif node.module:
                external.add(node.module.split(".")[0])
        elif isinstance(node, ast.Import):
            external.update(alias.name.split(".")[0] for alias in node.names)
    return internal, external


def _calls_named(module: str, name: str) -> list[int]:
    lines = []
    for node in ast.walk(_tree(module)):
        if isinstance(node, ast.Call):
            func = node.func
            if (isinstance(func, ast.Name) and func.id == name) or (
                isinstance(func, ast.Attribute) and func.attr == name
            ):
                lines.append(node.lineno)
    return lines


class Layering(unittest.TestCase):
    def test_every_module_has_a_layer(self) -> None:
        on_disk = {path.stem for path in PACKAGE.glob("*.py")} - {"__init__", "__main__"}
        self.assertEqual(on_disk, set(LAYER))

    def test_imports_point_only_downwards(self) -> None:
        for module, layer in LAYER.items():
            internal, _ = imports_of(module)
            for target in internal:
                self.assertIn(target, LAYER, f"{module} imports unknown module {target}")
                self.assertLess(
                    LAYER[target], layer, f"{module} (layer {layer}) imports {target} (layer {LAYER[target]})"
                )

    def test_session_depends_only_on_errors_and_protocol(self) -> None:
        internal, _ = imports_of("session")
        self.assertLessEqual(internal, {"errors", "protocol"})

    def test_only_wire_layers_import_the_protocol(self) -> None:
        for module in LAYER:
            if module == "protocol":
                continue
            internal, _ = imports_of(module)
            self.assertEqual("protocol" in internal, module in WIRE_CONSUMERS, module)

    def test_user_facing_layers_do_not_import_the_session_directly(self) -> None:
        internal, _ = imports_of("cli")
        self.assertNotIn("session", internal)


class ThirdParty(unittest.TestCase):
    def test_third_party_imports_are_confined_to_their_owner(self) -> None:
        stdlib = set(sys.stdlib_module_names)
        for module in LAYER:
            _, external = imports_of(module)
            third_party = external - stdlib
            allowed = {name for name, owner in THIRD_PARTY_OWNERS.items() if owner == module}
            self.assertLessEqual(third_party, allowed, f"{module} imports {third_party - allowed}")

    def test_pure_layers_do_not_load_bleak_at_runtime(self) -> None:
        for module in PURE_LAYERS:
            probe = f"import sys, govee_h601e.{module}; sys.exit(1 if 'bleak' in sys.modules else 0)"
            done = subprocess.run([sys.executable, "-c", probe], cwd=support.ROOT, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, f"importing {module} loaded bleak: {done.stderr}")


class Purity(unittest.TestCase):
    def test_no_timing_calls_outside_the_transport_and_programs(self) -> None:
        for module in NO_TIMING_MODULES:
            self.assertEqual(_calls_named(module, "sleep"), [], module)

    def test_no_module_level_mutable_literals(self) -> None:
        for module in LAYER:
            for node in _tree(module).body:
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(
                    getattr(node, "value", None), (ast.List, ast.Dict, ast.Set)
                ):
                    self.fail(f"{module}: module-level mutable literal at line {node.lineno}")

    def test_no_module_level_locks_or_loops(self) -> None:
        for module in LAYER:
            for node in _tree(module).body:
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                    self.fail(f"{module}: import-time call at line {node.lineno}")
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                    func = node.value.func
                    if isinstance(func, ast.Attribute) and func.attr == "Lock":
                        self.fail(f"{module}: module-level lock at line {node.lineno}")

    def test_protocol_names_carry_no_domain_words(self) -> None:
        domain = ("scene", "zone", "color", "color", "brightness", "power", "segment")
        names: set[str] = set()
        for node in ast.walk(_tree("protocol")):
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.arg):
                names.add(node.arg)
        for name in names:
            for word in domain:
                self.assertNotIn(word, name.lower(), f"protocol identifier {name!r} names a domain concept")


if __name__ == "__main__":
    unittest.main()
