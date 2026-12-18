import runpy
import sys
import unittest
from unittest.mock import patch


class ModuleEntrypointTests(unittest.TestCase):
    def test_frozen_resource_tracker_receives_the_inherited_fd(self):
        from subprocess import _args_from_interpreter_flags

        argv = [
            "lattice",
            *_args_from_interpreter_flags(),
            "-c",
            "from multiprocessing.resource_tracker import main;main(42)",
        ]
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "argv", argv),
            patch("multiprocessing.resource_tracker.main") as tracker,
            patch("lattice.cli.main") as cli,
            self.assertRaises(SystemExit) as result,
        ):
            runpy.run_module("lattice.__main__", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        tracker.assert_called_once_with(42)
        cli.assert_not_called()

    def test_frozen_worker_uses_freeze_support(self):
        argv = ["lattice", "--multiprocessing-fork", "pipe_handle=42"]
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "argv", argv),
            patch(
                "multiprocessing.freeze_support", side_effect=SystemExit(0)
            ) as freeze,
            patch("lattice.cli.main") as cli,
            self.assertRaises(SystemExit) as result,
        ):
            runpy.run_module("lattice.__main__", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        freeze.assert_called_once_with()
        cli.assert_not_called()

    def test_normal_entrypoint_passes_options_to_cli(self):
        # The entrypoint delegates the terminal reset to cli.main (v6.8.9:
        # the installed console script never ran __main__.py, so its guard
        # there left `lattice` without one; main owns it now).
        for frozen in (False, True):
            with (
                self.subTest(frozen=frozen),
                patch.object(sys, "frozen", frozen, create=True),
                patch.object(sys, "argv", ["lattice", "--stats", "--unknown-option"]),
                patch("multiprocessing.freeze_support") as freeze,
                patch("lattice.cli.main", return_value=2) as cli,
                self.assertRaises(SystemExit) as result,
            ):
                runpy.run_module("lattice.__main__", run_name="__main__")
            self.assertEqual(result.exception.code, 2)
            freeze.assert_not_called()
            cli.assert_called_once_with()

    def test_main_owns_the_terminal_reset(self):
        from lattice import cli

        with patch.object(cli, "_reset_terminal") as reset:
            rc = cli.main(["--help"])
        self.assertEqual(rc, 0)
        reset.assert_called_once_with()
