import os
import sys

from vir_tui import (
    CancelledError,
    ask,
    ask_yn,
    interactive_session,
    notify,
    out_note,
    prompt_int,
    prompt_out,
    reset_terminal,
    run_with_capture,
    tui_select,
)

from lattice.config import (
    DEFAULT_AI_LIBRARY_OUTPUT,
    DEFAULT_ALBUM_CONSISTENCY_OUTPUT,
    DEFAULT_ART_MISMATCH_OUTPUT,
    DEFAULT_ART_QUALITY_OUTPUT,
    DEFAULT_AUDIO_DUPES_OUTPUT,
    DEFAULT_BITRATE_AUDIT_OUTPUT,
    DEFAULT_DUPLICATES_OUTPUT,
    DEFAULT_EXPORTDB_OUTPUT,
    DEFAULT_FLAC_OUTPUT,
    DEFAULT_HEALTH_OUTPUT,
    DEFAULT_HEALTH_SCORE_OUTPUT,
    DEFAULT_JUNK_FRAME_OUTPUT,
    DEFAULT_MANIFEST_OUTPUT,
    DEFAULT_MISSING_ART_OUTPUT,
    DEFAULT_MP3_OUTPUT,
    DEFAULT_OPUS_OUTPUT,
    DEFAULT_PLAYLIST_CHECK_OUTPUT,
    DEFAULT_PLAYLIST_OUTPUT,
    DEFAULT_REPLAYGAIN_AUDIT_OUTPUT,
    DEFAULT_REPLAYGAIN_VERIFY_OUTPUT,
    DEFAULT_SNAPSHOT_DIFF_OUTPUT,
    DEFAULT_SNAPSHOT_OUTPUT,
    DEFAULT_STRAY_AUDIT_OUTPUT,
    DEFAULT_TAG_AUDIT_OUTPUT,
    DEFAULT_VERIFY_MANIFEST_OUTPUT,
    DEFAULT_WAV_OUTPUT,
    DEFAULT_WMA_OUTPUT,
    get_layout,
    get_library_root,
    get_library_roots,
    set_library_root,
)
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
from lattice.modes.playlists import generate_playlist, run_check_playlists
from lattice.modes.preservation import run_manifest, run_verify_manifest
from lattice.modes.replaygain import run_replaygain
from lattice.modes.retag import run_retag
from lattice.modes.stats import run_stats
from lattice.modes.stripratings import run_rerate, run_stripratings
from lattice.modes.transcode import run_flac2opus

# Interactive report defaults are config.py's own names (the v6.5.0 report
# discipline made the CLI print to stdout unless --output names a file, so
# the old lattice_-prefixed anti-clobber names retired with the hazard they
# guarded against: no CLI default file exists to clobber anymore).


_MAIN_SECTIONS = [
    (
        "LIBRARY",
        [
            "Library tree & exports                  \u2192",
            "Library statistics",
        ],
    ),
    (
        "INTEGRITY",
        [
            "Test FLAC files",
            "Test MP3 files",
            "Test Opus files",
            "Test WAV files",
            "Test WMA files",
        ],
    ),
    (
        "ARTWORK",
        [
            "Extract cover art",
            "Report missing art",
            "Audit art quality",
            "Audit art mismatch",
            "Embed folder art (embedArt)",
        ],
    ),
    (
        "METADATA",
        [
            "Find duplicate albums",
            "Find duplicate audio (content hash)",
            "Audit tags",
            "Audit junk frames (MP3)",
            "Audit bitrates",
            "Audit ReplayGain",
            "Verify ReplayGain (rsgain)",
            "Check playlists",
            "Audit album consistency",
            "Audit stray files",
            "Library health score",
            "Library health digest (health)",
        ],
    ),
    (
        "MAINTENANCE",
        [
            "Consolidate fragmented albums (clean)",
            "Strip APEv2 tags (apestrip)",
            "Fetch synced lyrics (lyrics)",
            "Write ReplayGain tags (replaygain)",
            "Rewrite genre tags on one album (retag)",
            "Build genre authority map (genreTidy build)",
            "Apply genre authority map (genreTidy apply)",
            "Reorganize into Genre/Artist/Album (genreMap)",
            "Strip rating tags (stripRatings)",
            "Import ritual: stripRatings + genreMap + apestrip + clean (ingest)",
            "Convert FLAC to Opus (flac2opus)",
            "Reconcile POPM ratings (rerate)",
        ],
    ),
    (
        "SETTINGS",
        [
            "Change library root",
        ],
    ),
    ("", ["Quit"]),
]

_LIB_SECTIONS = [
    (
        "",
        [
            "Build music library tree",
            "AI-readable library export",
            "Generate all wings (per-genre)",
            "Generate AI wings (per-genre flat)",
            "Generate smart playlist (.m3u)",
            "Write library snapshot",
            "Diff against a snapshot",
            "Export library database",
            "Write preservation manifest",
            "Verify preservation manifest",
        ],
    ),
    ("", ["Back to main menu"]),
]

# Items that get a letter key instead of a number in the fallback menu.
# Matched on the cleaned label so the mapping follows the sections.
_LETTER_KEYS = {
    "Quit": ("q", None),
    "Back to main menu": ("b", None),
    "Change library root": ("s", "self"),  # "self": maps to its own (si, ii)
}

_MAIN_ALIASES: dict[str, tuple | None] = {
    "l": (0, 0),
    "lib": (0, 0),
    "library": (0, 0),
    "stats": (0, 1),
    "flac": (1, 0),
    "mp3": (1, 1),
    "opus": (1, 2),
    "wav": (1, 3),
    "wma": (1, 4),
    "art": (2, 0),
    "extract": (2, 0),
    "missing": (2, 1),
    "quality": (2, 2),
    "mismatch": (2, 3),
    "dup": (3, 0),
    "dupes": (3, 0),
    "adupes": (3, 1),
    "audiodupes": (3, 1),
    "tags": (3, 2),
    "audit": (3, 2),
    "junk": (3, 3),
    "bitrate": (3, 4),
    "rg": (3, 5),
    "replaygain": (3, 5),
    "verify": (3, 6),
    "rgverify": (3, 6),
    "playlists": (3, 7),
    "pl": (3, 7),
    "consistency": (3, 8),
    "albums": (3, 8),
    "strays": (3, 9),
    "health": (3, 10),
    "digest": (3, 11),
    "healthdigest": (3, 11),
    "clean": (4, 0),
    "apestrip": (4, 1),
    "ape": (4, 1),
    "lyrics": (4, 2),
    "lrc": (4, 2),
    "rgwrite": (4, 3),
    "retag": (4, 4),
    "tidybuild": (4, 5),
    "tidy": (4, 6),
    "tidyapply": (4, 6),
    "foldermap": (4, 7),
    "genremap": (4, 7),
    "strip": (4, 8),
    "stripratings": (4, 8),
    "ingest": (4, 9),
    "embedart": (2, 4),
    "embed_art": (2, 4),
    "flac2opus": (4, 10),
    "f2o": (4, 10),
    "rerate": (4, 11),
    "settings": (5, 0),
    "config": (5, 0),
    "c": (5, 0),
    "quit": None,
    "exit": None,
}

_LIB_ALIASES: dict[str, tuple | None] = {
    "tree": (0, 0),
    "lib": (0, 0),
    "ai": (0, 1),
    "wings": (0, 2),
    "ai-wings": (0, 3),
    "playlist": (0, 4),
    "snapshot": (0, 5),
    "diff": (0, 6),
    "db": (0, 7),
    "exportdb": (0, 7),
    "export-db": (0, 7),
    "manifest": (0, 8),
    "verifymanifest": (0, 9),
    "verify-manifest": (0, 9),
    "back": None,
    "": None,
}


_SEL_CHANGE_ROOT = (5, 0)
_SEL_QUIT = (6, 0)
_SEL_LIB_BACK = (1, 0)


def _select_main(title: str, *, default: tuple[int, int] | None = None) -> tuple | None:
    return tui_select(
        title,
        _MAIN_SECTIONS,
        aliases=_MAIN_ALIASES,
        letter_keys=_LETTER_KEYS,
        default=default,
    )


def _select_library(*, default: tuple[int, int] | None = None) -> tuple | None:
    return tui_select(
        "Library Tree & Exports",
        _LIB_SECTIONS,
        hints="↑↓ Navigate  ⏎ Select  Esc Back",
        aliases=_LIB_ALIASES,
        letter_keys=_LETTER_KEYS,
        default=default,
    )


def interactive_menu() -> int:
    try:
        with interactive_session():
            # Progress and color dispatch read vir_tui's own session
            # lifecycle (utils.in_session()), so no host-side flag to set:
            # the curses progress box draws into the session's screen.
            return _menu_session()
    except KeyboardInterrupt:
        return 130


def _integrity_prompts() -> tuple[int, str | None, bool]:
    workers = prompt_int("Workers", 4)
    # MP3/Opus/WAV/WMA always decode through ffmpeg, so unlike the FLAC
    # entry there is no native-tool choice: ask for the path (blank = PATH),
    # matching --ffmpeg. The old ask_yn here handed a bool to Path() and
    # crashed every "y" answer with a TypeError.
    ffmpeg_path = ask("ffmpeg path (blank = PATH)", "").strip()
    include_ok = ask_yn("List passing files too? (y/N)")
    return workers, ffmpeg_path or None, include_ok


def _library_submenu(roots: list[str]) -> None:
    last_choice: tuple[int, int] | None = None
    while True:
        reset_terminal()
        result = _select_library(default=last_choice)
        if result == "invalid":
            continue
        if result is None or result == _SEL_LIB_BACK:
            return
        if isinstance(result, tuple):
            last_choice = result

        try:
            if result == (0, 0):
                output = prompt_out("Output file (leave blank for screen)", "").strip()
                output = os.path.expanduser(output) if output else None
                show_genre = ask_yn("Include album genres? (y/N)")
                run_with_capture(
                    "Build music library tree",
                    write_music_library_tree,
                    roots,
                    output,
                    layout=get_layout(),
                    show_genre=show_genre,
                    quiet=False,
                    footer=out_note(output),
                )
            elif result == (0, 1):
                output = prompt_out("Output file", DEFAULT_AI_LIBRARY_OUTPUT)
                run_with_capture(
                    "AI-readable library export",
                    write_ai_library,
                    roots,
                    output,
                    layout=get_layout(),
                    quiet=False,
                    footer=out_note(output),
                )
            elif result == (0, 2):
                outdir = prompt_out("Output directory", "wings")
                show_genre = ask_yn("Include album genres? (y/N)")
                show_paths = ask_yn("Include absolute album paths? (y/N)")
                run_with_capture(
                    "Generate all wings",
                    write_all_wings,
                    roots,
                    outdir,
                    layout=get_layout(),
                    show_genre=show_genre,
                    show_paths=show_paths,
                    quiet=False,
                    footer=f"Wings written to {os.path.abspath(outdir)}",
                )
            elif result == (0, 3):
                outdir = prompt_out("Output directory", "ai_wings")
                run_with_capture(
                    "Generate AI wings",
                    write_ai_wings,
                    roots,
                    outdir,
                    layout=get_layout(),
                    quiet=False,
                    footer=f"AI Wings written to {os.path.abspath(outdir)}",
                )
            elif result == (0, 4):
                output = prompt_out("Output file", DEFAULT_PLAYLIST_OUTPUT)
                rule = ask("Smart rule (e.g. \"rating >= 4 and genre == 'Jazz'\")", "")
                run_with_capture(
                    "Generate smart playlist (.m3u)",
                    generate_playlist,
                    roots,
                    output,
                    rule,
                    layout=get_layout(),
                    quiet=False,
                    footer=out_note(output),
                )
            elif result == (0, 5):
                output = prompt_out("Snapshot file", DEFAULT_SNAPSHOT_OUTPUT)
                run_with_capture(
                    "Write library snapshot",
                    write_snapshot,
                    roots,
                    output,
                    quiet=False,
                    footer=out_note(output),
                )
            elif result == (0, 6):
                snapshot = prompt_out("Snapshot file to diff against", "")
                output = prompt_out("Report file", DEFAULT_SNAPSHOT_DIFF_OUTPUT)
                run_with_capture(
                    "Diff against a snapshot",
                    diff_snapshot,
                    roots,
                    snapshot,
                    output,
                    quiet=False,
                    footer=out_note(output),
                )
            elif result == (0, 7):
                output = prompt_out("Database file", DEFAULT_EXPORTDB_OUTPUT)
                run_with_capture(
                    "Export library database",
                    write_export_db,
                    roots,
                    output,
                    layout=get_layout(),
                    quiet=False,
                    footer=out_note(output),
                )
            elif result == (0, 8):
                if len(roots) != 1:
                    notify("Preservation manifests need exactly one library root.")
                    continue
                output = prompt_out("Manifest file", DEFAULT_MANIFEST_OUTPUT)
                include_extras = ask_yn(
                    "Include album extras (artwork/cue/log/lyrics)? (y/N)"
                )
                decode_pcm = ask_yn("Verify decoded PCM via ffmpeg too? (y/N)")
                run_with_capture(
                    "Write preservation manifest",
                    run_manifest,
                    roots,
                    output,
                    layout=get_layout(),
                    include_extras=include_extras,
                    decode_pcm=decode_pcm,
                    quiet=False,
                    footer=out_note(output),
                )
            elif result == (0, 9):
                if len(roots) != 1:
                    notify(
                        "Preservation manifest verification needs exactly one library root."
                    )
                    continue
                manifest = prompt_out("Baseline manifest file to verify against", "")
                output = prompt_out("Report file", DEFAULT_VERIFY_MANIFEST_OUTPUT)
                include_extras = ask_yn("Force-include album extras? (y/N)")
                decode_pcm = ask_yn("Verify decoded PCM via ffmpeg too? (y/N)")
                verbose = ask_yn("Include empty sections in report? (y/N)")
                run_with_capture(
                    "Verify preservation manifest",
                    run_verify_manifest,
                    roots,
                    manifest,
                    output,
                    layout=get_layout(),
                    include_extras=True if include_extras else None,
                    decode_pcm=decode_pcm,
                    verbose=verbose,
                    quiet=False,
                    footer=out_note(output),
                )
        except CancelledError:
            continue


def _menu_session() -> int:
    last_choice: tuple[int, int] | None = None
    while True:
        # Multi-root configs (a `library_roots` array) scan together, exactly
        # as cli.py passes its roots list to the modes; a single configured
        # root that no longer exists stops the session rather than scanning
        # silently.
        configured = get_library_roots()
        roots = [r for r in configured if os.path.isdir(r)]
        if not roots:
            if configured:
                notify(f"Configured library root not found: {configured[0]}")
                return 1
            if sys.stdin.isatty():
                # First run: the CLI face prompts too (README promises both),
                # so a fresh TUI install must not exit silently with no
                # message. A typo is re-asked, never persisted.
                notify("No library root configured yet.")
                try:
                    while True:
                        raw = ask(
                            "Path to your music library (blank = quit)", ""
                        ).strip()
                        if not raw:
                            return 1
                        single = os.path.abspath(os.path.expanduser(raw))
                        if os.path.isdir(single):
                            set_library_root(single)
                            notify(f"Library root saved: {single}")
                            break
                        notify(f"Not a directory: {single}")
                except CancelledError:
                    return 1
                continue
            return 1
        single = get_library_root()

        if len(roots) > 1:
            title = f"lattice-music ({len(roots)} roots)"
        else:
            title = f"lattice-music (root: {roots[0]})"

        reset_terminal()
        result = _select_main(title, default=last_choice)

        if result == "invalid":
            continue

        if result is None or result == _SEL_QUIT:
            return 0

        if isinstance(result, tuple):
            last_choice = result

        try:
            if result == _SEL_CHANGE_ROOT:
                note = (
                    " — edits library_root only; the library_roots list is untouched"
                    if len(get_library_roots()) > 1
                    else ""
                )
                try:
                    raw = ask(
                        f"Change library root (current: {single}){note}", single or ""
                    )
                except CancelledError:
                    raw = None
                if raw is None or not raw.strip():
                    continue
                new_root = os.path.abspath(os.path.expanduser(raw.strip()))
                if not os.path.isdir(new_root):
                    notify(f"Not a directory: {new_root} — root unchanged.")
                    continue
                set_library_root(new_root)
                continue

            if result == (0, 0):
                _library_submenu(roots)

            elif result == (0, 1):
                output = ask("Output file (leave blank for screen)", "").strip()
                output = os.path.expanduser(output) if output else None
                layout = ask("Path extraction layout", get_layout())
                run_with_capture(
                    "Library Statistics",
                    run_stats,
                    roots,
                    output,
                    layout=layout,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (1, 0):
                output = prompt_out("Output file", DEFAULT_FLAC_OUTPUT)
                workers = prompt_int("Workers", 4)
                pref = ask("Preferred tool (flac/ffmpeg)", "flac").strip().lower()
                while pref not in ("flac", "ffmpeg"):
                    pref = (
                        ask("Preferred tool must be flac or ffmpeg", "flac")
                        .strip()
                        .lower()
                    )
                ffmpeg_path = ""
                if pref == "ffmpeg":
                    ffmpeg_path = ask("ffmpeg path (blank = PATH)", "").strip()
                resume = ask_yn("Resume an interrupted scan? (y/N)")
                run_with_capture(
                    "Test FLAC files",
                    run_flac_mode,
                    roots,
                    output,
                    workers,
                    pref,
                    ffmpeg=ffmpeg_path or None,
                    resume=resume,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (1, 1):
                output = prompt_out("Output file", DEFAULT_MP3_OUTPUT)
                workers, ffmpeg, include_ok = _integrity_prompts()
                resume = ask_yn("Resume an interrupted scan? (y/N)")
                run_with_capture(
                    "Test MP3 files",
                    run_mp3_mode,
                    roots,
                    output,
                    workers,
                    ffmpeg,
                    only_errors=not include_ok,
                    verbose=include_ok,
                    resume=resume,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (1, 2):
                output = prompt_out("Output file", DEFAULT_OPUS_OUTPUT)
                workers, ffmpeg, include_ok = _integrity_prompts()
                resume = ask_yn("Resume an interrupted scan? (y/N)")
                run_with_capture(
                    "Test Opus files",
                    run_opus_mode,
                    roots,
                    output,
                    workers,
                    ffmpeg,
                    only_errors=not include_ok,
                    verbose=include_ok,
                    quiet=False,
                    resume=resume,
                    footer=out_note(output),
                )

            elif result == (1, 3):
                output = prompt_out("Output file", DEFAULT_WAV_OUTPUT)
                workers, ffmpeg, include_ok = _integrity_prompts()
                resume = ask_yn("Resume an interrupted scan? (y/N)")
                run_with_capture(
                    "Test WAV files",
                    run_wav_mode,
                    roots,
                    output,
                    workers,
                    ffmpeg,
                    only_errors=not include_ok,
                    verbose=include_ok,
                    quiet=False,
                    resume=resume,
                    footer=out_note(output),
                )

            elif result == (1, 4):
                output = prompt_out("Output file", DEFAULT_WMA_OUTPUT)
                workers, ffmpeg, include_ok = _integrity_prompts()
                resume = ask_yn("Resume an interrupted scan? (y/N)")
                run_with_capture(
                    "Test WMA files",
                    run_wma_mode,
                    roots,
                    output,
                    workers,
                    ffmpeg,
                    only_errors=not include_ok,
                    verbose=include_ok,
                    quiet=False,
                    resume=resume,
                    footer=out_note(output),
                )

            elif result == (2, 0):
                dry = ask_yn("Dry run? (y/N)")
                run_with_capture(
                    "Extract cover art",
                    run_extract_art,
                    roots,
                    quiet=False,
                    dry_run=dry,
                )

            elif result == (2, 1):
                output = prompt_out("Output file", DEFAULT_MISSING_ART_OUTPUT)
                run_with_capture(
                    "Report missing art",
                    run_missing_art,
                    roots,
                    output,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (2, 2):
                output = prompt_out("Output file", DEFAULT_ART_QUALITY_OUTPUT)
                min_res = prompt_int("Minimum resolution floor", 500)
                run_with_capture(
                    "Audit art quality",
                    run_art_quality_audit,
                    roots,
                    output,
                    min_res,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (2, 3):
                output = prompt_out("Output file", DEFAULT_ART_MISMATCH_OUTPUT)
                include_ok = ask_yn("List matched albums too? (y/N)")
                run_with_capture(
                    "Audit art mismatch",
                    run_art_mismatch_audit,
                    roots,
                    output,
                    verbose=include_ok,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 0):
                output = prompt_out("Output file", DEFAULT_DUPLICATES_OUTPUT)
                run_with_capture(
                    "Find duplicate albums",
                    run_duplicates,
                    roots,
                    output,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 1):
                output = prompt_out("Output file", DEFAULT_AUDIO_DUPES_OUTPUT)
                run_with_capture(
                    "Find duplicate audio (content hash)",
                    run_audio_dupes,
                    roots,
                    output,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 2):
                output = prompt_out("Output file", DEFAULT_TAG_AUDIT_OUTPUT)
                run_with_capture(
                    "Audit tags",
                    run_tag_audit,
                    roots,
                    output,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 3):
                output = prompt_out("Output file", DEFAULT_JUNK_FRAME_OUTPUT)
                include_ok = ask_yn("List MP3s with no findings? (y/N)")
                run_with_capture(
                    "Audit junk frames (MP3)",
                    run_junk_frame_audit,
                    roots,
                    output,
                    verbose=include_ok,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 4):
                output = prompt_out("Output file", DEFAULT_BITRATE_AUDIT_OUTPUT)
                min_kbps = prompt_int("Minimum bitrate floor (kbps)", 192)
                run_with_capture(
                    "Audit bitrates",
                    run_bitrate_audit,
                    roots,
                    output,
                    min_kbps,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 5):
                output = prompt_out("Output file", DEFAULT_REPLAYGAIN_AUDIT_OUTPUT)
                include_ok = ask_yn("List fully-tagged albums? (y/N)")
                run_with_capture(
                    "Audit ReplayGain",
                    run_replaygain_audit,
                    roots,
                    output,
                    verbose=include_ok,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 6):
                output = prompt_out("Output file", DEFAULT_REPLAYGAIN_VERIFY_OUTPUT)
                target_lufs = prompt_int("Target loudness (LUFS)", -18)
                tol_raw = ask("Tolerance in dB", "0.5").strip()
                try:
                    tolerance = float(tol_raw)
                except ValueError:
                    tolerance = 0.5
                include_ok = ask_yn("List fully-correct albums? (y/N)")
                run_with_capture(
                    "Verify ReplayGain (rsgain)",
                    run_verify_replaygain,
                    roots,
                    output,
                    target_lufs=float(target_lufs),
                    tolerance=tolerance,
                    verbose=include_ok,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 7):
                output = prompt_out("Output file", DEFAULT_PLAYLIST_CHECK_OUTPUT)
                include_ok = ask_yn("List playlists with no problems? (y/N)")
                run_with_capture(
                    "Check playlists",
                    run_check_playlists,
                    roots,
                    output,
                    verbose=include_ok,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 8):
                output = prompt_out("Output file", DEFAULT_ALBUM_CONSISTENCY_OUTPUT)
                include_ok = ask_yn("List albums with no findings? (y/N)")
                run_with_capture(
                    "Audit album consistency",
                    run_album_consistency,
                    roots,
                    output,
                    verbose=include_ok,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 9):
                output = prompt_out("Output file", DEFAULT_STRAY_AUDIT_OUTPUT)
                layout = ask("Path layout", get_layout())
                run_with_capture(
                    "Audit stray files",
                    run_stray_audit,
                    roots,
                    output,
                    layout=layout,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 11):
                output = prompt_out("Output file", DEFAULT_HEALTH_OUTPUT)
                min_kbps = prompt_int("Minimum bitrate floor (kbps)", 192)
                min_res = prompt_int("Minimum cover resolution (px)", 500)
                run_with_capture(
                    "Library health digest (health)",
                    run_health,
                    roots,
                    output,
                    layout=get_layout(),
                    min_kbps=min_kbps,
                    min_res=min_res,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (3, 10):
                output = prompt_out("Output file", DEFAULT_HEALTH_SCORE_OUTPUT)
                min_kbps = prompt_int("Minimum bitrate floor (kbps)", 192)
                min_res = prompt_int("Minimum cover resolution (px)", 500)
                verbose = ask_yn("List perfect-score albums too? (y/N)")
                run_with_capture(
                    "Library health score",
                    run_health_score,
                    roots,
                    output,
                    min_kbps=min_kbps,
                    min_res=min_res,
                    verbose=verbose,
                    quiet=False,
                    footer=out_note(output),
                )

            elif result == (4, 0):
                # Write mode: every question defaults to no, and the last
                # confirm decides dry-run vs apply. With all passes declined
                # the mode still runs the two merge passes (the script's
                # base behavior). Like the CLI, a write mode refuses a
                # multi-root config rather than silently picking one tree.
                if len(roots) != 1:
                    notify(
                        "The clean mode needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                norm_names = ask_yn(
                    "Pass 3: rename folders with non-standard characters? (y/N)"
                )
                norm_files = ask_yn("Pass 3: rename audio track files too? (y/N)")
                norm_tags = ask_yn("Pass 4: normalize tags library-wide? (y/N)")
                layout = ask("Path layout", get_layout())
                apply = ask_yn("APPLY changes now? No = dry-run preview only (y/N)")
                run_with_capture(
                    "Consolidate fragmented albums (clean)",
                    run_clean,
                    roots[0],
                    dry_run=not apply,
                    normalize_names=norm_names,
                    normalize_filenames=norm_files,
                    normalize_tags=norm_tags,
                    layout=layout,
                    quiet=False,
                )

            elif result == (4, 1):
                # Write mode: the ask_yn confirm below is the gate, so the
                # mode itself runs with assume_yes (its own input() prompt
                # would fire inside the captured output).
                if len(roots) != 1:
                    notify(
                        "The apestrip mode needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                keep = ask_yn("Migrate APE fields into ID3 before stripping? (y/N)")
                repair = ask_yn("Also repair malformed APE tags? (y/N)")
                apply = ask_yn("APPLY strip now? No = dry-run preview only (y/N)")
                run_with_capture(
                    "Strip APEv2 tags (apestrip)",
                    run_apestrip,
                    roots[0],
                    dry_run=not apply,
                    keep_metadata=keep,
                    repair_malformed=repair,
                    assume_yes=True,
                    quiet=False,
                )

            elif result == (4, 2):
                # Write mode: same gate pattern as apestrip — the ask_yn
                # confirm decides dry-run vs apply, and the mode runs with
                # assume_yes so its own prompt stays out of the capture.
                if len(roots) != 1:
                    notify(
                        "The lyrics mode needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                force = ask_yn("Overwrite existing .lrc sidecars? (y/N)")
                apply = ask_yn("APPLY fetch now? No = dry-run preview only (y/N)")
                run_with_capture(
                    "Fetch synced lyrics (lyrics)",
                    run_lyrics,
                    roots[0],
                    dry_run=not apply,
                    force=force,
                    assume_yes=True,
                    quiet=False,
                )

            elif result == (4, 3):
                # Write mode: same gate pattern as lyrics — the ask_yn
                # confirm decides dry-run vs apply, and the mode runs with
                # assume_yes so its own prompt stays out of the capture.
                if len(roots) != 1:
                    notify(
                        "The replaygain mode needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                skip = ask_yn("Skip albums already fully tagged? (y/N)")
                threads = prompt_int("rsgain scan threads", 1)
                apply = ask_yn(
                    "APPLY ReplayGain scan now? No = dry-run preview only (y/N)"
                )
                run_with_capture(
                    "Write ReplayGain tags (replaygain)",
                    run_replaygain,
                    roots[0],
                    dry_run=not apply,
                    skip_tagged=skip,
                    threads=threads,
                    assume_yes=True,
                    quiet=False,
                )

            elif result == (4, 4):
                # Write mode, dir-scoped: retag targets one album directory
                # (the CLI takes it as a positional), so the configured root
                # is only the default suggestion. Same ask_yn gate as the
                # other write modes; the mode runs with quiet=False and no
                # confirmation inside (its dry-run/apply decision was the
                # gate's answer).
                raw = ask("Album directory to retag", roots[0] if roots else "")
                try:
                    target = os.path.abspath(os.path.expanduser(raw.strip()))
                except OSError:
                    target = ""
                if not raw.strip():
                    continue
                junk = ask_yn("Strip junk ID3 frames instead of genres? (y/N)")
                genres: list[str] = []
                if not junk:
                    raw_genres = ask(
                        "Genres (comma-separated, quoted words kept as one genre)", ""
                    ).strip()
                    genres = [g.strip() for g in raw_genres.split(",") if g.strip()]
                    if not genres:
                        notify("No genres given; nothing to do.")
                        continue
                apply = ask_yn("APPLY now? No = dry-run preview only (y/N)")
                run_with_capture(
                    "Rewrite genre tags on one album (retag)",
                    run_retag,
                    target,
                    genres,
                    dry_run=not apply,
                    strip_junk=junk,
                    log_path=os.path.join(target, "retag.log"),
                    quiet=False,
                )

            elif result == (4, 5):
                # Read-only build (it writes only the TSV map): one root like
                # the write modes, since the map lands beside it.
                if len(roots) != 1:
                    notify(
                        "The genreTidy build needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                layout = ask("Path layout", get_layout())
                map_path = ask("Map path (blank = <root>/genre_map.tsv)", "").strip()
                run_with_capture(
                    "Build genre authority map (genreTidy build)",
                    run_genre_tidy_build,
                    roots[0],
                    map_path=os.path.expanduser(map_path) if map_path else None,
                    layout=layout,
                    quiet=False,
                )

            elif result == (4, 6):
                # Write mode: the ask_yn confirm decides dry-run vs apply.
                if len(roots) != 1:
                    notify(
                        "The genreTidy apply needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                layout = ask("Path layout", get_layout())
                map_path = ask("Map path (blank = <root>/genre_map.tsv)", "").strip()
                apply = ask_yn("APPLY retags now? No = dry-run preview only (y/N)")
                run_with_capture(
                    "Apply genre authority map (genreTidy apply)",
                    run_genre_tidy_apply,
                    roots[0],
                    dry_run=not apply,
                    map_path=os.path.expanduser(map_path) if map_path else None,
                    layout=layout,
                    quiet=False,
                )

            elif result == (4, 7):
                # Write mode (it moves folders): the ask_yn confirm decides
                # dry-run vs apply, exactly like the script's --apply gate.
                if len(roots) != 1:
                    notify(
                        "The genreMap mode needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                staging = ask("Staging inbox name (blank disables)", "Unfiltered")
                new_genre = ask_yn("Allow creating new top-level genre folders? (y/N)")
                refile = ask_yn(
                    "Re-file organized albums whose tags disagree with their folder? (y/N)"
                )
                apply = ask_yn("APPLY the moves now? No = dry-run preview only (y/N)")
                run_with_capture(
                    "Reorganize into Genre/Artist/Album (genreMap)",
                    run_genremap,
                    roots[0],
                    apply=apply,
                    staging=staging.strip() or None,
                    allow_new_genre=new_genre,
                    refile_mismatched=refile,
                    quiet=False,
                )

            elif result == (4, 8):
                # Write mode: same gate pattern as apestrip — the ask_yn
                # confirm decides dry-run vs apply, and the mode runs with
                # assume_yes so its own prompt stays out of the capture.
                if len(roots) != 1:
                    notify(
                        "The stripRatings mode needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                apply = ask_yn(
                    "APPLY the rating strip now? No = dry-run preview only (y/N)"
                )
                run_with_capture(
                    "Strip rating tags (stripRatings)",
                    run_stripratings,
                    roots[0],
                    dry_run=not apply,
                    assume_yes=True,
                    quiet=False,
                )

            elif result == (4, 9):
                # The ritual: dry-run by default; the ask_yn confirm decides
                # apply, and each stage keeps its own log. The stages' own
                # TTY prompts are suppressed inside the capture (the mode
                # auto-proceeds on a non-TTY), which is exactly the gate's
                # answer.
                if len(roots) != 1:
                    notify(
                        "The ingest mode needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                new_genre = ask_yn("Allow creating new top-level genre folders? (y/N)")
                baseline = ask(
                    "Snapshot baseline for the after-diff (blank = none)", ""
                ).strip()
                apply = ask_yn(
                    "APPLY the full ritual now? No = dry-run preview only (y/N)"
                )
                run_with_capture(
                    "Import ritual: stripRatings + genreMap + apestrip + clean (ingest)",
                    run_ingest,
                    roots[0],
                    apply=apply,
                    snapshot=os.path.expanduser(baseline) if baseline else None,
                    allow_new_genre=new_genre,
                    quiet=False,
                )

            elif result == (2, 4):
                # Write mode: the ask_yn gates mirror the stripRatings shape;
                # the mode's own TTY prompt is suppressed by assume_yes
                # inside the capture.
                if len(roots) != 1:
                    notify(
                        "The embedArt mode needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                fetch = ask_yn("Fetch missing covers from iTunes? (y/N)")
                apply = ask_yn(
                    "APPLY the art embed now? No = dry-run preview only (y/N)"
                )
                run_with_capture(
                    "Embed folder art (embedArt)",
                    run_embed_art,
                    roots[0],
                    dry_run=not apply,
                    fetch=fetch,
                    assume_yes=True,
                    quiet=False,
                )

            elif result == (4, 10):
                if len(roots) != 1:
                    notify(
                        "The flac2opus mode needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                bitrate = prompt_int("Opus bitrate in kbps", 128)
                keep = ask_yn("Keep the original FLAC after conversion? (y/N)")
                apply = ask_yn(
                    "APPLY the conversion now? No = dry-run preview only (y/N)"
                )
                run_with_capture(
                    "Convert FLAC to Opus (flac2opus)",
                    run_flac2opus,
                    roots[0],
                    dry_run=not apply,
                    bitrate=bitrate,
                    keep_flac=keep,
                    assume_yes=True,
                    quiet=False,
                )

            elif result == (4, 11):
                if len(roots) != 1:
                    notify(
                        "The rerate mode needs exactly one library root; "
                        f"{len(roots)} are configured (library_roots)."
                    )
                    continue
                apply = ask_yn(
                    "APPLY the POPM remap now? No = dry-run preview only (y/N)"
                )
                run_with_capture(
                    "Reconcile POPM ratings (rerate)",
                    run_rerate,
                    roots[0],
                    dry_run=not apply,
                    assume_yes=True,
                    quiet=False,
                )
        except CancelledError:
            continue
