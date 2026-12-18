"""Convert FLAC files to Opus (the flac2opus write mode).

The 6.7.0 fold of scripts/flac2opus.py, hardened on the way in (the data-loss
fix that landed in the script at 6.6.2 is the same logic):

  - A pre-existing same-stem .opus (a multi-format duplicate) is skipped
    outright; it is never overwritten, and no failure path can delete it.
  - Every conversion encodes to a `<stem>.opus.part` temp file, verifies the
    duration against the source, copies tags and cover art, saves, and only
    then atomically replaces the final name; any failure removes only the
    temp file and keeps the original FLAC, and the batch continues.
  - The FLAC's own REPLAYGAIN_* Vorbis comments are not copied: they are
    computed for the lossless stream at the -18 LUFS reference, while RFC
    7845 Opus carries R128_*_GAIN at -23 LUFS. Rescan with --replayGain.

ffmpeg must be on PATH (exit 2 without it, the replaygain convention). The
source FLAC is deleted only after the Opus is committed, unless --keep-flac.
Write mode: dry-run by default, --apply performs, every conversion is
recorded to an append-only timestamped log (default <root>/flac2opus.log).
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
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


def convert_flac_to_opus(
    flac_path: str,
    bitrate: int,
    *,
    keep_flac: bool = False,
    out_path: str | None = None,
) -> tuple[bool, str | None]:
    """Convert one FLAC to a same-stem .opus and retire the source.

    `out_path` overrides the destination stem (the --dest mirror: the Opus
    lands in the mirror tree and the source FLAC is never removed). Returns
    (converted, error). converted is False (with an error string) on any
    refusal or failure. A failed conversion keeps the FLAC and clears the
    temporary Opus file. If source removal fails after an Opus commit, both
    files remain. Module-level mutagen/subprocess names so the suite can stub the
    decode without ffmpeg (the integrity-modes convention)."""
    opus_path = out_path or os.path.splitext(flac_path)[0] + ".opus"
    tmp_path = opus_path + ".part"

    # A pre-existing same-stem .opus is a multi-format duplicate the owner
    # already has. ffmpeg -y used to overwrite it here, and any later
    # verification failure deleted it; now the stem is skipped and the
    # existing file is never touched.
    if os.path.exists(opus_path):
        return False, "same-stem .opus already exists (skipped, left untouched)"

    try:
        flac_audio = FLAC(flac_path)
    except Exception as e:
        return False, f"read failed: {e}"

    try:
        flac_len = flac_audio.info.length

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
        if abs(flac_len - opus_len) > _DURATION_TOLERANCE_S:
            raise ValueError(f"duration mismatch ({flac_len:.2f}s vs {opus_len:.2f}s)")

        for k, v in flac_audio.items():
            if k.lower().startswith(_REPLAYGAIN_PREFIX):
                continue
            opus_audio[k] = v

        pictures = opus_audio.get("metadata_block_picture", [])
        for pic in flac_audio.pictures:
            b64 = base64.b64encode(pic.write()).decode("ascii")
            pictures.append(b64)
        if pictures:
            opus_audio["metadata_block_picture"] = pictures

        opus_audio.save()
    except subprocess.CalledProcessError as e:
        detail = e.stderr.decode("utf-8", errors="ignore").strip() if e.stderr else ""
        _remove_quiet(tmp_path)
        return False, f"ffmpeg failed: {detail or 'exit nonzero'}"
    except Exception as e:
        # Any verify/tag/save failure keeps the original FLAC on disk and
        # cleans up only the temp file; the batch continues.
        _remove_quiet(tmp_path)
        return False, str(e)

    try:
        os.replace(tmp_path, opus_path)
    except OSError as e:
        _remove_quiet(tmp_path)
        return False, f"could not commit Opus: {e}"
    if not keep_flac and out_path is None:
        # A --dest mirror keeps the archival FLAC by definition, whatever
        # keep_flac says; only the in-place face retires the source.
        try:
            os.remove(flac_path)
        except OSError as e:
            return False, f"Opus committed, but could not remove the source FLAC: {e}"
    return True, None


def _remove_quiet(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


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
        1 for f in files if os.path.exists(os.path.splitext(f)[0] + ".opus")
    )
    planned = [f for f in files if not os.path.exists(os.path.splitext(f)[0] + ".opus")]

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
    pbar = _make_pbar(len(planned), ui.info("Converting FLAC to Opus"), quiet)

    def work(path: str):
        ok, err = convert_flac_to_opus(path, bitrate, keep_flac=keep_flac)
        return path, ok, err

    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futures = [ex.submit(work, f) for f in planned]
            for fut in as_completed(futures):
                path, ok, err = fut.result()
                rel = os.path.relpath(path, root)
                if ok:
                    converted += 1
                    log(f"  converted {rel} -> Opus")
                else:
                    errors += 1
                    log(f"  [!] {rel}: {err}")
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
                },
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
    mirror files are skipped unless --refresh and the source is newer; the
    album folder's cover image rides along when the dest folder lacks it."""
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

    planned: list[tuple[str, str]] = []
    skipped_existing = 0
    for src in targets:
        rel = os.path.relpath(src, root_real)
        out = os.path.join(dest_real, os.path.splitext(rel)[0] + ".opus")
        if os.path.exists(out):
            if refresh:
                try:
                    stale = os.stat(src).st_mtime > os.stat(out).st_mtime
                except OSError:
                    stale = False
                if not stale:
                    skipped_existing += 1
                    continue
            else:
                skipped_existing += 1
                continue
        planned.append((src, out))

    if not planned and not refresh:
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
            for src, _out in planned:
                print(f"  {os.path.relpath(src, root_real)}")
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
    errors = 0
    pbar = _make_pbar(len(planned), ui.info("Encoding mirror"), quiet)

    def work(item: tuple[str, str]):
        src, out = item
        os.makedirs(os.path.dirname(out), exist_ok=True)
        if refresh and os.path.exists(out):
            # The mirror artifact is ours to replace on --refresh: the
            # never-overwrite guard in convert is about pre-existing
            # user files, not stale mirror output.
            _remove_quiet(out)
        ok, err = convert_flac_to_opus(src, bitrate, keep_flac=True, out_path=out)
        return item, ok, err

    covers_done: set[str] = set()
    try:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futures = [ex.submit(work, item) for item in planned]
            for fut in as_completed(futures):
                (src, out), ok, err = fut.result()
                rel = os.path.relpath(src, root_real)
                if ok:
                    converted += 1
                    log(f"  mirrored {rel} -> {os.path.relpath(out, dest_real)}")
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
                    log(f"  [!] {rel}: {err}")
                pbar.update(1)
    finally:
        pbar.close()
    log(f"-> mirrored {converted}; {skipped_existing} skipped; {errors} error(s).")
    if json_mode:
        print(
            json_summary(
                "flac2opus",
                root_real,
                False,
                {
                    "scanned": len(targets),
                    "converted": converted,
                    "skipped_existing": skipped_existing,
                    "errors": errors,
                },
            ),
            end="",
        )
    if log_fh is not None:
        log_fh.close()
    return 1 if errors else 0
