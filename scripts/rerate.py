#!/usr/bin/env python3
"""rerate.py — reconcile DeaDBeeF MP3 star ratings with foobar2000 (launcher).

DEPRECATED since lattice-music 6.7.0: the implementation lives in the package
as `lattice --rerate` (dry-run by default there; this launcher keeps the
script's apply-by-default so aliases and cron don't change). The scripts/
directory retires once the aliases and cron that hit the launchers are
migrated (no named version); use `lattice --rerate [ROOT] --apply`.

The tool's behavior is unchanged: the fixed, measured REMAP (127 -> 64,
254 -> 196, the bytes both players read identically) is MP3/POPM-only,
idempotent, and leaves foobar's canonical bytes and MusicBee's alone. The
remap keys on the byte value alone (no POPM email filter), which is safe in
a DeaDBeeF/foobar-only library; check the preview for unexpected emails
before applying on a library tagged by other software.
"""

import argparse
import os
import sys

__version__ = "1.2.0"


def _import_lattice():
    try:
        from lattice.modes import stripratings
    except ImportError as e:
        print(
            f"error: could not import lattice ({e}).\n"
            "Install it (pip install -e . / pipx install .) or run with "
            "PYTHONPATH=src.",
            file=sys.stderr,
        )
        sys.exit(2)
    return stripratings


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Reconcile DeaDBeeF MP3 POPM ratings with foobar2000.",
        epilog="Default log: <directory>/rerate.log",
    )
    parser.add_argument("directory", help="Music library root")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview the byte changes per file; write nothing",
    )
    parser.add_argument(
        "--log",
        dest="log_path",
        default=None,
        help="Override log file path (default: <directory>/rerate.log)",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    args = parser.parse_args()

    print(
        "[deprecated] scripts/rerate.py is deprecated since lattice 6.7.0; "
        "use `lattice --rerate` instead (dry-run by default there, --apply "
        "to rewrite). The scripts/ directory retires once aliases and cron "
        "are migrated (no named version).",
        file=sys.stderr,
    )

    stripratings = _import_lattice()
    root = args.directory
    if not os.path.isdir(root):
        print(f"[!] Directory not found: {root}", file=sys.stderr)
        return 1

    return stripratings.run_rerate(
        root,
        dry_run=args.dry_run,
        log_path=args.log_path,
        quiet=False,
    )


if __name__ == "__main__":
    sys.exit(main())
