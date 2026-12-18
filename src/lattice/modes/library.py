import io
import os
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from typing import NamedTuple, TextIO

from lattice.config import VERSION
from lattice.modes.artwork import _has_embedded_art
from lattice.tags import (
    TagBundle,
    read_tags_and_replaygain,
)
from lattice.utils import (
    STDOUT_REPORT,
    _make_pbar,
    as_roots,
    clean_song_name,
    collect_audio_dirs,
    count_audio_files,
    format_rating,
    open_report,
    parse_layout,
    relpath_under,
    resolve_output,
)

Song = tuple[str, str, TagBundle, tuple[float | None, float | None]]
# (filename, filepath, tags, (track_gain_db, album_gain_db)); the gains ride
# the same MutagenFile open as the tags, so --exportDb's track rows never
# re-open a file the scan already parsed.
ArtistAlbums = dict[str, dict[str, list[Song]]]


class _AlbumDir(NamedTuple):
    """One audio-containing directory, reduced to its dominant artist/album/genre.

    `artist`, `album`, and `genre` are the most-common tag value across the
    directory's files (`genre` is "" when no file carries one). The same
    aggregation feeds every library/wing mode.
    """

    path: str
    artist: str
    album: str
    genre: str
    songs: list[Song]


def _most_common(counts: dict[str, int], default: str) -> str:
    """Return the most frequent key, breaking ties by first insertion; `default`
    when empty. Matches the directory-dominant selection used across modes."""
    return max(counts, key=lambda k: counts[k]) if counts else default


def _scan_album_dirs(
    roots, layout: str, pbar, where=None, audio_dirs=None
) -> list[_AlbumDir]:
    """Walk one or more roots, collapsing each audio directory to an `_AlbumDir`.
    The layout is parsed against whichever root the directory lives under, so
    multi-root scans key artist/album off the correct relative path.

    `where` (a compiled TagBundle predicate, lattice.modes.playlists.compile_where)
    scopes the scan at track granularity: only matching tracks aggregate into
    the album records, and an album with no matching tracks drops out entirely
    (the album-granular rule the write targeting is pinned to: a where matching
    any track selects the whole album, never a partial one). `audio_dirs` hands
    in a pre-collected walk (utils.collect_audio_dirs) so a caller that already
    needed the file total doesn't walk the tree twice."""
    # Read serially, on purpose. Routing these through read_tags_concurrent —
    # whether one pool per directory or one for the whole scan — measured
    # ~76% MORE user CPU on a 9.6k-file library (14.1s -> 24.7s): mutagen's
    # parsing holds the GIL, so nothing but the file opens can overlap, and the
    # per-task handoff costs more than it saves. Don't "optimize" this again
    # without measuring CPU time; wall clock on a warm page cache is far too
    # noisy to tell you anything.
    if audio_dirs is None:
        audio_dirs = [
            (root, dirpath, audio) for root, dirpath, audio in collect_audio_dirs(roots)
        ]
    results: list[_AlbumDir] = []
    for root, dirpath, audio_in_dir in audio_dirs:
        artists_count: dict[str, int] = defaultdict(int)
        albums_count: dict[str, int] = defaultdict(int)
        genres_count: dict[str, int] = defaultdict(int)
        songs: list[Song] = []

        for f in audio_in_dir:
            filepath = os.path.join(dirpath, f)
            parsed = parse_layout(os.path.relpath(filepath, root), layout)
            # One open carries the tags and the ReplayGain gains together:
            # --exportDb's track rows used to re-open every file the scan
            # had just parsed.
            t, _rg_flags_, rg_values = read_tags_and_replaygain(filepath)
            if where is not None and not where(t):
                pbar.update(1)
                continue
            artist = t.artist or parsed.get("artist", "Unknown Artist")
            album = t.album or parsed.get("album", "Unknown Album")
            genre = t.genre or parsed.get("genre", "")

            artists_count[artist] += 1
            albums_count[album] += 1
            if genre:
                genres_count[genre] += 1
            songs.append((f, filepath, t, rg_values))
            pbar.update(1)

        if where is not None and not songs:
            continue

        results.append(
            _AlbumDir(
                dirpath,
                _most_common(artists_count, "Unknown Artist"),
                _most_common(albums_count, "Unknown Album"),
                _most_common(genres_count, ""),
                songs,
            )
        )

    return results


def _song_display_name(song_filename: str, t: TagBundle, album_artist: str) -> str:
    """Build a track's display label from tags, falling back to a cleaned filename.

    The artist is shown only when it differs from the album artist (so
    compilations stay legible without repeating the headline artist).
    """
    if not (t.title or t.artist):
        return clean_song_name(song_filename)

    guest = t.artist if (t.artist and t.artist != album_artist) else None
    parts: list[str] = []
    if t.trackno:
        parts.append(f"{int(t.trackno):02d}.")
    if guest is not None:
        parts.append(guest)
    if t.title:
        if guest is not None:
            parts.append("—")
        parts.append(t.title)
    return " ".join(parts).strip()


def _write_tree(
    f: TextIO,
    artist_albums: ArtistAlbums,
    *,
    show_genre: bool,
    album_paths: dict[tuple[str, str], str] | None = None,
) -> None:
    """Write an ARTIST → ALBUM → SONG tree. When `album_paths` is given, the
    album line is annotated with its absolute directory path."""
    for artist in sorted(artist_albums):
        f.write(f"ARTIST: {artist}\n")
        albums = sorted(artist_albums[artist])

        for i, album in enumerate(albums):
            songs = sorted(artist_albums[artist][album], key=lambda x: x[0])
            connector = "└──" if i == len(albums) - 1 else "├──"

            genre_str = ""
            if show_genre and songs and songs[0][2].genre:
                genre_str = f" ({songs[0][2].genre})"

            path_str = ""
            if album_paths is not None:
                album_path = album_paths.get((artist, album), "")
                path_str = f" [{album_path}]" if album_path else ""

            f.write(f"  {connector} ALBUM: {album}{genre_str}{path_str}\n")

            for j, (song, _song_path, t, _rg) in enumerate(songs):
                display_name = _song_display_name(song, t, artist)
                ext = os.path.splitext(song)[1].lower().strip(".")
                song_connector = "└──" if j == len(songs) - 1 else "├──"
                f.write(
                    f"      {song_connector} SONG: {display_name} ({ext}){format_rating(t.rating)}\n"
                )
            f.write("\n")


# =====================================
# Mode: Library tree
# =====================================


def write_music_library_tree(
    root_dir: str | list[str],
    output_file: str | None,
    *,
    layout: str = "{artist}/{album}",
    quiet: bool = False,
    show_genre: bool = False,
    where=None,
) -> None:
    """Write an ARTIST → ALBUM → SONG tree to `output_file`; None (the TUI's
    "leave blank for screen" answer, like run_stats) renders to stdout."""
    roots = as_roots(root_dir)
    total_files = count_audio_files(roots)
    if not quiet:
        print(f"Found {total_files} audio files to process under: {', '.join(roots)}\n")

    pbar = _make_pbar(total_files, "Scanning library", quiet)
    album_dirs = _scan_album_dirs(roots, layout, pbar, where=where)
    pbar.close()

    # Group same-artist albums together for display.
    tree: ArtistAlbums = defaultdict(lambda: defaultdict(list))
    for ad in album_dirs:
        tree[ad.artist][ad.album].extend(ad.songs)

    buf = io.StringIO()
    _write_tree(buf, tree, show_genre=show_genre)

    if not output_file:
        if not quiet:
            print()
            print(buf.getvalue())
        return

    out_path = resolve_output(output_file)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    try:
        with open_report(out_path) as f:
            f.write(buf.getvalue())
    except KeyboardInterrupt:
        if not quiet:
            print("\nInterrupted by user. Library scan cancelled.")
        return


# =====================================
# Mode: AI-readable library export
# =====================================


def write_ai_library(
    root_dir: str | list[str],
    output_file: str,
    *,
    layout: str = "{artist}/{album}",
    quiet: bool = False,
    where=None,
) -> None:
    """Write a flat, token-efficient library summary for LLM consumption."""
    roots = as_roots(root_dir)
    total = count_audio_files(roots)

    if not quiet:
        print(f"Scanning {total} files under: {', '.join(roots)}")

    pbar = _make_pbar(total, "Building AI library", quiet)
    album_dirs = _scan_album_dirs(roots, layout, pbar, where=where)
    pbar.close()

    albums: list[tuple[str, str, str, str, int]] = []
    for ad in album_dirs:
        ratings = [t.rating for _f, _p, t, _rg in ad.songs if t.rating is not None]
        rating_str = f"{sum(ratings) / len(ratings):.1f}" if ratings else ""
        albums.append((ad.artist, ad.album, ad.genre, rating_str, len(ad.songs)))

    albums.sort(key=lambda x: (x[0].lower(), x[1].lower()))

    out_path = resolve_output(output_file)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open_report(out_path) as f:
        f.write("Artist | Album | Genre | Rating | Tracks\n")
        f.write("-" * 50 + "\n")
        f.writelines(
            f"{artist} | {album} | {genre} | {rating} | {tracks}\n"
            for artist, album, genre, rating, tracks in albums
        )

    if not quiet:
        rated = sum(1 for _, _, _, r, _ in albums if r)
        print(f"\nWrote {len(albums)} albums ({rated} rated) to: {out_path}")


# =====================================
# Mode: All wings (genre-based library files)
# =====================================


def _safe_wing_name(genre: str) -> str:
    """Turn a genre label into a filesystem-safe filename stem."""
    return re.sub(r"[^\w\s-]", "_", genre).strip().replace(" ", "_")


def _wing_names(genres) -> dict[str, str]:
    """genre -> sanitized filename stem, with deterministic disambiguation:
    distinct genres can sanitize to the same stem ("Alt.Rock" and "Alt Rock"
    both become Alt_Rock), and the second one used to silently overwrite the
    first genre's wing file. First genre (sorted order) keeps the plain
    stem; later collisions get -2, -3, ... in sorted order."""
    names: dict[str, str] = {}
    used: dict[str, int] = {}
    for genre in sorted(genres):
        stem = _safe_wing_name(genre)
        n = used.get(stem, 0) + 1
        used[stem] = n
        names[genre] = stem if n == 1 else f"{stem}-{n}"
    return names


def write_all_wings(
    root_dir: str | list[str],
    outdir: str,
    *,
    layout: str = "{artist}/{album}",
    quiet: bool = False,
    show_genre: bool = False,
    show_paths: bool = False,
    where=None,
) -> int:
    """Generate a separate library tree file for each genre."""
    roots = as_roots(root_dir)
    total = count_audio_files(roots)
    if not quiet:
        print(f"Scanning {total} files for genre tags...")

    pbar = _make_pbar(total, "Scanning genres", quiet)
    album_dirs = _scan_album_dirs(roots, layout, pbar, where=where)
    pbar.close()

    if not album_dirs:
        print("No albums found under root.", file=sys.stderr)
        return 1

    # Re-bucket by genre -> artist -> album. A "/"-joined genre lands in each.
    final_wings: dict[str, ArtistAlbums] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    album_paths: dict[tuple[str, str], str] = {}

    for ad in album_dirs:
        genre_str = ad.genre or "Uncategorized"
        for genre in (g.strip() for g in genre_str.split("/") if g.strip()):
            final_wings[genre][ad.artist][ad.album].extend(ad.songs)
        # The same (artist, album) can live in two directories (a genuine
        # duplicate); their songs merge above, so the annotation lists every
        # contributing path instead of last-wins misattributing the merge.
        key = (ad.artist, ad.album)
        if key in album_paths and ad.path not in album_paths[key].split("; "):
            album_paths[key] += "; " + ad.path
        else:
            album_paths.setdefault(key, ad.path)

    os.makedirs(outdir, exist_ok=True)

    if not quiet:
        print(f"\nFound {len(final_wings)} genres. Writing wings...\n")

    wing_names = _wing_names(final_wings)
    for genre_name in sorted(final_wings):
        artist_albums = final_wings[genre_name]
        output = os.path.join(outdir, f"{wing_names[genre_name]}_Library.txt")

        if not quiet:
            album_count = sum(len(albums) for albums in artist_albums.values())
            print(f"→ {genre_name} ({album_count} albums)")

        with open(output, "w", encoding="utf-8") as f:
            _write_tree(
                f,
                artist_albums,
                show_genre=show_genre,
                album_paths=album_paths if show_paths else None,
            )

    if not quiet:
        total_albums = sum(
            sum(len(albums) for albums in artist_albums.values())
            for artist_albums in final_wings.values()
        )
        print(
            f"\n{len(final_wings)} wings ({total_albums} albums) written to: {outdir}"
        )
    return 0


# =====================================
# Mode: AI wings (per-genre flat files)
# =====================================


def write_ai_wings(
    root_dir: str | list[str],
    outdir: str,
    *,
    layout: str = "{artist}/{album}",
    quiet: bool = False,
    where=None,
) -> int:
    """Generate separate, token-efficient AI library files for each genre."""
    roots = as_roots(root_dir)
    total = count_audio_files(roots)
    if not quiet:
        print(f"Scanning {total} files for AI wings...")

    pbar = _make_pbar(total, "Scanning genres", quiet)
    album_dirs = _scan_album_dirs(roots, layout, pbar, where=where)
    pbar.close()

    if not album_dirs:
        print("No albums found under root.", file=sys.stderr)
        return 1

    # genre -> list of (artist, album, genre, path)
    wings: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    for ad in album_dirs:
        genre_str = ad.genre or "Uncategorized"
        for genre in (g.strip() for g in genre_str.split("/") if g.strip()):
            wings[genre].append((ad.artist, ad.album, genre, ad.path))

    os.makedirs(outdir, exist_ok=True)

    if not quiet:
        print(f"\nFound {len(wings)} genres. Writing AI wings...\n")

    wing_names = _wing_names(wings)
    for genre_name in sorted(wings):
        albums = sorted(wings[genre_name])
        output = os.path.join(outdir, f"{wing_names[genre_name]}_AI.txt")

        if not quiet:
            print(f"→ {genre_name} ({len(albums)} albums)")

        with open(output, "w", encoding="utf-8") as f:
            f.write("Artist | Album | Genre | Location\n")
            f.write("-" * 60 + "\n")
            for artist, album, genre, path in albums:
                f.write(f"{artist} | {album} | {genre} | {path}\n")

    if not quiet:
        total_albums = sum(len(a) for a in wings.values())
        print(f"\n{len(wings)} AI wings ({total_albums} albums) written to: {outdir}")
    return 0


# =====================================
# Mode: Snapshot / diff
# =====================================

# The evidence half for every writer: a snapshot is one row per audio file
# (path, size, mtime, and the tag fields the companions and write modes
# touch), and --diff replays a snapshot against the current tree. Diffing is
# structural, not byte-level: a tag rewrite shows as RETAGGED, a move as
# MOVED (mv-only writers preserve size and mtime exactly), a re-encode as
# RESIZED. Compound runs compose: snapshot before, snapshot after, one diff
# names everything in between.

_SNAPSHOT_COLUMNS = (
    "path",
    "size",
    "mtime",
    "track",
    "rating",
    "genre",
    "year",
    "rg",
)

# Signature used to pair a removed row with an added path (a move): the
# mv-only writers rename without touching content, so size and mtime survive.
_MOVE_SIGNATURE_COLUMNS = ("size", "mtime")


def _escape_tsv(value: str) -> str:
    # \r rides along: splitlines() treats a bare CR as a line break, so an
    # unescaped one split a snapshot row in two and silently dropped the
    # track from --diff.
    return (
        value.replace("\\", "\\\\")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


# Single pass, reverse of _escape_tsv's order: the old .replace() chain hit
# an escaped backslash's second half and turned "Rock\\nRoll" into a literal
# newline mid-string.
_TSV_UNESCAPES = {"\\": "\\", "t": "\t", "n": "\n", "r": "\r"}


def _unescape_tsv(value: str) -> str:
    return re.sub(r"\\([\\tnr])", lambda m: _TSV_UNESCAPES[m.group(1)], value)


def _snapshot_rows(roots: list[str], pbar, audio_dirs=None) -> dict[str, dict]:
    """Current tree state: path -> {column: value}. One combined tag+gain
    read per file, serial like the other walkers (the pool is a measured
    regression). `audio_dirs` hands in a pre-collected walk so a caller that
    already counted the files doesn't walk the tree twice."""
    rows: dict[str, dict] = {}
    if audio_dirs is None:
        audio_dirs = collect_audio_dirs(roots)
    for _src_root, dirpath, audio in audio_dirs:
        for f in audio:
            filepath = os.path.join(dirpath, f)
            try:
                stat = os.stat(filepath)
            except OSError:
                continue
            t, rg, _values = read_tags_and_replaygain(filepath)
            rows[filepath] = {
                "path": filepath,
                "size": stat.st_size,
                "mtime": int(stat.st_mtime),
                "track": t.trackno,
                "rating": None if t.rating is None else round(t.rating, 2),
                "genre": t.genre,
                "year": t.year,
                "rg": (1 if rg.has_track_gain else 0, 1 if rg.has_album_gain else 0),
            }
            pbar.update(1)
    return rows


def _format_row(row: dict) -> str:
    rg = f"{row['rg'][0]}{row['rg'][1]}"
    cells = (
        _escape_tsv(str(row["path"])),
        str(row["size"]),
        str(row["mtime"]),
        "" if row["track"] is None else str(row["track"]),
        "" if row["rating"] is None else f"{row['rating']:.2f}",
        "" if row["genre"] is None else _escape_tsv(row["genre"]),
        "" if row["year"] is None else str(row["year"]),
        rg,
    )
    return "\t".join(cells)


def write_snapshot(
    root_dir: str | list[str],
    output_file: str,
    *,
    quiet: bool = False,
) -> int:
    """Write the library snapshot TSV (the --diff input) for one or more
    roots. Overwrites the target: snapshots are points in time, and a diff
    wants a fixed baseline, not an append log."""
    roots = as_roots(root_dir)
    # One walk serves both the total and the scan: count_audio_files plus
    # the scan's own walk used to walk the tree twice.
    audio_dirs = collect_audio_dirs(roots)
    total = sum(len(audio) for _r, _d, audio in audio_dirs)
    if not quiet:
        print(f"Snapshotting {total} audio files under: {', '.join(roots)}")
    pbar = _make_pbar(total, "Snapshotting library", quiet)
    rows = _snapshot_rows(roots, pbar, audio_dirs=audio_dirs)
    pbar.close()

    out_path = resolve_output(output_file)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open_report(out_path) as f:
        f.write("# lattice snapshot v1\n")
        f.write("\t".join(_SNAPSHOT_COLUMNS) + "\n")
        f.writelines(_format_row(rows[path]) + "\n" for path in sorted(rows))

    if not quiet:
        print(f"Snapshot ({len(rows)} files) written to: {out_path}")
    return 0


def _load_snapshot(path: str) -> dict[str, dict] | None:
    """Parse a snapshot TSV back into rows, or None when the file is not a
    lattice snapshot (wrong header) so a stray file never diffs as
    everything-removed."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    lines = [ln for ln in lines if ln.strip()]
    if not lines or lines[0] != "# lattice snapshot v1":
        return None
    if len(lines) < 2 or lines[1].split("\t") != list(_SNAPSHOT_COLUMNS):
        return None
    rows: dict[str, dict] = {}
    for line in lines[2:]:
        cells = line.split("\t")
        if len(cells) != len(_SNAPSHOT_COLUMNS):
            continue
        path = _unescape_tsv(cells[0])
        rg = cells[7]
        try:
            rows[path] = {
                "path": path,
                "size": int(cells[1]) if cells[1] else 0,
                "mtime": int(cells[2]) if cells[2] else 0,
                "track": int(cells[3]) if cells[3] else None,
                "rating": float(cells[4]) if cells[4] else None,
                "genre": _unescape_tsv(cells[5]) if cells[5] else None,
                "year": int(cells[6]) if cells[6] else None,
                "rg": (
                    int(rg[0]) if rg[:1].isdigit() else 0,
                    int(rg[1]) if rg[1:2].isdigit() else 0,
                ),
            }
        except ValueError:
            # A hand-edited or truncated snapshot skips the malformed row
            # (the wrong-column-count rows above already do), never raising
            # a traceback out of --diff.
            continue
    return rows


_TAG_LABELS = {
    "track": "track",
    "rating": "rating",
    "genre": "genre",
    "year": "year",
    "rg": "replaygain",
}


def _cell(value) -> str:
    if value is None:
        return "(none)"
    if isinstance(value, tuple):
        label = {0: "untagged", 1: "track only", 2: "album only", 3: "track+album"}
        return label.get(value[0] + 2 * value[1], str(value))
    return str(value)


def diff_snapshot(
    root_dir: str | list[str],
    snapshot_file: str,
    output_file: str,
    *,
    quiet: bool = False,
    _baseline_rows: dict[str, dict] | None = None,
) -> int:
    """Replay a snapshot against the current tree: MOVED (same size+mtime at
    a new path), RETAGGED (same path, changed tag fields, with old -> new per
    field; wins over RESIZED, since a retag usually changes the bytes too),
    RESIZED (same path, different bytes), then ADDED and REMOVED leftovers.
    The report is the whole point; nothing is written to the library."""
    roots = as_roots(root_dir)
    # Validate the snapshot before any walk: a typo'd --diff path must not
    # cost a full library scan before the refusal (issue #47). An injected
    # _baseline_rows (the ingest ritual's in-memory baseline) skips the read.
    baseline = (
        _baseline_rows if _baseline_rows is not None else _load_snapshot(snapshot_file)
    )
    if baseline is None:
        print(
            f"error: {snapshot_file} is not a lattice snapshot (missing the "
            "# lattice snapshot v1 header); run --snapshot first",
            file=sys.stderr,
        )
        return 2

    # One walk serves both the total and the scan, like --snapshot.
    audio_dirs = collect_audio_dirs(roots)
    total = sum(len(audio) for _r, _d, audio in audio_dirs)
    if not quiet:
        print(f"Diffing {total} audio files against {snapshot_file}")
    pbar = _make_pbar(total, "Diffing snapshot", quiet)
    current = _snapshot_rows(roots, pbar, audio_dirs=audio_dirs)
    pbar.close()

    moved: list[tuple[str, str]] = []
    retagged: list[tuple[str, list[str]]] = []
    resized: list[tuple[str, str, str]] = []
    added: list[str] = []
    removed: list[str] = []

    old_paths = set(baseline)
    new_paths = set(current)

    # Pair removed -> added on the move signature before classifying the
    # rest, so a rename is not reported as a removal plus an addition.
    removed_candidates = {
        p: baseline[p] for p in old_paths - new_paths if p not in current
    }
    # Move matching is O(R + A): index the added paths by the mv-only
    # signature instead of rescanning the list for every removed path (a
    # full-library genreMap diff at 20k tracks used to do ~400M comparisons).
    added_by_signature: dict[tuple[int, int], list[str]] = defaultdict(list)
    for p in new_paths - old_paths:
        row = current[p]
        added_by_signature[(row["size"], row["mtime"])].append(p)

    for old_path in sorted(removed_candidates):
        old_row = baseline[old_path]
        bucket = added_by_signature.get((old_row["size"], old_row["mtime"]))
        if bucket:
            match = bucket.pop(0)
            moved.append((old_path, match))
        else:
            removed.append(old_path)
    added.extend(sorted(p for bucket in added_by_signature.values() for p in bucket))

    for path in sorted(old_paths & new_paths):
        old_row, new_row = baseline[path], current[path]
        # Tag changes are the point of the diff, so they win the section:
        # a retag rewrites container metadata headers, so a retagged file's
        # size usually changes too, and sizing the section first used to
        # bury every retag behind RESIZED.
        changes = []
        for col in ("track", "rating", "genre", "year", "rg"):
            if old_row[col] != new_row[col]:
                changes.append(
                    f"{_TAG_LABELS[col]} {_cell(old_row[col])} -> {_cell(new_row[col])}"
                )
        if changes:
            retagged.append((path, changes))
        elif old_row["size"] != new_row["size"]:
            resized.append((path, str(old_row["size"]), str(new_row["size"])))

    out_path = resolve_output(output_file)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open_report(out_path) as f:
        f.write("SNAPSHOT DIFF REPORT\n")
        f.write(f"Snapshot: {snapshot_file}\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(
            f"Moved: {len(moved)}   Retagged: {len(retagged)}   "
            f"Resized: {len(resized)}   Added: {len(added)}   "
            f"Removed: {len(removed)}\n"
        )
        f.write("=" * 64 + "\n\n")

        if moved:
            f.write(f"MOVED ({len(moved)})\n")
            f.write("-" * 40 + "\n")
            for old_path, new_path in moved:
                f.write(f"  {relpath_under(old_path, roots)}\n")
                f.write(f"    -> {relpath_under(new_path, roots)}\n")
            f.write("\n")
        if retagged:
            f.write(f"RETAGGED ({len(retagged)})\n")
            f.write("-" * 40 + "\n")
            for path, changes in retagged:
                f.write(f"  {relpath_under(path, roots)}\n")
                f.writelines(f"    {change}\n" for change in changes)
            f.write("\n")
        if resized:
            f.write(f"RESIZED ({len(resized)})\n")
            f.write("-" * 40 + "\n")
            for path, old_size, new_size in resized:
                f.write(
                    f"  {relpath_under(path, roots)} ({old_size} -> {new_size} bytes)\n"
                )
            f.write("\n")
        if added:
            f.write(f"ADDED ({len(added)})\n")
            f.write("-" * 40 + "\n")
            for path in added:
                f.write(f"  {relpath_under(path, roots)}\n")
            f.write("\n")
        if removed:
            f.write(f"REMOVED ({len(removed)})\n")
            f.write("-" * 40 + "\n")
            for path in removed:
                f.write(f"  {relpath_under(path, roots)}\n")
            f.write("\n")
        if not any((moved, retagged, resized, added, removed)):
            f.write("No differences.\n\n")

    if not quiet:
        print(
            f"\nMoved: {len(moved)}  Retagged: {len(retagged)}  Resized: {len(resized)}  Added: {len(added)}  Removed: {len(removed)}"
        )
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")

    return 0


# =====================================
# Mode: Snapshot / diff (end)
# =====================================


# =====================================
# Mode: Library database export
# =====================================

# A SQLite snapshot of the library hierarchy (GENRE primary -> ARTIST ->
# ALBUM -> SONG), rebuilt wholesale on every run and never read back by
# lattice: the filesystem stays the only source of truth, and the database is
# a derived artifact like any report, one a SQL client (or duckdb's sqlite
# ATTACH) can interrogate without a bespoke flag per question. The hierarchy
# is wings-shaped: the album's dominant genre is primary, and album_genres
# carries the "/" split of every contributing directory's dominant genre as
# wing membership.

_EXPORT_DB_SCHEMA_VERSION = "1"

_EXPORT_DB_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE genres (genre_id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE artists (artist_id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE albums (
    album_id INTEGER PRIMARY KEY,
    artist_id INTEGER NOT NULL REFERENCES artists(artist_id),
    name TEXT NOT NULL,
    primary_genre_id INTEGER REFERENCES genres(genre_id),
    paths TEXT NOT NULL,
    year INTEGER,
    track_count INTEGER NOT NULL,
    total_duration_s REAL,
    has_embedded_art INTEGER NOT NULL,
    UNIQUE (artist_id, name)
);
CREATE TABLE album_genres (
    album_id INTEGER NOT NULL REFERENCES albums(album_id),
    genre_id INTEGER NOT NULL REFERENCES genres(genre_id),
    PRIMARY KEY (album_id, genre_id)
);
CREATE TABLE tracks (
    track_id INTEGER PRIMARY KEY,
    album_id INTEGER NOT NULL REFERENCES albums(album_id),
    path TEXT NOT NULL,
    filename TEXT NOT NULL,
    ext TEXT,
    title TEXT,
    artist TEXT,
    trackno INTEGER,
    genre TEXT,
    year INTEGER,
    rating REAL,
    duration_s REAL,
    bitrate_kbps INTEGER,
    rg_track_gain REAL,
    rg_album_gain REAL
);
CREATE INDEX idx_tracks_album ON tracks(album_id);
CREATE INDEX idx_albums_artist ON albums(artist_id);
CREATE INDEX idx_album_genres_genre ON album_genres(genre_id);
CREATE VIEW v_track AS
    SELECT t.*, a.name AS album, a.paths AS album_paths,
           ar.name AS album_artist, g.name AS primary_genre,
           a.year AS album_year
    FROM tracks t
    JOIN albums a ON a.album_id = t.album_id
    JOIN artists ar ON ar.artist_id = a.artist_id
    LEFT JOIN genres g ON g.genre_id = a.primary_genre_id;
"""


def _merge_album_dirs(album_dirs: list[_AlbumDir]) -> dict:
    """Collapse scan output to one record per (artist, album), extending songs
    and deduplicating contributing paths exactly like the wings writer."""
    merged: dict[tuple[str, str], dict] = {}
    for ad in album_dirs:
        rec = merged.setdefault(
            (ad.artist, ad.album),
            {"paths": [], "songs": [], "dir_genres": []},
        )
        if ad.path not in rec["paths"]:
            rec["paths"].append(ad.path)
        rec["songs"].extend(ad.songs)
        rec["dir_genres"].append(ad.genre)
    return merged


def _album_wing_genres(dir_genres: list[str]) -> dict[str, int]:
    """Wing membership counts: every contributing directory's dominant genre,
    split on "/", one count per (directory, genre) the way --all-wings buckets
    the album into each wing. Empty result means the album belongs to no wing."""
    counts: dict[str, int] = defaultdict(int)
    for genre_str in dir_genres:
        for genre in (g.strip() for g in (genre_str or "").split("/") if g.strip()):
            counts[genre] += 1
    return dict(counts)


def _populate_export_db(
    conn: sqlite3.Connection,
    roots: list[str],
    layout: str,
    album_dirs: list[_AlbumDir],
    total_files: int,
) -> dict[str, int]:
    """Insert every row in one transaction; returns the entity counts the run
    summary prints. RG values cost one extra open per file, the same pattern
    the snapshot writer pays."""
    merged = _merge_album_dirs(album_dirs)
    cur = conn.cursor()
    cur.execute("BEGIN")
    genre_ids: dict[str, int] = {}
    artist_ids: dict[str, int] = {}

    def genre_id(name: str) -> int:
        gid = genre_ids.get(name)
        if gid is None:
            cur.execute("INSERT INTO genres(name) VALUES (?)", (name,))
            gid = cur.lastrowid
            genre_ids[name] = gid
        return gid

    def artist_id(name: str) -> int:
        aid = artist_ids.get(name)
        if aid is None:
            cur.execute("INSERT INTO artists(name) VALUES (?)", (name,))
            aid = cur.lastrowid
            artist_ids[name] = aid
        return aid

    for (artist, album), rec in merged.items():
        songs = rec["songs"]
        wing = _album_wing_genres(rec["dir_genres"])
        primary = _most_common(wing, "")
        years = defaultdict(int)
        durations: list[float] = []
        for _f, _p, t, _rg in songs:
            if t.year is not None:
                years[t.year] += 1
            if t.duration_s is not None:
                durations.append(t.duration_s)
        cur.execute(
            "INSERT INTO albums (artist_id, name, primary_genre_id, paths,"
            " year, track_count, total_duration_s, has_embedded_art)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                artist_id(artist),
                album,
                genre_id(primary) if primary else None,
                "; ".join(rec["paths"]),
                _most_common(years, None),
                len(songs),
                sum(durations) if durations else None,
                int(any(_has_embedded_art(p) for p in rec["paths"])),
            ),
        )
        album_id = cur.lastrowid
        for gid in sorted(genre_id(g) for g in wing):
            cur.execute(
                "INSERT INTO album_genres (album_id, genre_id) VALUES (?, ?)",
                (album_id, gid),
            )
        for filename, filepath, t, (track_gain, album_gain) in songs:
            cur.execute(
                "INSERT INTO tracks (album_id, path, filename, ext, title,"
                " artist, trackno, genre, year, rating, duration_s,"
                " bitrate_kbps, rg_track_gain, rg_album_gain)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    album_id,
                    filepath,
                    filename,
                    os.path.splitext(filename)[1].lower().strip("."),
                    t.title,
                    t.artist,
                    t.trackno,
                    t.genre,
                    t.year,
                    t.rating,
                    t.duration_s,
                    t.bitrate_kbps,
                    track_gain,
                    album_gain,
                ),
            )

    cur.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        [
            ("generated_at", datetime.now(timezone.utc).isoformat(timespec="seconds")),
            ("lattice_version", VERSION),
            ("schema_version", _EXPORT_DB_SCHEMA_VERSION),
            ("roots", ", ".join(roots)),
            ("layout", layout),
            ("file_count", str(total_files)),
        ],
    )
    return {
        "albums": len(merged),
        "artists": len(artist_ids),
        "genres": len(genre_ids),
        "tracks": sum(len(rec["songs"]) for rec in merged.values()),
    }


def write_export_db(
    root_dir: str | list[str],
    output_file: str,
    *,
    layout: str = "{artist}/{album}",
    quiet: bool = False,
    where=None,
) -> int:
    """Export the library hierarchy into a SQLite database, rebuilt wholesale
    on every run. `--output PATH` is required: binary bytes have no stdout
    report, so a missing or '-' target refuses with exit 2. The build goes to
    a temp file beside the target and os.replace()s into place only after the
    schema and an integrity_check both pass, so a failed or interrupted build
    never damages the previous export."""
    roots = as_roots(root_dir)
    if not output_file or resolve_output(output_file) == STDOUT_REPORT:
        print(
            "error: --exportDb writes a binary database; --output PATH is required (no stdout form)",
            file=sys.stderr,
        )
        return 2
    if os.path.isdir(output_file):
        # Fail before the library scan: the old order spent a full walk to
        # reach the sqlite open's IsADirectoryError (issue #47).
        print(
            f"error: --exportDb output {output_file} is a directory; pass a file path",
            file=sys.stderr,
        )
        return 2

    # One walk serves both the total and the scan, like --snapshot.
    audio_dirs = collect_audio_dirs(roots)
    total_files = sum(len(audio) for _r, _d, audio in audio_dirs)
    if not quiet:
        print(f"Found {total_files} audio files to process under: {', '.join(roots)}\n")

    pbar = _make_pbar(total_files, "Scanning library", quiet)
    album_dirs = _scan_album_dirs(
        roots, layout, pbar, where=where, audio_dirs=audio_dirs
    )
    pbar.close()

    if where is not None and not quiet:
        # The DB describes the matched subset; the stdout line must not read
        # as a whole-library export (issue #50, matching run_stats' wording).
        matched = sum(len(ad.songs) for ad in album_dirs)
        print(
            f"--where scoped: {matched} of {total_files} files made it into the export"
        )

    out_path = resolve_output(output_file)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    tmp_path = f"{out_path}.tmp-{os.getpid()}"

    try:
        conn = sqlite3.connect(tmp_path)
        try:
            conn.executescript(_EXPORT_DB_SCHEMA)
            counts = _populate_export_db(conn, roots, layout, album_dirs, total_files)
            conn.commit()
            verdict = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if verdict != "ok":
                raise RuntimeError(f"export db failed integrity_check: {verdict}")
        finally:
            conn.close()
        os.replace(tmp_path, out_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise

    if not quiet:
        print(
            f"Exported {counts['tracks']} tracks across {counts['albums']} albums "
            f"({counts['artists']} artists, {counts['genres']} genres) to: {out_path}"
        )
    return 0


# =====================================
# Mode: Library database export (end)
# =====================================
