import multiprocessing
import re
import sys
from subprocess import _args_from_interpreter_flags


def _frozen_resource_tracker(argv: list[str]) -> bool:
    if len(argv) < 3 or argv[-2] != "-c":
        return False
    if argv[1:-2] != _args_from_interpreter_flags():
        return False
    command = re.fullmatch(
        r"from multiprocessing\.resource_tracker import main;main\(([0-9]{1,10})\)",
        argv[-1],
    )
    if command is None:
        return False

    from multiprocessing import resource_tracker

    resource_tracker.main(int(command[1]))
    return True


if __name__ == "__main__":
    if getattr(sys, "frozen", False):
        if _frozen_resource_tracker(sys.argv):
            sys.exit(0)
        # The PyInstaller hook also handles interpreter helper code. Give it
        # only worker arguments so it never sees a command to evaluate.
        if sys.argv[1:2] == ["--multiprocessing-fork"] and "-c" not in sys.argv[2:]:
            multiprocessing.freeze_support()

    from lattice.cli import main
    from lattice.utils import _reset_terminal

    try:
        sys.exit(main())
    finally:
        _reset_terminal()
