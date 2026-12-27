import argparse
import os
import sqlite3
import sys
from pathlib import Path

from lattice import help as lattice_help
from lattice.config import VERSION, get_layout
from lattice.utils import _reset_terminal
from lattice.modes.apestrip import run_apestrip
from lattice.modes.artwork import (
    run_art_mismatch_audit,
    run_art_quality_audit,
    run_embed_art,
    run_extract_art,
    run_missing_art,
)
from lattice.modes.audit import (
    run_album_consistency,
    run_audio_dupes,
    run_bitrate_audit,
    run_duplicates,
    run_health,
    run_health_score,
    run_junk_frame_audit,
    run_replaygain_audit,
    run_stray_audit,
    run_tag_audit,
    run_verify_replaygain,
)
from lattice.modes.clean import run_clean
from lattice.modes.foldermap import revert as revert_genremap
from lattice.modes.foldermap import run_genremap
from lattice.modes.genretidy import run_genre_tidy_apply, run_genre_tidy_build
from lattice.modes.ingest import run_ingest
from lattice.modes.integrity import (
    run_flac_mode,
    run_mp3_mode,
    run_opus_mode,
    run_wav_mode,
    run_wma_mode,
)
from lattice.modes.library import (
    diff_snapshot,
    write_ai_library,
    write_ai_wings,
    write_all_wings,
    write_export_db,
    write_music_library_tree,
    write_snapshot,
)
from lattice.modes.lyrics import run_lyrics
from lattice.modes.playlists import (
    RuleError,
    compile_where,
    generate_playlist,
    run_check_playlists,
)
from lattice.modes.preservation import run_manifest, run_verify_manifest
from lattice.modes.replaygain import run_replaygain
from lattice.modes.retag import run_retag
from lattice.modes.stats import run_stats
from lattice.modes.stripratings import run_rerate, run_stripratings
from lattice.modes.transcode import run_flac2opus
from lattice.tui import interactive_menu

# Mode-flag dests that accept --where: the scanner-driven exports, the
# tag-reading audits, and the album-granular write targeting. Anything not
# listed refuses --with an explicit error, so a new mode opts in by adding its
# dispatch here, never by silently ignoring the rule.
_WHERE_MODES = frozenset(
    {
        "library",
        "ai_library",
        "all_wings",
        "ai_wings",
        "export_db",
        "stats",
        "auditTags",
        "audit_albums",
        "auditBitrate",
        "auditReplayGain",
        "health_score",
        "duplicates",
        "genre_tidy_build",
        "genre_tidy_apply",
        "genre_map",
        "replaygain",
        "flac2opus",
        "manifest",
        "verify_manifest",
    }
)

# Mode-flag dests that accept --json: the tag-reading audits, --stats, and the
# write modes (JSON run summary). Everything else refuses, like --where.
_JSON_MODES = frozenset(
    {
        "ingest",
        "health",
        "stats",
        "auditTags",
        "audit_albums",
        "auditBitrate",
        "auditReplayGain",
        "health_score",
        "duplicates",
        "verify_manifest",
        "clean",
        "apestrip",
        "stripratings",
        "replaygain",
        "retag",
        "genre_tidy_apply",
        "genre_map",
        "embed_art",
        "flac2opus",
        "rerate",
    }
)

# The audits whose findings can gate --fail-on-findings.
_FAIL_MODES = frozenset(
    {
        "auditTags",
        "audit_albums",
        "auditBitrate",
        "auditReplayGain",
        "health_score",
        "duplicates",
        "verify_manifest",
    }
)


class _Parser(argparse.ArgumentParser):
    # format_help renders the registry index; main() intercepts -h/--help
    # before parse_args, so argparse's flat listing is never what a user
    # sees. Help text lives in lattice/help.py, not on these arguments.
    def format_help(self) -> str:
        from lattice import help as lattice_help

        return lattice_help.render_index()


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(
        prog="lattice",
        description="Filesystem-first music library toolkit: trees, integrity, "
        "audits, content-hash duplicate detection, health score, write modes",
        usage="lattice MODE [ROOT] [options]  (lattice --help for the index)",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--library", action="store_true")
    group.add_argument("--ai-library", dest="ai_library", action="store_true")
    group.add_argument("--all-wings", dest="all_wings", action="store_true")
    group.add_argument("--ai-wings", dest="ai_wings", action="store_true")
    group.add_argument("--testFLAC", action="store_true")
    group.add_argument("--testMP3", action="store_true")
    group.add_argument("--testOpus", action="store_true")
    group.add_argument("--testWAV", action="store_true")
    group.add_argument("--testWMA", action="store_true")
    group.add_argument("--extractArt", action="store_true")
    group.add_argument("--missingArt", action="store_true")
    group.add_argument("--auditArtQuality", action="store_true")
    group.add_argument(
        "--auditArtMismatch", dest="audit_art_mismatch", action="store_true"
    )
    group.add_argument("--duplicates", action="store_true")
    group.add_argument(
        "--auditAudioDupes", dest="audit_audio_dupes", action="store_true"
    )
    group.add_argument("--auditTags", action="store_true")
    group.add_argument(
        "--auditJunkFrames", dest="audit_junk_frames", action="store_true"
    )
    group.add_argument("--auditAlbums", dest="audit_albums", action="store_true")
    group.add_argument("--auditBitrate", action="store_true")
    group.add_argument("--auditReplayGain", action="store_true")
    group.add_argument(
        "--verifyReplayGain", dest="verify_replaygain", action="store_true"
    )
    group.add_argument("--auditStrays", dest="audit_strays", action="store_true")
    group.add_argument("--healthScore", dest="health_score", action="store_true")
    group.add_argument("--health", action="store_true")
    group.add_argument("--playlist", action="store_true")
    group.add_argument("--checkPlaylists", dest="check_playlists", action="store_true")
    group.add_argument("--stats", action="store_true")
    group.add_argument("--snapshot", action="store_true")
    group.add_argument("--diff", dest="diff_snapshot", metavar="SNAPSHOT", default=None)
    group.add_argument("--manifest", action="store_true")
    group.add_argument(
        "--verifyManifest", dest="verify_manifest", metavar="MANIFEST", default=None
    )
    group.add_argument("--exportDb", dest="export_db", action="store_true")
    group.add_argument("--clean", action="store_true")
    group.add_argument("--apestrip", action="store_true")
    group.add_argument("--stripRatings", dest="stripratings", action="store_true")
    group.add_argument("--embedArt", dest="embed_art", action="store_true")
    group.add_argument("--flac2opus", dest="flac2opus", action="store_true")
    group.add_argument("--rerate", action="store_true")
    group.add_argument("--lyrics", action="store_true")
    group.add_argument("--replayGain", dest="replaygain", action="store_true")
    group.add_argument("--retag", action="store_true")
    group.add_argument(
        "--genreTidy-build", dest="genre_tidy_build", action="store_true"
    )
    group.add_argument(
        "--genreTidy-apply", dest="genre_tidy_apply", action="store_true"
    )
    group.add_argument("--ingest", action="store_true")
    group.add_argument("--genreMap", dest="genre_map", action="store_true")

    p.add_argument("--root", action="append", default=None, metavar="DIR")
    p.add_argument("pos_root", nargs="?", default=None)
    p.add_argument("retag_genres", nargs="*", default=[])
    p.add_argument("--output", default=None)
    p.add_argument("--rule", default="")
    p.add_argument("--where", default=None, metavar="EXPR")
    p.add_argument("--layout", default=None)
    p.add_argument("--min-art-res", type=int, default=500)
    p.add_argument("--min-bitrate", type=int, default=192)
    p.add_argument(
        "--target-lufs", dest="target_lufs", type=float, default=None, metavar="N"
    )
    p.add_argument("--tolerance", type=float, default=0.5)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--threads", type=int, default=1)
    p.add_argument("--skip-tagged", action="store_true")
    p.add_argument("--fetch", action="store_true")
    p.add_argument("--bitrate", type=int, default=128, metavar="KBPS")
    p.add_argument("--keep-flac", dest="keep_flac", action="store_true")
    p.add_argument("--dest", default=None, metavar="DIR")
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--prefer", choices=["flac", "ffmpeg"], default="flac")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--fail-on-findings", dest="fail_on_findings", action="store_true")
    p.add_argument("--genres", action="store_true")
    p.add_argument("--paths", action="store_true")
    p.add_argument("--dry-run", dest="dry_run", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--normalize-names", action="store_true")
    p.add_argument("--normalize-filenames", action="store_true")
    p.add_argument("--normalize-tags", action="store_true")
    p.add_argument("--all", dest="clean_all", action="store_true")
    p.add_argument("--keep-metadata", action="store_true")
    p.add_argument("--repair-malformed", action="store_true")
    p.add_argument("--strip-junk", action="store_true")
    p.add_argument("--map", dest="map_path", default=None, metavar="FILE")
    p.add_argument("--baseline", metavar="SNAPSHOT", default=None)
    p.add_argument("--revert", metavar="MANIFEST", default=None)
    p.add_argument("--only-genre", action="append", metavar="GENRE")
    p.add_argument("--staging", default=None, metavar="DIR")
    p.add_argument("--refile-mismatched", action="store_true")
    p.add_argument("--allow-new-genre", action="store_true")
    p.add_argument("--lyrics-force", action="store_true")
    p.add_argument("--lyrics-sleep", type=float, default=0.5)
    p.add_argument("--resume", action="store_true")
    p.add_argument(
        "--only-errors",
        dest="only_errors",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    p.add_argument("--ffmpeg", default=None)
    p.add_argument("--include-extras", dest="include_extras", action="store_true")
    p.add_argument("--decode-pcm", dest="decode_pcm", action="store_true")
    p.add_argument("--replica", default=None, metavar="MANIFEST")
    p.add_argument("--verbose", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    """The public entry (console script and `python -m lattice`): dispatch
    plus the two contract guards. A user-input error that escapes a mode
    becomes one clean stderr line (never a traceback, the AGENTS.md surface
    contract), and the terminal state is always restored; the console
    script never went through __main__.py's reset before v6.8.9."""
    try:
        return _dispatch(argv)
    except (ValueError, OSError, sqlite3.OperationalError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    finally:
        _reset_terminal()


def _refuse_unsupported_flags(args: argparse.Namespace) -> int | None:
    """The applicability net (issue #48, Option A): a mode-specific flag
    passed to a mode that does not accept it is a usage error with one clean
    stderr line, not a silent no-op (a typo'd --rule on --stats or --output
    on --clean must not look like it did something). help.py's registry is
    the single source of truth: a mode's own options plus its shared set are
    what its dispatch reads, and tests/test_help.py pins that registry
    against the parser. A flag only counts when its value differs from the
    parser default (explicitly passed)."""
    mode_entry = next(
        (m for m in lattice_help.MODES if getattr(args, m.dest, None)), None
    )
    if mode_entry is None:
        return None
    allowed = {o.dest for o in mode_entry.own}
    allowed |= {lattice_help.SHARED[s].dest for s in mode_entry.shared}
    # The mode's own flag dest, every positional (positionals are not
    # flags; the extras check further down owns the retag-genres message),
    # and argparse's bookkeeping dests.
    allowed |= {mode_entry.dest, "retag_genres", "pos_root", "help", "version", "root"}
    defaults = vars(build_parser().parse_args([]))
    unsupported = sorted(
        k
        for k, v in vars(args).items()
        if k in defaults and defaults[k] != v and k not in allowed
    )
    if not unsupported:
        return None
    flags = ", ".join(f"--{k.replace('_', '-')}" for k in unsupported)
    print(
        f"error: {mode_entry.flag} does not accept {flags}; "
        'see "lattice help ' + mode_entry.dest + '" for its options',
        file=sys.stderr,
    )
    return 2


def _dispatch(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if len(argv) == 0:
        return interactive_menu()

    # The help surface is intercepted before argparse: the index and the
    # per-mode pages render from the registry in lattice/help.py, their only
    # home. `lattice help MODE` and `MODE --help` land here; bare -h/--help
    # prints the index (exit 0, argparse's own convention).
    if argv[0].lower() == "help":
        if len(argv) == 1:
            print(lattice_help.render_index())
            return 0
        rest = argv[1:]
        if all(a in ("-h", "--help") for a in rest):
            # `lattice help --help` asks for help about help: the index is
            # the answer, not an unknown-topic refusal.
            print(lattice_help.render_index())
            return 0
        if "--json" in rest:
            # the machine surface: the whole registry as JSON, never colored
            if len(rest) == 1:
                print(lattice_help.help_json())
                return 0
            print(
                "error: --json renders the whole machine index; "
                "it does not combine with a topic",
                file=sys.stderr,
            )
            return 2
        dest = lattice_help.resolve_topic(argv[1])
        if dest is None:
            print(
                f'error: unknown help topic "{argv[1]}"; '
                '"lattice --help" lists the modes',
                file=sys.stderr,
            )
            return 2
        print(lattice_help.render_mode(dest))
        return 0
    if "-h" in argv or "--help" in argv:
        h = "-h" if "-h" in argv else "--help"
        hi = argv.index(h)
        dest = lattice_help.single_mode_dest(argv)
        if dest is None and hi + 1 < len(argv) and not argv[hi + 1].startswith("-"):
            # `--help MODE` is a per-mode form too: the token after the help
            # flag is a topic candidate, and a non-topic word is a typo worth
            # surfacing rather than silently printing the index
            candidate = argv[hi + 1]
            dest = lattice_help.resolve_topic(candidate)
            if dest is None:
                print(
                    f'error: unknown help topic "{candidate}"; '
                    '"lattice --help" lists the modes',
                    file=sys.stderr,
                )
                return 2
        if dest is not None:
            print(lattice_help.render_mode(dest))
        else:
            print(lattice_help.render_index())
        return 0

    try:
        args = build_parser().parse_args(argv)
        refused = _refuse_unsupported_flags(args)
        if refused is not None:
            return refused

        # The trailing positionals exist for --retag (DIR GENRE [GENRE...]);
        # every other mode must not silently swallow them.
        if args.retag_genres and not args.retag:
            print(
                "error: extra arguments are only valid with --retag "
                "(--retag DIR GENRE [GENRE...])",
                file=sys.stderr,
            )
            return 2

        # --json / --fail-on-findings are opt-in machine shapes with the same
        # explicit-support discipline as --where: a mode not listed refuses
        # rather than silently ignoring the flag.
        if args.json and not any(getattr(args, d) for d in _JSON_MODES):
            print(
                "error: --json does not apply to this mode",
                file=sys.stderr,
            )
            return 2
        if args.fail_on_findings and not any(getattr(args, d) for d in _FAIL_MODES):
            print(
                "error: --fail-on-findings applies to the audit modes only",
                file=sys.stderr,
            )
            return 2

        # --where scopes the tag-reading modes only; a rule handed to a mode
        # that never reads tags (or whose targeting is not tag-based) is a
        # caller mistake, refused rather than silently ignored.
        where_pred = None
        if args.where is not None:
            chosen = [dest for dest in _WHERE_MODES if getattr(args, dest)]
            if not chosen:
                print(
                    "error: --where does not scope this mode (it never reads "
                    "the tags the rule evaluates, or its targeting is not "
                    "tag-based)",
                    file=sys.stderr,
                )
                return 2
            if not args.where.strip():
                # Presence, not truthiness: a lost shell variable must not
                # silently widen a scoped maintenance run to match-all.
                print(
                    "error: blank --where rule (omit --where for an "
                    "unrestricted selection)",
                    file=sys.stderr,
                )
                return 2
        # The predicate compiles after the roots and layout resolve below:
        # its layout fallback needs both, and --retag (which dispatches
        # before a root walk) never carries --where.

        # Resolve the path-extraction layout: an explicit --layout wins,
        # otherwise fall back to the configured/default layout. (The mode flags
        # are a single argparse mutually-exclusive group, so picking more than
        # one mode is already rejected at parse time.)
        if args.layout is None:
            args.layout = get_layout()

        # --retag is the one dir-scoped write mode: its positional is a single
        # album directory, not a root walk. It dispatches before the root
        # resolution so a bare `--retag` can never fall into the config-root
        # / first-run prompt path, and --root (let alone a repeated one) is a
        # caller mistake rather than an input.
        if args.retag:
            if args.root:
                print(
                    "error: --retag takes one directory positional "
                    "(--retag DIR GENRE [GENRE...]), not --root",
                    file=sys.stderr,
                )
                return 2
            if args.pos_root is None:
                print(
                    "error: --retag needs a directory: --retag DIR GENRE [GENRE...]",
                    file=sys.stderr,
                )
                return 2
            if args.strip_junk and args.retag_genres:
                print(
                    "error: --strip-junk takes no genre arguments",
                    file=sys.stderr,
                )
                return 2
            if not args.strip_junk and not args.retag_genres:
                print(
                    "error: --retag needs one or more genres (or --strip-junk)",
                    file=sys.stderr,
                )
                return 2
            target_dir = os.path.abspath(os.path.expanduser(args.pos_root))
            if not os.path.isdir(target_dir):
                print(
                    f"error: library root does not exist: {target_dir}",
                    file=sys.stderr,
                )
                return 2
            return run_retag(
                target_dir,
                args.retag_genres,
                dry_run=args.dry_run or not args.apply,
                strip_junk=args.strip_junk,
                log_path=os.path.join(target_dir, "retag.log"),
                quiet=args.quiet,
                json_mode=args.json,
            )

        if args.verify_manifest is not None and args.replica is not None:
            if not args.verify_manifest.strip():
                print("error: blank --verifyManifest path", file=sys.stderr)
                return 2
            if not args.replica.strip():
                print("error: blank --replica manifest path", file=sys.stderr)
                return 2
            if args.where is not None:
                print(
                    "error: --where cannot scope a --replica manifest comparison",
                    file=sys.stderr,
                )
                return 2
            if args.include_extras or args.decode_pcm or args.ffmpeg:
                print(
                    "error: --include-extras, --decode-pcm, and --ffmpeg do not "
                    "apply with --replica (it compares already-built manifests)",
                    file=sys.stderr,
                )
                return 2
            return run_verify_manifest(
                None,
                args.verify_manifest,
                args.output,
                replica_path=args.replica,
                layout=args.layout,
                verbose=args.verbose,
                quiet=args.quiet,
                json_mode=args.json,
                fail_on_findings=args.fail_on_findings,
            )

        # Every named root (positional + each --root) is scanned together;
        # de-dupe so the same path passed twice isn't walked twice.
        raw_roots = list(args.root or [])
        if args.pos_root is not None:
            raw_roots.append(args.pos_root)

        if raw_roots:
            seen: set[str] = set()
            root: list[str] = []
            for r in raw_roots:
                ar = os.path.abspath(os.path.expanduser(r))
                if ar not in seen:
                    seen.add(ar)
                    root.append(ar)
            # A root that does not exist is a usage error, not an empty
            # library: exit 0 with "No audio files found" made a typo'd root
            # read as a confident empty report, and --fail-on-findings gave
            # it a false green. (Configured roots keep the lenient isdir
            # filter below: a stale entry there is skipped, never fatal.)
            missing = [r for r in root if not os.path.isdir(r)]
            if missing:
                print(
                    "error: library root does not exist: " + ", ".join(missing),
                    file=sys.stderr,
                )
                return 2
        else:
            from lattice.config import get_library_roots, set_library_root

            # isdir, not exists: a root that is now a plain file would "scan"
            # zero files silently. The TUI already validates with isdir.
            config_roots = [r for r in get_library_roots() if r and os.path.isdir(r)]
            if config_roots:
                root = config_roots
            elif sys.stdin.isatty():
                print("First run: No library root configured.")
                while True:
                    raw_input_root = input(
                        "Enter path to your music library (or press Enter for current directory): "
                    ).strip()
                    if not raw_input_root:
                        root = [os.path.abspath(".")]
                        break
                    single = os.path.abspath(os.path.expanduser(raw_input_root))
                    if os.path.isdir(single):
                        set_library_root(single)
                        print(f"Library root saved to {single}")
                        root = [single]
                        break
                    # A typo must not be persisted into config.json: the
                    # next run would silently scan nothing.
                    print(
                        f"'{raw_input_root}' is not a directory; try again or press Enter for the current directory."
                    )
            else:
                root = [os.path.abspath(".")]

        # Compile the --where predicate now that roots and layout are known:
        # its layout fallback derives missing tags from each track's path
        # relative to its containing root.
        if args.where is not None:
            try:
                where_pred = compile_where(args.where, layout=args.layout, roots=root)
            except RuleError as e:
                print(f"error: invalid --where rule: {e}", file=sys.stderr)
                return 2
        where = where_pred

        if args.library:
            output = args.output
            write_music_library_tree(
                root,
                output,
                layout=args.layout,
                quiet=args.quiet,
                show_genre=args.genres,
                where=where,
            )
            return 0

        if args.ai_library:
            output = args.output
            write_ai_library(
                root, output, layout=args.layout, quiet=args.quiet, where=where
            )
            return 0

        if args.all_wings:
            outdir = args.output or "wings"
            return write_all_wings(
                root,
                outdir,
                layout=args.layout,
                quiet=args.quiet,
                show_genre=args.genres,
                show_paths=args.paths,
                where=where,
            )

        if args.ai_wings:
            outdir = args.output or "wings_ai"
            return write_ai_wings(
                root, outdir, layout=args.layout, quiet=args.quiet, where=where
            )

        if args.testFLAC:
            output = args.output
            return run_flac_mode(
                root,
                output,
                args.workers,
                args.prefer,
                ffmpeg=args.ffmpeg,
                resume=args.resume,
                quiet=args.quiet,
            )

        if args.testMP3:
            output = args.output
            return run_mp3_mode(
                root,
                output,
                args.workers,
                args.ffmpeg,
                only_errors=args.only_errors,
                verbose=args.verbose,
                quiet=args.quiet,
                resume=args.resume,
            )

        if args.testOpus:
            output = args.output
            return run_opus_mode(
                root,
                output,
                args.workers,
                args.ffmpeg,
                only_errors=args.only_errors,
                verbose=args.verbose,
                quiet=args.quiet,
                resume=args.resume,
            )

        if args.testWAV:
            output = args.output
            return run_wav_mode(
                root,
                output,
                args.workers,
                args.ffmpeg,
                only_errors=args.only_errors,
                verbose=args.verbose,
                quiet=args.quiet,
                resume=args.resume,
            )

        if args.testWMA:
            output = args.output
            return run_wma_mode(
                root,
                output,
                args.workers,
                args.ffmpeg,
                only_errors=args.only_errors,
                verbose=args.verbose,
                quiet=args.quiet,
                resume=args.resume,
            )

        if args.extractArt:
            return run_extract_art(root, quiet=args.quiet, dry_run=args.dry_run)

        if args.missingArt:
            output = args.output
            return run_missing_art(root, output, quiet=args.quiet)

        if args.auditArtQuality:
            output = args.output
            return run_art_quality_audit(
                root, output, args.min_art_res, quiet=args.quiet
            )

        if args.audit_art_mismatch:
            output = args.output
            return run_art_mismatch_audit(
                root, output, verbose=args.verbose, quiet=args.quiet
            )

        if args.duplicates:
            output = args.output
            return run_duplicates(
                root,
                output,
                quiet=args.quiet,
                where=where,
                json_mode=args.json,
                fail_on_findings=args.fail_on_findings,
            )

        if args.audit_audio_dupes:
            output = args.output
            return run_audio_dupes(root, output, quiet=args.quiet)

        if args.auditTags:
            output = args.output
            return run_tag_audit(
                root,
                output,
                quiet=args.quiet,
                where=where,
                json_mode=args.json,
                fail_on_findings=args.fail_on_findings,
            )

        if args.audit_albums:
            output = args.output
            return run_album_consistency(
                root,
                output,
                verbose=args.verbose,
                quiet=args.quiet,
                where=where,
                json_mode=args.json,
                fail_on_findings=args.fail_on_findings,
            )

        if args.audit_junk_frames:
            output = args.output
            return run_junk_frame_audit(
                root, output, verbose=args.verbose, quiet=args.quiet
            )

        if args.auditBitrate:
            output = args.output
            return run_bitrate_audit(
                root,
                output,
                args.min_bitrate,
                quiet=args.quiet,
                where=where,
                json_mode=args.json,
                fail_on_findings=args.fail_on_findings,
            )

        if args.auditReplayGain:
            output = args.output
            return run_replaygain_audit(
                root,
                output,
                verbose=args.verbose,
                quiet=args.quiet,
                where=where,
                json_mode=args.json,
                fail_on_findings=args.fail_on_findings,
            )

        if args.verify_replaygain:
            output = args.output
            return run_verify_replaygain(
                root,
                output,
                # None (no --target-lufs) means the standard -18 reference.
                target_lufs=-18.0 if args.target_lufs is None else args.target_lufs,
                tolerance=args.tolerance,
                verbose=args.verbose,
                quiet=args.quiet,
            )

        if args.audit_strays:
            output = args.output
            return run_stray_audit(root, output, layout=args.layout, quiet=args.quiet)

        if args.health:
            output = args.output
            return run_health(
                root,
                output,
                layout=args.layout,
                min_kbps=args.min_bitrate,
                min_res=args.min_art_res,
                quiet=args.quiet,
                json_mode=args.json,
            )

        if args.health_score:
            output = args.output
            return run_health_score(
                root,
                output,
                min_kbps=args.min_bitrate,
                min_res=args.min_art_res,
                verbose=args.verbose,
                quiet=args.quiet,
                where=where,
                json_mode=args.json,
                fail_on_findings=args.fail_on_findings,
            )

        if args.playlist:
            output = args.output
            return generate_playlist(
                root, output, args.rule, layout=args.layout, quiet=args.quiet
            )

        if args.check_playlists:
            output = args.output
            return run_check_playlists(
                root, output, verbose=args.verbose, quiet=args.quiet
            )

        if args.stats:
            run_stats(
                root,
                args.output,
                layout=args.layout,
                quiet=args.quiet,
                where=where,
                json_mode=args.json,
            )
            return 0

        if args.snapshot:
            output = args.output
            return write_snapshot(root, output, quiet=args.quiet)

        if args.diff_snapshot is not None:
            # Same presence rule as --where and --revert: a lost shell
            # variable (`--diff "$SNAP"` with SNAP unset) must refuse, not
            # fall through to the help index on stdout.
            if not args.diff_snapshot.strip():
                print("error: blank --diff snapshot path", file=sys.stderr)
                return 2
            output = args.output
            return diff_snapshot(root, args.diff_snapshot, output, quiet=args.quiet)

        if args.manifest:
            return run_manifest(
                root,
                args.output,
                layout=args.layout,
                where=where,
                where_expr=args.where,
                include_extras=args.include_extras,
                decode_pcm=args.decode_pcm,
                ffmpeg=args.ffmpeg,
                quiet=args.quiet,
            )

        if args.verify_manifest is not None:
            if not args.verify_manifest.strip():
                print("error: blank --verifyManifest path", file=sys.stderr)
                return 2
            return run_verify_manifest(
                root,
                args.verify_manifest,
                args.output,
                layout=args.layout,
                where=where,
                where_expr=args.where,
                include_extras=True if args.include_extras else None,
                decode_pcm=args.decode_pcm,
                ffmpeg=args.ffmpeg,
                verbose=args.verbose,
                quiet=args.quiet,
                json_mode=args.json,
                fail_on_findings=args.fail_on_findings,
            )

        if args.export_db:
            return write_export_db(
                root, args.output, layout=args.layout, quiet=args.quiet, where=where
            )

        # The write modes operate on exactly one tree (like the companion
        # scripts they replace), not on an aggregated root list. The
        # genreTidy pair joins the guard: build writes the map beside the
        # root and apply retags under it, so both are one-root modes.
        # --genreMap's --revert path is exempt: it reads a manifest, not a
        # tree, and the script shape never took a directory for it.
        if args.genre_map and args.revert is not None:
            if not args.revert.strip():
                # Same presence rule as --where: a blank --revert must not
                # fall through and run the forward move.
                print("error: blank --revert manifest path", file=sys.stderr)
                return 2
            if where is not None:
                # A revert replays a recorded manifest; a tag rule has no
                # rows to select, so scoping it would silently lie (issue
                # #40, Option A: --json is supported, --where refuses).
                print(
                    "error: --where cannot scope a --revert (it replays the "
                    "recorded manifest)",
                    file=sys.stderr,
                )
                return 2
            return revert_genremap(
                Path(args.revert).resolve(),
                dry_run=args.dry_run or not args.apply,
                quiet=args.quiet,
                json_mode=args.json,
            )
        if (
            args.clean
            or args.apestrip
            or args.stripratings
            or args.embed_art
            or args.flac2opus
            or args.rerate
            or args.lyrics
            or args.replaygain
            or args.genre_tidy_build
            or args.genre_tidy_apply
            or args.genre_map
            or args.ingest
        ):
            if len(root) != 1:
                print(
                    "error: this write mode needs exactly one library root; "
                    "pass one DIR (or configure a single library_root)",
                    file=sys.stderr,
                )
                return 2
            dry_run = args.dry_run or not args.apply
            if args.clean:
                return run_clean(
                    root[0],
                    dry_run=dry_run,
                    normalize_names=args.normalize_names or args.clean_all,
                    normalize_filenames=args.normalize_filenames or args.clean_all,
                    normalize_tags=args.normalize_tags or args.clean_all,
                    layout=args.layout,
                    quiet=args.quiet,
                    json_mode=args.json,
                )
            if args.apestrip:
                return run_apestrip(
                    root[0],
                    dry_run=dry_run,
                    keep_metadata=args.keep_metadata,
                    repair_malformed=args.repair_malformed,
                    quiet=args.quiet,
                    json_mode=args.json,
                )
            if args.stripratings:
                return run_stripratings(
                    root[0],
                    dry_run=dry_run,
                    quiet=args.quiet,
                    json_mode=args.json,
                )
            if args.embed_art:
                return run_embed_art(
                    root[0],
                    dry_run=dry_run,
                    fetch=args.fetch,
                    quiet=args.quiet,
                    json_mode=args.json,
                )
            if args.flac2opus:
                return run_flac2opus(
                    root[0],
                    dry_run=dry_run,
                    bitrate=args.bitrate,
                    keep_flac=args.keep_flac,
                    workers=args.workers,
                    dest=args.dest,
                    refresh=args.refresh,
                    where=where,
                    quiet=args.quiet,
                    json_mode=args.json,
                )
            if args.rerate:
                return run_rerate(
                    root[0],
                    dry_run=dry_run,
                    quiet=args.quiet,
                    json_mode=args.json,
                )
            if args.replaygain:
                return run_replaygain(
                    root[0],
                    dry_run=dry_run,
                    skip_tagged=args.skip_tagged,
                    # None (no --target-lufs) is the standard rsgain easy pass.
                    target_lufs=args.target_lufs,
                    threads=args.threads,
                    quiet=args.quiet,
                    where=where,
                    json_mode=args.json,
                )
            if args.genre_tidy_build:
                return run_genre_tidy_build(
                    root[0],
                    map_path=args.map_path,
                    layout=args.layout,
                    quiet=args.quiet,
                    where=where,
                )
            if args.genre_tidy_apply:
                return run_genre_tidy_apply(
                    root[0],
                    dry_run=dry_run,
                    map_path=args.map_path,
                    layout=args.layout,
                    quiet=args.quiet,
                    where=where,
                    json_mode=args.json,
                )
            if args.ingest:
                return run_ingest(
                    root[0],
                    apply=args.apply and not args.dry_run,
                    snapshot=args.baseline,
                    # None here means the default 'Unfiltered' inbox; an
                    # explicit empty string disables staging.
                    staging="Unfiltered" if args.staging is None else args.staging,
                    allow_new_genre=args.allow_new_genre,
                    log_path=args.output,
                    quiet=args.quiet,
                    json_mode=args.json,
                )
            if args.genre_map:
                return run_genremap(
                    root[0],
                    apply=args.apply and not args.dry_run,
                    only_genres=args.only_genre,
                    # None here means the default 'Unfiltered' inbox; an
                    # explicit empty string disables staging.
                    staging="Unfiltered" if args.staging is None else args.staging,
                    refile_mismatched=args.refile_mismatched,
                    allow_new_genre=args.allow_new_genre,
                    quiet=args.quiet,
                    where=where,
                    json_mode=args.json,
                )
            return run_lyrics(
                root[0],
                dry_run=dry_run,
                force=args.lyrics_force,
                sleep_s=args.lyrics_sleep,
                quiet=args.quiet,
            )

        build_parser().print_help()
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted by user.")
        return 130
