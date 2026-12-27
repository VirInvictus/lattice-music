#!/usr/bin/env python3
"""flac2opus.py - Convert FLAC files to Opus (launcher).

DEPRECATED since lattice-music 6.7.0: the implementation lives in the package
as `lattice --flac2opus` (dry-run by default there; this launcher keeps the
script's apply-by-default so aliases and cron don't change). The scripts/
directory retires once the aliases and cron that hit the launchers are
migrated (no named version); use `lattice --flac2opus [ROOT] --apply`.

The tool's behavior includes the 6.6.2 and 6.12.1 safety hardening: a
pre-existing same-stem .opus is never overwritten or deleted, every
conversion stages to a unique exclusive same-directory temp file, verifies
post-save duration, metadata coverage, and an independent ffmpeg decode pass,
fsyncs and hashes the candidate, publishes with an atomic no-clobber commit,
re-verifies the source FLAC's exact byte digest before retirement, and never
copies the FLAC's own REPLAYGAIN_* stamps onto the Opus output.
"""

import argparse
import os
import sys

__version__ = "1.1.0"


def _import_lattice():
    try:
        from lattice.modes import transcode
    except ImportError as e:
        print(
            f"error: could not import lattice ({e}).\n"
            "Install it (pip install -e . / pipx install .) or run with "
            "PYTHONPATH=src.",
            file=sys.stderr,
        )
        sys.exit(2)
    return transcode


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Convert FLAC files to Opus, verifying metadata and quality, then delete the FLAC."
    )
    parser.add_argument("directory", help="Path to the library or album directory")
    parser.add_argument(
        "--bitrate",
        type=int,
        default=128,
        help="Opus bitrate in kbps (default: 128)",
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
        "[deprecated] scripts/flac2opus.py is deprecated since lattice 6.7.0; "
        "use `lattice --flac2opus` instead (dry-run by default there, --apply "
        "to convert). The scripts/ directory retires once aliases and cron "
        "are migrated (no named version).",
        file=sys.stderr,
    )

    transcode = _import_lattice()
    target = os.path.abspath(args.directory)
    if not os.path.isdir(target):
        print(f"[!] Directory not found: {target}", file=sys.stderr)
        return 1

    return transcode.run_flac2opus(
        target,
        dry_run=args.dry_run,
        bitrate=args.bitrate,
        log_path=args.log_path,
        assume_yes=args.yes,
        quiet=False,
    )


if __name__ == "__main__":
    sys.exit(main())
