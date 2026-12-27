"""Convert FLAC files to Opus (the flac2opus write mode).

The 6.7.0 fold of scripts/flac2opus.py, hardened on the way in and tightened
for byte-level transcode safety (issue #64):

  - A pre-existing same-stem .opus (a multi-format duplicate) is skipped
    outright; it is never overwritten, and no failure path can delete it.
  - Every conversion stages to a unique exclusive same-directory temp file
    (O_CREAT | O_EXCL), encodes with ffmpeg, copies non-ReplayGain tags and
    cover art, verifies post-save duration, metadata coverage, and an
    independent ffmpeg stream decode, fsyncs and hashes the candidate, and
    publishes through an atomic no-clobber primitive (os.link + unlink +
    parent-dir fsync). A late destination collision or unsupported no-clobber
    primitive refuses without falling back to a clobbering replace.
  - Source byte identity (size, full SHA-256, regular-file inode/device) is
    captured at plan/prepare time and re-verified immediately before source
    retirement under the safe-root boundary. Any mismatch, foreign path, or
    interrupted commit fails closed and retains the source FLAC.
  - In --dest mirror mode, --refresh stages and verifies the replacement
    before atomically swapping it only if the prior mirror file's digest is
    unchanged, never pre-deleting the existing mirror copy.
  - The FLAC's own REPLAYGAIN_* Vorbis comments are not copied: they are
    computed for the lossless stream at the -18 LUFS reference, while RFC
    7845 Opus carries R128_*_GAIN at -23 LUFS. Rescan with --replayGain.

ffmpeg must be on PATH (exit 2 without it, the replaygain convention). The
source FLAC is deleted only after the Opus is durably committed and the
source identity is re-verified, unless --keep-flac.
Write mode: dry-run by default, --apply performs, every conversion is
recorded to an append-only timestamped log (default <root>/flac2opus.log).
"""

from __future__ import annotations

import base64
import errno
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime

from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus
from vir_tui import confirm
from vir_tui import core as ui

from lattice.utils import _make_pbar, count_audio_files, iter_audio_dirs, json_summary

DEFAULT_BITRATE = 128

# A FLAC ReplayGain stamp copied onto Opus is wrong twice over (lossless
# levels at the wrong reference), so those keys are dropped during the copy.
_REPLAYGAIN_PREFIX = "replaygain_"

# A duration drift beyond this is truncation, not codec rounding.
_DURATION_TOLERANCE_S = 0.5

_HASH_CHUNK = 65536

_UNSUPPORTED_LINK_ERRNOS = frozenset(
    e
    for e in (
        getattr(errno, "EPERM", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EXDEV", None),
        getattr(errno, "ENOSYS", None),
    )
    if e is not None
)


@dataclass(frozen=True)
class _FileIdentity:
    path: str
    real_path: str
    size: int
    sha256: str
    st_dev: int
    st_ino: int
    st_mtime_ns: int
    is_regular: bool
    is_symlink: bool


@dataclass
class TranscodeReceipt:
    """Exact byte-identity, verification, and recovery record for one track.

    An approved Opus encode is a lossy derivative (`lossless_equivalent` is
    always False), never claimed equivalent to the lossless FLAC source."""

    source_path: str
    dest_path: str
    status: str = "failed"
    derivative_kind: str = "lossy_opus"
    lossless_equivalent: bool = False
    source_size: int | None = None
    source_sha256: str | None = None
    source_verified_before_retire: bool = False
    source_retired: bool = False
    candidate_size: int | None = None
    candidate_sha256: str | None = None
    duration_source_s: float | None = None
    duration_candidate_s: float | None = None
    decode_verified: bool = False
    metadata_verified: bool = False
    no_size_reduction: bool = False
    replace_mode: str = "no_clobber"
    prior_dest_sha256: str | None = None
    recovery_status: str = "clean"
    staged_path: str | None = None
    error: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class _CommitInterruptedError(OSError):
    """Raised when publication placed the destination link but cleanup or
    durability fsync failed afterward; the destination is live and the source
    must stay retained."""


def _sha256_file(path: str) -> tuple[int, str]:
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while chunk := fh.read(_HASH_CHUNK):
            h.update(chunk)
            total += len(chunk)
    return total, h.hexdigest()


def _capture_file_identity(path: str) -> _FileIdentity:
    lst = os.lstat(path)
    is_symlink = stat.S_ISLNK(lst.st_mode)
    st = os.stat(path) if is_symlink else lst
    is_regular = stat.S_ISREG(st.st_mode)
    if not is_regular:
        raise OSError(f"not a regular file: {path}")
    size, digest = _sha256_file(path)
    return _FileIdentity(
        path=os.path.abspath(path),
        real_path=os.path.realpath(path),
        size=size,
        sha256=digest,
        st_dev=st.st_dev,
        st_ino=st.st_ino,
        st_mtime_ns=st.st_mtime_ns,
        is_regular=is_regular,
        is_symlink=is_symlink,
    )


def _is_within_root(path: str, safe_root: str) -> bool:
    root_real = os.path.realpath(safe_root)
    target_real = os.path.realpath(path)
    prefix = root_real if root_real.endswith(os.sep) else root_real + os.sep
    return target_real == root_real or target_real.startswith(prefix)


def _create_staging_file(opus_path: str) -> str:
    dest_dir = os.path.dirname(os.path.abspath(opus_path)) or "."
    base = os.path.basename(opus_path)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{base}.", suffix=".part", dir=dest_dir)
    os.close(fd)
    return tmp_path


def _fsync_file(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(dir_path: str) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(dir_path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _verify_opus_decode(path: str) -> None:
    """Run an independent ffmpeg full-stream decode check on the saved Opus
    candidate. Non-zero exit or error-level stderr output fails closed so an
    equal-duration corrupt candidate is never committed."""
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-f", "null", "-"]
    proc = subprocess.run(
        cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    stderr_raw = getattr(proc, "stderr", b"") or b""
    detail = (
        stderr_raw.decode("utf-8", errors="ignore").strip()
        if isinstance(stderr_raw, (bytes, bytearray))
        else str(stderr_raw).strip()
    )
    if detail:
        raise ValueError(f"candidate decode verification reported errors: {detail}")


def _verify_saved_candidate(
    tmp_path: str,
    flac_len: float,
    expected_tags: dict[str, list[str]],
    expected_pic_count: int,
) -> float:
    """Re-open the saved candidate and check duration, expected copied tags,
    picture count, and absence of copied FLAC ReplayGain keys."""
    opus_after = OggOpus(tmp_path)
    opus_len = opus_after.info.length
    if opus_len <= 0 or abs(flac_len - opus_len) > _DURATION_TOLERANCE_S:
        raise ValueError(
            f"post-save duration mismatch ({flac_len:.2f}s vs {opus_len:.2f}s)"
        )

    actual_tags: dict[str, list[str]] = {}
    for k, v in opus_after.items():
        kl = k.lower()
        if kl.startswith(_REPLAYGAIN_PREFIX):
            raise ValueError(f"metadata verification failed: unexpected {k} tag")
        if kl != "metadata_block_picture":
            actual_tags[kl] = list(v)

    missing = [
        k
        for k, expected_vals in expected_tags.items()
        if k not in actual_tags or actual_tags[k] != expected_vals
    ]
    if missing:
        raise ValueError(
            f"metadata verification failed: missing or altered tags {', '.join(sorted(missing))}"
        )

    actual_pics = opus_after.get("metadata_block_picture", [])
    if len(actual_pics) < expected_pic_count:
        raise ValueError(
            f"metadata verification failed: expected {expected_pic_count} picture(s), "
            f"found {len(actual_pics)}"
        )
    return opus_len


def _publish_no_clobber(tmp_path: str, opus_path: str) -> None:
    """Atomically publish tmp_path to opus_path without clobbering any
    pre-existing or late-arriving destination. Refuses unproven fallback when
    os.link is unsupported by the filesystem."""
    if os.path.lexists(opus_path):
        raise FileExistsError(
            f"destination appeared before commit (no-clobber refused): {opus_path}"
        )
    try:
        os.link(tmp_path, opus_path)
    except FileExistsError:
        raise FileExistsError(
            f"destination appeared before commit (no-clobber refused): {opus_path}"
        ) from None
    except OSError as e:
        if e.errno in _UNSUPPORTED_LINK_ERRNOS:
            raise OSError(
                e.errno,
                "cannot guarantee atomic no-clobber commit on this filesystem "
                f"(refusing unproven replace fallback): {e.strerror or e}",
            ) from e
        raise

    # The destination link is live now. Any failure unlinking the staging name
    # or fsyncing the directory is an interrupted commit: keep the published
    # Opus and retain the source FLAC.
    dest_dir = os.path.dirname(os.path.abspath(opus_path)) or "."
    try:
        os.unlink(tmp_path)
        _fsync_dir(dest_dir)
    except OSError as e:
        raise _CommitInterruptedError(
            f"Opus linked at destination, but commit finalization failed: {e}"
        ) from e


def _publish_replace(tmp_path: str, opus_path: str, expected_dest_sha256: str) -> None:
    """Explicit bounded replacement for mirror --refresh: verify the prior
    destination bytes still match the planned digest right before atomic
    os.replace, then fsync the parent directory."""
    if not os.path.lexists(opus_path):
        raise FileNotFoundError(
            "mirror target vanished before explicit replace (refused)"
        )
    try:
        current = _capture_file_identity(opus_path)
    except OSError as e:
        raise OSError(
            f"cannot verify prior mirror target before explicit replace: {e}"
        ) from e
    if current.is_symlink or current.sha256 != expected_dest_sha256:
        raise FileExistsError(
            "mirror target changed before explicit replace (refused, existing file preserved)"
        )
    os.replace(tmp_path, opus_path)
    dest_dir = os.path.dirname(os.path.abspath(opus_path)) or "."
    try:
        _fsync_dir(dest_dir)
    except OSError as e:
        raise _CommitInterruptedError(
            f"Opus replaced at destination, but directory fsync failed: {e}"
        ) from e


def _verify_source_for_retirement(
    flac_path: str,
    expected: _FileIdentity,
    safe_root: str | None,
) -> tuple[bool, str | None]:
    if expected.is_symlink or not expected.is_regular:
        return False, "source is not a regular non-symlink file (source retained)"
    if safe_root is not None and not _is_within_root(flac_path, safe_root):
        return False, "source resolves outside safe root boundary (source retained)"
    try:
        current = _capture_file_identity(flac_path)
    except OSError as e:
        return False, f"source could not be re-verified before retirement: {e}"
    if current.is_symlink or not current.is_regular:
        return False, "source became a symlink or non-regular file before retirement"
    if (
        current.size != expected.size
        or current.sha256 != expected.sha256
        or current.st_dev != expected.st_dev
        or current.st_ino != expected.st_ino
    ):
        return (
            False,
            "source FLAC bytes or identity changed before retirement "
            f"(expected {expected.sha256[:12]}, observed {current.sha256[:12]}; source retained)",
        )
    return True, None


def convert_flac_to_opus(
    flac_path: str,
    bitrate: int,
    *,
    keep_flac: bool = False,
    out_path: str | None = None,
    allow_replace: bool = False,
    expected_source_sha256: str | None = None,
    expected_dest_sha256: str | None = None,
    safe_root: str | None = None,
    receipt_out: list[TranscodeReceipt] | None = None,
) -> tuple[bool, str | None]:
    """Convert one FLAC to a same-stem .opus and optionally retire the source.

    `out_path` overrides the destination stem (the --dest mirror: the Opus
    lands in the mirror tree and the source FLAC is never removed).
    `allow_replace` + `expected_dest_sha256` enables explicit bounded mirror
    replacement; without both, publication is strictly atomic no-clobber.
    Returns (converted, error) and appends a TranscodeReceipt to `receipt_out`
    when supplied."""
    opus_path = out_path or os.path.splitext(flac_path)[0] + ".opus"
    explicit_replace = bool(
        allow_replace and out_path is not None and expected_dest_sha256 is not None
    )
    receipt = TranscodeReceipt(
        source_path=os.path.abspath(flac_path),
        dest_path=os.path.abspath(opus_path),
        replace_mode="explicit_mirror_replace" if explicit_replace else "no_clobber",
        prior_dest_sha256=expected_dest_sha256 if explicit_replace else None,
    )

    def _finish(ok: bool, err: str | None) -> tuple[bool, str | None]:
        receipt.error = err
        if receipt_out is not None:
            receipt_out.append(receipt)
        return ok, err

    # Up-front occupancy check for the no-clobber face (the late-collision
    # check also runs atomically at publication time).
    if not explicit_replace and os.path.lexists(opus_path):
        receipt.status = "skipped_existing"
        receipt.recovery_status = "existing_dest_preserved"
        return _finish(
            False, "same-stem .opus already exists (skipped, left untouched)"
        )

    # Capture source byte identity before encoding so any pre-encode or
    # mid-encode replacement is detected before retirement.
    try:
        source_id = _capture_file_identity(flac_path)
    except OSError as e:
        receipt.recovery_status = "source_unreadable"
        return _finish(False, f"read failed: {e}")

    receipt.source_size = source_id.size
    receipt.source_sha256 = source_id.sha256

    if (
        expected_source_sha256 is not None
        and source_id.sha256 != expected_source_sha256
    ):
        receipt.recovery_status = "source_retained_mismatch"
        return _finish(
            False,
            "source FLAC changed after planning before encoding started "
            f"(expected {expected_source_sha256[:12]}, observed {source_id.sha256[:12]}; "
            "source retained)",
        )

    retire_requested = not keep_flac and out_path is None
    if retire_requested:
        if source_id.is_symlink:
            receipt.recovery_status = "source_retained_boundary"
            return _finish(
                False,
                "refusing to retire symlinked source FLAC (use --keep-flac to convert without retirement)",
            )
        if safe_root is not None and not _is_within_root(flac_path, safe_root):
            receipt.recovery_status = "source_retained_boundary"
            return _finish(
                False,
                "refusing to retire source FLAC outside safe root boundary",
            )

    try:
        flac_audio = FLAC(flac_path)
    except Exception as e:
        receipt.recovery_status = "source_preserved"
        return _finish(False, f"read failed: {e}")

    tmp_path: str | None = None
    try:
        flac_len = flac_audio.info.length
        receipt.duration_source_s = flac_len

        tmp_path = _create_staging_file(opus_path)
        receipt.staged_path = tmp_path

        # -f ogg because the .part suffix hides the muxer from extension
        # detection; -map_metadata -1 strips the container copy so the tag
        # pass below is the only source of truth.
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            flac_path,
            "-c:a",
            "libopus",
            "-b:a",
            f"{bitrate}k",
            "-map_metadata",
            "-1",
            "-f",
            "ogg",
            "-v",
            "error",
            tmp_path,
        ]
        subprocess.run(
            cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )

        opus_audio = OggOpus(tmp_path)
        opus_len = opus_audio.info.length
        if opus_len <= 0 or abs(flac_len - opus_len) > _DURATION_TOLERANCE_S:
            raise ValueError(f"duration mismatch ({flac_len:.2f}s vs {opus_len:.2f}s)")

        expected_tags: dict[str, list[str]] = {}
        for k, v in flac_audio.items():
            kl = k.lower()
            if kl.startswith(_REPLAYGAIN_PREFIX):
                continue
            opus_audio[k] = v
            if kl != "metadata_block_picture" and v:
                expected_tags[kl] = list(v)

        pictures = list(opus_audio.get("metadata_block_picture", []))
        for pic in flac_audio.pictures:
            b64 = base64.b64encode(pic.write()).decode("ascii")
            pictures.append(b64)
        if pictures:
            opus_audio["metadata_block_picture"] = pictures

        opus_audio.save()

        verified_len = _verify_saved_candidate(
            tmp_path, flac_len, expected_tags, len(pictures)
        )
        receipt.duration_candidate_s = verified_len
        receipt.metadata_verified = True

        _verify_opus_decode(tmp_path)
        receipt.decode_verified = True

        shutil.copymode(flac_path, tmp_path)
        _fsync_file(tmp_path)
        cand_size, cand_sha256 = _sha256_file(tmp_path)
        if cand_size <= 0:
            raise ValueError("candidate Opus file is empty after save")
        receipt.candidate_size = cand_size
        receipt.candidate_sha256 = cand_sha256
        receipt.no_size_reduction = cand_size >= source_id.size
    except subprocess.CalledProcessError as e:
        detail = e.stderr.decode("utf-8", errors="ignore").strip() if e.stderr else ""
        if tmp_path is not None:
            _remove_quiet(tmp_path)
            receipt.staged_path = None
        receipt.recovery_status = "source_preserved_stage_cleaned"
        if receipt.metadata_verified and not receipt.decode_verified:
            return _finish(
                False,
                f"candidate decode verification failed: {detail or 'exit nonzero'}",
            )
        return _finish(False, f"ffmpeg failed: {detail or 'exit nonzero'}")
    except Exception as e:
        # Any verify/tag/save/fsync failure keeps the original FLAC on disk
        # and cleans up only the unique staging file; the batch continues.
        if tmp_path is not None:
            _remove_quiet(tmp_path)
            receipt.staged_path = None
        receipt.recovery_status = "source_preserved_stage_cleaned"
        return _finish(False, str(e))
    except BaseException:
        if tmp_path is not None:
            _remove_quiet(tmp_path)
            receipt.staged_path = None
        raise

    try:
        if explicit_replace:
            assert expected_dest_sha256 is not None
            _publish_replace(tmp_path, opus_path, expected_dest_sha256)
        else:
            _publish_no_clobber(tmp_path, opus_path)
        receipt.staged_path = None
    except _CommitInterruptedError as e:
        # Destination is published, but cleanup/fsync was interrupted: fail
        # closed and retain the original FLAC (and any remaining staged link).
        receipt.recovery_status = "commit_interrupted_source_retained"
        if tmp_path is not None and not os.path.lexists(tmp_path):
            receipt.staged_path = None
        return _finish(False, f"interrupted commit (source retained): {e}")
    except FileExistsError as e:
        _remove_quiet(tmp_path)
        receipt.staged_path = None
        receipt.recovery_status = "late_collision_dest_and_source_preserved"
        return _finish(False, str(e))
    except OSError as e:
        _remove_quiet(tmp_path)
        receipt.staged_path = None
        receipt.recovery_status = "commit_failed_source_preserved"
        return _finish(False, f"could not commit Opus: {e}")

    if retire_requested:
        # Re-verify the exact source bytes and inode immediately before removal.
        verified, verify_err = _verify_source_for_retirement(
            flac_path, source_id, safe_root
        )
        receipt.source_verified_before_retire = verified
        if not verified:
            receipt.recovery_status = "source_retained_mismatch"
            return _finish(
                False, f"Opus committed, but source retirement refused: {verify_err}"
            )
        try:
            os.remove(flac_path)
        except OSError as e:
            receipt.recovery_status = "opus_committed_source_remove_failed"
            return _finish(
                False, f"Opus committed, but could not remove the source FLAC: {e}"
            )
        receipt.source_retired = True
        src_dir = os.path.dirname(os.path.abspath(flac_path)) or "."
        try:
            _fsync_dir(src_dir)
        except OSError as e:
            receipt.recovery_status = "source_retired_dir_fsync_failed"
            return _finish(
                False,
                f"Opus committed and source FLAC removed, but directory fsync failed: {e}",
            )
        receipt.status = "converted"
        receipt.recovery_status = "clean"
        return _finish(True, None)

    receipt.status = "refreshed" if explicit_replace else "converted"
    receipt.recovery_status = "source_preserved"
    return _finish(True, None)


def _remove_quiet(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _format_receipt_detail(receipt: TranscodeReceipt) -> str:
    parts: list[str] = []
    if receipt.source_sha256:
        parts.append(f"src={receipt.source_sha256[:12]}")
    if receipt.candidate_sha256:
        parts.append(f"opus={receipt.candidate_sha256[:12]}")
    if receipt.source_size is not None and receipt.candidate_size is not None:
        parts.append(f"{receipt.source_size}B->{receipt.candidate_size}B")
    if receipt.no_size_reduction:
        parts.append("no size reduction")
    if receipt.replace_mode == "explicit_mirror_replace":
        parts.append("mirror refresh")
    if not receipt.source_retired and receipt.status in ("converted", "refreshed"):
        parts.append("source kept")
    return f" ({', '.join(parts)})" if parts else ""


def run_flac2opus(
    root,
    *,
    dry_run: bool = True,
    bitrate: int = DEFAULT_BITRATE,
    keep_flac: bool = False,
    log_path=None,
    assume_yes: bool = False,
    quiet: bool = False,
    json_mode: bool = False,
    workers: int = 4,
    dest: str | None = None,
    refresh: bool = False,
    where=None,
    _title: str = "lattice flac2opus - FLAC to Opus Converter",
) -> int:
    """Run the FLAC -> Opus conversion over one directory tree.

    The package write mode behind `lattice --flac2opus`: dry-run by default,
    --apply performs (see the module docstring for the safety contract).
    `dest` builds a portable Opus mirror instead of converting in place: the
    sources are never removed (keep_flac is forced), `refresh` re-encodes
    sources newer than their mirror copy, and `where` targets matching
    albums album-granularly. Requires ffmpeg (exit 2 without it). Returns 1
    when the root is unusable, the log is unopenable, or any file failed,
    else 0."""
    root = os.path.abspath(str(root))
    if dest is not None:
        return _run_mirror(
            root,
            dest,
            refresh=refresh,
            where=where,
            dry_run=dry_run,
            bitrate=bitrate,
            assume_yes=assume_yes,
            quiet=quiet,
            json_mode=json_mode,
            workers=workers,
            log_path=log_path,
            _title=_title,
        )
    if not os.path.isdir(root):
        print(f"[!] Directory not found: {root}", file=sys.stderr)
        return 1
    if shutil.which("ffmpeg") is None:
        print(
            "error: ffmpeg is required for the FLAC to Opus conversion; "
            "install it or pass it on PATH (exit 2, the --replayGain convention)",
            file=sys.stderr,
        )
        return 2

    if log_path is None:
        log_path = os.path.join(root, "flac2opus.log")

    if not quiet and not json_mode:
        ui.print_header(f"{_title}{' [DRY RUN]' if dry_run else ''}")
        print(f"Target: {root}")
        print(f"Bitrate: {bitrate}kbps\n")

    # Scan before the log opens: the no-op and dry-run faces never create or
    # append flac2opus.log.
    files: list[str] = []
    for _r, dirpath, _dirs, filenames in iter_audio_dirs(root):
        for fn in sorted(filenames):
            if fn.lower().endswith(".flac"):
                files.append(os.path.join(dirpath, fn))
    # Stems that would be skipped (the never-overwrite rule) are counted
    # up front so the preview and the JSON summary agree with the apply.
    skipped_existing = sum(
        1 for f in files if os.path.lexists(os.path.splitext(f)[0] + ".opus")
    )
    planned = [
        f for f in files if not os.path.lexists(os.path.splitext(f)[0] + ".opus")
    ]

    if not files:
        if json_mode:
            print(
                json_summary(
                    "flac2opus",
                    root,
                    dry_run,
                    {
                        "scanned": 0,
                        "converted": 0,
                        "skipped_existing": 0,
                        "errors": 0,
                    },
                ),
                end="",
            )
        elif not quiet:
            print(ui.success("No FLAC files found. Nothing to do."))
        return 0

    if not quiet and not json_mode:
        head = "[DRY RUN] " if dry_run else ""
        print(
            f"{head}Found {len(files)} FLAC file(s) under {root} "
            f"({skipped_existing} already have a same-stem .opus)\n"
        )

    if dry_run:
        if json_mode:
            print(
                json_summary(
                    "flac2opus",
                    root,
                    True,
                    {
                        "scanned": len(files),
                        "converted": len(planned),
                        "skipped_existing": skipped_existing,
                        "errors": 0,
                    },
                ),
                end="",
            )
            return 0
        if not quiet:
            for f in planned:
                print(f"  {os.path.relpath(f, root)}")
            print("\nDry run: no files converted.")
        return 0

    if not planned:
        # Every FLAC already has a same-stem .opus: the never-overwrite rule
        # makes this a clean no-op, so no prompt and no log entry.
        if json_mode:
            print(
                json_summary(
                    "flac2opus",
                    root,
                    False,
                    {
                        "scanned": len(files),
                        "converted": 0,
                        "skipped_existing": skipped_existing,
                        "errors": 0,
                    },
                ),
                end="",
            )
        elif not quiet:
            print(
                ui.success(
                    f"All {len(files)} FLAC file(s) already have a same-stem "
                    ".opus. Nothing to convert."
                )
            )
        return 0

    # Record each planned source's byte identity before confirmation so any
    # swap between approval and conversion is refused. An unreadable source at
    # plan time stores an empty sentinel (never None) so the worker still fails
    # closed if a file appears at that path later.
    planned_digests: dict[str, str] = {}
    for f in planned:
        try:
            planned_digests[f] = _capture_file_identity(f).sha256
        except OSError:
            planned_digests[f] = ""

    log_fh = None
    if not dry_run:
        try:
            log_fh = open(log_path, "a", encoding="utf-8")
        except OSError as e:
            print(ui.error(f"cannot open log file {log_path}: {e}"), file=sys.stderr)
            return 1

    def log(msg: str) -> None:
        # Quiet keeps the log file (the v6.8.7 contract) but leaks nothing
        # to stdout.
        if not quiet and not json_mode:
            ui.tqdm.write(msg)
        if log_fh is not None:
            ts = datetime.now().isoformat(timespec="seconds")
            log_fh.write(f"[{ts}] {ui.color(msg, '')}\n")

    if not assume_yes and not json_mode and sys.stdin.isatty():
        ask_prompt = (
            f"\nConvert {len(planned)} FLAC file(s) to Opus (keeping the "
            "original FLACs)?"
            if keep_flac
            else f"\nConvert {len(planned)} FLAC file(s) to Opus and delete the FLACs?"
        )
        try:
            proceed = confirm(ask_prompt, danger=not keep_flac)
        except EOFError:
            proceed = False
        if not proceed:
            log("Aborted by user; no files converted.")
            log_fh.close()
            return 0

    log(
        f"FLAC2OPUS RUN START: {root} @ {bitrate}kbps "
        f"({len(planned)} planned, {skipped_existing} skipped stems)"
    )
    converted = 0
    errors = 0
    no_reduction = 0
    source_retained = 0
    receipts: list[TranscodeReceipt] = []
    pbar = _make_pbar(len(planned), ui.info("Converting FLAC to Opus"), quiet)

    def work(path: str):
        local_receipts: list[TranscodeReceipt] = []
        ok, err = convert_flac_to_opus(
            path,
            bitrate,
            keep_flac=keep_flac,
            expected_source_sha256=planned_digests.get(path),
            safe_root=root,
            receipt_out=local_receipts,
        )
        return path, ok, err, local_receipts[0] if local_receipts else None

    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futures = [ex.submit(work, f) for f in planned]
            for fut in as_completed(futures):
                path, ok, err, receipt = fut.result()
                rel = os.path.relpath(path, root)
                if receipt is not None:
                    receipts.append(receipt)
                    if receipt.no_size_reduction:
                        no_reduction += 1
                    if not receipt.source_retired:
                        source_retained += 1
                if ok:
                    converted += 1
                    detail = _format_receipt_detail(receipt) if receipt else ""
                    log(f"  converted {rel} -> Opus{detail}")
                else:
                    errors += 1
                    status = f" [{receipt.recovery_status}]" if receipt else ""
                    log(f"  [!] {rel}: {err}{status}")
                pbar.update(1)
    finally:
        pbar.close()
    log(
        f"-> converted {converted}; {skipped_existing} skipped stems; "
        f"{errors} error(s)."
    )
    if json_mode:
        print(
            json_summary(
                "flac2opus",
                root,
                False,
                {
                    "scanned": len(files),
                    "converted": converted,
                    "skipped_existing": skipped_existing,
                    "errors": errors,
                    "no_size_reduction": no_reduction,
                    "source_retained": source_retained,
                },
                extra={"receipts": [r.to_dict() for r in receipts]},
            ),
            end="",
        )
    if log_fh is not None:
        log_fh.close()
    return 1 if errors else 0


def _run_mirror(
    root: str,
    dest: str,
    *,
    refresh: bool,
    where,
    dry_run: bool,
    bitrate: int,
    assume_yes: bool,
    quiet: bool,
    json_mode: bool,
    workers: int,
    log_path,
    _title: str,
) -> int:
    """The --dest face (issue #56): mirror every FLAC under root to a
    same-relative-path Opus under dest. Sources are never removed; existing
    mirror files are skipped unless --refresh and the source is newer (in
    which case replacement is staged, verified, and atomically swapped only
    when the prior mirror digest is unchanged); the album folder's cover
    image rides along when the dest folder lacks it."""
    from lattice.config import get_layout
    from lattice.modes.library import _scan_album_dirs
    from lattice.utils import _find_cover_file

    root_real = os.path.realpath(root)
    dest_real = os.path.realpath(os.path.expanduser(dest))
    if dest_real == root_real or dest_real.startswith(root_real + os.sep):
        print(
            "error: --dest must be outside the library root (mirroring into "
            "the tree it reads would rescan its own output)",
            file=sys.stderr,
        )
        return 2
    if not os.path.isdir(root_real):
        print(f"[!] Directory not found: {root}", file=sys.stderr)
        return 1
    if shutil.which("ffmpeg") is None:
        print(
            "error: ffmpeg is required for the FLAC to Opus conversion; "
            "install it or pass it on PATH (exit 2, the --replayGain convention)",
            file=sys.stderr,
        )
        return 2

    if log_path is None:
        log_path = os.path.join(root, "flac2opus.log")

    if not quiet and not json_mode:
        ui.print_header(f"{_title}{' [DRY RUN]' if dry_run else ''} [MIRROR]")
        print(f"Source: {root_real}")
        print(f"Mirror: {dest_real}\n")

    # Album-granular --where targeting through the shared scanner (the same
    # rule every other where-scoped write mode obeys); no rule means every
    # FLAC under the root.
    if where is not None:
        pbar = _make_pbar(count_audio_files(root_real), "Reading tags", quiet)
        album_dirs = _scan_album_dirs(root_real, get_layout(), pbar, where=where)
        pbar.close()
        album_paths = {ad.path for ad in album_dirs}
        targets: list[str] = []
        for _r, dirpath, _dirs, files in iter_audio_dirs(root_real):
            if dirpath in album_paths:
                targets.extend(
                    os.path.join(dirpath, f)
                    for f in sorted(files)
                    if f.lower().endswith(".flac")
                )
    else:
        targets = [
            os.path.join(dirpath, f)
            for _r, dirpath, _dirs, files in iter_audio_dirs(root_real)
            for f in sorted(files)
            if f.lower().endswith(".flac")
        ]

    # Each planned item is (src, out, prior_dest_sha256_or_None).
    planned: list[tuple[str, str, str | None]] = []
    skipped_existing = 0
    for src in targets:
        rel = os.path.relpath(src, root_real)
        out = os.path.join(dest_real, os.path.splitext(rel)[0] + ".opus")
        prior_dest_sha: str | None = None
        if os.path.lexists(out):
            if refresh:
                try:
                    stale = os.stat(src).st_mtime > os.stat(out).st_mtime
                except OSError:
                    stale = False
                if not stale:
                    skipped_existing += 1
                    continue
                try:
                    prior_dest_sha = _capture_file_identity(out).sha256
                except OSError:
                    skipped_existing += 1
                    continue
            else:
                skipped_existing += 1
                continue
        planned.append((src, out, prior_dest_sha))

    if not planned:
        if json_mode:
            print(
                json_summary(
                    "flac2opus",
                    root_real,
                    dry_run,
                    {
                        "scanned": len(targets),
                        "converted": 0,
                        "skipped_existing": skipped_existing,
                        "errors": 0,
                    },
                ),
                end="",
            )
        elif not quiet:
            print(
                ui.success(
                    f"Mirror is up to date ({skipped_existing} Opus file(s) "
                    "already present). Nothing to encode."
                )
            )
        return 0

    if json_mode and dry_run:
        print(
            json_summary(
                "flac2opus",
                root_real,
                True,
                {
                    "scanned": len(targets),
                    "converted": len(planned),
                    "skipped_existing": skipped_existing,
                    "errors": 0,
                },
            ),
            end="",
        )
        return 0

    planned_src_digests: dict[str, str] = {}
    if not dry_run:
        for src, _out, _prior in planned:
            try:
                planned_src_digests[src] = _capture_file_identity(src).sha256
            except OSError:
                planned_src_digests[src] = ""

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

    if dry_run:
        if not quiet:
            for src, _out, prior_sha in planned:
                tag = " [refresh]" if prior_sha is not None else ""
                print(f"  {os.path.relpath(src, root_real)}{tag}")
            print("\nDry run: no files encoded.")
        if log_fh is not None:
            log_fh.close()
        return 0

    if not assume_yes and not json_mode and sys.stdin.isatty():
        try:
            proceed = confirm(
                f"\nEncode {len(planned)} FLAC file(s) into the mirror at "
                f"{dest_real} (sources are kept)?",
            )
        except EOFError:
            proceed = False
        if not proceed:
            log("Aborted by user; no files encoded.")
            log_fh.close()
            return 0

    log(
        f"FLAC2OPUS MIRROR RUN START: {root_real} -> {dest_real} @ {bitrate}kbps "
        f"({len(planned)} planned, {skipped_existing} skipped)"
    )
    converted = 0
    refreshed = 0
    no_reduction = 0
    errors = 0
    receipts: list[TranscodeReceipt] = []
    pbar = _make_pbar(len(planned), ui.info("Encoding mirror"), quiet)

    def work(item: tuple[str, str, str | None]):
        src, out, prior_dest_sha = item
        os.makedirs(os.path.dirname(out), exist_ok=True)
        local_receipts: list[TranscodeReceipt] = []
        ok, err = convert_flac_to_opus(
            src,
            bitrate,
            keep_flac=True,
            out_path=out,
            allow_replace=bool(refresh and prior_dest_sha is not None),
            expected_source_sha256=planned_src_digests.get(src),
            expected_dest_sha256=prior_dest_sha,
            safe_root=root_real,
            receipt_out=local_receipts,
        )
        return item, ok, err, local_receipts[0] if local_receipts else None

    covers_done: set[str] = set()
    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futures = [ex.submit(work, item) for item in planned]
            for fut in as_completed(futures):
                (src, out, prior_dest_sha), ok, err, receipt = fut.result()
                rel = os.path.relpath(src, root_real)
                if receipt is not None:
                    receipts.append(receipt)
                    if receipt.no_size_reduction:
                        no_reduction += 1
                if ok:
                    converted += 1
                    if prior_dest_sha is not None:
                        refreshed += 1
                    detail = _format_receipt_detail(receipt) if receipt else ""
                    verb = "refreshed" if prior_dest_sha is not None else "mirrored"
                    log(f"  {verb} {rel} -> {os.path.relpath(out, dest_real)}{detail}")
                    # The album folder's cover rides along when the dest
                    # folder lacks it (covers_done dedupes per album dir).
                    album_dir = os.path.dirname(src)
                    if album_dir not in covers_done:
                        covers_done.add(album_dir)
                        cover = _find_cover_file(album_dir)
                        if cover:
                            dest_cover = os.path.join(
                                os.path.dirname(out), os.path.basename(cover)
                            )
                            if not os.path.exists(dest_cover):
                                try:
                                    shutil.copyfile(cover, dest_cover)
                                    log(
                                        f"  copied cover {os.path.basename(cover)}"
                                        f" -> {os.path.relpath(os.path.dirname(out), dest_real)}"
                                    )
                                except OSError as e:
                                    errors += 1
                                    log(f"  [!] cover copy failed: {e}")
                else:
                    errors += 1
                    status = f" [{receipt.recovery_status}]" if receipt else ""
                    log(f"  [!] {rel}: {err}{status}")
                pbar.update(1)
    finally:
        pbar.close()
    log(
        f"-> mirrored {converted} ({refreshed} refreshed); {skipped_existing} skipped; "
        f"{errors} error(s)."
    )
    if json_mode:
        print(
            json_summary(
                "flac2opus",
                root_real,
                False,
                {
                    "scanned": len(targets),
                    "converted": converted,
                    "refreshed": refreshed,
                    "skipped_existing": skipped_existing,
                    "no_size_reduction": no_reduction,
                    "errors": errors,
                },
                extra={"receipts": [r.to_dict() for r in receipts]},
            ),
            end="",
        )
    if log_fh is not None:
        log_fh.close()
    return 1 if errors else 0
