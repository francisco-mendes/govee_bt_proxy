"""parse_command: a command line becomes a ControlCommand, and a bad one is a CommandError instead of ending the process."""

import contextlib
import io
import unittest

import support  # noqa: F401
from support import L1, L2, TABLE
from govee_h601e.commands import parse_command
from govee_h601e.config import ScanAll
from govee_h601e.errors import CommandError


class Parsing(unittest.TestCase):
    def test_targets_come_with_the_command(self) -> None:
        command = parse_command(["l1,L2", "on", "-v"], TABLE)
        self.assertEqual(command.targets, (L1, L2))

    def test_all_stays_a_scan_request_for_the_caller_to_resolve(self) -> None:
        self.assertEqual(parse_command(["all", "off"], TABLE).targets, ScanAll())

    def test_bad_commands_raise_without_printing_or_exiting(self) -> None:
        bad = (["L1"], ["L9", "on"], ["L1", "bright", "200"], ["L1", "color", "1", "2"], ["L1", "scene", "No such scene"])
        for arguments in bad:
            with self.subTest(arguments=arguments):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(CommandError):
                    parse_command(arguments, TABLE)
                self.assertEqual(err.getvalue(), "")

    def test_the_error_names_the_problem(self) -> None:
        with self.assertRaisesRegex(CommandError, "L9"):
            parse_command(["L9", "on"], TABLE)

    def test_help_is_not_printed_to_the_server_output(self) -> None:
        # argparse prints -h to stdout; parse_command runs in the lamp server, which must not print it.
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaisesRegex(CommandError, "control CLI"):
            parse_command(["-h"], TABLE)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
