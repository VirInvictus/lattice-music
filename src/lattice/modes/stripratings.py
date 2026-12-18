"""Delete rating tags from audio files, nonzero values only (the stripRatings
write mode).

Rips and shared downloads carry the *sharer's* player ratings: Windows Media
Player popularimeter frames, MusicBee/fre:ac POPM, FMPS floats, Vorbis RATING
stamps, MP4 rate atoms. Anything that seeds a star rating from file tags
(Conservatory's import, players that read POPM/RATING) imports pre-rated, and
the values are never the listener's own — a real library has 2- and 3-star
tracks, sharer stamps are uniformly 4/5. MusicBrainz and Picard never supply
ratings, so there is nothing on the tagging side to disable; the tags have to
go. rerate.py reconciles *scale* conflicts on kept ratings; this mode removes
ratings outright.

What is deleted (only where it carries a rating the reader would decode):

    MP3   POPM frames with a nonzero rating byte (any email)
          TXXX frames whose desc is a rating desc (shared predicate)
          APEv2 `Rating` key (players merge APEv2 over ID3; apestrip owns
          the whole-tag removal, this only takes the rating field)
    FLAC/OGG/Opus   every Vorbis key matching the rating predicate
    MP4/M4A         every atom matching the rating predicate (the `rtng`
                    Explicit/Clean advisory is not a rating and survives)
    WMA/ASF         every attribute matching the rating predicate

"Nonzero only" keeps the zero-value shells: a rating-0 POPM frame displays as
no stars anywhere and still carries the ripper's play count, and a RATING=0
key shows nothing. A file's title/artist/genre/covers and every non-rating
tag are never touched. The strip verdict is the reader's own decode
(_popm_stars / _tag_rating over the shared source predicates), so after a run
get_all_tags decodes no rating from any stripped file — reader and stripper
cannot drift.

Destructive: it rewrites tags in place. Dry-run is the default, both here and
in the `lattice --stripRatings` mode; a real run prints the worklist and asks
for confirmation. Unsupported containers (.wav, .aac) are out of scope, not
findings. Recursive over the given directory, so it handles one album or a
whole library. Idempotent: a file with no rating tags is left byte-identical.
Every removal is recorded in an append-only timestamped log (default
<root>/stripratings.log). MP3 saves use the retag convention (ID3v2.3 plus a
refreshed ID3v1). One stage of the `--ingest` ritual (run first, before
anything reorganizes the tree).
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen.apev2 import APEv2
from mutagen.asf import ASF
from mutagen.flac import FLAC
from mutagen.id3 import ID3, ID3NoHeaderError
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from vir_tui import confirm
from vir_tui import core as ui

from lattice.tags import (
    _popm_stars,
    _tag_rating,
    _unwrap,
    is_asf_rating_key,
    is_id3_rating_desc,
    is_mp4_rating_key,
    is_vorbis_rating_key,
)
from lattice.utils import _make_pbar, iter_audio_dirs, json_summary

# Containers whose ratings this mode strips. .wav/.aac carry no rating the
# reader decodes, so they are not walked (the apestrip convention: unsupported
# formats are out of scope, not findings).
STRIP_EXTENSIONS = (".mp3", ".flac", ".ogg", ".opus", ".m4a", ".wma")

APE_RATING_KEY = "rating"


@dataclass
class FilePlan:
    """What one file would lose, discovered without writing."""

    path: str
    removals: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def has_changes(self) -> bool:
        return not self.error and bool(self.removals)


def _decoded(value) -> bool:
    """True when the reader decodes this value as a nonzero rating."""
    stars = _tag_rating("", value)
    return stars is not None and stars > 0


def _iter_files(root: str) -> list[str]:
    files = [
        os.path.join(dirpath, fn)
        for _r, dirpath, _dirs, filenames in iter_audio_dirs(root)
        for fn in filenames
        if os.path.splitext(fn)[1].lower() in STRIP_EXTENSIONS
    ]
    files.sort()
    return files


def _plan_mp3(path: str, fp: FilePlan, apply: bool) -> None:
    id3 = None
    try:
        id3 = ID3(path)
    except Exception:
        id3 = None  # no ID3v2: the APE pass below still runs

    saved_id3 = False
    if id3 is not None:
        for key in list(id3.keys()):
            frame = id3[key]
            if key.startswith("POPM"):
                byte = getattr(frame, "rating", 0) or 0
                stars = _popm_stars(byte) if byte else 0.0
                if stars is not None and stars > 0:
                    fp.removals.append(
                        f"POPM email={getattr(frame, 'email', '')!r} "
                        f"rating={byte} (={stars:g} stars)"
                    )
                    if apply:
                        del id3[key]
                        saved_id3 = True
            elif key.startswith("TXXX:") and is_id3_rating_desc(frame.desc):
                text = frame.text[0] if frame.text else None
                if _decoded(text):
                    fp.removals.append(f"TXXX:{frame.desc}={text!r}")
                    if apply:
                        del id3[key]
                        saved_id3 = True
        if apply and saved_id3:
            id3.save(path, v2_version=3, v1=2)

    # APEv2 rides outside ID3; its Rating field merges over ID3 in the
    # players that read both, so it goes too. The rest of the APE tag is
    # apestrip's territory.
    try:
        ape = APEv2(path)
    except Exception:
        return  # no APEv2 tag
    try:
        saved_ape = False
        ape_keys = [k for k in ape if k.lower() == APE_RATING_KEY]
        for key in ape_keys:
            raw = ape[key]
            text = getattr(raw, "text", bytes(raw))
            if _decoded(text):
                fp.removals.append(f"APEv2:{key}={text!r}")
                if apply:
                    del ape[key]
                    saved_ape = True
        # Gate the rewrite on a real removal, not on the key's presence: a
        # rating-0 APEv2 shell (kept by the nonzero-only rule) must not
        # trigger a byte-changing save.
        if apply and saved_ape:
            if list(ape.keys()):
                ape.save()
            else:
                ape.delete()
    except Exception as e:
        fp.error = f"APEv2: {e}"


def _plan_vorbis(path: str, audio, fp: FilePlan, apply: bool) -> None:
    # A valid container can carry no tag block at all (MutagenFile leaves
    # tags None); that is clean, not an AttributeError.
    if not audio.tags:
        return
    for key in list(audio.tags.keys()):
        kl = key.lower()
        if not is_vorbis_rating_key(kl):
            continue
        values = audio.tags[key]
        if any(_decoded(v) for v in values):
            fp.removals.append(f"{key}={list(values)!r}")
            if apply:
                del audio.tags[key]
    if apply and fp.removals:
        audio.save()


def _plan_mp4(path: str, audio, fp: FilePlan, apply: bool) -> None:
    if not audio.tags:
        return
    for key in list(audio.tags.keys()):
        kl = key.lower() if isinstance(key, str) else str(key).lower()
        if not is_mp4_rating_key(kl):
            continue
        raw = _unwrap(audio.tags[key])
        if _decoded(raw):
            fp.removals.append(f"{key}={raw!r}")
            if apply:
                del audio.tags[key]
    if apply and fp.removals:
        audio.save()


def _plan_asf(path: str, audio, fp: FilePlan, apply: bool) -> None:
    if not audio.tags:
        return
    for key in list(audio.tags.keys()):
        kl = key.lower()
        if not is_asf_rating_key(kl):
            continue
        raw = _unwrap(audio.tags[key])
        if _decoded(raw):
            fp.removals.append(f"{key}={raw!r}")
            if apply:
                del audio.tags[key]
    if apply and fp.removals:
        audio.save()


def strip_ratings_from_file(path: str, apply: bool = False) -> FilePlan:
    """Plan (apply=False) or perform (apply=True) the rating strip on one
    file. Unreadable files come back as an error plan; anything without a
    supported container is skipped silently by the caller's extension filter.
    """
    fp = FilePlan(path=path)
    try:
        audio = MutagenFile(path)
        if audio is None:
            return fp
        ext = os.path.splitext(path)[1].lower()
        if ext == ".mp3":
            _plan_mp3(path, fp, apply)
        elif isinstance(audio, MP4):
            _plan_mp4(path, audio, fp, apply)
        elif isinstance(audio, (FLAC, OggVorbis, OggOpus)):
            _plan_vorbis(path, audio, fp, apply)
        elif isinstance(audio, ASF):
            _plan_asf(path, audio, fp, apply)
    except Exception as e:
        fp.error = str(e)
    return fp


def _rating_target_error(
    target: Path, protected_roots: list[Path], staging_inbox: Path | None
) -> str | None:
    from lattice.modes.foldermap import STAGING_DIR

    if staging_inbox is not None and not target.is_relative_to(staging_inbox):
        return f"{target} resolves outside the staging inbox {staging_inbox}"
    for protected in protected_roots:
        if not (target.is_relative_to(protected) or protected.is_relative_to(target)):
            continue
        if protected != target and target.is_relative_to(protected):
            if STAGING_DIR in target.relative_to(protected).parts:
                continue
            if staging_inbox is not None and staging_inbox.parent == protected:
                continue
        return f"{target} overlaps rating-protected root {protected} (config rating_protected_roots)"
    return None


def _refuse_unparseable_config(dry_run: bool) -> int | None:
    """The fail-closed gate (issue #48, Option A): a real run must never
    trust the {} default when the config file exists but cannot be parsed —
    a stray comma would silently erase rating_protected_roots. Dry-run
    previews only warn (load_config already does)."""
    if dry_run:
        return None
    from lattice.config import CONFIG_FILE, config_parse_error

    broken = config_parse_error()
    if broken is None:
        return None
    print(
        f"error: refusing the rating write: {CONFIG_FILE} exists but cannot "
        f"be parsed ({broken}); rating_protected_roots cannot be trusted. "
        "Fix or remove the config file first.",
        file=sys.stderr,
    )
    return 2


def run_stripratings(
    root,
    *,
    dry_run: bool = True,
    log_path=None,
    assume_yes: bool = False,
    quiet: bool = False,
    json_mode: bool = False,
    protected_roots: list[str] | None = None,
    _staging_inbox: Path | None = None,
    _title: str = "lattice stripRatings - Rating Tag Stripper",
) -> int:
    """Run the rating strip over one directory tree.

    The package write mode behind `lattice --stripRatings`: dry-run by
    default, apply only on an explicit opt-in (dry_run=False, the CLI's
    --apply). A real run keeps the house two-phase shape: a dry planning pass
    builds the worklist, the worklist is printed, and (unless assume_yes or
    stdin is not a TTY) a confirmation prompt guards the write pass — a
    non-interactive run proceeds, so cron and pipelines keep working. Every
    removal is recorded to an append-only timestamped log (default
    <root>/stripratings.log). Returns a process exit code: 2 when the root is
    rating-protected, 1 when the root is unusable, the log is unopenable, or
    any file errored (read or write), else 0.

    Rating protection (the v6.4.1 guard, Brandon's standing rule after the
    2026-10-10 hand-ratings incident): a real run refuses any root at or
    under a config `rating_protected_roots` entry, except through a staging
    inbox (a path component naming the staging dir, default Unfiltered) —
    that is where the ritual strips by design. Dry-run previews are never
    blocked: seeing what a strip WOULD do is always safe.
    """
    root = os.path.expanduser(str(root))
    refused = _refuse_unparseable_config(dry_run)
    if refused is not None:
        return refused
    protected_paths: list[Path] = []
    if not dry_run:
        from lattice.config import get_rating_protected_roots

        if protected_roots is None:
            protected_roots = get_rating_protected_roots()
        protected_paths = [
            Path(os.path.realpath(os.path.expanduser(path))) for path in protected_roots
        ]
        if reason := _rating_target_error(
            Path(os.path.realpath(root)), protected_paths, _staging_inbox
        ):
            print(f"error: refusing --apply: {reason}", file=sys.stderr)
            return 2

    if not os.path.isdir(root):
        print(f"[!] Directory not found: {root}", file=sys.stderr)
        return 1

    files = _iter_files(root)
    check_targets = not dry_run and (
        bool(protected_paths) or _staging_inbox is not None
    )
    if check_targets:
        for path in files:
            if reason := _rating_target_error(
                Path(os.path.realpath(path)), protected_paths, _staging_inbox
            ):
                print(f"error: refusing --apply: {reason}", file=sys.stderr)
                return 2

    if log_path is None:
        log_path = os.path.join(root, "stripratings.log")

    if not quiet and not json_mode:
        ui.print_header(f"{_title}{' [DRY RUN]' if dry_run else ''}")
        print(f"Target: {root}\n")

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
        worklist: list[FilePlan] = []
        pbar = _make_pbar(len(files), ui.info("Scanning tags"), quiet)
        for path in files:
            plan = strip_ratings_from_file(path, apply=False)
            if plan.error or plan.has_changes:
                worklist.append(plan)
            pbar.update(1)
        pbar.close()

        errors = sum(1 for r in worklist if r.error)
        rated = [r for r in worklist if r.has_changes]
        total_removals = sum(len(r.removals) for r in worklist)

        if not worklist:
            if json_mode:
                print(
                    json_summary(
                        "stripratings",
                        root,
                        dry_run,
                        {"files_with_ratings": 0, "removed": 0, "errors": 0},
                    ),
                    end="",
                )
            elif not quiet:
                print(ui.success("No rating tags found. Nothing to do."))
            return 0

        head = "[DRY RUN] " if dry_run else ""
        if not quiet and not json_mode:
            print(
                f"{head}Rating tags found in {len(rated)} file(s) under {root}"
                f" ({total_removals} tag(s), {errors} unreadable)\n"
            )
            for r in worklist:
                rel = os.path.relpath(r.path, root)
                if r.error:
                    print(f"  [!] {rel}: {r.error}")
                    continue
                print(f"  {rel}")
                for removal in r.removals:
                    print(f"      remove {removal}")

        # The planning summary ends a dry run only: an --apply --json run must
        # reach the write loop below and report the committed counts with
        # dry_run=False (the replaygain convention; these two blocks used to
        # sit ahead of it and turned every --apply --json run into a silent
        # no-op claiming dry_run).
        if dry_run:
            if json_mode:
                print(
                    json_summary(
                        "stripratings",
                        root,
                        True,
                        {
                            "files_with_ratings": len(rated),
                            "removed": total_removals,
                            "errors": errors,
                        },
                    ),
                    end="",
                )
            elif not quiet:
                print("\nDry run: no files modified.")
            return 1 if errors else 0

        # Confirmation, apestrip style. assume_yes stands in for the TUI's
        # ask_yn confirm; a non-TTY run proceeds so pipelines keep working,
        # and a --json run is a machine shape that proceeds the same way (a
        # prompt on stdout would corrupt the summary).
        if rated and not assume_yes and not json_mode and sys.stdin.isatty():
            try:
                proceed = confirm("\nStrip these rating tags?", danger=True)
            except EOFError:
                proceed = False
            if not proceed:
                log("Aborted by user; no files modified.")
                return 0

        log(f"Stripping rating tags from {len(rated)} file(s) under {root}")
        stripped = 0
        applied_removals = 0
        write_errors = errors
        for plan in rated:
            rel = os.path.relpath(plan.path, root)
            target = plan.path
            if check_targets:
                target = os.path.realpath(target)
                if reason := _rating_target_error(
                    Path(target), protected_paths, _staging_inbox
                ):
                    print(f"error: refusing --apply: {reason}", file=sys.stderr)
                    return 2
            r = strip_ratings_from_file(target, apply=True)
            if r.error:
                write_errors += 1
                log(f"  [!] {rel}: {r.error}")
                continue
            if not r.removals:
                # The tags vanished between the planning and write passes;
                # the log must not claim a strip that never happened.
                log(f"  {rel}: no rating tags at write time (skipped)")
                continue
            stripped += 1
            applied_removals += len(r.removals)
            for removal in r.removals:
                log(f"  {rel}: removed {removal}")
        log(f"-> stripped {stripped} file(s); {write_errors} error(s).")
        if json_mode:
            print(
                json_summary(
                    "stripratings",
                    root,
                    False,
                    {
                        "files_with_ratings": len(rated),
                        # What the write pass actually removed, not what the
                        # planning pass planned: the two diverge when a file
                        # errors or loses its tags between passes.
                        "removed": applied_removals,
                        "errors": write_errors,
                    },
                ),
                end="",
            )
        if write_errors:
            return 1
    finally:
        if log_fh is not None:
            log_fh.close()

    return 0


# =====================================
# Mode: Reconcile POPM rating bytes (rerate)
# =====================================

# DeaDBeeF byte -> foobar/WMP byte that both players read as the same stars.
# The map is deliberately closed. DeaDBeeF writes ~stars*63.75 (2* -> 127,
# 4* -> 254), but only those two have a byte both players agree on: 64 is a
# fixpoint collision (DeaDBeeF 1* and foobar 2* share it, so no byte-only
# rewrite can reconcile a DeaDBeeF 1*), and 190 has no byte that reads 3
# stars in both players. Adding entries is NOT harmless; every candidate
# needs verifying in both players first.
RERATE_REMAP = {127: 64, 254: 196}


def remap_popm(rating: int) -> int | None:
    """The reconciled byte for a POPM rating byte, or None to leave it as is."""
    return RERATE_REMAP.get(rating)


def _popm_changes(tags, *, mutate: bool = False) -> list[tuple[str, int, int]]:
    """Remappable POPM frames of a loaded ID3 tag, as (email, old, new). With
    mutate=True the frames' rating bytes are rewritten in place. Shared by
    the dry-run preview and the apply path so the two cannot diverge."""
    changes: list[tuple[str, int, int]] = []
    for popm in tags.getall("POPM"):
        new = remap_popm(popm.rating)
        if new is not None:
            changes.append((getattr(popm, "email", ""), popm.rating, new))
            if mutate:
                popm.rating = new
    return changes


def rerate_file(
    filepath: str, *, apply: bool = False
) -> tuple[list[tuple[str, int, int]], str | None]:
    """Read (apply=False) or rewrite (apply=True) the remappable POPM bytes
    of one MP3. Returns (changes, error): changes as (email, old_byte,
    new_byte), error as a reason string when the file could not be read or
    written (in which case nothing changed on disk). Never raises."""
    try:
        tags = ID3(filepath)
    except ID3NoHeaderError:
        return [], None  # no ID3 tag, so no POPM to remap
    except Exception as e:
        return [], f"read failed: {e}"
    changes = _popm_changes(tags, mutate=apply)
    if changes and apply:
        try:
            # v2.3 + refreshed ID3v1, the same broad compatibility the retag
            # convention uses.
            tags.save(filepath, v2_version=3, v1=2)
        except Exception as e:
            return [], f"save failed: {e}"
    return changes, None


def run_rerate(
    root,
    *,
    dry_run: bool = True,
    log_path=None,
    assume_yes: bool = False,
    quiet: bool = False,
    json_mode: bool = False,
    _title: str = "lattice rerate - POPM Rating Reconciler",
) -> int:
    """Reconcile DeaDBeeF MP3 star ratings with foobar2000 by rewriting the
    two disagreeing POPM bytes (127 -> 64, 254 -> 196; see RERATE_REMAP).
    The package write mode behind `lattice --rerate` (the 6.7.0 fold of
    scripts/rerate.py): MP3/POPM-only by contract, dry-run by default,
    --apply performs, logged (default <root>/rerate.log), idempotent, and
    foobar's canonical bytes plus MusicBee's are left alone. The remap keys
    on the byte value alone (no POPM email filter), which is safe in a
    DeaDBeeF/foobar-only library; check the preview for unexpected emails
    before applying on a library tagged by other software. Returns 1 when
    the root is unusable, the log is unopenable, or any file errored,
    else 0."""
    root = str(root)
    if not os.path.isdir(root):
        print(f"[!] Directory not found: {root}", file=sys.stderr)
        return 1

    refused = _refuse_unparseable_config(dry_run)
    if refused is not None:
        return refused

    if log_path is None:
        log_path = os.path.join(root, "rerate.log")

    if not quiet and not json_mode:
        ui.print_header(f"{_title}{' [DRY RUN]' if dry_run else ''}")
        print(f"Target: {root}")
        print(f"Remap: {RERATE_REMAP}\n")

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
        files: list[str] = []
        for _r, dirpath, _dirs, filenames in iter_audio_dirs(root):
            for fn in sorted(filenames):
                if fn.lower().endswith(".mp3"):
                    files.append(os.path.join(dirpath, fn))

        if not files:
            if json_mode:
                print(
                    json_summary(
                        "rerate",
                        root,
                        dry_run,
                        {"scanned": 0, "changed": 0, "errors": 0},
                    ),
                    end="",
                )
            elif not quiet:
                print(ui.success("No MP3 files found. Nothing to do."))
            return 0

        # One read pass builds the worklist for both faces: a dry run and an
        # apply preview the same bytes.
        worklist: list[tuple[str, list[tuple[str, int, int]]]] = []
        scan_errors = 0
        pbar = _make_pbar(len(files), ui.info("Scanning POPM frames"), quiet)
        for path in files:
            changes, error = rerate_file(path, apply=False)
            if error:
                scan_errors += 1
                log(f"  [!] {os.path.relpath(path, root)}: {error}")
            elif changes:
                worklist.append((path, changes))
            pbar.update(1)
        pbar.close()

        by_remap: dict[tuple[int, int], int] = {}
        for _path, changes in worklist:
            for _email, old, new in changes:
                by_remap[(old, new)] = by_remap.get((old, new), 0) + 1

        if not quiet and not json_mode:
            head = "[DRY RUN] " if dry_run else ""
            print(
                f"{head}{len(worklist)} MP3 file(s) carry remappable rating "
                f"bytes under {root} ({scan_errors} unreadable)\n"
            )
            for path, changes in worklist:
                rel = os.path.relpath(path, root)
                for email, old, new in changes:
                    print(f"  {rel}: {old} -> {new}  [{email}]")

        if dry_run:
            if json_mode:
                print(
                    json_summary(
                        "rerate",
                        root,
                        True,
                        {
                            "scanned": len(files),
                            "changed": len(worklist),
                            "errors": scan_errors,
                        },
                    ),
                    end="",
                )
            elif not quiet:
                print("\nDry run: no files modified.")
            # A dry run reports the same read errors the apply pass would: a
            # preview claiming 0 errors on unreadable files lied (the M10
            # contract from the script this mode folded).
            return 1 if scan_errors else 0

        if worklist and not assume_yes and not json_mode and sys.stdin.isatty():
            try:
                proceed = confirm(
                    f"\nRewrite the POPM bytes in {len(worklist)} file(s)?",
                    danger=True,
                )
            except EOFError:
                proceed = False
            if not proceed:
                log("Aborted by user; no files modified.")
                return 0

        log(f"Reconciling POPM bytes in {len(worklist)} file(s) under {root}")
        changed = 0
        write_errors = scan_errors
        applied: dict[tuple[int, int], int] = {}
        pbar = _make_pbar(len(worklist), ui.info("Rewriting ratings"), quiet)
        for path, _planned in worklist:
            rel = os.path.relpath(path, root)
            changes, error = rerate_file(path, apply=True)
            if error:
                write_errors += 1
                log(f"  [!] {rel}: {error}")
                pbar.update(1)
                continue
            if not changes:
                # The frames changed between the planning and write passes;
                # the log must not claim a remap that never happened.
                log(f"  {rel}: nothing remappable at write time (skipped)")
                pbar.update(1)
                continue
            changed += 1
            for email, old, new in changes:
                log(f"  {rel}: {old} -> {new}  [{email}]")
                applied[(old, new)] = applied.get((old, new), 0) + 1
            pbar.update(1)
        pbar.close()
        log(f"-> rewrote {changed} file(s); {write_errors} error(s).")
        if json_mode:
            print(
                json_summary(
                    "rerate",
                    root,
                    False,
                    {
                        "scanned": len(files),
                        "changed": changed,
                        "errors": write_errors,
                    },
                ),
                end="",
            )
        if write_errors:
            return 1
    finally:
        if log_fh is not None:
            log_fh.close()

    return 0
