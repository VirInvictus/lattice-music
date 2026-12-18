import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Sequence
from difflib import SequenceMatcher
from typing import NamedTuple

from vir_tui import core as ui

from lattice.config import (
    AUDIO_EXTENSIONS,
    get_layout,
)
from lattice.modes.artwork import _get_image_size, _has_embedded_art
from lattice.modes.playlists import _find_playlists, check_playlist
from lattice.norm import QUOTE_DASH_FOLD as _NORM_QUOTE_DASH_FOLD
from lattice.tags import (
    HAVE_MUTAGEN_BASE,
    HAVE_MUTAGEN_MP3,
    MUTAGEN_ID3,
    MUTAGEN_MP3,
    ReplayGainStatus,
    TagBundle,
    read_replaygain,
    read_tags_and_replaygain,
    read_replaygain_values_with_convention,
)
from lattice.utils import (
    STDOUT_REPORT,
    _find_cover_file,
    _make_pbar,
    as_roots,
    count_audio_files,
    is_audio,
    iter_audio_dirs,
    json_report,
    map_concurrent,
    open_report,
    read_tags_concurrent,
    relpath_under,
    resolve_output,
    collect_audio_dirs,
)

# =====================================
# Mode: Duplicate detection
# =====================================

# The duplicate key folds quote/dash variants through the shared rules engine
# (lattice.norm, promoted from the cleaner in 5.0.0; this file used to carry a
# hand-mirrored copy of the table).
_QUOTE_DASH_FOLD = _NORM_QUOTE_DASH_FOLD

_WS_RUN = re.compile(r"\s+")
_PAREN_TAIL = re.compile(r"\s*[\(\[][^\(\[\)\]]*[\)\]]\s*$")
_FEAT = re.compile(r"\s+(?:feat\.?|featuring|ft\.?)\s+.+$", re.IGNORECASE)


def _norm_key(s: str | None) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s)
    for k, v in _QUOTE_DASH_FOLD.items():
        s = s.replace(k, v)
    return _WS_RUN.sub(" ", s).strip().lower()


def _loose_key(s: str | None) -> str:
    """`_norm_key` plus stripping of trailing parentheticals and 'feat.' clauses;
    used only for fuzzy similarity matching, not exact lookup."""
    s = _norm_key(s)
    if not s:
        return ""
    s = _FEAT.sub("", s)
    while True:
        new = _PAREN_TAIL.sub("", s).strip()
        if new == s:
            break
        s = new
    return s


class _DirInfo(NamedTuple):
    path: str
    artist: str
    album: str
    norm_artist: str
    norm_album: str
    loose_album: str
    total_bytes: int
    formats: dict[str, int]
    fmt_bitrate: dict[str, int]
    files: list[tuple[str, TagBundle, int]]


def _aggregate_dir(
    dirpath: str, audio_files: list[str], tag_cache: dict[str, TagBundle]
) -> _DirInfo:
    files: list[tuple[str, TagBundle, int]] = []
    artists: Counter = Counter()
    albums: Counter = Counter()
    formats: Counter = Counter()
    fmt_kbps: dict[str, list[int]] = defaultdict(list)
    total_bytes = 0

    for fname in audio_files:
        fpath = os.path.join(dirpath, fname)
        t = tag_cache[fpath]
        try:
            sz = os.path.getsize(fpath)
        except OSError:
            sz = 0
        ext = os.path.splitext(fname)[1].lower()
        total_bytes += sz
        files.append((fname, t, sz))
        formats[ext] += 1
        if t.bitrate_kbps:
            fmt_kbps[ext].append(t.bitrate_kbps)
        if t.artist:
            artists[t.artist] += 1
        if t.album:
            albums[t.album] += 1

    artist = (
        artists.most_common(1)[0][0]
        if artists
        else os.path.basename(os.path.dirname(dirpath))
    )
    album = albums.most_common(1)[0][0] if albums else os.path.basename(dirpath)

    fmt_bitrate = {ext: int(sum(v) / len(v)) for ext, v in fmt_kbps.items() if v}

    return _DirInfo(
        path=dirpath,
        artist=artist,
        album=album,
        norm_artist=_norm_key(artist),
        norm_album=_norm_key(album),
        loose_album=_loose_key(album),
        total_bytes=total_bytes,
        formats=dict(formats),
        fmt_bitrate=fmt_bitrate,
        files=files,
    )


def _fmt_size(n: int) -> str:
    f = float(n)
    for unit in ("B", "KB", "MB"):
        if f < 1024:
            return f"{int(f)} B" if unit == "B" else f"{f:.1f} {unit}"
        f /= 1024
    return f"{f:.1f} GB"


def _fmt_duration(secs: float | None) -> str:
    if not secs:
        return "--:--"
    m, s = divmod(int(secs), 60)
    return f"{m}:{s:02d}"


def _fmt_dir_summary(d: _DirInfo, roots: list[str]) -> str:
    rel = relpath_under(d.path, roots)
    parts = []
    for ext in sorted(d.formats):
        count = d.formats[ext]
        br = d.fmt_bitrate.get(ext)
        tag = ext.lstrip(".")
        parts.append(f"{tag}×{count} {br}kbps" if br else f"{tag}×{count}")
    fmt_str = ", ".join(parts)
    return f"       {rel}/  [{fmt_str}]  {_fmt_size(d.total_bytes)}"


def _section_exact(dirs: list[_DirInfo], roots: list[str], out) -> tuple[int, set]:
    groups: dict[tuple[str, str], list[_DirInfo]] = defaultdict(list)
    for d in dirs:
        # Require both keys non-empty: grouping folders by ("metallica", "")
        # would mass-match every album-less folder for that artist.
        if not d.norm_artist or not d.norm_album:
            continue
        groups[(d.norm_artist, d.norm_album)].append(d)
    dupes = {k: v for k, v in groups.items() if len(v) > 1}
    if not dupes:
        out.write("[EXACT ALBUM DUPLICATES]    (none)\n\n")
        return 0, set()
    total_dirs = sum(len(v) for v in dupes.values())
    out.write(
        f"[EXACT ALBUM DUPLICATES]    ({len(dupes)} album(s), {total_dirs} directories)\n\n"
    )
    for i, (_, locs) in enumerate(
        sorted(dupes.items(), key=lambda kv: (kv[0][0], kv[0][1])), 1
    ):
        first = locs[0]
        out.write(f"  {i}. {first.artist} — {first.album}\n")
        for d in sorted(locs, key=lambda x: x.path):
            out.write(_fmt_dir_summary(d, roots) + "\n")
        out.write("\n")
    return len(dupes), set(dupes.keys())


def _section_multiformat(dirs: list[_DirInfo], roots: list[str], out) -> int:
    # Each value: ext -> (filename, size, tag_title, original_stem)
    hits: list[
        tuple[
            _DirInfo,
            dict[
                tuple[int | None, str],
                dict[str, tuple[str, int, str | None, str]],
            ],
        ]
    ] = []
    for d in dirs:
        if len(d.formats) < 2:
            continue
        by_key: dict[
            tuple[int | None, str], dict[str, tuple[str, int, str | None, str]]
        ] = defaultdict(dict)
        for fname, t, sz in d.files:
            ext = os.path.splitext(fname)[1].lower()
            stem = os.path.splitext(fname)[0]
            title_for_key = t.title or stem
            key = (t.trackno, _norm_key(title_for_key))
            by_key[key][ext] = (fname, sz, t.title, stem)
        matched = {k: v for k, v in by_key.items() if len(v) > 1}
        if matched:
            hits.append((d, matched))

    if not hits:
        out.write("[WITHIN-DIRECTORY MULTI-FORMAT]    (none)\n\n")
        return 0

    out.write(f"[WITHIN-DIRECTORY MULTI-FORMAT]    ({len(hits)} directories)\n\n")
    for i, (d, matched) in enumerate(sorted(hits, key=lambda x: x[0].path), 1):
        rel = relpath_under(d.path, roots)
        out.write(f"  {i}. {rel}/\n")
        for (trackno, _title_key), fmts in sorted(
            matched.items(),
            key=lambda x: (x[0][0] if x[0][0] is not None else 9999, x[0][1]),
        ):
            # Prefer a tag title; otherwise fall back to one of the original
            # filename stems (case-preserved), never the lowercased key.
            display_title = (
                next((info[2] for info in fmts.values() if info[2]), None)
                or next(iter(fmts.values()))[3]
            )
            tn = f"{trackno:02d}" if trackno else "--"
            out.write(f"       track {tn}  {display_title}\n")
            for ext in sorted(fmts):
                fname, sz, _, _ = fmts[ext]
                out.write(
                    f"           {ext.lstrip('.'):<5} {fname}  ({_fmt_size(sz)})\n"
                )
        out.write("\n")
    return len(hits)


def _section_similar(
    dirs: list[_DirInfo],
    exact_keys: set,
    roots: list[str],
    out,
    threshold: float = 0.85,
) -> int:
    by_artist: dict[str, list[_DirInfo]] = defaultdict(list)
    for d in dirs:
        if not d.norm_artist:
            continue
        if (d.norm_artist, d.norm_album) in exact_keys:
            continue
        if not d.loose_album:
            continue
        by_artist[d.norm_artist].append(d)

    pairs: list[tuple[float, _DirInfo, _DirInfo]] = []
    for items in by_artist.values():
        if len(items) < 2:
            continue
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                if a.loose_album == b.loose_album:
                    ratio = 1.0
                else:
                    ratio = SequenceMatcher(None, a.loose_album, b.loose_album).ratio()
                if ratio >= threshold:
                    pairs.append((ratio, a, b))

    if not pairs:
        out.write(
            f"[SIMILAR-NAME CANDIDATES]    (threshold ≥ {threshold:.2f}, none)\n\n"
        )
        return 0

    pairs.sort(key=lambda x: (-x[0], x[1].norm_artist, x[1].norm_album))
    out.write(
        f"[SIMILAR-NAME CANDIDATES]    "
        f"(threshold ≥ {threshold:.2f}, {len(pairs)} pair(s))\n\n"
    )
    for i, (ratio, a, b) in enumerate(pairs, 1):
        out.write(f"  {i}. [{ratio:.2f}]  {a.artist}\n")
        out.write(f'       "{a.album}"  ({relpath_under(a.path, roots)})\n')
        out.write(f'       "{b.album}"  ({relpath_under(b.path, roots)})\n')
        out.write("\n")
    return len(pairs)


def _cluster_by_duration(
    entries: Sequence[tuple[_DirInfo, str, TagBundle]], delta: float
) -> list[list[tuple[_DirInfo, str, TagBundle]]]:
    """Partition `entries` into duration-clusters where each cluster's spread
    fits within `delta` seconds. Greedy: a new cluster starts when the next
    entry exceeds `delta` past the cluster's first entry. Entries with no
    duration form one best-effort cluster. Returns only clusters with 2+
    entries spanning 2+ distinct directories — so a studio cluster and a
    live cluster for the same title each surface separately."""
    durs = [(e, e[2].duration_s) for e in entries if e[2].duration_s is not None]
    no_dur = [e for e in entries if e[2].duration_s is None]

    clusters: list[list[tuple[_DirInfo, str, TagBundle]]] = []
    if durs:
        durs.sort(key=lambda x: x[1])
        current = [durs[0][0]]
        anchor = durs[0][1]
        for entry, dur in durs[1:]:
            if dur - anchor <= delta:
                current.append(entry)
            else:
                clusters.append(current)
                current = [entry]
                anchor = dur
        clusters.append(current)
    if len(no_dur) >= 2:
        clusters.append(no_dur)

    return [c for c in clusters if len(c) >= 2 and len({e[0].path for e in c}) >= 2]


def _section_track_dupes(
    dirs: list[_DirInfo], roots: list[str], out, duration_delta: float = 2.0
) -> int:
    track_map: dict[tuple[str, str], list[tuple[_DirInfo, str, TagBundle]]] = (
        defaultdict(list)
    )
    for d in dirs:
        for fname, t, _sz in d.files:
            artist_src = t.artist or d.artist
            title_src = t.title
            if not artist_src or not title_src:
                continue
            key = (_norm_key(artist_src), _norm_key(title_src))
            if not key[0] or not key[1]:
                continue
            track_map[key].append((d, fname, t))

    hits: list[tuple[tuple[str, str], list[tuple[_DirInfo, str, TagBundle]]]] = []
    for key, entries in track_map.items():
        if len({e[0].path for e in entries}) < 2:
            continue
        for cluster in _cluster_by_duration(entries, duration_delta):
            hits.append((key, cluster))

    if not hits:
        out.write(
            f"[TRACK-LEVEL DUPLICATES]    "
            f"(duration delta ≤ {duration_delta:.0f}s, none)\n\n"
        )
        return 0

    hits.sort(key=lambda x: (x[0][0], x[0][1]))
    out.write(
        f"[TRACK-LEVEL DUPLICATES]    "
        f"(duration delta ≤ {duration_delta:.0f}s, {len(hits)} track(s))\n\n"
    )
    for i, (_, entries) in enumerate(hits, 1):
        first_d, first_fname, first_t = entries[0]
        artist_display = first_t.artist or first_d.artist
        title_display = first_t.title or os.path.splitext(first_fname)[0]
        out.write(
            f"  {i}. {artist_display} — {title_display}  ({len(entries)} copies)\n"
        )
        for d, fname, t in sorted(entries, key=lambda e: e[0].path):
            rel = relpath_under(os.path.join(d.path, fname), roots)
            dur = _fmt_duration(t.duration_s)
            br = f"{t.bitrate_kbps}kbps" if t.bitrate_kbps else "--"
            out.write(f"       {rel}    {dur}  {br}\n")
        out.write("\n")
    return len(hits)


def _scope_note(matched: int | None, total: int) -> str:
    """The scoped-count suffix matching run_stats' wording, present only when
    a --where rule actually scoped the run (issue #50: the audits used to
    print whole-library totals under --where, making scoped reports read as
    unscoped)."""
    if matched is None:
        return ""
    return f" (--where scoped: {matched} of {total} files)"


def run_duplicates(
    root: str | list[str],
    output: str,
    *,
    quiet: bool = False,
    where=None,
    json_mode: bool = False,
    fail_on_findings: bool = False,
) -> int:
    """Detect duplicate albums, within-folder multi-format duplicates, similar
    album names, and track-level cross-library duplicates. Emits a single
    sectioned text report. With several roots, duplicates are detected across
    them (e.g. the same album living in two separate libraries)."""
    if not HAVE_MUTAGEN_BASE:
        print("ERROR: mutagen is required for duplicate detection.", file=sys.stderr)
        return 2

    roots = as_roots(root)
    if not quiet and not json_mode:
        print(f"Scanning for duplicates under: {', '.join(roots)}")

    total = count_audio_files(roots)
    pbar = _make_pbar(total, "Reading tags", quiet)

    scoped_matched: int | None = None if where is None else 0

    dirs: list[_DirInfo] = []
    for _src_root, dirpath, _subdirs, files in iter_audio_dirs(roots):
        audio_files = sorted(f for f in files if is_audio(f))
        if not audio_files:
            continue
        paths = [os.path.join(dirpath, fname) for fname in audio_files]
        # Read this directory's tags concurrently. The dict is local to the
        # iteration, so the library's tags are never held twice — they live on
        # only in each _DirInfo (which the later sections need anyway).
        tags = read_tags_concurrent(paths, pbar=pbar)
        if where is not None and not any(where(t) for t in tags.values()):
            continue  # album-granular: a where matching any track selects it
        if scoped_matched is not None:
            scoped_matched += len(tags)
        dirs.append(_aggregate_dir(dirpath, audio_files, tags))

    pbar.close()

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    if json_mode:
        # The section helpers detect and render in one pass; the machine
        # shape is counts-only (the text report carries the items), so the
        # sections render into a sink and the counts feed the envelope.
        import io

        sink = io.StringIO()
        exact_count, exact_keys = _section_exact(dirs, roots, sink)
        mf_count = _section_multiformat(dirs, roots, sink)
        sim_count = _section_similar(dirs, exact_keys, roots, sink)
        trk_count = _section_track_dupes(dirs, roots, sink)
        dup_findings = exact_count + mf_count + sim_count + trk_count
        with open_report(out_path) as f:
            f.write(
                json_report(
                    "duplicates",
                    roots,
                    dup_findings,
                    {
                        "directories": len(dirs),
                        "audio_files": total,
                        "exact_albums": exact_count,
                        "within_folder_multiformat": mf_count,
                        "similar_names": sim_count,
                        "track_level": trk_count,
                    },
                )
            )
        if not quiet and out_path != "-":
            if out_path != STDOUT_REPORT:
                print(f"Report written to: {out_path}")
        return 1 if (fail_on_findings and dup_findings) else 0

    with open_report(out_path) as f:
        f.write("DUPLICATE REPORT\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(
            f"Directories: {len(dirs)}    Audio files: {total}"
            f"{_scope_note(scoped_matched, total)}\n"
        )
        f.write("=" * 70 + "\n\n")

        exact_count, exact_keys = _section_exact(dirs, roots, f)
        mf_count = _section_multiformat(dirs, roots, f)
        sim_count = _section_similar(dirs, exact_keys, roots, f)
        trk_count = _section_track_dupes(dirs, roots, f)

    if not quiet:
        if out_path != STDOUT_REPORT:
            print(f"\nReport written to: {out_path}")
        print(f"  Exact album duplicates:       {exact_count}")
        print(f"  Within-folder multi-format:   {mf_count}")
        print(f"  Similar-name candidates:      {sim_count}")
        print(f"  Track-level duplicates:       {trk_count}")
    dup_total = exact_count + mf_count + sim_count + trk_count
    return 1 if (fail_on_findings and dup_total) else 0


# =====================================
# Mode: Content-hash audio duplicates
# =====================================

# Raw head/tail sample size, and the streaming chunk size.
DUPES_SAMPLE_BYTES = 64 * 1024
_DUPES_CHUNK = 1024 * 1024

# Extensions whose audio region can be located exactly by parsing (never
# trusting) the tag containers: MP3 skips ID3v2/ID3v1/APEv2, FLAC skips its
# metadata blocks, M4A hashes only mdat boxes. Everything else falls back to
# raw head/tail byte samples, which survive a rename but only some retags.
_AUDIO_REGION_EXTS = {".mp3", ".flac", ".m4a"}

_APE_HAS_HEADER = 0x80000000


class _FileSig(NamedTuple):
    path: str
    size: int
    full: str  # sha256 over the whole file
    stream: str  # sha256 over the audio region(s); "" when not computable
    head: str  # sha256 over the raw first DUPES_SAMPLE_BYTES bytes
    tail: str  # sha256 over the last bytes, trailing tag containers stripped
    error: str  # "" or why the file could not be read


class _BufReader:
    """seek/read over an in-memory buffer, so the tail-sample strip runs
    through the same code as the file-backed one."""

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def seek(self, off: int) -> None:
        self.pos = off

    def read(self, n: int) -> bytes:
        out = self.data[self.pos : self.pos + n]
        self.pos += n
        return out


def _trailing_tags_len(reader, size: int) -> int:
    """Byte length of the well-formed ID3v1/APEv2 containers stacked at the
    end of `size` bytes (ID3v1 last, APEv2 before it, either optional; both
    are the tags this mode exists to see past). Every claim is end-anchored
    and bounded by `size`; a malformed or oversized claim simply counts as
    audio and returns shorter, so the strip can never cut into real audio
    beyond the bounds it proved."""
    cut = 0
    for _ in range(4):  # at most a couple of stacked containers
        if size - cut >= 128:
            reader.seek(size - cut - 128)
            if reader.read(3) == b"TAG":
                cut += 128
                continue
        if size - cut >= 32:
            reader.seek(size - cut - 32)
            footer = reader.read(32)
            if footer[:8] == b"APETAGEX":
                tag_size, _items, flags = struct.unpack("<III", footer[12:24])
                total = tag_size + (32 if flags & _APE_HAS_HEADER else 0)
                if 32 < total <= size - cut:
                    cut += total
                    continue
        break
    return cut


def _audio_regions(fh, ext: str, size: int) -> list[tuple[int, int]] | None:
    """(start, end) byte ranges holding the audio stream, or None when the
    container cannot be trusted enough to locate them (the caller then falls
    back to the raw head/tail samples). Every parse is bounded by `size`; a
    malformed claim means None, never a wrong range."""
    try:
        if ext == ".mp3":
            fh.seek(0)
            head = fh.read(10)
            if len(head) >= 3 and head[:3] == b"ID3":
                end = 10 + (head[6] << 21) + (head[7] << 14) + (head[8] << 7) + head[9]
                if head[5] & 0x10:
                    end += 10  # a footer mirrors the header
                if not 10 < end < size:
                    return None
                start = end
            else:
                # Raw MPEG frames (no ID3v2 header, maybe ID3v1/APE trailing
                # tags): the stream starts at byte 0, so a headerless copy
                # can still stream-match its tagged twin.
                start = 0
            audio_end = size - _trailing_tags_len(fh, size)
            if audio_end <= start:
                return None
            return [(start, audio_end)]
        if ext == ".flac":
            fh.seek(0)
            if fh.read(4) != b"fLaC":
                return None
            pos = 4
            for _ in range(64):  # block count is small; longer is malformed
                fh.seek(pos)
                header = fh.read(4)
                if len(header) < 4:
                    return None
                pos += 4 + int.from_bytes(header[1:4], "big")
                if pos >= size:
                    return None  # metadata reaches EOF: no audio to hash
                if header[0] & 0x80:
                    return [(pos, size)]
            return None
        if ext == ".m4a":
            regions: list[tuple[int, int]] = []
            pos = 0
            for _ in range(64):
                if pos >= size:
                    break
                fh.seek(pos)
                header = fh.read(16)
                if len(header) < 8:
                    return None
                box = int.from_bytes(header[:4], "big")
                hdr = 8
                if box == 1:
                    if len(header) < 16:
                        return None
                    box = int.from_bytes(header[8:16], "big")
                    hdr = 16
                elif box == 0:
                    box = size - pos  # a to-EOF box
                if box < hdr or pos + box > size:
                    return None
                if header[4:8] == b"mdat":
                    regions.append((pos + hdr, pos + box))
                pos += box
            else:
                return None  # walk hit its bound before EOF: malformed
            return regions or None
    except OSError:
        return None
    return None


def _fingerprint_file(path: str) -> _FileSig:
    """One pass over the file for the full sha256, the head sample, the tail
    sample, and (when the container is one we can parse) the audio-stream
    sha256 over the located region(s). Read errors come back in `error`
    rather than raising, so one unreadable file cannot kill a library run."""
    ext = os.path.splitext(path)[1].lower()
    try:
        size = os.path.getsize(path)
        regions: list[tuple[int, int]] | None = None
        if ext in _AUDIO_REGION_EXTS and size > 0:
            with open(path, "rb") as fh:
                regions = _audio_regions(fh, ext, size)
            if regions and sum(end - start for start, end in regions) == 0:
                regions = None

        h_full = hashlib.sha256()
        h_stream = hashlib.sha256() if regions else None
        h_head = hashlib.sha256()
        tail_buf = bytearray()
        pos = 0
        with open(path, "rb") as fh:
            while chunk := fh.read(_DUPES_CHUNK):
                h_full.update(chunk)
                if pos < DUPES_SAMPLE_BYTES:
                    h_head.update(chunk[: DUPES_SAMPLE_BYTES - pos])
                tail_buf.extend(chunk)
                if len(tail_buf) > DUPES_SAMPLE_BYTES:
                    del tail_buf[: len(tail_buf) - DUPES_SAMPLE_BYTES]
                if h_stream is not None:
                    chunk_end = pos + len(chunk)
                    while regions and regions[0][1] <= pos:
                        regions.pop(0)
                    for start, end in regions or ():
                        if start >= chunk_end:
                            break
                        lo = max(pos, start)
                        hi = min(chunk_end, end)
                        if hi > lo:
                            h_stream.update(chunk[lo - pos : hi - pos])
                pos += len(chunk)

        tail = bytes(tail_buf)
        strip = _trailing_tags_len(_BufReader(tail), len(tail))
        h_tail = hashlib.sha256(tail[: len(tail) - strip])
        return _FileSig(
            path=path,
            size=size,
            full=h_full.hexdigest(),
            stream=h_stream.hexdigest() if h_stream else "",
            head=h_head.hexdigest(),
            tail=h_tail.hexdigest(),
            error="",
        )
    except OSError as e:
        return _FileSig(
            path=path, size=0, full="", stream="", head="", tail="", error=str(e)
        )


def _sig_section(
    out, title: str, groups: list[list[_FileSig]], roots
) -> tuple[int, int]:
    files = sum(len(g) for g in groups)
    if not groups:
        out.write(f"[{title}]    (none)\n\n")
        return 0, 0
    out.write(f"[{title}]    ({len(groups)} group(s), {files} file(s))\n\n")
    for i, group in enumerate(sorted(groups, key=lambda g: g[0].path), 1):
        first = min(group, key=lambda s: s.path)
        out.write(f"  {i}. {relpath_under(os.path.dirname(first.path), roots)}/\n")
        for s in sorted(group, key=lambda x: x.path):
            out.write(
                f"       {relpath_under(s.path, roots)}    ({_fmt_size(s.size)})\n"
            )
        out.write("\n")
    return len(groups), files


def run_audio_dupes(root: str | list[str], output: str, *, quiet: bool = False) -> int:
    """Content-hash duplicate detection: the byte-level complement to
    `--duplicates` (which keys on tags, names, and sizes). Tags are never
    read; the report is purely byte-level, so it also works without mutagen.

    Three matching tiers, each a sha256:
      exact   the whole file byte for byte (a renamed or copied dupe);
      stream  the audio region only, located by parsing the container's tag
              boundaries (MP3: ID3v2 head plus trailing ID3v1/APEv2; FLAC:
              metadata blocks; M4A: the mdat boxes), so files that differ
              only in their tags match here;
      sample  for the formats without a parsed region, the raw first and
              last 64KB: a cheap fingerprint that survives a rename, and
              survives a retag when the tags stay out of the sampled bytes.
    Never matches across encodings: a FLAC and the MP3 made from it are
    different bytes and are not reported."""
    roots = as_roots(root)
    if not quiet:
        print(f"Hashing audio under: {', '.join(roots)}")

    paths = [
        os.path.join(dirpath, f)
        for _src_root, dirpath, _dirs, files in iter_audio_dirs(roots)
        for f in sorted(files)
        if is_audio(f)
    ]
    pbar = _make_pbar(len(paths), "Hashing audio", quiet)
    sigs = list(map_concurrent(_fingerprint_file, paths, pbar=pbar).values())
    pbar.close()
    sigs.sort(key=lambda s: s.path)

    readable = [s for s in sigs if not s.error]
    errors = [s for s in sigs if s.error]

    by_full: dict[str, list[_FileSig]] = defaultdict(list)
    for s in readable:
        by_full[s.full].append(s)
    exact = [g for g in by_full.values() if len(g) > 1]
    exact_fulls = {s.full for g in exact for s in g}

    by_stream: dict[str, list[_FileSig]] = defaultdict(list)
    by_sample: dict[tuple[str, str], list[_FileSig]] = defaultdict(list)
    seen_full: set[str] = set()
    for s in readable:
        if s.full in exact_fulls:
            # Byte-identical files already report as one EXACT group; keep a
            # single representative here so a retagged twin of the same
            # audio can still pair in the stream/sample sections. Dropping
            # every exact member used to leave a lone retagged copy in its
            # group (len == 1) and hid the relationship entirely.
            if s.full in seen_full:
                continue
            seen_full.add(s.full)
        if s.stream:
            by_stream[s.stream].append(s)
        else:
            by_sample[(s.head, s.tail)].append(s)
    streams = [g for g in by_stream.values() if len({s.full for s in g}) > 1]
    samples = [g for g in by_sample.values() if len({s.full for s in g}) > 1]

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    with open_report(out_path) as f:
        f.write("AUDIO DUPLICATE REPORT\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(
            f"Files: {len(readable)} readable, {len(errors)} unreadable    "
            f"Samples: first/last {_fmt_size(DUPES_SAMPLE_BYTES)}\n"
        )
        f.write("=" * 70 + "\n\n")

        _sig_section(f, "EXACT DUPLICATES", exact, roots)
        _sig_section(f, "AUDIO-STREAM MATCHES", streams, roots)
        _sig_section(f, "SAMPLED CONTENT MATCHES", samples, roots)

        if errors:
            f.write(f"[UNREADABLE FILES]    ({len(errors)})\n\n")
            for s in errors:
                f.write(f"       {relpath_under(s.path, roots)}    ({s.error})\n")
            f.write("\n")

    if not quiet:
        print(f"\nHashed {len(readable)} files ({len(errors)} unreadable).")
        print(f"  Exact duplicates:      {len(exact)} group(s)")
        print(f"  Audio-stream matches:  {len(streams)} group(s)")
        print(f"  Sampled matches:       {len(samples)} group(s)")
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")
    return 0


# =====================================
# Mode: Library health score
# =====================================

# Deduction weights per album out of 100: tags 40, ReplayGain 30, art 20,
# bitrate 10. The buckets reuse the facts the other audits report, so the
# score is an aggregation, not a new lens.
_HEALTH_TAG_WEIGHT = 4  # per missing core field (title/artist/track/genre)
_HEALTH_TAG_CAP = 40
_HEALTH_RG_WEIGHT = 30  # proportional to track-gain coverage
_HEALTH_ART_SMALL_COVER = 8  # folder cover below the resolution floor
_HEALTH_ART_EMBEDDED_ONLY = 12  # art only inside the audio files
_HEALTH_ART_NONE = 20
_HEALTH_BITRATE_WEIGHT = 2  # per file below the floor
_HEALTH_BITRATE_CAP = 10


def _health_grade(score: int) -> str:
    if score >= 90:
        return "A"
    if score >= 75:
        return "B"
    if score >= 50:
        return "C"
    return "D"


def _album_health(
    bundles: dict[str, TagBundle],
    rg: dict[str, ReplayGainStatus],
    folder_cover: bool,
    cover_res: tuple[int, int] | None,
    embedded: bool,
    min_kbps: int,
    min_res: int,
) -> tuple[int, list[str]]:
    """Score one album directory out of 100 and list exactly what cost it
    points. `bundles` maps path -> TagBundle, `rg` path -> ReplayGainStatus;
    `cover_res` is the folder cover's (width, height) when known."""
    notes: list[str] = []
    penalty = 0

    n_missing = 0
    tag_bits: list[str] = []
    for path, t in sorted(bundles.items()):
        missing = [
            name
            for name, val in (
                ("title", t.title),
                ("artist", t.artist),
                ("tracknumber", t.trackno),
                ("genre", t.genre),
            )
            if not val
        ]
        if missing:
            n_missing += len(missing)
            tag_bits.append(f"{os.path.basename(path)}: {', '.join(missing)}")
    if n_missing:
        pen = min(_HEALTH_TAG_CAP, _HEALTH_TAG_WEIGHT * n_missing)
        penalty += pen
        notes.append(f"tags -{pen} (" + "; ".join(tag_bits) + ")")

    n = len(bundles)
    if n:
        n_gain = sum(1 for s in rg.values() if s.has_track_gain)
        if n_gain < n:
            pen = round(_HEALTH_RG_WEIGHT * (n - n_gain) / n)
            penalty += pen
            notes.append(f"replaygain -{pen} ({n_gain}/{n} tracks tagged)")

    if not folder_cover:
        if embedded:
            pen = _HEALTH_ART_EMBEDDED_ONLY
            notes.append(f"art -{pen} (embedded only; no folder cover)")
        else:
            pen = _HEALTH_ART_NONE
            notes.append(f"art -{pen} (no art found)")
        penalty += pen
    elif cover_res is not None and min(cover_res) < min_res:
        pen = _HEALTH_ART_SMALL_COVER
        penalty += pen
        notes.append(
            f"art -{pen} (folder cover {cover_res[0]}x{cover_res[1]} < {min_res}px)"
        )

    low_bits: list[str] = []
    for path, t in sorted(bundles.items()):
        if t.bitrate_kbps and t.bitrate_kbps < min_kbps:
            low_bits.append(f"{os.path.basename(path)} {t.bitrate_kbps}kbps")
    if low_bits:
        pen = min(_HEALTH_BITRATE_CAP, _HEALTH_BITRATE_WEIGHT * len(low_bits))
        penalty += pen
        notes.append(f"bitrate -{pen} (" + "; ".join(low_bits) + f" < {min_kbps}kbps)")

    return max(0, 100 - penalty), notes


def run_health_score(
    root: str | list[str],
    output: str,
    *,
    min_kbps: int,
    min_res: int,
    verbose: bool = False,
    quiet: bool = False,
    where=None,
    json_mode: bool = False,
    fail_on_findings: bool = False,
) -> int:
    """Aggregate the audit lenses into a per-album health score out of 100:
    tag completeness (--auditTags), ReplayGain coverage (--auditReplayGain),
    art presence and resolution (--missingArt / --auditArtQuality), and the
    bitrate floor (--auditBitrate). One read-only pass; no decode scans (the
    integrity walks remain their own modes). Albums scoring below 100 are
    listed with their point-by-point deductions; --verbose also lists the
    perfect ones."""
    if not HAVE_MUTAGEN_BASE:
        print("ERROR: mutagen is required for the health score.", file=sys.stderr)
        return 2

    roots = as_roots(root)
    if not quiet and not json_mode:
        print(f"Scoring library health under: {', '.join(roots)}")

    # One walk (collect_audio_dirs) and one MutagenFile open per file
    # (read_tags_and_replaygain): the two-walk, two-open shape used to double
    # the disk work on every --healthScore run (issue #47).
    collected = collect_audio_dirs(roots)
    total = sum(len(files) for _r, _d, files in collected)
    pbar = _make_pbar(total, "Scoring albums", quiet)
    scoped_matched: int | None = None if where is None else 0

    # (src_root, dirpath, score, notes, n_files)
    albums: list[tuple[str, str, int, list[str], int]] = []
    for src_root, dirpath, audio_files in collected:
        if not audio_files:
            continue
        paths = [os.path.join(dirpath, f) for f in audio_files]
        pairs = map_concurrent(read_tags_and_replaygain, paths, pbar=pbar)
        bundles = {p: b for p, (b, _s, _g) in pairs.items()}
        rg = {p: s for p, (_b, s, _g) in pairs.items()}
        if where is not None and not any(where(t) for t in bundles.values()):
            continue  # album-granular: a where matching any track selects it
        if scoped_matched is not None:
            scoped_matched += len(paths)

        cover = _find_cover_file(dirpath)
        cover_res = None
        if cover:
            try:
                with open(cover, "rb") as fh:
                    cover_res = _get_image_size(fh.read())
            except OSError:
                cover_res = None
        embedded = _has_embedded_art(dirpath) if not cover else False

        score, notes = _album_health(
            bundles, rg, cover is not None, cover_res, embedded, min_kbps, min_res
        )
        albums.append((src_root, dirpath, score, notes, len(paths)))

    pbar.close()

    grades: Counter = Counter(_health_grade(s) for _, _, s, _, _ in albums)
    mean = round(sum(s for _, _, s, _, _ in albums) / len(albums), 1) if albums else 0.0
    ranked = sorted(albums, key=lambda a: (a[2], a[1]))
    flagged = [a for a in ranked if a[2] < 100]
    full = [a for a in ranked if a[2] == 100]

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    if json_mode:
        with open_report(out_path) as f:
            f.write(
                json_report(
                    "health_score",
                    roots,
                    len(flagged),
                    {
                        "albums": len(albums),
                        "files": total,
                        "grades": {g: grades[g] for g in ("A", "B", "C", "D")},
                        "mean": mean,
                        "flagged": [
                            {
                                "path": relpath_under(a[1], roots),
                                "score": a[2],
                                "grade": _health_grade(a[2]),
                                "files": a[4],
                                "notes": a[3],
                            }
                            for a in flagged
                        ],
                    },
                )
            )
        if not quiet and out_path != "-":
            if out_path != STDOUT_REPORT:
                print(f"Report written to: {out_path}")
        return 1 if (fail_on_findings and flagged) else 0

    with open_report(out_path) as f:
        f.write("LIBRARY HEALTH REPORT\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(
            f"Albums: {len(albums)}    Audio files: {total}"
            f"{_scope_note(scoped_matched, total)}\n"
        )
        f.write(
            f"Grades: A {grades['A']}  B {grades['B']}  C {grades['C']}  "
            f"D {grades['D']}    Mean: {mean}\n"
        )
        f.write("=" * 60 + "\n\n")

        f.write(f"[ALBUMS WITH DEDUCTIONS]    ({len(flagged)} album(s))\n\n")
        for _src_root, dirpath, score, notes, n_files in flagged:
            rel = relpath_under(dirpath, roots)
            f.write(f"  {score:>3} {_health_grade(score)}  {rel}/  ({n_files} files)\n")
            for note in notes:
                f.write(f"       {note}\n")
            f.write("\n")

        if verbose:
            f.write(f"[FULL-SCORE ALBUMS]    ({len(full)} album(s))\n\n")
            for _src_root, dirpath, score, _notes, n_files in full:
                rel = relpath_under(dirpath, roots)
                f.write(
                    f"  {score:>3} {_health_grade(score)}  {rel}/  ({n_files} files)\n"
                )
            f.write("\n")
        else:
            f.write(f"[FULL-SCORE ALBUMS]    {len(full)} (list with --verbose)\n\n")

    if not quiet:
        print(f"\nScored {len(albums)} albums ({total} files).")
        print(
            f"  Grades: A {grades['A']}  B {grades['B']}  "
            f"C {grades['C']}  D {grades['D']}   Mean: {mean}"
        )
        print(f"  Deductions: {len(flagged)} album(s) below full score")
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")
    return 1 if (fail_on_findings and flagged) else 0


# =====================================
# Mode: Tag audit
# =====================================


def _tag_findings(t) -> list[str]:
    """The tag-completeness lens, shared verbatim by --auditTags and the
    --health digest, so the two can never disagree about what "incomplete"
    means (the derivation principle: digest and lens share collection code)."""
    missing: list[str] = []
    if not t.title:
        missing.append("title")
    if not t.artist:
        missing.append("artist")
    if t.trackno is None:
        missing.append("tracknumber")
    if not t.genre:
        missing.append("genre")
    return missing


def run_tag_audit(
    root: str | list[str],
    output: str,
    *,
    quiet: bool = False,
    where=None,
    json_mode: bool = False,
    fail_on_findings: bool = False,
) -> int:
    """Report audio files missing title, artist, track number, or genre."""
    if not HAVE_MUTAGEN_BASE:
        print("ERROR: mutagen is required for tag auditing.", file=sys.stderr)
        return 2

    roots = as_roots(root)
    issues: list[dict[str, str]] = []

    if not quiet and not json_mode:
        print(f"Auditing tags under: {', '.join(roots)}")

    total = count_audio_files(roots)
    pbar = _make_pbar(total, "Auditing tags", quiet)
    scoped_matched: int | None = None if where is None else 0

    paths = [
        os.path.join(dirpath, f)
        for _src_root, dirpath, _dirs, files in iter_audio_dirs(roots)
        for f in sorted(files)
        if os.path.splitext(f)[1].lower() in AUDIO_EXTENSIONS
    ]
    tags = read_tags_concurrent(paths, pbar=pbar)
    pbar.close()

    for filepath in paths:
        t = tags[filepath]
        if where is not None and not where(t):
            continue
        if scoped_matched is not None:
            scoped_matched += 1
        ext = os.path.splitext(filepath)[1].lower()

        missing_fields = _tag_findings(t)

        if missing_fields:
            issues.append(
                {
                    "path": filepath,
                    "format": ext.strip("."),
                    "missing": ", ".join(missing_fields),
                }
            )

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    # Build breakdown counts
    field_counts: Counter = Counter()
    for issue in issues:
        for field in issue["missing"].split(", "):
            field_counts[field] += 1

    # Group issues by directory for readability
    by_dir: dict[str, list[dict[str, str]]] = defaultdict(list)
    for issue in issues:
        parent = os.path.dirname(issue["path"])
        by_dir[parent].append(issue)

    if json_mode:
        with open_report(out_path) as out_file:
            out_file.write(
                json_report(
                    "tag_audit",
                    roots,
                    len(issues),
                    {
                        "scanned": total,
                        "items": [
                            {
                                "path": relpath_under(i["path"], roots),
                                "format": i["format"],
                                "missing": i["missing"],
                            }
                            for i in issues
                        ],
                    },
                )
            )
        if not quiet and out_path != "-":
            if out_path != STDOUT_REPORT:
                print(f"Report written to: {out_path}")
        return 1 if (fail_on_findings and issues) else 0

    with open_report(out_path) as out_file:
        out_file.write("TAG AUDIT REPORT\n")
        out_file.write(f"Root: {', '.join(roots)}\n")
        out_file.write(
            f"Scanned: {total}{_scope_note(scoped_matched, total)}"
            f"  Incomplete: {len(issues)}\n"
        )
        if field_counts:
            breakdown = "  ".join(
                f"{field}: {count}" for field, count in field_counts.most_common()
            )
            out_file.write(f"Breakdown: {breakdown}\n")
        out_file.write("=" * 60 + "\n\n")

        for directory in sorted(by_dir.keys()):
            rel_dir = relpath_under(directory, roots)
            out_file.write(f"  {rel_dir}/\n")
            for issue in by_dir[directory]:
                filename = os.path.basename(issue["path"])
                out_file.write(
                    f"    {filename}  [{issue['format']}]  missing: {issue['missing']}\n"
                )
            out_file.write("\n")

    if not quiet:
        print(f"\nAudited {total} files. Found {len(issues)} with incomplete tags.")
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")
        if field_counts:
            print("  Breakdown:")
            for field, count in field_counts.most_common():
                print(f"    {field}: {count}")

    return 1 if (fail_on_findings and issues) else 0


# =====================================
# Mode: Bitrate floor audit
# =====================================


def run_bitrate_audit(
    root: str | list[str],
    output: str,
    min_kbps: int,
    *,
    quiet: bool = False,
    where=None,
    json_mode: bool = False,
    fail_on_findings: bool = False,
) -> int:
    """Report audio files falling below a specified bitrate floor."""
    if not HAVE_MUTAGEN_BASE:
        print("ERROR: mutagen is required for bitrate auditing.", file=sys.stderr)
        return 2

    roots = as_roots(root)
    issues: list[dict[str, str]] = []

    if not quiet and not json_mode:
        print(f"Auditing bitrates (< {min_kbps} kbps) under: {', '.join(roots)}")

    total = count_audio_files(roots)
    pbar = _make_pbar(total, "Auditing bitrates", quiet)
    scoped_matched: int | None = None if where is None else 0

    paths = [
        os.path.join(dirpath, f)
        for _src_root, dirpath, _dirs, files in iter_audio_dirs(roots)
        for f in sorted(files)
        if os.path.splitext(f)[1].lower() in AUDIO_EXTENSIONS
    ]
    tags = read_tags_concurrent(paths, pbar=pbar)
    pbar.close()

    for filepath in paths:
        t = tags[filepath]
        if where is not None and not where(t):
            continue
        if scoped_matched is not None:
            scoped_matched += 1
        if (
            t.bitrate_kbps is not None
            and t.bitrate_kbps > 0
            and t.bitrate_kbps < min_kbps
        ):
            issues.append(
                {
                    "path": filepath,
                    "format": os.path.splitext(filepath)[1].lower().strip("."),
                    "bitrate": str(t.bitrate_kbps),
                }
            )

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    by_dir: dict[str, list[dict[str, str]]] = defaultdict(list)
    for issue in issues:
        parent = os.path.dirname(issue["path"])
        by_dir[parent].append(issue)

    if json_mode:
        with open_report(out_path) as out_file:
            out_file.write(
                json_report(
                    "bitrate_audit",
                    roots,
                    len(issues),
                    {
                        "floor_kbps": min_kbps,
                        "scanned": total,
                        "items": [
                            {
                                "path": relpath_under(i["path"], roots),
                                "format": i["format"],
                                "bitrate_kbps": int(i["bitrate"]),
                            }
                            for i in issues
                        ],
                    },
                )
            )
        if not quiet and out_path != "-":
            if out_path != STDOUT_REPORT:
                print(f"Report written to: {out_path}")
        return 1 if (fail_on_findings and issues) else 0

    with open_report(out_path) as out_file:
        out_file.write("BITRATE AUDIT REPORT\n")
        out_file.write(f"Root: {', '.join(roots)}\n")
        out_file.write(f"Floor: < {min_kbps} kbps\n")
        out_file.write(
            f"Scanned: {total}{_scope_note(scoped_matched, total)}"
            f"  Below floor: {len(issues)}\n"
        )
        out_file.write("=" * 60 + "\n\n")

        for directory in sorted(by_dir.keys()):
            rel_dir = relpath_under(directory, roots)
            out_file.write(f"  {rel_dir}/\n")
            for issue in by_dir[directory]:
                filename = os.path.basename(issue["path"])
                out_file.write(
                    f"    {filename}  [{issue['format']}]  {issue['bitrate']} kbps\n"
                )
            out_file.write("\n")

    if not quiet:
        print(f"\nAudited {total} files. Found {len(issues)} below {min_kbps} kbps.")
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")

    return 1 if (fail_on_findings and issues) else 0


# =====================================
# Mode: ReplayGain audit
# =====================================


def _rg_bucket(n_track: int, n_album: int, n_total: int) -> str:
    """Classify an album by its per-track ReplayGain coverage.

    MISSING: no track carries track gain.
    PARTIAL: some tracks tagged, some bare — the worst case for playback.
    NO_ALBUM_GAIN: every track has track gain, but not every track has album
    gain (album-mode replay has nothing to apply).
    OK: every track has both track and album gain."""
    if n_track == 0:
        return "MISSING"
    if n_track < n_total:
        return "PARTIAL"
    if n_album < n_total:
        return "NO_ALBUM_GAIN"
    return "OK"


def _rg_section(out, title: str, entries: list, roots: list[str], kind: str) -> None:
    out.write(f"[{title}]    ({len(entries)} album(s))\n")
    for dirpath, n_track, n_album, n_total in sorted(entries, key=lambda e: e[0]):
        rel = relpath_under(dirpath, roots)
        if kind == "missing":
            detail = f"0/{n_total} tracks tagged"
        elif kind == "partial":
            detail = f"{n_track}/{n_total} tracks tagged"
        elif kind == "noalbum":
            detail = f"{n_track}/{n_total} track gain, {n_album}/{n_total} album gain"
        else:
            detail = f"{n_total} track(s)"
        out.write(f"  {rel}/    ({detail})\n")
    out.write("\n")


def run_replaygain_audit(
    root: str | list[str],
    output: str,
    *,
    verbose: bool = False,
    quiet: bool = False,
    where=None,
    json_mode: bool = False,
    fail_on_findings: bool = False,
) -> int:
    """Report per-album ReplayGain coverage. Format-aware: Opus R128 gain tags
    count as ReplayGain, so an album tagged the R128 way is not mis-flagged as
    untagged. Fully tagged albums are summarized and listed only with verbose."""
    if not HAVE_MUTAGEN_BASE:
        print("ERROR: mutagen is required for ReplayGain auditing.", file=sys.stderr)
        return 2

    roots = as_roots(root)
    if not quiet and not json_mode:
        print(f"Auditing ReplayGain under: {', '.join(roots)}")

    total = count_audio_files(roots)
    pbar = _make_pbar(total, "Auditing ReplayGain", quiet)

    # (dirpath, n_track_gain, n_album_gain, n_total) per album directory.
    scoped_matched: int | None = None if where is None else 0
    albums: list[tuple[str, int, int, int]] = []
    for _src_root, dirpath, _subdirs, files in iter_audio_dirs(roots):
        audio_files = sorted(f for f in files if is_audio(f))
        if not audio_files:
            continue
        paths = [os.path.join(dirpath, f) for f in audio_files]
        statuses = map_concurrent(read_replaygain, paths, pbar=pbar)
        if where is not None:
            # Album-granular: a where matching any track selects the whole
            # album, and coverage stays an album property (counts over the
            # full file set, never a subset). The bar is sized to the file
            # total and the RG read above already consumed it, so this
            # second read advances nothing (the health walk sizes its bar
            # to total*2 instead; this audit would count to 200%).
            bundles = read_tags_concurrent(paths, pbar=None)
            if not any(where(t) for t in bundles.values()):
                continue
        if scoped_matched is not None:
            scoped_matched += len(paths)
        n_track = sum(1 for p in paths if statuses[p].has_track_gain)
        n_album = sum(1 for p in paths if statuses[p].has_album_gain)
        albums.append((dirpath, n_track, n_album, len(paths)))

    pbar.close()

    by_bucket: dict[str, list] = defaultdict(list)
    for dirpath, n_track, n_album, n_total in albums:
        by_bucket[_rg_bucket(n_track, n_album, n_total)].append(
            (dirpath, n_track, n_album, n_total)
        )

    n_ok = len(by_bucket["OK"])
    n_noalbum = len(by_bucket["NO_ALBUM_GAIN"])
    n_partial = len(by_bucket["PARTIAL"])
    n_missing = len(by_bucket["MISSING"])

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    rg_findings = n_noalbum + n_partial + n_missing
    if json_mode:
        with open_report(out_path) as f:
            f.write(
                json_report(
                    "replaygain_audit",
                    roots,
                    rg_findings,
                    {
                        "albums": len(albums),
                        "counts": {
                            "ok": n_ok,
                            "no_album_gain": n_noalbum,
                            "partial": n_partial,
                            "missing": n_missing,
                        },
                        "buckets": {
                            bucket: [relpath_under(entry[0], roots) for entry in rows]
                            for bucket, rows in by_bucket.items()
                        },
                    },
                )
            )
        if not quiet and out_path != "-":
            if out_path != STDOUT_REPORT:
                print(f"Report written to: {out_path}")
        return 1 if (fail_on_findings and rg_findings) else 0

    with open_report(out_path) as f:
        f.write("REPLAYGAIN AUDIT REPORT\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(
            f"Albums: {len(albums)}    Audio files: {total}"
            f"{_scope_note(scoped_matched, total)}\n"
        )
        f.write(
            f"OK: {n_ok}   No album gain: {n_noalbum}   "
            f"Partial: {n_partial}   Missing: {n_missing}\n"
        )
        f.write("=" * 64 + "\n\n")

        _rg_section(f, "MISSING REPLAYGAIN", by_bucket["MISSING"], roots, "missing")
        _rg_section(f, "PARTIAL REPLAYGAIN", by_bucket["PARTIAL"], roots, "partial")
        _rg_section(f, "NO ALBUM GAIN", by_bucket["NO_ALBUM_GAIN"], roots, "noalbum")
        if verbose:
            _rg_section(f, "FULLY TAGGED", by_bucket["OK"], roots, "ok")

    if not quiet:
        print(f"\nAudited {len(albums)} albums ({total} files).")
        print(f"  Fully tagged:   {n_ok}")
        print(f"  No album gain:  {n_noalbum}")
        print(f"  Partial:        {n_partial}")
        print(f"  Missing:        {n_missing}")
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")

    return 1 if (fail_on_findings and rg_findings) else 0


# =====================================
# Mode: ReplayGain verification
# =====================================

# The verification engine is rsgain itself, scan-only: `rsgain custom -l N
# -a -O -q -s s` measures each file (and, with -a, the album aggregate) with
# the same libebur128 that computed the stored tags, writes nothing (-s s),
# and prints tab-delimited scan data (-O). Engine consistency is the whole
# value of verification: expected stored gain == target - measured loudness
# holds exactly, so a delta beyond tolerance means a wrong or mismatched
# tag, not jitter (an engine-identical re-measure lands within ~0.01 dB;
# the default 0.5 dB tolerance forgives cross-version libebur128 drift).
RSGAIN = "rsgain"


def rsgain_verify_command(files: list[str], target_lufs: float) -> list[str]:
    """The read-only verification command for one album's files."""
    return [
        RSGAIN,
        "custom",
        "-l",
        str(target_lufs),
        "-a",
        "-O",
        "-q",
        "-s",
        "s",
        *files,
    ]


def parse_rsgain_scan(text: str) -> tuple[dict[str, dict], dict | None]:
    """Parse `-O` output: a header row naming the columns, one row per file,
    and (with -a) a final aggregate row whose filename column is 'Album'.
    Returns (rows keyed by filename, album row or None). The parser keys on
    the header's column names (rsgain has changed its column set before) and
    skips rows it cannot read rather than failing the audit."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return {}, None
    header = lines[0].split("\t")
    if len(header) < 2:  # not the -O table shape (a banner or error text)
        return {}, None

    def _slot(needle: str) -> int | None:
        return next((i for i, h in enumerate(header) if needle in h.lower()), None)

    name_i = _slot("filename")
    loud_i = _slot("loudness")
    clip_i = _slot("clipping")
    if name_i is None or loud_i is None:
        return {}, None

    def _row(line: str) -> dict | None:
        cells = line.split("\t")
        if len(cells) == 1:
            cells = line.split()
        if len(cells) <= max(name_i, loud_i):
            return None
        try:
            loudness = float(cells[loud_i])
        except ValueError:
            return None
        return {
            "filename": cells[name_i],
            "loudness": loudness,
            "clip": clip_i is not None
            and len(cells) > clip_i
            and cells[clip_i].strip().upper().startswith("Y"),
        }

    rows: dict[str, dict] = {}
    album_row: dict | None = None
    for line in lines[1:]:
        row = _row(line)
        if row is None:
            continue
        if row["filename"].strip().lower() == "album":
            album_row = row
        else:
            rows[row["filename"]] = row
    return rows, album_row


# The Opus/R128 reference: R128 track/album gains are stored relative to a
# -23 LUFS baseline by the Opus and BS.1770/R128 specs, independent of the
# write-time target a replaygain_* tag would have been computed for.
_R128_BASE = -23.0


def _verify_bucket(
    stored: float | None, loudness: float, target: float, tol: float
) -> str:
    """OK / OFF / UNGAUGED for one gain value against the fresh measurement."""
    if stored is None:
        return "UNGAUGED"
    if abs(stored - (target - loudness)) <= tol:
        return "OK"
    return "OFF"


def run_verify_replaygain(
    root: str | list[str],
    output: str,
    *,
    target_lufs: float = -18.0,
    tolerance: float = 0.5,
    verbose: bool = False,
    quiet: bool = False,
) -> int:
    """Verify stored ReplayGain values against a fresh rsgain measurement,
    read-only (scan-only tagmode). The one audit that checks correctness
    rather than presence: the companion --auditReplayGain reports coverage,
    this one reports whether the stored numbers are still right for the
    assumed write target (gains written for a different --target-lufs
    verify clean only when verified at that target). Requires rsgain on
    PATH, like scripts/replaygain.py."""
    if shutil.which(RSGAIN) is None:
        print(
            f"ERROR: {RSGAIN} not found on PATH. Required for ReplayGain "
            f"verification (sudo dnf install rsgain on Fedora).",
            file=sys.stderr,
        )
        return 2

    roots = as_roots(root)
    if not quiet:
        print(f"Verifying ReplayGain under: {', '.join(roots)}")

    total = count_audio_files(roots)
    pbar = _make_pbar(total, "Verifying ReplayGain", quiet)

    # One rsgain call per album folder, the writer's own unit of work.
    off_rows: list[tuple[str, str]] = []  # (album, detail line)
    ungauged_rows: list[tuple[str, str]] = []
    clip_rows: list[tuple[str, str]] = []
    ok_albums: list[str] = []
    failed_albums: list[tuple[str, str]] = []
    n_albums = 0
    r128_files = 0
    rg_files = 0

    for _src_root, dirpath, _subdirs, files in iter_audio_dirs(roots):
        audio_files = sorted(f for f in files if is_audio(f))
        if not audio_files:
            continue
        n_albums += 1
        paths = [os.path.join(dirpath, f) for f in audio_files]
        stored = map_concurrent(
            read_replaygain_values_with_convention, paths, pbar=None
        )

        proc = subprocess.run(
            rsgain_verify_command(paths, target_lufs),
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            failed_albums.append(
                (dirpath, (proc.stderr or proc.stdout or "rsgain failed").strip()[:200])
            )
            pbar.update(len(paths))
            continue
        rows, album_row = parse_rsgain_scan(proc.stdout)

        # Album gain is one value per album; check it once against the
        # album aggregate row, from the first file that carries it. The
        # album gain verifies against the reference its own key family
        # implies (R128 keys are -23-referenced by the Opus/R128 spec,
        # whatever --target-lufs says).
        album_db = album_conv = None
        album_tagged = False
        # Walk `paths` in order, not stored.values(): the dict's iteration
        # order depends on which worker finished first, so the album gain
        # picked (and the conv family it implies) could vary between runs.
        for path in paths:
            _t, a, conv = stored.get(path, (None, None, None))
            if a is not None:
                album_db, album_conv, album_tagged = a, conv, True
                break

        album_off: list[str] = []
        album_ungauged: list[str] = []
        album_clip: list[str] = []
        for path in paths:
            row = rows.get(os.path.basename(path))
            if row is None:
                album_ungauged.append(f"{relpath_under(path, roots)} (not measured)")
                continue
            track_db, _album_db, track_conv = stored.get(path, (None, None, None))
            ref = _R128_BASE if track_conv == "r128" else target_lufs
            if track_conv == "r128":
                r128_files += 1
            elif track_conv == "rg":
                rg_files += 1
            if row["clip"]:
                album_clip.append(
                    f"{relpath_under(path, roots)}: stored track gain "
                    f"{_fmt_db(track_db)} (clip protection applied at write "
                    "time; exempt from the target comparison)"
                )
                continue
            if _verify_bucket(track_db, row["loudness"], ref, tolerance) == "OFF":
                album_off.append(
                    _off_detail(
                        relpath_under(path, roots),
                        track_db,
                        row["loudness"],
                        ref,
                    )
                )
            elif track_db is None:
                album_ungauged.append(
                    f"{relpath_under(path, roots)} (no track gain tag)"
                )

        if album_row is not None:
            album_ref = _R128_BASE if album_conv == "r128" else target_lufs
            if album_row["clip"]:
                album_clip.append(
                    "(album gain): stored album gain "
                    f"{_fmt_db(album_db)} (clip protection applied at write "
                    "time; exempt from the target comparison)"
                )
            else:
                verdict = _verify_bucket(
                    album_db,
                    album_row["loudness"],
                    album_ref,
                    tolerance,
                )
                if verdict == "OFF":
                    album_off.append(
                        _off_detail(
                            "(album gain)", album_db, album_row["loudness"], album_ref
                        )
                    )
                elif verdict == "UNGAUGED" and album_tagged is False:
                    album_ungauged.append("(no album gain tag)")

        if album_off:
            off_rows.extend((dirpath, d) for d in album_off)
        if album_ungauged:
            ungauged_rows.extend((dirpath, d) for d in album_ungauged)
        if album_clip:
            clip_rows.extend((dirpath, d) for d in album_clip)
        if not (album_off or album_ungauged or album_clip):
            ok_albums.append(dirpath)
        pbar.update(len(paths))

    pbar.close()

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    with open_report(out_path) as f:
        f.write("REPLAYGAIN VERIFICATION REPORT\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(
            f"Target: {target_lufs} LUFS   Tolerance: {tolerance} dB   "
            f"Engine: rsgain (scan-only, no tags written)\n"
        )
        if r128_files or rg_files:
            f.write(
                f"References: {r128_files} file(s) carry R128 tags, verified at "
                f"the R128 -23 LUFS baseline their format implies; "
                f"{rg_files} file(s) carry replaygain_* tags, verified at the "
                f"--target-lufs value.\n"
            )
        f.write(
            f"Albums: {n_albums}   OK: {len(ok_albums)}   Off: {len({a for a, _ in off_rows})}   "
            f"Ungauged: {len({a for a, _ in ungauged_rows})}   "
            f"Clip-adjusted: {len({a for a, _ in clip_rows})}   "
            f"Scan failed: {len(failed_albums)}\n"
        )
        f.write("=" * 64 + "\n\n")

        def section(title: str, pairs: list[tuple[str, str]]) -> None:
            if not pairs:
                return
            f.write(f"{title} ({len(pairs)})\n")
            f.write("-" * 40 + "\n")
            for album, detail in pairs:
                f.write(f"  {relpath_under(album, roots)}\n")
                f.write(f"    {detail}\n")
            f.write("\n")

        section(f"GAIN OFF BY > {tolerance} dB", off_rows)
        section("UNTAGGED / NOT MEASURED", ungauged_rows)
        section("CLIP-ADJUSTED (reported, never OFF)", clip_rows)
        for album, why in failed_albums:
            f.write(f"SCAN FAILED: {relpath_under(album, roots)}\n    {why}\n")
            f.write("\n")
        if verbose:
            f.write(f"OK ({len(ok_albums)})\n")
            f.write("-" * 40 + "\n")
            for album in ok_albums:
                f.write(f"  {relpath_under(album, roots)}\n")
            f.write("\n")

    if not quiet:
        print(f"\nVerified {n_albums} albums.")
        print(f"  Correct:        {len(ok_albums)}")
        print(f"  Gain off:       {len({a for a, _ in off_rows})}")
        print(f"  Ungauged:       {len({a for a, _ in ungauged_rows})}")
        print(f"  Clip-adjusted:  {len({a for a, _ in clip_rows})}")
        if failed_albums:
            print(f"  Scan failed:    {len(failed_albums)}")
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")

    return 0


def _fmt_db(value: float | None) -> str:
    return "none" if value is None else f"{value:+.2f} dB"


def _off_detail(
    label: str, stored: float | None, loudness: float, target: float
) -> str:
    expected = target - loudness
    delta = 0.0 if stored is None else stored - expected
    return (
        f"{label}: stored {_fmt_db(stored)} vs expected {expected:+.2f} dB "
        f"(measured {loudness:.2f} LUFS, off by {delta:+.2f} dB)"
    )


# =====================================
# Mode: Album consistency audit
# =====================================


def _track_number_findings(numbers: list[int], n_files: int) -> list[str]:
    """Gaps, duplicates, and untagged files in a folder's track numbers.
    Gaps run over 1..max: a 9-track album numbered 1,2,5 reports 3 and 4,
    which is exactly what a botched conversion or a partial delete leaves."""
    findings: list[str] = []
    counts = Counter(numbers)
    unique = sorted(counts)
    dupes = sorted(n for n, c in counts.items() if c > 1)
    gaps: list[int] = []
    if unique:
        # A malformed TRCK (e.g. 20240101) must not allocate a 20M-element
        # range; beyond a sane bound the number is itself the finding.
        ceiling = max(500, n_files * 10)
        if max(unique) > ceiling:
            findings.append(
                f"implausible track number: {max(unique)} (trackno ceiling {ceiling})"
            )
        else:
            gaps = [n for n in range(1, max(unique) + 1) if n not in counts]
    if gaps:
        findings.append(f"missing track numbers: {', '.join(map(str, gaps))}")
    if dupes:
        findings.append(f"duplicate track numbers: {', '.join(map(str, dupes))}")
    untagged = n_files - len(numbers)
    if untagged:
        findings.append(f"{untagged} of {n_files} file(s) carry no track number")
    return findings


def run_album_consistency(
    root: str | list[str],
    output: str,
    *,
    verbose: bool = False,
    quiet: bool = False,
    where=None,
    json_mode: bool = False,
    fail_on_findings: bool = False,
) -> int:
    """Per-album consistency audit: the debris the repo's own writers and
    imports create. One read-only pass over every album folder checking
    three lenses: mixed codecs (the leftover .mp3 beside the .flac after a
    conversion), track-number gaps and duplicates, and year tags (missing,
    partial, or diverging across files -- the year read is TagBundle's)."""
    roots = as_roots(root)
    if not quiet and not json_mode:
        print(f"Auditing album consistency under: {', '.join(roots)}")

    total = count_audio_files(roots)
    pbar = _make_pbar(total, "Auditing album consistency", quiet)

    mixed: list[tuple[str, str]] = []
    track_issues: list[tuple[str, str]] = []
    year_issues: list[tuple[str, str]] = []
    clean: list[str] = []
    n_albums = 0

    for _src_root, dirpath, _subdirs, files in iter_audio_dirs(roots):
        audio = sorted(f for f in files if is_audio(f))
        if not audio:
            continue
        paths = [os.path.join(dirpath, f) for f in audio]
        bundles = read_tags_concurrent(paths, pbar=pbar)
        album_bundles = [bundles[p] for p in paths]
        if where is not None and not any(where(t) for t in album_bundles):
            continue  # album-granular: a where matching any track selects it
        n_albums += 1

        album_findings: list[tuple[str, str]] = []

        exts = sorted({os.path.splitext(f)[1].lower() for f in audio})
        if len(exts) > 1:
            album_findings.append(
                ("mixed codecs", f"mixed codecs in one folder: {' + '.join(exts)}")
            )

        numbers = [b.trackno for b in album_bundles if b.trackno is not None]
        for finding in _track_number_findings(numbers, len(paths)):
            album_findings.append(("track numbers", finding))

        years = sorted({b.year for b in album_bundles if b.year is not None})
        n_with_year = sum(1 for b in album_bundles if b.year is not None)
        if not years:
            album_findings.append(("year", "no year tags"))
        elif len(years) > 1:
            without = len(paths) - n_with_year
            detail = f"divergent years: {', '.join(map(str, years))}"
            if without:
                detail += f" ({without} of {len(paths)} files without a year)"
            album_findings.append(("year", detail))
        elif n_with_year < len(paths):
            album_findings.append(
                ("year", f"year {years[0]} on only {n_with_year} of {len(paths)} files")
            )

        if album_findings:
            for lens, detail in album_findings:
                if lens == "mixed codecs":
                    mixed.append((dirpath, detail))
                elif lens == "track numbers":
                    track_issues.append((dirpath, detail))
                else:
                    year_issues.append((dirpath, detail))
        else:
            clean.append(dirpath)

    pbar.close()

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    ac_findings = len(mixed) + len(track_issues) + len(year_issues)
    if json_mode:
        with open_report(out_path) as f:
            f.write(
                json_report(
                    "album_consistency",
                    roots,
                    ac_findings,
                    {
                        "albums_scanned": n_albums,
                        "mixed_codecs": [
                            {"path": relpath_under(a, roots), "detail": d}
                            for a, d in mixed
                        ],
                        "track_numbers": [
                            {"path": relpath_under(a, roots), "detail": d}
                            for a, d in track_issues
                        ],
                        "year": [
                            {"path": relpath_under(a, roots), "detail": d}
                            for a, d in year_issues
                        ],
                        "clean": [relpath_under(a, roots) for a in clean],
                    },
                )
            )
        if not quiet and out_path != "-":
            if out_path != STDOUT_REPORT:
                print(f"Report written to: {out_path}")
        return 1 if (fail_on_findings and ac_findings) else 0

    with open_report(out_path) as f:
        f.write("ALBUM CONSISTENCY REPORT\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(
            f"Albums: {n_albums}   Mixed codecs: {len(mixed)}   "
            f"Track-number issues: {len(track_issues)}   "
            f"Year issues: {len(year_issues)}\n"
        )
        f.write("=" * 64 + "\n\n")

        def section(title: str, pairs: list[tuple[str, str]]) -> None:
            if not pairs:
                return
            f.write(f"{title} ({len(pairs)})\n")
            f.write("-" * 40 + "\n")
            for album, detail in pairs:
                f.write(f"  {relpath_under(album, roots)}\n")
                f.write(f"    {detail}\n")
            f.write("\n")

        section("MIXED CODECS", mixed)
        section("TRACK NUMBERS", track_issues)
        section("YEARS", year_issues)
        if verbose:
            f.write(f"CLEAN ({len(clean)})\n")
            f.write("-" * 40 + "\n")
            for album in clean:
                f.write(f"  {relpath_under(album, roots)}\n")
            f.write("\n")

    if not quiet:
        print(f"\nAudited {n_albums} albums.")
        print(f"  Mixed codecs:       {len(mixed)}")
        print(f"  Track-number issues: {len(track_issues)}")
        print(f"  Year issues:        {len(year_issues)}")
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")

    return 1 if (fail_on_findings and ac_findings) else 0


# =====================================
# Mode: Library health digest
# =====================================


def _most_common_tag(bundles, field: str) -> str:
    """Most-common non-empty value of a TagBundle field across an album's
    files (the same dominant-value aggregation the scanner uses for
    artist/album); empty string when the field is empty everywhere."""
    counts: Counter = Counter()
    for t in bundles:
        v = getattr(t, field)
        if v:
            counts[v] += 1
    return max(counts, key=lambda k: counts[k]) if counts else ""


def run_health(
    root: str | list[str],
    output: str,
    *,
    layout: str = "{artist}/{album}",
    min_kbps: int = 192,
    min_res: int = 500,
    verbose: bool = False,
    quiet: bool = False,
    json_mode: bool = False,
    _title: str = "lattice health - Library Health Digest",
) -> int:
    """One screen of finding counts across the existing lenses, from ONE walk:
    each file's TagBundle (and ReplayGain flags, and the art/stat checks) is
    read once and fed to every lens, where running the six modes separately
    would be six full walks. The digest never fabricates its own rules: tag
    completeness is _tag_findings (the auditTags classifier), coverage is
    _rg_bucket, scores are _album_health, strays are classify_stray, and the
    playlist check is check_playlist — the derivation principle, so the digest
    and the lenses cannot drift. Every line points at the full-report mode;
    this mode always exits 0 (the audits are the gates, not the digest)."""
    roots = as_roots(root)
    if not quiet and not json_mode:
        ui.print_header(_title)
        print(f"Root: {', '.join(roots)}\n")

    artist_depth, album_depth = _layout_depths(layout)

    n_files = 0
    n_albums = 0
    tag_incomplete = 0
    below_floor = 0
    rg_counts = Counter()
    no_art_albums = 0
    stray_counts: Counter = Counter()
    health_rows: list[tuple[int, str, int]] = []  # (score, rel, n_files)
    album_keys: dict[tuple[str, str], list[str]] = {}
    multiformat_dirs = 0

    collected = collect_audio_dirs(roots)
    pbar = _make_pbar(
        sum(len(files) for _r, _d, files in collected), "Health walk", quiet
    )
    for src_root, dirpath, audio in collected:
        if not audio:
            continue
        n_albums += 1
        paths = [os.path.join(dirpath, f) for f in audio]
        pairs = map_concurrent(read_tags_and_replaygain, paths, pbar=pbar)
        bundles = {p: b for p, (b, _s, _g) in pairs.items()}
        rg = {p: s for p, (_b, s, _g) in pairs.items()}

        n_track = sum(1 for p in paths if rg[p].has_track_gain)
        n_album_gain = sum(1 for p in paths if rg[p].has_album_gain)
        rg_counts[_rg_bucket(n_track, n_album_gain, len(paths))] += 1

        cover = _find_cover_file(dirpath)
        cover_res = None
        if cover:
            try:
                with open(cover, "rb") as fh:
                    cover_res = _get_image_size(fh.read())
            except OSError:
                cover_res = None
        embedded = _has_embedded_art(dirpath) if not cover else False
        if cover is None and not embedded:
            no_art_albums += 1

        exts = set()
        album_bundles = []
        for p in paths:
            t = bundles[p]
            album_bundles.append(t)
            n_files += 1
            if _tag_findings(t):
                tag_incomplete += 1
            if t.bitrate_kbps is not None and 0 < t.bitrate_kbps < min_kbps:
                below_floor += 1
            exts.add(os.path.splitext(p)[1].lower())
            rel_parts = tuple(os.path.relpath(p, src_root).split(os.sep))
            stray_counts[classify_stray(rel_parts, artist_depth, album_depth)] += 1

        if len(exts) > 1:
            multiformat_dirs += 1

        dominant_artist = _most_common_tag(album_bundles, "artist")
        dominant_album = _most_common_tag(album_bundles, "album")
        if dominant_artist and dominant_album:
            # Through _norm_key, the exact-dupe lens's own fold: raw strings
            # let casing/quote/dash variants of one album count as two, and
            # the digest reported 0 pairs where --duplicates found them.
            album_keys.setdefault(
                (_norm_key(dominant_artist), _norm_key(dominant_album)), []
            ).append(dirpath)

        score, _notes = _album_health(
            bundles,
            rg,
            cover is not None,
            cover_res,
            embedded,
            min_kbps,
            min_res,
        )
        health_rows.append((score, relpath_under(dirpath, roots), len(paths)))

    pbar.close()

    # Duplicate albums: the same dominant artist+album in more than one
    # directory (the exact-dupe lens of --duplicates, count-only here).
    exact_dupe_pairs = sum(1 for v in album_keys.values() if len(v) > 1)

    # Playlists are a different file set; the check reuses check_playlist so
    # the digest and --checkPlaylists cannot disagree.
    playlists = _find_playlists(roots)
    pl_results = [check_playlist(p) for p in playlists]
    pl_problems = sum(
        1
        for has_header, n_entries, n_missing, _m in pl_results
        if n_missing or (not has_header and n_entries + n_missing > 0)
    )

    health_rows.sort(key=lambda r: (r[0], r[1]))
    worst = health_rows[:5]
    mean = (
        round(sum(s for s, _r, _n in health_rows) / len(health_rows), 1)
        if health_rows
        else 0.0
    )
    total_findings = (
        tag_incomplete
        + below_floor
        + rg_counts["MISSING"]
        + rg_counts["PARTIAL"]
        + rg_counts["NO_ALBUM_GAIN"]
        + no_art_albums
        + stray_counts["wrong-depth"]
        + stray_counts["loose"]
        + stray_counts["hidden"]
        + pl_problems
        + exact_dupe_pairs
        + multiformat_dirs
    )

    payload = {
        "files": n_files,
        "albums": n_albums,
        "tag_incomplete": tag_incomplete,
        "below_bitrate_floor": below_floor,
        "replaygain": {
            "missing": rg_counts["MISSING"],
            "partial": rg_counts["PARTIAL"],
            "no_album_gain": rg_counts["NO_ALBUM_GAIN"],
            "ok": rg_counts["OK"],
        },
        "albums_without_art": no_art_albums,
        "strays": {
            "wrong_depth": stray_counts["wrong-depth"],
            "loose": stray_counts["loose"],
            "hidden": stray_counts["hidden"],
        },
        "playlists_with_problems": pl_problems,
        "playlists_total": len(playlists),
        "exact_duplicate_albums": exact_dupe_pairs,
        "multiformat_dirs": multiformat_dirs,
        "health_mean": mean,
        "worst_albums": [
            {"path": rel, "score": score, "grade": _health_grade(score), "files": n}
            for score, rel, n in worst
        ],
    }

    if json_mode:
        out_path = resolve_output(output)
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
        with open_report(out_path) as f:
            f.write(json_report("health", roots, total_findings, payload))
        if not quiet and out_path != "-":
            if out_path != STDOUT_REPORT:
                print(f"Report written to: {out_path}")
        return 0

    lines: list[str] = []
    lines.append("LIBRARY HEALTH DIGEST")
    lines.append(f"Root: {', '.join(roots)}")
    lines.append(
        f"Walked once: {n_files} files in {n_albums} albums; "
        f"{total_findings} finding(s) across the lenses"
    )
    lines.append("=" * 64)
    lines.append("")
    lens_rows = [
        (
            f"Tags:       {tag_incomplete} file(s) with incomplete tags",
            "lattice --auditTags",
        ),
        (
            f"Bitrate:    {below_floor} file(s) below {min_kbps} kbps",
            "lattice --auditBitrate",
        ),
        (
            f"ReplayGain: {rg_counts['MISSING']} missing, "
            f"{rg_counts['PARTIAL']} partial, "
            f"{rg_counts['NO_ALBUM_GAIN']} no album gain",
            "lattice --auditReplayGain",
        ),
        (
            f"Art:        {no_art_albums} album(s) without any cover",
            "lattice --missingArt",
        ),
        (
            f"Strays:     {stray_counts['wrong-depth']} wrong-depth, "
            f"{stray_counts['loose']} loose, {stray_counts['hidden']} hidden",
            "lattice --auditStrays",
        ),
        (
            f"Playlists:  {pl_problems} of {len(playlists)} with problems",
            "lattice --checkPlaylists",
        ),
        (
            f"Duplicates: {exact_dupe_pairs} exact album pair(s), "
            f"{multiformat_dirs} multi-format folder(s)",
            "lattice --duplicates",
        ),
    ]
    for text, pointer in lens_rows:
        lines.append(f"  {text}")
        lines.append(f"      full report: {pointer}")
    lines.append(f"  Health:     mean {mean}; worst albums:")
    for score, rel, n in worst:
        lines.append(f"      {score:>3} {_health_grade(score)}  {rel}/  ({n} files)")
    lines.append("      full report: lattice --healthScore")
    lines.append("")
    lines.append("Exit 0 by design: the digest informs, the audits gate.")
    report = "\n".join(lines) + "\n"

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open_report(out_path) as f:
        f.write(report)
    if not quiet and out_path != "-":
        print(report)
        if out_path != STDOUT_REPORT:
            print(f"Digest written to: {out_path}")
    return 0


# =====================================
# Mode: Junk ID3 frame audit
# =====================================

# Demoted by ID3v2.4 (players kept writing them; old taggers left them): the
# split date frames, the file-size frame, and the v2.3 equalization/replay
# frames no 2.4 reader parses.
_OBSOLETE_ID3_FRAMES = {
    "TYER",
    "TDAT",
    "TIME",
    "TORY",
    "TSIZ",
    "CRM",
    "EQU",
    "IPL",
    "RVAD",
}
# Outside the spec but functional: the iTunes-era nonstandard frames players
# do read. Reported, never called junk: stripping them would lose data.
_NONSTANDARD_ID3_FRAMES = {
    "TCMP",
    "GP1",
    "PCST",
    "TDES",
    "TGID",
    "XSOP",
    "XSOA",
    "XSOT",
    "XDOR",
}


def audit_id3_junk(path: str) -> dict[str, list[str]] | None:
    """One MP3's junk-frame findings: None when the file has no readable
    ID3v2 tag, an empty dict when the tag is clean (the audit counts "clean
    ID3v2" and "no ID3v2" differently), or the class lists. Classes:
    obsolete frames (ID3v2.3 leftovers a rewrite normalizes away), empty
    text frames, duplicate unique frames, and nonstandard iTunes-era frames
    (reported so their presence is a choice). Read-only, loading the tag raw
    (translate=False): mutagen's default load silently upgrades v2.3 frames
    to v2.4, which would hide exactly the junk this reports. v2.2's
    three-letter frame names survive a raw load and are classified obsolete
    on sight."""
    if not HAVE_MUTAGEN_MP3:
        return None
    try:
        audio = MUTAGEN_MP3(path)
        if getattr(audio, "tags", None) is None:
            return None
        tags = MUTAGEN_ID3(path, translate=False)
    except Exception:
        return None
    if not tags:
        return None

    findings: dict[str, list[str]] = {
        "obsolete": [],
        "garbage": [],
        "nonstandard": [],
    }
    # translate=False: mutagen's default load silently upgrades v2.3 frames
    # (TYER -> TDRC), which is exactly the rewrite this audit is auditing
    # around; the junk must be visible to be reported.
    for key in tags.keys():
        base = key.split(":", 1)[0]
        if base in _OBSOLETE_ID3_FRAMES or (
            len(base) == 3 and base.isalpha() and base.isupper()
        ):
            # v2.3 leftovers, and v2.2's three-letter frame names, which
            # survive a translate=False load as themselves.
            findings["obsolete"].append(key)
        elif base in _NONSTANDARD_ID3_FRAMES:
            findings["nonstandard"].append(key)
            continue
        for frame in tags.getall(key):
            text = getattr(frame, "text", None)
            if text is not None:
                values = text if isinstance(text, list) else [text]
                # No `values and` guard: a frame whose .text is [] is exactly
                # the empty-text junk this class reports, and all([]) is
                # True (the old guard silently skipped it).
                if all(not str(v).strip() or "\x00" in str(v) for v in values):
                    findings["garbage"].append(key)
    return findings if any(findings.values()) else {}


def run_junk_frame_audit(
    root: str | list[str],
    output: str,
    *,
    verbose: bool = False,
    quiet: bool = False,
) -> int:
    """Audit MP3 ID3v2 tags for junk frames: the obsolete-frame classes the
    APEv2/ID3 repair tooling (apestrip, the write modes' ID3v2.3 rewrite)
    exists around. Read-only, like every audit; stripping stays with the
    write modes and companions. MP3-only: the junk classes are ID3-era
    damage; Vorbis/MP4 containers carry no frame zoo."""
    if not HAVE_MUTAGEN_MP3:
        print("ERROR: mutagen is required for the junk frame audit.", file=sys.stderr)
        return 2

    roots = as_roots(root)
    if not quiet:
        print(f"Auditing junk ID3 frames under: {', '.join(roots)}")

    # The progress bar covers MP3s (what this mode audits), not every audio
    # file under the root; the old all-audio total left the bar part-finished
    # on any mixed-format library.
    mp3_total = sum(
        1
        for _r, _d, _s, files in iter_audio_dirs(roots)
        for f in files
        if os.path.splitext(f)[1].lower() == ".mp3"
    )
    pbar = _make_pbar(mp3_total, "Auditing junk frames", quiet)

    buckets: dict[str, list[tuple[str, str]]] = {
        "obsolete": [],
        "garbage": [],
        "nonstandard": [],
    }
    n_files = 0
    dirty_files = 0

    for _src_root, dirpath, _subdirs, files in iter_audio_dirs(roots):
        mp3s = sorted(f for f in files if os.path.splitext(f)[1].lower() == ".mp3")
        if not mp3s:
            continue
        for f in mp3s:
            path = os.path.join(dirpath, f)
            findings = audit_id3_junk(path)
            pbar.update(1)
            if findings is None:
                continue  # no readable ID3v2 tag at all
            # An empty dict is a clean ID3v2 tag: it counts toward n_files
            # with nothing to bucket (the old skip made the header claim
            # every scanned MP3 was dirty).
            n_files += 1
            if not findings:
                continue
            dirty_files += 1
            for kind, details in findings.items():
                for detail in details:
                    buckets[kind].append((path, detail))

    pbar.close()

    titles = {
        "obsolete": "OBSOLETE FRAMES (ID3v2.3 leftovers)",
        "garbage": "EMPTY TEXT FRAMES",
        "nonstandard": "NONSTANDARD (iTunes-era, functional)",
    }
    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open_report(out_path) as f:
        f.write("JUNK ID3 FRAME AUDIT\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(
            f"MP3s with ID3v2: {n_files}   With findings: {dirty_files}   "
            f"Obsolete: {len(buckets['obsolete'])}   "
            f"Empty: {len(buckets['garbage'])}   "
            f"Nonstandard: {len(buckets['nonstandard'])}\n"
        )
        f.write("=" * 64 + "\n\n")
        for kind in ("obsolete", "garbage", "nonstandard"):
            pairs = buckets[kind]
            if not pairs:
                continue
            f.write(f"{titles[kind]} ({len(pairs)})\n")
            f.write("-" * 40 + "\n")
            for path, detail in pairs:
                f.write(f"  {relpath_under(path, roots)}\n")
                f.write(f"    {detail}\n")
            f.write("\n")
        if verbose and dirty_files == 0:
            f.write("No junk frames found.\n\n")

    if not quiet:
        print(
            f"\nAudited {n_files} MP3s with ID3v2 tags ({dirty_files} with findings)."
        )
        for kind in ("obsolete", "garbage", "nonstandard"):
            print(f"  {titles[kind].split(' (')[0]}: {len(buckets[kind])}")
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")

    return 0


# =====================================
# Mode: Stray-file audit
# =====================================

# Routine album-folder furniture that is neither audio nor a cover image:
# player/encoder sidecars, playlist formats, checksums, and the companion
# tools' own logs. Non-audio files inside an album folder whose extension is
# outside these sets are reported as likely import junk.
SIDECAR_IGNORE_EXT = {
    ".log",  # cleaner/apestrip/rerate/replaygain/genre_tidy/slipcover logs
    ".lrc",  # synced-lyrics sidecars (lattice --lyrics, LRCGET, foobar2000)
    ".m3u",
    ".m3u8",
    ".pls",
    ".wpl",
    ".asx",  # playlists
    ".cue",  # cue sheets
    ".txt",
    ".nfo",
    ".url",
    ".csv",  # liner notes and download metadata
    ".accurip",
    ".md5",
    ".sfv",  # checksum sidecars
    ".xml",
    ".json",
    ".ini",
    ".db",  # player sidecars
}

IMAGE_SIDECAR_EXT = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"}


def _layout_depths(layout: str) -> tuple[int, int]:
    """(artist_depth, album_depth): the 1-based component positions of
    {artist} and {album} in a layout pattern. Raises ValueError when either
    is missing."""
    parts = [p for p in layout.replace("\\", "/").split("/") if p]

    def slot(key: str) -> int | None:
        return next(
            (i + 1 for i, p in enumerate(parts) if p.strip("{}").lower() == key),
            None,
        )

    artist = slot("artist")
    album = slot("album")
    if artist is None or album is None:
        raise ValueError(f"layout {layout!r} must name {{artist}} and {{album}}")
    return artist, album


def classify_stray(
    rel_parts: tuple[str, ...], artist_depth: int, album_depth: int
) -> str:
    """Bucket one audio file by how it sits in the tree; rel_parts is the
    file's path below its library root, split into components.

    hidden       some component (folder or file) is a dot-name: the scanner
                 and the integrity walks prune these silently, so nothing
                 official ever saw the file
    loose        directly inside a folder at the layout's artist slot: with
                 the default layout that is the artist folder itself, and on
                 a genre-first layout it also catches flat Artist/Album
                 strays, whose files sit one slot short of the album depth
    placed       inside (or below) a folder at the layout's album depth, so
                 multi-disc subfolders deeper than album depth still count
    wrong-depth  everywhere else: audio at or above the genre/root slots, or
                 otherwise short of both the artist and album depths
    """
    if any(part.startswith(".") for part in rel_parts):
        return "hidden"
    depth = len(rel_parts) - 1  # containing folder's depth below the root
    if depth == artist_depth:
        return "loose"
    if depth >= album_depth:
        return "placed"
    return "wrong-depth"


def run_stray_audit(
    root: str | list[str],
    output: str,
    *,
    layout: str | None = None,
    quiet: bool = False,
) -> int:
    """Report files that don't fit the library's own layout: audio outside the
    configured album depth, loose tracks sitting beside album folders, audio
    hidden in dot-directories the scanners prune silently, and unrecognized
    non-audio files inside album folders (the beets 'unimported' analog).
    Read-only; the report is the whole point."""
    roots = as_roots(root)
    if layout is None:
        layout = get_layout()
    artist_depth, album_depth = _layout_depths(layout)

    strays: dict[str, list[str]] = {"wrong-depth": [], "loose": [], "hidden": []}
    junk: list[str] = []
    scanned = 0

    for src_root in roots:
        # One unpruned walk per root: unlike the scanner and integrity walks,
        # this mode exists to surface what they silently skip, hidden
        # directories and files included.
        for dirpath, dirnames, filenames in os.walk(src_root):
            dirnames[:] = sorted(dirnames)
            rel_dir = os.path.relpath(dirpath, src_root)
            dir_parts = tuple(p for p in rel_dir.split(os.sep) if p and p != ".")
            dir_is_hidden = any(p.startswith(".") for p in dir_parts)
            audio = sorted(f for f in filenames if is_audio(f))
            scanned += len(audio)
            for f in audio:
                bucket = classify_stray(dir_parts + (f,), artist_depth, album_depth)
                if bucket != "placed":
                    strays[bucket].append(
                        relpath_under(os.path.join(dirpath, f), roots)
                    )
            if audio and not dir_is_hidden:
                for f in sorted(filenames):
                    ext = os.path.splitext(f)[1].lower()
                    if (
                        is_audio(f)
                        or ext in IMAGE_SIDECAR_EXT
                        or ext in SIDECAR_IGNORE_EXT
                    ):
                        continue
                    junk.append(
                        f"{ext or '(none)'}  "
                        f"{relpath_under(os.path.join(dirpath, f), roots)}"
                    )

    total_strays = sum(len(v) for v in strays.values())
    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    with open_report(out_path) as out_file:
        out_file.write("STRAY-FILE AUDIT\n")
        out_file.write(f"Root: {', '.join(roots)}\n")
        out_file.write(
            f"Layout: {layout}  (artist depth {artist_depth}, "
            f"album depth {album_depth})\n"
        )
        out_file.write(
            f"Scanned: {scanned} audio  Strays: {total_strays}  "
            f"Unrecognized files: {len(junk)}\n"
        )
        out_file.write("=" * 60 + "\n\n")

        sections = [
            (
                "WRONG-DEPTH AUDIO",
                strays["wrong-depth"],
                "short of both the artist and album slots (root or genre level)",
            ),
            (
                "LOOSE TRACKS",
                strays["loose"],
                "directly inside a folder at the layout's artist slot; on a "
                "genre-first layout this includes flat Artist/Album strays",
            ),
            (
                "HIDDEN-DIR AUDIO",
                strays["hidden"],
                "dot-names the scanners and integrity walks prune silently",
            ),
        ]
        for title, rows, note in sections:
            out_file.write(f"== {title} ({len(rows)}) ==\n")
            out_file.write(f"   ({note})\n")
            out_file.writelines(f"  {row}\n" for row in rows)
            out_file.write("\n")

        out_file.write(f"== NON-AUDIO FILES IN ALBUM FOLDERS ({len(junk)}) ==\n")
        out_file.write("   (outside the audio, image, and sidecar ignore sets)\n")
        out_file.writelines(f"  {row}\n" for row in junk)

    if not quiet:
        print(f"\nAudited {scanned} audio files under: {', '.join(roots)}")
        print(
            f"  Wrong-depth: {len(strays['wrong-depth'])}  "
            f"Loose: {len(strays['loose'])}  "
            f"Hidden: {len(strays['hidden'])}  "
            f"Unrecognized: {len(junk)}"
        )
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")

    return 0
