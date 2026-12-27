"""Read-only portable audio preservation manifest and baseline verification (issue #63).

Separates four distinct fixity / equivalence levels without conflating them:
  1. full_file: SHA-256 over all bytes of the file (changes on any retag or
     same-size/same-mtime byte drift; never relies on size/mtime or samples).
  2. encoded_stream: SHA-256 over parsed container audio ranges (reuses
     audit._audio_regions for MP3/FLAC/M4A so retags leave this digest
     unchanged; unsupported or malformed containers are marked explicitly
     rather than falling back to head/tail samples or duration).
  3. flac_streaminfo: RFC 9639 decoded-PCM MD5 from the FLAC STREAMINFO block
     (explicitly scoped to decoded PCM, never the complete file; all-zero
     MD5 is reported as unset).
  4. decoded_pcm (opt-in --decode-pcm): SHA-256 over full decoded PCM samples
     streamed from ffmpeg, recording tool version and exact coverage
     (unverified when ffmpeg is unavailable, fails, or emits decode errors).

Manifests are strictly portable and read-only:
  - Root-relative POSIX identities only (no absolute paths, safe across root
    relocation).
  - Optional album-associated extras (--include-extras: artwork, cue, log,
    lyrics, extras) record only path, role, size, and full-file SHA-256;
    file contents and private lyric text are never exported.
  - Baseline verification (--verifyManifest) compares against either a live
    root or an independently supplied replica manifest (--replica) with
    changed/missing/unknown/partial/ok outcomes, never resetting the baseline
    or modifying any file in the library.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone

from lattice.config import COVER_NAMES, DEFAULT_LAYOUT, VERSION
from lattice.modes.audit import _audio_regions
from lattice.modes.integrity import _FFMPEG_DEMUXER
from lattice.modes.library import _scan_album_dirs
from lattice.utils import (
    STDOUT_REPORT,
    _make_pbar,
    emit_report,
    is_audio,
    json_report,
    resolve_output,
)

MANIFEST_SCHEMA = "lattice.audio_preservation_manifest"
MANIFEST_SCHEMA_VERSION = "1.0"

_HASH_CHUNK = 65536
_AUDIO_STREAM_FORMATS = {".mp3": "mp3", ".flac": "flac", ".m4a": "m4a"}
_ARTWORK_EXTS = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
)
_LYRIC_EXTS = frozenset({".lrc"})

_EQUIVALENCE_MODEL = {
    "full_file": (
        "Complete file bytes (changes on retag, container edit, or byte drift; "
        "size/mtime and partial samples are never proof)."
    ),
    "encoded_stream": (
        "Parsed container audio payload bytes only (survives retags; "
        "container-specific; unsupported/malformed containers stay unverified)."
    ),
    "decoded_pcm": (
        "Full decoded PCM sample stream from an external decoder with recorded "
        "tool version (distinct from full-file and encoded-stream equality; "
        "duration or sample checks are never proof)."
    ),
    "flac_streaminfo_md5": (
        "RFC 9639 decoded-PCM MD5 from the FLAC STREAMINFO block; applies to "
        "decoded PCM only, never the complete FLAC file."
    ),
}


def _posix_relpath(path: str, root: str) -> str:
    rel = os.path.relpath(path, root).replace(os.sep, "/")
    if os.altsep:
        rel = rel.replace(os.altsep, "/")
    norm = posixpath.normpath(rel)
    if (
        norm in ("", ".")
        or norm.startswith("/")
        or norm == ".."
        or norm.startswith("../")
    ):
        raise ValueError(f"path escapes root boundary: {rel!r}")
    return norm


def _sanitize_oserror(err: OSError) -> str:
    """Format an OSError without leaking the host's absolute path (e.filename)."""
    return err.strerror or type(err).__name__


def _sanitize_stderr(
    text: str, full_path: str, relpath: str, root_real: str | None
) -> str:
    """Strip host-absolute paths from decoder stderr before storing in a
    portable manifest."""
    out = text.replace(full_path, relpath)
    if root_real:
        prefix = root_real if root_real.endswith(os.sep) else root_real + os.sep
        out = out.replace(prefix, "").replace(root_real, "<root>")
    return out


def _validate_relpath(relpath: object) -> str:
    if not isinstance(relpath, str) or not relpath:
        raise ValueError("manifest entry has empty or non-string relpath")
    if relpath.startswith("/") or relpath.startswith("\\") or "\x00" in relpath:
        raise ValueError(f"manifest relpath must be root-relative POSIX: {relpath!r}")
    parts = relpath.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"manifest relpath contains invalid segment: {relpath!r}")
    if len(parts[0]) >= 2 and parts[0][1] == ":":
        raise ValueError(f"manifest relpath must not carry a drive prefix: {relpath!r}")
    return relpath


def _parse_flac_streaminfo_md5(path: str) -> dict:
    """Read the RFC 9639 STREAMINFO decoded-PCM MD5 from a FLAC file.

    Returns a structured evidence dict explicitly scoped to decoded PCM,
    distinguishing present, unset (all zeros), and malformed headers."""
    try:
        with open(path, "rb") as fh:
            header = fh.read(42)
    except OSError as e:
        return {
            "algorithm": "md5",
            "scope": "decoded_pcm_rfc9639",
            "digest": None,
            "status": "unreadable",
            "reason": _sanitize_oserror(e),
        }

    if len(header) < 42 or header[:4] != b"fLaC":
        return {
            "algorithm": "md5",
            "scope": "decoded_pcm_rfc9639",
            "digest": None,
            "status": "malformed",
            "reason": "missing fLaC magic or truncated STREAMINFO block",
        }
    block_type = header[4] & 0x7F
    block_len = int.from_bytes(header[5:8], "big")
    if block_type != 0 or block_len != 34:
        return {
            "algorithm": "md5",
            "scope": "decoded_pcm_rfc9639",
            "digest": None,
            "status": "malformed",
            "reason": f"first metadata block is not 34-byte STREAMINFO (type={block_type}, len={block_len})",
        }
    md5_hex = header[26:42].hex()
    if md5_hex == "0" * 32:
        return {
            "algorithm": "md5",
            "scope": "decoded_pcm_rfc9639",
            "digest": None,
            "status": "unset",
            "reason": "STREAMINFO decoded-PCM MD5 is all zeros (unset per RFC 9639)",
        }
    return {
        "algorithm": "md5",
        "scope": "decoded_pcm_rfc9639",
        "digest": md5_hex,
        "status": "present",
        "reason": None,
    }


def _hash_full_and_encoded(path: str, ext: str) -> tuple[int, str, dict]:
    """Stream-hash the full file and (when container boundaries parse cleanly)
    the exact encoded audio stream bytes in one pass. Never falls back to
    head/tail samples or duration."""
    size = os.path.getsize(path)
    fmt = _AUDIO_STREAM_FORMATS.get(ext)
    regions: list[tuple[int, int]] | None = None
    region_reason: str | None = None

    if fmt is not None:
        if size > 0:
            with open(path, "rb") as fh:
                regions = _audio_regions(fh, ext, size)
            if not regions or sum(end - start for start, end in regions) <= 0:
                regions = None
                region_reason = (
                    f"malformed or unreadable {fmt} container audio boundaries"
                )
        else:
            region_reason = "empty audio file"

    h_full = hashlib.sha256()
    h_stream = hashlib.sha256() if regions is not None else None
    stream_bytes = 0
    active = list(regions) if regions is not None else []
    pos = 0
    with open(path, "rb") as fh:
        while chunk := fh.read(_HASH_CHUNK):
            h_full.update(chunk)
            if h_stream is not None:
                chunk_end = pos + len(chunk)
                while active and active[0][1] <= pos:
                    active.pop(0)
                for start, end in active:
                    if start >= chunk_end:
                        break
                    lo = max(pos, start)
                    hi = min(chunk_end, end)
                    if hi > lo:
                        h_stream.update(chunk[lo - pos : hi - pos])
                        stream_bytes += hi - lo
            pos += len(chunk)

    if fmt is None:
        encoded_stream = {
            "algorithm": "sha256",
            "digest": None,
            "coverage": "unsupported_container",
            "byte_count": None,
            "format": ext.lstrip(".") or "unknown",
            "status": "unsupported",
            "reason": (
                f"exact encoded-stream range parsing is unsupported for {ext or 'unknown'}; "
                "sample or duration is never proof"
            ),
        }
    elif h_stream is None or stream_bytes <= 0:
        encoded_stream = {
            "algorithm": "sha256",
            "digest": None,
            "coverage": "malformed_container",
            "byte_count": 0,
            "format": fmt,
            "status": "unverified",
            "reason": region_reason or "could not locate encoded audio stream ranges",
        }
    else:
        encoded_stream = {
            "algorithm": "sha256",
            "digest": h_stream.hexdigest(),
            "coverage": "exact_container_audio_ranges",
            "byte_count": stream_bytes,
            "format": fmt,
            "status": "verified",
            "reason": None,
        }
    return pos, h_full.hexdigest(), encoded_stream


def _hash_full_only(path: str) -> tuple[int, str]:
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while chunk := fh.read(_HASH_CHUNK):
            h.update(chunk)
            total += len(chunk)
    return total, h.hexdigest()


def _detect_ffmpeg_version(ffmpeg_bin: str | None) -> tuple[str | None, str | None]:
    exe = ffmpeg_bin or shutil.which("ffmpeg")
    if not exe:
        return None, None
    try:
        proc = subprocess.run(
            [exe, "-version"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        raw = proc.stdout or b""
        first = (
            raw.decode("utf-8", errors="ignore").splitlines()[0].strip() if raw else ""
        )
        return exe, first or "unknown"
    except OSError, subprocess.CalledProcessError:
        return None, None


def _decode_pcm_sha256(
    path: str,
    ffmpeg_exe: str | None,
    ffmpeg_version: str | None,
    *,
    relpath: str = "",
    root_real: str | None = None,
) -> dict:
    """Stream-decode audio to canonical s32le PCM via ffmpeg and hash the
    decoded PCM bytes. Fails closed to status='unverified' if the decoder is
    unavailable, exits nonzero, emits error-level stderr, or yields 0 bytes."""
    if not ffmpeg_exe:
        return {
            "algorithm": "sha256",
            "digest": None,
            "coverage": "none",
            "byte_count": None,
            "format": "pcm_s32le",
            "tool": "ffmpeg",
            "tool_version": None,
            "status": "unverified",
            "reason": "ffmpeg decoder unavailable",
        }

    cmd = [ffmpeg_exe, "-nostdin", "-v", "error"]
    demuxer = _FFMPEG_DEMUXER.get(os.path.splitext(path)[1].lower())
    if demuxer:
        cmd += ["-f", demuxer]
    cmd += [
        "-i",
        path,
        "-vn",
        "-sn",
        "-dn",
        "-map",
        "0:a:0",
        "-f",
        "s32le",
        "-acodec",
        "pcm_s32le",
        "-",
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        return {
            "algorithm": "sha256",
            "digest": None,
            "coverage": "failed_decode",
            "byte_count": None,
            "format": "pcm_s32le",
            "tool": "ffmpeg",
            "tool_version": ffmpeg_version,
            "status": "unverified",
            "reason": f"decoder spawn failed: {_sanitize_oserror(e)}",
        }

    h = hashlib.sha256()
    pcm_bytes = 0
    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        while err_chunk := proc.stderr.read(_HASH_CHUNK):
            stderr_chunks.append(err_chunk)

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    try:
        assert proc.stdout is not None and proc.stderr is not None
        stderr_thread.start()
        while chunk := proc.stdout.read(_HASH_CHUNK):
            h.update(chunk)
            pcm_bytes += len(chunk)
        stderr_thread.join()
        rc = proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        stderr_thread.join(timeout=1.0)
        raise

    raw_err = b"".join(stderr_chunks).decode("utf-8", errors="ignore").strip()
    err_detail = _sanitize_stderr(
        raw_err, path, relpath or os.path.basename(path), root_real
    )
    if rc != 0 or err_detail or pcm_bytes <= 0:
        return {
            "algorithm": "sha256",
            "digest": None,
            "coverage": "failed_decode",
            "byte_count": pcm_bytes,
            "format": "pcm_s32le",
            "tool": "ffmpeg",
            "tool_version": ffmpeg_version,
            "status": "unverified",
            "reason": err_detail or "decoder exited nonzero or produced no PCM data",
        }
    return {
        "algorithm": "sha256",
        "digest": h.hexdigest(),
        "coverage": "full_decoded_pcm",
        "byte_count": pcm_bytes,
        "format": "pcm_s32le",
        "tool": "ffmpeg",
        "tool_version": ffmpeg_version,
        "status": "verified",
        "reason": None,
    }


def _classify_extra_role(filename: str, track_stems: set[str]) -> str:
    low = filename.lower()
    stem, ext = os.path.splitext(low)
    if low in COVER_NAMES or ext in _ARTWORK_EXTS:
        return "artwork"
    if ext == ".cue":
        return "cue"
    if ext == ".log":
        return "log"
    if ext in _LYRIC_EXTS or (ext == ".txt" and stem in track_stems):
        return "lyrics"
    return "extra"


def _compute_bag_digest(entries: list[dict]) -> str:
    """Deterministic BagIt-style payload digest over sorted root-relative
    entries (relpath, kind, size, full-file SHA-256)."""
    h = hashlib.sha256()
    for e in sorted(entries, key=lambda x: x["relpath"]):
        ff = e.get("full_file") or {}
        line = f"{e['relpath']}\t{e['kind']}\t{e.get('size', '')}\t{ff.get('digest') or ''}\n"
        h.update(line.encode("utf-8"))
    return h.hexdigest()


def build_manifest(
    root: str,
    *,
    layout: str = DEFAULT_LAYOUT,
    where=None,
    where_expr: str | None = None,
    include_extras: bool = False,
    decode_pcm: bool = False,
    ffmpeg: str | None = None,
    quiet: bool = False,
) -> dict:
    """Build a read-only portable audio preservation manifest dict for one root.

    Never writes or deletes files, never uses the network, never emits
    absolute paths or private lyric/file contents."""
    root_real = os.path.realpath(os.path.abspath(os.path.expanduser(str(root))))
    if not os.path.isdir(root_real):
        raise ValueError(f"library root does not exist: {root}")

    unreadable_dirs: list[str] = []
    unreadable_files: list[dict] = []
    skipped_symlinks = 0

    def _on_walk_error(err: OSError) -> None:
        bad = getattr(err, "filename", None)
        if bad:
            try:
                rel = _posix_relpath(bad, root_real)
            except ValueError:
                rel = os.path.basename(bad) or "."
        else:
            rel = "."
        unreadable_dirs.append(rel)

    allowed_album_dirs: set[str] | None = None
    if where is not None:
        pbar_w = _make_pbar(0, "Filtering albums", quiet)
        album_dirs = _scan_album_dirs(root_real, layout, pbar_w, where=where)
        pbar_w.close()
        allowed_album_dirs = {os.path.realpath(ad.path) for ad in album_dirs}

    audio_targets: list[tuple[str, str]] = []
    extra_targets: list[tuple[str, str, str]] = []

    for dirpath, dirnames, filenames in os.walk(
        root_real, onerror=_on_walk_error, followlinks=False
    ):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".") and not os.path.islink(os.path.join(dirpath, d))
        )
        dir_real = os.path.realpath(dirpath)
        if allowed_album_dirs is not None and dir_real not in allowed_album_dirs:
            continue

        visible = [f for f in sorted(filenames) if not f.startswith(".")]
        dir_audio: list[tuple[str, str]] = []
        dir_non_audio: list[tuple[str, str]] = []
        track_stems: set[str] = set()

        for fn in visible:
            full = os.path.join(dirpath, fn)
            try:
                lst = os.lstat(full)
            except OSError as e:
                rel = _posix_relpath(full, root_real)
                unreadable_files.append({"relpath": rel, "error": _sanitize_oserror(e)})
                continue
            if stat.S_ISLNK(lst.st_mode):
                skipped_symlinks += 1
                continue
            if not stat.S_ISREG(lst.st_mode):
                continue
            rel = _posix_relpath(full, root_real)
            if is_audio(fn):
                dir_audio.append((full, rel))
                track_stems.add(os.path.splitext(fn)[0].lower())
            else:
                dir_non_audio.append((full, rel))

        audio_targets.extend(dir_audio)
        if include_extras and dir_audio:
            for full, rel in dir_non_audio:
                role = _classify_extra_role(os.path.basename(full), track_stems)
                extra_targets.append((full, rel, role))

    ffmpeg_exe, ffmpeg_version = (
        _detect_ffmpeg_version(ffmpeg) if decode_pcm else (None, None)
    )

    entries: list[dict] = []
    total_work = len(audio_targets) + len(extra_targets)
    pbar = _make_pbar(total_work, "Building preservation manifest", quiet)
    try:
        for full, rel in audio_targets:
            ext = os.path.splitext(full)[1].lower()
            try:
                size, full_sha, encoded_stream = _hash_full_and_encoded(full, ext)
            except OSError as e:
                unreadable_files.append({"relpath": rel, "error": _sanitize_oserror(e)})
                pbar.update(1)
                continue

            entry: dict = {
                "relpath": rel,
                "kind": "audio",
                "role": "audio",
                "ext": ext,
                "size": size,
                "full_file": {
                    "algorithm": "sha256",
                    "digest": full_sha,
                    "coverage": "full_file",
                },
                "encoded_stream": encoded_stream,
            }
            if ext == ".flac":
                entry["flac_streaminfo"] = _parse_flac_streaminfo_md5(full)
            if decode_pcm:
                entry["decoded_pcm"] = _decode_pcm_sha256(
                    full,
                    ffmpeg_exe,
                    ffmpeg_version,
                    relpath=rel,
                    root_real=root_real,
                )
            else:
                entry["decoded_pcm"] = {
                    "algorithm": "sha256",
                    "digest": None,
                    "coverage": "none",
                    "byte_count": None,
                    "format": "pcm_s32le",
                    "tool": None,
                    "tool_version": None,
                    "status": "not_requested",
                    "reason": None,
                }
            entries.append(entry)
            pbar.update(1)

        for full, rel, role in extra_targets:
            ext = os.path.splitext(full)[1].lower()
            try:
                size, full_sha = _hash_full_only(full)
            except OSError as e:
                unreadable_files.append({"relpath": rel, "error": _sanitize_oserror(e)})
                pbar.update(1)
                continue
            entries.append(
                {
                    "relpath": rel,
                    "kind": "extra",
                    "role": role,
                    "ext": ext,
                    "size": size,
                    "full_file": {
                        "algorithm": "sha256",
                        "digest": full_sha,
                        "coverage": "full_file",
                    },
                }
            )
            pbar.update(1)
    finally:
        pbar.close()

    entries.sort(key=lambda e: e["relpath"])
    unreadable_dirs.sort()
    unreadable_files.sort(key=lambda x: x["relpath"])
    bag_sha = _compute_bag_digest(entries)
    audio_count = sum(1 for e in entries if e["kind"] == "audio")
    extra_count = sum(1 for e in entries if e["kind"] == "extra")

    return {
        "schema": MANIFEST_SCHEMA,
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generator": {
            "name": "lattice-music",
            "version": VERSION,
        },
        "scope": {
            "layout": layout,
            "where": where_expr,
            "include_extras": bool(include_extras),
            "decode_pcm": bool(decode_pcm),
        },
        "traversal": {
            "complete": not unreadable_dirs and not unreadable_files,
            "interrupted": False,
            "unreadable_dirs": unreadable_dirs,
            "unreadable_files": unreadable_files,
            "skipped_symlinks": skipped_symlinks,
            "audio_count": audio_count,
            "extra_count": extra_count,
        },
        "equivalence_model": dict(_EQUIVALENCE_MODEL),
        "decoders": {
            "ffmpeg": {
                "requested": bool(decode_pcm),
                "available": bool(ffmpeg_exe),
                "version": ffmpeg_version,
            }
        },
        "bag_digest": {
            "algorithm": "sha256",
            "entries_digest": bag_sha,
        },
        "entries": entries,
    }


def validate_manifest_doc(doc: object) -> dict:
    """Validate a loaded preservation manifest dict; raise ValueError on any
    schema violation, missing required fields, or non-portable path."""
    if not isinstance(doc, dict):
        raise ValueError("manifest must be a JSON object")
    if doc.get("schema") != MANIFEST_SCHEMA:
        raise ValueError(
            f"unsupported manifest schema: {doc.get('schema')!r} "
            f"(expected {MANIFEST_SCHEMA!r})"
        )
    if doc.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise ValueError(
            f"unsupported manifest schema_version: {doc.get('schema_version')!r}"
        )
    entries = doc.get("entries")
    if not isinstance(entries, list):
        raise ValueError("manifest 'entries' must be a list")
    for section in ("traversal", "scope", "bag_digest"):
        val = doc.get(section)
        if val is not None and not isinstance(val, dict):
            raise ValueError(f"manifest '{section}' must be an object")
    trav = doc.get("traversal")
    if isinstance(trav, dict):
        for list_key in ("unreadable_dirs", "unreadable_files"):
            lv = trav.get(list_key)
            if lv is not None and not isinstance(lv, list):
                raise ValueError(f"manifest traversal '{list_key}' must be a list")
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("manifest entry must be an object")
        rel = _validate_relpath(entry.get("relpath"))
        if rel in seen:
            raise ValueError(f"duplicate manifest entry for {rel!r}")
        seen.add(rel)
        if entry.get("kind") not in ("audio", "extra"):
            raise ValueError(f"invalid entry kind for {rel!r}: {entry.get('kind')!r}")
        ff = entry.get("full_file")
        if not isinstance(ff, dict) or ff.get("algorithm") != "sha256":
            raise ValueError(f"invalid full_file digest block for {rel!r}")
        for sub in ("encoded_stream", "decoded_pcm", "flac_streaminfo"):
            sv = entry.get(sub)
            if sv is not None and not isinstance(sv, dict):
                raise ValueError(f"invalid '{sub}' block for {rel!r}")
    return doc


def load_manifest(path: str) -> dict:
    """Read and validate a preservation manifest JSON file strictly read-only."""
    resolved = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(resolved):
        raise ValueError(f"manifest file not found: {resolved}")
    try:
        with open(resolved, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"cannot read manifest {resolved}: {e}") from e
    return validate_manifest_doc(doc)


def compare_manifests(baseline: dict, current: dict) -> dict:
    """Compare a durable baseline preservation manifest against a current scan
    or independently supplied replica manifest.

    Outcomes per entry:
      - ok: full-file SHA-256 and all verified audio layers match
      - changed: full-file bytes changed (sub-classified as
        retagged_stream_intact when verified encoded-stream or decoded-PCM
        evidence still matches, else content_changed)
      - missing: baseline entry is absent in current
      - unknown: unreadable or degraded verification evidence
      - partial: baseline had verified evidence (e.g. decoded_pcm) that
        current did not verify, or traversal was incomplete/interrupted
      - unexpected: extra entry present in current but absent in baseline
    """
    validate_manifest_doc(baseline)
    validate_manifest_doc(current)

    base_trav = baseline.get("traversal") or {}
    curr_trav = current.get("traversal") or {}
    traversal_issues: list[str] = []
    if not base_trav.get("complete", True) or base_trav.get("interrupted", False):
        traversal_issues.append(
            "baseline manifest traversal was incomplete or interrupted"
        )
    if not curr_trav.get("complete", True) or curr_trav.get("interrupted", False):
        traversal_issues.append(
            "target scan or replica traversal was incomplete or interrupted"
        )
    for u in curr_trav.get("unreadable_dirs") or []:
        traversal_issues.append(f"unreadable directory in target: {u}")
    for uf in curr_trav.get("unreadable_files") or []:
        rel = uf.get("relpath", "?") if isinstance(uf, dict) else str(uf)
        traversal_issues.append(f"unreadable file in target: {rel}")

    base_entries = {e["relpath"]: e for e in baseline["entries"]}
    curr_entries = {e["relpath"]: e for e in current["entries"]}
    curr_unreadable = {
        uf["relpath"]: uf.get("error", "unreadable")
        for uf in (curr_trav.get("unreadable_files") or [])
        if isinstance(uf, dict) and "relpath" in uf
    }
    curr_unreadable_dirs = [
        d for d in (curr_trav.get("unreadable_dirs") or []) if isinstance(d, str) and d
    ]

    def _under_unreadable_dir(rel: str) -> str | None:
        for d in curr_unreadable_dirs:
            if d == "." or rel == d or rel.startswith(d + "/"):
                return d
        return None

    ok_items: list[dict] = []
    changed_items: list[dict] = []
    missing_items: list[dict] = []
    unknown_items: list[dict] = []
    partial_items: list[dict] = []
    unexpected_items: list[dict] = []

    for rel in sorted(base_entries):
        b = base_entries[rel]
        if rel in curr_unreadable:
            unknown_items.append(
                {
                    "relpath": rel,
                    "kind": b["kind"],
                    "role": b.get("role"),
                    "outcome": "unknown",
                    "reason": f"target unreadable: {curr_unreadable[rel]}",
                }
            )
            continue

        c = curr_entries.get(rel)
        if c is None:
            bad_dir = _under_unreadable_dir(rel)
            if bad_dir is not None:
                unknown_items.append(
                    {
                        "relpath": rel,
                        "kind": b["kind"],
                        "role": b.get("role"),
                        "outcome": "unknown",
                        "reason": f"unreadable target directory: {bad_dir}",
                    }
                )
            else:
                missing_items.append(
                    {
                        "relpath": rel,
                        "kind": b["kind"],
                        "role": b.get("role"),
                        "outcome": "missing",
                        "reason": "present in baseline, absent in target",
                    }
                )
            continue

        b_sha = (b.get("full_file") or {}).get("digest")
        c_sha = (c.get("full_file") or {}).get("digest")
        if not b_sha or not c_sha:
            unknown_items.append(
                {
                    "relpath": rel,
                    "kind": b["kind"],
                    "role": b.get("role"),
                    "outcome": "unknown",
                    "reason": "missing full-file SHA-256 digest",
                }
            )
            continue

        b_stream = b.get("encoded_stream") or {}
        c_stream = c.get("encoded_stream") or {}
        b_pcm = b.get("decoded_pcm") or {}
        c_pcm = c.get("decoded_pcm") or {}
        b_flac = b.get("flac_streaminfo") or {}
        c_flac = c.get("flac_streaminfo") or {}

        stream_both_verified = (
            b_stream.get("status") == "verified"
            and c_stream.get("status") == "verified"
            and bool(b_stream.get("digest"))
            and bool(c_stream.get("digest"))
        )
        stream_equal = stream_both_verified and (
            b_stream.get("digest") == c_stream.get("digest")
        )

        pcm_both_verified = (
            b_pcm.get("status") == "verified"
            and c_pcm.get("status") == "verified"
            and bool(b_pcm.get("digest"))
            and bool(c_pcm.get("digest"))
        )
        pcm_equal = pcm_both_verified and (b_pcm.get("digest") == c_pcm.get("digest"))

        full_equal = b_sha == c_sha and b.get("size") == c.get("size")

        if not full_equal:
            # Distinguish retag/container-only change (verified encoded audio
            # stream or verified decoded PCM matches) from real audio/content
            # change.
            if stream_equal or pcm_equal:
                detail_class = "retagged_stream_intact"
                reason = (
                    "full-file SHA-256 changed, but verified encoded audio stream "
                    "is identical"
                    if stream_equal
                    else "full-file SHA-256 changed, but verified decoded PCM is identical"
                )
            else:
                detail_class = "content_changed"
                if b.get("size") == c.get("size"):
                    reason = (
                        "same-size byte drift: full-file SHA-256 changed "
                        "(encoded stream changed or unverified)"
                    )
                else:
                    reason = "full-file bytes changed"
            changed_items.append(
                {
                    "relpath": rel,
                    "kind": b["kind"],
                    "role": b.get("role"),
                    "outcome": "changed",
                    "detail_class": detail_class,
                    "baseline_full_sha256": b_sha,
                    "target_full_sha256": c_sha,
                    "encoded_stream_equal": stream_equal
                    if stream_both_verified
                    else None,
                    "decoded_pcm_equal": pcm_equal if pcm_both_verified else None,
                    "reason": reason,
                }
            )
            continue

        # Full-file bytes match; still check consistency of audio layers and
        # whether any baseline-verified evidence went unverified in target.
        if stream_both_verified and not stream_equal:
            changed_items.append(
                {
                    "relpath": rel,
                    "kind": b["kind"],
                    "role": b.get("role"),
                    "outcome": "changed",
                    "detail_class": "stream_mismatch",
                    "reason": "encoded-stream digest disagreed despite matching full-file hash",
                }
            )
            continue

        if (
            b_flac.get("status") == "present"
            and c_flac.get("status") == "present"
            and b_flac.get("digest") != c_flac.get("digest")
        ):
            changed_items.append(
                {
                    "relpath": rel,
                    "kind": b["kind"],
                    "role": b.get("role"),
                    "outcome": "changed",
                    "detail_class": "flac_streaminfo_mismatch",
                    "reason": "FLAC STREAMINFO decoded-PCM MD5 disagreed",
                }
            )
            continue

        if pcm_both_verified and not pcm_equal:
            changed_items.append(
                {
                    "relpath": rel,
                    "kind": b["kind"],
                    "role": b.get("role"),
                    "outcome": "changed",
                    "detail_class": "decoded_pcm_mismatch",
                    "reason": "decoded-PCM SHA-256 disagreed",
                }
            )
            continue

        if (
            b_stream.get("status") == "verified"
            and c_stream.get("status") != "verified"
        ):
            unknown_items.append(
                {
                    "relpath": rel,
                    "kind": b["kind"],
                    "role": b.get("role"),
                    "outcome": "unknown",
                    "reason": (
                        "baseline had verified encoded-stream hash, but target "
                        f"stream status is {c_stream.get('status')!r}"
                    ),
                }
            )
            continue

        if b_pcm.get("status") == "verified" and c_pcm.get("status") != "verified":
            partial_items.append(
                {
                    "relpath": rel,
                    "kind": b["kind"],
                    "role": b.get("role"),
                    "outcome": "partial",
                    "reason": (
                        "full-file matched, but baseline decoded-PCM evidence "
                        f"was not verified in target ({c_pcm.get('status')})"
                    ),
                }
            )
            continue

        if c_pcm.get("status") == "unverified":
            partial_items.append(
                {
                    "relpath": rel,
                    "kind": b["kind"],
                    "role": b.get("role"),
                    "outcome": "partial",
                    "reason": (
                        "full-file matched, but requested decoded-PCM check "
                        f"was unverified: {c_pcm.get('reason')}"
                    ),
                }
            )
            continue

        ok_items.append(
            {
                "relpath": rel,
                "kind": b["kind"],
                "role": b.get("role"),
                "outcome": "ok",
            }
        )

    for rel in sorted(curr_entries):
        if rel not in base_entries:
            c = curr_entries[rel]
            unexpected_items.append(
                {
                    "relpath": rel,
                    "kind": c["kind"],
                    "role": c.get("role"),
                    "outcome": "unexpected",
                    "reason": "present in target, absent in baseline",
                }
            )

    retagged_count = sum(
        1 for x in changed_items if x.get("detail_class") == "retagged_stream_intact"
    )
    counts = {
        "baseline_entries": len(base_entries),
        "target_entries": len(curr_entries),
        "ok": len(ok_items),
        "changed": len(changed_items),
        "retagged_stream_intact": retagged_count,
        "missing": len(missing_items),
        "unknown": len(unknown_items),
        "partial": len(partial_items)
        + (1 if traversal_issues and not partial_items else 0),
        "unexpected": len(unexpected_items),
    }

    findings = (
        len(changed_items)
        + len(missing_items)
        + len(unknown_items)
        + len(partial_items)
        + len(unexpected_items)
        + len(traversal_issues)
    )
    if findings == 0:
        status = "ok"
    elif changed_items:
        status = "changed"
    elif missing_items:
        status = "missing"
    elif unknown_items:
        status = "unknown"
    elif partial_items or traversal_issues:
        status = "partial"
    elif unexpected_items:
        status = "unexpected"
    else:
        status = "unknown"

    return {
        "status": status,
        "findings": findings,
        "bag_digest_match": (
            (baseline.get("bag_digest") or {}).get("entries_digest")
            == (current.get("bag_digest") or {}).get("entries_digest")
        ),
        "traversal_complete": not traversal_issues,
        "traversal_issues": traversal_issues,
        "counts": counts,
        "changed": changed_items,
        "missing": missing_items,
        "unknown": unknown_items,
        "partial": partial_items,
        "unexpected": unexpected_items,
    }


def _write_json_atomic(out_path: str, payload: str) -> None:
    out_dir = os.path.dirname(os.path.abspath(out_path)) or "."
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(out_path)}.", suffix=".tmp", dir=out_dir
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        um = os.umask(0o022)
        os.umask(um)
        os.chmod(tmp_path, 0o666 & ~um)
        os.replace(tmp_path, out_path)
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        dir_fd = os.open(out_dir, dir_flags)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def run_manifest(
    root: str | list[str],
    output: str | None = None,
    *,
    layout: str = DEFAULT_LAYOUT,
    where=None,
    where_expr: str | None = None,
    include_extras: bool = False,
    decode_pcm: bool = False,
    ffmpeg: str | None = None,
    quiet: bool = False,
) -> int:
    """Write a read-only portable audio preservation manifest JSON (stdout by
    default, or atomic file write with --output PATH)."""
    roots = [root] if isinstance(root, (str, os.PathLike)) else list(root)
    if len(roots) != 1:
        print(
            "error: --manifest needs exactly one library root for portable "
            "root-relative identities",
            file=sys.stderr,
        )
        return 2
    target_root = os.path.abspath(os.path.expanduser(str(roots[0])))
    if not os.path.isdir(target_root):
        print(f"error: library root does not exist: {target_root}", file=sys.stderr)
        return 2

    out_path = resolve_output(output)
    if out_path != STDOUT_REPORT and os.path.isdir(out_path):
        print(
            f"error: --manifest output {out_path} is a directory; pass a file path",
            file=sys.stderr,
        )
        return 2

    doc = build_manifest(
        target_root,
        layout=layout,
        where=where,
        where_expr=where_expr,
        include_extras=include_extras,
        decode_pcm=decode_pcm,
        ffmpeg=ffmpeg,
        quiet=quiet,
    )
    rendered = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    if out_path == STDOUT_REPORT:
        sys.stdout.write(rendered)
    else:
        _write_json_atomic(out_path, rendered)
        if not quiet:
            trav = doc["traversal"]
            print(
                f"Preservation manifest written to: {out_path} "
                f"({trav['audio_count']} audio, {trav['extra_count']} extra(s))"
            )
    return 0


def _render_verify_text(
    baseline_label: str,
    target_label: str,
    result: dict,
    *,
    verbose: bool = False,
) -> str:
    c = result["counts"]
    lines = [
        "AUDIO PRESERVATION MANIFEST VERIFICATION",
        f"Baseline: {baseline_label}",
        f"Target:   {target_label}",
        f"Outcome:  {result['status'].upper()} (findings: {result['findings']})",
        f"Bag digest match: {'yes' if result['bag_digest_match'] else 'no'}",
        (
            f"Summary: {c['ok']} ok, {c['changed']} changed "
            f"({c['retagged_stream_intact']} retagged/stream-intact), "
            f"{c['missing']} missing, {c['unknown']} unknown, "
            f"{c['partial']} partial, {c['unexpected']} unexpected"
        ),
        "=" * 70,
        "",
    ]

    if result["traversal_issues"]:
        lines.append(f"[TRAVERSAL / PARTIAL] ({len(result['traversal_issues'])})")
        for msg in result["traversal_issues"]:
            lines.append(f"  - {msg}")
        lines.append("")

    for section, key in (
        ("CHANGED", "changed"),
        ("MISSING", "missing"),
        ("UNKNOWN", "unknown"),
        ("PARTIAL", "partial"),
        ("UNEXPECTED", "unexpected"),
    ):
        items = result[key]
        if not items:
            if verbose:
                lines.append(f"[{section}] (none)")
                lines.append("")
            continue
        lines.append(f"[{section}] ({len(items)})")
        for item in items:
            tag = (
                f" [{item['detail_class']}]"
                if item.get("detail_class")
                else f" [{item.get('role') or item.get('kind')}]"
            )
            lines.append(f"  {item['relpath']}{tag}: {item.get('reason', '')}")
        lines.append("")

    if result["findings"] == 0:
        lines.append("All baseline entries verified intact.")
        lines.append("")
    return "\n".join(lines)


def run_verify_manifest(
    root: str | list[str] | None,
    baseline_path: str,
    output: str | None = None,
    *,
    replica_path: str | None = None,
    layout: str = DEFAULT_LAYOUT,
    where=None,
    where_expr: str | None = None,
    include_extras: bool | None = None,
    decode_pcm: bool = False,
    ffmpeg: str | None = None,
    verbose: bool = False,
    quiet: bool = False,
    json_mode: bool = False,
    fail_on_findings: bool = False,
) -> int:
    """Verify a library tree (or an independently supplied replica manifest)
    against a durable baseline preservation manifest. Strictly read-only:
    never resets or modifies the baseline or any library file."""
    if not baseline_path or not str(baseline_path).strip():
        print("error: blank --verifyManifest path", file=sys.stderr)
        return 2
    if replica_path is not None and not str(replica_path).strip():
        print("error: blank --replica manifest path", file=sys.stderr)
        return 2

    try:
        baseline = load_manifest(baseline_path)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    if replica_path is not None:
        try:
            current = load_manifest(replica_path)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        target_label = f"replica:{os.path.basename(replica_path)}"
        report_root = os.path.basename(replica_path)
    else:
        roots = (
            []
            if root is None
            else ([root] if isinstance(root, (str, os.PathLike)) else list(root))
        )
        if len(roots) != 1:
            print(
                "error: --verifyManifest against a live tree needs exactly one "
                "library root (or pass --replica MANIFEST)",
                file=sys.stderr,
            )
            return 2
        target_root = os.path.abspath(os.path.expanduser(str(roots[0])))
        if not os.path.isdir(target_root):
            print(f"error: library root does not exist: {target_root}", file=sys.stderr)
            return 2
        baseline_where = (baseline.get("scope") or {}).get("where")
        if where is not None and where_expr != baseline_where:
            print(
                "error: --where on --verifyManifest must match the baseline's "
                f"recorded scope (baseline: {baseline_where!r}, requested: {where_expr!r})",
                file=sys.stderr,
            )
            return 2
        effective_extras = (
            bool((baseline.get("scope") or {}).get("include_extras", False))
            if include_extras is None
            else bool(include_extras)
        )
        current = build_manifest(
            target_root,
            layout=layout,
            where=where,
            where_expr=where_expr,
            include_extras=effective_extras,
            decode_pcm=decode_pcm,
            ffmpeg=ffmpeg,
            quiet=quiet,
        )
        target_label = target_root
        report_root = target_root

    result = compare_manifests(baseline, current)
    if json_mode:
        body = json_report(
            "verify_manifest",
            [report_root],
            result["findings"],
            result,
        )
    else:
        body = _render_verify_text(
            os.path.basename(baseline_path),
            target_label,
            result,
            verbose=verbose,
        )

    emit_report(output, body, quiet=quiet or json_mode)
    return 1 if fail_on_findings and result["findings"] > 0 else 0
