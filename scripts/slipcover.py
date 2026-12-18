#!/usr/bin/env python3
"""slipcover.py — embed folder cover art into audio files missing it (launcher).

DEPRECATED since lattice-music 6.7.0: the implementation lives in the package
as `lattice --embedArt` (dry-run by default there; this launcher keeps the
script's apply-by-default so aliases and cron don't change). The scripts/
directory retires once the aliases and cron that hit the launchers are
migrated (no named version); use `lattice --embedArt [ROOT] --apply`.

The tool's behavior is unchanged: folders with a cover image get it embedded
into the audio files that lack embedded art; --fetch queries the iTunes
Search API for folders with no art at all and writes cover.jpg first.
--report lists the bare folders, through the package's --missingArt surface.
"""

import argparse
import os
import sys

__version__ = "1.2.0"


def _import_lattice():
    try:
        from lattice.modes import artwork
    except ImportError as e:
        print(
            f"error: could not import lattice ({e}).\n"
            "Install it (pip install -e . / pipx install .) or run with "
            "PYTHONPATH=src.",
            file=sys.stderr,
        )
        sys.exit(2)
    return artwork


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Embed folder cover art into audio files missing it."
    )
    parser.add_argument("directory", help="Path to the library or album directory")
    parser.add_argument(
        "--report",
        action="store_true",
        help="Report directories completely missing both folder and embedded art",
    )
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="Fetch missing covers from iTunes API and save as cover.jpg",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview the changes per file; write nothing",
    )
    parser.add_argument(
        "--log",
        dest="log_path",
        default=None,
        help="Append a timestamped record of each change to this file",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip the confirmation prompt on a real run",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    args = parser.parse_args()

    print(
        "[deprecated] scripts/slipcover.py is deprecated since lattice 6.7.0; "
        "use `lattice --embedArt` instead (dry-run by default there, --apply "
        "to write). The scripts/ directory retires once aliases and cron are "
        "migrated (no named version).",
        file=sys.stderr,
    )

    artwork = _import_lattice()
    target = os.path.abspath(args.directory)
    if not os.path.isdir(target):
        print(f"[!] Directory not found: {target}", file=sys.stderr)
        return 1

    if args.report:
        # The bare-folder list is --missingArt's no-art-at-all section; the
        # launcher keeps the flag as a thin pointer at that surface.
        print(
            "[deprecated] --report is `lattice --missingArt` now; showing "
            "that report on stdout:\n",
            file=sys.stderr,
        )
        artwork.run_missing_art(target, "-")
        return 0

    return artwork.run_embed_art(
        target,
        dry_run=args.dry_run,
        fetch=args.fetch,
        log_path=args.log_path,
        assume_yes=args.yes,
        quiet=False,
    )


if __name__ == "__main__":
    sys.exit(main())
