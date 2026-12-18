import base64
import json
import os
import struct
import sys
import tempfile
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime

from mutagen.id3 import APIC, ID3, ID3NoHeaderError
from mutagen.mp4 import MP4Cover

from vir_tui import confirm
from vir_tui import core as ui

from lattice.config import (
    ART_FORMAT_PRIORITY,
)
from lattice.tags import (
    FLAC,
    HAVE_MUTAGEN_BASE,
    HAVE_MUTAGEN_MP3,
    MP4,
    MUTAGEN_MP3,
    MutagenFile,
    Picture,
    get_all_tags,
)
from lattice.utils import (
    STDOUT_REPORT,
    _find_cover_file,
    _has_cover_file,
    _make_pbar,
    as_roots,
    count_audio_files,
    is_audio,
    iter_audio_dirs,
    json_summary,
    open_report,
    relpath_under,
    resolve_output,
)

# =====================================
# Mode: Extract cover art
# =====================================


def _extract_art_from_flac(filepath: str) -> bytes | None:
    """Extract embedded art from a FLAC file."""
    try:
        audio = FLAC(filepath)
        pictures = audio.pictures
        if pictures:
            # Prefer front cover (type 3), fall back to first available
            for pic in pictures:
                if pic.type == 3:
                    return pic.data
            return pictures[0].data
    except Exception as e:
        print(f"  [!] Error reading FLAC art from {filepath}: {e}", file=sys.stderr)
    return None


def _extract_art_from_opus(filepath: str) -> bytes | None:
    """Extract embedded art from an Opus file (METADATA_BLOCK_PICTURE)."""
    try:
        audio = MutagenFile(filepath)
        if audio is None or audio.tags is None:
            return None
        b64_data = audio.tags.get("METADATA_BLOCK_PICTURE")
        if not b64_data:
            return None
        for b64_entry in b64_data:
            try:
                data = base64.b64decode(b64_entry)
                picture = Picture(data)
                return picture.data
            except Exception:
                continue
    except Exception as e:
        print(f"  [!] Error reading Opus art from {filepath}: {e}", file=sys.stderr)
    return None


def _extract_art_from_mp3(filepath: str) -> bytes | None:
    """Extract embedded art from an MP3 file (ID3 APIC frame)."""
    if not HAVE_MUTAGEN_MP3:
        return None
    try:
        audio = MUTAGEN_MP3(filepath)
        if audio.tags is None:
            return None
        # Prefer front cover (type 3), fall back to first APIC
        first_apic = None
        for tag in audio.tags.values():
            if getattr(tag, "FrameID", None) == "APIC":
                if first_apic is None:
                    first_apic = tag.data
                if getattr(tag, "type", None) == 3:
                    return tag.data
        return first_apic
    except Exception as e:
        print(f"  [!] Error reading MP3 art from {filepath}: {e}", file=sys.stderr)
    return None


def _extract_art_from_m4a(filepath: str) -> bytes | None:
    """Extract embedded art from an M4A/MP4 file (covr atom)."""
    try:
        audio = MP4(filepath)
        if audio.tags is None:
            return None
        covr = audio.tags.get("covr")
        if covr and len(covr) > 0:
            return bytes(covr[0])
    except Exception as e:
        print(f"  [!] Error reading M4A art from {filepath}: {e}", file=sys.stderr)
    return None


# Map extensions to their extraction functions
_ART_EXTRACTORS = {
    ".flac": _extract_art_from_flac,
    ".opus": _extract_art_from_opus,
    ".ogg": _extract_art_from_opus,  # OGG Vorbis uses same METADATA_BLOCK_PICTURE
    ".m4a": _extract_art_from_m4a,
    ".mp3": _extract_art_from_mp3,
}


def _extract_best_art(directory: str) -> bytes | None:
    """
    Find the best embedded art in a directory by scanning files in format
    priority order: FLAC > Opus/OGG > M4A > MP3.
    Returns the first successful extraction or None.
    """
    try:
        dir_files = os.listdir(directory)
    except OSError:
        return None

    # Group files by extension
    files_by_ext: dict[str, list[str]] = defaultdict(list)
    for f in dir_files:
        ext = os.path.splitext(f)[1].lower()
        if ext in _ART_EXTRACTORS:
            files_by_ext[ext].append(f)

    # Try each format in priority order
    for ext in ART_FORMAT_PRIORITY:
        if ext not in files_by_ext:
            continue
        extractor = _ART_EXTRACTORS.get(ext)
        if not extractor:
            continue
        # Sorted, so the probed file never depends on readdir order: the
        # extractor tries the first file of each format and a two-format
        # directory's pick used to be a coin flip between runs.
        filepath = os.path.join(directory, sorted(files_by_ext[ext])[0])
        data = extractor(filepath)
        if data:
            return data

    return None


def _has_embedded_art(directory: str) -> bool:
    """Quick check: does any audio file in this directory have embedded art?"""
    return _extract_best_art(directory) is not None


def _write_cover(path: str, data: bytes) -> None:
    with tempfile.TemporaryDirectory(
        prefix=".lattice-cover-", dir=os.path.dirname(path)
    ) as staging:
        temporary = os.path.join(staging, "cover.jpg")
        with open(temporary, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)


def run_extract_art(
    root: str | list[str], *, quiet: bool = False, dry_run: bool = False
) -> int:
    """Walk tree, extract cover art to cover.jpg for directories that lack it."""
    if not HAVE_MUTAGEN_BASE:
        print("ERROR: mutagen is required for art extraction.", file=sys.stderr)
        return 2

    roots = as_roots(root)
    extracted = 0
    skipped = 0
    missing = 0
    write_errors = 0

    if not quiet:
        print(f"Scanning for missing cover art under: {', '.join(roots)}")

    for _src_root, dirpath, _dirs, files in iter_audio_dirs(roots):
        # Only process directories that contain audio files
        has_audio = any(is_audio(f) for f in files)
        if not has_audio:
            continue

        # Case-insensitive check for existing cover
        if _has_cover_file(dirpath):
            skipped += 1
            continue

        if not quiet:
            print(f"[+] Processing: {dirpath}")

        image_data = _extract_best_art(dirpath)
        if image_data:
            output_path = os.path.join(dirpath, "cover.jpg")
            if dry_run:
                if not quiet:
                    print(f"  -> [dry-run] Would extract art to {output_path}")
                extracted += 1
            else:
                try:
                    _write_cover(output_path, image_data)
                    if not quiet:
                        print(f"  -> Extracted art to {output_path}")
                    extracted += 1
                except OSError as e:
                    print(f"error: could not write {output_path}: {e}", file=sys.stderr)
                    write_errors += 1
        else:
            if not quiet:
                print("  [!] No embedded art found in any audio file.")
            missing += 1

    if not quiet:
        print(
            f"\nDone. Extracted: {extracted}  Skipped (art exists): {skipped}  "
            f"No art found: {missing}  Write failures: {write_errors}"
        )
    return 1 if write_errors else 0


# =====================================
# Mode: Missing art report
# =====================================


def run_missing_art(root: str | list[str], output: str, *, quiet: bool = False) -> int:
    """Report directories that have audio files but no cover art (folder or embedded)."""
    if not HAVE_MUTAGEN_BASE:
        print("ERROR: mutagen is required for art detection.", file=sys.stderr)
        return 2

    roots = as_roots(root)
    missing: list[dict[str, str]] = []

    if not quiet:
        print(f"Scanning for missing art under: {', '.join(roots)}")

    for _src_root, dirpath, _dirs, files in iter_audio_dirs(roots):
        audio_files = [f for f in files if is_audio(f)]
        if not audio_files:
            continue

        has_folder_art = _has_cover_file(dirpath)
        has_embedded = _has_embedded_art(dirpath) if not has_folder_art else True

        if not has_folder_art and not has_embedded:
            missing.append(
                {
                    "directory": dirpath,
                    "audio_count": str(len(audio_files)),
                    "has_folder_art": "no",
                    "has_embedded_art": "no",
                }
            )
        elif not has_folder_art:
            # Has embedded but no folder art — worth noting
            missing.append(
                {
                    "directory": dirpath,
                    "audio_count": str(len(audio_files)),
                    "has_folder_art": "no",
                    "has_embedded_art": "yes",
                }
            )

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    no_art_at_all = [m for m in missing if m["has_embedded_art"] == "no"]
    embedded_only = [m for m in missing if m["has_embedded_art"] == "yes"]

    with open_report(out_path) as f:
        f.write("MISSING ART REPORT\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(
            f"No art at all: {len(no_art_at_all)}  Embedded only: {len(embedded_only)}\n"
        )
        f.write("=" * 60 + "\n\n")

        if no_art_at_all:
            f.write("NO ART (no folder image, no embedded art)\n")
            f.write("-" * 40 + "\n")
            for m in no_art_at_all:
                rel = relpath_under(m["directory"], roots)
                f.write(f"  {rel}  ({m['audio_count']} files)\n")
            f.write("\n")

        if embedded_only:
            f.write("EMBEDDED ONLY (no folder image)\n")
            f.write("-" * 40 + "\n")
            for m in embedded_only:
                rel = relpath_under(m["directory"], roots)
                f.write(f"  {rel}  ({m['audio_count']} files)\n")
            f.write("\n")

    if not quiet:
        if out_path != STDOUT_REPORT:
            print(f"\nResults written to: {out_path}")
        print(f"  No art at all: {len(no_art_at_all)}")
        print(f"  Embedded only (no folder art): {len(embedded_only)}")
    return 0


# =====================================
# Mode: Art quality audit
# =====================================


def _get_image_size(data: bytes) -> tuple[int, int] | None:
    """Attempt to parse JPEG or PNG dimensions from binary data without external libraries."""
    size = len(data)
    # PNG
    if size >= 24 and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        w, h = struct.unpack(">LL", data[16:24])
        return w, h
    # JPEG
    if size >= 2 and data.startswith(b"\xff\xd8"):
        try:
            i = 2
            while i < size:
                while i < size and data[i] != 0xFF:
                    i += 1
                while i < size and data[i] == 0xFF:
                    i += 1
                if i >= size:
                    break
                marker = data[i]
                i += 1
                if marker == 0x01 or 0xD0 <= marker <= 0xD9:
                    continue
                if i + 2 > size:
                    break
                (length,) = struct.unpack(">H", data[i : i + 2])
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    if i + 7 <= size:
                        h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                        return w, h
                i += length
        except Exception:
            pass
    return None


def run_art_quality_audit(
    root: str | list[str], output: str, min_res: int, *, quiet: bool = False
) -> int:
    """Report extracted/folder covers below a resolution threshold."""
    if not HAVE_MUTAGEN_BASE:
        print("ERROR: mutagen is required for art quality auditing.", file=sys.stderr)
        return 2

    roots = as_roots(root)
    issues: list[dict[str, str]] = []

    if not quiet:
        print(f"Auditing art quality (< {min_res}x{min_res}) under: {', '.join(roots)}")

    # Count directories for progress
    dirs_with_audio = []
    for _src_root, dirpath, _dirs, files in iter_audio_dirs(roots):
        if any(is_audio(f) for f in files):
            dirs_with_audio.append(dirpath)

    pbar = _make_pbar(len(dirs_with_audio), "Auditing art", quiet)

    for dirpath in dirs_with_audio:
        pbar.update(1)

        folder_art_path = _find_cover_file(dirpath)
        art_data = None
        source = ""

        if folder_art_path:
            try:
                # Whole file, not just a header window: a large EXIF/ICC block
                # can push the JPEG SOF marker past any fixed prefix, and a
                # truncated read made such covers silently unparseable.
                with open(folder_art_path, "rb") as f:
                    art_data = f.read()
                source = "folder"
            except Exception:
                pass

        if not art_data:
            art_data = _extract_best_art(dirpath)
            source = "embedded"

        if art_data:
            dims = _get_image_size(art_data)
            if dims:
                w, h = dims
                if w < min_res or h < min_res:
                    issues.append(
                        {
                            "directory": dirpath,
                            "source": source,
                            "resolution": f"{w}x{h}",
                        }
                    )

    pbar.close()

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    with open_report(out_path) as f:
        f.write("ART QUALITY AUDIT REPORT\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(f"Floor: < {min_res}x{min_res}\n")
        f.write(f"Scanned: {len(dirs_with_audio)} dirs  Below floor: {len(issues)}\n")
        f.write("=" * 60 + "\n\n")

        for issue in issues:
            rel_dir = relpath_under(issue["directory"], roots)
            f.write(f"  {rel_dir}/\n")
            f.write(
                f"    Source: {issue['source']}  Resolution: {issue['resolution']}\n\n"
            )

    if not quiet:
        print(
            f"\nAudited {len(dirs_with_audio)} directories. Found {len(issues)} below {min_res}x{min_res}."
        )
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")

    return 0


# =====================================
# Mode: Art mismatch audit
# =====================================


def compare_art(embedded: bytes | None, folder_path: str | None) -> str:
    """One album folder's art verdict. MATCH means byte-identical (the same
    file embedded and on disk); SAME PIXELS means different bytes at the
    same dimensions, the signature of a re-encoded copy and benign;
    DIFFERENT IMAGE means both exist and disagree on dimensions, so a
    player's silent pick decides which one you see."""
    if embedded is None or folder_path is None:
        return "IRRELEVANT"
    try:
        with open(folder_path, "rb") as fh:
            folder_bytes = fh.read()
    except OSError:
        return "UNREADABLE"
    if embedded == folder_bytes:
        return "MATCH"
    embedded_dims = _get_image_size(embedded)
    folder_dims = _get_image_size(folder_bytes)
    if embedded_dims is None or folder_dims is None:
        return "UNREADABLE"
    if embedded_dims == folder_dims:
        return "SAME PIXELS"
    return "DIFFERENT IMAGE"


def run_art_mismatch_audit(
    root: str | list[str],
    output: str,
    *,
    verbose: bool = False,
    quiet: bool = False,
) -> int:
    """Compare each album folder's embedded art against its folder image.
    Players resolve a disagreement silently (most prefer the embedded
    picture), so a folder cover that drifts from the embedded one is
    invisible exactly when it matters. Read-only: folders carrying only one
    of the two are not findings, only folders with both."""
    roots = as_roots(root)
    if not quiet:
        print(f"Auditing art consistency under: {', '.join(roots)}")

    total = count_audio_files(roots)
    pbar = _make_pbar(total, "Auditing art consistency", quiet)

    buckets: dict[str, list[tuple[str, str]]] = {
        "DIFFERENT IMAGE": [],
        "SAME PIXELS": [],
        "UNREADABLE": [],
        "MATCH": [],
    }
    n_albums = 0

    for _src_root, dirpath, _subdirs, files in iter_audio_dirs(roots):
        audio = sorted(f for f in files if is_audio(f))
        if not audio:
            continue
        for _f in audio:
            pbar.update(1)
        n_albums += 1
        folder_path = _find_cover_file(dirpath)
        embedded = _extract_best_art(dirpath)
        verdict = compare_art(embedded, folder_path)
        if verdict == "IRRELEVANT":
            continue
        if verdict == "MATCH":
            buckets["MATCH"].append((dirpath, "embedded and folder art are identical"))
            continue
        detail = (
            f"embedded {describe_art(embedded)} vs folder "
            f"{describe_art_file(folder_path)}"
        )
        buckets[verdict].append((dirpath, detail))

    pbar.close()

    out_path = resolve_output(output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open_report(out_path) as f:
        f.write("ART MISMATCH AUDIT REPORT\n")
        f.write(f"Root: {', '.join(roots)}\n")
        f.write(
            f"Albums: {n_albums}   Different image: {len(buckets['DIFFERENT IMAGE'])}   "
            f"Same pixels: {len(buckets['SAME PIXELS'])}   "
            f"Unreadable: {len(buckets['UNREADABLE'])}   "
            f"Matched: {len(buckets['MATCH'])}\n"
        )
        f.write("=" * 64 + "\n\n")
        for title in ("DIFFERENT IMAGE", "SAME PIXELS", "UNREADABLE"):
            pairs = buckets[title]
            if not pairs:
                continue
            f.write(f"{title} ({len(pairs)})\n")
            f.write("-" * 40 + "\n")
            for album, detail in pairs:
                f.write(f"  {relpath_under(album, roots)}\n")
                f.write(f"    {detail}\n")
            f.write("\n")
        if verbose:
            pairs = buckets["MATCH"]
            f.write(f"MATCHED ({len(pairs)})\n")
            f.write("-" * 40 + "\n")
            for album, _detail in pairs:
                f.write(f"  {relpath_under(album, roots)}\n")
            f.write("\n")

    if not quiet:
        print(f"\nAudited {n_albums} albums.")
        print(f"  Different image: {len(buckets['DIFFERENT IMAGE'])}")
        print(f"  Same pixels:     {len(buckets['SAME PIXELS'])}")
        print(f"  Unreadable:      {len(buckets['UNREADABLE'])}")
        print(f"  Matched:         {len(buckets['MATCH'])}")
        if out_path != STDOUT_REPORT:
            print(f"Results written to: {out_path}")

    return 0


def describe_art(data: bytes | None) -> str:
    """Short dimension summary for a report line ('600x600'), or the reason
    the art cannot be described."""
    dims = _get_image_size(data) if data else None
    return f"{dims[0]}x{dims[1]}" if dims else "unreadable"


def describe_art_file(path: str | None) -> str:
    if not path:
        return "no folder image"
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return f"unreadable {os.path.basename(path)}"
    dims = _get_image_size(data)
    return (
        f"{dims[0]}x{dims[1]} {os.path.basename(path)}"
        if dims
        else f"unreadable {os.path.basename(path)}"
    )


# =====================================
# Mode: Embed folder art (embedArt)
# =====================================


def _looks_like_image(data: bytes) -> str | None:
    """The mime type for a downloaded image by magic bytes, or None. A
    fetched 'cover' that is actually an HTML error page must never be
    written as cover.jpg or embedded."""
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return None


_MAX_FETCH_BYTES = 8 * 1024 * 1024


def _require_https(url: str) -> None:
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError(f"refusing non-https artwork URL: {url!r}")


class _HTTPSOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_get(url: str) -> bytes:
    """Read a bounded HTTPS response from the search or image server."""
    _require_https(url)
    req = urllib.request.Request(
        url, headers={"User-Agent": f"lattice-music/{_embed_user_agent()}"}
    )
    opener = urllib.request.build_opener(_HTTPSOnlyRedirect())
    with opener.open(req, timeout=15) as resp:
        data = resp.read(_MAX_FETCH_BYTES + 1)
    if len(data) > _MAX_FETCH_BYTES:
        raise ValueError("artwork response exceeded the download limit")
    return data


def _embed_user_agent() -> str:
    from lattice.config import VERSION

    return VERSION


_ITUNES_SEARCH = "https://itunes.apple.com/search?term={term}&entity=album&limit=5"
_CAA_RELEASE = "https://coverartarchive.org/release/{mbid}"
_MBID_KEYS = ("musicbrainz_albumid", "MusicBrainz Album Id")


def _mbid_for(first_audio: str) -> str | None:
    """The MusicBrainz release ID carried by the file's raw container tags,
    across the Vorbis / TXXX / MP4-freeform key spellings, or None. A UUID is
    the only shape the Cover Art Archive accepts."""
    from lattice.tags import HAVE_MUTAGEN_BASE, MutagenFile

    if not HAVE_MUTAGEN_BASE:
        return None
    try:
        audio = MutagenFile(first_audio)
    except Exception:
        return None
    tags = getattr(audio, "tags", None)
    if tags is None:
        return None
    candidates: list[str] = []

    def _add(value) -> None:
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        candidates.append(str(value))

    keys = getattr(tags, "keys", None)
    if callable(keys):
        try:
            for key in tags.keys():
                low = str(key).lower()
                if low in _MBID_KEYS or low.endswith("musicbrainz_albumid"):
                    values = tags.get(key) or []
                    for v in values if isinstance(values, list) else [values]:
                        _add(v)
        except Exception:
            pass
    getall = getattr(tags, "getall", None)
    if callable(getall):
        try:
            for frame in tags.getall("TXXX"):
                desc = (getattr(frame, "desc", "") or "").lower()
                if desc in _MBID_KEYS:
                    for t in getattr(frame, "text", []):
                        _add(t)
        except Exception:
            pass
    for c in candidates:
        c = c.strip()
        if len(c) == 36 and c.count("-") == 4:
            return c
    return None


def _candidate_matches(result: dict, artist: str, album: str) -> bool:
    """The iTunes candidate's artist/album must describe THIS folder: a
    results[0] for a different release used to be embedded verbatim."""
    got_artist = (result.get("artistName") or "").casefold()
    got_album = (result.get("collectionName") or "").casefold()
    if album and album.casefold() not in got_album:
        return False
    if artist:
        artist_fold = artist.casefold()
        primary = artist_fold.split("/")[0].strip()
        if primary and primary not in got_artist:
            return False
    return True


def _image_accepted(img: bytes, min_res: int) -> str | None:
    """MIME type when the image passes validation: a real JPEG/PNG, at least
    min_res on its short side, and not severely non-square (a 600x200 banner
    is not album art). Returns None to reject."""
    mime = _looks_like_image(img)
    if mime is None:
        return None
    try:
        size = _get_image_size(img)
    except Exception:
        return None
    if size is None:
        return mime  # an unparseable header: trust the magic bytes as before
    w, h = size
    if min(w, h) < min_res:
        return None
    if min(w, h) * 2 < max(w, h):
        return None
    return mime


def fetch_art_for_dir(
    dirpath: str, first_audio: str, *, min_res: int = 500
) -> str | None:
    """Fetch a cover for one bare album folder: the Cover Art Archive first
    when the file carries a MusicBrainz release ID (the front type-3 image),
    else the iTunes Search API with a candidate artist/album match. The
    download must validate (real JPEG/PNG, >= min_res on the short side, not
    severely non-square) before it is written as cover.jpg. Returns the cover
    path on success or None for a lookup miss, mismatch, invalid response, or
    download error. A local write error propagates."""
    try:
        tags = get_all_tags(first_audio)
    except Exception:
        return None
    if not tags or not tags.artist or not tags.album:
        return None

    img: bytes | None = None
    mbid = _mbid_for(first_audio)
    if mbid:
        try:
            doc = json.loads(_http_get(_CAA_RELEASE.format(mbid=mbid)).decode())
            images = doc.get("images", [])
            front = next(
                (im for im in images if "front" in (im.get("types") or [])),
                None,
            ) or (images[0] if images else None)
            if front:
                url = front.get("thumbnails", {}).get("500") or front.get("url")
                if url:
                    img = _http_get(url)
        except Exception:
            img = None

    if img is None:
        term = urllib.parse.quote(f"{tags.artist} {tags.album}")
        try:
            data = json.loads(_http_get(_ITUNES_SEARCH.format(term=term)).decode())
            results = data.get("results", [])
            art_url = next(
                (
                    r.get("artworkUrl100")
                    for r in results
                    if _candidate_matches(r, tags.artist, tags.album)
                ),
                None,
            )
            if not art_url:
                return None
            img = _http_get(art_url.replace("100x100bb", "600x600bb"))
        except Exception:
            return None

    mime = _image_accepted(img, min_res)
    if mime is None:
        return None
    out_path = os.path.join(dirpath, "cover.jpg")
    _write_cover(out_path, img)
    return out_path


def embed_art_file(filepath: str, ext: str, img_data: bytes, mime: str) -> bool:
    """Embed one image into one audio file, replacing any existing picture.
    Returns False (with a stderr line) on any failure; never raises."""
    try:
        if ext == ".mp3":
            if not HAVE_MUTAGEN_MP3:
                return False
            try:
                tags = ID3(filepath)
            except ID3NoHeaderError:
                tags = ID3()
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime=mime, type=3, desc="", data=img_data))
            tags.save(filepath, v2_version=3, v1=2)
        elif ext == ".flac":
            audio = FLAC(filepath)
            audio.clear_pictures()
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.data = img_data
            audio.add_picture(pic)
            audio.save()
        elif ext in (".opus", ".ogg"):
            audio = MutagenFile(filepath)
            if audio is None or audio.tags is None:
                return False
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.data = img_data
            b64 = base64.b64encode(pic.write()).decode("ascii")
            audio.pop("metadata_block_picture", None)
            audio["metadata_block_picture"] = [b64]
            audio.save()
        elif ext in (".m4a", ".mp4"):
            audio = MP4(filepath)
            if audio.tags is None:
                audio.add_tags()
            fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(img_data, imageformat=fmt)]
            audio.save()
        else:
            return False
        return True
    except Exception as e:
        print(
            ui.error(f"  [!] Failed to embed art in {os.path.basename(filepath)}: {e}"),
            file=sys.stderr,
        )
        return False


def run_embed_art(
    root,
    *,
    dry_run: bool = True,
    fetch: bool = False,
    log_path=None,
    assume_yes: bool = False,
    quiet: bool = False,
    json_mode: bool = False,
    _title: str = "lattice embedArt - Cover Art Embedder",
) -> int:
    """Embed each album folder's cover image into its audio files that lack
    embedded art. The package write mode behind `lattice --embedArt` (the
    6.7.0 fold of scripts/slipcover.py): dry-run by default, --apply
    performs, logged (default <root>/embedart.log). --fetch additionally
    downloads a cover from the iTunes Search API for folders with no art at
    all — a read-only lookup and a written cover.jpg, the same opt-in
    network shape as --lyrics. Files that already carry embedded art are
    never touched. Returns 1 when the root is unusable, the log is
    unopenable, or any file errored, else 0."""
    root = str(root)
    if not HAVE_MUTAGEN_BASE:
        print("ERROR: mutagen is required for art embedding.", file=sys.stderr)
        return 2
    if not os.path.isdir(root):
        print(f"[!] Directory not found: {root}", file=sys.stderr)
        return 1

    if log_path is None:
        log_path = os.path.join(root, "embedart.log")

    if not quiet and not json_mode:
        ui.print_header(f"{_title}{' [DRY RUN]' if dry_run else ''}")
        print(f"Target: {root}")
        print(f"Fetch missing covers from iTunes: {'Yes' if fetch else 'No'}\n")

    log_fh = None
    if not dry_run:
        try:
            log_fh = open(log_path, "a", encoding="utf-8")
        except OSError as e:
            print(ui.error(f"cannot open log file {log_path}: {e}"), file=sys.stderr)
            return 1

    def log(msg: str) -> None:
        if not quiet and not json_mode:
            ui.tqdm.write(msg)
        if log_fh is not None:
            ts = datetime.now().isoformat(timespec="seconds")
            log_fh.write(f"[{ts}] {ui.color(msg, '')}\n")

    try:
        # The worklist holds paths, not image bytes: covers are read once
        # per folder during the apply pass, never held for the whole tree.
        worklist: list[tuple[str, str]] = []  # (filepath, ext)
        cover_of: dict[str, str] = {}  # dirpath -> cover path (scan-time)
        fetch_plan: dict[str, tuple[str, list[tuple[str, str]]]] = {}
        bare_dirs = 0
        for _r, dirpath, _dirs, files in iter_audio_dirs(root):
            audio = sorted(f for f in files if is_audio(f))
            if not audio:
                continue
            cover = _find_cover_file(dirpath)
            missing_art: list[tuple[str, str]] = []
            has_embedded = False
            for f in audio:
                ext = os.path.splitext(f)[1].lower()
                extractor = _ART_EXTRACTORS.get(ext)
                if extractor is None:
                    continue
                filepath = os.path.join(dirpath, f)
                if extractor(filepath) is None:
                    missing_art.append((filepath, ext))
                else:
                    has_embedded = True
                    if cover is None:
                        break
            if cover is None:
                if has_embedded:
                    continue
                bare_dirs += 1
                if fetch:
                    fetch_plan[dirpath] = (os.path.join(dirpath, audio[0]), missing_art)
                    if not quiet and not json_mode:
                        print(f"  [fetch] {dirpath}")
            else:
                cover_of[dirpath] = cover
                worklist.extend(missing_art)

        if not worklist and not fetch_plan:
            if json_mode:
                print(
                    json_summary(
                        "embedArt",
                        root,
                        dry_run,
                        {
                            "files_missing_art": 0,
                            "embedded": 0,
                            "fetched_covers": 0,
                            "errors": 0,
                        },
                    ),
                    end="",
                )
            elif not quiet:
                print(ui.success("No files need cover art embedded. Nothing to do."))
            return 0

        if not quiet and not json_mode:
            head = "[DRY RUN] " if dry_run else ""
            print(
                f"{head}{len(worklist)} file(s) missing embedded art in folders "
                f"with a cover image ({bare_dirs} folder(s) with no art at all"
                + (", --fetch on" if fetch else "")
                + ")\n"
            )
            for filepath, ext in worklist:
                print(f"  {os.path.relpath(filepath, root)}  [{ext}]")

        if dry_run:
            if json_mode:
                print(
                    json_summary(
                        "embedArt",
                        root,
                        True,
                        {
                            "files_missing_art": len(worklist),
                            "embedded": 0,
                            "fetched_covers": len(fetch_plan),
                            "errors": 0,
                        },
                    ),
                    end="",
                )
                return 0
            if not quiet:
                print("\nDry run: no files modified.")
            return 0

        if not assume_yes and not json_mode and sys.stdin.isatty():
            prompt = f"Embed the folder art into {len(worklist)} file(s)?"
            if fetch_plan:
                prompt = f"Fetch covers for {len(fetch_plan)} folder(s) and embed available art?"
            try:
                proceed = confirm(f"\n{prompt}", danger=True)
            except EOFError:
                proceed = False
            if not proceed:
                log("Aborted by user; no files modified.")
                return 0

        errors = 0
        fetched = 0
        for dirpath, (first_audio, missing_art) in fetch_plan.items():
            try:
                cover = fetch_art_for_dir(dirpath, first_audio)
            except OSError as e:
                print(
                    f"error: could not write cover art in {dirpath}: {e}",
                    file=sys.stderr,
                )
                log(f"  [!] cover write failed in {dirpath}: {e}")
                errors += 1
                continue
            if cover is None:
                log(f"  [!] no cover found for {dirpath}")
                continue
            fetched += 1
            cover_of[dirpath] = cover
            worklist.extend(missing_art)
            log(f"  fetched cover.jpg for {dirpath}")

        if worklist:
            log(f"Embedding folder art into {len(worklist)} file(s) under {root}")
        embedded = 0
        pbar = _make_pbar(len(worklist), ui.info("Embedding art"), quiet)
        img_cache: dict[str, tuple[bytes, str]] = {}
        for filepath, ext in worklist:
            dirpath = os.path.dirname(filepath)
            if dirpath not in img_cache:
                cover = cover_of[dirpath]
                try:
                    with open(cover, "rb") as cf:
                        data = cf.read()
                    mime = _looks_like_image(data)
                    if mime is None:
                        mime = "image/jpeg"
                    img_cache[dirpath] = (data, mime)
                except OSError as e:
                    log(
                        f"  [!] {os.path.relpath(filepath, root)}: cover unreadable: {e}"
                    )
                    errors += 1
                    pbar.update(1)
                    continue
            data, mime = img_cache[dirpath]
            if embed_art_file(filepath, ext, data, mime):
                embedded += 1
                log(f"  embedded {mime} into {os.path.relpath(filepath, root)}")
            else:
                errors += 1
                log(f"  [!] FAILED {os.path.relpath(filepath, root)}")
            pbar.update(1)
        pbar.close()
        log(f"-> embedded {embedded}; fetched {fetched} cover(s); {errors} error(s).")
        if json_mode:
            print(
                json_summary(
                    "embedArt",
                    root,
                    False,
                    {
                        "files_missing_art": len(worklist),
                        "embedded": embedded,
                        "fetched_covers": fetched,
                        "errors": errors,
                    },
                ),
                end="",
            )
        if errors:
            return 1
    finally:
        if log_fh is not None:
            log_fh.close()

    return 0
