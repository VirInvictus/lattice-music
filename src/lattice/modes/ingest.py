"""The import ritual, packaged (the ingest mode).

One command sequences what the shell history shows being typed by hand after
every import: the rating strip over the staging inbox, the genreMap
reorganization, the APEv2 strip, then the clean mode with every
normalization pass (--clean --all), plus a post-state health digest. Ingest
sequences; it never re-implements: each stage is the package mode function
with its own dry-run/apply contract and its own log
(<staging>/stripratings.log, <root>/genre_foldermap.manifest.tsv,
<root>/apestrip.log, <root>/cleanup.log), and the write modes' single-root
refusal is respected by sequencing one root across the stages, never
aggregating.

The rating strip is staging-scoped by contract: it runs over
root/<staging> (default Unfiltered), never over the filed library — a
library whose owner hand-rated the tracks must never lose those tags to a
ritual run. An absent inbox (or --staging "") skips the stage.

Dry-run is the default: without --apply every stage only previews (its own
plan, its own [DRY] log lines). --apply runs the stages in order, each behind
its own confirmation prompt on a TTY (auto-proceeding when stdin is not a
TTY, the house convention), so a stage can be declined without skipping the
rest. Not a new write verb: the stages are the sanctioned write modes, so no
contract amendment beyond the ones those modes already carry.

The summary is one top-level file (default <root>/ingest_summary.txt)
recording each stage's exit and pointing into the per-stage logs, plus the
post-state digest (lattice --health, in process) when applied. With a
--baseline snapshot the summary also points at a diff report, so the whole
import is a before/after record. `--output -` streams the summary to stdout
instead of writing the file (the digest and diff sidecars still land beside
the root).
"""

import contextlib
import io
import sys
from datetime import datetime
from pathlib import Path

from vir_tui import confirm
from vir_tui import core as ui

from lattice.modes.apestrip import run_apestrip
from lattice.modes.audit import run_health
from lattice.modes.clean import run_clean
from lattice.modes.foldermap import STAGING_DIR, run_genremap
from lattice.modes.library import _load_snapshot, diff_snapshot
from lattice.modes.stripratings import run_stripratings
from lattice.utils import STDOUT_REPORT, json_summary


def _confirm(stage: str) -> bool:
    """One gate per stage, asked only on an interactive terminal (the house
    convention: cron and pipelines proceed, a human confirms)."""
    if not sys.stdin.isatty():
        return True
    try:
        return confirm(f"Proceed with the {stage} stage?")
    except EOFError:
        return False


def run_ingest(
    root,
    *,
    apply: bool = False,
    snapshot: str | None = None,
    staging: str | None = STAGING_DIR,
    allow_new_genre: bool = False,
    log_path=None,
    quiet: bool = False,
    json_mode: bool = False,
    _title: str = "lattice ingest - Import Ritual",
) -> int:
    """Run the import ritual over one library root.

    Dry-run by default: every stage previews. With apply=True the stages run
    in order behind per-stage confirmations (auto-proceeded on a non-TTY),
    followed by the post-state health digest and, when a snapshot baseline is
    given, a diff report. The summary file (default <root>/ingest_summary.txt)
    records every stage's exit and log path. Returns 2 for an invalid inbox
    or baseline, 1 for a failed stage or diff, and 0 for success. A declined
    stage is recorded and skipped."""
    directory = Path(root).resolve()
    if not directory.is_dir():
        print(f"error: {directory} is not a directory", file=sys.stderr)
        return 1

    staging = staging or None
    inbox = directory / staging if staging else None
    if inbox is not None and (
        staging in (".", "..")
        or Path(staging).name != staging
        or "\\" in staging
        or inbox.is_symlink()
    ):
        print("error: --staging must name a top-level inbox directory", file=sys.stderr)
        return 2

    baseline_rows = None
    if snapshot is not None:
        try:
            snapshot = str(Path(snapshot).expanduser())
            baseline_rows = _load_snapshot(snapshot)
        except RuntimeError, ValueError:
            pass
        if baseline_rows is None:
            print(
                f"error: {snapshot} is not a readable lattice snapshot", file=sys.stderr
            )
            return 2

    layout = "{artist}/{album}"
    # --output - streams the summary to stdout (the open_report convention).
    # A bare Path("-") here wrote a literal "-" file into the caller's cwd
    # and, worse, anchored the digest/diff sidecars to Path("-").parent —
    # the current directory.
    stdout_summary = log_path == STDOUT_REPORT
    summary_path: Path | None = (
        None
        if stdout_summary
        else Path(log_path)
        if log_path
        else directory / "ingest_summary.txt"
    )

    # Under --json the whole run stays machine-clean: stages run quiet and
    # only the JSON summary reaches stdout (each stage's log file is full).
    stage_quiet = quiet or json_mode
    if not quiet and not json_mode:
        ui.print_header(f"{_title}{' [DRY RUN]' if not apply else ''}")
        print(f"Target: {directory}")
        print(f"Summary: {'stdout' if stdout_summary else summary_path}")
        print(
            "Stages: stripRatings -> genreMap -> apestrip -> clean --all"
            " -> health digest\n"
        )

    def stage_stripratings() -> int:
        # Staging-scoped by contract: the ritual's rating strip runs over the
        # staging inbox (root/<staging>, default Unfiltered), never over the
        # filed library — a library whose owner hand-rated the tracks must
        # never lose those tags to a ritual run. No inbox (or staging
        # disabled) means nothing to strip and the stage is a no-op.
        if inbox is None or not inbox.is_dir():
            return 0
        return run_stripratings(
            str(inbox),
            dry_run=not apply,
            assume_yes=True,
            quiet=stage_quiet,
            _staging_inbox=inbox,
        )

    def stage_genremap() -> int:
        nonlocal layout
        rc = run_genremap(
            directory,
            apply=apply,
            staging=staging,
            allow_new_genre=allow_new_genre,
            quiet=stage_quiet,
        )
        if apply and rc == 0:
            layout = "{genre}/{artist}/{album}"
        return rc

    def stage_apestrip() -> int:
        # The ingest gate confirmed the stage; apestrip's own prompt would
        # double-ask, so it runs with assume_yes and keeps its apply contract.
        return run_apestrip(
            directory, dry_run=not apply, assume_yes=True, quiet=stage_quiet
        )

    def stage_clean() -> int:
        return run_clean(
            directory,
            dry_run=not apply,
            normalize_names=True,
            normalize_filenames=True,
            normalize_tags=True,
            layout=layout,
            quiet=stage_quiet,
        )

    stages = [
        (
            "stripRatings (strip rating tags in the staging inbox)",
            stage_stripratings,
        ),
        ("genreMap (reorganize into Genre/Artist/Album)", stage_genremap),
        ("apestrip (strip stray APEv2 tags from MP3s)", stage_apestrip),
        ("clean --all (merge + normalize names/files/tags)", stage_clean),
    ]

    results: list[tuple[str, int, str]] = []
    for name, fn in stages:
        # The --json run is a machine shape that proceeds the way a pipeline
        # does (the stripratings convention): a prompt on stdout would
        # corrupt the summary.
        if apply and not json_mode and not _confirm(name.split(" (")[0]):
            results.append((name, -1, "declined by user; skipped"))
            continue
        if not quiet and not json_mode:
            print(f"\n--- STAGE: {name} ---")
        # Under --json the stages' own echoes are captured and discarded (the
        # per-stage log files keep the full record); stdout carries only the
        # ingest summary's JSON at the end.
        if json_mode:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = fn()
        else:
            rc = fn()
        note = "ok" if rc == 0 else f"exit {rc}"
        results.append((name, rc, note))

    digest_note = "skipped (dry run: the post-state would be hypothetical)"
    if apply:
        # The digest must describe the tree the ritual built: after an
        # applied genreMap stage the layout is Genre/Artist/Album, and the
        # hardcoded {artist}/{album} here used to flag every genre-filed
        # album as a stray wrong-depth finding. The sidecars live beside the
        # root the ritual ran over, never beside the summary (which may be
        # stdout).
        digest_path = directory / "ingest_health.txt"
        rc = run_health(
            directory,
            str(digest_path),
            layout=layout,
            quiet=True,
        )
        digest_note = f"exit {rc}; report: {digest_path}"

    diff_note = "no --baseline snapshot passed"
    diff_rc = 0
    if snapshot is not None:
        diff_path = directory / "ingest_diff.txt"
        try:
            diff_rc = diff_snapshot(
                [str(directory)],
                snapshot,
                str(diff_path),
                quiet=True,
                _baseline_rows=baseline_rows,
            )
        except OSError as e:
            print(f"error: could not write snapshot diff: {e}", file=sys.stderr)
            diff_rc = 1
        diff_note = f"exit {diff_rc}; report: {diff_path}"

    failures = [r for r in results if r[1] not in (0, -1)]
    exit_code = 1 if failures or diff_rc else 0

    lines: list[str] = []
    lines.append("INGEST SUMMARY")
    lines.append(f"Root: {directory}")
    lines.append(f"Mode: {'APPLY' if apply else 'DRY RUN'}")
    lines.append(f"Date: {datetime.now().isoformat(timespec='seconds')}")
    lines.append("=" * 64)
    for name, rc, note in results:
        label = name.split(" (")[0]
        lines.append(f"  {label}: {note}")
    lines.append(f"  health digest: {digest_note}")
    lines.append(f"  snapshot diff: {diff_note}")
    lines.append("")
    lines.append("Per-stage records live in the stage logs:")
    if staging:
        lines.append(f"  stripRatings log:  {directory / staging / 'stripratings.log'}")
    else:
        lines.append("  stripRatings log:  (staging disabled; stage skipped)")
    lines.append(f"  genreMap manifest: {directory / 'genre_foldermap.manifest.tsv'}")
    lines.append(f"  apestrip log:      {directory / 'apestrip.log'}")
    lines.append(f"  clean log:         {directory / 'cleanup.log'}")
    summary = "\n".join(lines) + "\n"

    # The summary is the run's one file; --output - streams it to stdout
    # instead. Under --json stdout stays machine-clean, so a streamed summary
    # is suppressed there and the JSON carries the stage results plus the
    # per-stage log pointers the file would have listed.
    if summary_path is not None:
        summary_path.write_text(summary, encoding="utf-8")

    if json_mode:
        print(
            json_summary(
                "ingest",
                directory,
                not apply,
                {
                    "stages": {
                        name.split(" (")[0]: {"exit": rc, "note": note}
                        for name, rc, note in results
                    },
                    "summary": str(summary_path) if summary_path else "-",
                    "logs": {
                        "stripratings": (
                            str(directory / staging / "stripratings.log")
                            if staging
                            else None
                        ),
                        "genre_map_manifest": str(
                            directory / "genre_foldermap.manifest.tsv"
                        ),
                        "apestrip": str(directory / "apestrip.log"),
                        "clean": str(directory / "cleanup.log"),
                        "health_digest": (
                            str(directory / "ingest_health.txt") if apply else None
                        ),
                    },
                },
            ),
            end="",
        )
    elif not quiet:
        print()
        print(summary)
        if summary_path is not None:
            print(f"Summary written to: {summary_path}")

    return exit_code
